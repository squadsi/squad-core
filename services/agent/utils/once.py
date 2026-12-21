"""utils/once.py - "do this exactly once per key within a TTL", shared by
the Slack webhook edge (api/) and the orchestrator so both sides dedupe on
the SAME key (e.g. the instant approve ack). Cross-worker via Redis NX when
reachable, in-process fallback otherwise. Never raises."""
from __future__ import annotations

import os
import threading
import time
from typing import Any

from observability.logging import get_logger

_log = get_logger("squadcode.once")
_mem: dict = {}
_vals: dict = {}
_lock = threading.Lock()
_client: Any = None


def _redis():
    global _client
    if _client is False:
        return None
    if _client is not None:
        return _client
    try:
        import redis as _r
        c = _r.from_url(os.getenv("REDIS_URL", "redis://localhost:6379/0"),
                        socket_connect_timeout=1, socket_timeout=1, decode_responses=True)
        c.ping()
        _client = c
    except Exception as e:
        _log.info("once.redis_unavailable_using_memory", error=str(e)[:120])
        _client = False
        return None
    return _client


def claim_once(key: str, ttl_s: int = 120) -> bool:
    """True exactly once per key within ttl_s."""
    r = _redis()
    if r is not None:
        try:
            return bool(r.set(f"sq:once:{key}", "1", nx=True, ex=ttl_s))
        except Exception as e:
            _log.warning("once.redis_claim_failed", error=str(e)[:120])
    now = time.time()
    with _lock:
        for k, exp in list(_mem.items()):
            if exp <= now:
                _mem.pop(k, None)
        if key in _mem:
            return False
        _mem[key] = now + ttl_s
        return True


def claim_value(key: str, value: str, ttl_s: int = 120) -> tuple[bool, str]:
    """First writer wins: (True, value) for the first claim of key within
    ttl_s, else (False, the value stored by the winner)."""
    r = _redis()
    if r is not None:
        try:
            k = f"sq:once:{key}"
            if r.set(k, value, nx=True, ex=ttl_s):
                return True, value
            return False, (r.get(k) or "")
        except Exception as e:
            _log.warning("once.redis_claim_failed", error=str(e)[:120])
    now = time.time()
    with _lock:
        for k, exp in list(_mem.items()):
            if exp <= now:
                _mem.pop(k, None)
                _vals.pop(k, None)
        if key in _mem:
            return False, _vals.get(key, "")
        _mem[key] = now + ttl_s
        _vals[key] = value
        return True, value


def release(key: str) -> None:
    """Undo a claim (e.g. the action it guarded failed)."""
    r = _redis()
    if r is not None:
        try:
            r.delete(f"sq:once:{key}")
        except Exception as e:
            _log.warning("once.redis_release_failed", error=str(e)[:120])
    with _lock:
        _mem.pop(key, None)
        _vals.pop(key, None)


def _reset_for_tests() -> None:
    global _client
    _client = False
    with _lock:
        _mem.clear()
        _vals.clear()
