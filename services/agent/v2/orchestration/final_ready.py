"""v2/orchestration/final_ready.py — «✅ خلص» reaches the owner only when the PR is READY; until then ONE honest line
says Squad is still finishing it, and Squad keeps going.

Owner, 2026-11-24 14:43 UTC: «مشكلتي إنو لسا بيطلع draft، ليش ما عم يكتمل؟». Measured on live (2026-11-22 →
11-24, 38 Squad PRs): 30 were merged by the owner while still drafts — 9 of them within minutes of the «✅ خلص» that
final-ci-gate sends at once for a repo without CI, while Squad's own build of the PR was still queued / running
(sso#61 / #62 / #63 / #64, acmeapp#144 / #145 / #146 / #147, acmev1#154): the owner read ✅ as «done» and
merged a PR nothing had built yet.

final-ready-only (default on; env > feature_flags row (per tenant) > on; needs final-no-wait; "off" = ✅ at once
as before):
  * at the final (final_no_wait.send_early, final_ci_gate.tick when every CI PR is green): every open PR of the request
    is checked with pr_ready_gate.decide; all ready → the «✅ خلص» final as before. Otherwise the final is the
    «⏳ still finishing» title + one line per PR + ONE honest line (Squad builds and checks it and fixes what fails by
    itself; ✅ comes here when the PR is ready) and the wait is stored (final_nowait.ready_wait);
  * followup() (end of Squad's deferred build, end of the journey, the 2-minute sweep) sends «✅ خلص — <PR> ready to
    merge» ONCE when every open PR is ready; when nothing runs any more and a PR is still held, the existing honest
    verdict line («⚠️ Update: the build still fails after Squad's own repair attempts (…)») instead. PRs merged /
    closed by hand end the wait silently. Fixed per-dialect templates, the request's own thread, never a task.
Never raises into a sender.
"""
from __future__ import annotations

import time
from typing import Callable, Optional

from observability.logging import get_logger

_log = get_logger("squadcode.final_ready")

KEY = "ready_wait"
_OFF = ("0", "off", "false", "no")
GIVE_UP_S = 4 * 3600

_T = {
    "en": {"title": "⏳ Squad is still finishing this",
           "line": "Squad is building and checking it and fixes whatever fails by itself; ✅ comes here when the PR is "
                   "ready.",
           "ready": "✅ Done — {refs} ready to merge"},
    "levantine": {"title": "⏳ لسّا عم نكمّل عليه",
                  "line": "Squad عم يبنيه ويفحصه وبيصلّح لحاله أي شي بيفشل؛ بس يصير الـPR جاهز بتوصلك ✅ هون.",
                  "ready": "✅ خلص — {refs} جاهز للدمج"},
    "msa": {"title": "⏳ ما زال العمل جاريًا",
            "line": "يبني Squad التعديل ويفحصه ويصلح بنفسه ما يفشل؛ تصلك ✅ هنا عندما يصبح طلب الدمج جاهزًا.",
            "ready": "✅ اكتمل — {refs} جاهز للدمج"},
}


def on(tenant_id: str = "") -> bool:
    try:
        from v2.orchestration import final_no_wait as _fnw  # noqa: PLC0415
        if not _fnw.on(tenant_id):
            return False
    except Exception as e:  # noqa: BLE001 — flag store down → env / default on
        _log.debug("final_ready.flag_read_failed", error=type(e).__name__)
    return True


def _t(lang: str, dialect: str = "") -> dict:
    if str(lang or "").lower().startswith("ar"):
        return _T["msa"] if dialect == "msa" else _T["levantine"]
    return _T["en"]


def working_message(prs: list, *, lang: str = "en", dialect: str = "", no_pr: Optional[list] = None) -> str:
    """PURE. The final while a PR is not ready yet: title, one line per PR, repos without a PR, ONE honest line."""
    from v2.orchestration import final_no_wait as _fnw  # noqa: PLC0415
    t = _t(lang, dialect)
    body = _fnw.early_message(prs, lang=lang, dialect=dialect, no_pr=no_pr, running=False).splitlines()
    return "\n".join([t["title"], *body[1:], t["line"]])


def ready_line(prs: list, lang: str = "en", dialect: str = "") -> str:
    """PURE. The one «✅ ready» line once every open PR is ready."""
    from v2 import owner_minimal as _om  # noqa: PLC0415
    sep = "، " if str(lang or "").lower().startswith("ar") else ", "
    return _t(lang, dialect)["ready"].format(refs=sep.join(_om.pr_ref(u) for u in prs if u))


def _pids(an: dict) -> dict:
    from v2.orchestration import success_gate as sg  # noqa: PLC0415
    return {str(p.get("url") or ""): str(p.get("project_id") or "")
            for p in (an.get(sg.GATE_KEY) or {}).get("prs") or [] if isinstance(p, dict)}


def claim_holds(an: dict) -> list:
    """PURE (+flag). What keeps the owner's «✅ ready to merge» claim back although the draft may flip
: a user-journey check that is still running — «journey still running» is information for
    the draft, never for telling the owner the PR is ready."""
    from v2.orchestration import pr_ready_gate as _prg  # noqa: PLC0415
    if not _prg.hard_holds_on():
        return []
    jr = (an or {}).get("journey")
    if isinstance(jr, dict) and jr.get("status") == "running" and _prg._fresh(jr.get("at")):
        return [_prg.JOURNEY_RUNNING]
    return []


async def readiness(an: dict, prs: list, *, fetch: Optional[Callable] = None) -> dict:
    """{open: [urls still open], held: [urls not ready], kinds: [hold kinds]} — merged / closed PRs drop out."""
    from v2.orchestration import pr_ready_gate as _prg  # noqa: PLC0415
    from v2.orchestration import success_gate as sg  # noqa: PLC0415
    fetch = fetch or sg.fetch_ci
    pids = _pids(an or {})
    extra = claim_holds(an or {})
    out: dict = {"open": [], "held": [], "kinds": []}
    for u in [u for u in prs or [] if u]:
        c = await fetch(u) or {}
        if c.get("merged") or str(c.get("pr_state") or "") == "closed":
            continue
        out["open"].append(u)
        d = _prg.decide(an or {}, pr_url=u, project_id=pids.get(u, ""))
        if not d.get("ready"):
            out["held"].append(u)
            out["kinds"] += [str((r or {}).get("kind") or "") for r in d.get("reasons") or [] if isinstance(r, dict)]
        elif extra:
            out["held"].append(u)
            out["kinds"] += extra
    out["kinds"] = list(dict.fromkeys(k for k in out["kinds"] if k))
    return out


async def hold_final(spec_id: str, prs: list, *, lang: str, dialect: str, no_pr: Optional[list] = None,
                     tenant_id: str = "", get_spec: Optional[Callable] = None,
                     fetch: Optional[Callable] = None) -> Optional[dict]:
    """At the final: None = every open PR is ready (send the ✅ final as before) / flag off; else {text, wait}."""
    try:
        if not prs or not on(tenant_id):
            return None
        if get_spec is None:
            from v2.spec import get_spec  # noqa: PLC0415
        from v2.orchestration import final_no_wait as _fnw  # noqa: PLC0415
        r = await readiness(_fnw._an(get_spec(spec_id) or {}), prs, fetch=fetch)
        if not r["held"]:
            return None
        _log.info("final_ready.final_held", spec_id=str(spec_id)[:16], held=len(r["held"]),
                  kinds=",".join(sorted(set(r["kinds"])))[:160])
        return {"text": working_message(prs, lang=lang, dialect=dialect, no_pr=no_pr),
                "wait": {"at": time.time(), "prs": list(prs)[:10], "lang": lang, "dialect": dialect}}
    except Exception as e:  # noqa: BLE001 — the final goes out as before
        _log.warning("final_ready.hold_final_failed", spec_id=str(spec_id)[:16], error=type(e).__name__)
        return None


def waiting(st: Optional[dict]) -> bool:
    """PURE. A «still finishing» final went out and its ✅ / verdict line has not."""
    rw = (st or {}).get(KEY)
    return isinstance(rw, dict) and not rw.get("done")


async def followup(spec_id: str, spec: dict, st: dict, now: float, *, pending: bool, send: Optional[Callable],
                   session: Optional[dict], get_spec: Callable, update_spec: Callable,
                   fetch: Optional[Callable] = None) -> str:
    """The ✅ line once every open PR is ready; the honest verdict line when nothing runs any more and a PR is still
    held (or after GIVE_UP_S); '' / 'pending' otherwise. → 'sent' | 'same' | 'pending' | ''. Never raises."""
    try:
        from v2.orchestration import final_no_wait as _fnw  # noqa: PLC0415
        from v2.orchestration import success_gate as sg  # noqa: PLC0415
        rw = dict(st.get(KEY) or {})
        an = _fnw._an(spec)
        g = an.get(sg.GATE_KEY) if isinstance(an.get(sg.GATE_KEY), dict) else {}
        r = await readiness(an, list(rw.get("prs") or st.get("prs") or []), fetch=fetch)
        busy = pending or str(g.get("status") or "") in (sg.AWAITING_CI, sg.AUTOFIX_RUNNING)
        if r["held"] and r["kinds"] and all(k in _fnw.WAIT_KINDS for k in r["kinds"]) and claim_holds(an):
            busy = True     # only a running journey holds the ✅ — wait for it, never a verdict
        if r["open"] and r["held"] and busy and now - float(rw.get("at") or now) < GIVE_UP_S:
            return "pending"
        lang, dialect = str(rw.get("lang") or st.get("lang") or "en"), str(rw.get("dialect") or "")
        line, end = "", "merged"
        if r["open"] and not r["held"]:
            line, end = ready_line(r["open"], lang, dialect), "ready"
        elif r["open"]:
            jr = an.get("journey") if isinstance(an.get("journey"), dict) else {}
            tried = bool(jr.get("self_repair")) or any(isinstance(b, dict) and b.get("tries")
                                                       for b in (st.get("builds") or {}).values())
            line, end = _fnw.followup_line(True, r["kinds"], r["held"], lang, dialect, verdict=True, tried=tried), "held"
        if line:   # sq-merge-safety: the ONE plain «the database needs a step» line (lane A), on its own line
            from v2 import owner_db_note as _odn  # noqa: PLC0415
            line = _odn.append(line, spec_id=spec_id, an=an, prs=list(rw.get("prs") or st.get("prs") or []),
                               lang=lang, dialect=dialect, update_spec=update_spec)
        from v2.orchestration import spec_status as _ss  # noqa: PLC0415 — sa-fixes2: one status, one verdict
        claim = _ss.READY if end == "ready" else (_ss.ATTENTION if end == "held" else "")
        ok_say, why = _ss.allow(an, claim, now=now, prs=list(rw.get("prs") or st.get("prs") or []),
                                kinds=r["kinds"] if end == "held" else None, tenant_id=str(spec.get("tenant_id") or ""))
        if line and not ok_say:
            _log.info("final_ready.verdict_suppressed", spec_id=str(spec_id)[:16], end=end, why=why)
            if why.startswith("checks_running") and now - float(rw.get("at") or now) < GIVE_UP_S:
                return "pending"      # the one verdict comes once the check it depends on has settled
            line = ""
        if line and not sg.is_quiet(g):
            from v2 import owner_minimal as _om  # noqa: PLC0415
            with _om.allow(_om.FINAL):
                sent = await sg._send(g if g.get("phone") else {**g, "phone": "-"}, line, send, spec=spec,
                                      where="final_ready")
            _ss.record(spec_id, claim, "final_ready", kinds=r["kinds"] if end == "held" else [],
                       update_spec=update_spec)
            # the PR's updates comment says «Result sent to the requester» only when it really was
            import asyncio  # noqa: PLC0415
            await asyncio.to_thread(_om.divert, get_spec(spec_id) or spec, line,
                                    "result" if sent else "result_unsent", get_spec=get_spec,
                                    update_spec=update_spec)
            if not sent:
                _log.warning("final_ready.verdict_not_delivered", spec_id=str(spec_id)[:16], end=end)
        cur = _fnw._state(_fnw._an(get_spec(spec_id)))
        cur[KEY] = {**rw, "done": end, "done_at": time.time()}
        cur.update(followup_at=time.time(), followup="sent" if line else "same", followup_text=line[:300])
        _fnw._save(spec_id, cur, update_spec)
        _log.info("final_ready.followup", spec_id=str(spec_id)[:16], end=end, held=len(r["held"]))
        return "sent" if line else "same"
    except Exception as e:  # noqa: BLE001
        _log.warning("final_ready.followup_failed", spec_id=str(spec_id)[:16], error=type(e).__name__)
        return ""


__all__ = ["KEY", "followup", "hold_final", "on", "readiness", "ready_line", "waiting", "working_message"]
