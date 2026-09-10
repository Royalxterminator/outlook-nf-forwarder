"""Mailbox retrieval and Netflix extraction (Microsoft 365 / Outlook).

This module replaced the old Gmail/IMAP implementation. It keeps the two
public entry points that the web app, API and Telegram bot rely on:

- ``fetch_email_for_account(receiver_email, category)``
- ``fetch_emails_concurrently(email_list, category)``

and adds ``fetch_emails_for_domain(domain, category)``.

Mailbox access goes through ``email_bot.mailbox_manager`` (Microsoft Graph +
OAuth), while the Netflix extraction rules in ``email_bot.extractors`` are
unchanged. Exact searches match the *original* recipient reconstructed from
forwarding-related headers, so searching ``123@domain2.com`` can only return
the code sent to ``123@domain2.com``.
"""

import time
import concurrent.futures
from datetime import datetime, timedelta

import pytz

from email_bot.config import logger, IST
from email_bot.utils import clean_urls
from email_bot import mailbox_manager
from email_bot.mailbox_manager import MicrosoftMailboxAuthError
from email_bot.microsoft_auth import MicrosoftOAuthError, MicrosoftGraphError
from email_bot.extractors import (
    extract_account_region, extract_login_code, extract_verification_code,
    extract_verification_code_after_login, is_verification_code_after_login,
    extract_reset_link, extract_household_links, extract_verify_email_link,
    extract_tv_login_link, FLAG_EMOJIS,
)


FETCH_EXPIRY = {
    "Login Code": timedelta(minutes=15),
    "Household": timedelta(minutes=15),
    "TV Login": timedelta(minutes=15),
    "Verification Code": timedelta(minutes=10),
    "Verification Code After Login": timedelta(minutes=15),
    "Reset": timedelta(hours=24),
    "Verify Email": timedelta(hours=48),
}


def get_fetch_time_threshold(category, now=None):
    """Return the UTC cutoff for a category-specific email fetch."""
    if now is None:
        now = datetime.now(pytz.utc)
    return now - FETCH_EXPIRY.get(category, timedelta(minutes=15))


# --------------------------------------------------------------------------
# Per-category result formatting (unchanged behavior from the old system)
# --------------------------------------------------------------------------

def _no_email_message(category):
    message = "No relevant email found in the specified time frame"
    if category == "Login Code":
        message = "No new Sign-in Mail came please check and send code again"
    elif category == "Verification Code":
        message = "No new Verification Code Mail came in last 10 minutes, please check and send code again"
    elif category == "Verification Code After Login":
        message = "No new Verification Code After Login Mail came in last 15 minutes, please check and send code again"
    elif category == "Household":
        message = "No new Household code Mail came please check and send code again"
    elif category == "Reset":
        message = "No new Reset mail came, Please send it."
    elif category == "Verify Email":
        message = "No new Verification Email came in the last 48 hours, please check and send again."
    elif category == "TV Login":
        message = "No new TV Login Link email came in the last 15 minutes, please check and send again."
    return message


def _parse_received_at(received_at):
    if not received_at:
        return None
    try:
        parsed = datetime.fromisoformat(str(received_at).replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=pytz.utc)
        return parsed
    except (ValueError, TypeError):
        return None


def _render_result(category, receiver_email, payload):
    """Run the existing Netflix extraction against a message payload."""
    subject = payload.get("subject") or ""
    body = clean_urls(payload.get("text") or "")
    email_date = _parse_received_at(payload.get("received_at"))

    time_info = "🗓 Email Time: Unavailable\n"
    if email_date:
        try:
            india_time = email_date.astimezone(IST).strftime('%d/%m, %I:%M %p')
            time_info = f"🗓 Email Time: {india_time} (India)\n"
        except Exception:
            time_info = "🗓 Email Time: Unavailable\n"

    region_code = extract_account_region(body)
    region_info = ""
    if region_code and region_code in FLAG_EMOJIS:
        _emoji, _p_id, c_name = FLAG_EMOJIS[region_code]
        region_info = f"\n🌍Account Region : {c_name}"
    elif region_code:
        region_info = f"\n🌍Account Region : {region_code}"

    if category == "Login Code":
        code = extract_login_code(body)
        if code != "No 4-digit code found.":
            return f"{time_info}📧 Email: {receiver_email}\n🔢 Login Code: {code}{region_info}"
    elif category == "Verification Code":
        # Post-login verification emails have their own category.
        if is_verification_code_after_login(subject, body):
            return None
        code = extract_verification_code(body)
        if code != "No 6-digit verification code found.":
            return (f"{time_info}📧 Email: {receiver_email}\n🔢 Verification Code: {code}{region_info}"
                    f"\n\n⚠️ Warning: This code may allow the user to change the email or other sensitive account settings. Only share it with a trusted user.")
    elif category == "Verification Code After Login":
        code = extract_verification_code_after_login(subject, body)
        if code:
            return f"{time_info}📧 Email: {receiver_email}\n🔢 Verification Code After Login: {code}{region_info}"
    elif category == "Reset":
        link = extract_reset_link(body)
        if link != "No reset link found.":
            return f"{time_info}📧 Email: {receiver_email}\n🔑 Reset Link: {link}{region_info}"
    elif category == "Household":
        links = extract_household_links(body)
        if links != "No household links found.":
            return f"{time_info}📧 Email: {receiver_email}\n🏠 Household Link(s):\n{links}{region_info}"
    elif category == "Verify Email":
        link = extract_verify_email_link(body)
        if link != "No verification link found.":
            return f"{time_info}📧 Email: {receiver_email}\n✅ Verification Link: {link}{region_info}"
    elif category == "TV Login":
        link = extract_tv_login_link(body)
        if link != "No TV login link found.":
            return f"{time_info}📧 Email: {receiver_email}\n📺 TV Login Link: {link}\n\n⚠️ Note: Link expires in 15 minutes{region_info}"
    return None


def _safe_fetch_error(error):
    message = str(error or "").strip()
    if not message:
        return "The mailbox connection failed. Please try again later."
    lowered = message.lower()
    if "token" in lowered or "authorization" in lowered or "bearer" in lowered:
        return "Mailbox authentication failed. An administrator should reconnect this mailbox."
    return message[:400]


# --------------------------------------------------------------------------
# Public API
# --------------------------------------------------------------------------

def fetch_email_for_account(receiver_email, category):
    """Fetch email for a single account (exact or direct-mailbox search)."""
    start_time = time.time()

    mailbox, mode, error = mailbox_manager.resolve_mailbox_for_term(receiver_email)
    if mailbox is None:
        message = error or "No matching email found."
        return f"Error: {message}", time.time() - start_time

    time_threshold = get_fetch_time_threshold(category)
    try:
        payloads = mailbox_manager.fetch_matching_payloads(
            mailbox, mode, str(receiver_email).strip().lower(), time_threshold
        )
    except (MicrosoftMailboxAuthError, MicrosoftOAuthError, MicrosoftGraphError) as exc:
        logger.warning("Mailbox fetch failed for %s: %s", receiver_email, exc)
        return f"Error: {_safe_fetch_error(exc)}", time.time() - start_time
    except Exception as exc:
        logger.error("Unexpected mailbox error for %s: %s", receiver_email, exc)
        return f"Error: {str(exc)}", time.time() - start_time

    for payload in payloads:
        result = _render_result(category, receiver_email, payload)
        if result:
            return result, time.time() - start_time

    return _no_email_message(category), time.time() - start_time


def fetch_emails_for_domain(domain, category):
    """Domain search: return (original_recipient, content, fetch_time) rows.

    Only emails whose original recipient belongs to the searched domain are
    returned, and only from the mailbox mapped to that domain.
    """
    start_time = time.time()

    mailbox, mode, error = mailbox_manager.resolve_mailbox_for_term(domain)
    if mailbox is None:
        message = error or "No matching email found."
        return [], f"Error: {message}", time.time() - start_time
    if mode != "domain":
        return [], "Please provide a domain (for example: example.com).", time.time() - start_time

    normalized_domain = mailbox_manager.normalize_domain(domain) or str(domain).strip().lower()
    time_threshold = get_fetch_time_threshold(category)
    try:
        payloads = mailbox_manager.fetch_matching_payloads(
            mailbox, "domain", normalized_domain, time_threshold
        )
    except (MicrosoftMailboxAuthError, MicrosoftOAuthError, MicrosoftGraphError) as exc:
        logger.warning("Domain fetch failed for %s: %s", domain, exc)
        return [], f"Error: {_safe_fetch_error(exc)}", time.time() - start_time
    except Exception as exc:
        logger.error("Unexpected mailbox error for domain %s: %s", domain, exc)
        return [], f"Error: {str(exc)}", time.time() - start_time

    rows = []
    seen = set()
    for payload in payloads:
        recipients = payload.get("original_recipients") or set()
        matched_recipient = next(
            (r for r in recipients if r.rsplit("@", 1)[-1].lower() == normalized_domain),
            None,
        )
        recipient = matched_recipient or domain
        result = _render_result(category, recipient, payload)
        if result and recipient not in seen:
            seen.add(recipient)
            rows.append((recipient, result, time.time() - start_time))
    return rows, "", time.time() - start_time


def fetch_emails_concurrently(email_list, category):
    """Process multiple emails, querying each mailbox only once."""
    start_time = time.time()
    results = {}

    groups = {}
    mailbox_errors = {}
    for email in email_list:
        mailbox, mode, error = mailbox_manager.resolve_mailbox_for_term(email)
        if mailbox is None:
            mailbox_errors[email] = f"Error: {error or 'No matching email found.'}"
            continue
        group = groups.setdefault(
            mailbox["id"],
            {"mailbox": mailbox, "emails": []},
        )
        group["emails"].append((email, mode))

    time_threshold = get_fetch_time_threshold(category)

    for _mailbox_id, group in groups.items():
        mailbox = group["mailbox"]
        try:
            messages = mailbox_manager.list_recent_messages(mailbox, time_threshold)
            for message in messages:
                message["mailbox_email"] = mailbox["email"]
        except (MicrosoftMailboxAuthError, MicrosoftOAuthError, MicrosoftGraphError) as exc:
            logger.warning("Mailbox listing failed for %s: %s", mailbox["email"], exc)
            for email, _mode in group["emails"]:
                results[email] = (f"Error: {_safe_fetch_error(exc)}", time.time() - start_time)
            continue
        except Exception as exc:
            logger.error("Unexpected mailbox listing error for %s: %s", mailbox["email"], exc)
            for email, _mode in group["emails"]:
                results[email] = (f"Error: {str(exc)}", time.time() - start_time)
            continue

        # A single mailbox may be searched with a mix of exact and
        # direct-mailbox queries; match all emails against the fetched list.
        for email, mode in group["emails"]:
            matched = [
                message for message in messages
                if mailbox_manager.message_matches(message, mode, email.lower())
            ]
            content = None
            for message in matched:
                try:
                    payload = mailbox_manager.download_message_payload(mailbox, message)
                except (MicrosoftMailboxAuthError, MicrosoftOAuthError, MicrosoftGraphError) as exc:
                    content = f"Error: {_safe_fetch_error(exc)}"
                    break
                result = _render_result(category, email, payload)
                if result:
                    content = result
                    break
            if content is None:
                results[email] = (_no_email_message(category), time.time() - start_time)
            else:
                results[email] = (content, time.time() - start_time)

    for email, error in mailbox_errors.items():
        results[email] = (error, time.time() - start_time)

    # Ensure every requested email has an entry (parity with the old system).
    for email in email_list:
        if email not in results:
            results[email] = ("Error: No matching email found.", time.time() - start_time)

    return results