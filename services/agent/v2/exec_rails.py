"""v2/exec_rails.py — destructive-action rails, SHADOW mode (A+++ 2.4).

Two safety rails for the agentic executor, measurement-first:

  * secrets rail   — flag `secrets_rail`   (off|shadow, default off).
    When the executor reads, or the pre-commit staged set would commit,
    a file whose BASENAME matches a credential glob, emit one structured
    `secrets_rail_would_block` event ({path, operation: read|commit,
    spec/todo context when available}).
  * write confinement — flag `write_confine` (off|shadow, default off).
    On every write_file, resolve the target against the workspace root
    with os.path.commonpath (trailing-separator + /ws vs /ws2 prefix-
    collision safe) and emit `write_confine_would_block` when the
    resolved path escapes the root.

SHADOW ONLY: log what WOULD be blocked, block nothing. A false-positive
block mid-execution is a customer-facing failure — we measure first.
Fail-open contract: a rail crash must never affect execution; every
public observe_* call swallows its own errors AND logs the swallow.
claude_runner's `_rails_hook` is the final backstop (it also logs).

Pure logic (`matches_secret_glob`, `escapes_root`) is import-light and
fully unit-testable — no flags, no DB, no filesystem.
"""
from __future__ import annotations

import fnmatch
import os
import posixpath
from typing import Any, Iterable, Optional

from observability.logging import get_logger

log = get_logger("exec_rails")

# ── Credential globs — the ONE place this list lives ─────────────────────
# Matched (lowercased, fnmatchcase) against the BASENAME of the normalized
# path, so nested paths match too: node_modules/.env → matches `.env`,
# config/secrets.prod.json → matches `secrets*.json`. Decisions pinned by
# tests/test_exec_rails.py: `.env.local` matches (`.env.*`); `env.example`
# and `.environment` do NOT (no `*.env`/prefix glob — keep false positives
# near zero while we measure).
SECRET_GLOBS: tuple[str, ...] = (
    ".env",
    ".env.*",
    "*.pem",
    "*.key",
    "id_rsa*",
    "credentials*",
    "secrets*.json",
    "secrets*.yml",
    "secrets*.yaml",
    "*.p12",
    "*.keystore",
)

_VALID_MODES = ("off", "shadow")


# ── Pure logic (unit-testable, no I/O) ───────────────────────────────────

def matches_secret_glob(path: Any) -> Optional[str]:
    """First credential glob the path's basename matches, else None.

    Lowercases before fnmatchcase so matching is case-insensitive AND
    deterministic across platforms (plain fnmatch is os-dependent).
    """
    base = posixpath.basename(str(path or "").replace("\\", "/").rstrip("/")).lower()
    if not base:
        return None
    for pattern in SECRET_GLOBS:
        if fnmatch.fnmatchcase(base, pattern):
            return pattern
    return None


def escapes_root(path: Any, root: Any) -> bool:
    """True when `path` (absolute, or relative to `root`) resolves OUTSIDE
    `root`. Lexical only (normpath — no symlink resolution), mirroring the
    executor's own os.path.join/normpath resolution.

    commonpath-based, so it is trailing-separator safe and immune to the
    startswith prefix collision (/ws vs /ws2). NOTE: unlike the executor's
    legacy guard, an absolute path is NOT lstrip("/")-ed into the root — a
    confinement rail must judge the path the model actually asked for.
    Undecidable inputs (empty root, mixed drives) count as an escape:
    shadow-mode logs them for review; nothing is ever blocked.
    """
    root_s = str(root or "").strip()
    path_s = str(path or "").strip()
    if not root_s:
        return True  # no root to confine to — cannot prove containment
    root_n = os.path.normpath(root_s)
    if os.path.isabs(path_s):
        candidate = os.path.normpath(path_s)
    else:
        candidate = os.path.normpath(os.path.join(root_n, path_s))
    if os.path.isabs(root_n) != os.path.isabs(candidate):
        return True  # abs/rel mix — commonpath would raise; not provably inside
    return os.path.commonpath([root_n, candidate]) != root_n


# ── Flag plumbing (lazy, fail-open) ──────────────────────────────────────

def _flag_value(name: str) -> str:
    """Raw runtime-flag value (DB-backed). Split out so tests monkeypatch
    this one seam instead of the flags service."""
    from flags import get as _flags_get  # noqa: PLC0415 — lazy: DB-backed flags

    return str(_flags_get(name, default="off") or "off")


def _rail_mode(flag_name: str) -> str:
    """`off` | `shadow` for a rail flag; anything unrecognized (or any
    flags/DB failure) degrades to `off` — the rails never gate execution
    on flag-service health."""
    try:
        mode = _flag_value(flag_name).strip().lower()
        return mode if mode in _VALID_MODES else "off"
    except Exception as err:
        log.warning(
            "exec_rails_flag_read_failed",
            flag=flag_name,
            error=f"{type(err).__name__}: {str(err)[:160]}",
        )
        return "off"


def _ctx_fields(ctx: Optional[dict]) -> dict:
    """spec/todo context for events, when the caller has it (claude_runner
    seeds bctx['rails_meta'] from pr_meta). Missing → empty strings."""
    meta = (ctx or {}).get("rails_meta") or {}
    return {
        "spec_id": str(meta.get("spec_id") or ""),
        "todo_id": str(meta.get("todo_id") or ""),
    }


# ── Observe hooks (shadow: log-only, never block) ────────────────────────
# Fail-open contract: each observe_* swallows its own errors and LOGS the
# swallow (house rule: no silent excepts). Should the log call itself blow
# up, the exception escapes — claude_runner's `_rails_hook` is the final
# backstop and logs that too. Execution is never gated on rail health.

def observe_read(path: Any, ctx: Optional[dict] = None) -> None:
    """Secrets rail, read surface — called by the executor's read_file tool."""
    try:
        if _rail_mode("secrets_rail") != "shadow":
            return
        pattern = matches_secret_glob(path)
        if pattern:
            log.warning(
                "secrets_rail_would_block",
                operation="read",
                path=str(path)[:512],
                glob=pattern,
                **_ctx_fields(ctx),
            )
    except Exception as err:
        log.error("exec_rails_swallowed", rail="secrets_rail", surface="read",
                  error=f"{type(err).__name__}: {str(err)[:200]}")


def observe_commit(staged_paths: Optional[Iterable[Any]], ctx: Optional[dict] = None) -> None:
    """Secrets rail, commit surface — called with the would-be-committed
    path set (staged + untracked) BEFORE the legacy deny-strip runs, so we
    measure what this rail alone would have caught."""
    try:
        if _rail_mode("secrets_rail") != "shadow":
            return
        fields = _ctx_fields(ctx)
        for p in staged_paths or ():
            pattern = matches_secret_glob(p)
            if pattern:
                log.warning(
                    "secrets_rail_would_block",
                    operation="commit",
                    path=str(p)[:512],
                    glob=pattern,
                    **fields,
                )
    except Exception as err:
        log.error("exec_rails_swallowed", rail="secrets_rail", surface="commit",
                  error=f"{type(err).__name__}: {str(err)[:200]}")


def observe_write(path: Any, root: Any, ctx: Optional[dict] = None) -> None:
    """Write-confinement rail — called by the executor's write_file tool
    with the RAW requested path and the workspace root (the `cwd` the
    executor resolves every tool path against)."""
    try:
        if _rail_mode("write_confine") != "shadow":
            return
        if escapes_root(path, root):
            log.warning(
                "write_confine_would_block",
                operation="write",
                path=str(path)[:512],
                root=str(root)[:512],
                **_ctx_fields(ctx),
            )
    except Exception as err:
        log.error("exec_rails_swallowed", rail="write_confine", surface="write",
                  error=f"{type(err).__name__}: {str(err)[:200]}")
