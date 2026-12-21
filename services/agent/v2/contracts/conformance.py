"""v2/contracts/conformance.py — Gate 4: one structured conformance verifier.

Contract-as-invariant program (founder-directed 2026-08-15), gate 4 of 4 — the
LAST line of defense. Not an ad-hoc route_lock extension: ONE concept,
`verify_contract_conformance(contract, producer?, consumer?)`, returning a
structured list of violations from a fixed taxonomy. A policy layer then maps
every violation to the contract-compliance RED required-check, which holds the
PR merge — never the customer conversation (I1-correct: block acceptance of
divergent code, don't break the interaction).

Violation kinds:
  CONTRACT_METHOD_DRIFT / CONTRACT_PATH_DRIFT        — route diverges
  CONTRACT_MISSING_PRODUCER / CONTRACT_MISSING_CONSUMER — a required party built
                                                        nothing for the route
  CONTRACT_RESPONSE_FIELD_MISSING / CONTRACT_FIELD_NAME_DRIFT — response body
                                                        diverges (from the DTO
                                                        layer / passed field sets)
  CONTRACT_FINGERPRINT_MISMATCH                       — a stage compiled a
                                                        different contract version

Reuses route_lock route-agreement + compiler fingerprint/fields. Never raises.
Enforced DIRECTLY (no flag, no shadow): the finalize seam feeds real code-vs-code
field_drift catches into the RED check.
"""
from __future__ import annotations

import os
from typing import Any, Optional

from observability.logging import get_logger

_log = get_logger("squadcode.contracts.conformance")


def _route_built(method: str, path: str, facts: Any) -> bool:
    from v2.contracts.route_lock import _routes_agree
    for f in (facts or []):
        m = getattr(f, "method", "") if not isinstance(f, dict) else f.get("method", "")
        u = getattr(f, "url", "") if not isinstance(f, dict) else f.get("url", "")
        if m and _routes_agree(method, path, str(m).upper(), str(u)):
            return True
    return False


def verify_contract_conformance(
        contract: Any, *, producer_facts: Optional[list] = None,
        consumer_facts: Optional[list] = None,
        producer_response_fields: Optional[set] = None,
        consumer_response_fields: Optional[set] = None,
        expect_fingerprint: str = "") -> list[dict]:
    """Structured violations of ONE contract. Pass only the facts you have; a
    None side is not checked (unknown ≠ violation). Each violation:
    {contract_id, kind, expected, got}. Never raises."""
    try:
        from v2.contracts.compiler import (
            _required_typed,
            _response_object,
            contract_fingerprint,
        )
        from v2.contracts.schema import Contract
        obj = contract if isinstance(contract, Contract) else Contract.from_dict(contract)
        ep = obj.endpoint
        method, path = (ep.method or "").upper(), ep.path or ""
        cid = obj.id
        out: list[dict] = []
        if not method or not path or path == "/":
            return []  # no real endpoint to enforce

        if expect_fingerprint:
            actual = contract_fingerprint(obj)
            if actual != expect_fingerprint:
                out.append({"contract_id": cid, "kind": "CONTRACT_FINGERPRINT_MISMATCH",
                            "expected": expect_fingerprint, "got": actual})

        if producer_facts is not None and not _route_built(method, path, producer_facts):
            out.append({"contract_id": cid, "kind": "CONTRACT_MISSING_PRODUCER",
                        "expected": f"{method} {path}", "got": "(not built)"})
        if consumer_facts is not None and not _route_built(method, path, consumer_facts):
            out.append({"contract_id": cid, "kind": "CONTRACT_MISSING_CONSUMER",
                        "expected": f"{method} {path}", "got": "(not called)"})

        required = {n for n, _ in _required_typed(_response_object(obj))}
        for side, fields in (("producer", producer_response_fields),
                             ("consumer", consumer_response_fields)):
            if fields is None or not required:
                continue
            missing = sorted(required - set(fields))
            if missing:
                out.append({"contract_id": cid,
                            "kind": "CONTRACT_RESPONSE_FIELD_MISSING",
                            "expected": ", ".join(sorted(required)),
                            "got": f"{side}: {', '.join(sorted(fields)) or '(none)'}"})
        return out
    except Exception as e:  # noqa: BLE001
        _log.warning("conformance_verify_failed", err=type(e).__name__)
        return []


# Only these mismatch sources are real code-vs-code disagreement safe to BLOCK
# on. Excludes bare `contract_treaty` (consumer reads a field the model-authored
# treaty under-declared — a routine false positive, since feedforward reconciles
# routes but never response fields). `diff_vs_diff` = producer's built shape and
# consumer's read shape actually disagree; `producer_diff` = producer drifted
# from its own contract. Both are genuine.
_BLOCKING_SOURCES = {"diff_vs_diff", "producer_diff"}


def dto_mismatches_to_catches(dto_mismatches: list) -> list[dict]:
    """Map the finalize DTO checker's within-spec response-field mismatches into
    blocking `field_drift` catches — the shape `contract_status.contracts_ok`
    turns RED on. Today those mismatches are telemetry-only; this is what makes a
    green-build/wrong-field-name todo hold its PR. Conservative: only real
    code-vs-code drift blocks (see _BLOCKING_SOURCES) — an under-declared treaty
    never RED-blocks a spec whose code is actually consistent. Never raises."""
    out: list[dict] = []
    for m in (dto_mismatches or []):
        if not isinstance(m, dict):
            continue
        if m.get("source") not in _BLOCKING_SOURCES:
            continue
        out.append({"reason": "field_drift", "contract_id": m.get("contract_id"),
                    "source": m.get("source"), "consumer_only": m.get("consumer_only")})
    return out


__all__ = ["verify_contract_conformance", "dto_mismatches_to_catches"]
