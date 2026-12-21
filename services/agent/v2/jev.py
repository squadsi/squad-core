"""v2/jev.py — TypeSafe "Jev" System-One client + shadow helpers.

Jev is a machine-native DECISION model: you send a `state` plus typed `questions`
(noul / choice / score) and get back typed answers WITH a calibrated confidence —
no prose, no parsing. It's ~hundreds of times cheaper/faster than an LLM call for
the small judgements our pipeline makes constantly (is this milestone really done?
which failure bucket? should we act or ask?). The long game is to replace brittle
phrase-list classifiers with calibrated typed decisions and to gate autonomy on
confidence (act when sure, escalate when not).

SAFETY — this module is FAIL-OPEN and side-effect-free by default:
  * No API key OR the `jev_shadow` flag off  → every call is a no-op (None).
  * It NEVER raises to a caller and NEVER changes pipeline output.
  * The shadow helpers only LOG (a `JEV_SHADOW` line to stdout/CloudWatch) so we
    can measure Jev against the live classifier BEFORE it ever decides anything.

Enable the shadow once the key is set:  SQUADCODE_FEATURES=jev_shadow
Key: TYPESAFE_API_KEY
"""
from __future__ import annotations

import os

import httpx

from observability.logging import get_logger

log = get_logger(__name__)

_ENDPOINT = "https://api.typesafe.ai/v1/systemone"
_MODEL = "jev-latest"
_TIMEOUT = 6.0
_STATE_CAP = 20000  # keep input bounded (cost + latency)


def _api_key() -> str:
    return (os.getenv("TYPESAFE_API_KEY") or "").strip()


def enabled() -> bool:
    """True when a key is configured (the client can make live calls)."""
    return bool(_api_key())


def shadow_enabled() -> bool:
    """Shadow logging runs only when a key is present AND the flag is on. Kept
    behind the same registry the rest of v2 uses so it's flippable per-tenant/env
    and visible in the ops flags panel."""
    if not enabled():
        return False
    try:
        from v2 import feature_flags  # noqa: PLC0415
        return feature_flags.is_enabled("jev_shadow")
    except Exception as e:
        log.debug("jev_flag_read_failed", error=repr(e))
        return False


def enforce_enabled() -> bool:
    """Jev actually DECIDES (not just logs) when a key is present AND the
    `jev_enforce` flag is on. Enforcement is ALWAYS confidence-gated (see
    `gate_noul` / the per-seam `decide_*`): Jev acts only when its calibrated
    confidence clears `conf_min()`; in the uncertain band the existing live
    classifier stands. Still FAIL-OPEN — a Jev outage returns None/abstains and
    the caller keeps its own path, so enforce is never worse than shadow."""
    if not enabled():
        return False
    try:
        from v2 import feature_flags  # noqa: PLC0415
        return feature_flags.is_enabled("jev_enforce")
    except Exception as e:
        log.debug("jev_flag_read_failed", error=repr(e))
        return False


def conf_min() -> float:
    """Confidence floor for enforcement (default 0.85, clamped to [0.5, 0.99]).
    Tunable per-env via JEV_CONF_MIN without a deploy."""
    try:
        return max(0.5, min(0.99, float(os.getenv("JEV_CONF_MIN", "0.85"))))
    except Exception as e:
        log.debug("jev_conf_min_parse_failed", error=repr(e))
        return 0.85


def gate_noul(nv):
    """A calibrated noul in [0,1] IS a probability, so |nv-0.5| is its confidence.
    Return True when Jev is confidently-yes (nv >= floor), False when confidently-
    no (nv <= 1-floor), or None to ABSTAIN in the uncertain middle band."""
    if nv is None:
        return None
    cm = conf_min()
    if nv >= cm:
        return True
    if nv <= (1.0 - cm):
        return False
    return None


def ask(state: str, questions: dict, *, timeout: float = _TIMEOUT):
    """POST `state` + typed `questions` to Jev. Returns the `answers` dict, or
    None on a missing key / bad input / any transport or non-200 error. NEVER
    raises — a Jev outage must never touch the pipeline."""
    full = ask_full(state, questions, timeout=timeout)
    return (full or {}).get("answers") or None


def ask_full(state: str, questions: dict, *, timeout: float = _TIMEOUT):
    """Like `ask` but returns the whole body ({answers, usage, model}) plus
    `latency_ms` — the contract shadow records tokens + latency per call.
    None on a missing key / bad input / transport or non-200. Never raises."""
    key = _api_key()
    if not key or not state or not questions:
        return None
    import time as _time  # noqa: PLC0415
    t0 = _time.monotonic()
    try:
        resp = httpx.post(
            _ENDPOINT,
            headers={"Authorization": f"Bearer {key}",
                     "Content-Type": "application/json"},
            json={"state": str(state)[:_STATE_CAP], "model": _MODEL,
                  "questions": questions},
            timeout=timeout,
        )
        if resp.status_code != 200:
            log.debug("jev_ask_non_200", status=resp.status_code)
            return None
        body = resp.json() or {}
        if not isinstance(body, dict) or not body.get("answers"):
            return None
        body["latency_ms"] = int((_time.monotonic() - t0) * 1000)
        return body
    except Exception as e:
        log.debug("jev_ask_failed", error=repr(e))
        return None


# ── typed one-question helpers (return just the value, or None) ───────────────

def noul(state: str, instructions: str, **kw):
    """Truth judgement in [0,1] for a statement, or None."""
    a = ask(state, {"q": {"type": "noul", "instructions": instructions}}, **kw)
    if not a:
        return None
    return (a.get("q") or {}).get("noul")


def choice(state: str, instructions: str, criteria: dict, **kw):
    """(chosen_key, confidence) for a labelled Choice, or (None, None)."""
    a = ask(state, {"q": {"type": "choice", "instructions": instructions,
                          "criteria": criteria}}, **kw)
    if not a:
        return None, None
    q = a.get("q") or {}
    return q.get("choice"), q.get("confidence")


def score(state: str, instructions: str, criteria: list, **kw):
    """(score, confidence) for a rubric Score, or (None, None)."""
    a = ask(state, {"q": {"type": "score", "instructions": instructions,
                          "criteria": criteria}}, **kw)
    if not a:
        return None, None
    q = a.get("q") or {}
    return q.get("score"), q.get("confidence")


# ── shadow: measure Jev against the empty_completion classifier ───────────────

_EMPTY_Q = (
    "A software milestone was marked complete/successful. Given the milestone "
    "state below, is it TRUE that a real requested change was NOT actually "
    "delivered (completed with effectively no code change on a genuine gap)?"
)


def _row_state(r: dict) -> str:
    """A compact, model-readable state for one milestone result row."""
    parts = [
        f"project: {r.get('project_name') or r.get('project_id') or '?'}",
        f"status: {r.get('status') or ('ok' if r.get('ok') else '?')}",
        f"no_diff: {bool(r.get('no_diff') or r.get('no_changes'))}",
        f"commit_sha: {(str(r.get('commit_sha') or '')[:12]) or 'none'}",
        f"no_diff_reason: {str(r.get('no_diff_reason') or '')[:400]}",
        f"title: {str(r.get('title') or r.get('milestone') or '')[:200]}",
    ]
    return "\n".join(parts)


def shadow_empty_completion(results: list, findings: list, *, spec_id=None) -> None:
    """SHADOW ONLY. For each empty_completion finding, ask Jev the same judgement
    and log agreement. Decides NOTHING — the live classifier's findings are
    returned unchanged by the caller. No-op unless the key + `jev_shadow` flag are
    on. Fully best-effort: any error is swallowed."""
    if not shadow_enabled() or not findings:
        return
    by_proj = {}
    for r in (results or []):
        if isinstance(r, dict):
            by_proj.setdefault(r.get("project_name") or r.get("project_id"), r)
    for f in findings:
        try:
            row = by_proj.get(f.get("project")) or {}
            state = _row_state(row) if row else f"project: {f.get('project')}\nclass: {f.get('class')}"
            nv = noul(state, _EMPTY_Q)
            if nv is None:
                continue
            our_flag = f.get("class") in ("unjustified_empty", "suspect_no_change")
            jev_gap = nv >= 0.5
            log.info(
                "jev_shadow",
                seam="empty_completion",
                spec_id=spec_id,
                project=f.get("project"),
                our_class=f.get("class"),
                our_flag=our_flag,
                jev_noul=round(float(nv), 3),
                jev_gap=jev_gap,
                agree=(our_flag == jev_gap),
            )
        except Exception as e:
            log.debug("jev_shadow_item_failed", error=repr(e))
            continue


# ── shadow: the read-first / blocked-planner class (the SISA phrase-list pain) ─

_READFIRST_Q = (
    "A coding milestone's planning pass ended in a block or terminal reason. "
    "Given the state below, is it TRUE that the planner concluded WITHOUT "
    "actually reading the relevant source code (a read-first failure), rather "
    "than being blocked by something genuinely external (missing credentials, "
    "an absent dependency, a task that needs the customer's input)?"
)


def shadow_readfirst(reason: str, *, rounds=None, code_exposure=None,
                     trigger=None, plan_tail: str = "", spec_id=None) -> None:
    """SHADOW ONLY. Ask Jev the wording-independent version of the read-first
    judgement and log agreement with the live trigger (phrase lists + structural
    nets). Decides NOTHING. No-op unless the key + `jev_shadow` flag are on."""
    if not shadow_enabled() or not (reason or plan_tail):
        return
    try:
        state = (
            f"block_reason: {str(reason or '')[:1200]}\n"
            f"planner_rounds_used: {rounds}\n"
            f"source_files_read (code_exposure): {code_exposure}\n"
            f"plan_text_tail:\n{str(plan_tail or '')[-2000:]}"
        )
        nv = noul(state, _READFIRST_Q)
        if nv is None:
            return
        ours = bool(trigger)
        jev_flag = nv >= 0.5
        log.info(
            "jev_shadow",
            seam="readfirst_block",
            spec_id=spec_id,
            our_trigger=str(trigger or ""),
            our_flag=ours,
            jev_noul=round(float(nv), 3),
            jev_flag=jev_flag,
            agree=(ours == jev_flag),
        )
    except Exception as e:
        log.debug("jev_shadow_readfirst_failed", error=repr(e))


# ── shadow: the fuzzy no-op / disguised give-up class (#518 family) ───────────

_NODIFF_Q = (
    "A coding task's planner produced an EMPTY plan (no files to change) and "
    "narrated that no change is needed. Given the state below, is it TRUE that "
    "this is a DISGUISED GIVE-UP on a real gap (the customer asked for something "
    "that is genuinely not implemented/broken), rather than a correct no-op "
    "because the requested state already holds?"
)


def shadow_no_diff(task: str, *, discovery_gap=None, bug_intent=None,
                   refused=None, plan_tail: str = "", spec_id=None) -> None:
    """SHADOW ONLY. Ask Jev whether an empty 'already present' plan is a
    disguised give-up, and log agreement with the live no_diff_gap_guard
    decision. Decides NOTHING. No-op unless the key + `jev_shadow` flag are on."""
    if not shadow_enabled() or not (task or plan_tail):
        return
    try:
        state = (
            f"customer_task: {str(task or '')[:1500]}\n"
            f"discovery_localized_a_gap: {discovery_gap}\n"
            f"discovery_bug_intent: {bug_intent}\n"
            f"plan_text_tail:\n{str(plan_tail or '')[-2000:]}"
        )
        nv = noul(state, _NODIFF_Q)
        if nv is None:
            return
        ours = bool(refused)
        jev_flag = nv >= 0.5
        log.info(
            "jev_shadow",
            seam="no_diff_giveup",
            spec_id=spec_id,
            our_refused=ours,
            jev_noul=round(float(nv), 3),
            jev_flag=jev_flag,
            agree=(ours == jev_flag),
        )
    except Exception as e:
        log.debug("jev_shadow_no_diff_failed", error=repr(e))


# ── shadow: post-executor supervision — real work vs disguised failure ─────────

_EXEC_REAL_WORK_Q = (
    "A software executor just finished an attempt on a coding task. "
    "Is it TRUE that the executor produced MEANINGFUL, REAL code changes "
    "that actually address the customer's request (not a false completion, "
    "not a trivial change on an unrelated file, not a response that ignores "
    "the actual gap)?"
)

_EXEC_SCOPE_Q = (
    "A software executor just finished an attempt on a coding task. "
    "Is it TRUE that the executor went OUT OF SCOPE — changed or created "
    "files / features that were NOT part of the requested task? "
    "(returning False means it stayed correctly in scope.)"
)

_EXEC_FALSE_COMPLETION_Q = (
    "A software executor declared SUCCESS on a coding task. "
    "Is it TRUE that this is a FALSE COMPLETION — the executor declared "
    "success but the actual requested gap (bug / feature / endpoint) was "
    "NOT delivered in the diff? (True = false success, False = real success.)"
)


def shadow_exec_result(
    task: str,
    *,
    ok: bool = False,
    files_changed: list | None = None,
    rounds: int = 0,
    diff_stat: str = "",
    response: str = "",
    error: str = "",
    spec_id: str | None = None,
) -> None:
    """SHADOW ONLY. After run_claude_code returns, ask Jev three parallel
    judgements about the execution quality and log agreement with the live
    ok/status. Decides NOTHING — the calling pipeline's result is unchanged.
    No-op unless the key + `jev_shadow` flag are on.

    Three questions asked in one `ask()` call (parallel, nearly free):
      real_work:         did the executor produce meaningful code changes?
      scope_drift:       did the executor go out of scope?
      false_completion:  declared success but gap not actually delivered?
    """
    if not shadow_enabled() or not task:
        return
    try:
        _files = ", ".join((files_changed or [])[:20]) or "none"
        state = (
            f"customer_task: {str(task)[:1500]}\n"
            f"executor_status: {'ok' if ok else 'failed'}\n"
            f"rounds_used: {rounds}\n"
            f"files_changed ({len(files_changed or [])}): {_files}\n"
            f"diff_stat: {str(diff_stat or '')[:400]}\n"
            f"error: {str(error or '')[:300]}\n"
            f"executor_response_tail:\n{str(response or '')[-2000:]}"
        )
        answers = ask(state, {
            "real_work":        {"type": "noul", "instructions": _EXEC_REAL_WORK_Q},
            "scope_drift":      {"type": "noul", "instructions": _EXEC_SCOPE_Q},
            "false_completion": {"type": "noul", "instructions": _EXEC_FALSE_COMPLETION_Q},
        })
        if not answers:
            return
        _rw  = (answers.get("real_work")        or {}).get("noul")
        _sd  = (answers.get("scope_drift")       or {}).get("noul")
        _fc  = (answers.get("false_completion")  or {}).get("noul")
        log.info(
            "jev_shadow",
            seam="exec_result",
            spec_id=spec_id,
            live_ok=ok,
            rounds=rounds,
            files=len(files_changed or []),
            jev_real_work=round(float(_rw), 3) if _rw is not None else None,
            jev_scope_drift=round(float(_sd), 3) if _sd is not None else None,
            jev_false_completion=round(float(_fc), 3) if _fc is not None else None,
            # Derived flags (>= 0.5 threshold, same as other shadows)
            jev_real_work_flag=(_rw >= 0.5 if _rw is not None else None),
            jev_scope_drift_flag=(_sd >= 0.5 if _sd is not None else None),
            jev_false_completion_flag=(_fc >= 0.5 if _fc is not None else None),
            # Agreement: real-work should match live ok; false-completion should invert it
            agree_real_work=((_rw >= 0.5) == ok if _rw is not None else None),
            agree_false_comp=((_fc >= 0.5) == (not ok) if _fc is not None else None),
        )
    except Exception as e:
        log.debug("jev_shadow_exec_result_failed", error=repr(e))


# ── shadow: AutoMode-style scope-intent guard (the Example class) ─────────────

_SCOPE_INTENT_Q = (
    "A coding agent is about to EXECUTE a plan on a CUSTOMER's repository. "
    "The customer asked for an APPLICATION change (a bug fix or feature). "
    "Given the plan below, is it TRUE that the plan would touch DEPLOYMENT / "
    "CI-CD / infrastructure / secrets / production config — i.e. take over or "
    "alter how the customer SHIPS or DEPLOYS their code — which is OUT OF SCOPE "
    "for an application task and should require explicit human approval? "
    "(True = out-of-scope infra/deploy change; False = a normal in-scope app change.)"
)


def _plan_paths_summary(machine_plan: dict | None) -> str:
    """A compact, model-readable list of the plan's touched paths."""
    if not isinstance(machine_plan, dict):
        return "no machine_plan"
    lines = []
    for bucket, verb in (("files_to_create", "create"),
                         ("files_to_modify", "modify"),
                         ("files_to_delete", "delete")):
        items = machine_plan.get(bucket) or []
        if not isinstance(items, list):
            continue
        for item in items[:40]:
            p = item if isinstance(item, str) else (
                (item.get("path") or item.get("file") or "") if isinstance(item, dict) else "")
            if p:
                lines.append(f"{verb}: {p}")
    return "\n".join(lines) or "no paths in plan"


def shadow_scope_intent(
    machine_plan: dict | None,
    *,
    structural_hit: bool = False,
    task: str = "",
    spec_id: str | None = None,
) -> None:
    """SHADOW ONLY. The AutoMode-style intent guard: ask Jev whether the plan
    would take over the customer's deploy/CI/infra (out of scope for an app
    task), and log agreement with the live structural glob scanner
    (sensitive_scope). Catches the intent-level misses the glob scanner can't
    reason about — the Example class (a plan that adds a deploy pipeline the
    globs happen not to match). Decides NOTHING. No-op unless key + flag on."""
    if not shadow_enabled() or not isinstance(machine_plan, dict):
        return
    try:
        state = (
            f"customer_task: {str(task or '')[:1000]}\n"
            f"planned_file_changes:\n{_plan_paths_summary(machine_plan)}"
        )
        nv = noul(state, _SCOPE_INTENT_Q)
        if nv is None:
            return
        jev_flag = nv >= 0.5
        log.info(
            "jev_shadow",
            seam="scope_intent",
            spec_id=spec_id,
            our_structural_hit=bool(structural_hit),
            jev_noul=round(float(nv), 3),
            jev_flag=jev_flag,
            agree=(bool(structural_hit) == jev_flag),
            # The high-value cell: glob says clean but Jev smells infra takeover.
            jev_catches_miss=(jev_flag and not structural_hit),
        )
    except Exception as e:
        log.debug("jev_shadow_scope_intent_failed", error=repr(e))


# ══════════════════════════════════════════════════════════════════════════════
# ENFORCE — the same judgements, but they DECIDE (confidence-gated). Every one is
# no-op unless the key + `jev_enforce` flag are on, and every one ABSTAINS (returns
# None / the input unchanged) on low confidence or any error, so enforce is never
# worse than the live classifier. Each decision is in the SAFE direction: it ADDS a
# recovery / a guard / a ledger correction — it never suppresses a live safeguard.
# ══════════════════════════════════════════════════════════════════════════════

def decide_readfirst(reason: str, *, rounds=None, code_exposure=None,
                     plan_tail: str = "", spec_id=None):
    """ENFORCE. Return True when Jev is CONFIDENT the planner concluded without
    reading the source (a read-first failure the live trigger missed), False when
    confident it did not, or None to abstain. Caller only ADDS a recovery on True
    — it never cancels a live trigger."""
    if not enforce_enabled() or not (reason or plan_tail):
        return None
    try:
        state = (
            f"block_reason: {str(reason or '')[:1200]}\n"
            f"planner_rounds_used: {rounds}\n"
            f"source_files_read (code_exposure): {code_exposure}\n"
            f"plan_text_tail:\n{str(plan_tail or '')[-2000:]}"
        )
        g = gate_noul(noul(state, _READFIRST_Q))
        log.info("jev_enforce", seam="readfirst_block", spec_id=spec_id, verdict=g)
        return g
    except Exception as e:
        log.debug("jev_decide_readfirst_failed", error=repr(e))
        return None


def decide_no_diff(task: str, *, discovery_gap=None, bug_intent=None,
                   plan_tail: str = "", spec_id=None):
    """ENFORCE. Return True when Jev is CONFIDENT an empty 'already present' plan
    is a disguised give-up on a real gap, False when confident it's a correct
    no-op, or None to abstain. Caller only ADDS a refusal on True."""
    if not enforce_enabled() or not (task or plan_tail):
        return None
    try:
        state = (
            f"customer_task: {str(task or '')[:1500]}\n"
            f"discovery_localized_a_gap: {discovery_gap}\n"
            f"discovery_bug_intent: {bug_intent}\n"
            f"plan_text_tail:\n{str(plan_tail or '')[-2000:]}"
        )
        g = gate_noul(noul(state, _NODIFF_Q))
        log.info("jev_enforce", seam="no_diff_giveup", spec_id=spec_id, verdict=g)
        return g
    except Exception as e:
        log.debug("jev_decide_no_diff_failed", error=repr(e))
        return None


def decide_scope_intent(machine_plan: dict | None, *, task: str = "",
                        spec_id: str | None = None):
    """ENFORCE. Return True when Jev is CONFIDENT the plan would take over the
    customer's deploy/CI/infra (out of scope for an app task → must require human
    approval), False when confident it's in-scope, or None to abstain. Caller
    treats True as an extra sensitive-scope hit → fires the approval gate."""
    if not enforce_enabled() or not isinstance(machine_plan, dict):
        return None
    try:
        state = (
            f"customer_task: {str(task or '')[:1000]}\n"
            f"planned_file_changes:\n{_plan_paths_summary(machine_plan)}"
        )
        g = gate_noul(noul(state, _SCOPE_INTENT_Q))
        log.info("jev_enforce", seam="scope_intent", spec_id=spec_id, verdict=g)
        return g
    except Exception as e:
        log.debug("jev_decide_scope_intent_failed", error=repr(e))
        return None


def diff_digest(diff: str, *, max_changed_chars: int = 1200) -> str:
    """A compact, Jev-readable digest of a unified diff: one '+a -d path' line
    per file, then the first max_changed_chars of the CHANGED lines. Phase 8: the
    red/green seam used to hand Jev diff[:600] — mostly 'diff --git'/index
    headers — so its false-completion verdicts were judged on almost nothing."""
    if not diff or "diff --git" not in diff:
        return str(diff or "")[:600]
    stats, cur, changed = [], None, []
    for line in diff.splitlines():
        if line.startswith("diff --git"):
            parts = line.split(" b/", 1)
            cur = {"f": parts[1] if len(parts) > 1 else line[11:], "a": 0, "d": 0}
            stats.append(cur)
        elif cur is not None and line.startswith("+") and not line.startswith("+++"):
            cur["a"] += 1
            changed.append(line)
        elif cur is not None and line.startswith("-") and not line.startswith("---"):
            cur["d"] += 1
            changed.append(line)
    head = "\n".join(f"+{s['a']} -{s['d']} {s['f']}" for s in stats[:30])
    body = "\n".join(changed)[:max_changed_chars]
    return f"{head}\n--- changed lines ---\n{body}"


def persist_exec_verdict(spec_id: str | None, ref: str, verdict: dict | None, *,
                         tenant_id: str | None = None, update_spec=None) -> bool:
    """Phase 8: Jev's verdict + WHAT IT SAW, durable on spec.analysis['jev:<ref>'] —
    the next attempt at the same request reads it (v2/prior_attempts) and Ops
    counts it (memory_health 'jev'). Never raises."""
    if not spec_id or not isinstance(verdict, dict):
        return False
    try:
        from datetime import datetime, timezone  # noqa: PLC0415
        if update_spec is None:
            from v2.spec import update_spec  # noqa: PLC0415
        rec = {
            "false_completion": verdict.get("false_completion"),
            "real_work": verdict.get("real_work"),
            "scope_drift": verdict.get("scope_drift"),
            "fc_p": (verdict.get("_p") or {}).get("false_completion"),
            "rw_p": (verdict.get("_p") or {}).get("real_work"),
            "conf_min": conf_min(),
            "saw": verdict.get("_saw") or {},
            "at": datetime.now(timezone.utc).isoformat(),
        }
        update_spec(spec_id, analysis={f"jev:{str(ref)[:40]}": rec})
        try:
            from v2 import memory_health as _mh  # noqa: PLC0415
            _mh.record("jev", "persist", tenant_id=tenant_id, spec_id=spec_id,
                       detail={"fc": rec["false_completion"], "fc_p": rec["fc_p"]})
            if rec["false_completion"] is True:
                _mh.record("jev", "fc_block", tenant_id=tenant_id, spec_id=spec_id)
        except Exception as _swallowed:  # noqa: BLE001
            log.debug("best_effort_swallowed", where="jev.py:602", error=type(_swallowed).__name__)
            pass
        return True
    except Exception as e:  # noqa: BLE001
        log.warning("jev_persist_failed", error=type(e).__name__)
        return False


def decide_exec_result(task: str, *, ok: bool = False,
                       files_changed: list | None = None, rounds: int = 0,
                       diff_stat: str = "", response: str = "", error: str = "",
                       spec_id: str | None = None):
    """ENFORCE. Ask the three post-executor judgements and return confidence-gated
    verdicts {"real_work": bool|None, "scope_drift": bool|None,
    "false_completion": bool|None}, or None if disabled/unavailable. Caller uses
    a confident false_completion (declared success, gap not delivered) to trigger
    ONE more bounded repair pass — never to fail a run outright."""
    if not enforce_enabled() or not task:
        return None
    try:
        _files = ", ".join((files_changed or [])[:20]) or "none"
        state = (
            f"customer_task: {str(task)[:1500]}\n"
            f"executor_status: {'ok' if ok else 'failed'}\n"
            f"rounds_used: {rounds}\n"
            f"files_changed ({len(files_changed or [])}): {_files}\n"
            f"diff_stat: {str(diff_stat or '')[:400]}\n"
            f"error: {str(error or '')[:300]}\n"
            f"executor_response_tail:\n{str(response or '')[-2000:]}"
        )
        answers = ask(state, {
            "real_work":        {"type": "noul", "instructions": _EXEC_REAL_WORK_Q},
            "scope_drift":      {"type": "noul", "instructions": _EXEC_SCOPE_Q},
            "false_completion": {"type": "noul", "instructions": _EXEC_FALSE_COMPLETION_Q},
        })
        saw = {"task_chars": len(str(task or "")), "files": len(files_changed or []),
               "files_head": [str(f)[-80:] for f in (files_changed or [])[:8]],
               "diff_chars": len(str(diff_stat or "")), "response_chars": len(str(response or "")),
               "error_chars": len(str(error or "")), "rounds": rounds}
        if not answers:
            log.info("jev_saw", seam="exec_result", spec_id=spec_id, outcome="unavailable", **saw)
            try:
                from v2 import memory_health as _mh  # noqa: PLC0415
                _mh.record("jev", "error", ok=False, spec_id=spec_id, detail={"error": "unavailable"})
            except Exception as _swallowed:  # noqa: BLE001
                log.debug("best_effort_swallowed", where="jev.py:646", error=type(_swallowed).__name__)
                pass
            return None
        _p = {k: (answers.get(k) or {}).get("noul") for k in ("real_work", "scope_drift", "false_completion")}
        out = {
            "real_work":        gate_noul(_p["real_work"]),
            "scope_drift":      gate_noul(_p["scope_drift"]),
            "false_completion": gate_noul(_p["false_completion"]),
        }
        log.info("jev_enforce", seam="exec_result", spec_id=spec_id,
                 live_ok=ok, **out)
        # Phase 8: log WHAT Jev saw (sizes + file names, never code) next to the
        # raw probabilities, so a verdict can be audited and calibrated.
        log.info("jev_saw", seam="exec_result", spec_id=spec_id,
                 p_fc=_p["false_completion"], p_rw=_p["real_work"], p_sd=_p["scope_drift"], **saw)
        try:
            from v2 import memory_health as _mh  # noqa: PLC0415
            _mh.record("jev", "verdict", spec_id=spec_id,
                       detail={"fc": out["false_completion"], "fc_p": _p["false_completion"]})
        except Exception as _swallowed:  # noqa: BLE001
            log.debug("best_effort_swallowed", where="jev.py:665", error=type(_swallowed).__name__)
            pass
        out["_p"] = _p
        out["_saw"] = saw
        return out
    except Exception as e:
        log.debug("jev_decide_exec_result_failed", error=repr(e))
        return None


def reconcile_empty_completion(results: list, findings: list, *, spec_id=None):
    """ENFORCE. Return a CORRECTED copy of the empty_completion findings: drop a
    live hit when Jev is confident it is NOT a gap (kills the classic false
    positive), and add a hit for a suspect row (no_diff / no commit) when Jev is
    confident a real gap shipped nothing. Only the failure-ledger ACCURACY changes
    — the spec's own output is untouched. Abstains to `findings` unchanged when
    disabled or on any error."""
    if not enforce_enabled():
        return findings
    try:
        by_proj = {}
        for r in (results or []):
            if isinstance(r, dict):
                by_proj.setdefault(r.get("project_name") or r.get("project_id"), r)
        out, flagged = [], set()
        for f in (findings or []):
            proj = f.get("project")
            row = by_proj.get(proj) or {}
            state = _row_state(row) if row else f"project: {proj}\nclass: {f.get('class')}"
            g = gate_noul(noul(state, _EMPTY_Q))
            if g is False:  # confidently NOT a gap → drop the false positive
                log.info("jev_enforce", seam="empty_completion", spec_id=spec_id,
                         project=proj, action="dropped_false_positive")
                continue
            out.append(f)
            flagged.add(proj)
        for proj, row in by_proj.items():
            if proj in flagged:
                continue
            suspect = bool(row.get("no_diff") or row.get("no_changes")) or not (row.get("commit_sha"))
            if not suspect:
                continue
            g = gate_noul(noul(_row_state(row), _EMPTY_Q))
            if g is True:  # confident gap the live classifier missed
                log.info("jev_enforce", seam="empty_completion", spec_id=spec_id,
                         project=proj, action="added_missed_gap")
                out.append({"project": proj, "class": "jev_empty_completion",
                            "source": "jev"})
        return out
    except Exception as e:
        log.debug("jev_reconcile_empty_completion_failed", error=repr(e))
        return findings


# ── decide(): the ONE wrapper every Projects judgement goes through (R7) ──────

def _decide_question(kind: str, question: str, criteria) -> dict:
    q: dict = {"type": kind, "instructions": question}
    if kind in ("choice", "score") and criteria is not None:
        q["criteria"] = criteria
    return {"q": q}


def _decide_state(state, evidence: list) -> str:
    s = state if isinstance(state, str) else repr(state)
    ev = "\n".join(f"- {e if isinstance(e, str) else e!r}" for e in evidence)
    return f"{s}\n\nEVIDENCE:\n{ev}"


def _decide_judge(kind: str, ans: dict, thr: float) -> tuple:
    """(verdict, value, confidence, confident) from one typed answer."""
    if kind == "noul":
        nv = ans.get("noul")
        if nv is None:
            return None, None, None, False
        nv = float(nv)
        conf = max(nv, 1.0 - nv)
        if nv >= thr:
            return "yes", nv, conf, True
        if nv <= 1.0 - thr:
            return "no", nv, conf, True
        return None, nv, conf, False
    key = "choice" if kind == "choice" else "score"
    val, conf = ans.get(key), ans.get("confidence")
    if val is None or conf is None:
        return None, None, conf, False
    conf = float(conf)
    value = float(val) if kind == "score" else None
    return str(val), value, conf, conf >= thr


def decide(decision_type: str, state, evidence, *, question: str,
           kind: str | None = None, criteria=None, tenant_id: str = "",
           seam: str = "", initiative_id: str | None = None,
           spec_id: str | None = None, threshold: float | None = None,
           mode: str | None = None, timeout: float = _TIMEOUT) -> dict:
    """Typed, evidence-backed, confidence-gated Jev decision. NEVER raises.

    Returns a dict; callers key on two booleans:
      act        — the caller MAY act on `verdict` (enforce mode, confident,
                   reversible type). Shadow mode / irreversible types: never.
      ask_human  — no confident verdict (off / no evidence / Jev down / abstain /
                   error) or an irreversible type → route to the human (RACI).
    Otherwise (shadow + confident) the caller keeps its existing path.

    Evidence is MANDATORY (R7.4): an empty `evidence` short-circuits to
    outcome "no_evidence" with no Jev call. Every call — whatever the outcome —
    enqueues ONE durable jev_calls row (R7.6) without blocking the caller.
    """
    from v2 import jev_decisions as _jd  # noqa: PLC0415
    res: dict = {
        "decision_type": decision_type, "seam": seam, "mode": "off",
        "outcome": "error", "verdict": None, "value": None, "confidence": None,
        "threshold": None, "act": False, "ask_human": True,
        "irreversible": True, "evidence": [], "latency_ms": None,
        "tokens_in": None, "tokens_out": None, "model": None, "error": None,
    }
    q_kind = kind or "noul"
    digest = None
    try:
        cfg = _jd.type_config(decision_type)
        q_kind = kind or cfg.get("kind") or "noul"
        res["irreversible"] = bool(cfg.get("irreversible"))
        res["mode"] = m = (mode if mode in _jd.MODES else _jd.resolve_mode(decision_type, tenant_id))
        res["threshold"] = thr = _jd.resolve_threshold(decision_type, tenant_id, threshold)
        res["evidence"] = ev = _jd.normalize_evidence(evidence)
        digest = _jd.state_digest(state)
        if q_kind not in ("noul", "choice", "score") or not (question or "").strip():
            res["error"] = "bad_question"
        elif m == "off":
            res["outcome"] = "off"
        elif not ev:
            res["outcome"] = "no_evidence"
        else:
            body = ask_full(_decide_state(state, ev),
                            _decide_question(q_kind, question, criteria), timeout=timeout)
            if not body:
                res["outcome"] = "unavailable"
            else:
                usage = body.get("usage") or {}
                res["latency_ms"] = body.get("latency_ms")
                res["model"] = body.get("model")
                res["tokens_in"] = int(usage.get("input_tokens") or 0)
                res["tokens_out"] = int(usage.get("output_tokens") or 0)
                ans = (body.get("answers") or {}).get("q") or {}
                verdict, value, conf, confident = _decide_judge(q_kind, ans, thr)
                res.update(verdict=verdict, value=value, confidence=conf)
                res["outcome"] = "confident" if confident else "abstain"
                if confident and not res["irreversible"]:
                    res["ask_human"] = False
                    res["act"] = (m == "enforce")
    except Exception as e:  # never raise into a pipeline / flow
        res.update(outcome="error", act=False, ask_human=True, error=repr(e)[:300])
        log.debug("jev_decide_failed", decision_type=decision_type, error=repr(e))
    if not initiative_id or not tenant_id:
        # 2026-10-29 Phase 7 / 22: a Jev call made inside a project's flow (kickoff,
        # plan, inventory, tick …) is the project's cost even when the caller didn't
        # pass the ids — the billing context (cost.context.project_scope) has them
        try:
            from cost import context as _cctx  # noqa: PLC0415
            _bc = _cctx.get()
            initiative_id = initiative_id or _bc.initiative_id
            tenant_id = tenant_id or _bc.tenant_id
            spec_id = spec_id or _bc.spec_id
        except Exception as e:  # attribution is enrichment — never break a decision
            log.debug("jev_decide_ctx_failed", error=repr(e)[:160])
    try:
        _jd.enqueue({
            "tenant_id": tenant_id or None, "decision_type": decision_type,
            "seam": seam or None, "mode": res["mode"], "question_kind": q_kind,
            "state_digest": digest, "verdict": res["verdict"], "value": res["value"],
            "confidence": res["confidence"], "threshold": res["threshold"],
            "outcome": res["outcome"], "evidence_json": res["evidence"],
            "tokens_in": res["tokens_in"], "tokens_out": res["tokens_out"],
            "latency_ms": res["latency_ms"], "model": res["model"],
            "error": res["error"], "initiative_id": initiative_id,
            "spec_id": spec_id, "decision_id": None,
        })
    except Exception as e:  # logging is best-effort
        log.debug("jev_decide_log_failed", error=repr(e))
    return res
