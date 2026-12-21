"""integrations/codebuild.py — cloud build service seam (squad-core: unavailable).

squad-core runs builds in the local builder container only. These helpers
report "unavailable" so callers take their local path; anything that would
actually start a cloud build raises a clear error.
"""
from __future__ import annotations


class CloudBuildUnavailable(RuntimeError):
    pass


def _boto_available() -> bool:
    return False


def enabled(tenant_id: str = "", **_kw) -> bool:
    """No cloud build service in squad-core (callers pass tenant_id positionally or by name)."""
    return False


def default_compute_type() -> str:
    return "local"


def source_bucket() -> str:
    return ""


def _client(*_a, **_kw):
    raise CloudBuildUnavailable("cloud builds are not part of squad-core; builds run in the local builder")


def __getattr__(name: str):
    def _unavailable(*_a, **_kw):
        raise CloudBuildUnavailable(f"codebuild.{name}: cloud builds are not part of squad-core")
    return _unavailable
