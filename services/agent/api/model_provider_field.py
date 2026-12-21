"""The model provider must be named explicitly on every admin model write.

squad-core has no default provider: a request body without `provider` used to
be stored as "bedrock" silently, which routed a self-hosted install's model to
a cloud it may not even have credentials for. Missing / blank / malformed →
HTTP 400 with a message that says what to send.
"""
from __future__ import annotations

import re

from fastapi import HTTPException

_PROVIDER_RE = re.compile(r"^[a-z0-9][a-z0-9_.-]{0,39}$")

PROVIDER_EXAMPLES = "e.g. 'openai', 'anthropic', 'ollama', 'bedrock'"


def provider_error(value: object, where: str = "provider") -> str | None:
    """Pure: the error message for a provider value, or None when it is valid."""
    if value is None or (isinstance(value, str) and not value.strip()):
        return (
            f"{where} is required: name the model provider explicitly "
            f"({PROVIDER_EXAMPLES}). squad-core has no default provider."
        )
    if not isinstance(value, str) or not _PROVIDER_RE.match(value.strip().lower()):
        return (
            f"{where}={value!r} is not a valid provider name "
            f"(lowercase letters, digits, '_', '.', '-'; {PROVIDER_EXAMPLES})."
        )
    return None


def require_provider(value: object, where: str = "provider") -> str:
    """Return the normalised provider or raise HTTP 400 with a clear message."""
    err = provider_error(value, where)
    if err:
        raise HTTPException(status_code=400, detail=err)
    return str(value).strip().lower()
