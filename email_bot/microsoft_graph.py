"""Microsoft Graph mailbox access.

Works on top of ``email_bot.microsoft_auth``. Provides the mailbox primitives
used by the search layer:

- list recent inbox messages (with internet headers) for recipient matching
- download a full message payload (body + nested forwarded message bodies)

Header parsing deliberately inspects several headers (``To``, ``Delivered-To``,
``X-Original-To``, ``Envelope-To`` and friends) because forwarded mail from
custom domains records the *original* recipient in forwarding-related headers
rather than the mailbox's own address.
"""

import re
import email
import html as html_lib
import logging
from email.header import decode_header, make_header
from email.utils import getaddresses

from email_bot.microsoft_auth import graph_request, MicrosoftGraphError

logger = logging.getLogger(__name__)

RECIPIENT_HEADERS = (
    "To",
    "Delivered-To",
    "X-Original-To",
    "Envelope-To",
    "X-Envelope-To",
    "X-Delivered-To",
    "X-Forwarded-To",
    "Original-Recipient",
    "X-RCPT-To",
    "X-Rcpt-To",
    "Reply-To",
)

MAIL_FOLDER_INBOX = "inbox"


def get_signed_in_user(access_token):
    """Return the primary SMTP address of the authenticated user."""
    data = graph_request(access_token, "/me", params={"$select": "id,mail,userPrincipalName"})
    email_address = data.get("mail") or data.get("userPrincipalName")
    if not email_address:
        raise MicrosoftGraphError("Microsoft did not return a mailbox address for this account.")
    return str(email_address).strip().lower()


def _parse_address_list(values):
    """Extract normalized addresses from raw header strings."""
    addresses = set()
    if not values:
        return addresses
    for raw in values:
        if not raw:
            continue
        try:
            decoded = str(make_header(decode_header(str(raw))))
        except (TypeError, ValueError):
            decoded = str(raw)
        for _display, addr in getaddresses([decoded]):
            if addr and "@" in addr:
                addresses.add(addr.strip().lower())
    return addresses


def header_recipients(raw_headers):
    """Extract candidate original-recipient addresses from internet headers."""
    candidates = set()
    for header in RECIPIENT_HEADERS:
        values = [h["value"] for h in raw_headers if h.get("name", "").lower() == header.lower()]
        candidates |= _parse_address_list(values)
    return candidates


def list_inbox_messages(access_token, top=150):
    """Return recent inbox messages with metadata + internet headers.

    Each item: {id, subject, received_at, header_recipients, to_recipients}
    """
    path = f"/me/mailFolders/{MAIL_FOLDER_INBOX}/messages"
    params = {
        "$top": max(1, min(top, 200)),
        "$select": "id,subject,receivedDateTime,internetMessageHeaders,toRecipients,from",
        "$orderby": "receivedDateTime desc",
    }
    data = graph_request(access_token, path, params=params)
    messages = data.get("value", []) or []
    parsed = []
    for message in messages:
        raw_headers = message.get("internetMessageHeaders") or []
        to_recipients = {
            (entry.get("emailAddress") or {}).get("address", "").strip().lower()
            for entry in (message.get("toRecipients") or [])
        }
        parsed.append({
            "id": message.get("id"),
            "subject": message.get("subject") or "",
            "received_at": message.get("receivedDateTime"),
            "header_recipients": header_recipients(raw_headers),
            "to_recipients": {addr for addr in to_recipients if addr},
        })
    return parsed


def fetch_message_payload(access_token, message_id):
    """Download a message body, including nested forwarded message bodies.

    Returns a dict with ``subject``, ``received_at``, ``text`` (combined
    plain-text body) and ``html`` (combined HTML body). Netflix code/link
    extractors run against the combined text.
    """
    params = {
        "$select": "id,subject,receivedDateTime,body,internetMessageHeaders,toRecipients,from"
    }
    message = graph_request(access_token, f"/me/messages/{message_id}", params=params)

    text_parts = []
    html_parts = []
    body = message.get("body") or {}
    content = body.get("content") or ""
    if body.get("contentType") == "html":
        html_parts.append(content)
        text_parts.append(_html_to_text(content))
    else:
        text_parts.append(content)

    # Include nested messages (common when forwarding preserves the original).
    try:
        attachments = graph_request(
            access_token,
            f"/me/messages/{message_id}/attachments",
            params={
                "$select": "id,name,contentType",
                "$expand": "microsoft.graph.message($select=id,subject,body)",
            },
        )
        for attachment in attachments.get("value", []) or []:
            nested = attachment.get("message") or {}
            nested_body = nested.get("body") or {}
            nested_content = nested_body.get("content") or ""
            if nested_body.get("contentType") == "html":
                html_parts.append(nested_content)
                text_parts.append(_html_to_text(nested_content))
            else:
                text_parts.append(nested_content)
    except MicrosoftGraphError as exc:
        logger.debug("Could not fetch attachments for %s: %s", message_id, exc)

    return {
        "subject": message.get("subject") or "",
        "received_at": message.get("receivedDateTime"),
        "text": "\n\n".join(part for part in text_parts if part),
        "html": "\n\n".join(part for part in html_parts if part),
        "header_recipients": header_recipients(message.get("internetMessageHeaders") or []),
        "to_recipients": {
            (entry.get("emailAddress") or {}).get("address", "").strip().lower()
            for entry in (message.get("toRecipients") or [])
        },
    }


_HTML_TAG_RE = re.compile(r"<[^>]+>")
_HTML_ENTITIES_RE = re.compile(r"&(#x?[0-9a-fA-F]+|\w+);")
_ANCHOR_RE = re.compile(r'<a\b[^>]*?\bhref\s*=\s*["\']([^"\']+)["\'][^>]*>(.*?)</a>', re.IGNORECASE | re.DOTALL)
# Invisible characters email clients inject into HTML that break regex
# extractors: soft hyphen, figure space, zero-width chars, word joiner, BOM,
# combining grapheme joiner / combining marks.
_INVISIBLE_FORMAT_RE = re.compile(
    r"[\u00ad\u2007\u200b\u200c\u200d\u200e\u200f\u2060\u2061\u2062\u2063"
    r"\u2064\ufeff\u035f\u034f]"
)


def _anchor_to_text(match):
    """Convert an anchor to 'label URL ' so Netflix links are not lost."""
    href = html_lib.unescape(match.group(1))
    label = _HTML_TAG_RE.sub(" ", match.group(2) or "")
    label = re.sub(r"\s+", " ", label).strip()
    return f"{label} {href} "


def _html_to_text(fragment):
    """Strip HTML to readable text for regex-based Netflix extractors.

    Anchor ``href`` values are preserved so link categories (Reset, Household,
    Verify Email, TV Login) can still find the Netflix URLs.
    """
    text = fragment
    text = _ANCHOR_RE.sub(_anchor_to_text, text)
    text = _HTML_ENTITIES_RE.sub(lambda m: _resolve_entity(m.group(1)), text)
    text = _HTML_TAG_RE.sub(" ", text)
    text = html_lib.unescape(text)
    text = _INVISIBLE_FORMAT_RE.sub("", text)
    text = re.sub(r"[ \t\r\n]+", " ", text)
    return text


def _resolve_entity(entity):
    try:
        if entity.startswith("#x") or entity.startswith("#X"):
            return chr(int(entity[2:], 16))
        if entity.startswith("#"):
            return chr(int(entity[1:]))
    except (ValueError, OverflowError):
        pass
    return ""


def message_is_within(received_at, time_threshold):
    """Return True when the message timestamp is at/after the cutoff."""
    if not received_at:
        return True
    try:
        from datetime import datetime, timezone
        parsed = datetime.fromisoformat(received_at.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed >= time_threshold
    except (ValueError, TypeError):
        return True