"""v2/orchestration/final_ci_gate.py — the requester's final waits for the repo's OWN CI, and only for it
.

Owner, 2026-11-23 15:06 UTC: «المفروض متل من قبل اذا انفتح ال pr وفي ci ينفحص اذا لا بيعطي نجاح».
final-no-wait (d663a076) sent «✅ خلص» the moment the PRs opened and the verdict of every later check (CI, Squad's own
build, the user-journey walk) came as follow-up lines — the owner merged within minutes of the ✅, before CI ran.

final-ci-gate (default on; env > feature_flags row (per tenant) > default; needs final-no-wait; "off" = the
no-wait final as before):
  * when the PRs are open, every PR is classified (classify_sync) the way the success gate has decided «has CI» since
    fix #8a: checks / statuses already on the PR head (Squad's own squadcode/* contexts never count) → CI; none yet →
    the repo's GitHub Actions workflows on the PR's BASE branch (agent.ci.ci_presence): one that runs for this PR
    (or another CI system) → CI; workflows that never run on this base, or no workflows at all → no CI;
  * no PR has CI → the short «✅ خلص» + one line per PR goes out at once (no «checks are running» line);
  * some PR has CI → the final is armed (analysis.final_nowait.ci_wait) and tick() sends it when every CI PR has a
    verdict: green → «✅ خلص»; red → the existing CI-red repair (success_gate → ci_red_autofix) runs first, the final
    waits for it, then ONE honest line; still running at the cap (WAIT_S = 45 min, for all repos
    together) → one honest line. A PR whose checks never appear within the gate's no-CI grace counts as having no
    CI. tick() runs at the end of finalize, on every check_run webhook and in the 2-minute sweep;
  * Squad's own build proof and the user-journey walk never gate or delay the final; they keep running in the
    background and write to the PR. The ONLY later chat line is when one of them found a real bug in the code and
    Squad fixed it on the PR (a journey code repair that landed).
Every repo is listed, the owner's language, no internals, no chores, the request's own thread. Never raises.
"""
from __future__ import annotations

import asyncio
import time
from typing import Callable, Optional

from observability.logging import get_logger

_log = get_logger("squadcode.final_ci_gate")

WAIT_S = 2700   # the cap on the whole CI wait (all repos together)
_OFF = ("0", "off", "false", "no")
CI, NONE, UNKNOWN = "ci", "none", "unknown"
# per-PR outcomes
GREEN, OK, RED, WAIT, TIMEOUT = "green", "ok", "red", "wait", "timeout"
_CLASSIFY_TIMEOUT_S = 45.0


def on(tenant_id: str = "") -> bool:
    try:
        from v2.orchestration import final_no_wait as _fnw  # noqa: PLC0415
        if not _fnw.on(tenant_id):
            return False
    except Exception as e:  # noqa: BLE001 — flag store down → env / default on
        _log.debug("final_ci_gate.flag_read_failed", error=type(e).__name__)
    return True


def wait_s() -> int:
    """The cap on the whole CI wait (all repos together)."""
    return WAIT_S


def grace_s() -> int:
    from v2.orchestration import success_gate as sg  # noqa: PLC0415
    return sg.no_ci_grace_s()


# ── «does this PR have CI?» ───────────────────────────────────────────────
def classify_sync(pr_url: str, *, token_for: Optional[Callable] = None, http_get: Optional[Callable] = None) -> dict:
    """{mode: ci|none|unknown, state, presence}. ci = checks already on the head, or a workflow that runs for this PR's
    base; none = the repo's CI never runs on this base / the repo has no CI; unknown = GitHub unreadable."""
    from agent.ci import ci_presence as _cip  # noqa: PLC0415
    from v2.orchestration import success_gate as sg  # noqa: PLC0415
    out = {"mode": UNKNOWN, "state": "", "presence": ""}
    parsed = sg.parse_pr(pr_url)
    if not parsed:
        return {**out, "mode": NONE}
    repo, num = parsed
    try:
        if token_for is None:
            from v2.epics.merge_watch import _token_for as token_for  # noqa: PLC0415
        if http_get is None:
            import httpx  # noqa: PLC0415

            def http_get(url, headers):
                return httpx.get(url, headers=headers, timeout=15).json()
        tok = token_for(repo) or ""
        if not tok:
            return out
        hdr = {"Accept": "application/vnd.github+json", "Authorization": "token " + tok}
        api = "https://api.github.com/repos/" + repo
        pr = http_get(f"{api}/pulls/{num}", hdr) or {}
        sha = str((pr.get("head") or {}).get("sha") or "")
        base = str((pr.get("base") or {}).get("ref") or "")
        if not sha:
            return out
        runs = (http_get(f"{api}/commits/{sha}/check-runs?per_page=100", hdr) or {}).get("check_runs") or []
        sts = (http_get(f"{api}/commits/{sha}/status", hdr) or {}).get("statuses") or []
        c = sg.classify_ci(runs, sts)
        out["state"] = c["state"]
        if c["state"] != "none":
            return {**out, "mode": CI}
        pres = _cip.fetch_for_pr(repo, base, hdr, http_get, head=str((pr.get("head") or {}).get("ref") or ""))
        state = str((pres or {}).get("state") or "")
        out["presence"] = state
        if state in (_cip.RUNS, _cip.OTHER):
            return {**out, "mode": CI}
        if state in (_cip.NOT_ON_BASE, _cip.NONE):
            return {**out, "mode": NONE}
        return out
    except Exception as e:  # noqa: BLE001 — unreadable: the tick decides with the short grace
        _log.warning("final_ci_gate.classify_failed", repo=repo, error=type(e).__name__)
        return out


async def classify(prs: list, *, fn: Optional[Callable] = None) -> dict:
    """url → classify_sync() for every PR (bounded; a PR that times out is unknown)."""
    out: dict = {}
    for u in prs or []:
        try:
            out[u] = await asyncio.wait_for(asyncio.to_thread(fn or classify_sync, u), _CLASSIFY_TIMEOUT_S)
        except Exception as e:  # noqa: BLE001
            _log.warning("final_ci_gate.classify_timeout", pr=str(u)[-40:], error=type(e).__name__)
            out[u] = {"mode": UNKNOWN, "state": "", "presence": ""}
    return out


def any_ci(info: dict) -> bool:
    """PURE. Some PR has (or may have) CI to wait for."""
    return any(str((v or {}).get("mode")) in (CI, UNKNOWN) for v in (info or {}).values())


# ── PURE: one PR's outcome on a tick ─────────────────────────────────────
def judge(mode: str, c: Optional[dict], *, gate_status: str, now: float, started_at: float, deadline: float,
          grace: float) -> str:
    """mode none → ok. CI green → green; red → wait while the gate still has to see it / its repair runs, else red;
    pending → wait (timeout at the cap); no checks at all → wait for the grace, then ok (no CI ran on this PR);
    merged / closed before the end → ok (never called green). unknown = waits at most the grace."""
    from v2.orchestration import success_gate as sg  # noqa: PLC0415
    if mode == NONE:
        return OK
    c = c or {}
    st = str(c.get("state") or "pending")
    done = bool(c.get("merged")) or str(c.get("pr_state") or "") == "closed"
    cap = deadline if mode == CI else min(deadline, started_at + grace)
    if st == "green":
        return GREEN
    if st == "red":
        if gate_status in (sg.AWAITING_CI, sg.AUTOFIX_RUNNING) and now < deadline and not done:
            return WAIT
        return RED
    if done:
        return OK
    if st == "none":
        return WAIT if now < min(cap, started_at + grace) else OK
    return WAIT if now < cap else (TIMEOUT if mode == CI else OK)


# ── the owner lines (fixed per-dialect templates; other languages → English, rendered once) ─────
_T = {
    "en": {"red": "The CI check fails{tried} ({refs})",
           "timeout": "⏳ The CI is still running after {mins} min ({refs}) — its result goes on the PR",
           "fixed": "🔧 Update: Squad's check found a bug in the code and fixed it on the PR ({refs})"},
    "levantine": {"red": "فحص الـCI فاشل{tried} ({refs})",
                  "timeout": "⏳ الـCI لسا شغّال بعد {mins} دقيقة ({refs}) — النتيجة بتنزل عالـPR",
                  "fixed": "🔧 تحديث: فحص Squad لقى غلط بالكود وصلّحه عالـPR ({refs})"},
    "msa": {"red": "فحص CI يفشل{tried} ({refs})",
            "timeout": "⏳ ما زال فحص CI جاريًا بعد {mins} دقيقة ({refs}) — تُنشر النتيجة في طلب الدمج",
            "fixed": "🔧 تحديث: وجد فحص Squad خطأً في الشيفرة وأصلحه في طلب الدمج ({refs})"},
}


def _t(lang: str, dialect: str = "") -> dict:
    if str(lang or "").lower().startswith("ar"):
        return _T["msa"] if dialect == "msa" else _T["levantine"]
    return _T["en"]


def _short(u: str) -> str:
    from v2 import owner_minimal as _om  # noqa: PLC0415
    return _om.pr_ref(u)


def _refs(urls: list, lang: str) -> str:
    sep = "، " if str(lang or "").lower().startswith("ar") else ", "
    return sep.join(_short(u) for u in urls if u)


def final_text(prs: list, outcome: dict, *, lang: str = "en", dialect: str = "", no_pr: Optional[list] = None,
               tried: bool = False, wait_min: int = 45) -> str:
    """PURE. «✅ خلص» (every CI PR green / no CI) or the review title, one line per PR, the repos without a PR, then
    at most one honest line per state (CI red after Squad's repair, CI still running at the cap). Never a task."""
    from v2 import owner_minimal as _om  # noqa: PLC0415
    from v2.orchestration import final_no_wait as _fnw  # noqa: PLC0415
    red = [u for u in prs if outcome.get(u) == RED]
    slow = [u for u in prs if outcome.get(u) == TIMEOUT]
    body = _fnw.early_message(prs, lang=lang, dialect=dialect, no_pr=no_pr, running=False)
    if not red and not slow:
        return body
    t = _t(lang, dialect)
    lines = [_om._table(lang, dialect)["review"]] + body.splitlines()[1:]
    if red:
        ar = str(lang or "").lower().startswith("ar")
        tr = _fnw._FU["en"] if not ar else (_fnw._FU["msa"] if dialect == "msa" else _fnw._FU["levantine"])
        lines.append(t["red"].format(tried=tr["tried"] if tried else "", refs=_refs(red, lang)))
    if slow:
        lines.append(t["timeout"].format(mins=wait_min, refs=_refs(slow, lang)))
    return "\n".join(lines)


def fixed_line(prs: list, lang: str = "en", dialect: str = "") -> str:
    return _t(lang, dialect)["fixed"].format(refs=_refs(prs, lang))


# ── arm / tick ───────────────────────────────────────────────────────────
def arm(spec_id: str, info: dict, *, prs: list, lang: str, dialect: str, no_pr: Optional[list],
        session: Optional[dict], phone: str = "", channel: str = "", chat_id: str = "",
        get_spec: Callable, update_spec: Callable) -> dict:
    """Store the CI wait on the spec (this run). Returns the stored ci_wait record."""
    from v2.orchestration import final_no_wait as _fnw  # noqa: PLC0415
    now = time.time()
    spec = get_spec(spec_id) or {}
    st = _fnw.fresh_state(_fnw._an(spec), spec)
    s = session or {}
    cw = {"started_at": now, "deadline": now + wait_s(),
          "prs": {u: dict(info.get(u) or {"mode": UNKNOWN}) for u in prs}, "order": list(prs)[:10],
          "lang": lang, "dialect": dialect, "no_pr": list(no_pr or [])[:10],
          "phone": str(phone or s.get("phone") or ""), "channel": str(channel or s.get("channel") or ""),
          "chat_id": str(chat_id or s.get("chat_id") or "")}
    st["ci_wait"] = cw
    _fnw._save(spec_id, st, update_spec)
    _log.info("final_ci_gate.armed", spec_id=spec_id[:16],
              prs=",".join(f"{_short(u)}={(info.get(u) or {}).get('mode')}" for u in prs)[:300])
    return cw


def waiting(st: Optional[dict]) -> bool:
    """PURE. The final is armed on CI and not sent yet."""
    return bool(isinstance((st or {}).get("ci_wait"), dict) and not (st or {}).get("final_at"))


async def _outcomes(cw: dict, gate_status: str, now: float, fetch: Callable) -> dict:
    deadline = float(cw.get("deadline") or 0)
    out: dict = {}
    for u in [u for u in (cw.get("order") or list((cw.get("prs") or {}).keys())) if u]:
        mode = str(((cw.get("prs") or {}).get(u) or {}).get("mode") or UNKNOWN)
        c = None if mode == NONE else await fetch(u)
        out[u] = judge(mode, c, gate_status=gate_status, now=now, started_at=float(cw.get("started_at") or now),
                       deadline=deadline, grace=grace_s())
    return out


async def tick(spec_id: str, *, fetch: Optional[Callable] = None, send: Optional[Callable] = None,
               get_spec: Optional[Callable] = None, update_spec: Optional[Callable] = None,
               claim: Optional[Callable] = None, now: Optional[float] = None) -> str:
    """Send the armed final once every CI PR has its verdict (or the cap is reached).
    → 'sent' | 'pending' | ''. Never raises."""
    try:
        if get_spec is None:
            from v2.spec import get_spec  # noqa: PLC0415
        if update_spec is None:
            from v2.spec import update_spec  # noqa: PLC0415
        from v2.orchestration import final_no_wait as _fnw  # noqa: PLC0415
        from v2.orchestration import success_gate as sg  # noqa: PLC0415
        spec = get_spec(spec_id) or {}
        an = _fnw._an(spec)
        st = _fnw._state(an)
        if not waiting(st) or not on(str(spec.get("tenant_id") or "")) \
                or str(st.get("run") or "") != _fnw.run_key(spec):
            return ""
        cw = st["ci_wait"]
        now = time.time() if now is None else now
        deadline = float(cw.get("deadline") or 0)
        if not st.get("finalize_done_at") and now < deadline + 900:
            return "pending"       # finalize may still push onto the PR; a crashed finalize never blocks forever
        g = an.get(sg.GATE_KEY) if isinstance(an.get(sg.GATE_KEY), dict) else {}
        outcome = await _outcomes(cw, str(g.get("status") or ""), now, fetch or sg.fetch_ci)
        if any(v == WAIT for v in outcome.values()):
            return "pending"
        if claim is None:
            from utils.once import claim_once as claim  # noqa: PLC0415
        ckey = f"final_ci_gate:{spec_id}:{_fnw.run_key(spec)}"
        if not claim(ckey, 900):
            return ""
        from v2.orchestration import ci_red_autofix as _crf  # noqa: PLC0415
        prs = list(outcome.keys())
        lang, dialect = str(cw.get("lang") or "en"), str(cw.get("dialect") or "")
        text = final_text(prs, outcome, lang=lang, dialect=dialect, no_pr=list(cw.get("no_pr") or []),
                          tried=any(_crf.attempts_of(an, u) > 0 for u in prs if outcome[u] == RED),
                          wait_min=max(1, int(round((deadline - float(cw.get("started_at") or 0)) / 60))))
        rw = None
        if not any(v in (RED, TIMEOUT) for v in outcome.values()):   # ✅ only when ready
            from v2.orchestration import final_ready as _fr  # noqa: PLC0415
            rw = await _fr.hold_final(spec_id, prs, lang=lang, dialect=dialect, no_pr=list(cw.get("no_pr") or []),
                                      tenant_id=str(spec.get("tenant_id") or ""), get_spec=get_spec, fetch=fetch)
            text = rw["text"] if rw else text
        from v2 import owner_db_note as _odn  # noqa: PLC0415 — sq-merge-safety: the database line (lane A), once
        text = _odn.append(text, spec_id=spec_id, an=an, prs=prs, lang=lang, dialect=dialect, update_spec=update_spec)
        rec = dict(g) if g.get("phone") else {"phone": cw.get("phone") or "-", "channel": cw.get("channel"),
                                              "chat_id": cw.get("chat_id")}
        from v2 import owner_minimal as _om  # noqa: PLC0415
        try:
            with _om.allow(_om.FINAL):
                await sg._send(rec, text, send, spec=spec, where="final_ci_gate")
        except Exception:
            try:
                from utils.once import release  # noqa: PLC0415
                release(ckey)
            except Exception as e2:  # noqa: BLE001
                _log.debug("final_ci_gate.release_failed", error=type(e2).__name__)
            raise
        cur = _fnw._state(_fnw._an(get_spec(spec_id)))
        cur.update(final_at=time.time(), prs=prs[:10], lang=lang, text=text[:600],
                   held_at_send=bool(cw.get("no_pr")) or bool(rw) or any(v in (RED, TIMEOUT) for v in outcome.values()),
                   **({"ready_wait": rw["wait"]} if rw else {}),
                   ci_outcome={_short(u): v for u, v in outcome.items()})
        _fnw._save(spec_id, cur, update_spec)
        _log.info("final_ci_gate.final_sent", spec_id=spec_id[:16],
                  waited_s=round(now - float(cw.get("started_at") or now), 1),
                  outcome=",".join(f"{_short(u)}={v}" for u, v in outcome.items())[:300])
        return "sent"
    except Exception as e:  # noqa: BLE001
        _log.warning("final_ci_gate.tick_failed", spec_id=str(spec_id)[:16], error=type(e).__name__)
        return ""


# ── the only later line: Squad found a real code bug and fixed it ────────
def code_fix_prs(an: Optional[dict], prs: list) -> list:
    """PURE. The PRs a journey code repair landed on ([] = no real code bug was fixed)."""
    jr = (an or {}).get("journey") if isinstance((an or {}).get("journey"), dict) else {}
    sr = jr.get("self_repair") if isinstance(jr.get("self_repair"), dict) else {}
    hits = [a for a in sr.get("actions") or [] if isinstance(a, dict) and a.get("kind") == "code_repair"
            and a.get("ok") and a.get("sha")]
    if not hits:
        return []
    named = [str(a.get("pr") or "") for a in hits if a.get("pr")]
    return [u for u in prs if u in named] or list(prs)


__all__ = ["WAIT_S", "any_ci", "arm", "classify", "classify_sync", "code_fix_prs", "final_text",
           "fixed_line", "judge", "on", "tick", "wait_s", "waiting"]
