"""Tier 2 Assisted Password Reset CSV builder (Telegram bot).

Takes pasted reset links / emails plus a new password and produces a CSV in the
format expected by the reset setter bot::

    reset_link,country_code,new_password

Country code resolution order:
    1. Explicit country code on the line (e.g. ``<link> IN MyPass99``)
    2. The account region extracted from the matching email's SRC footer
       (searched across the connected Outlook mailboxes in the database)
    3. ``US`` (the reset bot's default)

Supports three input shapes per line:
    * ``<reset_link> [CC] <password>``
    * ``<email> [CC] <password>``  (fetches the reset link + region from mailboxes)
    * a global ``password: <value>`` line applied to every row without its own

Also falls back to raw forwarded email text (Netflix SRC footer + reset link).
"""

import io
import os
import re
import csv
import json
import threading
from datetime import datetime, timedelta, timezone

from email_bot.config import logger, bot, ADMIN_ID, DATA_DIR
from email_bot import mailbox_manager, extractors
from email_bot.utils import clean_url
from email_bot.permissions import is_admin, is_super_admin

# Netflix reset link: https://www.netflix.com/password?nftoken=... (and clone domains)
_RESET_LINK_RE = re.compile(r'https?://\S*password\?[^\s"\'<>)\]]+', re.IGNORECASE)
_EMAIL_RE = re.compile(r'[a-zA-Z0-9._%+\-]+@[a-zA-Z0-9.\-]+\.[a-zA-Z]{2,}')

_PASSWORD_KEYWORDS = ("password:", "pass:", "pass-", "pw:", "new_password:", "new password:", "newpassword:", "new password -")

DEFAULT_COUNTRY = "US"
RESET_WINDOW_HOURS = 1
# No time limit for country-code lookups: scan the latest inbox messages
# regardless of age so an account with an older Netflix email still resolves.
_CC_ALL_TIME = datetime.min.replace(tzinfo=timezone.utc)

ALLOWED_FILE = os.path.join(DATA_DIR, "reset_bot_allowed.json")
ALLOWED_USERS = set()


def _load_allowed():
    global ALLOWED_USERS
    try:
        with open(ALLOWED_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, list):
            ALLOWED_USERS = {int(x) for x in data if str(x).strip().lstrip("-").isdigit()}
        else:
            ALLOWED_USERS = set()
    except Exception:
        ALLOWED_USERS = set()


def _save_allowed():
    try:
        with open(ALLOWED_FILE, "w", encoding="utf-8") as f:
            json.dump(sorted(ALLOWED_USERS), f)
    except Exception as exc:
        logger.error("reset_csv_bot: could not save allowed users: %s", exc)


def can_use(user_id):
    return is_admin(user_id) or user_id in ALLOWED_USERS


def add_allowed(user_id):
    ALLOWED_USERS.add(user_id)
    _save_allowed()


def remove_allowed(user_id):
    if user_id in ALLOWED_USERS:
        ALLOWED_USERS.discard(user_id)
        _save_allowed()
        return True
    return False


_load_allowed()


# --------------------------------------------------------------------------
# Parsing helpers
# --------------------------------------------------------------------------

def _is_country_code(token):
    if not token:
        return False
    return token.upper() in extractors.FLAG_EMOJIS


def _split_tokens(text):
    return [t for t in re.split(r'[\s,;|]+', (text or '')) if t]


def _parse_credentials(remaining_text):
    """Return (country_code, password) from tokens that follow a link/email."""
    tokens = _split_tokens(remaining_text)
    cleaned = []
    for t in tokens:
        low = t.lower()
        if low in _PASSWORD_KEYWORDS:
            continue
        for kw in ("password:", "pass:", "pass-", "pw:", "new_password:", "newpassword:"):
            if low.startswith(kw) and len(t) > len(kw):
                t = t[len(kw):]
                break
        cleaned.append(t)

    if not cleaned:
        return None, None
    password = cleaned[-1]
    country = None
    for t in cleaned[:-1]:
        if _is_country_code(t):
            country = t.upper()
            break
    return country, password


# --------------------------------------------------------------------------
# Mailbox-backed lookups
# --------------------------------------------------------------------------

def _link_token(link):
    m = re.search(r'[?&](?:nftoken|token|code)=([^&\s]+)', link, re.IGNORECASE)
    return m.group(1) if m else None


def _reset_threshold():
    return datetime.now(timezone.utc) - timedelta(hours=RESET_WINDOW_HOURS)


def find_region_for_link(link):
    """Search connected mailboxes for an email containing this reset link and
    return its account region code, or None when not found."""
    link_clean = clean_url(link)
    token = _link_token(link_clean)
    threshold = _reset_threshold()
    try:
        mailboxes = mailbox_manager.list_mailboxes()
    except Exception as exc:
        logger.warning("reset_csv_bot: could not list mailboxes: %s", exc)
        return None

    for mailbox in mailboxes:
        if not mailbox.get("enabled"):
            continue
        try:
            messages = mailbox_manager.list_recent_messages(mailbox, threshold)
        except Exception as exc:
            logger.warning("reset_csv_bot: listing failed for %s: %s", mailbox.get("email"), exc)
            continue
        for message in messages:
            try:
                payload = mailbox_manager.download_message_payload(mailbox, message)
            except Exception:
                continue
            body = payload.get("text") or ""
            if token and token in body:
                region = extractors.extract_account_region(body)
                if region:
                    return region
            elif link_clean and link_clean in body:
                region = extractors.extract_account_region(body)
                if region:
                    return region
    return None


def lookup_reset_for_email(email):
    """Return (reset_link, region, error) for an account email address."""
    try:
        mailbox, mode, error = mailbox_manager.resolve_mailbox_for_term(email)
    except Exception as exc:
        logger.warning("reset_csv_bot: resolve failed for %s: %s", email, exc)
        return None, None, "Mailbox lookup failed."
    if mailbox is None:
        return None, None, error or "No mailbox configured for this address."
    threshold = _reset_threshold()
    try:
        payloads = mailbox_manager.fetch_matching_payloads(mailbox, mode, email.strip().lower(), threshold)
    except Exception as exc:
        return None, None, f"Mailbox error: {exc}"
    for payload in payloads:
        body = payload.get("text") or ""
        link = extractors.extract_reset_link(body)
        if link != "No reset link found.":
            region = extractors.extract_account_region(body)
            return link, region, None
    return None, None, "No reset email found for this address."


def resolve_countries_for_emails(emails):
    """Resolve Netflix country codes for many emails efficiently.

    Emails are grouped by mailbox so each mailbox's inbox is listed only once,
    then every email is matched against that single list. Returns
    ``{email: (region|None, error|None)}``.
    """
    results = {}
    groups = {}
    for email in emails:
        try:
            mailbox, mode, error = mailbox_manager.resolve_mailbox_for_term(email)
        except Exception as exc:
            logger.warning("reset_csv_bot: cc resolve failed for %s: %s", email, exc)
            results[email] = (None, "Mailbox lookup failed.")
            continue
        if mailbox is None:
            results[email] = (None, error or "No mailbox configured for this address.")
            continue
        groups.setdefault(mailbox["id"], {"mailbox": mailbox, "emails": []})
        groups[mailbox["id"]]["emails"].append((email, mode))

    for _mailbox_id, group in groups.items():
        mailbox = group["mailbox"]
        try:
            messages = mailbox_manager.list_recent_messages(mailbox, _CC_ALL_TIME)
            for message in messages:
                message["mailbox_email"] = mailbox["email"]
        except Exception as exc:
            logger.warning("reset_csv_bot: cc listing failed for %s: %s", mailbox.get("email"), exc)
            for email, _mode in group["emails"]:
                results[email] = (None, f"Mailbox error: {exc}")
            continue

        for email, mode in group["emails"]:
            matched = [
                message for message in messages
                if mailbox_manager.message_matches(message, mode, email.lower())
            ]
            region = None
            error = None
            for message in matched:
                try:
                    payload = mailbox_manager.download_message_payload(mailbox, message)
                except Exception as exc:
                    error = f"Mailbox error: {exc}"
                    break
                body = payload.get("text") or ""
                region = extractors.extract_account_region(body)
                if region:
                    break
            if region:
                results[email] = (region, None)
            elif error:
                results[email] = (None, error)
            else:
                results[email] = (None, "No Netflix email found for this address.")

    return results


# --------------------------------------------------------------------------
# Input parsing -> rows
# --------------------------------------------------------------------------

def parse_reset_input(text):
    """Parse a message into a list of request dicts plus warnings.

    Each request: {"kind": "link"|"email", "value": str, "country": str|None,
                   "password": str|None, "raw_region": str|None}
    """
    text = (text or "").strip()
    if not text:
        return [], [], None

    requests = []
    global_password = None
    warnings = []

    has_src = "SRC:" in text or "src:" in text
    text_region = extractors.extract_account_region(text) if has_src else None

    lines = text.splitlines()
    for raw_line in lines:
        line = raw_line.strip()
        if not line:
            continue

        lower = line.lower()
        if lower.startswith(_PASSWORD_KEYWORDS):
            global_password = line.split(":", 1)[-1].strip() if ":" in line else line.split(None, 1)[-1].strip()
            if not global_password:
                warnings.append(f"Ignored empty global password line: {raw_line!r}")
            continue

        link_match = _RESET_LINK_RE.search(line)
        email_match = _EMAIL_RE.search(line)

        if link_match:
            link = clean_url(link_match.group(0))
            remaining = line.replace(link_match.group(0), " ", 1)
            country, password = _parse_credentials(remaining)
            requests.append({"kind": "link", "value": link, "country": country,
                             "password": password, "raw_region": None})
        elif email_match and not has_src:
            email = email_match.group(0)
            remaining = line.replace(email_match.group(0), " ", 1)
            country, password = _parse_credentials(remaining)
            requests.append({"kind": "email", "value": email, "country": country,
                             "password": password, "raw_region": None})
        elif not has_src:
            # A single-token line that is not an email/link/country code is
            # treated as the shared password for all rows (e.g. "winter@99").
            tokens = _split_tokens(line)
            if len(tokens) == 1 and not _is_country_code(tokens[0]):
                global_password = tokens[0]
            else:
                warnings.append(f"Skipped unrecognized line: {raw_line!r}")

    # Raw forwarded email: if the whole text carries a Netflix SRC footer, use
    # its region for a single link row that has no explicit country.
    if has_src and text_region:
        unresolved_links = [q for q in requests if q["kind"] == "link" and not q["country"]]
        if len(unresolved_links) == 1:
            unresolved_links[0]["raw_region"] = text_region

    return requests, warnings, global_password


def _retry_line(email, country, password):
    """Format a failed email request so it can be copy-pasted straight back."""
    parts = [email]
    if country:
        parts.append(country)
    parts.append(password)
    return " ".join(parts)


def resolve_requests(requests, global_password, progress_cb=None):
    """Resolve every request into final CSV rows, collecting warnings.

    Returns ``(rows, warnings, retry_lines)`` where ``retry_lines`` holds the
    failed email requests formatted so they can be copy-pasted back to the bot.

    ``progress_cb`` is called with the number of requests processed so far.
    """
    rows = []
    warnings = []
    retry_lines = []
    processed = 0
    for req in requests:
        try:
            password = req["password"] or global_password
            if not password:
                warnings.append(f"No password for {req['value']} (and no global password). Skipped.")
                continue

            link = None
            country = req["country"]

            if req["kind"] == "link":
                link = req["value"]
                if not country:
                    country = req["raw_region"] or find_region_for_link(link)
            else:
                fetched_link, region, error = lookup_reset_for_email(req["value"])
                if fetched_link is None:
                    warnings.append(f"{req['value']}: {error}")
                    retry_lines.append(_retry_line(req["value"], country, password))
                    continue
                link = fetched_link
                if not country:
                    country = region

            if not country:
                country = DEFAULT_COUNTRY

            rows.append({"reset_link": link, "country_code": country.upper(), "new_password": password})
        finally:
            processed += 1
            if progress_cb:
                progress_cb(processed)
    return rows, warnings, retry_lines


def build_csv(rows):
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["reset_link", "country_code", "new_password"])
    for row in rows:
        writer.writerow([row["reset_link"], row["country_code"], row["new_password"]])
    return buf.getvalue()


def _success_summary(rows):
    lines = [f"✅ Success: {len(rows)} row(s) exported"]
    for row in rows:
        lines.append(f"  • {row['reset_link'][:70]}… → {row['country_code']} | {row['new_password']}")
    return "\n".join(lines)


def _error_summary(warnings):
    lines = ["⚠️ Errors:"]
    for w in warnings:
        lines.append(f"  • {w}")
    return "\n".join(lines)


def _retry_summary(retry_lines):
    return "🔁 Retry these (copy & paste back):\n" + "\n".join(retry_lines)


def _errors_and_retry(warnings, retry_lines):
    parts = [_error_summary(warnings)]
    if retry_lines:
        parts.append("")
        parts.append(_retry_summary(retry_lines))
    return "\n".join(parts)


def _progress_bar(done, total):
    width = 10
    filled = int(width * done / total) if total else width
    return f"[" + "█" * filled + "░" * (width - filled) + f"] {done}/{total}"


# --------------------------------------------------------------------------
# Telegram handlers
# --------------------------------------------------------------------------

_USAGE = (
    "🔐 Tier 2 — Assisted Password Reset CSV\n"
    "━━━━━━━━━━━━━━━━━━━━\n"
    "Paste reset links + new password (country defaults to US, or auto-detected "
    "from the email region in your connected mailboxes):\n\n"
    "  https://www.netflix.com/password?nftoken=abc MyNewPass99\n"
    "  https://www.netflix.com/password?nftoken=abc IN MyNewPass99\n\n"
    "Bulk emails with one shared password (put the password on its own line):\n\n"
    "  JoshuaMeyer46562@hotmail.com\n"
    "  ChristinaRiggsG4M49525@hotmail.com\n"
    "  winter@99\n\n"
    "Or a global password line:\n\n"
    "  password: MyNewPass99\n"
    "  https://www.netflix.com/password?nftoken=abc\n\n"
    "Each email's reset link + region is fetched automatically from your "
    "connected mailboxes.\n\n"
    "I'll reply with a CSV (reset_link,country_code,new_password) you can forward "
    "directly to the reset setter bot.\n\n"
    "Admin: /allow <id>  /remove <id>  /allowed\n"
    "Commands: /reset"
)


_HELP = (
    "📋 Commands:\n"
    "/reset — build reset CSV\n"
    "/cc — lookup Netflix country code for email(s)\n"
    "/help — show commands\n"
    "/cmds — show commands\n"
    "/allow <user_id> — grant access (owner)\n"
    "/remove <user_id> — revoke access (owner)\n"
    "/allowed — list allowed users (owner)"
)


def _process_text(chat_id, text):
    requests, warnings, global_password = parse_reset_input(text)
    if not requests:
        if not warnings:
            bot.send_message(chat_id, _USAGE)
            return
        bot.send_message(chat_id, _error_summary(warnings))
        return

    total = len(requests)
    progress_msg = None
    last_bar = {"text": None}

    if total > 1:
        progress_msg = bot.send_message(chat_id, f"⏳ Processing… {_progress_bar(0, total)}")
    elif total == 1:
        progress_msg = bot.send_message(chat_id, "⏳ Processing…")

    def _on_progress(done):
        if not progress_msg:
            return
        new_text = f"⏳ Processing… {_progress_bar(done, total)}"
        if new_text == last_bar["text"]:
            return
        last_bar["text"] = new_text
        try:
            bot.edit_message_text(new_text, chat_id, progress_msg.message_id)
        except Exception as exc:
            logger.debug("reset_csv_bot: progress edit failed: %s", exc)

    rows, resolve_warnings, retry_lines = resolve_requests(requests, global_password, _on_progress)
    warnings = warnings + resolve_warnings

    if progress_msg:
        try:
            bot.delete_message(chat_id, progress_msg.message_id)
        except Exception as exc:
            logger.debug("reset_csv_bot: progress delete failed: %s", exc)

    if not rows:
        bot.send_message(chat_id, _errors_and_retry(warnings, retry_lines))
        return

    csv_text = build_csv(rows)
    csv_bytes = csv_text.encode("utf-8-sig")

    bot.send_document(
        chat_id,
        io.BytesIO(csv_bytes),
        visible_file_name="reset_bulk.csv",
    )
    bot.send_message(chat_id, _success_summary(rows))
    if warnings or retry_lines:
        bot.send_message(chat_id, _errors_and_retry(warnings, retry_lines))


_CC_USAGE = (
    "🌍 Country Code Lookup\n"
    "━━━━━━━━━━━━━━━━━━━━\n"
    "Send /cc followed by one email (or paste several emails, one per line) and "
    "I'll reply with the Netflix country code attached to each account:\n\n"
    "  /cc lynncabrerairi42699@hotmail.com\n\n"
    "Or bulk:\n\n"
    "  /cc\n"
    "  lynncabrerairi42699@hotmail.com\n"
    "  seandavis6dw18091@hotmail.com\n\n"
    "Country codes are auto-detected from the Netflix SRC footer in your "
    "connected mailboxes."
)


def _parse_cc_input(text):
    """Parse a /cc message into a list of emails plus per-line warnings."""
    text = (text or "").strip()
    text = re.sub(r"^/(?:cc|countrycode)(?:@\w+)?\s*", "", text, flags=re.IGNORECASE)
    emails = []
    warnings = []
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        for token in _split_tokens(line):
            if _EMAIL_RE.fullmatch(token):
                emails.append(token)
            else:
                warnings.append(f"Not an email, skipped: {token!r}")
    return emails, warnings


def _process_cc(chat_id, text):
    emails, warnings = _parse_cc_input(text)
    if not emails:
        bot.send_message(chat_id, _CC_USAGE)
        return

    progress_msg = bot.send_message(chat_id, "⏳ Looking up country codes…")

    try:
        lookup = resolve_countries_for_emails(emails)
    except Exception as exc:
        logger.exception("reset_csv_bot: cc lookup failed")
        bot.delete_message(chat_id, progress_msg.message_id)
        bot.send_message(chat_id, f"Error: {exc}")
        return

    try:
        bot.delete_message(chat_id, progress_msg.message_id)
    except Exception as exc:
        logger.debug("reset_csv_bot: cc progress delete failed: %s", exc)

    results = []
    errors = []
    for email in emails:
        region, error = lookup.get(email, (None, "no country code found"))
        if region:
            results.append((email, region.upper()))
        else:
            errors.append(f"{email}: {error or 'no country code found'}")

    if not results:
        lines = ["⚠️ No country codes found:"]
        for e in errors:
            lines.append(f"  • {e}")
        if warnings:
            lines.append("")
            lines.extend(f"  • {w}" for w in warnings)
        bot.send_message(chat_id, "\n".join(lines))
        return

    body_lines = [f"{email} {code}" for email, code in results]
    bot.send_message(chat_id, "```\n" + "\n".join(body_lines) + "\n```", parse_mode="Markdown")

    if errors or warnings:
        parts = []
        if errors:
            parts.append("⚠️ Could not resolve:")
            parts.extend(f"  • {e}" for e in errors)
        if warnings:
            if parts:
                parts.append("")
            parts.extend(f"  • {w}" for w in warnings)
        bot.send_message(chat_id, "\n".join(parts))


def _handle_cc(message):
    if not can_use(message.chat.id):
        bot.reply_to(message, "⛔ You don't have access to this tool.")
        return
    _process_cc(message.chat.id, message.text)


def _handle_text(message):
    if not can_use(message.chat.id):
        bot.reply_to(message, "⛔ You don't have access to this tool.")
        return
    _process_text(message.chat.id, message.text)


def _handle_document(message):
    if not can_use(message.chat.id):
        bot.reply_to(message, "⛔ You don't have access to this tool.")
        return
    try:
        file_info = bot.get_file(message.document.file_id)
        downloaded = bot.download_file(file_info.file_path)
        content = downloaded.decode("utf-8", errors="ignore")
    except Exception as exc:
        bot.reply_to(message, f"Could not read file: {exc}")
        return
    _process_text(message.chat.id, content)


def _allowed_list_text():
    lines = ["🔓 Allowed users for reset CSV bot:"]
    try:
        lines.append(f"  • Owner: {int(ADMIN_ID)}")
    except (TypeError, ValueError):
        pass
    if ALLOWED_USERS:
        for uid in sorted(ALLOWED_USERS):
            lines.append(f"  • {uid}")
    else:
        lines.append("  • (no extra users)")
    return "\n".join(lines)


def _handle_allow(message):
    if not is_super_admin(message.chat.id):
        bot.reply_to(message, "⛔ Only the owner can manage access.")
        return
    args = (message.text or "").split()
    if len(args) < 2:
        bot.reply_to(message, "Usage: /allow <user_id>\n\n" + _allowed_list_text())
        return
    try:
        uid = int(args[1])
    except ValueError:
        bot.reply_to(message, "Invalid user ID. Usage: /allow <user_id>")
        return
    add_allowed(uid)
    bot.reply_to(message, f"✅ User {uid} can now use the reset CSV bot.\n\n" + _allowed_list_text())


def _handle_remove(message):
    if not is_super_admin(message.chat.id):
        bot.reply_to(message, "⛔ Only the owner can manage access.")
        return
    args = (message.text or "").split()
    if len(args) < 2:
        bot.reply_to(message, "Usage: /remove <user_id>\n\n" + _allowed_list_text())
        return
    try:
        uid = int(args[1])
    except ValueError:
        bot.reply_to(message, "Invalid user ID. Usage: /remove <user_id>")
        return
    if remove_allowed(uid):
        bot.reply_to(message, f"✅ User {uid} removed.\n\n" + _allowed_list_text())
    else:
        bot.reply_to(message, f"User {uid} was not in the allowed list.")


def register_handlers():
    if not bot:
        return

    @bot.message_handler(commands=["help", "cmds"])
    def _cmd_help(message):
        if can_use(message.chat.id):
            bot.reply_to(message, _HELP)

    @bot.message_handler(commands=["start", "reset", "tier2", "resetcsv"])
    def _cmd_reset(message):
        if can_use(message.chat.id):
            bot.reply_to(message, _USAGE)

    @bot.message_handler(commands=["cc", "countrycode"])
    def _cmd_cc(message):
        try:
            _handle_cc(message)
        except Exception as exc:
            logger.exception("reset_csv_bot: cc handler failed")
            bot.reply_to(message, f"Error: {exc}")

    @bot.message_handler(commands=["allow"])
    def _cmd_allow(message):
        _handle_allow(message)

    @bot.message_handler(commands=["remove"])
    def _cmd_remove(message):
        _handle_remove(message)

    @bot.message_handler(commands=["allowed"])
    def _cmd_allowed(message):
        if is_super_admin(message.chat.id):
            bot.reply_to(message, _allowed_list_text())

    @bot.message_handler(func=lambda m: bool(m.text), content_types=["text"])
    def _on_text(message):
        try:
            _handle_text(message)
        except Exception as exc:
            logger.exception("reset_csv_bot: text handler failed")
            bot.reply_to(message, f"Error: {exc}")

    @bot.message_handler(content_types=["document"])
    def _on_document(message):
        try:
            _handle_document(message)
        except Exception as exc:
            logger.exception("reset_csv_bot: document handler failed")
            bot.reply_to(message, f"Error: {exc}")

    logger.info("reset_csv_bot: handlers registered.")


def start_polling():
    if not bot:
        logger.warning("reset_csv_bot: BOT_TOKEN not set, bot disabled.")
        return
    register_handlers()
    thread = threading.Thread(
        target=bot.infinity_polling,
        kwargs={"timeout": 30, "long_polling_timeout": 30},
        name="reset-csv-bot",
        daemon=True,
    )
    thread.start()
    logger.info("reset_csv_bot: polling started.")
    return thread
