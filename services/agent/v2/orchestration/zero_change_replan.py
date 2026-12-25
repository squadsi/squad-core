"""v2/orchestration/zero_change_replan.py — a todo attempt that wrote NO files
must not be retried with the same plan, and
a todo that exhausts that way tells the owner the REAL reason
.

Live case 2026-11-04 (owner, request clar_a1e4d2a8325e764d, todo 2/12, a
database migration step in a .NET repo): three attempts, each 0 files:
  att 1 — `dotnet ef migrations add …` ran 757 s, ended with nothing written;
  att 2 — `dotnet build` timed out at 300 s;
  att 3 — the turns went to `sleep 200..270; tail /tmp/ef.log`.
The milestone error stayed EMPTY, so
  * retry_reuse_plan handed attempt 2 the SAME plan, and the planner's resume
    short-circuit ("already has plan — skipping planner LLM call") did the same
    on attempt 3 — the plan (files_expected=0, a placeholder migration path)
    never changed;
  * the exhausted todo was recorded as "exhausted retries" → cause 'unknown' →
    the owner read "it couldn't be completed automatically".

Now, after a zero-change attempt (not an explicit NO_CHANGES / ask / park):
  * the tool evidence of that attempt (timeouts, slow calls, refused sleep /
    background runs — exec_build_budget.note_evidence) is read from the
    project workspace(s);
  * every failed milestone gets `data.plan_error = "zero-change attempt: …"` —
    the existing re-plan trigger (plan_reuse_guard + the planner's resume
    short-circuit both skip a milestone with a plan_error), so the next attempt
    RE-PLANS (retries plan on Sonnet directly, sticky — planner_tier) with the
    evidence PREPENDED to its context (`planner_section`);
  * the executor gets a binding AUTO-RETRY directive with the same evidence and
    the conversation of the failed attempt is dropped;
  * on exhaustion the milestone error is
    "zero_change_exhausted: attempts=N … | attempt 1: …" (its own failure cause)
    and the owner's step message says, in plain words and in his language, what
    actually happened.

Flags off → exact legacy behaviour. Pure helpers + one best-effort DB write;
never raise.
"""
from __future__ import annotations

import re
from typing import Iterable, Optional

from observability.logging import get_logger
from v2 import tool_refusal as _tr

_log = get_logger("squadcode.zero_change_replan")

PLAN_ERROR_PREFIX = "zero-change attempt: "
EXHAUST_PREFIX = "zero_change_exhausted: "
_OFF = {"0", "false", "no", "off"}

# Outcomes that legitimately end with no files — never treated as zero-change.
_LEGIT_EMPTY = ("no_changes_needed", "no changes needed", "ask_user", "awaiting",
                "clarification", "manual_step", "cancelled", "approval",
                "contract redo", "contract_")


def enabled() -> bool:
    return True


def reason_enabled() -> bool:
    return True


def tracking() -> bool:
    return True


def _nfiles(v) -> int:
    if isinstance(v, (list, tuple, set)):
        return len([x for x in v if x])
    try:
        return int(v or 0)
    except (TypeError, ValueError) as e:
        _log.debug("zero_change_replan.files_count_unparseable", error=str(e)[:80])
        return 0


def is_zero_change(todo_result: Optional[dict]) -> bool:
    """True when a NOT-ok attempt failed with zero file changes in every failed
    milestone and none of them is a legitimate empty outcome. Pure."""
    tr = todo_result or {}
    if tr.get("ok") or tr.get("cancelled") or tr.get("manual_step"):
        return False
    terr = str(tr.get("error") or "").lower()
    if any(m in terr for m in _LEGIT_EMPTY):
        return False
    failed = [m for m in (tr.get("milestones") or []) if isinstance(m, dict) and not m.get("ok")]
    if not failed:
        return False
    for m in failed:
        if m.get("no_diff") or m.get("no_changes") or m.get("cancelled") \
                or m.get("awaiting_user_input") or m.get("awaiting_approval"):
            return False
        if _nfiles(m.get("files_changed")) > 0:
            return False
        err = str(m.get("error") or "").lower()
        if any(x in err for x in _LEGIT_EMPTY):
            return False
    return True


def failed_milestone_ids(todo_result: Optional[dict]) -> list[str]:
    return [str(m.get("milestone_id") or "") for m in ((todo_result or {}).get("milestones") or [])
            if isinstance(m, dict) and not m.get("ok") and m.get("milestone_id")]


# ── evidence (exec_build_budget.note_evidence) ──────────────────────────────

def reset_evidence(ws_paths: Iterable[str]) -> None:
    """Start an attempt with no stale evidence (the workspace is shared by the
    spec's todos). Never raises."""
    import exec_build_budget as _ebb  # noqa: PLC0415
    for ws in ws_paths or []:
        if ws:
            _ebb.clear_evidence(ws)


def collect_evidence(ws_paths: Iterable[str]) -> list[dict]:
    """Read (and clear) this attempt's tool evidence. Never raises."""
    import exec_build_budget as _ebb  # noqa: PLC0415
    out: list[dict] = []
    for ws in ws_paths or []:
        if not ws:
            continue
        out.extend(_ebb.read_evidence(ws))
        _ebb.clear_evidence(ws)
    return out


def _cmd(c) -> str:
    c = re.sub(r"\s+", " ", str(c or "")).strip()
    c = re.sub(r"^cd \S+ && ", "", c)
    return (c[:90] + "…") if len(c) > 90 else c


def attempt_record(attempt: int, todo_result: Optional[dict], evidence: list) -> dict:
    """A compact, JSON-able record of one zero-change attempt."""
    errs = [str(m.get("error") or "").strip() for m in ((todo_result or {}).get("milestones") or [])
            if isinstance(m, dict) and not m.get("ok")]
    last_err = next((e for e in errs if e), "") or str((todo_result or {}).get("error") or "").strip()
    return {"attempt": int(attempt), "evidence": list(evidence or [])[-12:], "error": last_err[:300]}


def describe_attempt(rec: dict) -> str:
    """One line of facts for one attempt (planner / executor / ops). Pure."""
    parts: list[str] = []
    polls = 0
    for e in rec.get("evidence") or []:
        k = e.get("kind")
        if k == "timeout":
            parts.append(f"`{_cmd(e.get('cmd'))}` TIMED OUT after {int(e.get('seconds') or 0)} s")
        elif k == "slow":
            parts.append(f"`{_cmd(e.get('cmd'))}` ran {int(e.get('seconds') or 0)} s")
        elif k == "scaffold_skipped":
            parts.append(f"`{_cmd(e.get('cmd'))}` not re-run (it already timed out here)")
        elif k == "background_refused":
            parts.append(f"background run refused: `{_cmd(e.get('cmd'))}`")
        elif k == "sleep_poll_refused":
            polls += 1
        elif k == _tr.EVIDENCE_KIND and _tr.enabled():
            parts.append(_tr.model_fact({"kind": e.get("refusal"), "path": e.get("path")}))
    if polls:
        parts.append(f"{polls} `sleep …` polling call(s) refused")
    if rec.get("error"):
        parts.append(f"last error: {str(rec['error'])[:200]}")
    if not parts:
        parts.append("no tool timeout recorded; the run ended without writing any file")
    return f"attempt {rec.get('attempt')}: wrote 0 files — " + "; ".join(parts)


def summary(history: list) -> str:
    return "\n".join(describe_attempt(r) for r in (history or []) if isinstance(r, dict))[:3500]


def refusals(history: list) -> list[dict]:
    """the refused writes of the LAST attempt that had
    any (distinct kind + path), [] when the flag is off."""
    if not _tr.enabled():
        return []
    for r in reversed(history or []):
        refs = _tr.refusals_in((r or {}).get("evidence") if isinstance(r, dict) else None)
        if refs:
            return refs
    return []


def refusal_repeat_stop(history: list, zero_now: bool) -> bool:
    """DAG driver seam: stop retrying when the last two zero-change attempts
    ended on the same refused writes (a 3rd would hit them again)."""
    stop = bool(zero_now and tracking() and _tr.repeat_stop(history))
    if stop:
        _log.info("zero_change_replan.refusal_repeat_stop", attempts=len(history or []),
                  refused=_tr.token(refusals(history))[:200])
    return stop


# ── re-plan trigger ─────────────────────────────────────────────────────────

def mark_replan(milestone_id: str, note: str) -> bool:
    """Stamp `data.plan_error` so the next attempt RE-PLANS (plan_reuse_guard
    and the planner's resume short-circuit both skip a milestone with a
    plan_error) and the planner reads the evidence. Never raises."""
    if not milestone_id:
        return False
    try:
        import json  # noqa: PLC0415

        from db import get_cursor  # noqa: PLC0415
        with get_cursor() as cur:
            cur.execute(
                "UPDATE milestones SET data = COALESCE(data, '{}'::jsonb) || %s::jsonb WHERE id = %s",
                (json.dumps({"plan_error": PLAN_ERROR_PREFIX + str(note or "")[:3800],
                             "zero_change_replan": True}), milestone_id),
            )
        _log.info("zero_change_replan.marked", mid=str(milestone_id)[:14], chars=len(note or ""))
        return True
    except Exception as e:  # noqa: BLE001
        _log.warning("zero_change_replan.mark_failed", mid=str(milestone_id)[:14], error=str(e)[:160])
        return False


def is_zero_change_plan_error(prev_error) -> bool:
    return str(prev_error or "").lstrip().startswith(PLAN_ERROR_PREFIX)


def planner_section(prev_error) -> str:
    """The planner's prior-failure header for a zero-change retry, or "". Pure."""
    if not is_zero_change_plan_error(prev_error):
        return ""
    ev = str(prev_error).lstrip()[len(PLAN_ERROR_PREFIX):].strip()
    refused = ("" if not (_tr.enabled() and "was REFUSED" in ev) else
               "  - NOT include any write the evidence above says was REFUSED — the same write is refused "
               "again. Plan only files the rules allow; if the step cannot be done without it, plan "
               "nothing and say why;\n")
    return (
        "## ⚠️ THE PREVIOUS ATTEMPT(S) WITH THE OLD PLAN WROTE NO FILES — RE-PLAN\n"
        "The earlier plan was executed and produced ZERO file changes. Evidence from "
        "the run:\n" + ev + "\n\n"
        "Your new plan MUST:\n"
        "  - list every file to write as a CONCRETE repo-relative path in "
        "machine_plan (files_to_create / files_to_modify) — never a placeholder such "
        "as `<timestamp>` or `*`, never \"the file the tool generates\";\n"
        "  - make the executor WRITE those files directly with the file tools. Do NOT "
        "plan on scaffolding / generator tools (dotnet ef migrations add, rails g, "
        "alembic revision, prisma migrate, makemigrations, …) or full builds to "
        "produce the change — they are what timed out / produced nothing above;\n"
        "  - for a database migration: name the new migration file(s) with a concrete "
        "timestamp later than the newest existing migration, following the repo's "
        "existing migration folder / naming / class conventions, plus the model "
        "snapshot / designer update the repo keeps;\n"
        + refused +
        "  - first CHECK the branch: if an earlier step already added exactly this "
        "change, emit NO_CHANGES_NEEDED with file:line evidence instead of repeating it."
    )


def retry_feedback(history: list) -> str:
    """Binding executor directive for the attempt after a zero-change one."""
    refs = refusals(history)
    if refs:   # say WHY, never "write it again with the file tools"
        return (
            "AUTO-RETRY — the previous attempt(s) ended with ZERO file changes:\n"
            + summary(history) + "\n\n" + _tr.retry_rule(refs) + "\n"
            "Write only the plan's files that are allowed. Only if you verify ON DISK that the branch "
            "already contains this exact change, reply NO_CHANGES_NEEDED: <why> "
            "[evidence: path/to/file.ext:L10-40]."
        )
    return (
        "AUTO-RETRY — the previous attempt(s) ended with ZERO file changes:\n"
        + summary(history) + "\n\n"
        "Write the change NOW with the file tools (write_file / edit), following the "
        "plan's concrete file list. Do not run scaffolding/generator tools or full "
        "builds to produce it, never start a long tool in the background, and never "
        "wait with `sleep` — those calls are what produced nothing. For a database "
        "migration, write the migration file(s) (and the snapshot/designer update the "
        "repo keeps) by hand, copying the newest existing migration's conventions. "
        "Only if you verify ON DISK that the branch already contains this exact change, "
        "reply NO_CHANGES_NEEDED: <why> [evidence: path/to/file.ext:L10-40]."
    )


# ── exhaustion: the real reason ─────────────────────────────────────────────

def exhaustion_error(history: list) -> str:
    """The milestone error for a todo whose attempts ALL wrote nothing."""
    scaffold_s = build_to = polls = bg = 0
    for r in history or []:
        for e in r.get("evidence") or []:
            k, s = e.get("kind"), int(e.get("seconds") or 0)
            if k == "scaffold_skipped" or (e.get("scaffold") and k in ("slow", "timeout")):
                scaffold_s = max(scaffold_s, s)
            elif k == "timeout":
                build_to = max(build_to, s)
            elif k == "sleep_poll_refused":
                polls += 1
            elif k == "background_refused":
                bg += 1
    head = (f"{EXHAUST_PREFIX}attempts={len(history or [])} scaffold_s={scaffold_s} "
            f"timeout_s={build_to} sleep_polls={polls} background={bg}")
    refs = refusals(history)
    if refs:
        head += f" refused={_tr.token(refs)}"
    return (head + " | " + summary(history).replace("\n", " || "))[:1500]


def _tok(err: str, name: str) -> int:
    m = re.search(rf"\b{name}=(\d+)", err or "")
    return int(m.group(1)) if m else 0


def _mins(s: int) -> int:
    return max(1, round(s / 60))


def customer_reason(error_text: str, lang: str = "") -> str:
    """Plain-words reason for an exhausted zero-change step, in the reader's
    language (Arabic written here; any other language goes through the outbound
    translate pass from English). One clause, no trailing period. Pure."""
    err = str(error_text or "")
    n = _tok(err, "attempts") or 3
    refs = _tr.parse_token(err) if _tr.enabled() else []
    if refs:   # composed in English; the language layer renders it (failure_copy / card_sentences)
        return _tr.customer_reason_en(refs, n)
    sc, to = _tok(err, "scaffold_s"), _tok(err, "timeout_s")
    waits = _tok(err, "sleep_polls") + _tok(err, "background")
    facts: list[str] = []
    if (lang or "").lower().startswith("ar"):
        if sc:
            facts.append(f"أداة توليد تعديل قاعدة البيانات اشتغلت حوالي {_mins(sc)} دقيقة وما طلّعت الملف")
        if to:
            facts.append(f"بناء الكود وقف بعد {_mins(to)} دقايق على سيرفر Squad (خلص الوقت)")
        if waits:
            facts.append("والتشغيل ضل يستنى أداة بطيئة بدل ما يكتب التعديل")
        if not facts:
            facts.append("التشغيل خلص بدون ما يكتب أي تعديل")
        return (f"المحاولات التلقائية ({n}) ما كتبت ولا ملف: " + "، ".join(facts)
                + " — المشكلة من جهة Squad مش من طلبك")
    if sc:
        facts.append(f"the tool that generates the database change ran about {_mins(sc)} min "
                     "on Squad's server without producing the file")
    if to:
        facts.append(f"the code build timed out after {_mins(to)} min on Squad's server")
    if waits:
        facts.append("the run kept waiting for a slow tool instead of writing the change")
    if not facts:
        facts.append("the run ended without writing any change")
    return (f"the {n} automatic tries wrote no file: " + "; ".join(facts)
            + " — this is a Squad-side problem, not your request")


def stamp_exhausted(todo_result: dict, err: str, lang: str = "") -> None:
    """Put the real reason on the failed milestones of the final result (they
    carried an EMPTY error) so the step message and the ledger read it."""
    try:
        if not str(todo_result.get("error") or "").strip() \
                or str(todo_result.get("error")).strip() == "exhausted retries":
            todo_result["error"] = err
        refs = _tr.parse_token(err) if _tr.enabled() else []
        for m in todo_result.get("milestones") or []:
            if isinstance(m, dict) and not m.get("ok") and not str(m.get("error") or "").strip():
                m["error"] = err
            if refs and isinstance(m, dict) and not m.get("ok"):
                m["tool_refusals"] = refs   # recorded on the step: refusal kind + path
        if refs:
            todo_result["tool_refusals"] = refs
        if lang:
            todo_result["reader_lang"] = lang
    except Exception as e:  # noqa: BLE001
        _log.warning("zero_change_replan.stamp_failed", error=str(e)[:120])


# ── driver seams (one line each in spec_pipeline_v2.py) ────────────────────

def before_attempt(history: list, prev_zero: bool, feedback: str, ws_paths) -> tuple[str, bool]:
    """Top of a DAG attempt: the attempt after a zero-change one gets the
    binding evidence directive; stale evidence is cleared. Returns
    (feedback, zero_now=False)."""
    if not tracking():
        return feedback, False
    if prev_zero and history:
        feedback = retry_feedback(history)
    reset_evidence(ws_paths)
    return feedback, False


def after_attempt(history: list, attempt: int, todo_result: Optional[dict], ws_paths, tag: str = "") -> bool:
    """After a failed DAG attempt: True (and the attempt's evidence appended to
    history) when it wrote zero files."""
    if not (tracking() and is_zero_change(todo_result)):
        return False
    history.append(attempt_record(attempt, todo_result, collect_evidence(ws_paths)))
    _log.info("zero_change_replan.attempt", tag=tag, facts=describe_attempt(history[-1])[:300])
    return True


def retry_kwargs(history: list, zero_now: bool, todo_result: Optional[dict]) -> dict:
    """Extra kwargs for _parallel_prepare_retry (mark the failed milestones)."""
    on = bool(zero_now and history)
    return {"zero_change_note": summary(history) if on else "",
            "zero_change_mids": failed_milestone_ids(todo_result) if on else []}


def finish(todo_result: dict, history: list, zero_now: bool, parked, lang: str) -> None:
    """After the DAG loop: an exhausted todo whose LAST attempt wrote nothing
    and that carries no real error gets the real reason."""
    if (zero_now and history and not todo_result.get("ok") and not parked
            and str(todo_result.get("error") or "").strip() in ("", "exhausted retries")):
        stamp_exhausted(todo_result, exhaustion_error(history), lang)


def serial_retry(todo_result: dict, attempt: int, ws_paths, feedback: str) -> str:
    """Serial driver parity: mark the failed milestones for a re-plan with the
    evidence; returns the executor feedback to use."""
    if not is_zero_change(todo_result):
        return feedback
    rec = attempt_record(attempt, todo_result, collect_evidence(ws_paths))
    for mid in failed_milestone_ids(todo_result):
        mark_replan(mid, summary([rec]))
    return feedback if str(todo_result.get("error") or "").strip() else retry_feedback([rec])


__all__ = [
    "after_attempt", "before_attempt", "finish", "retry_kwargs", "serial_retry", "tracking",
    "EXHAUST_PREFIX", "PLAN_ERROR_PREFIX", "attempt_record", "collect_evidence",
    "customer_reason", "describe_attempt", "enabled", "exhaustion_error",
    "failed_milestone_ids", "is_zero_change", "is_zero_change_plan_error", "mark_replan",
    "planner_section", "reason_enabled", "refusal_repeat_stop", "refusals", "reset_evidence",
    "retry_feedback",
    "stamp_exhausted", "summary",
]
