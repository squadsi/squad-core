"""job_queue/push_lock.py — git push lock renewed while the push is alive
(week-3 item 8, audit B1).

Pre-fix `_lheavy_push_branch` ran `git push` SYNCHRONOUSLY on the event loop with
timeout=900s while the session kickoff lock's TTL is 600s: the heartbeat that
renews that lock could not run during a slow push, so a peer container could
steal the session lock and run the same todo twice.

:
  * the push runs OFF the loop (asyncio.to_thread) → every heartbeat (kickoff
    lock, milestone claim, durable job lease) keeps renewing during the push;
  * a per-(repo, branch) TTL lock in `system_locks` serialises concurrent pushes
    of the same branch and is RENEWED every SQ_PUSH_LOCK_RENEW_S while the
    push is alive (a dead holder's lock expires after the TTL);
  * the push timeout is clamped BELOW both the lock TTL and the kickoff-lock
    TTL (invariant pinned by tests), so a push can never outlive its lock.
Fail-open on lock plumbing: a DB error or a lock still held after the wait
→ log `push_lock_contended` and push anyway (never block customer work; the
non-fast-forward recovery in _lheavy_push_branch handles a racing push).
"""
from __future__ import annotations

import asyncio
import contextlib
import os
import socket
import uuid
from typing import AsyncIterator

from observability.logging import get_logger

_logger = get_logger("squadcode.push_lock")


def enabled() -> bool:
    return True


def _int(name: str, default: int, floor: int) -> int:
    raw = (os.getenv(name, "") or "").strip()
    return max(floor, int(raw) if raw.isdigit() else default)


def lock_ttl_s() -> int:
    return _int("SQ_PUSH_LOCK_TTL_S", 600, 60)


def renew_every_s() -> int:
    return min(_int("SQ_PUSH_LOCK_RENEW_S", 10, 1), max(1, lock_ttl_s() // 6))


def wait_s() -> int:
    return _int("SQ_PUSH_LOCK_WAIT_S", 120, 0)


def _kickoff_ttl_s() -> int:
    try:
        from v2.heartbeat import KICKOFF_STALE_AFTER_S  # noqa: PLC0415
        return int(KICKOFF_STALE_AFTER_S)
    except Exception as e:  # noqa: BLE001
        _logger.warning(f"[push_lock] kickoff TTL import failed ({e}); using env")
        return _int("SQ_KICKOFF_STALE_AFTER_S", 600, 60)


def push_timeout_s() -> int:
    """Configured push timeout (default 300s) clamped to stay at least 60s
    below BOTH the push-lock TTL and the session kickoff-lock TTL."""
    want = _int("SQ_PUSH_TIMEOUT_S", 300, 30)
    ceiling = min(lock_ttl_s(), _kickoff_ttl_s()) - 60
    return max(30, min(want, ceiling))


_HOLDER_BASE = f"{socket.gethostname()}-{os.getpid()}"


def _cursor():
    import db  # noqa: PLC0415
    return db.get_cursor()


def try_acquire(name: str, holder: str, ttl_s: int) -> bool:
    with _cursor() as cur:
        cur.execute(
            """
            INSERT INTO system_locks (name, holder, acquired_at, renewed_at)
            VALUES (%s, %s, NOW(), NOW())
            ON CONFLICT (name) DO UPDATE
              SET holder = EXCLUDED.holder, acquired_at = NOW(), renewed_at = NOW()
              WHERE system_locks.renewed_at < NOW() - make_interval(secs => %s)
                 OR system_locks.holder = EXCLUDED.holder
            RETURNING holder
            """,
            (name, holder, ttl_s),
        )
        row = cur.fetchone()
        return bool(row) and dict(row).get("holder") == holder


def renew(name: str, holder: str) -> bool:
    with _cursor() as cur:
        cur.execute(
            "UPDATE system_locks SET renewed_at = NOW() "
            "WHERE name = %s AND holder = %s RETURNING name",
            (name, holder),
        )
        return cur.fetchone() is not None


def release(name: str, holder: str) -> bool:
    with _cursor() as cur:
        cur.execute(
            "DELETE FROM system_locks WHERE name = %s AND holder = %s RETURNING name",
            (name, holder),
        )
        return cur.fetchone() is not None


def _log(event: str, **kw) -> None:
    _logger.info(f"[push_lock] {event} " + " ".join(f"{k}={v}" for k, v in kw.items()))


@contextlib.asynccontextmanager
async def held(name: str, *, poll_s: float = 2.0) -> AsyncIterator[bool]:
    """Hold the TTL lock `name` for the body, renewing it in the background.
    Yields True if acquired, False if we proceeded without it (fail-open)."""
    holder = f"{_HOLDER_BASE}-{uuid.uuid4().hex[:8]}"
    ttl = lock_ttl_s()
    acquired = False
    loop = asyncio.get_running_loop()
    deadline = loop.time() + wait_s()
    while True:
        try:
            acquired = await asyncio.to_thread(try_acquire, name, holder, ttl)
        except Exception as e:  # noqa: BLE001
            _logger.warning(f"[push_lock] acquire_error_fail_open name={name} error={str(e)[:160]}")
            break
        if acquired or loop.time() >= deadline:
            break
        await asyncio.sleep(poll_s)
    if not acquired:
        _log("push_lock_contended", name=name, waited_s=wait_s())

    async def _renew_loop() -> None:
        every = renew_every_s()
        while True:
            await asyncio.sleep(every)
            try:
                if not await asyncio.to_thread(renew, name, holder):
                    _log("renew_lost", name=name)
                    return
            except Exception as e:  # noqa: BLE001
                _logger.warning(f"[push_lock] renew_error name={name} error={str(e)[:160]}")

    renewer = asyncio.create_task(_renew_loop()) if acquired else None
    if acquired:
        _log("acquired", name=name, ttl_s=ttl, push_timeout_s=push_timeout_s())
    try:
        yield acquired
    finally:
        if renewer is not None:
            renewer.cancel()
            with contextlib.suppress(BaseException):
                await renewer
        if acquired:
            try:
                await asyncio.to_thread(release, name, holder)
            except Exception as e:  # noqa: BLE001 — TTL clears it
                _logger.warning(f"[push_lock] release_error name={name} error={str(e)[:160]}")


async def push_branch(run, *, ws_path: str, branch: str, repo_full: str, env: dict):
    """`git push origin <branch>` for _lheavy_push_branch. `run` is its
    scrubbed subprocess runner. Flag OFF → the legacy call, unchanged (blocking,
    timeout 900s). Flag ON → off the event loop, under the renewed per-branch
    lock, with a timeout clamped below every lock TTL."""
    cmd = ["git", "push", "origin", branch]
    from v2 import base_branch_guard as _bbg  # noqa: PLC0415 — never-push-base
    _hd = _bbg.remote_head(lambda a: run(a, cwd=ws_path, capture_output=True, timeout=30, env=env))
    refused = _bbg.refuse_push(branch, remote=_hd, repo=repo_full)
    if refused:
        import subprocess  # noqa: PLC0415
        return subprocess.CompletedProcess(cmd, 1, stdout=b"", stderr=refused.encode())
    async with held(f"push:{repo_full}:{branch}"):
        return await asyncio.to_thread(run, cmd, cwd=ws_path, capture_output=True,
                                       timeout=push_timeout_s(), env=env)
