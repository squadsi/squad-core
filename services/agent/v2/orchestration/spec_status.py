"""v2/orchestration/spec_status.py — ONE status object per request that every owner-facing verdict is read from
(sa-fixes2, Alex 2026-12-14 «اي» on NEW-MODE-SCORECARD.md §5.2).

What the owner saw (spec_135a91a1, acmev1#174 + v2#48): the success gate's CI-green line «✅ خلص — الفحوصات نجحت»
went out at 10:49 while the user-journey check was still running; the journey ended red at 10:52 (a checker artifact)
and the final-ready follow-up said «⚠️ تحديث: فحص رحلة المستخدم لسا فاشل» — two senders, two verdicts, four minutes
apart. spec_776e0e64: «⚠️ … لسا فاشل» in the chat and «❌ متوقف» on two PRs the team had already merged.

The status object (snapshot) is derived from the spec analysis — the SAME sources the PR header uses
(pr_ready_gate.decide through final_no_wait.real_hold, result_settle.pending, final_ready.claim_holds):
    phase    running   — a check the verdict depends on is still running (journey / CI / Squad's build)
             attention — nothing runs and a real hold remains (kinds)
             ready     — nothing runs and nothing holds
    said     the verdict the owner was already told (ledger analysis.spec_status, or the ✅ final itself)
allow(an, claim) is asked by every chat sender before a ✅ / ⚠️ verdict line:
    ✅ only when nothing the verdict depends on still runs (never while the journey runs — the ✅ waits for it, so a
       journey ⚠️ can no longer follow a ✅) and ✅ was not said yet; whether a PR is held stays each sender's own
       pr_ready_gate rule (the same source the PR header reads);
    ⚠️ never twice for the same reasons. A REAL failure found after a ✅ (CI turning red later) is still told —
       checker artifacts no longer fail a journey at all (self_repair.probe_error).
record() writes the ledger after a verdict went out. The PR header of a merged PR is rendered again at the merge
(pr_body_v2.rerender_closed) from the same state → «✅ دُمج», never «❌ متوقف».
(default on; "off" = every sender as before). Never raises.
"""
from __future__ import annotations

import time
from typing import Any, Callable, Optional

from observability.logging import get_logger

_log = get_logger("squadcode.spec_status")

KEY = "spec_status"
READY, ATTENTION, RUNNING, MERGED = "ready", "attention", "running", "merged"
_OFF = ("0", "off", "false", "no")


def on(tenant_id: str = "") -> bool:
    return "on" not in _OFF


def _prs(an: dict) -> list:
    from v2.orchestration import success_gate as sg  # noqa: PLC0415
    return [str(p.get("url")) for p in ((an or {}).get(sg.GATE_KEY) or {}).get("prs") or []
            if isinstance(p, dict) and p.get("url")]


def said(an: Optional[dict]) -> tuple:
    """PURE. (verdict already told the owner, its kinds): the ledger, else the ✅ final itself (a final that went out
    as «✅» without a «still finishing» / CI wait)."""
    led = (an or {}).get(KEY) if isinstance((an or {}).get(KEY), dict) else {}
    if led.get("said"):
        return str(led["said"]), list(led.get("kinds") or [])
    st = (an or {}).get("final_nowait") if isinstance((an or {}).get("final_nowait"), dict) else {}
    if st.get("final_at") and not st.get("held_at_send") and not isinstance(st.get("ready_wait"), dict) \
            and not isinstance(st.get("ci_wait"), dict):
        return READY, []
    return "", []


def snapshot(an: Optional[dict], *, now: Optional[float] = None, prs: Optional[list] = None) -> dict:
    """The one status object of a request, from its analysis as it stands now."""
    an = an or {}
    out: dict = {"phase": READY, "kinds": [], "pending": [], "said": "", "said_kinds": []}
    try:
        from v2.orchestration import final_no_wait as _fnw  # noqa: PLC0415
        from v2.orchestration import final_ready as _fr  # noqa: PLC0415
        from v2.orchestration import result_settle as _rs  # noqa: PLC0415
        pend = list(_rs.pending(an, now=now))
        if _fr.claim_holds(an) and "journey" not in pend:
            pend.append("journey")
        urls = list(prs) if prs is not None else _prs(an)
        held, kinds = _fnw.real_hold(an, urls)
        out["pending"], out["kinds"] = pend, list(kinds)
        out["phase"] = RUNNING if pend else (ATTENTION if held else READY)
        out["said"], out["said_kinds"] = said(an)
    except Exception as e:  # noqa: BLE001
        _log.warning("spec_status.snapshot_failed", error=type(e).__name__)
        out["phase"] = ""
    return out


def allow(an: Optional[dict], claim: str, *, now: Optional[float] = None, prs: Optional[list] = None,
          kinds: Optional[list] = None, tenant_id: str = "") -> tuple:
    """(may this verdict line go out now, why not). claim = READY («✅ …») | ATTENTION («⚠️ …»)."""
    try:
        if not claim or not on(tenant_id):
            return True, ""
        s = snapshot(an, now=now, prs=prs)
        if not s["phase"]:
            return True, ""          # status unreadable → the sender decides as before
        if claim == READY:
            if s["pending"]:
                return False, "checks_running:" + ",".join(s["pending"])
            if s["said"] == READY:
                return False, "already_said"
            return True, ""
        ks = [str(k) for k in (kinds if kinds is not None else s["kinds"]) if k]
        if s["said"] == ATTENTION and sorted(s["said_kinds"]) == sorted(ks):
            return False, "already_said"
        return True, ""
    except Exception as e:  # noqa: BLE001
        _log.warning("spec_status.allow_failed", error=type(e).__name__)
        return True, ""


def record(spec_id: str, claim: str, where: str, *, kinds: Optional[list] = None,
           update_spec: Optional[Callable] = None, an: Optional[dict] = None, base: Optional[dict] = None) -> None:
    """The ledger: what the owner was told, when and by which sender (base = the sender's own last write, repeated
    with the ledger added so a caller reading "the last write" still sees its own state). Never raises."""
    try:
        if not spec_id or not claim or not on():
            return
        led = {"said": claim, "kinds": [str(k) for k in kinds or [] if k][:8], "at": time.time(), "where": where}
        if update_spec is None:
            from v2.spec import update_spec  # noqa: PLC0415
        payload = dict(base or {})
        payload["analysis"] = {**dict(payload.get("analysis") or {}), KEY: led}
        update_spec(spec_id, **payload)
        if isinstance(an, dict):
            an[KEY] = led
        _log.info("spec_status.said", spec_id=str(spec_id)[:16], verdict=claim, where=where,
                  kinds=",".join(led["kinds"])[:120])
    except Exception as e:  # noqa: BLE001
        _log.warning("spec_status.record_failed", error=type(e).__name__)


async def gate_say(rec: dict, msg: str, send: Any, spec: dict, an: dict, kw: dict, now: float, prs: list,
                   update_spec: Callable, verdict: Optional[dict] = None) -> bool:
    """success_gate.resolve_spec's ✅ / ⚠️ line through the one status: sent only when allow() agrees (never a ✅ while
    the journey runs), then written to the ledger with the gate's own write. True = sent. Never raises."""
    from v2.orchestration import success_gate as sg  # noqa: PLC0415
    claim = claim_of(msg)
    kinds = [str(r).split(":", 1)[-1] for r in (verdict or {}).get("reasons") or [] if r] if verdict else None
    ok, why = allow({**(an or {}), sg.GATE_KEY: rec}, claim, now=now, kinds=kinds,
                    prs=[str(p.get("url")) for p in prs or [] if isinstance(p, dict) and p.get("url")],
                    tenant_id=str((spec or {}).get("tenant_id") or ""))
    if not ok:
        _log.info("spec_status.gate_line_held", spec_id=str((spec or {}).get("id") or "")[:16], why=why)
        return False
    sid = str((spec or {}).get("id") or "")
    if claim and sid and send is not sg._quiet_send:
        # two resolves of the same verdict in the same second (the 2-min sweep + the deferred build's end) sent the
        # «✅ Done» line twice (second live PR, 2026-12-21): the same verdict goes out once per request
        try:
            from utils.once import claim_once  # noqa: PLC0415
            if not claim_once(f"gate_say:{sid}:{claim}", 600):
                _log.info("spec_status.gate_line_dup", spec_id=sid[:16], claim=claim)
                return False
        except Exception as e:  # noqa: BLE001 — the ledger (allow) still dedupes sequential sends
            _log.debug("spec_status.gate_claim_failed", error=type(e).__name__)
    sent = await sg._send(rec, msg, send, spec=spec)
    if send is not sg._quiet_send:
        record(sid, claim, "success_gate", kinds=kinds, update_spec=update_spec, an=an, base=kw)
    if sent and sid:   # the PR's updates comment: «Result sent to the requester» — only now that it was
        try:
            import asyncio  # noqa: PLC0415

            from v2 import owner_minimal as _om  # noqa: PLC0415
            await asyncio.to_thread(_om.divert, spec, msg, "result")
        except Exception as e:  # noqa: BLE001
            _log.debug("spec_status.result_entry_failed", error=type(e).__name__)
    return True


def claim_of(line: Any) -> str:
    """PURE. READY / ATTENTION for an owner verdict line by its first mark ('' = neither)."""
    s = str(line or "").lstrip()
    if s.startswith("✅"):
        return READY
    if s.startswith(("⚠️", "❌")):
        return ATTENTION
    return ""


__all__ = ["ATTENTION", "KEY", "MERGED", "READY", "RUNNING", "allow", "claim_of", "gate_say", "on", "record",
           "said", "snapshot"]
