"""Microsoft identity platform (Azure AD / Microsoft Entra) OAuth 2.0.

Implements the Authorization Code flow against ``login.microsoftonline.com``:
build the consent URL, exchange the authorization code, refresh access tokens,
and derive the mailbox email from the signed-in user. No Microsoft password is
ever requested by the application; consent happens on Microsoft's own page.

Tokens are stored encrypted (see ``email_bot.mailbox_crypto``) and are never
logged or exposed to the frontend.
"""

import os
import secrets
import requests
import logging

from email_bot import mailbox_crypto

logger = logging.getLogger(__name__)

AUTHORITY = "https://login.microsoftonline.com"
GRAPH_BASE = "https://graph.microsoft.com/v1.0"
SCOPES = ["Mail.Read", "offline_access", "User.Read"]

MAILBOX_SCOPE = "Mail.Read"


def microsoft_config_present():
    """Return True when all required Microsoft OAuth env vars are configured."""
    return bool(
        os.getenv("MICROSOFT_CLIENT_ID")
        and os.getenv("MICROSOFT_CLIENT_SECRET")
        and os.getenv("MICROSOFT_REDIRECT_URI")
    )


def tenant_id():
    return (os.getenv("MICROSOFT_TENANT_ID") or "common").strip()


def client_id():
    return (os.getenv("MICROSOFT_CLIENT_ID") or "").strip()


def client_secret():
    return os.getenv("MICROSOFT_CLIENT_SECRET") or ""


def redirect_uri():
    return (os.getenv("MICROSOFT_REDIRECT_URI") or "").strip()


def missing_config_vars():
    """Return the names of missing Microsoft OAuth environment variables."""
    missing = []
    for var in ("MICROSOFT_CLIENT_ID", "MICROSOFT_CLIENT_SECRET", "MICROSOFT_REDIRECT_URI"):
        if not os.getenv(var):
            missing.append(var)
    return missing


def build_authorize_url(state):
    """Build the Microsoft consent URL for the administrator."""
    params = {
        "client_id": client_id(),
        "response_type": "code",
        "redirect_uri": redirect_uri(),
        "response_mode": "query",
        "scope": " ".join(SCOPES),
        "state": state,
        "prompt": "select_account",
    }
    return f"{AUTHORITY}/{tenant_id()}/oauth2/v2.0/authorize?" + "&".join(
        f"{key}={_quote(value)}" for key, value in params.items()
    )


def generate_oauth_state():
    """Return a fresh, unguessable state token for CSRF protection."""
    return secrets.token_urlsafe(32)


def exchange_code_for_token(authorization_code):
    """Exchange an authorization code for access + refresh tokens.

    Returns a dict with access_token, refresh_token, expires_in, scope or
    raises ``MicrosoftOAuthError`` on failure.
    """
    data = {
        "client_id": client_id(),
        "client_secret": client_secret(),
        "code": authorization_code,
        "redirect_uri": redirect_uri(),
        "grant_type": "authorization_code",
        "scope": " ".join(SCOPES),
    }
    response = requests.post(
        f"{AUTHORITY}/{tenant_id()}/oauth2/v2.0/token",
        data=data,
        timeout=30,
    )
    if response.status_code != 200:
        try:
            detail = response.json().get("error_description") or response.json().get("error")
        except Exception:
            detail = response.text[:300]
        raise MicrosoftOAuthError(
            f"Microsoft token exchange failed (HTTP {response.status_code}): {detail}"
        )
    return response.json()


def refresh_access_token(refresh_token):
    """Refresh an access token using a stored refresh token."""
    data = {
        "client_id": client_id(),
        "client_secret": client_secret(),
        "refresh_token": refresh_token,
        "grant_type": "refresh_token",
        "scope": " ".join(SCOPES),
    }
    response = requests.post(
        f"{AUTHORITY}/{tenant_id()}/oauth2/v2.0/token",
        data=data,
        timeout=30,
    )
    if response.status_code != 200:
        raise MicrosoftOAuthError("Microsoft token refresh failed.")
    return response.json()


def graph_request(access_token, path, params=None, method="GET"):
    """Perform an authenticated Microsoft Graph request.

    Returns the JSON payload or raises ``MicrosoftGraphError``.
    """
    headers = {"Authorization": f"Bearer {access_token}"}
    response = requests.request(
        method,
        f"{GRAPH_BASE}{path}",
        headers=headers,
        params=params,
        timeout=30,
    )
    if response.status_code >= 400:
        try:
            error_body = response.json()
            message = (
                error_body.get("error", {}).get("message")
                or error_body.get("error", {}).get("code")
                or response.text[:300]
            )
        except Exception:
            message = response.text[:300]
        raise MicrosoftGraphError(
            f"Microsoft Graph request failed (HTTP {response.status_code}): {message}"
        )
    if response.status_code == 204:
        return {}
    try:
        return response.json()
    except ValueError:
        return {}


class MicrosoftOAuthError(Exception):
    pass


class MicrosoftGraphError(Exception):
    pass


def _quote(value):
    from urllib.parse import quote
    return quote(str(value), safe="")