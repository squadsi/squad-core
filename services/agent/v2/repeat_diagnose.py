"""v2/repeat_diagnose.py — diagnose repeated symptom reports even in never-block mode
(intentfix F6, 2026-11-04).

Root cause (out/squad-rootcause-code-2026-11-04.md, C4): on
(default), memory_wiring.run_prior_attempts_step returned BEFORE the Phase-9 runtime
diagnoser (runtime_diag.wiring.run_for_repeat), and prior_attempts.decide only kept
force_repro for the customer's own symptom words. A series of 6+ unverified attempts on the
same topic was therefore never diagnosed: each spec theorized from code and nobody read the
deployed config / logs (the hard-coded max_tokens 2048).

Called from the never-block branch (one seam, before its return):

  decide(series, ...)  PURE — does a diagnosis run for this repeat, forced or not, and why:
                        * repeat-diagnose off -> no ("flag_off")
                        * runtime_diag mode off (the owner's repro toggle — tenant flag
                          runtime_diag written by or env off) -> no
                        * >= N consecutive unverified/failed attempts at the tail of the
                          series (N = SQ_REPEAT_STOP_AFTER, default 2)    -> FORCED
                        * the customer's own words report a symptom      -> silent run
                        * else                                            -> no
  run_silent(...)      the async step: on a run, the EXISTING runtime diagnoser runs silently
                       (no progress line, no card, never asks / blocks — its findings land on
                       the session and reach spec_gen via runtime_diag.wiring.block_for); on a
                       FORCED run the session is also marked scope=bug (source repeat_diagnose),
                       which opens the EXISTING static diagnosis pass
                       (spec_orchestrator._run_bug_diagnosis -> v2.agents.diagnosis: read-only
                       code tools incl. config files + v2.live_logs connected server logs), and a
                       REPEAT DIAGNOSIS record is stored so spec_gen is told — before any new
                       code — what failed and that it must read the runtime config/logs first.
  prompt_block(d)      PURE — the spec_gen block (from the session's discovery_* data).

Never raises; flag off = exact legacy behaviour (nothing runs, nothing is written).
"""
from __future__ import annotations

import dataclasses
from datetime import datetime, timezone
from typing import Any, Optional

from observability.logging import get_logger

_log = get_logger("squadcode.repeat_diagnose")

SESSION_KEY = "discovery_repeat_diagnosis"
SCOPE_BUG_CONF = 0.8
_OFF = ("0", "false", "no", "off")
_BAD = ("unverified", "failed")
_SKIP = ("not_counted", "running", "")


def enabled() -> bool:
    return True


def _after() -> int:
    try:
        from v2 import prior_attempts as _pa  # noqa: PLC0415
        return max(1, int(_pa.stop_after_unverified()))
    except Exception as e:  # noqa: BLE001
        _log.warning("repeat_diagnose.after_read_failed", error=type(e).__name__)
        return 2


def _get(o: Any, k: str, default: Any = None) -> Any:
    if isinstance(o, dict):
        return o.get(k, default)
    return getattr(o, k, default)


def consecutive_failed(series: Any) -> int:
    """PURE. Unverified/failed attempts at the TAIL of the series (oldest -> newest), skipping
    attempts with no outcome yet (running / not counted); a verified attempt ends the run.
    Without per-attempt outcomes, falls back to the series' unverified + failed counts."""
    atts = _get(series, "attempts") or []
    if not atts:
        return int(_get(series, "unverified", 0) or 0) + int(_get(series, "failed", 0) or 0)
    n = 0
    for a in reversed(list(atts)):
        o = str(_get(a, "outcome", "") or "")
        if o in _BAD:
            n += 1
        elif o in _SKIP:
            continue
        else:
            break
    return n


def _mode(tenant_flag: str, env_mode: Optional[str]) -> str:
    """runtime_diag.engine.mode semantics with injected inputs (PURE)."""
    v = env_mode if env_mode is not None else "on"
    v = str(v).strip().lower()
    if v == "off":
        return "off"
    t = str(tenant_flag or "").strip().lower()
    if t in ("on", "off"):
        return t
    return v if v in ("on", "shadow") else "shadow"


def decide(series: Any, *, tenant_flag: str = "", env_mode: Optional[str] = None,
           flag_on: Optional[bool] = None, after: Optional[int] = None) -> dict:
    """PURE replay entrypoint. series = a prior_attempts.RepeatResult, its dict form
    (RepeatResult.to_dict() / the session's compact 'prior_attempts' record) or
    {'attempts': [{'outcome': ...}, ...]} (oldest first). tenant_flag = the tenant's runtime_diag
    flag ('on' | 'off' | '' unset); env_mode = runtime-diag (None -> read env);
    flag_on = repeat-diagnose (None -> env); after = N (None -> SQ_REPEAT_STOP_AFTER).
    Returns {run, forced, reason, consecutive, after, mode}."""
    on = True if flag_on is None else bool(flag_on)
    n_after = int(after) if after else _after()
    mode = _mode(tenant_flag, env_mode)
    out = {"run": False, "forced": False, "reason": "", "consecutive": 0, "after": n_after, "mode": mode}
    if not on:
        out["reason"] = "flag_off"
        return out
    if series is None or not (int(_get(series, "counted", 0) or 0) or _get(series, "attempts")):
        out["reason"] = "no_series"
        return out
    n = consecutive_failed(series)
    out["consecutive"] = n
    if mode == "off":
        # The owner's «إعادة إنتاج المشكلة» toggle (or runtime-diag off) switches off the SANDBOX
        # reproduction only. After N failed attempts the static diagnosis (deployed config + code +
        # connected logs, before any new code) still runs — it never opens a sandbox.
        off = "owner_toggle_off" if str(tenant_flag or "").strip().lower() == "off" else "env_off"
        if n >= n_after:
            out.update(forced=True, reason=f"consecutive_failed:{n};sandbox_{off}")
        else:
            out["reason"] = off
        return out
    if n >= n_after:
        out.update(run=True, forced=True, reason=f"consecutive_failed:{n}")
    elif _get(series, "symptoms"):
        out.update(run=True, reason="symptoms")
    else:
        out["reason"] = "no_trigger"
    return out


def _tenant_flag(tenant_id: str) -> str:
    try:
        from v2.runtime_diag import engine  # noqa: PLC0415
        return engine.tenant_flag(tenant_id) if tenant_id else ""
    except Exception as e:  # noqa: BLE001
        _log.warning("repeat_diagnose.tenant_flag_failed", error=type(e).__name__)
        return ""


def _record(r: Any, dec: dict) -> dict:
    atts = []
    for a in list(_get(r, "attempts") or [])[-6:]:
        atts.append({"ref": str(_get(a, "ref", "") or "")[:20], "outcome": str(_get(a, "outcome", "") or ""),
                     "intent": str(_get(a, "intent", "") or "")[:260],
                     "blockers": [str(b)[:80] for b in (_get(a, "blockers") or [])[:3]]})
    return {"reason": dec["reason"], "forced": dec["forced"], "consecutive": dec["consecutive"],
            "ordinal": int(_get(r, "ordinal", 0) or 0), "attempts": atts,
            "at": datetime.now(timezone.utc).isoformat()}


class _SilentOrch:
    """The orchestrator with outbound messages muted (never-block: no progress line, no card)."""

    def __init__(self, orch: Any):
        self._orch = orch

    def __getattr__(self, name: str) -> Any:
        return getattr(self._orch, name)

    async def wa_send(self, *_a: Any, **_k: Any) -> None:
        return None


async def run_silent(orch: Any, *, sid: str, session: dict, text: str, r: Any, phone: str, channel: str,
                     chat_id: str, tenant_id: str, lang: str, session_manager: Any) -> Optional[dict]:
    """The never-block diagnosis step. Returns the decision (None when the flag is off or on
    error). Never raises, never sends a message, never stops the request."""
    try:
        dec = decide(r, tenant_flag=_tenant_flag(tenant_id))
        _log.info("repeat_diagnose.decision", sid=(sid or "")[:12], tenant=(tenant_id or "")[:16], **dec)
        from v2 import memory_health as _mh  # noqa: PLC0415
        _mh.record("repeat", "diagnose_decision", tenant_id=tenant_id, session_id=sid, n=dec["consecutive"],
                   detail={"run": dec["run"], "forced": dec["forced"], "reason": dec["reason"], "mode": dec["mode"]})
        if not (dec["run"] or dec["forced"]):
            return dec
        if dec["forced"]:
            patch = {SESSION_KEY: _record(r, dec)}
            sd = session.get("data") or {}
            if str(sd.get("discovery_scope_class") or "") != "bug":
                patch.update({"discovery_scope_class": "bug", "discovery_scope_confidence": SCOPE_BUG_CONF,
                              "discovery_scope_source": "repeat_diagnose"})
            session_manager.update(sid, data=patch)
            session["data"] = {**(session.get("data") or {}), **patch}
        if not dec["run"]:
            return dec          # forced static diagnosis only (sandbox toggled off)
        rr = r
        if dec["forced"] and not _get(r, "force_repro") and dataclasses.is_dataclass(r):
            rr = dataclasses.replace(r, force_repro=True)
        from v2.runtime_diag import wiring as _rdw  # noqa: PLC0415
        rd = await _rdw.run_for_repeat(_SilentOrch(orch), sid=sid, session=session, text=text, r=rr, phone=phone,
                                       channel=channel, chat_id=chat_id, tenant_id=tenant_id, lang=lang,
                                       session_manager=session_manager)
        dec["runtime_diag"] = (rd or {}).get("decision") or ""
        _mh.record("repeat", "diagnose_silent", tenant_id=tenant_id, session_id=sid, n=dec["consecutive"],
                   detail={"forced": dec["forced"], "runtime_diag": dec["runtime_diag"]})
        return dec
    except Exception as e:  # noqa: BLE001
        _log.warning("repeat_diagnose.failed", sid=(sid or "")[:12], error=f"{type(e).__name__}: {str(e)[:160]}")
        return None


def _rc_line(rc: Any) -> str:
    if not isinstance(rc, dict):
        return ""
    loc = ":".join(x for x in (str(rc.get("file") or ""), str(rc.get("line") or "")) if x and x != "0")
    return " — ".join(x for x in (loc, str(rc.get("divergence") or "")[:400]) if x)


def prompt_block(discovery: Optional[dict]) -> str:
    """PURE. The REPEAT DIAGNOSIS block for spec_gen ('' unless a forced diagnosis is recorded
    on the session data and the flag is on)."""
    if not isinstance(discovery, dict):
        return ""
    rec = discovery.get(SESSION_KEY)
    if not isinstance(rec, dict) or not rec.get("forced"):
        return ""
    lines = [f"REPEAT DIAGNOSIS — {rec.get('consecutive')} consecutive earlier attempts on this SAME topic did "
             "not fix it (unverified / failed). A diagnosis step ran BEFORE this spec. Earlier theories that "
             "did NOT work:"]
    for a in rec.get("attempts") or []:
        why = ("; ".join(a.get("blockers") or []))[:160]
        lines.append(f"- {a.get('ref')} ({a.get('outcome')}): {a.get('intent') or '?'}" + (f" [{why}]" if why else ""))
    found = []
    rc = _rc_line(discovery.get("discovery_root_cause"))
    if rc:
        found.append("static diagnosis root cause: " + rc)
    concl = discovery.get("discovery_diagnosis_conclusion")
    if isinstance(concl, dict) and concl.get("cause_kind"):
        found.append(f"static diagnosis: no code defect found (cause: {concl.get('cause_kind')})")
    rd = discovery.get("discovery_runtime_diagnosis")
    if isinstance(rd, dict) and rd.get("outcome"):
        found.append(f"runtime reproduction: {rd.get('outcome')}" + (" (uncertain)" if rd.get("uncertain") else ""))
    ll = discovery.get("discovery_live_log_signals")
    if isinstance(ll, list) and ll:
        n = sum(len((e or {}).get("signals") or []) for e in ll if isinstance(e, dict))
        found.append(f"live server-log signals: {n} (see the live server-log block)")
    lines.append("Diagnosis findings: " + ("; ".join(found) if found else
                                           "none conclusive (no reproduction, no localized cause)."))
    lines.append("RULES: do NOT propose another theory-only fix. The FIRST todo must read the deployed runtime "
                 "configuration and logs of the component involved (limits such as max tokens / timeouts / "
                 "sizes, env and config values, feature flags, the route actually served) and quote the "
                 "exact value it found; base the change on that evidence. If the evidence shows no code "
                 "defect, say so instead of changing code.")
    return "\n".join(lines)


__all__ = ["SESSION_KEY", "enabled", "consecutive_failed", "decide", "run_silent", "prompt_block"]
