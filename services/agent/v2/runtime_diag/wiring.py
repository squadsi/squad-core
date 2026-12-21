"""v2/runtime_diag/wiring.py — Phase 9 call-site glue (Phase 8A repeat flow).

  should_run(text, r)     a repeat/symptom bug request on a front end → yes
  run_for_repeat(...)     BEFORE any new code on a repeat bug request: run the
                          runtime diagnoser on fresh read-only clones, persist
                          the result on the session, and return what the repeat
                          step must do instead of its generic stop+ask:
                            "proceed"            confirmed front defect (+ verified fix) →
                                                 continue the pipeline with the diagnosis
                                                 injected (spec_gen / planner / executor)
                            "proceed_uncertain"  NOT proven, but the customer already gave
                                                 evidence (or was already asked once) →
                                                 continue the normal fix pipeline with the
                                                 report attached; the PR states the uncertainty
                            "ask"                nothing given yet → ONE specific item the
                                                 customer has NOT provided
                            None                 diagnoser off / shadow / not applicable
                                                 → the Phase 8A behaviour, unchanged

Request-series guard (repro loop, Example 2026-11-03 04:31–04:37: the URL was asked,
given, then asked AGAIN after a clarifier «نعم»; runtime-diag-series-guard, default on):
  * evidence (URL / screenshot / steps / HAR) is collected from the WHOLE request series
    — this message, the session's messages + clarification answers, the repeat-guard
    origin chain, prior attempts, and what earlier runs of the series recorded — and
    fed to the diagnoser; an item already provided is never asked for;
  * at most ONE diagnosis run per series unless new evidence arrived, and at most ONE
    evidence ask; a clarifier "yes" with nothing new never re-runs it;
  * the 🔬 progress line is sent once per actual run; the final message uses the shared
    card layout; why the reproduction failed (route mapping / mock / build / auth) is in
    the report and in Ops (pipeline_events detail fail_stage).
Never raises (fail-open to the Phase 8A behaviour).
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import shutil
import time
from typing import Any, Callable, Optional

from observability.logging import get_logger
from v2.runtime_diag import engine, intake, report

_log = get_logger("squadcode.runtime_diag.wiring")
SERIES_WINDOW_H = 24
MAX_REPOS = 6


def series_guard_on() -> bool:
    return True


def should_run(text: str, r: Any) -> bool:
    if r is None or not getattr(r, "force_repro", False):
        return False
    texts = [text] + [getattr(a, "message", "") or "" for a in getattr(r, "attempts", []) or []]
    return bool(intake.ui_symptoms(" \n".join(texts)) or getattr(r, "symptoms", None))


def _prior_texts(r: Any) -> list:
    out = []
    for a in getattr(r, "attempts", []) or []:
        for t in (getattr(a, "message", ""), getattr(a, "followup", "")):
            if t and t not in out:
                out.append(t)
    return out


def _prior_files(r: Any) -> list:
    out = []
    for a in getattr(r, "attempts", []) or []:
        for pr in getattr(a, "prs", []) or []:
            for f in (pr.get("files") if isinstance(pr, dict) else []) or []:
                p = f.get("f") if isinstance(f, dict) else f
                if p and p not in out:
                    out.append(p)
    return out[:40]


def _prior_repos(r: Any) -> list:
    """Repos the earlier attempts of this request opened PRs on (most recent first)."""
    out = []
    for a in reversed(getattr(r, "attempts", []) or []):
        for pr in getattr(a, "prs", []) or []:
            repo = str((pr.get("repo") if isinstance(pr, dict) else getattr(pr, "repo", "")) or "").strip()
            if repo and repo.lower() not in out:
                out.append(repo.lower())
    return out


def series_key(r: Any, session: Optional[dict] = None) -> str:
    """PURE. One key per request series: the follow-up target, else the prior attempts."""
    f = str(getattr(r, "followup_of", "") or "")
    if f:
        return "f:" + f[:40]
    ids = sorted(str(getattr(a, "spec_id", "") or "") for a in getattr(r, "attempts", []) or [])
    ids = [i for i in ids if i]
    if ids:
        return "a:" + hashlib.sha1("|".join(ids).encode()).hexdigest()[:16]
    return "s:" + str((session or {}).get("id") or "")[:40]


def _data(s: Any) -> dict:
    d = (s or {}).get("data") if isinstance(s, dict) else None
    if isinstance(d, str):
        try:
            d = json.loads(d)
        except ValueError as _swallowed:
            _log.debug("best_effort_swallowed", where="runtime_diag.wiring", error=type(_swallowed).__name__)
            d = {}
    return d if isinstance(d, dict) else {}


def _session_texts(s: Optional[dict]) -> list:
    out = []
    if not isinstance(s, dict):
        return out
    msgs = s.get("messages")
    if isinstance(msgs, str):
        try:
            msgs = json.loads(msgs)
        except ValueError as _swallowed:
            _log.debug("best_effort_swallowed", where="runtime_diag.wiring", error=type(_swallowed).__name__)
            msgs = []
    for m in msgs or []:
        if isinstance(m, dict) and (m.get("role") or "user") == "user" and m.get("text"):
            out.append(str(m["text"]))
    d = _data(s)
    if d.get("original_text"):
        out.append(str(d["original_text"]))
    for h in d.get("clarification_history") or []:
        if isinstance(h, dict) and h.get("answer"):
            out.append(str(h["answer"]))
    return out


def series_texts(*, text: str, session: Optional[dict], r: Any, get_session: Optional[Callable] = None) -> list:
    """Every customer text of the request series (deduped): this message, the session's
    user messages + original text + clarification answers, the repeat-guard origin chain
    (each clarification's origin session, ≤5 hops), the prior attempts."""
    out: list = []

    def add(ts):
        for t in ts:
            t = str(t or "").strip()
            if t and t not in out:
                out.append(t)
    add([text])
    add(_session_texts(session))
    seen = {str((session or {}).get("id") or "")}
    cur = session
    for _ in range(5):
        origin = str((_data(cur).get("repeat_guard") or {}).get("origin_sid") or "")
        if not origin or origin in seen or get_session is None:
            break
        seen.add(origin)
        try:
            cur = get_session(origin)
        except Exception:  # noqa: BLE001
            _log.debug("runtime_diag.origin_read_failed", sid=origin[:12])
            break
        add(_session_texts(cur))
    add(_prior_texts(r))
    return out


def _db_fetch(sql: str, args: tuple) -> list:
    import db  # noqa: PLC0415
    return db.fetch_all(sql, args) or []


def series_runs(tenant_id: str, key: str, fetch: Optional[Callable] = None) -> list:
    """Earlier diagnoser runs / answers of this series (oldest first) from Ops events."""
    if not (tenant_id and key):
        return []
    try:
        rows = (fetch or _db_fetch)(
            "SELECT detail FROM pipeline_events WHERE kind = 'memory' AND stage = 'repeat' AND tenant_id = %s "
            "AND detail->>'op' IN ('runtime_diag', 'series_answered') AND detail->>'series' = %s "
            f"AND ts > NOW() - INTERVAL '{int(SERIES_WINDOW_H)} hours' ORDER BY ts", (tenant_id, key))
    except Exception as e:  # noqa: BLE001
        _log.warning("runtime_diag.series_read_failed", error=type(e).__name__)
        return []
    out = []
    for row in rows:
        d = row.get("detail") if isinstance(row, dict) else row
        if isinstance(d, str):
            try:
                d = json.loads(d)
            except ValueError as _swallowed:
                _log.debug("best_effort_swallowed", where="runtime_diag.wiring", error=type(_swallowed).__name__)
                d = {}
        if isinstance(d, dict):
            out.append(d)
    return out


def series_answered(tenant_id: str, key: str, fetch: Optional[Callable] = None) -> bool:
    """The customer already answered a repeat-guard stop+ask (or an evidence ask) in this series."""
    return any(d.get("op") == "series_answered" for d in series_runs(tenant_id, key, fetch))


def record_answered(tenant_id: str, sid: str, r: Any, session: Optional[dict] = None) -> None:
    try:
        from v2 import memory_health as _mh  # noqa: PLC0415
        _mh.record("repeat", "series_answered", tenant_id=tenant_id, session_id=sid,
                   detail={"series": series_key(r, session)})
    except Exception as e:  # noqa: BLE001
        _log.debug("runtime_diag.record_answered_failed", error=type(e).__name__)


def _remembered(runs: list) -> dict:
    ev: dict = {}
    for d in runs:
        ev = intake.merge(ev, d.get("evidence") or {})
    return ev


def plan_decision(rep: dict, *, ev: dict, asked: list, proof_first: bool) -> tuple:
    """PURE. (decision, ask_keys) after a run.
    confirmed → proceed. Already asked once in this series → proceed_uncertain (max ONE ask).
    Evidence given → proceed_uncertain (unless the owner asked for proof first: then ONE
    different item). Nothing given → ask ONE item the customer has not provided."""
    if rep.get("outcome") in ("fixed_verified", "confirmed_fix_unverified", "partially_fixed"):
        return "proceed", []
    have = set(intake.provided(ev))
    want = []
    for a in rep.get("ask") or []:
        k = intake.ask_key(a)
        if k not in have and k not in asked and k not in want:
            want.append(k)
    if not want:
        for k in ("url", "screenshot", "har", "steps"):          # a DIFFERENT, specific item
            if k not in have and k not in asked:
                want.append(k)
                break
    if asked:                                   # max ONE evidence ask per series
        return "proceed_uncertain", []
    if have and not proof_first:                # evidence given → don't block
        return "proceed_uncertain", []
    return ("ask", want[:1]) if want else ("proceed_uncertain", [])


async def _checkout(tenant_id: str, projects: Any, run_dir: str, prefer: Optional[list] = None) -> dict:
    """Fresh read-only clones (≤ MAX_REPOS). Repos the earlier attempts of this request
    touched go FIRST (Example 2026-11-03: the old Panel app was the 7th project and never
    cloned, so its route could not be mapped)."""
    from initiatives import goal_run, store  # noqa: PLC0415
    from v2.epics.merge_watch import _token_for  # noqa: PLC0415
    vals = list(projects.values()) if isinstance(projects, dict) else list(projects or [])
    cands = []
    for p in vals:
        for gh in store._github_names((p or {}).get("repos")) or []:
            cands.append((gh, p))
    pref = [x.lower() for x in prefer or []]

    def rank(c):
        gh = c[0].lower()
        short = gh.split("/")[-1]
        for i, x in enumerate(pref):
            if x == gh or x.split("/")[-1] == short:
                return i
        return len(pref) + 1
    cands.sort(key=rank)                                     # stable: original order otherwise
    repos = {}
    for gh, p in cands:
        if len(repos) >= MAX_REPOS:
            break
        if gh.split("/")[-1] in repos:
            continue
        dest = os.path.join(run_dir, "src", gh.split("/")[-1])
        from workspace.branch_resolver import aresolve_clone_branch  # noqa: PLC0415
        tok = _token_for(gh) or ""
        br = await aresolve_clone_branch(gh, (p or {}).get("default_branch"), token=tok or None,
                                         project_id=(p or {}).get("id") or "", site="runtime_diag")
        await asyncio.to_thread(goal_run._clone, gh, br, dest, tok)
        repos[gh.split("/")[-1]] = dest
    return repos


_BG: set = set()          # strong refs to shadow runs (never garbage-collected mid-run)


def _get_session_fn(session_manager: Any) -> Optional[Callable]:
    fn = getattr(session_manager, "get_session_by_id", None)
    return fn if callable(fn) else None


async def run_for_repeat(orch: Any, *, sid: str, session: dict, text: str, r: Any, phone: str,
                         channel: str, chat_id: str, tenant_id: str, lang: str,
                         session_manager: Any, fetch: Optional[Callable] = None) -> Optional[dict]:
    try:
        mode = engine.mode(tenant_id)
        if mode == "off" or not should_run(text, r):
            return None
        projects = orch._get_user_projects(phone, tenant_id)
        if not projects:
            return None
        guard = mode == "on"
        key = series_key(r, session)
        texts = series_texts(text=text, session=session, r=r, get_session=_get_session_fn(session_manager))
        runs = series_runs(tenant_id, key, fetch) if guard else []
        diag_runs = [d for d in runs if d.get("op") == "runtime_diag" and d.get("mode") == "on"]
        ev = intake.merge(intake.evidence(texts), _remembered(diag_runs))
        sig = intake.evidence_sig(ev)
        asked = [k for d in diag_runs for k in d.get("asked") or []]
        kw = dict(sid=sid, session=session, text=text, r=r, tenant_id=tenant_id, lang=lang,
                  projects=projects, session_manager=session_manager, mode=mode, texts=texts, ev=ev,
                  key=key, sig=sig, asked=asked, proof_first=intake.proof_first(texts))
        if mode != "on":
            # shadow: never delay or change the customer's flow — run in the background
            task = asyncio.create_task(_execute(**kw))
            _BG.add(task)
            task.add_done_callback(_BG.discard)
            return None
        if guard and diag_runs and diag_runs[-1].get("sig") == sig:
            # nothing new since the last run of this series → never re-run, never re-ask
            last = diag_runs[-1]
            dec = "proceed" if last.get("decision") == "proceed" else "proceed_uncertain"
            from v2 import memory_health as _mh  # noqa: PLC0415
            _mh.record("repeat", "runtime_diag_skip", tenant_id=tenant_id, session_id=sid,
                       detail={"series": key, "decision": dec, "runs": len(diag_runs),
                               "fail_stage": last.get("fail_stage") or ""})
            _log.info("runtime_diag.series_skip", sid=(sid or "")[:12], series=key, decision=dec)
            prev = _data(session).get(report.SESSION_KEY)
            if dec == "proceed_uncertain" and isinstance(prev, dict) and not prev.get("uncertain"):
                patch = {report.SESSION_KEY: {**prev, "uncertain": True}}
                session_manager.update(sid, data=patch)
                session["data"] = {**(session.get("data") or {}), **patch}
            return {"decision": dec, "card": "", "skipped": True}
        await orch.wa_send(phone, ("🔬 قبل أي تعديل جديد: عم شغّل الواجهة بنسخة تجريبية وأعيد إنتاج المشكلة "
                                   "لأثبت سببها (بضع دقائق)…") if lang.startswith("ar") else
                           ("🔬 Before any new change I'm running the front end in a sandbox to reproduce "
                            "the problem and confirm its cause (a few minutes)…"), channel, chat_id)
        return await _execute(**kw)
    except Exception as e:  # noqa: BLE001
        _log.warning("runtime_diag.repeat_failed", sid=(sid or "")[:12], error=f"{type(e).__name__}: {str(e)[:200]}")
        return None


async def _execute(*, sid: str, session: dict, text: str, r: Any, tenant_id: str, lang: str, projects: Any,
                   session_manager: Any, mode: str, texts: Optional[list] = None, ev: Optional[dict] = None,
                   key: str = "", sig: str = "", asked: Optional[list] = None,
                   proof_first: bool = False) -> Optional[dict]:
    from v2 import memory_health as _mh  # noqa: PLC0415
    run_dir = os.path.join(engine.runs_root(), f"{sid[:12]}-{int(time.time())}")
    t0 = time.time()
    texts = texts if texts is not None else [text] + _prior_texts(r)
    ev = ev if ev is not None else intake.evidence(texts)
    try:
        os.makedirs(run_dir, exist_ok=True)
        try:
            repos = await _checkout(tenant_id, projects, run_dir, prefer=_prior_repos(r))
            budget = float(os.getenv("SQ_RUNTIME_DIAG_BUDGET_S", "2400") or 2400)
            # the whole series' evidence: remembered URLs from earlier runs ride along too
            extra = [u for u in ev.get("url") or [] if u not in intake.url_paths(texts)]
            rep = await asyncio.wait_for(engine.diagnose_frontend(
                text=text, prior_texts=[t for t in texts if t != text] + extra, repos=repos,
                runner=engine.SandboxRunner(), run_dir=os.path.join(run_dir, "run"), dry_run=mode != "on",
                prior_files=_prior_files(r)), budget)
            rep["shot_links"] = await asyncio.to_thread(report.upload_shots, rep, f"goal-runs/rd-{sid[:12]}")
        finally:
            shutil.rmtree(os.path.join(run_dir, "src"), ignore_errors=True)       # customer code copies
            shutil.rmtree(os.path.join(run_dir, "run", "front"), ignore_errors=True)
            for d in ("run",):
                for n in os.listdir(os.path.join(run_dir, d)) if os.path.isdir(os.path.join(run_dir, d)) else []:
                    if n.startswith("dist-"):
                        shutil.rmtree(os.path.join(run_dir, d, n), ignore_errors=True)
        rep["repos_checked"] = sorted(repos)
        decision, ask = plan_decision(rep, ev=ev, asked=list(asked or []), proof_first=proof_first)
        if decision == "proceed_uncertain":
            rep["uncertain"] = True
        rep["series"] = key
        rep["evidence"] = {k: v for k, v in ev.items() if v}
        comp = report.compact(rep)
        skey = report.SESSION_KEY if mode == "on" else report.SESSION_KEY + "_shadow"
        patch = {skey: comp}
        rc = report.root_cause(rep)
        if rc and mode == "on":
            patch.update({"discovery_root_cause": rc, "discovery_root_cause_source": "reproduced"})
        session_manager.update(sid, data=patch)
        session["data"] = {**(session.get("data") or {}), **patch}
        _log.info("runtime_diag.repeat_done", sid=sid[:12], mode=mode, outcome=rep.get("outcome"),
                  confirmed=rep.get("confirmed"), url=rep.get("url"), s=int(time.time() - t0),
                  decision=decision, fail_stage=rep.get("fail_stage"), series=key,
                  evidence=intake.provided(ev), repos=rep["repos_checked"])
        _mh.record("repeat", "runtime_diag", tenant_id=tenant_id, session_id=sid,
                   detail={"outcome": rep.get("outcome"), "confirmed": rep.get("confirmed"), "mode": mode,
                           "test_infra": rep.get("test_infra") or "", "s": int(time.time() - t0),
                           "series": key, "sig": sig or intake.evidence_sig(ev), "decision": decision,
                           "asked": ask if decision == "ask" else [],
                           "evidence": {"url": (ev.get("url") or [])[:4],
                                        **{k: True for k in ("screenshot", "steps", "har") if ev.get(k)}},
                           "fail_stage": rep.get("fail_stage") or "",
                           "fail_why": ((rep.get("fail_why") or {}).get("en") or rep.get("why") or "")[:240],
                           "repos": rep["repos_checked"][:8]})
        if mode != "on":
            return None
        return {"decision": decision, "card": report.layout_card(rep, lang, decision=decision, ask=ask)}
    except Exception as e:  # noqa: BLE001
        _log.warning("runtime_diag.execute_failed", sid=(sid or "")[:12], error=f"{type(e).__name__}: {str(e)[:200]}")
        try:
            _mh.error("repeat", e, tenant_id=tenant_id, session_id=sid,
                      detail={"step": "runtime_diag", "series": key, "fail_stage": "error"})
        except Exception as e2:  # noqa: BLE001
            _log.debug("runtime_diag.health_error_failed", error=type(e2).__name__)
        return None


def block_for(session_or_data: Any) -> str:
    d = session_or_data or {}
    if isinstance(d, dict) and isinstance(d.get("data"), dict):
        d = d["data"]
    return report.prompt_block(d.get(report.SESSION_KEY) if isinstance(d, dict) else None)


__all__ = ["should_run", "run_for_repeat", "block_for", "series_key", "series_texts", "series_runs",
           "series_answered", "record_answered", "plan_decision", "series_guard_on"]
