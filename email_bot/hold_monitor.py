"""Netflix "payment on hold" monitor.

Scans every connected Outlook mailbox for emails whose subject matches one of
the configured *hold subjects*. Mailboxes that contain such an email are listed
under the "Hold" category together with the date the check was made.

A full scan of all mailboxes runs automatically once every 24 hours (see
``start_scheduler``) and can also be triggered manually from the Info page.
"""

import json
import os
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone

import requests

from email_bot import hold_rules, mailbox_manager, microsoft_auth, microsoft_graph
from email_bot.config import SQLITE_DB_PATH, logger

DB_PATH = SQLITE_DB_PATH

CHECK_INTERVAL_HOURS = float(os.environ.get("HOLD_CHECK_INTERVAL_HOURS", "24"))
MAX_WORKERS = int(os.environ.get("HOLD_CHECK_WORKERS", "20"))
PAGE_SIZE = 250
MAX_PAGES = int(os.environ.get("HOLD_CHECK_MAX_PAGES", "20"))  # up to 5000 newest mails / mailbox
INCREMENTAL_OVERLAP_HOURS = 24
RULES_VERSION = "2"  # bump when hold/country detection changes
DEFAULT_LOOKBACK_DAYS = 30
STALE_RUN_HOURS = 3
MAX_SEEN_PER_MAILBOX = 25

SCHEMA = """
CREATE TABLE IF NOT EXISTS hold_settings (
    key TEXT PRIMARY KEY,
    value TEXT
);
CREATE TABLE IF NOT EXISTS hold_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    status TEXT NOT NULL DEFAULT 'running',
    trigger_type TEXT NOT NULL DEFAULT 'auto',
    total INTEGER NOT NULL DEFAULT 0,
    checked INTEGER NOT NULL DEFAULT 0,
    holds_found INTEGER NOT NULL DEFAULT 0,
    errors INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS hold_mailbox_checks (
    mailbox_id INTEGER PRIMARY KEY,
    mailbox_email TEXT,
    last_checked_at TEXT,
    result TEXT,
    error TEXT
);
CREATE TABLE IF NOT EXISTS hold_accounts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    mailbox_id INTEGER NOT NULL,
    mailbox_email TEXT NOT NULL,
    netflix_email TEXT,
    subject TEXT,
    message_id TEXT NOT NULL,
    received_at TEXT,
    first_detected_at TEXT NOT NULL,
    last_checked_at TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'hold',
    cleared_at TEXT,
    UNIQUE(mailbox_id, message_id)
);
CREATE INDEX IF NOT EXISTS idx_hold_accounts_status ON hold_accounts(status);
CREATE TABLE IF NOT EXISTS hold_seen_subjects (
    subject_norm TEXT PRIMARY KEY,
    subject TEXT NOT NULL,
    mailbox_count INTEGER NOT NULL DEFAULT 0,
    last_seen_at TEXT NOT NULL,
    dismissed INTEGER NOT NULL DEFAULT 0
);
"""

_scheduler_started = False
_scheduler_lock = threading.Lock()
_run_lock = threading.Lock()


def _now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _connect():
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    return conn


def init_schema():
    try:
        with _connect() as conn:
            conn.executescript(SCHEMA)
            existing = {row[1] for row in conn.execute("PRAGMA table_info(hold_accounts)")}
            for column, ddl in (
                ("match_type", "TEXT"),
                ("country_code", "TEXT"),
                ("country_source", "TEXT"),
            ):
                if column not in existing:
                    conn.execute(f"ALTER TABLE hold_accounts ADD COLUMN {column} {ddl}")
            row = conn.execute("SELECT value FROM hold_settings WHERE key = 'rules_version'").fetchone()
            if not row or row[0] != RULES_VERSION:
                # Detection rules changed: the next check re-reads everything.
                conn.execute(
                    "INSERT INTO hold_settings(key, value) VALUES ('needs_full', '1') "
                    "ON CONFLICT(key) DO UPDATE SET value = '1'"
                )
                conn.execute(
                    "INSERT INTO hold_settings(key, value) VALUES ('rules_version', ?) "
                    "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                    (RULES_VERSION,),
                )
        return True
    except sqlite3.Error as exc:
        logger.error("Could not initialize hold monitor schema: %s", exc)
        return False


# --------------------------------------------------------------------------
# Settings
# --------------------------------------------------------------------------

def _get_setting(key, default=None):
    with _connect() as conn:
        row = conn.execute("SELECT value FROM hold_settings WHERE key = ?", (key,)).fetchone()
    return row["value"] if row else default


def _set_setting(key, value):
    with _connect() as conn:
        conn.execute(
            "INSERT INTO hold_settings(key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )


def get_builtin_subjects():
    return list(hold_rules.BUILTIN_SUBJECTS)


def get_subjects():
    """Extra subjects added by the admin (on top of the built-in ones)."""
    raw = _get_setting("subjects", "[]")
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        data = []
    return [str(s).strip() for s in data if str(s).strip()]


def get_all_subjects():
    return get_builtin_subjects() + get_subjects()


def _needles():
    return [hold_rules.normalize(s) for s in get_all_subjects() if hold_rules.normalize(s)]


def set_subjects(subjects):
    cleaned = []
    seen = {hold_rules.normalize(s) for s in hold_rules.BUILTIN_SUBJECTS}
    for subject in subjects:
        subject = " ".join(str(subject).split())
        key = hold_rules.normalize(subject)
        if subject and key not in seen:
            seen.add(key)
            cleaned.append(subject)
    if cleaned != get_subjects():
        _set_setting("needs_full", "1")  # new subjects must be applied to already-seen mail
    _set_setting("subjects", json.dumps(cleaned))
    return cleaned


def add_subject(subject):
    return set_subjects(get_subjects() + [subject])


def get_lookback_days():
    try:
        return max(1, min(int(_get_setting("lookback_days", DEFAULT_LOOKBACK_DAYS)), 365))
    except (TypeError, ValueError):
        return DEFAULT_LOOKBACK_DAYS


def set_lookback_days(days):
    days = max(1, min(int(days), 365))
    if days != get_lookback_days():
        _set_setting("needs_full", "1")
    _set_setting("lookback_days", str(days))


# --------------------------------------------------------------------------
# Graph helpers
# --------------------------------------------------------------------------

_thread_local = threading.local()


def _session():
    """One pooled HTTP session per worker thread (re-uses TLS connections)."""
    session = getattr(_thread_local, "session", None)
    if session is None:
        session = requests.Session()
        _thread_local.session = session
    return session


def _graph_get(token, path_or_url, params=None):
    """GET against Microsoft Graph with throttling (429 / Retry-After) handling.

    ``path_or_url`` is either a path below the Graph base URL or a full
    ``@odata.nextLink`` URL.
    """
    url = path_or_url if path_or_url.startswith("http") else f"{microsoft_auth.GRAPH_BASE}{path_or_url}"
    headers = {"Authorization": f"Bearer {token}"}
    last_error = None
    for attempt in range(5):
        try:
            response = _session().get(url, headers=headers, params=params, timeout=30)
        except requests.RequestException as exc:
            last_error = f"network error: {exc}"
            time.sleep(2 * (attempt + 1))
            continue
        if response.status_code in (429, 502, 503, 504):
            try:
                wait = float(response.headers.get("Retry-After", 0))
            except ValueError:
                wait = 0
            last_error = f"HTTP {response.status_code}"
            time.sleep(min(max(wait, 2 * (attempt + 1)), 60))
            continue
        if response.status_code >= 400:
            try:
                err = response.json().get("error", {})
                message = err.get("message") or err.get("code") or response.text[:200]
            except ValueError:
                message = response.text[:200]
            raise microsoft_auth.MicrosoftGraphError(
                f"Microsoft Graph request failed (HTTP {response.status_code}): {message}"
            )
        try:
            return response.json()
        except ValueError:
            return {}
    raise microsoft_auth.MicrosoftGraphError(f"Microsoft Graph request failed ({last_error})")


def _message_details(token, message_id, mailbox_email):
    """Return (recipients, body, text) of a message.

    ``recipients`` is the original recipient(s) = the Netflix account email.
    ``body`` is the raw body and ``text`` its plain-text form, both used to
    read the account country from the Netflix footer.
    """
    try:
        data = _graph_get(
            token,
            f"/me/messages/{message_id}",
            params={"$select": "id,toRecipients,internetMessageHeaders,body"},
        )
    except microsoft_auth.MicrosoftGraphError:
        return [], "", ""
    candidates = microsoft_graph.header_recipients(data.get("internetMessageHeaders") or [])
    candidates.discard(mailbox_email)
    if not candidates:
        for entry in data.get("toRecipients") or []:
            addr = (entry.get("emailAddress") or {}).get("address", "").strip().lower()
            if addr:
                candidates.add(addr)
    body_obj = data.get("body") or {}
    body = body_obj.get("content") or ""
    # Same HTML -> text conversion the Login Code lookup uses.
    text = microsoft_graph._html_to_text(body) if body_obj.get("contentType") == "html" else body
    if not hold_rules.account_region_from_footer(text, body):
        # Forwarded-as-attachment mail: read nested messages like the Login Code lookup does.
        try:
            payload = microsoft_graph.fetch_message_payload(token, message_id)
            text = payload.get("text") or text
            body = body + "\n" + (payload.get("html") or "")
        except Exception as exc:  # noqa: BLE001
            logger.debug("Nested message read failed for %s: %s", message_id, exc)
    return sorted(candidates), body, text


def _scan_mailbox(mailbox, needles, since_iso):
    """Scan one mailbox.

    Returns ``(matches, seen)``: ``matches`` are hold emails; ``seen`` maps
    normalized subject -> subject for Netflix-sent mails that were *not* hold
    emails (so the admin can review / add new-language subjects).
    """
    token = mailbox_manager.get_valid_access_token(mailbox)
    matches = []
    seen = {}
    url = "/me/mailFolders/inbox/messages"
    params = {
        "$top": PAGE_SIZE,
        "$select": "id,subject,receivedDateTime,from",
        "$filter": f"receivedDateTime ge {since_iso}",
        "$orderby": "receivedDateTime desc",
    }
    for _page in range(MAX_PAGES):
        data = _graph_get(token, url, params=params)
        batch = data.get("value") or []
        for message in batch:
            subject = message.get("subject") or ""
            sender = ((message.get("from") or {}).get("emailAddress") or {}).get("address", "")
            kind = hold_rules.classify(subject, sender, needles)
            if kind:
                matches.append({
                    "id": message.get("id"),
                    "subject": subject,
                    "received_at": message.get("receivedDateTime"),
                    "match_type": kind,
                })
            elif hold_rules.is_netflix_sender(sender) and len(seen) < MAX_SEEN_PER_MAILBOX:
                seen.setdefault(hold_rules.normalize(subject), subject)
        url = data.get("@odata.nextLink")
        params = None  # nextLink already carries the query
        if not url:
            break
    for match in matches:
        recipients, body, text = _message_details(token, match["id"], mailbox["email"])
        match["netflix_email"] = ", ".join(recipients) if recipients else mailbox["email"]
        match["country_code"], match["country_source"] = hold_rules.detect_country(match["subject"], body, text)
    return matches, seen


# --------------------------------------------------------------------------
# Run orchestration
# --------------------------------------------------------------------------

def _claim_run(trigger_type):
    """Atomically register a new run. Returns run id, or None if one is active."""
    stale_before = (datetime.now(timezone.utc) - timedelta(hours=STALE_RUN_HOURS)).isoformat(timespec="seconds")
    conn = sqlite3.connect(DB_PATH, timeout=30, isolation_level=None)
    try:
        conn.execute("BEGIN IMMEDIATE")
        active = conn.execute(
            "SELECT 1 FROM hold_runs WHERE status = 'running' AND started_at > ?", (stale_before,)
        ).fetchone()
        if active:
            conn.execute("ROLLBACK")
            return None
        conn.execute("UPDATE hold_runs SET status = 'failed' WHERE status = 'running'")
        cur = conn.execute(
            "INSERT INTO hold_runs(started_at, status, trigger_type) VALUES (?, 'running', ?)",
            (_now(), trigger_type),
        )
        run_id = cur.lastrowid
        conn.execute("COMMIT")
        return run_id
    except sqlite3.Error as exc:
        logger.error("Could not claim hold-check run: %s", exc)
        try:
            conn.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        return None
    finally:
        conn.close()


def run_check(trigger_type="auto", full=False, run_id=None):
    """Scan all enabled mailboxes. Returns a run summary or None.

    ``full=False`` (quick) only looks at mail that arrived since each
    mailbox's previous successful check. A mailbox that has never been
    checked, or any run after the subjects/lookback changed, is scanned in
    full automatically. ``full=True`` forces a complete re-scan.
    """
    needles = _needles()
    if not needles:
        return None
    with _run_lock:
        if run_id is None:
            run_id = _claim_run(trigger_type)
        if run_id is None:
            return None
        try:
            return _execute_run(run_id, needles, full)
        except Exception:  # pragma: no cover - safety net
            logger.exception("Hold check run %s crashed", run_id)
            with _connect() as conn:
                conn.execute(
                    "UPDATE hold_runs SET status = 'failed', finished_at = ? WHERE id = ?",
                    (_now(), run_id),
                )
            return None


def _fmt(dt):
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def _since_for(mailbox_id, previous, lookback_cutoff_dt, force_full):
    """Start of the time window (ISO string) to scan for one mailbox, and whether it is a full scan."""
    prev = previous.get(mailbox_id)
    if force_full or not prev or prev["result"] not in ("ok", "hold") or not prev["last_checked_at"]:
        return _fmt(lookback_cutoff_dt), True
    try:
        last = datetime.fromisoformat(prev["last_checked_at"])
    except ValueError:
        return _fmt(lookback_cutoff_dt), True
    if last.tzinfo is None:
        last = last.replace(tzinfo=timezone.utc)
    since = max(last - timedelta(hours=INCREMENTAL_OVERLAP_HOURS), lookback_cutoff_dt)
    return _fmt(since), False


def _execute_run(run_id, needles, full=False):
    started = _now()
    lookback_cutoff_dt = datetime.now(timezone.utc) - timedelta(days=get_lookback_days())
    lookback_cutoff = _fmt(lookback_cutoff_dt)
    force_full = bool(full) or _get_setting("needs_full", "0") == "1"
    mailboxes = [m for m in mailbox_manager.list_mailboxes() if m.get("enabled")]
    with _connect() as conn:
        conn.execute("UPDATE hold_runs SET total = ? WHERE id = ?", (len(mailboxes), run_id))
        previous = {
            row["mailbox_id"]: dict(row)
            for row in conn.execute("SELECT mailbox_id, last_checked_at, result FROM hold_mailbox_checks")
        }
        if force_full:
            conn.execute("UPDATE hold_seen_subjects SET mailbox_count = 0")
            conn.execute(
                "DELETE FROM hold_seen_subjects WHERE last_seen_at < ? AND dismissed = 0",
                ((datetime.now(timezone.utc) - timedelta(days=60)).isoformat(timespec="seconds"),),
            )
    plan = {mb["id"]: _since_for(mb["id"], previous, lookback_cutoff_dt, force_full) for mb in mailboxes}
    full_count = sum(1 for _since, is_full in plan.values() if is_full)
    logger.info(
        "Hold check run %s started: %d mailboxes (%d full scans, %d quick), workers=%d",
        run_id, len(mailboxes), full_count, len(mailboxes) - full_count, MAX_WORKERS,
    )

    checked = errors = 0
    with ThreadPoolExecutor(max_workers=max(1, MAX_WORKERS)) as pool:
        futures = {
            pool.submit(_scan_mailbox, mb, needles, plan[mb["id"]][0]): mb for mb in mailboxes
        }
        for future in as_completed(futures):
            mailbox = futures[future]
            is_full_scan = plan[mailbox["id"]][1]
            now = _now()
            try:
                matches, seen = future.result()
            except Exception as exc:  # noqa: BLE001 - one bad mailbox must not stop the run
                errors += 1
                message = str(exc)[:300]
                logger.warning("Hold check failed for %s: %s", mailbox["email"], message)
                with _connect() as conn:
                    conn.execute(
                        "INSERT INTO hold_mailbox_checks(mailbox_id, mailbox_email, last_checked_at, result, error) "
                        "VALUES (?, ?, ?, 'error', ?) ON CONFLICT(mailbox_id) DO UPDATE SET "
                        "mailbox_email = excluded.mailbox_email, last_checked_at = excluded.last_checked_at, "
                        "result = 'error', error = excluded.error",
                        (mailbox["id"], mailbox["email"], now, message),
                    )
                    conn.execute(
                        "UPDATE hold_runs SET checked = ?, errors = ? WHERE id = ?", (checked, errors, run_id)
                    )
                continue

            checked += 1
            with _connect() as conn:
                for match in matches:
                    conn.execute(
                        "INSERT INTO hold_accounts(mailbox_id, mailbox_email, netflix_email, subject, message_id, "
                        "received_at, first_detected_at, last_checked_at, status, match_type, country_code, "
                        "country_source) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'hold', ?, ?, ?) "
                        "ON CONFLICT(mailbox_id, message_id) DO UPDATE SET "
                        "last_checked_at = excluded.last_checked_at, status = 'hold', cleared_at = NULL, "
                        "netflix_email = excluded.netflix_email, subject = excluded.subject, "
                        "match_type = excluded.match_type, country_code = excluded.country_code, "
                        "country_source = excluded.country_source",
                        (mailbox["id"], mailbox["email"], match["netflix_email"], match["subject"],
                         match["id"], match["received_at"], now, now, match.get("match_type"),
                         match.get("country_code"), match.get("country_source")),
                    )
                for norm, subject in seen.items():
                    if is_full_scan:
                        conn.execute(
                            "INSERT INTO hold_seen_subjects(subject_norm, subject, mailbox_count, last_seen_at) "
                            "VALUES (?, ?, 1, ?) ON CONFLICT(subject_norm) DO UPDATE SET "
                            "mailbox_count = mailbox_count + 1, last_seen_at = excluded.last_seen_at",
                            (norm, subject, now),
                        )
                    else:  # quick scan: only make sure it is listed, never inflate the count
                        conn.execute(
                            "INSERT INTO hold_seen_subjects(subject_norm, subject, mailbox_count, last_seen_at) "
                            "VALUES (?, ?, 1, ?) ON CONFLICT(subject_norm) DO UPDATE SET "
                            "mailbox_count = MAX(mailbox_count, 1), last_seen_at = excluded.last_seen_at",
                            (norm, subject, now),
                        )
                if is_full_scan:
                    # A full scan saw the whole window: entries no longer found are cleared.
                    conn.execute(
                        "UPDATE hold_accounts SET status = 'cleared', cleared_at = ?, last_checked_at = ? "
                        "WHERE mailbox_id = ? AND status = 'hold' AND last_checked_at < ?",
                        (now, now, mailbox["id"], started),
                    )
                else:
                    # A quick scan only sees new mail: entries that aged out of the window are cleared.
                    conn.execute(
                        "UPDATE hold_accounts SET status = 'cleared', cleared_at = ?, last_checked_at = ? "
                        "WHERE mailbox_id = ? AND status = 'hold' AND received_at < ?",
                        (now, now, mailbox["id"], lookback_cutoff),
                    )
                    conn.execute(
                        "UPDATE hold_accounts SET last_checked_at = ? WHERE mailbox_id = ? AND status = 'hold'",
                        (now, mailbox["id"]),
                    )
                still_hold = conn.execute(
                    "SELECT 1 FROM hold_accounts WHERE mailbox_id = ? AND status = 'hold' LIMIT 1",
                    (mailbox["id"],),
                ).fetchone()
                conn.execute(
                    "INSERT INTO hold_mailbox_checks(mailbox_id, mailbox_email, last_checked_at, result, error) "
                    "VALUES (?, ?, ?, ?, NULL) ON CONFLICT(mailbox_id) DO UPDATE SET "
                    "mailbox_email = excluded.mailbox_email, last_checked_at = excluded.last_checked_at, "
                    "result = excluded.result, error = NULL",
                    (mailbox["id"], mailbox["email"], now, "hold" if still_hold else "ok"),
                )
                conn.execute(
                    "UPDATE hold_runs SET checked = ?, errors = ? WHERE id = ?", (checked, errors, run_id)
                )

    with _connect() as conn:
        holds = conn.execute(
            "SELECT COUNT(DISTINCT mailbox_id) FROM hold_accounts WHERE status = 'hold'"
        ).fetchone()[0]
        conn.execute(
            "UPDATE hold_runs SET status = 'done', finished_at = ?, checked = ?, errors = ?, holds_found = ? "
            "WHERE id = ?",
            (_now(), checked, errors, holds, run_id),
        )
    if force_full and errors == 0:
        _set_setting("needs_full", "0")
    logger.info("Hold check run %s finished: %d checked, %d mailboxes on hold, %d errors", run_id, checked, holds, errors)
    return {"run_id": run_id, "checked": checked, "holds": holds, "errors": errors}


def run_check_async(trigger_type="manual", full=False):
    """Start a scan in a background thread.

    The run is registered *before* returning, so the UI immediately shows it
    as running. Returns False if a scan is already running.
    """
    if not get_all_subjects():
        return False
    run_id = _claim_run(trigger_type)
    if run_id is None:
        return False
    threading.Thread(
        target=run_check, kwargs={"trigger_type": trigger_type, "full": full, "run_id": run_id},
        daemon=True, name="hold-check",
    ).start()
    return True


# --------------------------------------------------------------------------
# Queries for the UI
# --------------------------------------------------------------------------

def get_status():
    with _connect() as conn:
        last_done = conn.execute(
            "SELECT * FROM hold_runs WHERE status = 'done' ORDER BY id DESC LIMIT 1"
        ).fetchone()
        stale_before = (datetime.now(timezone.utc) - timedelta(hours=STALE_RUN_HOURS)).isoformat(timespec="seconds")
        running = conn.execute(
            "SELECT * FROM hold_runs WHERE status = 'running' AND started_at > ? ORDER BY id DESC LIMIT 1",
            (stale_before,),
        ).fetchone()
        mailbox_count = conn.execute(
            "SELECT COUNT(*) FROM mailbox_connections WHERE enabled = 1"
        ).fetchone()[0]
        errored = conn.execute(
            "SELECT COUNT(*) FROM hold_mailbox_checks WHERE result = 'error'"
        ).fetchone()[0]
        on_hold = conn.execute(
            "SELECT COUNT(DISTINCT mailbox_id) FROM hold_accounts WHERE status = 'hold'"
        ).fetchone()[0]
    next_run = None
    if last_done:
        try:
            started = datetime.fromisoformat(last_done["started_at"])
            next_run = (started + timedelta(hours=CHECK_INTERVAL_HOURS)).isoformat(timespec="seconds")
        except ValueError:
            pass
    return {
        "running": dict(running) if running else None,
        "last_run": dict(last_done) if last_done else None,
        "next_run": next_run,
        "mailbox_count": mailbox_count,
        "errored_count": errored,
        "hold_count": on_hold,
    }


def list_hold_accounts():
    with _connect() as conn:
        rows = conn.execute(
            "SELECT * FROM hold_accounts WHERE status = 'hold' ORDER BY received_at DESC"
        ).fetchall()
    return [dict(r) for r in rows]


def list_seen_subjects(limit=50):
    """Netflix-sent subjects seen in the last scan that are not treated as hold."""
    needles = _needles()
    with _connect() as conn:
        rows = conn.execute(
            "SELECT * FROM hold_seen_subjects WHERE dismissed = 0 AND mailbox_count > 0 "
            "ORDER BY mailbox_count DESC, last_seen_at DESC"
        ).fetchall()
    result = []
    for row in rows:
        if hold_rules.classify(row["subject"], "x@netflix.com", needles):
            continue
        result.append(dict(row))
        if len(result) >= limit:
            break
    return result


def dismiss_seen_subject(subject):
    with _connect() as conn:
        conn.execute(
            "UPDATE hold_seen_subjects SET dismissed = 1 WHERE subject_norm = ?",
            (hold_rules.normalize(subject),),
        )


def list_recently_cleared(limit=50):
    with _connect() as conn:
        rows = conn.execute(
            "SELECT * FROM hold_accounts WHERE status = 'cleared' ORDER BY cleared_at DESC LIMIT ?",
            (limit,),
        ).fetchall()
    return [dict(r) for r in rows]


def list_check_errors():
    with _connect() as conn:
        rows = conn.execute(
            "SELECT * FROM hold_mailbox_checks WHERE result = 'error' ORDER BY mailbox_email"
        ).fetchall()
    return [dict(r) for r in rows]


# --------------------------------------------------------------------------
# Daily scheduler
# --------------------------------------------------------------------------

def _due():
    status = get_status()
    if status["running"]:
        return False
    last = status["last_run"]
    if not last:
        return True
    try:
        started = datetime.fromisoformat(last["started_at"])
    except ValueError:
        return True
    return datetime.now(timezone.utc) - started >= timedelta(hours=CHECK_INTERVAL_HOURS)


def _scheduler_loop():
    time.sleep(30)  # let the web app finish booting
    while True:
        try:
            if get_all_subjects() and _due():
                run_check("auto")
        except Exception:  # noqa: BLE001
            logger.exception("Hold scheduler iteration failed")
        time.sleep(300)


def start_scheduler():
    """Start the background thread that runs a full check every 24 hours."""
    global _scheduler_started
    if os.environ.get("HOLD_CHECK_ENABLED", "true").strip().lower() in {"0", "false", "no", "off"}:
        logger.info("Hold monitor scheduler disabled via HOLD_CHECK_ENABLED.")
        return
    with _scheduler_lock:
        if _scheduler_started:
            return
        _scheduler_started = True
    threading.Thread(target=_scheduler_loop, daemon=True, name="hold-scheduler").start()
    logger.info("Hold monitor scheduler started (every %.0f h).", CHECK_INTERVAL_HOURS)
