"""v2/spec_auto_review.py — the automated spec review loop (2026-08-11).

The founder review loop (ischecked/rate/didimprove) was MANUAL — a completed
spec only got reviewed when a human pulled it. So finished specs piled up
un-reviewed and the false-completes sailed through. This runs a review
AUTOMATICALLY on every terminal spec.

Design: DETERMINISTIC-first. The 40-spec audit (SQUAD_40SPEC_REVIEW_2026-08-11)
showed the dominant Squad defects are all detectable from spec METADATA — no LLM
or PR-diff read required:
  • false-complete: state=completed but shipped nothing / a milestone failed /
    a milestone BLOCKED / hit planner_emitted_empty_plan.
  • no-proof: the redgreen verdicts in analysis are all inconclusive.
  • recurrence: the same tenant re-reported a near-identical ask that a recent
    spec already "completed" (Squad rebuilding instead of debugging root).

`assess_spec` is a pure function (fully unit-tested). The loop pulls terminal
un-reviewed specs, assesses each, records the verdict via set_spec_review, feeds
low ratings to the failure ledger, and returns the low-rated ones so the caller
can alert the founder. Flag-(default off).
"""
from __future__ import annotations

import json
import re
from typing import Any, Optional

from v2.states import SPEC_TERMINAL as _TERMINAL  # single state source (P0.2)

# The subset of terminal states that mean "Squad shipped a fix" — used only by
# the recurrence detector to decide whether a prior spec already claimed to
# solve this ask. NOT a lifecycle list; derived from the canonical set so it
# can't drift (excludes the no-work / failure terminals).
_SHIPPED_TERMINAL = _TERMINAL - {
    "failed", "generation_failed", "cancelled", "expired", "rejected",
    "no_changes_needed",
}

# last_error / milestone-data markers that prove a milestone did NOT actually
# deliver even though the spec may read "completed".
_BLOCKED_MARKERS = (
    "planner_emitted_empty_plan", "cascade_abort", "plan_hallucinated_files",
    "blocked", "exhausted retries", "heartbeat_stall", "no plan can be formed",
    "ran out of investigation", "empty machine_plan",
)


def _milestone_pr_urls(milestones: list) -> list[str]:
    out = []
    for m in milestones or []:
        u = (m or {}).get("pr_url") or ""
        if isinstance(u, str) and u.strip():
            out.append(u.strip())
    return out


def _any_milestone_failed(milestones: list) -> bool:
    return any((m or {}).get("status", "").lower() == "failed"
               for m in (milestones or []))


def _milestone_blocked_marker(milestones: list) -> str:
    for m in milestones or []:
        data = (m or {}).get("data") or {}
        blob = ""
        if isinstance(data, dict):
            blob = " ".join(str(data.get(k) or "") for k in
                            ("last_error", "plan_error", "blocked_reason"))
        blob = (blob + " " + str((m or {}).get("last_error") or "")).lower()
        for mk in _BLOCKED_MARKERS:
            if mk in blob:
                return mk
    return ""


def _redgreen_all_inconclusive(analysis: Any) -> Optional[bool]:
    """True when the spec carries redgreen verdicts and EVERY one is
    inconclusive / unconfirmed (no confirmed red→green). None when there are no
    redgreen entries at all (can't judge proof)."""
    obj = analysis
    if isinstance(obj, str):
        try:
            obj = json.loads(obj)
        except Exception:
            return None
    if not isinstance(obj, dict):
        return None
    rg = obj.get("redgreen")
    if not isinstance(rg, dict) or not rg:
        return None
    verdicts = []
    for v in rg.values():
        if isinstance(v, dict):
            verdicts.append(bool(v.get("confirmed")))
    if not verdicts:
        return None
    return not any(verdicts)  # all unconfirmed → True


def assess_spec(spec: dict, milestones: list, *, recurrence: bool = False) -> dict:
    """PURE verdict for one terminal spec. Returns
    {rate:1-5, didimprove:bool, signals:[...], reason:str}.

    Rating rubric (lower = worse, 5 = no Squad change needed):
      • state=failed / cancelled with nothing shipped        → 1-2
      • completed but shipped nothing / a milestone failed /
        a milestone BLOCKED (false-complete)                 → 2
      • recurrence of a recently-completed ask               → 2
      • completed with a PR but zero behavioural proof        → 3
      • honest no_changes_needed / clean partial              → 4
      • completed with a PR and no defect signal              → 4 (5 only when
        proof is confirmed — which today ~never happens)
    didimprove = any Squad-defect signal fired (worth a fix/measure).
    """
    state = (spec.get("state") or "").lower()
    signals: list[str] = []
    prs = _milestone_pr_urls(milestones)
    blocked_mk = _milestone_blocked_marker(milestones)
    ms_failed = _any_milestone_failed(milestones)
    no_proof = _redgreen_all_inconclusive(spec.get("analysis"))

    rate = 4
    if state in ("failed", "generation_failed"):
        rate = 2 if prs else 1
        signals.append("terminal_failed")
    elif state == "cancelled":
        rate = 2
        signals.append("cancelled")
    elif state == "rejected":
        rate = 3
        signals.append("rejected_version")
    elif state == "no_changes_needed":
        rate = 4
        signals.append("no_changes")
    elif state == "completed_unverified":
        rate = 3
        signals.append("unverified")
    elif state in ("completed", "partial_success"):
        # false-complete detectors (the dominant defect class)
        if not prs:
            rate = 2
            signals.append("false_complete_no_pr")
        if ms_failed:
            rate = min(rate, 2)
            signals.append("false_complete_failed_milestone")
        if blocked_mk:
            rate = min(rate, 2)
            signals.append(f"blocked_milestone:{blocked_mk}")
        if state == "partial_success":
            rate = min(rate, 3)
            signals.append("partial")

    if recurrence:
        rate = min(rate, 2)
        signals.append("recurrence")

    # no-proof is a cap, not a floor: a completed spec with a PR but no
    # confirmed red→green can't be a clean 5, but it's not as bad as a
    # false-complete.
    if no_proof and rate >= 4:
        rate = 3
        signals.append("no_behavioural_proof")
    elif no_proof:
        signals.append("no_behavioural_proof")

    rate = max(1, min(5, rate))
    didimprove = bool(signals) and signals != ["no_changes"]
    reason = ", ".join(signals) if signals else "clean terminal, PR shipped"
    return {"rate": rate, "didimprove": didimprove,
            "signals": signals, "reason": reason}


# ── recurrence detection ─────────────────────────────────────────────────────
_WORD = re.compile(r"[a-z0-9]{4,}")
_STOP = frozenset({"scorm", "course", "courses", "portal", "study", "student",
                   "error", "issue", "still", "same", "when", "with", "from",
                   "this", "that", "page", "user", "users", "please", "http",
                   "https", "exampleacademy"})


def _fingerprint(text: str) -> set:
    """Content fingerprint — Unicode/Arabic-aware (v2/text_sim) since Phase 8:
    the old [a-z0-9]{4,} regex reduced an Arabic request to {word, excel}, so
    two byte-identical Arabic messages were never a recurrence."""
    from v2 import text_sim as _ts  # noqa: PLC0415
    toks = sorted(t for t in _ts.tokens(text or "") if t not in _STOP)
    return set(toks[:60])


def is_recurrence(spec: dict, prior_specs: list) -> bool:
    """True when a RECENT terminal spec for the SAME tenant addressed a
    near-identical ask (Squad rebuilding instead of debugging root). `prior_specs`
    are other terminal specs for this tenant created BEFORE this one. Jaccard
    overlap of content fingerprints >= 0.5 on a completed/partial prior = a
    recurrence signal."""
    return bool(recurrence_of(spec, prior_specs))


def recurrence_of(spec: dict, prior_specs: list) -> list:
    """The prior shipped specs this spec RECURS (ids), newest first. Jaccard >=
    0.5 on the fingerprint OR char-gram similarity >= 0.6 (text_sim) — a
    2-token request is judged too (the old len(fp) < 3 dead zone is gone; one
    token is still too little to call a repeat)."""
    from v2 import text_sim as _ts  # noqa: PLC0415
    msg = spec.get("user_message") or ""
    fp = _fingerprint(msg)
    if len(fp) < 2:
        return []
    tid = spec.get("tenant_id") or ""
    out = []
    for p in prior_specs or []:
        if (p.get("tenant_id") or "") != tid:
            continue
        if (p.get("state") or "").lower() not in _SHIPPED_TERMINAL:
            continue
        pm = p.get("user_message") or ""
        pfp = _fingerprint(pm)
        if not pfp:
            continue
        inter = len(fp & pfp)
        union = len(fp | pfp) or 1
        if inter / union >= 0.5 or _ts.similarity(msg, pm) >= 0.6:
            out.append(str(p.get("id") or ""))
    return out


# ── the loop (thin DB wrappers around the pure core) ─────────────────────────
def _prior_terminal_specs(tenant_id: str, before_created_at: Any,
                          limit: int = 15) -> list[dict]:
    """Recent COMPLETED/partial specs for this tenant created before the one
    under review — the recurrence corpus. Best-effort; [] on any error."""
    if not tenant_id or before_created_at is None:
        return []
    try:
        import db  # noqa: PLC0415
        with db.get_cursor() as cur:
            cur.execute(
                "SELECT id, tenant_id, user_message, state, created_at "
                "FROM specs WHERE tenant_id = %s AND created_at < %s "
                "AND state IN ('completed','partial_success','completed_unverified') "
                "ORDER BY created_at DESC LIMIT %s",
                (tenant_id, before_created_at, limit),
            )
            return [dict(r) for r in (cur.fetchall() or [])]
    except Exception:
        return []


def is_squad_failure(*, state: str, rate: int, signals: list,
                     recurrence: bool) -> bool:
    """PURE: is this terminal spec a genuinely Squad-caused failure worth a
    NEGATIVE lesson? Recurrence (same ask re-attempted, not root-fixed) always
    qualifies. Otherwise: a low rating (<=2) WITH a real failure signal, and NOT
    a user cancel/reject/expire (not Squad's mistake) and NOT unverified-only (a
    verification gap, not a wrong approach)."""
    real = [s for s in (signals or []) if s not in ("no_behavioural_proof", "no_changes")]
    if recurrence:
        return True
    # Phase 8: an unverified completion whose success gate carries a HARD
    # blocker (Jev false completion / failed repair) is a wrong approach, not
    # just a verification gap — learn it.
    if any(str(s).startswith("gate_blocker:") for s in real):
        return True
    return (int(rate) <= 2 and bool(real)
            and str(state).lower() not in ("cancelled", "rejected", "expired"))


def review_one_spec(spec_id: str) -> Optional[dict]:
    """Assess ONE terminal spec, persist the verdict (ischecked/rate/didimprove),
    and feed a low rating to the failure ledger. Returns the verdict dict (with
    spec_id/ref_code/state) or None if the spec isn't terminal / not found."""
    from v2.spec import (  # noqa: PLC0415
        get_spec,
        list_milestones_for_spec,
        set_spec_review,
    )
    spec = get_spec(spec_id)
    if not spec or (spec.get("state") or "").lower() not in _TERMINAL:
        return None
    milestones = list_milestones_for_spec(spec_id) or []
    prior = _prior_terminal_specs(spec.get("tenant_id"), spec.get("created_at"))
    rec_ids = recurrence_of(spec, prior)
    rec = bool(rec_ids)
    verdict = assess_spec(spec, milestones, recurrence=rec)
    try:
        from v2 import memory_health as _mh  # noqa: PLC0415
        from v2.orchestration import success_gate as _sg  # noqa: PLC0415
        _bk = sorted({str(b.get("kind")) for b in _sg.blockers_of(spec.get("analysis"))})
        for k in _bk:
            verdict["signals"].append(f"gate_blocker:{k}")
        if _bk:
            verdict["rate"] = min(verdict["rate"], 2)
            verdict["reason"] = ", ".join(verdict["signals"])
        _mh.record("recurrence", "check", tenant_id=spec.get("tenant_id"), spec_id=spec_id,
                   n=len(prior))
        if rec:
            _mh.record("recurrence", "hit", tenant_id=spec.get("tenant_id"), spec_id=spec_id,
                       n=len(rec_ids), detail={"of": rec_ids[:5]})
    except Exception as _mhe:  # noqa: BLE001
        from observability.logging import get_logger as _gl  # noqa: PLC0415
        _gl("auto_review").debug("recurrence_telemetry_skipped", error=type(_mhe).__name__)
    try:
        set_spec_review(spec_id, ischecked=True, rate=verdict["rate"],
                        didimprove=verdict["didimprove"])
    except Exception:
        return None
    if verdict["rate"] <= 2:
        try:
            from observability import pipeline_events  # noqa: PLC0415
            pipeline_events.record(
                kind="failure_cause", ok=False, spec_id=spec_id,
                tenant_id=spec.get("tenant_id"), stage="auto_review",
                detail={"cause": "low_quality_spec", "rate": verdict["rate"],
                        "signals": verdict["signals"][:6]})
        except Exception:
            pass

    # Learning memory (M0 capture) — the GAP the audit found: capture fired only
    # on customer_revise + feature_correct (rare), so the dominant AUTO failures
    # (failed / false-complete / RECURRENCE) were never learned — the lessons
    # table stayed empty and recall always injected nothing. A genuinely-failed
    # terminal spec (NOT a user cancel, NOT unverified-only) is a negative lesson:
    # situation = the request, antipattern = why it failed. RECURRENCE (same ask
    # re-attempted) is the strongest signal — it's exactly the repeat-bug churn.
    # Feeds distill→promote→retrieve so spec-gen stops repeating it. record_event
    # self-gates (SQ_LESSONS_ENABLED) + never raises.
    _rl_state = (spec.get("state") or "").lower()
    _rl_real = [s for s in verdict["signals"]
                if s not in ("no_behavioural_proof", "no_changes")]
    if is_squad_failure(state=_rl_state, rate=verdict["rate"],
                        signals=verdict["signals"], recurrence=rec):
        try:
            from v2 import lessons as _lessons  # noqa: PLC0415
            # Phase 8: one lesson per project the attempt touched (it used to
            # land on milestones[0] only — a 2-project feature was learned
            # under whichever project happened to come first).
            _rl_pids = list(dict.fromkeys(str(m.get("project_id")) for m in milestones
                                          if isinstance(m, dict) and m.get("project_id"))) or [""]
            _rl_corr = ("a previous attempt at this request FAILED ("
                        + (", ".join(_rl_real[:4]) or "unknown cause")
                        + ") — find the root cause first; do not rebuild blindly.")
            if rec:
                _rl_corr = ("this request RECURRED — a near-identical ask was "
                            "attempted before and NOT root-fixed. ") + _rl_corr
            for _rl_pid in _rl_pids[:4]:
                _lessons.record_event(
                    tenant_id=spec.get("tenant_id") or "",
                    project_id=_rl_pid,
                    kind="spec_recurrence" if rec else "spec_failure",
                    situation=(spec.get("user_message") or "")[:400],
                    correction=_rl_corr[:400],
                    spec_id=spec_id)
            if rec:
                try:
                    from v2 import spec_library as _sl  # noqa: PLC0415
                    for _pid in rec_ids[:3]:
                        _sl.record_negative(_pid, why=_rl_corr[:300],
                                            followup=(spec.get("user_message") or "")[:300],
                                            followup_ref=str(spec.get("ref_code") or ""))
                except Exception as _nle:  # noqa: BLE001
                    from observability.logging import get_logger as _gl  # noqa: PLC0415
                    _gl("spec_library").debug("negative_capture_skipped", error=type(_nle).__name__)
        except Exception as _rle:  # noqa: BLE001
            from observability.logging import get_logger as _gl  # noqa: PLC0415
            _gl("lessons").debug("failure_capture_skipped",
                                 error=type(_rle).__name__)
    return {"spec_id": spec_id, "ref_code": spec.get("ref_code"),
            "state": spec.get("state"),
            "user_message": (spec.get("user_message") or "")[:80], **verdict}


def run_auto_review_cycle(limit: int = 8) -> dict:
    """Review the newest terminal un-reviewed specs. Returns
    {"reviewed": N, "low_rated": [verdicts with rate<=2]}. The caller alerts the
    founder on low_rated. Non-terminal un-reviewed specs are skipped (reviewed
    once they finish). Never raises."""
    out: dict = {"reviewed": 0, "low_rated": []}
    try:
        from v2.spec import list_specs_for_review  # noqa: PLC0415
        pending = list_specs_for_review(unchecked_only=True, limit=limit) or []
    except Exception:
        return out
    for s in pending:
        if (s.get("state") or "").lower() not in _TERMINAL:
            continue
        try:
            v = review_one_spec(s.get("id"))
        except Exception:
            v = None
        if not v:
            continue
        out["reviewed"] += 1
        if v.get("rate", 5) <= 2:
            out["low_rated"].append(v)
    return out
