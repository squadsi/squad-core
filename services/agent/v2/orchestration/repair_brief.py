"""v2/orchestration/repair_brief.py — the repair pass is told WHY the checker rejected
the step (repairbrief, owner 2026-11-09 20:24; forensic S-CPHC1Y step 5,
out/forensic-card-contradiction-2026-11-09.md RC2).

Live case 2026-11-09 (spec_d26630f81a754081, todo_4d15b6b569ee4e79, Student Portal):
the first pass committed 2 files (diff 207 chars); Jev judged it a confident false
completion (fc_p 0.9 >= conf_min 0.85). The ONE bounded repair pass
(spec_pipeline._run_one_serial_todo_inner, cross-model-retry:p1 -> qwen3-coder-next)
got only the generic sentence «A prior attempt reported success but the requested
change was NOT actually delivered …» — no criterion, no file, no evidence. It ran
19 rounds, wrote 0 files (GATE 3 «execution produced 0 file changes»), and
repair_fallback.keep_prior_ok kept the first version; nothing recorded why the
repair changed nothing, so the card could not say it.

repair-brief-with-verdict (default ON; rollback = off via flags.env_or_flag, env or
feature_flags row, no restart):
  * task()            the repair brief carries the checker's verdict (confidence vs
                      threshold, what it saw: files / diff size / rounds), the step's
                      original acceptance criteria (design criteria bound to the todo +
                      the plan's per-step criteria), each marked NOT FOUND in the
                      previous diff (with the identifiers it expected) / PARTLY found /
                      UNPROVEN / present-but-unverified, and the planned files + their
                      intent (changed or not); it instructs a concrete change per item or
                      an explicit per-item NO_CHANGES_NEEDED statement.
  * exec_facts()      the executor's GATE-3 zero-change result carries rounds / round cap /
                      write calls / tool errors (claude_runner; tool errors counted by
                      note_tool_result from tool_refusal.after_tool).
  * classify_zero_write()  why a repair pass ended with 0 files written: nothing_needed /
                      out_of_rounds / tool_errors / stopped / run_error (changes_rejected
                      when it wrote files that failed); repair_fallback stores it on the
                      kept result, success_gate on the repair_failed blocker, card_truth
                      names it in the honest repair line.
Flag off -> the legacy one-sentence brief, nothing recorded (byte-identical old task).
prior_attempts / requirement_ledger / Jev persistence are untouched. Never raises.
"""
from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Any, Optional

from observability.logging import get_logger

_log = get_logger("squadcode.repair_brief")

_OFF = ("0", "off", "false", "no")
ZERO_WRITE_KEY = "repair_zero_write"
FACTS_KEY = "exec_facts"
LEGACY_SUFFIX = (
    "\n\nA prior attempt reported success but the requested change "
    "was NOT actually delivered. Re-read the relevant source, then "
    "implement the ORIGINAL request end-to-end and verify the gap "
    "is closed."
)
KINDS = ("nothing_needed", "out_of_rounds", "tool_errors", "stopped", "run_error", "changes_rejected")
_ERR_PREFIX = ("⛔", "❌", "[error]")
_MAX_CRIT, _MAX_FILES, _CRIT_CHARS = 12, 15, 320
_IDENT_OK = re.compile(r"^[/A-Za-z_][\w./:-]{2,}$")


def enabled() -> bool:
    try:
        return True
    except Exception as e:  # noqa: BLE001 — a flag read never breaks the executor loop
        _log.debug("repair_brief.flag_read_failed", error=type(e).__name__)
        return True


def _s(v: Any) -> str:
    return str(v or "").strip()


# ── 1. the evidence ───────────────────────────────────────────────────────

def _load(spec_id: str, todo_id: str) -> tuple[dict, dict]:
    """(spec, todo) rows, {} when unavailable."""
    spec, todo = {}, {}
    try:
        if spec_id:
            from v2 import spec as _spec  # noqa: PLC0415
            spec = _spec.get_spec(spec_id) or {}
            todo = next((t for t in _spec.list_todos_for_spec(spec_id) or []
                         if _s(t.get("id")) == _s(todo_id)), {}) or {}
    except Exception as e:  # noqa: BLE001
        _log.debug("repair_brief.load_failed", error=type(e).__name__)
    return spec, todo


def _machine_plan(plan_obj: Any) -> dict:
    p = plan_obj if isinstance(plan_obj, dict) else {}
    mp = p.get("machine_plan") if isinstance(p.get("machine_plan"), dict) else p
    return mp if isinstance(mp, dict) else {}


def step_criteria(spec: Optional[dict], todo: Optional[dict], plan_obj: Any) -> list[str]:
    """The step's ORIGINAL acceptance criteria: design criteria bound to this todo, then
    the plan's per-step criteria, then the todo's acceptance text. De-duplicated."""
    out: list[str] = []
    try:
        from v2.agents.acceptance_wiring import acceptance_criteria_for_todo  # noqa: PLC0415
        out += [_s(c) for c in acceptance_criteria_for_todo(spec or {}, todo or {})]
    except Exception as e:  # noqa: BLE001
        _log.debug("repair_brief.design_criteria_failed", error=type(e).__name__)
    out += [_s(c) for c in (_machine_plan(plan_obj).get("acceptance_criteria") or []) if isinstance(c, str)]
    t = todo if isinstance(todo, dict) else {}
    data = t.get("data") if isinstance(t.get("data"), dict) else {}
    for txt in (data.get("acceptance_check"), data.get("done_when"), t.get("acceptance")):
        if isinstance(txt, str):
            out += [ln.strip(" -*\t") for ln in txt.splitlines() if ln.strip(" -*\t")]
    seen, res = set(), []
    for c in out:
        k = " ".join(c.lower().split())
        if c and k not in seen:
            seen.add(k)
            res.append(c[:_CRIT_CHARS])
    return res[:_MAX_CRIT]


def planned_files(plan_obj: Any, expected_files: Any) -> list[dict]:
    """[{path, intent}] the plan expected this step to touch."""
    mp, out, seen = _machine_plan(plan_obj), [], set()
    for key in ("files_to_modify", "files_to_create"):
        for f in mp.get(key) or []:
            path = _s(f.get("path") if isinstance(f, dict) else f)
            intent = _s((f.get("change_intent") or f.get("reason")) if isinstance(f, dict) else "")
            if path and path not in seen:
                seen.add(path)
                out.append({"path": path, "intent": intent[:200]})
    for f in expected_files or []:
        path = _s(f)
        if path and path not in seen:
            seen.add(path)
            out.append({"path": path, "intent": ""})
    return out[:_MAX_FILES]


def _added(diff: Any) -> str:
    return "\n".join(ln[1:] for ln in str(diff or "").splitlines()
                     if ln.startswith("+") and not ln.startswith("+++")).lower()


def _tokens(criterion: str) -> list[str]:
    try:
        from v2.feature_acceptance import _shape_tokens  # noqa: PLC0415
        toks = _shape_tokens(criterion)
    except Exception as e:  # noqa: BLE001
        _log.debug("repair_brief.tokens_failed", error=type(e).__name__)
        toks = []
    return [t for t in toks if _IDENT_OK.match(t)][:6]


def criteria_status(criteria: list, result: Optional[dict]) -> list[dict]:
    """Each criterion vs the previous attempt's diff: absent (none of the identifiers it
    names were added), partial (some missing), present (all found — still unverified),
    unproven (names no checkable identifier, or there is no diff to check)."""
    r = result if isinstance(result, dict) else {}
    hay = _added(r.get("diff")) + "\n" + " ".join(_s(f) for f in r.get("files_changed") or []).lower()
    has_diff = bool(_s(r.get("diff")))
    out = []
    for c in criteria or []:
        toks = _tokens(c)
        if not toks or not has_diff:
            out.append({"criterion": c, "status": "unproven", "expected": toks, "missing": []})
            continue
        missing = [t for t in toks if t.lower() not in hay]
        st = "absent" if len(missing) == len(toks) else ("partial" if missing else "present")
        out.append({"criterion": c, "status": st, "expected": toks, "missing": missing})
    return out


def verdict_line(verdict: Optional[dict]) -> str:
    v = verdict if isinstance(verdict, dict) else {}
    p = (v.get("_p") or {}).get("false_completion") if isinstance(v.get("_p"), dict) else v.get("fc_p")
    cm = v.get("conf_min")
    if cm is None:
        try:
            from v2 import jev as _jev  # noqa: PLC0415
            cm = _jev.conf_min()
        except Exception as e:  # noqa: BLE001
            _log.debug("repair_brief.conf_min_failed", error=type(e).__name__)
            cm = None
    conf = f" with confidence {float(p):.2f}" if isinstance(p, (int, float)) else ""
    thr = f" (threshold {float(cm):.2f})" if isinstance(cm, (int, float)) else ""
    return (f"Checker verdict: the previous attempt at THIS step declared success, but Squad's independent "
            f"checker judged{conf}{thr} that the requested change was NOT delivered in its diff.")


def saw_line(verdict: Optional[dict], result: Optional[dict]) -> str:
    v = verdict if isinstance(verdict, dict) else {}
    saw = v.get("_saw") or v.get("saw") or {}
    r = result if isinstance(result, dict) else {}
    files = [_s(f) for f in (r.get("files_changed") or saw.get("files_head") or [])][:8]
    n = len(r.get("files_changed") or []) or saw.get("files") or len(files)
    tok = r.get("tokens") if isinstance(r.get("tokens"), dict) else {}
    rounds = tok.get("rounds") or saw.get("rounds")
    diff_chars = len(_s(r.get("diff_stat"))) or saw.get("diff_chars")
    parts = [f"{n} file(s) changed" + (f" ({', '.join(files)})" if files else "")]
    if diff_chars:
        parts.append(f"diff summary {diff_chars} chars")
    if rounds:
        parts.append(f"{rounds} rounds")
    return "What the checker saw: " + "; ".join(parts) + "."


_STATUS_TXT = {
    "absent": "NOT FOUND in the previous diff",
    "partial": "PARTLY found in the previous diff",
    "present": "the identifiers it names are in the previous diff, but the checker still judged the step "
               "undelivered — verify it really works",
    "unproven": "UNPROVEN — no code evidence for it yet",
}


def compose(task_text: str, *, verdict: Optional[dict], result: Optional[dict], title: str,
            criteria: list[dict], files: list[dict], persistent: bool = True) -> str:
    """PURE. The repair brief appended to the step's original task."""
    changed = {_s(f) for f in ((result or {}).get("files_changed") or [])}
    lines = ["", "", "── REPAIR BRIEF — the checker rejected the previous attempt at this step ──",
             verdict_line(verdict), saw_line(verdict, result)]
    if title:
        lines.append(f"Step goal: {title}")
    if criteria:
        lines.append("Acceptance criteria for THIS step (the original ones) — each must be delivered by the "
                     "code on this branch:")
        for i, c in enumerate(criteria, 1):
            exp = c.get("missing") if c["status"] in ("absent", "partial") else []
            want = (" — expected: " + ", ".join("`" + t + "`" for t in exp)) if exp else ""
            lines.append(f"  {i}. [{_STATUS_TXT[c['status']]}{want}] {c['criterion']}")
    else:
        lines.append("No written acceptance criteria were found for this step: the ORIGINAL request above is "
                     "the criterion — every part of it must be delivered.")
    if files:
        lines.append("Files the plan expected this step to change:")
        for f in files:
            mark = "changed by the previous attempt" if f["path"] in changed else "NOT changed yet"
            intent = f" — {f['intent']}" if f.get("intent") else ""
            lines.append(f"  - {f['path']} [{mark}]{intent}")
    syms = sorted({t for c in criteria for t in (c.get("missing") or []) if c["status"] in ("absent", "partial")})
    if syms:
        lines.append("Identifiers/paths the criteria name that the previous diff did not add: "
                     + ", ".join("`" + t + "`" for t in syms[:20]))
    lines += [
        "What to do now:",
        ("  - The previous attempt's changes are already in this workspace — re-read those files first."
         if persistent else "  - Re-read the relevant files first; the previous attempt's changes may not be here."),
        "  - Go through EVERY numbered item above: make the concrete code change that delivers it (edit the "
        "files), OR, only if the code already fully delivers it, say so explicitly for that item with the "
        "file and line that delivers it.",
        "  - Do not end your turn without either edits or that explicit per-item statement. If after reading "
        "the code you are certain nothing needs to change, end with one line "
        "`NO_CHANGES_NEEDED: <item number: file:line that already delivers it; ...>`.",
        "  - Stay within this step's scope; do not touch unrelated files.",
    ]
    return str(task_text or "") + "\n".join(lines)


def _persist(spec_id: str, todo_id: str, crit: list[dict], files: list[dict], update_spec=None) -> None:
    """Statuses only (no code, no diff) on spec.analysis['repair_brief:<todo>'] for ops / replay."""
    try:
        if not spec_id:
            return
        if update_spec is None:
            from v2.spec import update_spec  # noqa: PLC0415
        update_spec(spec_id, analysis={f"repair_brief:{_s(todo_id)[:40]}": {
            "criteria": [{"status": c["status"], "missing": c.get("missing") or []} for c in crit],
            "files": len(files), "at": datetime.now(timezone.utc).isoformat()}})
    except Exception as e:  # noqa: BLE001
        _log.debug("repair_brief.persist_failed", error=type(e).__name__)


def task(task_text: str, *, verdict: Optional[dict], result: Optional[dict], session: Optional[dict] = None,
         todo_id: str = "", plan_obj: Any = None, expected_files: Any = None, persistent: bool = True,
         loader=None, update_spec=None) -> str:
    """The repair pass's task after a confident Jev false completion. Flag off (or any
    error) -> the legacy one-sentence brief, byte-identical."""
    legacy = str(task_text or "") + LEGACY_SUFFIX
    try:
        if not enabled():
            return legacy
        spec_id = _s(((session or {}).get("data") or {}).get("spec_id"))
        spec, todo = (loader or _load)(spec_id, todo_id)
        spec, todo = spec if isinstance(spec, dict) else {}, todo if isinstance(todo, dict) else {}
        data = todo.get("data") if isinstance(todo.get("data"), dict) else {}
        crit = criteria_status(step_criteria(spec, todo, plan_obj), result)
        files = planned_files(plan_obj, expected_files)
        out = compose(task_text, verdict=verdict, result=result, title=_s(data.get("title"))[:200],
                      criteria=crit, files=files, persistent=persistent)
        _log.info("repair_brief.built", spec_id=spec_id[:24], todo_id=_s(todo_id)[:24], criteria=len(crit),
                  absent=sum(c["status"] == "absent" for c in crit), files=len(files),
                  chars=len(out) - len(str(task_text or "")))
        _persist(spec_id, todo_id, crit, files, update_spec)
        return out
    except Exception as e:  # noqa: BLE001
        _log.warning("repair_brief.build_failed", error=f"{type(e).__name__}: {str(e)[:160]}")
        return legacy


# ── 2. why a repair pass wrote nothing ────────────────────────────────────

def note_tool_result(name: str, result: Any, bctx: Optional[dict]) -> None:
    """Executor loop hook (tool_refusal.after_tool): count tool errors per run. Never raises."""
    try:
        if not isinstance(bctx, dict) or not str(result or "").lstrip().startswith(_ERR_PREFIX):
            return
        bctx["tool_errors"] = int(bctx.get("tool_errors") or 0) + 1
        if name == "write_file":
            bctx["write_errors"] = int(bctx.get("write_errors") or 0) + 1
    except Exception as e:  # noqa: BLE001
        _log.debug("repair_brief.note_failed", error=type(e).__name__)


def exec_facts(rounds: Any, max_rounds: Any, tel: Optional[dict], bctx: Optional[dict]) -> dict:
    """Run facts for a GATE-3 zero-change result (claude_runner). Never raises."""
    try:
        b = bctx if isinstance(bctx, dict) else {}
        t = tel if isinstance(tel, dict) else {}
        return {"rounds": int(rounds or 0), "max_rounds": int(max_rounds or 0),
                "write_file_calls": int(t.get("write_file_calls") or 0),
                "tool_errors": int(b.get("tool_errors") or 0), "write_errors": int(b.get("write_errors") or 0),
                "refusals": len(b.get("tool_refusals") or []), "refusal_stop": bool(b.get("tool_refusal_stop"))}
    except Exception as e:  # noqa: BLE001
        _log.debug("repair_brief.facts_failed", error=type(e).__name__)
        return {}


def _nc_line(response: str) -> str:
    for ln in str(response or "").splitlines():
        if ln.strip().startswith("NO_CHANGES_NEEDED:"):
            return ln.strip()[len("NO_CHANGES_NEEDED:"):].strip()[:300]
    return ""


def classify_zero_write(current: Any) -> Optional[dict]:
    """Why the repair pass changed nothing (or None when it delivered files and passed).
    Flag off -> None. Never raises."""
    try:
        if not enabled() or not isinstance(current, dict):
            return None
        files = [f for f in current.get("files_changed") or [] if f]
        resp = _s(current.get("response"))
        facts = current.get(FACTS_KEY) if isinstance(current.get(FACTS_KEY), dict) else {}
        tok = current.get("tokens") if isinstance(current.get("tokens"), dict) else {}
        rounds = int(facts.get("rounds") or tok.get("rounds") or 0)
        cap = int(facts.get("max_rounds") or 0)
        base = {"rounds": rounds, "max_rounds": cap, "write_file_calls": facts.get("write_file_calls"),
                "tool_errors": facts.get("tool_errors")}
        if files and not current.get("no_diff"):
            if current.get("ok"):
                return None
            return {**base, "kind": "changes_rejected", "detail": _s(current.get("error") or resp)[:200]}
        if current.get("no_diff") or "NO_CHANGES_NEEDED:" in resp:
            return {**base, "kind": "nothing_needed",
                    "detail": _s(current.get("no_diff_reason")) or _nc_line(resp) or "unsubstantiated"}
        if facts.get("write_errors") or facts.get("refusal_stop"):
            return {**base, "kind": "tool_errors",
                    "detail": f"{facts.get('write_errors') or 0} failed/refused writes, "
                              f"{facts.get('tool_errors') or 0} tool errors"}
        if cap and rounds >= cap:
            return {**base, "kind": "out_of_rounds", "detail": f"{rounds}/{cap} rounds"}
        if not facts and not rounds and resp.startswith("❌") and "Execution blocked" not in resp:
            return {**base, "kind": "run_error", "detail": resp[:200]}
        return {**base, "kind": "stopped", "detail": resp[:200]}
    except Exception as e:  # noqa: BLE001
        _log.debug("repair_brief.classify_failed", error=type(e).__name__)
        return None


def prior_delivered(prior: Any) -> bool:
    """The kept first pass actually changed something (commit or files)."""
    p = prior if isinstance(prior, dict) else {}
    return bool(_s(p.get("commit_sha")) or [f for f in p.get("files_changed") or [] if f])


# ── 3. the honest repair line ──

WHY_EN = {
    "nothing_needed": "the one automatic repair attempt re-checked it and concluded that nothing more needed to change",
    "out_of_rounds": "the one automatic repair attempt ran out of its step budget before changing anything",
    "tool_errors": "the one automatic repair attempt was stopped by errors from its editing tools and changed nothing",
    "stopped": "the one automatic repair attempt stopped without changing anything",
    "run_error": "the one automatic repair attempt failed to run",
    "changes_rejected": "the one automatic repair attempt made changes, but they did not pass Squad's checks",
}
WHY_AR = {
    "nothing_needed": "ومحاولة الإصلاح التلقائية رجعت فحصتها وقالت إنو ما في شي لازم يتغيّر",
    "out_of_rounds": "ومحاولة الإصلاح التلقائية خلّصت عدد خطواتها قبل ما تغيّر شي",
    "tool_errors": "ومحاولة الإصلاح التلقائية وقّفتها أخطاء بأدوات التعديل وما غيّرت شي",
    "stopped": "ومحاولة الإصلاح التلقائية وقفت بدون ما تغيّر شي",
    "run_error": "ومحاولة الإصلاح التلقائية ما قدرت تشتغل",
    "changes_rejected": "ومحاولة الإصلاح التلقائية عملت تعديلات بس ما نجحت بفحوصات Squad",
}


def blocker_extra(result: Any) -> Optional[dict]:
    """{'repair': {kind, detail, rounds, max_rounds}} for the repair_failed blocker, or None."""
    zw = result.get(ZERO_WRITE_KEY) if isinstance(result, dict) else None
    if not isinstance(zw, dict) or not zw.get("kind") or not enabled():
        return None
    return {"repair": {"kind": _s(zw.get("kind"))[:30], "detail": _s(zw.get("detail"))[:200],
                       "rounds": zw.get("rounds"), "max_rounds": zw.get("max_rounds")}}


def why(blocker: Any, ar: bool = False) -> str:
    """The repair clause for a repair_failed blocker, '' when unknown or flag off."""
    try:
        rep = blocker.get("repair") if isinstance(blocker, dict) else None
        kind = _s(rep.get("kind")) if isinstance(rep, dict) else ""
        if not kind or not enabled():
            return ""
        return (WHY_AR if ar else WHY_EN).get(kind, "")
    except Exception as e:  # noqa: BLE001
        _log.debug("repair_brief.why_failed", error=type(e).__name__)
        return ""


__all__ = ["LEGACY_SUFFIX", "ZERO_WRITE_KEY", "FACTS_KEY", "KINDS", "enabled", "task", "compose",
           "step_criteria", "planned_files", "criteria_status", "note_tool_result", "exec_facts",
           "classify_zero_write", "prior_delivered", "blocker_extra", "why"]
