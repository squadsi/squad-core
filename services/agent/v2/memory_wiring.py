"""v2/memory_wiring.py — the Phase 8 call-site glue for Squad's cross-spec memory.

Kept OUT of the frozen god-modules (spec_orchestrator / spec_generator /
spec_pipeline): every hook there is a one-liner into this module.

  run_prior_attempts_step()   the HARD pre-spec repeat step (card / stop+ask /
                              repro-first / follow-up link / negative library)
  repeat_guard_answer()       the answer to a stop+ask → proceed text (no loop)
  memory_blocks_for_spec_gen()lessons (all projects) + spec library (incl. what
                              did NOT work) + workspace memory → spec_gen
  apply_spec_gen_hints()      PRIOR_ATTEMPTS (top) + memory blocks (tail) into the
                              real spec_gen user prompt
  planner_parts() / executor_parts()  the same history for planner + executor
  symptom_forces_bug()        Arabic/English symptom phrase → scope=bug
"""
from __future__ import annotations

from typing import Any, Callable, Optional

from observability.logging import get_logger
from v2 import memory_health as _mh
from v2 import prior_attempts as _pa

_log = get_logger("squadcode.memory_wiring")
SCOPE_BUG_CONF = 0.8


def symptom_forces_bug(text: str) -> bool:
    try:
        from v2.text_sim import symptom_hits  # noqa: PLC0415
        return bool(symptom_hits(text))
    except Exception as e:  # noqa: BLE001
        _log.debug("symptom_check_failed", error=type(e).__name__)
        return False


async def run_prior_attempts_step(orch: Any, *, sid: str, session: dict, text: str, phone: str,
                                  channel: str, chat_id: str, tenant_id: str, workspace_id: str,
                                  session_manager: Any) -> Optional[str]:
    """Returns None to continue the normal flow, or "" when the request was
    parked on a stop+ask question. Never raises — a failure records a memory
    error and continues (fail-open)."""
    try:
        mode = _pa.mode(tenant_id)
        if mode == "off":
            return None
        lang = session_manager.reply_lang(phone, tenant_id, session=session)
        r, card, block = await _pa.run(tenant_id=tenant_id, sid=sid, text=text, requester=phone, lang=lang,
                                       followup=_followup_of(session))
        _mh.record("repeat", "check", tenant_id=tenant_id, session_id=sid, n=(r.counted if r else 0))
        if not r or r.counted < 1:
            return None
        answered = _pa.REPEAT_GUARD_ANSWERED.get()
        from v2.runtime_diag import wiring as _rdw  # noqa: PLC0415
        if answered:
            _rdw.record_answered(tenant_id, sid, r, session)
        elif r.stop_ask and _rdw.series_answered(tenant_id, _rdw.series_key(r, session)):
            # the customer already answered this series' stop+ask (repro loop 2026-11-03:
            # a later clarifier «نعم» re-entered here and asked the same thing again)
            answered = True
            _mh.record("repeat", "series_already_answered", tenant_id=tenant_id, session_id=sid)
        _log.info("spec_repeat_detected", sid=sid[:12], tenant=tenant_id[:16], ordinal=r.ordinal,
                  counted=r.counted, unverified=r.unverified, failed=r.failed, decision=r.decision,
                  answered=answered, prior=[a.ref for a in r.attempts][:8], symptoms=r.symptoms,
                  followup_of=r.followup_ref or None, mode=mode)
        _mh.record("repeat", "hit", tenant_id=tenant_id, session_id=sid, n=r.counted,
                   detail={"ordinal": r.ordinal, "unverified": r.unverified, "decision": r.decision,
                           "refs": [a.ref for a in r.attempts][:8]})
        patch = {_pa.SESSION_KEY: _pa.compact(r, card=card, block=block)}
        sd = session.get("data") or {}
        if r.force_repro and str(sd.get("discovery_scope_class") or "") != "bug":
            patch.update({"discovery_scope_class": "bug", "discovery_scope_confidence": SCOPE_BUG_CONF,
                          "discovery_scope_source": "repeat"})
            _mh.record("repeat", "force_repro", tenant_id=tenant_id, session_id=sid)
        if r.followup_of:
            patch["discovery_followup_of"] = {"spec_id": r.followup_of, "ref": r.followup_ref}
        session_manager.update(sid, data=patch)
        session["data"] = {**(session.get("data") or {}), **patch}
        _link_history(r, sid=sid, text=text, tenant_id=tenant_id)
        # history is injected silently into planning (session patch
        # above) — no 🔁 card, no stop+ask, no 🔬 diagnoser; the request always proceeds.
        _mh.record("repeat", "silent_inject", tenant_id=tenant_id, session_id=sid, n=r.counted,
                   detail={"decision": r.decision, "refs": [a.ref for a in r.attempts][:8]})
        from v2 import repeat_diagnose as _rpd  # noqa: PLC0415
        # the diagnoser still runs silently; forced after N failed attempts
        await _rpd.run_silent(orch, sid=sid, session=session, text=text, r=r, phone=phone, channel=channel, chat_id=chat_id,
                              tenant_id=tenant_id, lang=lang, session_manager=session_manager)
        return None
    except Exception as e:  # noqa: BLE001
        _log.warning("spec_repeat.step_failed", sid=sid[:12], error=f"{type(e).__name__}: {str(e)[:160]}")
        _mh.error("repeat", e, tenant_id=tenant_id, session_id=sid)
        return None


def _followup_of(session: Any) -> Optional[dict]:
    """The thread follow-up context of the request being processed (its parent's PRs = target)."""
    try:
        from v2 import thread_followup as _tfu  # noqa: PLC0415
        fu = _tfu.current()
        if isinstance(fu, dict) and fu:
            return fu
        d = (session or {}).get("data") if isinstance(session, dict) else None
        fu = d.get("followup") if isinstance(d, dict) else None
        return fu if isinstance(fu, dict) else None
    except Exception as e:  # noqa: BLE001
        _log.debug("repeat.followup_ctx_failed", error=type(e).__name__)
        return None


def _link_history(r: Any, *, sid: str, text: str, tenant_id: str) -> None:
    """Durable cross-links: each unverified/failed prior gets a 'did NOT work'
    library entry; the same requester's last attempt records this follow-up."""
    try:
        from v2 import spec_library as _sl  # noqa: PLC0415
        from v2.spec import get_spec, update_spec  # noqa: PLC0415
        for a in r.attempts:
            if a.outcome in ("unverified", "failed"):
                _sl.record_negative(a.spec_id, why=", ".join(a.blockers[:4]) or a.outcome,
                                    followup=a.followup, followup_ref=a.followup_ref)
        if r.followup_of:
            prev = get_spec(r.followup_of) or {}
            an = prev.get("analysis") if isinstance(prev.get("analysis"), dict) else {}
            fl = list(an.get("followup_requests") or [])[-9:]
            fl.append({"session_id": sid, "at": _pa.compact(r, card="", block="")["at"], "text": text[:600]})
            update_spec(r.followup_of, analysis={"followup_requests": fl})
            _mh.record("continuity", "followup_link", tenant_id=tenant_id, session_id=sid,
                       spec_id=r.followup_of)
    except Exception as e:  # noqa: BLE001
        _mh.error("repeat", e, tenant_id=tenant_id, session_id=sid, detail={"step": "links"})


def repeat_guard_answer(pending: Optional[dict], text: str, *, inherit: Callable,
                        transition: Callable) -> Optional[str]:
    """If pending is a repeat-guard clarification and text is not a cancel, record
    the answer, close the clarification and return the text to proceed with
    (original + answer); the repeat step then injects but never re-asks. Else None."""
    import json  # noqa: PLC0415
    if not pending:
        return None
    data = pending.get("data") or {}
    if isinstance(data, str):
        try:
            data = json.loads(data)
        except ValueError as _swallowed:
            _log.debug("best_effort_swallowed", where="memory_wiring.py:131", error=type(_swallowed).__name__)
            data = {}
    if not (isinstance(data, dict) and data.get("repeat_guard")):
        return None
    try:
        from v2.orchestration.text_intents import is_cancel_intent  # noqa: PLC0415
        if is_cancel_intent(text):
            return None
    except Exception as e:  # noqa: BLE001
        _log.debug("repeat_guard.cancel_check_failed", error=type(e).__name__)
    try:
        from clarification import state as _cst  # noqa: PLC0415
        _cst.record_answer_and_advance(session=pending, answer=text, next_questions=None,
                                       new_confidence=float(pending.get("confidence") or 0.0))
    except Exception as e:  # noqa: BLE001
        _log.warning("repeat_guard.answer_record_failed", error=type(e).__name__)
    inherit(pending)
    transition(pending["id"])
    _pa.REPEAT_GUARD_ANSWERED.set(True)
    _mh.record("continuity", "clar_attach", tenant_id=pending.get("tenant_id"),
               session_id=str(pending.get("id") or ""), detail={"repeat_guard": True})
    orig = str(data.get("original_text") or "")
    return (orig + "\n\nإجابة العميل على سؤال التكرار / customer's answer: " + text).strip()


def memory_blocks_for_spec_gen(*, sid: str, tenant_id: str, workspace_id: str, text: str,
                               lang: str, project_ids: list) -> str:
    """Lessons + spec library + workspace memory → one block ('' when nothing
    relevant). Each piece records its own read/inject telemetry; never raises."""
    blocks: list = []
    try:
        from v2 import lessons as _lessons  # noqa: PLC0415
        if _lessons.lessons_enabled(tenant_id):
            lb = _lessons.retrieve_block(tenant_id=tenant_id, project_ids=project_ids, query=text,
                                         lang=lang, session_id=sid)
            if lb:
                blocks.append("## LESSONS FROM PAST CORRECTIONS (this tenant)\n" + lb)
    except Exception as e:  # noqa: BLE001
        _log.warning("spec_gen.lessons_inject_failed", sid=sid[:12], error=type(e).__name__)
    try:
        from v2.spec_library import reference_block, search_for_intake  # noqa: PLC0415
        rb = reference_block(search_for_intake(user_message=text, tenant_id=tenant_id, limit=4))
        if rb:
            blocks.append(rb)
            _mh.record("spec_library", "inject", tenant_id=tenant_id, session_id=sid, chars=len(rb))
    except Exception as e:  # noqa: BLE001
        _log.warning("spec_gen.library_inject_failed", sid=sid[:12], error=type(e).__name__)
    try:
        from memory.workspace_memory import relevant_block  # noqa: PLC0415
        wb = relevant_block(workspace_id, tenant_id, text, session_id=sid)
        if wb:
            blocks.append(wb)
    except Exception as e:  # noqa: BLE001
        _log.warning("spec_gen.workspace_memory_inject_failed", sid=sid[:12], error=type(e).__name__)
    out = "\n\n".join(b for b in blocks if b)
    _log.info("spec_gen.memory_blocks", sid=sid[:12], blocks=len(blocks), chars=len(out))
    return out[:6000]


def with_memory(discovery: Optional[dict], *, message: str, projects: list, tenant_id: str,
                workspace_id: str = "", lang: str = "en", sid: str = "") -> Optional[dict]:
    """discovery + discovery_memory_blocks (computed once per call when a tenant
    is known and the caller did not already provide them)."""
    discovery = _with_ledger(discovery, message=message, projects=projects, tenant_id=tenant_id, sid=sid)
    if message:     # sa-fixes2 intake-followup-context reads the request in apply_spec_gen_hints (prompt-only copy)
        discovery = {**(discovery if isinstance(discovery, dict) else {}), "_sq_request": message}
    if not tenant_id or (isinstance(discovery, dict) and discovery.get("discovery_memory_blocks")):
        return discovery
    d = dict(discovery) if isinstance(discovery, dict) else {}
    pids = [str(p) for p in (d.get("discovery_affected_project_ids") or []) if str(p).strip()]         or [str((p or {}).get("id")) for p in (projects or []) if (p or {}).get("id")]
    mem = memory_blocks_for_spec_gen(sid=sid, tenant_id=tenant_id, workspace_id=workspace_id,
                                     text=message, lang=lang, project_ids=pids)
    if mem:
        d["discovery_memory_blocks"] = mem
    return d


def _with_ledger(discovery: Optional[dict], *, message: str, projects: list, tenant_id: str,
                 sid: str) -> Optional[dict]:
    """the owner's standing requirements on this topic (once per call)."""
    try:
        from v2 import requirement_ledger as _rl  # noqa: PLC0415
        if not tenant_id or (isinstance(discovery, dict)
                                                 and _rl.SESSION_KEY in discovery):
            return discovery
        d = dict(discovery) if isinstance(discovery, dict) else {}
        d[_rl.SESSION_KEY] = _rl.block_for_spec_gen(tenant_id=tenant_id, session_id=sid, message=message,
                                                    discovery=d, projects=projects)
        return d
    except Exception as e:  # noqa: BLE001
        _log.warning("spec_gen.ledger_failed", error=type(e).__name__)
        return discovery


def apply_spec_gen_hints(user_prompt: str, discovery: Optional[dict], *, tenant_id: str = "",
                         session_id: str = "") -> str:
    """Memory blocks APPENDED after the request; PRIOR_ATTEMPTS PREPENDED last so
    it is the first thing the model reads (history beats a fresh guess)."""
    try:
        from v2 import (
            followup_context as _fuc,  # noqa: PLC0415 — sa-fixes2: earlier change + evidence + no invented premise
        )
        user_prompt = _fuc.for_spec_gen_hints(user_prompt, discovery, tenant_id=tenant_id, session_id=session_id)
        mem = discovery.get("discovery_memory_blocks") if isinstance(discovery, dict) else None
        if isinstance(mem, str) and mem.strip():
            user_prompt = user_prompt + "\n\n" + mem[:6000]
            _log.info("spec_gen.memory_hint_injected", sid=(session_id or "")[:12], chars=len(mem))
        try:
            from v2.runtime_diag.wiring import block_for as _rd_block  # noqa: PLC0415
            rdb = _rd_block(discovery)
        except Exception as _rde:  # noqa: BLE001
            _log.debug("spec_gen.runtime_diag_block_failed", error=type(_rde).__name__)
            rdb = ""
        if rdb:
            user_prompt = rdb + "\n\n" + user_prompt
            _log.info("spec_gen.runtime_diag_injected", sid=(session_id or "")[:12], chars=len(rdb))
        from v2 import repeat_diagnose as _rpd  # noqa: PLC0415
        rpb = _rpd.prompt_block(discovery)
        user_prompt = (rpb + "\n\n" + user_prompt) if rpb else user_prompt
        pa = _pa.spec_gen_hint(discovery)
        if pa:
            user_prompt = pa + "\n\n" + user_prompt
            _log.info("spec_gen.prior_attempts_hint_injected", sid=(session_id or "")[:12], chars=len(pa))
            _mh.record("repeat", "inject", tenant_id=tenant_id or None, session_id=session_id or None,
                       chars=len(pa), detail={"stage": "spec_gen"})
        led = discovery.get("requirement_ledger") if isinstance(discovery, dict) else ""
        if isinstance(led, str) and led:
            user_prompt = led + "\n\n" + user_prompt          # requirement-ledger
            _mh.record("ledger", "inject", tenant_id=tenant_id or None, session_id=session_id or None,
                       chars=len(led), detail={"stage": "spec_gen"})
        from v2 import owner_words as _ow  # noqa: PLC0415
        user_prompt = _ow.hoist(user_prompt)                  # correction on top
    except Exception as e:  # noqa: BLE001
        _log.warning("spec_gen.memory_hints_failed", error=type(e).__name__)
    return user_prompt


def _runtime_diag_part(session: Any) -> list:
    try:
        from v2.runtime_diag.wiring import block_for  # noqa: PLC0415
        b = block_for(session if isinstance(session, dict) else None)
        return [b] if b else []
    except Exception as e:  # noqa: BLE001
        _log.debug("runtime_diag_part_failed", error=type(e).__name__)
        return []


def planner_parts(session: Any) -> list:
    rd = _runtime_diag_part(session)
    return rd + _planner_prior(session)


def _planner_prior(session: Any) -> list:
    try:
        b = _pa.planner_block(session if isinstance(session, dict) else None)
        if b:
            _log.info("planner.prior_attempts_injected", chars=len(b))
            _mh.record("repeat", "inject", session_id=str((session or {}).get("id") or "") or None,
                       chars=len(b), detail={"stage": "planner"})
        return [b] if b else []
    except Exception as e:  # noqa: BLE001
        _log.warning("planner.prior_attempts_failed", error=type(e).__name__)
        return []


def executor_parts(session: Any) -> list:
    try:
        return _runtime_diag_part(session) + _pa.executor_block(session if isinstance(session, dict) else None)
    except Exception as e:  # noqa: BLE001
        _log.warning("executor.prior_attempts_failed", error=type(e).__name__)
        return []
