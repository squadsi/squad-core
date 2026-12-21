"""v2/agents/diagnosis/repeat_area.py — the "repeat-area" detector (SHADOW, slice 1).

The lesson from the Example SCORM incident (2026-07-30): a tenant filed ~10 specs
on ONE area ("scorm attendance/progress not recorded"), each got a "completed"
BUILD, and the problem never moved — because the real cause was upstream of the
layer every spec touched. When a tenant is BACK on an area that already has
several completed specs, that is the single strongest signal that the previous
fixes did NOT hit the root cause, and the right move is to DIAGNOSE (widen the
search / localize) rather than build the same layer again.

This module is deliberately tiny and evidence-driven:
  * `detect_repeat_area(...)` is PURE (prior specs injected) → unit-tested.
  * `fetch_tenant_specs(...)` is the best-effort DB read (never raises).
The orchestrator wires them as a LOG-ONLY shadow — zero behaviour change — so we
first MEASURE how often the pattern fires before letting it steer anything.
"""
from __future__ import annotations

import re
from dataclasses import dataclass

from observability.logging import get_logger

_log = get_logger("squadcode.diagnosis.repeat_area")

# Common English/Arabic filler + generic build/bug verbs that carry no "area"
# meaning — dropping them keeps the overlap on the DOMAIN nouns (scorm, coupon,
# attendance, certificate, …) that actually identify a repeat.
_STOP = frozenset("""
a an the this that these those of to in on at for and or but if is are be been was
were it its with as by from into out we i you he she they my your our their me us
not no yes get got make made add fix build create update change set use need want
please can could would should will just now new also only more most any all some
course courses page portal problem issue error working work still again when where
what why how which who into onto about over under after before does did done being
""".split())

# strip Slack decorations / URLs / attachment markers before tokenizing
_URL = re.compile(r"https?://\S+|<[^>]+>|\[[^\]]*\]|—+")
_TOK = re.compile(r"[a-z0-9؀-ۿ]{3,}")  # ≥3 chars, latin+arabic


@dataclass
class RepeatAreaSignal:
    """A confirmed repeat: N prior completed specs overlap this request's area."""
    count: int
    matched_spec_ids: list[str]
    keywords: list[str]
    recommendation: str


def significant_tokens(text: str) -> set[str]:
    """Lowercased, de-Slacked, stopword-filtered significant tokens of a message.
    These are the domain nouns that identify the AREA of a request."""
    if not text:
        return set()
    cleaned = _URL.sub(" ", str(text).lower())
    return {t for t in _TOK.findall(cleaned) if t not in _STOP}


_DONE_STATES = frozenset({"completed", "partial_success"})


def detect_repeat_area(
    message: str,
    prior_specs: list[dict],
    *,
    min_prior: int = 2,
    min_overlap: int = 2,
) -> RepeatAreaSignal | None:
    """PURE. Return a signal when ≥`min_prior` prior COMPLETED specs each share
    ≥`min_overlap` significant tokens with `message` (topic/area overlap).

    `prior_specs`: list of dicts with keys `id`, `user_message`, `state`.
    Only completed / partial_success priors count — a repeat is meaningful only
    when the earlier attempt was believed DONE yet the tenant is back. Returns
    None (no signal) on anything below threshold — the safe default."""
    cur = significant_tokens(message)
    if len(cur) < min_overlap:
        return None
    matched: list[str] = []
    keywords: set[str] = set()
    for s in prior_specs or []:
        if str((s or {}).get("state", "")).lower() not in _DONE_STATES:
            continue
        shared = cur & significant_tokens((s or {}).get("user_message") or "")
        if len(shared) >= min_overlap:
            matched.append(str(s.get("id", "")))
            keywords |= shared
    if len(matched) < min_prior:
        return None
    return RepeatAreaSignal(
        count=len(matched),
        matched_spec_ids=matched[:10],
        keywords=sorted(keywords)[:8],
        recommendation=(
            f"diagnose-first: {len(matched)} prior COMPLETED specs share this "
            "area yet the tenant is back — the earlier layer is likely NOT the "
            "root cause; localize the failure (other repos / deployment / "
            "runtime) before building the same layer again."
        ),
    )


def fetch_tenant_specs(
    tenant_id: str,
    *,
    exclude_session: str = "",
    limit: int = 60,
) -> list[dict]:
    """Best-effort read of a tenant's recent specs (id, user_message, state).
    Never raises — returns [] on any error so the shadow hook is fail-safe."""
    if not tenant_id:
        return []
    try:
        import db as _db  # noqa: PLC0415
        with _db.get_cursor() as cur:
            cur.execute(
                """
                SELECT id, user_message, state
                FROM specs
                WHERE tenant_id = %s AND session_id <> %s
                ORDER BY created_at DESC
                LIMIT %s
                """,
                (tenant_id, exclude_session or "", limit),
            )
            rows = cur.fetchall() or []
        return [dict(r) for r in rows]
    except Exception as e:  # noqa: BLE001
        _log.debug("repeat_area_fetch_failed", error=str(e)[:120])
        return []
