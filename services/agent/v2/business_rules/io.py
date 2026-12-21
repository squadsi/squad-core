"""Business acceptance rules - IO and hooks.

  generate(tenant, text, ws)   code rules of the feature (code index) + practice of the request's domains + the
                               request -> ONE model call (initiatives.plan.llm_json, metadata tier) -> rules.normalize.
                               No domain and no code rule = no rule, no model call.
  ask(orch, ...)               intake hook (spec_orchestrator, right after fix #5c's question): requests about a
                               business domain get their rules at intake (stored on the session for the planner);
                               when ONE decision is open and unsafe to default, Squad asks it with the recommended
                               default (same clarification path as fix #5c) and stops; else it proceeds silently.
  on_answer(pending, text)     clarification/gate hook: the answer is final (never re-scored into more questions).
  aensure / ensure             planner hook (planner_protected.acompose): the spec's rules exist before the first
                               plan (session copy, else generated once per spec; never asks at planning time).
  for_planner(...)             protected planner section (no model call; reads what ensure stored).
  executor_law_for(meta, pid)  must rules prepended to the executor's task.
  record_of(spec)              the stored record (journey goals / PR table).
  plan_directive(...)          plan_gate hook: one corrective re-plan when a plan names no must rule id.
Never raises; logs carry no request content.
"""
from __future__ import annotations

import asyncio
import json
import re
import threading
import time
from typing import Any, Optional

from observability.logging import get_logger
from v2.business_rules import code_rules as cr
from v2.business_rules import practice as pr
from v2.business_rules import rules as R

_log = get_logger("squadcode.business_rules")

KIND = "business_rule_decision"
INTAKE_TIMEOUT_S = 45
PLAN_TIMEOUT_S = 75
_OFF = ("off", "0", "false", "no", "shadow")
_MEM: dict = {}
_LOCKS: dict = {}
_GUARD = threading.Lock()


def _flag(name: str, tenant_id: str = "") -> bool:
    try:
        from flags.service import env_or_flag  # noqa: PLC0415
        return str(env_or_flag(name, "on", tenant_id=tenant_id or None) or "on").strip().strip('"').lower() not in _OFF
    except Exception as e:  # noqa: BLE001 - flag store down -> default on
        _log.debug("business_rules_flag_failed", flag=name, error=type(e).__name__)
        return True


def enabled(tenant_id: str = "") -> bool:
    return True


def ask_enabled(tenant_id: str = "") -> bool:
    return True


def _data(obj: Any) -> dict:
    d = (obj or {}).get("data") if isinstance(obj, dict) else None
    if isinstance(d, str):
        try:
            d = json.loads(d)
        except ValueError as e:
            _log.debug("business_rules_data_unreadable", error=str(e)[:80])
            d = {}
    return d if isinstance(d, dict) else {}


def _analysis(spec: Any) -> dict:
    a = (spec or {}).get("analysis") if isinstance(spec, dict) else None
    if isinstance(a, str):
        try:
            a = json.loads(a)
        except ValueError as e:
            _log.debug("business_rules_analysis_unreadable", error=str(e)[:80])
            a = {}
    return a if isinstance(a, dict) else {}


# ── sources ──────────────────────────────────────────────────────────────────────────────────────────────────
def feature_term(tenant_id: str, text: str) -> str:
    try:
        from v2.orchestration import feature_domain_io as _fdi  # noqa: PLC0415
        got = _fdi.pick_terms(tenant_id, text, limit=1)
        return got[0] if got else ""
    except Exception as e:  # noqa: BLE001
        _log.debug("business_rules_term_failed", error=type(e).__name__)
        return ""


def domain_map_text(tenant_id: str, term: str, workspace_id: str = "") -> str:
    if not term:
        return ""
    try:
        from v2.orchestration import feature_domain_io as _fdi  # noqa: PLC0415
        from v2.orchestration import feature_domain_map as _fdm  # noqa: PLC0415
        m = _fdi.get_map(tenant_id, term, workspace_id, background=True) if _fdi.enabled(tenant_id) else None
        return _fdm.render(m, limit=2500) if m else ""
    except Exception as e:  # noqa: BLE001
        _log.debug("business_rules_map_failed", error=type(e).__name__)
        return ""


def code_rules_for(tenant_id: str, term: str, text: str = "", limit: int = 6000) -> list:
    """The rules the code index shows for the feature (validators / publish rules / DB constraints)."""
    if not tenant_id or not term:
        return []
    try:
        from atlas import tenant_reads as tr  # noqa: PLC0415
        nodes = tr.tenant_sweep(tenant_id, terms=[term], limit=limit)
        src = [(str(getattr(n, "file_path", "") or ""),
                " ".join(str(x or "") for x in (getattr(n, "signature", ""), getattr(n, "body_snippet", ""))))
               for n in nodes or []]
        words = ([term] + pr.keywords(pr.domains(f"{text} {term}"))
                 + [w for w in re.findall(r"[a-z]{4,}", str(text or "").lower())][:20])
        return cr.extract(src, words)
    except Exception as e:  # noqa: BLE001
        _log.warning("business_rules_code_failed", error=type(e).__name__)
        return []


def generate(tenant_id: str, text: str, workspace_id: str = "", *, call: Any = None, term: Optional[str] = None,
             code: Optional[list] = None) -> dict:
    """The rule record of one request (blocking: run in a thread)."""
    t0 = time.time()
    term = feature_term(tenant_id, text) if term is None else term
    ds = pr.domains(f"{text} {term}")
    code = code_rules_for(tenant_id, term, text) if code is None else code
    practice = pr.for_domains(ds)
    if not practice and not code:
        rec = {"v": R.VERSION, "rules": [], "code_rules": [], "term": term, "source": "none",
               "req": R.req_hash(text)}
    else:
        from initiatives import plan as _pl  # noqa: PLC0415
        ans = _pl.llm_json(R.SYSTEM, R.prompt(text, practice=practice, code=code,
                                              domain_map=domain_map_text(tenant_id, term, workspace_id)), call=call)
        rec = R.normalize(ans, request=text, practice=practice, code=code, term=term)
        rec["domains"] = ds
    q = R.pick_question(rec)
    rec["question"] = q.get("key") if q else ""
    rec["at"] = int(time.time())
    _log.info("business_rules_built", tenant=str(tenant_id)[:16], term=term, domains=ds, source=rec.get("source"),
              rules=len(rec["rules"]), must=len(R.must_rules(rec)), code_rules=len(rec.get("code_rules") or []),
              journey=len(R.journey_goals(rec)), open_decision=bool(q), secs=round(time.time() - t0, 1))
    return rec


# ── intake: the ONE question ────────────────────────────────────────────────────────────────────────────────
async def ask(orch: Any, *, session_id: str, text: str, phone: str, channel: str, chat_id: str, tenant_id: str,
              workspace_id: str, lang: str = "en") -> bool:
    """True = asked (the caller stops and closes its intake)."""
    try:
        if not pr.domains(text):
            return False
        if __import__("v2.thread_followup", fromlist=["_"]).current():
            return False
        rec = await asyncio.wait_for(asyncio.to_thread(generate, tenant_id, text, workspace_id),
                                     timeout=INTAKE_TIMEOUT_S)
        from v2.orchestration import session_manager as _sm  # noqa: PLC0415
        if session_id:
            _sm.update(session_id, data={R.KEY: rec})
        q = R.pick_question(rec) if ask_enabled(tenant_id) and R.ANSWER_MARK not in str(text) else None
        if not q:
            return False
        from clarification import state as _cs  # noqa: PLC0415
        msg = R.question_text(q, lang, text)
        clar = _cs.open_clarification(phone=phone, tenant_id=tenant_id, workspace_id=workspace_id,
                                      channel=channel, chat_id=chat_id, original_text=text,
                                      questions=[q.get("question") or ""], confidence=0.0)
        if not clar:
            return False
        _sm.update(clar, data={"clar_kind": KIND, "br_question": q, R.KEY: rec})
        await orch.wa_send(phone, msg, channel, chat_id)
        _log.info("business_rules_asked", clar_sid=str(clar)[:16], decision=q.get("key"), rules=q.get("rule_ids"),
                  lang="ar" if "سؤال" in msg else "en")
        return True
    except asyncio.TimeoutError:
        _log.warning("business_rules_intake_timeout", secs=INTAKE_TIMEOUT_S)
        return False
    except Exception as e:  # noqa: BLE001
        _log.warning("business_rules_ask_failed", error=f"{type(e).__name__}: {str(e)[:160]}")
        return False


def on_answer(pending: Any, text: str) -> Optional[str]:
    """The clarified request when 'pending' is this question's clarification; None otherwise."""
    d = _data(pending)
    if d.get("clar_kind") != KIND:
        return None
    q = d.get("br_question") if isinstance(d.get("br_question"), dict) else {}
    try:
        from clarification import state as _cs  # noqa: PLC0415
        _cs.record_answer_and_advance(session=pending, answer=str(text or "")[:1000], next_questions=None,
                                      new_confidence=1.0)
    except Exception as e:  # noqa: BLE001
        _log.warning("business_rules_record_failed", error=type(e).__name__)
    chosen = R.map_answer(q, text)
    idx = (q.get("options") or []).index(chosen) if chosen in (q.get("options") or []) else -1
    _log.info("business_rules_answered", clar_sid=str((pending or {}).get("id") or "")[:16], decision=q.get("key"),
              choice=idx, default=idx == int(q.get("default") or 0))
    return R.clarified(str(d.get("original_text") or ""), q, text)


# ── planning: rules exist before the first plan ─────────────────────────────────────────────────────────────
def _spec_id(session: Any) -> str:
    d = _data(session)
    tp = d.get("todo_pipeline_v2") if isinstance(d.get("todo_pipeline_v2"), dict) else {}
    sp = d.get("spec") if isinstance(d.get("spec"), dict) else {}
    return str(d.get("spec_id") or tp.get("spec_id") or sp.get("id") or "")


def _lock(key: str) -> threading.Lock:
    with _GUARD:
        return _LOCKS.setdefault(key, threading.Lock())


def ensure(session: Any, user_message: str = "", project: Optional[dict] = None, *, call: Any = None) -> dict:
    """The spec's rule record, generated once per spec (blocking; aensure runs it in a thread)."""
    s = session if isinstance(session, dict) else {}
    tenant = str(s.get("tenant_id") or (project or {}).get("tenant_id") or "")
    sid = _spec_id(s)
    key = sid or f"sess:{s.get('id') or ''}"
    with _lock(key):
        if key in _MEM:
            return _MEM[key]
        rec: dict = {}
        spec = None
        if sid:
            from v2.spec import get_spec  # noqa: PLC0415
            spec = get_spec(sid) or {}
            rec = _analysis(spec).get(R.KEY) or {}
        if not (isinstance(rec, dict) and rec.get("v") == R.VERSION):
            rec = _data(s).get(R.KEY) or {}
        stored = isinstance(rec, dict) and rec.get("v") == R.VERSION
        if not stored:
            text = str(user_message or (spec or {}).get("user_message") or _data(s).get("original_text") or "")
            rec = generate(tenant, text, str(s.get("workspace_id") or ""), call=call)
        if sid and R.KEY not in _analysis(spec):
            from v2.spec import update_spec  # noqa: PLC0415
            update_spec(sid, analysis={R.KEY: rec})
        _MEM[key] = rec
        if len(_MEM) > 500:
            _MEM.pop(next(iter(_MEM)))
        return rec


async def aensure(session: Any, user_message: str = "", project: Optional[dict] = None) -> dict:
    try:
        return await asyncio.wait_for(asyncio.to_thread(ensure, session, user_message, project),
                                      timeout=PLAN_TIMEOUT_S)
    except Exception as e:  # noqa: BLE001 - planning never waits on this
        _log.warning("business_rules_ensure_failed", error=type(e).__name__)
        return {}


def _cached(session: Any) -> dict:
    s = session if isinstance(session, dict) else {}
    sid = _spec_id(s)
    rec = _MEM.get(sid or f"sess:{s.get('id') or ''}")
    if rec is None and sid:
        from v2.spec import get_spec  # noqa: PLC0415
        rec = _analysis(get_spec(sid) or {}).get(R.KEY)
    if rec is None:
        rec = _data(s).get(R.KEY)
    return rec if isinstance(rec, dict) else {}


def for_planner(session: Any, user_message: str = "", project: Optional[dict] = None) -> str:
    """planner_protected.compose hook: the BUSINESS ACCEPTANCE RULES section ('' = none). No model call."""
    try:
        s = session if isinstance(session, dict) else {}
        if not enabled(str(s.get("tenant_id") or "")):
            return ""
        rec = _cached(s)
        out = R.planner_section(rec)
        if out:
            _log.info("business_rules_injected", spec_id=_spec_id(s)[:20], rules=len(rec.get("rules") or []),
                      must=len(R.must_rules(rec)), chars=len(out))
        return out
    except Exception as e:  # noqa: BLE001
        _log.warning("business_rules_planner_failed", error=type(e).__name__)
        return ""


def record_of(spec: Any) -> dict:
    rec = _analysis(spec).get(R.KEY)
    return rec if isinstance(rec, dict) and rec.get("rules") else {}


def record_for(spec_id: str) -> dict:
    """The stored record of a spec id ({} when none / off). Never raises."""
    try:
        if not spec_id:
            return {}
        from v2.spec import get_spec  # noqa: PLC0415
        return record_of(get_spec(str(spec_id)) or {})
    except Exception as e:  # noqa: BLE001
        _log.warning("business_rules_record_read_failed", error=type(e).__name__)
        return {}


def journey_goals_of(spec: Any) -> list:
    try:
        return R.journey_goals(record_of(spec))
    except Exception as e:  # noqa: BLE001
        _log.warning("business_rules_goals_failed", error=type(e).__name__)
        return []


def executor_law_for(pr_meta: Any, project_id: str = "") -> str:
    """claude_runner hook: the must rules for the executor ('' = none)."""
    try:
        meta = pr_meta if isinstance(pr_meta, dict) else {}
        sid = str(meta.get("spec_id") or "")
        if not sid or not enabled(str(meta.get("tenant_id") or "")):
            return ""
        from v2.spec import get_spec  # noqa: PLC0415
        law = R.executor_law(record_of(get_spec(sid) or {}))
        if law:
            _log.info("business_rules_executor_law", spec_id=sid[:20], project_id=str(project_id)[:16], chars=len(law))
        return law
    except Exception as e:  # noqa: BLE001
        _log.warning("business_rules_executor_failed", error=type(e).__name__)
        return ""


def plan_directive(*, session: Any, spec: Any, plan_obj: Any) -> str:
    """plan_gate hook: the repair directive when the plan names none of the must rules it should ('' = ok)."""
    try:
        s = session if isinstance(session, dict) else {}
        if not enabled(str(s.get("tenant_id") or "")):
            return ""
        if isinstance(spec, dict) and _analysis(spec).get(R.KEY):
            rec = record_of(spec)
        elif isinstance(spec, dict) and spec.get("id") and str(spec["id"]) in _MEM:
            rec = _MEM[str(spec["id"])]
        elif isinstance(spec, dict) and spec.get("id"):
            from v2.spec import get_spec  # noqa: PLC0415
            rec = record_of(get_spec(str(spec["id"])) or {})
        else:
            rec = _cached(s)
        missing = R.plan_missing(rec, plan_obj)
        if not missing:
            return ""
        _log.info("business_rules_plan_reject", spec_id=_spec_id(s)[:20], missing=[r["id"] for r in missing])
        return R.plan_directive(missing)
    except Exception as e:  # noqa: BLE001
        _log.warning("business_rules_plan_check_failed", error=type(e).__name__)
        return ""


__all__ = ["KIND", "aensure", "ask", "ask_enabled", "code_rules_for", "enabled", "ensure",
           "executor_law_for", "for_planner", "generate", "journey_goals_of", "on_answer", "plan_directive",
           "record_for", "record_of"]
