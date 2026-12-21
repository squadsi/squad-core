"""integrations/aws_eb_account.py — hosted AWS account seam (squad-core: unavailable).

The hosted product reads logs / screenshots / remote runs from its own AWS
account. squad-core never needs AWS: every call raises a clear error and
callers fall back to local behaviour.
"""
from __future__ import annotations

DEFAULT_ROLE_CREDENTIALS_FILE = ""


class Unavailable(RuntimeError):
    pass


def client(service: str, *_a, **_kw):
    raise Unavailable(f"AWS {service} is not used by squad-core")


def available() -> bool:
    return False
