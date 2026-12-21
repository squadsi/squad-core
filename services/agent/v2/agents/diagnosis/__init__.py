"""v2/agents/diagnosis — symptom-anchored bug localization (v1: static).

The bug-diagnosis pass. It runs AFTER discovery and BEFORE spec_gen, and
ONLY for a confidence-gated `scope_class == "bug"` task. Its job is to
LOCALIZE the defect — root cause + minimal fix target — so spec_gen
authors the SMALLEST fix at that location instead of over-scoping to a
breadth-first rebuild (the coupon incident, session 8a50d8f7).

Pipeline (all best-effort; any step failing → no root_cause → the
pipeline behaves exactly as today):

    message ──► extract FailureSignal (deterministic + light LLM)
            ──► (signal actionable?) ──► DiagnosisAgent localization loop
            ──► RootCause (confidence-gated) ──► session.discovery_root_cause
            ──► spec_gen frames the minimal fix at that location

Public API:
    diagnose(...)            — the top-level async entrypoint the
                              orchestrator calls; returns a RootCause|None.
    FailureSignal, RootCause — the structured artifacts.
    root_cause_gate_open(...) — pure predicate: should diagnosis run for
                              this session? (scope=bug + confidence floor)
    build_root_cause_hint(...) — pure: the spec_gen prompt block that
                              frames the minimal fix.
"""
from __future__ import annotations

import asyncio
from typing import Any, Optional

from observability.logging import get_logger

from .agent import DiagnosisAgent, reproduce
from .models import FailureSignal, RootCause, _coerce_float
from .signal import enrich_signal_llm, extract_signal_deterministic

_log = get_logger("squadcode.diagnosis")

__all__ = [
    "diagnose",
    "FailureSignal",
    "RootCause",
    "DiagnosisAgent",
    "reproduce",
    "root_cause_gate_open",
    "build_root_cause_hint",
    "extract_signal",
]

# Same env floor the scope-class bug bias uses — one knob for "how sure
# must we be it's a bug before biasing the pipeline". Diagnosis and the
# scope-bias share it so they open/close together.
_BUG_BIAS_CONF_FLOOR = 0.6
# A root_cause is only threaded to spec_gen when the loop is at least
# this confident it found the real divergence. Separate knob — a bug can
# be well-classified (scope=bug) yet the static trace stays uncertain;
# in that case we emit NO cause and leave spec_gen unbiased.
_ROOT_CAUSE_CONF_FLOOR = 0.6


def root_cause_gate_open(session_data: Optional[dict]) -> bool:
    """Pure predicate: run the diagnosis pass for this task?

    Opens ONLY for a `scope_class == "bug"` at/above the shared
    confidence floor — the SAME condition the discovery + spec_gen bug
    bias fires under (see spec_orchestrator._effective_bug_scope). Any
    non-bug / low-confidence / absent value → closed → diagnosis never
    runs and the pipeline is byte-for-byte today's. Never raises."""
    try:
        data = session_data or {}
        sc = str(data.get("discovery_scope_class") or "").strip().lower()
        if sc != "bug":
            return False
        conf = _coerce_float(data.get("discovery_scope_confidence"), 0.0)
        return conf >= _BUG_BIAS_CONF_FLOOR
    except Exception as e:  # noqa: BLE001
        _log.debug(
            "diagnosis.gate_read_failed",
            error=f"{type(e).__name__}: {str(e)[:120]}",
        )
        return False


def extract_signal(
    message: str,
    *,
    tenant_id: str = "",
    use_llm: bool = True,
    llm_call=None,
) -> FailureSignal:
    """Deterministic extraction, then (optionally) a single LLM enrichment
    pass that fills gaps. Kept as a thin public helper so tests can drive
    each layer independently."""
    base = extract_signal_deterministic(message)
    if use_llm and llm_call is not None:
        return enrich_signal_llm(message, base, tenant_id=tenant_id, llm_call=llm_call)
    if use_llm:
        return enrich_signal_llm(message, base, tenant_id=tenant_id)
    return base


async def diagnose(
    *,
    message: str,
    projects: list[dict[str, Any]],
    session_data: Optional[dict] = None,
    github_token: str = "",
    tenant_id: str = "",
    discovery_summary: str = "",
    enrich_with_llm: bool = True,
    signal_out: Optional[list] = None,
    conclusion_out: Optional[list] = None,
) -> Optional[RootCause]:
    """Run the full bug-diagnosis pass. Returns a confident RootCause or
    None. Best-effort end-to-end: any failure → None → no bias.

    The caller (spec_orchestrator) invokes this only when
    `root_cause_gate_open(session_data)` is True, but this function
    re-checks the gate itself so it's safe to call unconditionally.

    `signal_out` is an OPTIONAL mutable sink: when a list is passed, the
    extracted `FailureSignal` is appended to it (index 0) EVEN when the
    root_cause comes back None. This lets a caller persist the symptom
    anchor (endpoint/error/expected) for a later reproduce-verify gate
    without re-running the extraction (which may cost an LLM call). It
    never affects the return value or the today-behaviour path.
    """
    try:
        if not root_cause_gate_open(session_data):
            return None

        signal = extract_signal(
            message, tenant_id=tenant_id, use_llm=enrich_with_llm
        )
        if signal_out is not None:
            signal_out.append(signal)
        # S3.1: classify the
        # deployment/runtime CAUSE-CLASS from the message + the tenant's PRIOR
        # specs (the SCORM console line lived in prior specs, not this message).
        # LOG-ONLY — nothing consumes it yet (the S3.2 lens will). Runs BEFORE
        # the actionable gate on purpose: a topology symptom often has no
        # endpoint/stack, so it would otherwise never be measured. Never raises.
        try:
            from v2.agents.diagnosis import cause_class as _cc
            from v2.agents.diagnosis.repeat_area import fetch_tenant_specs
            _prior = [str(s.get("user_message") or "")
                      for s in fetch_tenant_specs(tenant_id, limit=60)]
            _cls = _cc.analyze(message, _prior)
            _log.info("diagnosis.cause_class", cause_class=_cls["cause_class"],
                      from_current=_cls["from_current"],
                      from_prior_sweep=_cls["from_prior_sweep"],
                      involves_embed=_cls["involves_embed"],
                      is_topology=_cls["is_topology"])
            # S3.2: if the class is
            # topology, reason over the substrate — is the frontend origin
            # DIFFERENT from the api/content origin (the SCORM pathology)?
            # LOG-ONLY; nothing consumes the verdict yet.
            if _cls["is_topology"]:
                from v2.agents.diagnosis.topology_lens import (
                    build_topology_hint,
                    topology_verdict,
                )
                from v2.topology import load_topology
                for _p in (projects or []):
                    _topo = load_topology(str((_p or {}).get("id") or ""))
                    if _topo.get("origins"):
                        _v = topology_verdict(_topo, _cls["cause_class"])
                        # S3.2b: the spec-gen hint the verdict WOULD thread
                        # (fix the frontend same-origin, not the backend).
                        # Log-only here; S3.5 will feed it to build_root_cause_hint.
                        _hint = build_topology_hint(_v)
                        _log.info(
                            "diagnosis.topology_shadow",
                            project=str((_p or {}).get("id") or "")[:20],
                            is_cross_origin=_v.get("is_cross_origin"),
                            cause_class=_v.get("cause_class"),
                            frontend=_v.get("frontend"), api=_v.get("api"),
                            note=_v.get("note"), hint_ready=bool(_hint))
                        break
        except Exception as _ce:  # noqa: BLE001
            _log.debug("cause_class_shadow_failed", error=f"{type(_ce).__name__}")
        if not signal.is_actionable():
            # No error/endpoint/status/stack to anchor on → nothing to
            # localize. NOT a failure — a legitimate "no signal" outcome.
            _log.info(
                "diagnosis.no_actionable_signal",
                source=signal.source,
            )
            return None

        agent = DiagnosisAgent(
            signal=signal,
            message=message,
            projects=projects,
            github_token=github_token,
            discovery_summary=discovery_summary,
        )
        rc = await agent.diagnose()
        if rc is None:
            # The agent's closing prose when it localized nothing — e.g. "no
            # code defect, a deliberate fail-safe" (2026-10-21). Optional sink.
            if conclusion_out is not None and agent.conclusion_text:
                conclusion_out.append(agent.conclusion_text)
            return None
        if not rc.is_confident(_ROOT_CAUSE_CONF_FLOOR):
            _log.info(
                "diagnosis.low_confidence_discarded",
                file=rc.file[:200], confidence=rc.confidence,
                floor=_ROOT_CAUSE_CONF_FLOOR,
            )
            return None
        # S1: "actually run
        # it" — confirm the static localization by generating a focused repro and
        # running it. LOG-ONLY today (source label only); spec-gen behaviour is
        # unchanged. S2 will GATE spec-gen on the reproduced verdict. Never raises.
        try:
            _repro = await asyncio.to_thread(
                reproduce, signal, rc,
                projects=projects, github_token=github_token,
                tenant_id=tenant_id)
            _log.info("diagnosis.reproduce", reproduced=_repro,
                      file=rc.file[:120], project=rc.project_id[:20],
                      symbol=rc.symbol[:60])
            if _repro is True:
                rc.source = "reproduced"
            elif _repro is False:
                # ran but the symptom did NOT reproduce here → the static
                # localization is a LEAD, not a confirmed cause (S2 softens
                # the spec-gen hint accordingly). _repro None → leave "static".
                rc.source = "not_reproduced"
        except Exception as _re:  # noqa: BLE001
            _log.debug("diagnosis.reproduce_hook_failed",
                       error=f"{type(_re).__name__}")
        # WHO reaches the fix site:
        # routes → workspace clients → kind of user → fields sent. Rides discovery_root_cause to spec-gen
        # (hint block) and to the caller-gap guard. Never raises; empty → downstream unchanged.
        try:
            from v2.agents.diagnosis import entry_trace as _et
            if _et.enabled(tenant_id):
                _trace = await asyncio.to_thread(
                    _et.trace_for_root_cause, rc.to_dict(), projects, github_token)
                if _trace:
                    _trace["request"] = (message or "")[:600]
                    rc.entry_trace = _trace
                _log.info("diagnosis.entry_trace", traced=bool(_trace),
                          routes=len((_trace or {}).get("routes") or []),
                          callers=len((_trace or {}).get("callers") or []),
                          actors=(_trace or {}).get("actors") or [],
                          findings=[f["kind"] for f in _et.findings(_trace, message)] if _trace else [])
        except Exception as _te:  # noqa: BLE001
            _log.debug("diagnosis.entry_trace_failed", error=f"{type(_te).__name__}")
        return rc
    except Exception as e:  # noqa: BLE001
        _log.warning(
            "diagnosis.pass_failed",
            error=f"{type(e).__name__}: {str(e)[:200]}",
        )
        return None


def _entry_trace_block(rc: dict) -> str:
    """Caller-trace block appended to the root-cause hint ("" when not traced)."""
    try:
        from v2.agents.diagnosis.entry_trace import render_block
        et = rc.get("entry_trace") if isinstance(rc, dict) else None
        if not isinstance(et, dict):
            return ""
        block = render_block(et, str(et.get("request") or rc.get("request_text") or ""))
        return ("\n\n" + block) if block else ""
    except Exception as e:  # noqa: BLE001
        _log.debug("diagnosis.entry_trace_block_failed", error=type(e).__name__)
        return ""


def build_root_cause_hint(discovery: Optional[dict]) -> str:
    """The spec_gen prompt block that frames the MINIMAL fix at the
    localized root cause. Reads `discovery_root_cause` off the discovery
    dict (which rides the session→spec_gen channel). Returns "" when no
    confident root_cause is present → spec_gen prompt unchanged.

    Pure + test-pinned. Never raises."""
    try:
        if not isinstance(discovery, dict):
            return ""
        rc = discovery.get("discovery_root_cause")
        if not isinstance(rc, dict) or not rc:
            return ""
        file = str(rc.get("file") or "").strip()
        if not file:
            return ""
        conf = _coerce_float(rc.get("confidence"), 0.0)
        if conf < _ROOT_CAUSE_CONF_FLOOR:
            return ""
        line = rc.get("line") or 0
        loc = f"{file}:{line}" if line else file
        symbol = str(rc.get("symbol") or "").strip()
        divergence = str(rc.get("divergence") or "").strip()
        fix = str(rc.get("minimal_fix_target") or "").strip()
        proj = str(rc.get("project_id") or "").strip()
        # S2: the reproduce verdict GATES how hard we bias spec-gen. Only a
        # CONFIRMED (reproduced) cause earns the strong "fix minimally HERE, do
        # NOT broaden" directive; an UNCONFIRMED one (reproduce ran but the
        # symptom didn't reproduce here) is a LEAD to verify, never a mandate.
        # "static" (reproduce off / not run) → today's block, byte-for-byte.
        src = str(rc.get("source") or "static").strip().lower()
        _sym = f"  (symbol `{symbol}`)" if symbol else ""

        if src == "not_reproduced":
            lines = [
                "## 🔍 ROOT CAUSE — LOCALIZED but NOT reproduced (treat as a LEAD)",
                "",
                "A bug-diagnosis pass localized a likely defect, but a focused "
                "repro could NOT confirm it fails here. Start HERE, but VERIFY "
                "before narrowing — the real cause may be elsewhere (another "
                "layer / project / a runtime/deployment property):",
                f"  • Suspected location: `{loc}`" + _sym,
            ]
            if proj:
                lines.append(f"  • Project: `{proj}`")
            if divergence:
                lines.append(f"  • Suspected divergence: {divergence}")
            lines += [
                "",
                "Constraints:",
                "  • This location is UNCONFIRMED — if the code here does not "
                "clearly produce the symptom, WIDEN the search; do not force a "
                "fix here.",
                "  • Hard Rule 7b still applies — never drop a genuinely-"
                "affected project.",
            ]
            return "\n".join(lines) + _entry_trace_block(rc)

        confirm = (
            "A focused test REPRODUCED this defect (it fails on the current "
            "code), so the location is CONFIRMED. " if src == "reproduced" else "")
        lines = [
            "## 🎯 ROOT CAUSE — LOCALIZED (fix minimally, HERE)",
            "",
            confirm + "A bug-diagnosis pass already LOCALIZED this defect. Do "
            "NOT re-investigate or broaden scope. Author the SMALLEST spec that "
            "fixes it AT this location:",
            f"  • Location: `{loc}`" + _sym,
        ]
        if proj:
            lines.append(f"  • Project: `{proj}`")
        if divergence:
            lines.append(f"  • What is wrong: {divergence}")
        if fix:
            lines.append(f"  • Minimal fix: {fix}")
        lines += [
            "",
            "Constraints:",
            "  • The fix belongs at the divergence point above. Do NOT add "
            "todos to rebuild UI/features that already exist elsewhere just "
            "because the same concept appears there.",
            "  • Only span another project if the fix genuinely crosses a "
            "producer→consumer boundary (Hard Rule 7b still applies — never "
            "drop a genuinely-affected project).",
        ]
        return "\n".join(lines) + _entry_trace_block(rc)
    except Exception as e:  # noqa: BLE001
        _log.warning(
            "diagnosis.root_cause_hint_failed",
            error=f"{type(e).__name__}: {str(e)[:120]}",
        )
        return ""
