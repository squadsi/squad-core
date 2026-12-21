"""security/secret_box.py — encryption at rest for stored integration secrets.

No encryption helper existed in the codebase (searched: Fernet / KMS /
cryptography — none), so this adds the smallest correct one: Fernet
(AES-128-CBC + HMAC-SHA256, cryptography is already a locked dependency),
with the key derived by HKDF-SHA256 from a server secret:

  SQ_INTEGRATION_SECRET_KEY  (dedicated; preferred when set)
  ADMIN_JWT_SECRET           (required in prod by security/admin_jwt.py)
  SESSION_SECRET             (only if explicitly set)

Ciphertexts are tagged "sqenc:v1:" so plaintext legacy rows are detected and
migrated idempotently. Decryption tries every configured key (MultiFernet),
so adding SQ_INTEGRATION_SECRET_KEY later keeps old rows readable; rotating
or losing ALL of them makes stored secrets unreadable (the integration must
be re-connected) — decrypt() then returns "" and logs, it never raises or
echoes the value.
"""
from __future__ import annotations

import base64
import os

from observability.logging import get_logger

_log = get_logger("security.secret_box")

PREFIX = "sqenc:v1:"
_KEY_ENVS = ("SQ_INTEGRATION_SECRET_KEY", "ADMIN_JWT_SECRET", "SESSION_SECRET")
_INFO = b"sq-integration-secrets-v1"


class SecretBoxUnavailable(RuntimeError):
    """No server secret is configured to derive the encryption key from."""


def _derive(raw: str) -> bytes:
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.kdf.hkdf import HKDF

    key = HKDF(algorithm=hashes.SHA256(), length=32, salt=None, info=_INFO).derive(raw.encode())
    return base64.urlsafe_b64encode(key)


def _keys() -> list[bytes]:
    return [_derive(v) for v in (os.getenv(n, "").strip() for n in _KEY_ENVS) if v]


def available() -> bool:
    return bool(_keys())


def is_encrypted(value: str | None) -> bool:
    return bool(value) and str(value).startswith(PREFIX)


def encrypt(plaintext: str | None) -> str:
    """Encrypt (idempotent: an already-encrypted value is returned as is)."""
    if not plaintext:
        return plaintext or ""
    if is_encrypted(plaintext):
        return plaintext
    keys = _keys()
    if not keys:
        raise SecretBoxUnavailable("no server secret configured for integration-secret encryption")
    from cryptography.fernet import Fernet

    return PREFIX + Fernet(keys[0]).encrypt(plaintext.encode()).decode()


def decrypt(value: str | None) -> str:
    """Plaintext for a stored value. Legacy plaintext passes through
    unchanged; an undecryptable ciphertext yields "" (logged, never raised)."""
    if not value:
        return ""
    if not is_encrypted(value):
        return value
    keys = _keys()
    if not keys:
        _log.warning("secret_box.no_key_for_decrypt")
        return ""
    from cryptography.fernet import Fernet, InvalidToken, MultiFernet

    try:
        return MultiFernet([Fernet(k) for k in keys]).decrypt(value[len(PREFIX):].encode()).decode()
    except (InvalidToken, ValueError) as e:
        _log.warning("secret_box.decrypt_failed", error=type(e).__name__)
        return ""
