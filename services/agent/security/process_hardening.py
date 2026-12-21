"""security/process_hardening.py — keep the platform's secrets out of /proc.

W1 security (audit backend S4): an allowlisted child env (workspace/child_env)
is not enough on its own. Every agent/worker process runs as the same uid
(squadcode) as the commands it spawns, so a child could simply read the
PARENT's environment: `cat /proc/1/environ` (the uvicorn master / arq worker
holding DATABASE_URL, Stripe/LLM keys, GitHub App secrets, ...).

PR_SET_DUMPABLE=0 makes the kernel treat /proc/<pid>/environ, /mem, /maps
etc. of THIS process as root-owned, so a same-uid child gets EACCES. The flag
is reset by execve, so every Python process in the image applies it at
interpreter start via security/sq_nondumpable.pth (installed into
site-packages by the Dockerfile) — this module is the importable, testable
form of the same call.

Kill switch: SQ_PROCESS_NONDUMPABLE=off (also 0/false/no). Side effect while on:
same-uid debuggers (py-spy, gdb -p) cannot attach without CAP_SYS_PTRACE.
"""

from __future__ import annotations

import logging
import os
import sys

_log = logging.getLogger(__name__)

PR_SET_DUMPABLE = 4
PR_GET_DUMPABLE = 3
_OFF = {"off", "0", "false", "no"}


def nondumpable_enabled() -> bool:
    return (os.getenv("SQ_PROCESS_NONDUMPABLE", "on") or "on").strip().lower() not in _OFF


def make_nondumpable() -> bool:
    """Mark the current process non-dumpable. True when applied. Never raises."""
    if not sys.platform.startswith("linux") or not nondumpable_enabled():
        return False
    try:
        import ctypes
        libc = ctypes.CDLL(None, use_errno=True)
        return libc.prctl(PR_SET_DUMPABLE, 0, 0, 0, 0) == 0
    except Exception as e:  # noqa: BLE001 — hardening is best-effort, never fatal
        _log.warning("PR_SET_DUMPABLE failed: %s", e)
        return False


def is_dumpable() -> bool | None:
    if not sys.platform.startswith("linux"):
        return None
    try:
        import ctypes
        return bool(ctypes.CDLL(None, use_errno=True).prctl(PR_GET_DUMPABLE, 0, 0, 0, 0))
    except Exception as e:  # noqa: BLE001
        _log.debug("PR_GET_DUMPABLE failed: %s", e)
        return None
