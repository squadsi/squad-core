"""workspace/local_exclude.py — keep build artifacts / Squad's own files out of commits WITHOUT touching the repo.

Patterns are appended to the checkout's local exclude file (`git rev-parse --git-path info/exclude`, normally
.git/info/exclude): git honours it like a .gitignore, it is never committed and never shows in a PR. Never raises.
"""
from __future__ import annotations

import os
from typing import Callable, Optional

from observability.logging import get_logger

_log = get_logger("squad.local_exclude")
HEADER = "# squad-core (local only, never committed)"


def exclude_path(cwd: str, run: Optional[Callable] = None) -> str:
    try:
        if run is not None:
            res = run(["git", "rev-parse", "--git-path", "info/exclude"], cwd)
            out = str(getattr(res, "stdout", "") or "").strip()
            if out:
                return out if os.path.isabs(out) else os.path.join(cwd, out)
    except Exception as e:  # noqa: BLE001
        _log.debug("local_exclude.rev_parse_failed", error=type(e).__name__)
    return os.path.join(cwd, ".git", "info", "exclude")


def add(cwd: str, patterns: list, *, run: Optional[Callable] = None) -> list:
    """Append the missing patterns; returns the ones added ([] on any error)."""
    try:
        path = exclude_path(cwd, run)
        if not os.path.exists(os.path.join(cwd, ".git")):
            return []
        os.makedirs(os.path.dirname(path), exist_ok=True)
        cur = ""
        if os.path.exists(path):
            with open(path, encoding="utf-8", errors="replace") as f:
                cur = f.read()
        have = {ln.strip() for ln in cur.splitlines()}
        new = [p for p in dict.fromkeys(patterns) if p and p.strip() not in have]
        if new:
            with open(path, "a", encoding="utf-8") as f:
                f.write(("" if cur.endswith("\n") or not cur else "\n") + (HEADER + "\n" if HEADER not in have else ""))
                f.write("".join(f"{p}\n" for p in new))
        return new
    except Exception as e:  # noqa: BLE001
        _log.warning("local_exclude.add_failed", error=type(e).__name__)
        return []


__all__ = ["HEADER", "add", "exclude_path"]
