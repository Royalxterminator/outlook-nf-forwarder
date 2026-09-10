"""Encryption helpers for stored OAuth tokens.

Tokens are encrypted at rest with Fernet (symmetric AES). The key is derived
from ``MAILBOX_ENCRYPTION_KEY`` (fallback: ``IMAP_ENCRYPTION_KEY``). A missing
key disables token persistence so secrets are never stored in plaintext.
"""

import os
import base64
import hashlib
import logging

logger = logging.getLogger(__name__)

_FERNET_KEY_ENV = ("MAILBOX_ENCRYPTION_KEY", "IMAP_ENCRYPTION_KEY")
_fernet = None
_fernet_ready = False


def _derive_fernet_key(secret):
    """Derive a stable 32-byte Fernet key from any non-empty string secret."""
    digest = hashlib.sha256(str(secret).encode("utf-8")).digest()
    return base64.urlsafe_b64encode(digest)


def _get_fernet():
    global _fernet, _fernet_ready
    if _fernet_ready:
        return _fernet
    secret = None
    for var in _FERNET_KEY_ENV:
        secret = os.getenv(var)
        if secret:
            break
    if not secret:
        _fernet = None
        _fernet_ready = True
        return None
    try:
        from cryptography.fernet import Fernet
        _fernet = Fernet(_derive_fernet_key(secret))
        _fernet_ready = True
        return _fernet
    except Exception as exc:  # pragma: no cover - defensive
        logger.error("Could not initialize mailbox encryption: %s", exc)
        _fernet = None
        _fernet_ready = True
        return None


def is_encryption_ready():
    return _get_fernet() is not None


def encrypt_token(plaintext):
    """Encrypt a token string. Returns None when encryption is unavailable."""
    if plaintext is None or plaintext == "":
        return None
    fernet = _get_fernet()
    if fernet is None:
        return None
    try:
        return fernet.encrypt(str(plaintext).encode("utf-8")).decode("ascii")
    except Exception as exc:  # pragma: no cover - defensive
        logger.error("Token encryption failed: %s", exc)
        return None


def decrypt_token(ciphertext):
    """Decrypt a token string. Returns None when it cannot be decrypted."""
    if not ciphertext:
        return None
    fernet = _get_fernet()
    if fernet is None:
        return None
    try:
        return fernet.decrypt(str(ciphertext).encode("ascii")).decode("utf-8")
    except Exception as exc:  # pragma: no cover - defensive
        logger.error("Token decryption failed: %s", exc)
        return None