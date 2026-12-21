"""integrations/coolify.py — hosted preview deployments seam (squad-core: unavailable).

Live preview deployments use a hosted PaaS in the cloud product. In
squad-core every call raises CoolifyError with a clear message; preview
features are off unless a deployment plugin replaces this module.
"""
from __future__ import annotations


class CoolifyError(RuntimeError):
    pass


def enabled() -> bool:
    return False


def __getattr__(name: str):
    if name.startswith("__"):
        raise AttributeError(name)

    def _unavailable(*_a, **_kw):
        raise CoolifyError(f"preview deployments ({name}) are not available in squad-core")
    return _unavailable
