"""Mailbox connection manager for Microsoft 365 / Outlook mailboxes.

Owns the persistent state (``mailbox_connections`` and
``mailbox_domain_mappings``), domain -> mailbox routing, encrypted token
handling, connection status, and the Graph-backed message retrieval used by the
search layer.

Design goals:

- multiple mailboxes, each with many mapped custom domains
- one domain maps to exactly one mailbox (duplicates rejected at write time)
- exact recipient matching on the *original* recipient (never "the newest mail")
- group-by-mailbox retrieval so a mailbox is queried only once per request
"""

import os
import re
import sqlite3
import threading
import time
from datetime import datetime, timezone, timedelta

from email_bot import mailbox_crypto, microsoft_auth, microsoft_graph
from email_bot.config import SQLITE_DB_PATH, logger

DB_PATH = SQLITE_DB_PATH

_DOMAIN_RE = re.compile(r"^[a-z0-9]([a-z0-9\-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9\-]*[a-z0-9])?)+$")
_EMAIL_RE = re.compile(r"^[a-zA-Z0-9._%+\-]+@[a-zA-Z0-9.\-]+\.[a-zA-Z]{2,}$")

_status_lock = threading.Lock()
_token_cache = {}
_token_cache_lock = threading.Lock()


# --------------------------------------------------------------------------
# Schema
# --------------------------------------------------------------------------

MAILBOX_SCHEMA = """
CREATE TABLE IF NOT EXISTS mailbox_connections (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    email TEXT NOT NULL UNIQUE,
    provider TEXT NOT NULL DEFAULT 'microsoft',
    auth_type TEXT NOT NULL DEFAULT 'oauth2',
    access_token_encrypted TEXT,
    refresh_token_encrypted TEXT,
    token_expires_at TEXT,
    enabled INTEGER NOT NULL DEFAULT 1,
    status TEXT NOT NULL DEFAULT 'offline',
    last_tested_at TEXT,
    last_error TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS mailbox_domain_mappings (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    mailbox_id INTEGER NOT NULL,
    domain TEXT NOT NULL UNIQUE,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    FOREIGN KEY (mailbox_id) REFERENCES mailbox_connections(id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_mailbox_domain_mappings_mailbox
    ON mailbox_domain_mappings(mailbox_id);
CREATE INDEX IF NOT EXISTS idx_mailbox_domain_mappings_domain
    ON mailbox_domain_mappings(domain);
"""


def _now_utc():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def init_mailbox_schema():
    """Create mailbox tables idempotently. Safe to call on every boot."""
    try:
        with _connect() as conn:
            conn.executescript(MAILBOX_SCHEMA)
        return True
    except sqlite3.Error as exc:
        logger.error("Could not initialize mailbox schema: %s", exc)
        return False


def _connect():
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    return conn


# --------------------------------------------------------------------------
# Mailbox records
# --------------------------------------------------------------------------

def _mailbox_from_row(row):
    if row is None:
        return None
    return {
        "id": row["id"],
        "email": row["email"],
        "provider": row["provider"],
        "auth_type": row["auth_type"],
        "enabled": bool(row["enabled"]),
        "status": row["status"],
        "last_tested_at": row["last_tested_at"],
        "last_error": row["last_error"],
        "token_expires_at": row["token_expires_at"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def _load_domains(mailbox_id):
    with _connect() as conn:
        rows = conn.execute(
            "SELECT id, domain, created_at FROM mailbox_domain_mappings "
            "WHERE mailbox_id = ? ORDER BY domain",
            (mailbox_id,),
        ).fetchall()
    return [dict(r) for r in rows]


def list_mailboxes():
    """Return all mailboxes with their mapped domains."""
    with _connect() as conn:
        rows = conn.execute(
            "SELECT * FROM mailbox_connections ORDER BY id"
        ).fetchall()
    mailboxes = []
    for row in rows:
        mailbox = _mailbox_from_row(row)
        mailbox["domains"] = _load_domains(mailbox["id"])
        mailboxes.append(mailbox)
    return mailboxes


def get_mailbox(mailbox_id):
    with _connect() as conn:
        row = conn.execute(
            "SELECT * FROM mailbox_connections WHERE id = ?", (mailbox_id,)
        ).fetchone()
    mailbox = _mailbox_from_row(row)
    if mailbox:
        mailbox["domains"] = _load_domains(mailbox_id)
    return mailbox


def get_mailbox_by_email(email):
    email = str(email).strip().lower()
    with _connect() as conn:
        row = conn.execute(
            "SELECT * FROM mailbox_connections WHERE lower(email) = ?", (email,)
        ).fetchone()
    mailbox = _mailbox_from_row(row)
    if mailbox:
        mailbox["domains"] = _load_domains(mailbox["id"])
    return mailbox


def _mapped_domains():
    """Return domain -> mailbox_id rows (used for routing + duplicate checks)."""
    with _connect() as conn:
        rows = conn.execute(
            "SELECT domain, mailbox_id FROM mailbox_domain_mappings"
        ).fetchall()
    return {r["domain"].lower(): r["mailbox_id"] for r in rows}


# --------------------------------------------------------------------------
# Routing
# --------------------------------------------------------------------------

def normalize_domain(domain):
    """Normalize a domain string or return None if invalid."""
    if not isinstance(domain, str):
        return None
    value = domain.strip().lower().lstrip("@").strip()
    if not value or "@" in value or not _DOMAIN_RE.match(value):
        return None
    return value


def _domain_of(email):
    if "@" in email:
        return email.rsplit("@", 1)[1].lower()
    return None


def resolve_mailbox_for_term(term):
    """Resolve a search term (email or domain) to a mailbox.

    Returns (mailbox, mode, error_message):
        mailbox   - the mailbox dict or None
        mode      - 'exact' | 'domain' | 'mailbox' | None
        error     - admin-safe error message ('' when resolved)
    """
    if not isinstance(term, str) or not term.strip():
        return None, None, "Please provide an email address or domain."

    raw = term.strip().lower().lstrip("@").strip()
    if not raw:
        return None, None, "Please provide an email address or domain."

    # MODE 3: the term is a configured Outlook mailbox itself.
    direct = get_mailbox_by_email(raw)
    if direct:
        if not direct["enabled"]:
            return None, None, f"Mailbox {direct['email']} is disabled."
        return direct, "mailbox", ""

    if "@" in raw:
        if not _EMAIL_RE.match(raw):
            return None, None, "Please provide a valid email address or domain."
        domain = raw.rsplit("@", 1)[1].lower()
        mailbox = _mailbox_for_domain(domain)
        if mailbox is None:
            return None, None, "No mailbox is configured for this domain."
        if not mailbox["enabled"]:
            return None, None, f"Mailbox {mailbox['email']} is disabled."
        return mailbox, "exact", ""
    else:
        # MODE 2: domain search.
        if not _DOMAIN_RE.match(raw):
            return None, None, "Please provide a valid email address or domain."
        mailbox = _mailbox_for_domain(raw)
        if mailbox is None:
            return None, None, "No mailbox is configured for this domain."
        if not mailbox["enabled"]:
            return None, None, f"Mailbox {mailbox['email']} is disabled."
        return mailbox, "domain", ""


def _mailbox_for_domain(domain):
    domain = domain.lower()
    domains = _mapped_domains()
    if domain not in domains:
        return None
    return get_mailbox(domains[domain])


# --------------------------------------------------------------------------
# Token storage & refresh
# --------------------------------------------------------------------------

def create_or_update_mailbox(email, access_token=None, refresh_token=None, expires_in=None):
    """Create or update a mailbox connection after a successful OAuth sign-in."""
    email = str(email).strip().lower()
    now = _now_utc()
    encrypted_access = mailbox_crypto.encrypt_token(access_token)
    encrypted_refresh = mailbox_crypto.encrypt_token(refresh_token)
    expires_at = None
    if expires_in:
        expires_at = (datetime.now(timezone.utc) + timedelta(seconds=int(expires_in))).isoformat(
            timespec="seconds"
        )

    with _connect() as conn:
        row = conn.execute(
            "SELECT id FROM mailbox_connections WHERE lower(email) = ?", (email,)
        ).fetchone()
        if row:
            conn.execute(
                """UPDATE mailbox_connections
                   SET access_token_encrypted = COALESCE(?, access_token_encrypted),
                       refresh_token_encrypted = COALESCE(?, refresh_token_encrypted),
                       token_expires_at = COALESCE(?, token_expires_at),
                       status = 'online', last_error = NULL, enabled = 1,
                       updated_at = ?
                   WHERE id = ?""",
                (encrypted_access, encrypted_refresh, expires_at, now, row["id"]),
            )
            mailbox_id = row["id"]
        else:
            cursor = conn.execute(
                """INSERT INTO mailbox_connections
                   (email, provider, auth_type, access_token_encrypted,
                    refresh_token_encrypted, token_expires_at, enabled, status,
                    last_error, created_at, updated_at)
                   VALUES (?, 'microsoft', 'oauth2', ?, ?, ?, 1, 'online', NULL, ?, ?)""",
                (email, encrypted_access, encrypted_refresh, expires_at, now, now),
            )
            mailbox_id = cursor.lastrowid
    _invalidate_token_cache(mailbox_id)
    return get_mailbox(mailbox_id)


EXPORT_FORMAT = "outlook-mailboxes-v1"


def export_mailboxes():
    """Export mailboxes + domain mappings (tokens stay encrypted) as a dict."""
    items = []
    with _connect() as conn:
        rows = conn.execute("SELECT * FROM mailbox_connections ORDER BY id").fetchall()
        for row in rows:
            domains = conn.execute(
                "SELECT domain FROM mailbox_domain_mappings WHERE mailbox_id = ? ORDER BY domain",
                (row["id"],),
            ).fetchall()
            items.append({
                "email": row["email"],
                "provider": row["provider"],
                "auth_type": row["auth_type"],
                "access_token_encrypted": row["access_token_encrypted"],
                "refresh_token_encrypted": row["refresh_token_encrypted"],
                "token_expires_at": row["token_expires_at"],
                "enabled": bool(row["enabled"]),
                "domains": [d["domain"] for d in domains],
            })
    return {"format": EXPORT_FORMAT, "exported_at": _now_utc(), "mailboxes": items}


def import_mailboxes(data):
    """Merge exported mailboxes into this database. ADDITIVE ONLY.

    Existing mailboxes (matched by email) and existing domain mappings are never
    modified, overwritten or removed. Returns a summary dict.
    """
    summary = {"added": [], "skipped_mailboxes": [], "domains_added": 0, "domains_skipped": []}
    if not isinstance(data, dict) or data.get("format") != EXPORT_FORMAT:
        raise ValueError("Not a valid mailbox export file.")
    items = data.get("mailboxes")
    if not isinstance(items, list):
        raise ValueError("Not a valid mailbox export file.")

    now = _now_utc()
    with _connect() as conn:
        taken = {r["domain"].lower() for r in conn.execute(
            "SELECT domain FROM mailbox_domain_mappings").fetchall()}
        for item in items:
            if not isinstance(item, dict):
                continue
            email = str(item.get("email", "")).strip().lower()
            if not _EMAIL_RE.match(email):
                continue
            existing = conn.execute(
                "SELECT id FROM mailbox_connections WHERE lower(email) = ?", (email,)
            ).fetchone()
            if existing:
                summary["skipped_mailboxes"].append(email)
                mailbox_id = None  # never touch an existing mailbox or its domains
            else:
                cursor = conn.execute(
                    """INSERT INTO mailbox_connections
                       (email, provider, auth_type, access_token_encrypted,
                        refresh_token_encrypted, token_expires_at, enabled, status,
                        last_error, created_at, updated_at)
                       VALUES (?, 'microsoft', 'oauth2', ?, ?, ?, ?, 'offline', NULL, ?, ?)""",
                    (
                        email,
                        item.get("access_token_encrypted"),
                        item.get("refresh_token_encrypted"),
                        item.get("token_expires_at"),
                        1 if item.get("enabled", True) else 0,
                        now, now,
                    ),
                )
                mailbox_id = cursor.lastrowid
                summary["added"].append(email)
            for raw_domain in item.get("domains") or []:
                domain = normalize_domain(raw_domain)
                if not domain:
                    continue
                if mailbox_id is None or domain in taken:
                    if domain in taken:
                        summary["domains_skipped"].append(domain)
                    continue
                conn.execute(
                    """INSERT INTO mailbox_domain_mappings
                       (mailbox_id, domain, created_at, updated_at) VALUES (?, ?, ?, ?)""",
                    (mailbox_id, domain, now, now),
                )
                taken.add(domain)
                summary["domains_added"] += 1
    return summary


def _decrypt_pair(mailbox):
    with _connect() as conn:
        row = conn.execute(
            "SELECT access_token_encrypted, refresh_token_encrypted, token_expires_at "
            "FROM mailbox_connections WHERE id = ?",
            (mailbox["id"],),
        ).fetchone()
    if row is None:
        return None, None, None
    access = mailbox_crypto.decrypt_token(row["access_token_encrypted"])
    refresh = mailbox_crypto.decrypt_token(row["refresh_token_encrypted"])
    return access, refresh, row["token_expires_at"]


def _invalidate_token_cache(mailbox_id):
    with _token_cache_lock:
        _token_cache.pop(mailbox_id, None)


def get_valid_access_token(mailbox):
    """Return a usable Graph access token, refreshing when necessary."""
    mailbox_id = mailbox["id"]
    with _token_cache_lock:
        cached = _token_cache.get(mailbox_id)
    if cached:
        access_token, expires_at = cached
        if expires_at and expires_at > time.time() + 300:
            return access_token
        _invalidate_token_cache(mailbox_id)

    access_token, refresh_token, stored_expires = _decrypt_pair(mailbox)

    if access_token and stored_expires:
        try:
            expires_at = datetime.fromisoformat(stored_expires)
            if expires_at.tzinfo is None:
                expires_at = expires_at.replace(tzinfo=timezone.utc)
            if expires_at.timestamp() > time.time() + 300:
                with _token_cache_lock:
                    _token_cache[mailbox_id] = (access_token, expires_at.timestamp())
                return access_token
        except (ValueError, TypeError):
            pass

    if not refresh_token:
        raise MicrosoftMailboxAuthError(
            "No refresh token is stored for this mailbox. Reconnect it with "
            "'Sign in with Microsoft'."
        )

    try:
        token_data = microsoft_auth.refresh_access_token(refresh_token)
    except microsoft_auth.MicrosoftOAuthError as exc:
        _set_mailbox_error(mailbox_id, "Token refresh failed. Reconnect the mailbox.")
        raise MicrosoftMailboxAuthError("Token refresh failed. Reconnect the mailbox.") from exc

    new_access = token_data.get("access_token")
    new_refresh = token_data.get("refresh_token") or refresh_token
    new_expires_at = None
    if token_data.get("expires_in"):
        new_expires_at = (
            datetime.now(timezone.utc) + timedelta(seconds=int(token_data["expires_in"]))
        ).isoformat(timespec="seconds")

    _persist_tokens(mailbox_id, new_access, new_refresh, new_expires_at)
    if not new_access:
        raise MicrosoftMailboxAuthError("Microsoft returned no access token.")

    expires_ts = None
    if new_expires_at:
        try:
            expires_ts = datetime.fromisoformat(new_expires_at).timestamp()
        except (ValueError, TypeError):
            expires_ts = None
    with _token_cache_lock:
        _token_cache[mailbox_id] = (new_access, expires_ts)
    return new_access


def _persist_tokens(mailbox_id, access_token, refresh_token, expires_at):
    with _connect() as conn:
        conn.execute(
            """UPDATE mailbox_connections
               SET access_token_encrypted = ?,
                   refresh_token_encrypted = ?,
                   token_expires_at = ?,
                   updated_at = ?,
                   last_error = NULL
               WHERE id = ?""",
            (
                mailbox_crypto.encrypt_token(access_token),
                mailbox_crypto.encrypt_token(refresh_token),
                expires_at,
                _now_utc(),
                mailbox_id,
            ),
        )
    _invalidate_token_cache(mailbox_id)


def _set_mailbox_error(mailbox_id, safe_message):
    try:
        with _connect() as conn:
            conn.execute(
                """UPDATE mailbox_connections SET status = 'error',
                   last_error = ?, last_tested_at = ?, updated_at = ? WHERE id = ?""",
                (safe_message, _now_utc(), _now_utc(), mailbox_id),
            )
    except sqlite3.Error as exc:
        logger.error("Could not persist mailbox error status: %s", exc)


# --------------------------------------------------------------------------
# Connection status
# --------------------------------------------------------------------------

def test_mailbox(mailbox_id):
    """Real connection test against Microsoft Graph.

    Refreshes the token when required, validates the mailbox, and records
    status + last_tested_at. Never exposes tokens.
    """
    mailbox = get_mailbox(mailbox_id)
    if mailbox is None:
        return False, "Mailbox not found."

    with _status_lock:
        try:
            with _connect() as conn:
                conn.execute(
                    "UPDATE mailbox_connections SET status = 'testing', updated_at = ? WHERE id = ?",
                    (_now_utc(), mailbox_id),
                )
        except sqlite3.Error:
            pass

        try:
            access_token = get_valid_access_token(mailbox)
            signed_in = microsoft_graph.get_signed_in_user(access_token)
            microsoft_graph.list_inbox_messages(access_token, top=1)
        except (MicrosoftMailboxAuthError, microsoft_auth.MicrosoftOAuthError,
                microsoft_auth.MicrosoftGraphError) as exc:
            safe_message = _safe_error(str(exc))
            try:
                with _connect() as conn:
                    conn.execute(
                        """UPDATE mailbox_connections SET status = 'error',
                           last_error = ?, last_tested_at = ?, updated_at = ? WHERE id = ?""",
                        (safe_message, _now_utc(), _now_utc(), mailbox_id),
                    )
            except sqlite3.Error:
                pass
            return False, safe_message

    with _connect() as conn:
        conn.execute(
            """UPDATE mailbox_connections SET status = 'online', last_error = NULL,
               last_tested_at = ?, updated_at = ? WHERE id = ?""",
            (_now_utc(), _now_utc(), mailbox_id),
        )
    return True, f"Connected as {signed_in}."


def _safe_error(message):
    """Sanitize error text so tokens/passwords are never logged or displayed."""
    message = str(message or "").strip()
    if not message:
        return "Connection failed."
    lowered = message.lower()
    if "authorization" in lowered or "bearer" in lowered or "token" in lowered:
        return "Authentication failed. Reconnect this mailbox with 'Sign in with Microsoft'."
    return message[:400]


# --------------------------------------------------------------------------
# Domain mapping management
# --------------------------------------------------------------------------

def add_domain(mailbox_id, domain):
    """Map a domain to a mailbox. Rejects duplicates and conflicting mappings."""
    mailbox = get_mailbox(mailbox_id)
    if mailbox is None:
        return False, "Mailbox not found."
    normalized = normalize_domain(domain)
    if normalized is None:
        return False, "Invalid domain. Use a format such as example.com"
    with _connect() as conn:
        row = conn.execute(
            "SELECT mailbox_id FROM mailbox_domain_mappings WHERE lower(domain) = ?",
            (normalized,),
        ).fetchone()
        if row:
            if row["mailbox_id"] == mailbox_id:
                return False, f"@{normalized} is already mapped to this mailbox."
            other = conn.execute(
                "SELECT email FROM mailbox_connections WHERE id = ?", (row["mailbox_id"],)
            ).fetchone()
            other_email = other["email"] if other else "another mailbox"
            return False, f"@{normalized} is already mapped to {other_email}."
        now = _now_utc()
        conn.execute(
            "INSERT INTO mailbox_domain_mappings (mailbox_id, domain, created_at, updated_at) "
            "VALUES (?, ?, ?, ?)",
            (mailbox_id, normalized, now, now),
        )
    return True, f"@{normalized} mapped to {mailbox['email']}."


def remove_domain(mapping_id):
    with _connect() as conn:
        cursor = conn.execute(
            "DELETE FROM mailbox_domain_mappings WHERE id = ?", (mapping_id,)
        )
    return cursor.rowcount > 0


def remove_mailbox(mailbox_id):
    """Remove a mailbox, its domain mappings, and its stored tokens."""
    with _connect() as conn:
        conn.execute("DELETE FROM mailbox_domain_mappings WHERE mailbox_id = ?", (mailbox_id,))
        cursor = conn.execute(
            "DELETE FROM mailbox_connections WHERE id = ?", (mailbox_id,)
        )
    _invalidate_token_cache(mailbox_id)
    return cursor.rowcount > 0


# --------------------------------------------------------------------------
# Search orchestration (used by email_fetcher)
# --------------------------------------------------------------------------

def _original_recipients(message, mailbox_email):
    """Original recipient set = header recipients minus the mailbox itself."""
    return message["header_recipients"] - {mailbox_email}


def list_recent_messages(mailbox, time_threshold):
    """List recent inbox messages of a mailbox once (metadata only).

    Returns dicts with ``id``, ``received_at``, ``original_recipients``,
    ``header_recipients`` and ``to_recipients``.
    """
    access_token = get_valid_access_token(mailbox)
    messages = microsoft_graph.list_inbox_messages(access_token, top=150)
    recent = []
    for message in messages:
        if not microsoft_graph.message_is_within(message["received_at"], time_threshold):
            continue
        message["original_recipients"] = _original_recipients(message, mailbox["email"])
        recent.append(message)
    return recent


def download_message_payload(mailbox, message):
    """Download the full body payload for a single message."""
    access_token = get_valid_access_token(mailbox)
    payload = microsoft_graph.fetch_message_payload(access_token, message["id"])
    payload["received_at"] = message["received_at"]
    payload["original_recipients"] = _original_recipients(message, mailbox["email"])
    return payload


def message_matches(message, mode, value):
    """Recipient matching against the *original* recipient (never "latest")."""
    original = message.get("original_recipients") or set()
    if mode == "exact":
        return value in original
    if mode == "domain":
        return any(_domain_of(recipient) == value for recipient in original)
    if mode == "mailbox":
        # Direct mail to the mailbox: the only recipient is the mailbox.
        if original:
            return False
        mailbox_email = message.get("mailbox_email")
        envelope = message.get("to_recipients") or set()
        return mailbox_email in envelope or mailbox_email in (message.get("header_recipients") or set())
    return False


def fetch_matching_payloads(mailbox, mode, value, time_threshold):
    """Retrieve full message payloads matching a recipient criterion.

    mode: 'exact' | 'domain' | 'mailbox'
    value: normalized email / domain / mailbox email

    The *original* recipient is reconstructed from the internet headers
    (``To``, ``Delivered-To``, ``X-Original-To`` and friends) minus the mailbox
    itself, so forwarded mail is attributed to its true recipient and never to
    a random "latest" message.
    """
    messages = list_recent_messages(mailbox, time_threshold)
    for message in messages:
        message["mailbox_email"] = mailbox["email"]

    matched = [
        message for message in messages if message_matches(message, mode, value)
    ]

    payloads = []
    for message in matched:
        try:
            payloads.append(download_message_payload(mailbox, message))
        except (microsoft_auth.MicrosoftGraphError, MicrosoftMailboxAuthError) as exc:
            logger.warning("Could not fetch message %s: %s", message["id"], exc)
    return payloads


class MicrosoftMailboxAuthError(Exception):
    pass


# Keep old public name stable for the routing layer.
MailboxAuthError = MicrosoftMailboxAuthError