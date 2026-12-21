"""Live wiring for customer streaming — SHADOW-first (P1 step 3b).

Behind `SQ_STREAM_CURATE` (default `off`):
  * `off`  → does NOTHING. Zero customer-message change, zero risk.
  * `shadow` → curate the live progress event → persist to the durable log →
    log `[stream] shadow …`. Lets us VALIDATE the curated stream on REAL
    specs (exactly the discipline that caught two grounding bugs) WITHOUT
    touching what the customer sees.
  * `apply` (future flip) → additionally replace the raw send with the
    rendered curated message via `customer_out`.

This is the safe way to land 3b: additive + flag-gated + reversible. The
global `wa_send→_raw_send` rename + routing all ~63 sites is the final flip
AFTER shadow proves the curated stream is right. Never raises into the
caller — streaming must never break a spec.
"""
from __future__ import annotations

import os
from typing import Optional

from v2.streaming import curate as _curate
from v2.streaming import store


def mode() -> str:
    """Streaming mode: runtime ops flag `stream_curate` first (flip live,
    no redeploy — Live Studio M0 test loop), env SQ_STREAM_CURATE as the
    deploy-time fallback. Total — never raises."""
    try:
        from flags import get as _flag_get
        v = str(_flag_get("stream_curate", default="") or "").strip().lower()
        if v in ("off", "shadow", "apply"):
            return v
    except Exception:
        pass
    return os.getenv("SQ_STREAM_CURATE", "off").strip().lower()


def spec_ref_of(ms: dict) -> str:
    """Spec-level ref for the stream. A milestone ref is `S-XXX.M3`; the
    stream is keyed on the SPEC (`S-XXX`) so all its milestones share one
    timeline. Total."""
    try:
        r = (ms.get("ref_code") or "").strip()
        return r.split(".")[0] if r else ""
    except Exception:
        return ""


def emit_milestone(
    tenant_id: str, spec_ref: str, *, i: int, n: int,
    customer_label: Optional[str] = None,
) -> None:
    """Curate a milestone-start into the durable log (SHADOW — does NOT send
    to the customer here). No-op when the flag is off. Total — never raises."""
    try:
        if mode() == "off" or not (tenant_id and spec_ref):
            return
        event = {
            "type": "milestone_start",
            "spec_ref": spec_ref,
            "data": {"i": i, "n": n, "customer_label": customer_label},
        }
        _, ce = _curate.curate(_curate.StreamState(), event)
        if ce is None:
            return
        persisted = store.persist_event(tenant_id, spec_ref, ce) or ce
        print(
            f"[stream] shadow {spec_ref} seq={persisted.seq} "
            f"{persisted.phase} {persisted.step} :: {persisted.label}",
            flush=True,
        )
    except Exception:
        return


__all__ = ["mode", "spec_ref_of", "emit_milestone"]
