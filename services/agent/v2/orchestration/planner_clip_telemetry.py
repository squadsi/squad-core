"""Planner context clip telemetry (clipfix 2026-11-07) — TELEMETRY ONLY, zero behaviour change.

unified.run_unified_analysis head-clips the planner's '## Project Context' at SQ_PLAN_CONTEXT_CHARS (16 000).
_build_analyzer_context puts the project vibe docs first, so on most milestones the clip drops the original request
and the memory blocks (_planner_extra_parts) behind them. Today that can only be reconstructed offline; this emits
ONE structured line per planning run (spec_pipeline._plan_milestone) so it can be measured live:

    planner_context_clip  milestone_id tenant_id todo_id cap context_chars clipped docs_prefix_chars
                          request_frac mem_chars mem_frac mem_blocks_* mem_lost_tags language_frac prior_fail elapsed_us

Contract:
  * READ-ONLY on its inputs: never mutates the context / parts / milestone; returns a dict only for tests.
  * Never raises, never blocks planning: everything is inside one try; a failure logs at debug and returns {}.
  * No content in the log line (observability.log_privacy): lengths, fractions, ids, and memory-block header
    TAGS only (the block's own '## ...' heading, reduced to [A-Za-z0-9 _/&+-], <= 40 chars).
  * No DB writes, no LLM calls, no network. Cost: a handful of str.find over the context (~microseconds).
  * Kill switch: plan-clip-telemetry off (env; default on).
"""
from __future__ import annotations

import contextlib
import os
import re
import time
from typing import Any, Iterable, Optional

from observability.logging import get_logger

_log = get_logger("squadcode.planner_clip_telemetry")

REQUEST_HDR = "## Original user request\n"
GROUNDING_HDR = "## Design grounding"
LANGUAGE_HDR = "## Output language\n"
_HDR = re.compile(r"^\s*#{1,4}\s+([^\n]{1,120})")
_TAG_UNSAFE = re.compile(r"[^A-Za-z0-9 _/&+\-]+")
_PROBE = 200          # chars used to locate a block inside the composed context
_MAX_TAGS = 12


def enabled() -> bool:
    return True


def context_cap() -> int:
    """The SAME cap unified.run_unified_analysis applies (kept in step by test)."""
    try:
        return int(os.getenv("SQ_PLAN_CONTEXT_CHARS", "16000") or "16000")
    except (TypeError, ValueError) as e:
        _log.debug("planner_context_clip_cap_unparsable", error_type=type(e).__name__)
        return 16000


def _tag(block: str) -> str:
    m = _HDR.match(block or "")
    if not m:
        return "untitled"
    t = _TAG_UNSAFE.sub(" ", m.group(1)).strip()
    t = re.sub(r"\s+", " ", t)[:40].strip()
    return t or "untitled"


def _get(obj: Any, key: str) -> str:
    """dict / Record / anything with .get — never raises."""
    try:
        g = getattr(obj, "get", None)
        return str((g(key) if callable(g) else "") or "")[:40]
    except Exception as e:  # noqa: BLE001 - id lookup is best effort
        _log.debug("planner_context_clip_id_failed", key_name=key, error_type=type(e).__name__)
        return ""


def _kept(pos: int, length: int, cap: int) -> int:
    return max(0, min(length, cap - pos)) if pos >= 0 else 0


def _frac(kept: int, length: int) -> float:
    return round(kept / length, 3) if length > 0 else -1.0


def measure(context: str, *, extra_parts: Optional[Iterable[Any]] = None, user_message: str = "",
            cap: Optional[int] = None) -> dict:
    """Pure: how much of each part of `context` survives context[:cap]."""
    ctx = context if isinstance(context, str) else str(context or "")
    # plan-protected-context (2026-11-09): the protected section sits OUTSIDE the clip - measure the clip on the
    # clippable part only and report the protected part on its own (protected_* fields).
    from v2.orchestration import planner_protected as _ppc  # noqa: PLC0415
    prot = _ppc.measure(ctx)
    ctx = _ppc.split(ctx)[1]
    cap = context_cap() if cap is None else int(cap)
    n = len(ctx)

    parts = [str(p) for p in (extra_parts or []) if p is not None and str(p).strip()]
    mem = "\n\n".join(parts).strip()       # what _build_analyzer_context inserts (extra.strip())
    mem_pos = ctx.find(mem[:_PROBE]) if mem else -1
    mem_kept = _kept(mem_pos, len(mem), cap)

    req_pos = ctx.find(REQUEST_HDR) if (user_message or "").strip() else -1
    req_len = len(REQUEST_HDR) + len((user_message or "").strip()) if req_pos >= 0 else 0
    lang_pos = ctx.find(LANGUAGE_HDR)
    lang_len = (n - lang_pos) if lang_pos >= 0 else 0   # language block is always the last block
    grd_pos = ctx.find(GROUNDING_HDR)

    # docs prefix = everything before the first non-vibe block (grounding / request / memory / language).
    starts = [p for p in (grd_pos, req_pos, mem_pos, lang_pos) if p >= 0]
    docs_prefix = min(starts) if starts else n

    kept_n = partial_n = lost_n = unloc_n = 0
    lost_tags: list[str] = []
    for p in parts:
        s = p.strip()
        pos = ctx.find(s[:_PROBE])
        if pos < 0:
            unloc_n += 1
            continue
        k = _kept(pos, len(s), cap)
        if k >= len(s):
            kept_n += 1
            continue
        if k > 0:
            partial_n += 1
        else:
            lost_n += 1
        if len(lost_tags) < _MAX_TAGS:
            lost_tags.append(_tag(s))

    return dict(
        cap=cap, context_chars=n, clipped=n > cap, over_chars=max(0, n - cap),
        docs_prefix_chars=docs_prefix,
        request_frac=(1.0 if prot.get("protected_request") else _frac(_kept(req_pos, req_len, cap), req_len)),
        **prot,
        mem_chars=len(mem), mem_start_chars=(mem_pos if mem_pos >= 0 else None),
        mem_kept_chars=mem_kept, mem_frac=_frac(mem_kept, len(mem)),
        mem_blocks_total=len(parts), mem_blocks_kept=kept_n, mem_blocks_partial=partial_n,
        mem_blocks_lost=lost_n, mem_blocks_unlocated=unloc_n, mem_lost_tags=lost_tags,
        language_frac=_frac(_kept(lang_pos, lang_len, cap), lang_len),
    )


def emit(context: Any, *, extra_parts: Optional[Iterable[Any]] = None, user_message: Any = "",
         milestone: Any = None, session: Any = None, todo: Any = None, prior_fail: bool = False) -> dict:
    """Log ONE 'planner_context_clip' line for this planning run. Never raises; never changes anything."""
    try:
        t0 = time.perf_counter()
        rec = measure(context if isinstance(context, str) else str(context or ""),
                      extra_parts=list(extra_parts or []), user_message=str(user_message or ""))
        rec.update(
            milestone_id=_get(milestone, "id"),
            tenant_id=_get(session, "tenant_id") or _get(milestone, "tenant_id"),
            todo_id=_get(todo, "id"),
            prior_fail=bool(prior_fail),
            elapsed_us=int((time.perf_counter() - t0) * 1e6),
        )
        _log.info("planner_context_clip", **rec)
        return rec
    except Exception as e:  # noqa: BLE001 - telemetry must never break planning
        with contextlib.suppress(Exception):
            _log.debug("planner_context_clip_failed", error_type=type(e).__name__)
        return {}


__all__ = ["emit", "measure", "context_cap", "enabled"]
