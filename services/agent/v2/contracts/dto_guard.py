"""v2/contracts/dto_guard.py — response-DTO field consistency (QUALITY_PLAN P3).

The endpoint machinery grounds WHICH route both sides use; it does NOT check that
the producer's RESPONSE fields and the consumer's expected fields agree. Prod
spec_77d21d: the backend returned `skippedCourses`/`extendedCourses` while the
frontend read `skippedCourseIds`/`extendedCourseIds` — same endpoint, mismatched
response field NAMES → the skip/extend toasts silently never fired.

We compare two STRUCTURED, high-signal sources (not fuzzy reads):
  * producer  → the field names in a C# `return Ok(new { a = …, b = … })`
  * consumer  → the field names in the TS response `interface X { a: …; b?: … }`
and flag consumer fields that NO producer field matches. Conservative by design
(only when BOTH sides declared fields; casing-insensitive; a false mismatch
would waste a re-do). Pure, never raises.
"""
from __future__ import annotations

import re
from typing import Any

# C#: `Ok(new { field = …, other = … })` — the top-level anonymous response.
_CS_OK_NEW = re.compile(r"Ok\(\s*new\s*\{(.*?)\}\s*\)", re.S)
_CS_FIELD = re.compile(r"(?:^|,)\s*([A-Za-z_]\w*)\s*=")
# Anonymous-type SHORTHAND members: `new { courseId, c.Title }` → courseId, Title.
_CS_MEMBER_RE = re.compile(r"^\s*(?:[A-Za-z_]\w*\s*\.\s*)*([A-Za-z_]\w*)\s*$")


def _cs_members(block: str) -> list[str]:
    """Property names of a C# anonymous object body: `name = expr` members and
    projection-initializer shorthand (`courseId`, `c.Title`). Splits on
    top-level commas only (nested calls/objects keep their commas)."""
    parts, depth, cur = [], 0, ""
    for ch in block:
        if ch in "([{":
            depth += 1
        elif ch in ")]}":
            depth -= 1
        if ch == "," and depth == 0:
            parts.append(cur)
            cur = ""
        else:
            cur += ch
    parts.append(cur)
    out: list[str] = []
    for p in parts:
        m = re.match(r"\s*([A-Za-z_]\w*)\s*=(?!=)", p)
        if m:
            out.append(m.group(1))
            continue
        m = _CS_MEMBER_RE.match(p)
        if m:
            out.append(m.group(1))
    return out
# TS: a response interface/type body — `field: T` / `field?: T`.
_TS_IFACE = re.compile(r"(?:interface|type)\s+\w*Response\w*\s*=?\s*\{(.*?)\}", re.S)
_TS_FIELD = re.compile(r"(?:^|[\n;{])\s*([A-Za-z_]\w*)\s*\??\s*:")

# Generic wrappers that carry no mismatch signal.
_IGNORE = {"data", "result", "value", "items", "message", "status", "success", "error"}


def _added(diff_text: str) -> str:
    """Only the added (+) lines of a unified diff — the new response shape."""
    return "\n".join(
        ln[1:] for ln in (diff_text or "").splitlines()
        if ln.startswith("+") and not ln.startswith("+++")
    )


def producer_response_fields(diff_files: dict[str, str]) -> set[str]:
    """C# response field names from every `Ok(new { … })` in the added diff."""
    out: set[str] = set()
    try:
        for path, dt in (diff_files or {}).items():
            if not str(path).endswith((".cs", ".csx")):
                continue
            body = _added(dt)
            for block in _CS_OK_NEW.findall(body):
                for f in _cs_members(block):
                    if f.lower() not in _IGNORE:
                        out.add(f)
    except Exception:
        return set()
    return out


def consumer_response_fields(diff_files: dict[str, str]) -> set[str]:
    """TS response-interface field names from the added diff."""
    out: set[str] = set()
    try:
        for path, dt in (diff_files or {}).items():
            if not str(path).endswith((".ts", ".tsx")):
                continue
            body = _added(dt)
            for block in _TS_IFACE.findall(body):
                for f in _TS_FIELD.findall(block):
                    if f.lower() not in _IGNORE:
                        out.add(f)
    except Exception:
        return set()
    return out


def consumer_fields_for(diff_files: dict[str, str], method: str, path: str) -> set[str]:
    """Response fields the consumer's call of (method, path) reads — PER CALL
. A call whose reads
    can't be attributed is UNKNOWN → set() (never a violation). Flag off → the
    legacy diff-wide union (consumer_response_fields)."""
    try:
        from v2.contracts import call_fields as _cf  # noqa: PLC0415
        if not _cf.enabled():
            return consumer_response_fields(diff_files)
        r = _cf.fields_for_call(diff_files, method, path)
        return set(r["fields"]) if r else set()
    except Exception as _swallowed:
        __import__("observability.logging", fromlist=["get_logger"]).get_logger("v2.contracts.dto_guard").debug("best_effort_default", error=type(_swallowed).__name__)
        return set()



def producer_fields_for(diff_files: dict[str, str], method: str, path: str) -> set[str]:
    """Response fields the producer's action for (method, path) returns — PER ACTION
; unknown → set. Flag off → the diff-wide union."""
    try:
        from v2.contracts import call_fields as _cf  # noqa: PLC0415
        if not _cf.enabled():
            return producer_response_fields(diff_files)
        r = _cf.producer_fields_for(diff_files, method, path)
        return set(r["fields"]) if r else set()
    except Exception as _swallowed:
        __import__("observability.logging", fromlist=["get_logger"]).get_logger("v2.contracts.dto_guard").debug("best_effort_default", error=type(_swallowed).__name__)
        return set()


def same_dto_overlap(n_overlap: int, n_producer: int, n_consumer: int) -> bool:
    """Is a field overlap strong enough to say both sides describe the SAME
    DTO? 2026-09-06 audit (finalize-registry): a single shared field across
    two different endpoints (`id`, `name`, `userId` …) used to be enough, so
    the producer of `GET /orders` and the consumer of `GET /users` were judged
    as one DTO and every non-shared consumer field became a "mismatch" → a
    false field_drift redo. Require >= 2 shared fields OR >= 50% of the
    smaller side (so a 1-field DTO can still be compared). Pure."""
    if not all(isinstance(n, int) for n in (n_overlap, n_producer, n_consumer)):
        return False
    smaller = min(n_producer, n_consumer)
    if n_overlap <= 0 or smaller <= 0:
        return False
    return n_overlap >= 2 or (n_overlap * 2) >= smaller


def detect_dto_mismatch(producer_fields: set[str], consumer_fields: set[str]) -> dict[str, Any]:
    """Consumer fields that NO producer field matches (case-insensitive) → the
    consumer will read `undefined`. Conservative: silent unless BOTH sides
    declared fields AND the overlap passes `same_dto_overlap` (>= 2 shared
    fields or >= 50% of the smaller side — so we're looking at the SAME DTO,
    not two unrelated shapes). Returns {mismatch, consumer_only[], ...}."""
    out = {"mismatch": False, "consumer_only": [], "producer_fields": sorted(producer_fields or []),
           "consumer_fields": sorted(consumer_fields or [])}
    try:
        p = {f.lower() for f in (producer_fields or set())}
        c = {f.lower() for f in (consumer_fields or set())}
        if not p or not c:
            return out                      # need both sides to compare
        overlap = p & c
        if not overlap:
            return out                      # no overlap → likely different DTOs, don't guess
        if not same_dto_overlap(len(overlap), len(p), len(c)):
            return out                      # one shared `id`-style field proves nothing
        only = sorted(f for f in (consumer_fields or set()) if f.lower() not in p)
        if only:
            out["mismatch"] = True
            out["consumer_only"] = only
    except Exception:
        return out
    return out


def dto_repair_directive(mismatch: dict[str, Any]) -> str:
    """Corrective instruction for a re-execution that un-mismatches the DTO."""
    only = ", ".join(mismatch.get("consumer_only") or [])
    prod = ", ".join(mismatch.get("producer_fields") or [])
    return (
        "## CRITICAL — response DTO field mismatch\n"
        f"The consumer reads response field(s) the producer does NOT return: "
        f"{only}. The producer's response returns: {prod}. These must be the "
        "SAME names (same casing) or the consumer silently reads `undefined`. "
        "Align both sides on ONE set of response field names — do not invent a "
        "second name for the same data."
    )


# ── Contract-grounded treaty check (QUALITY v3 P3 — Tier 1a) ───────────────
# The diff-vs-diff check above catches producer/consumer divergence, but the
# CONTRACT is the source of truth: when it pins concrete response fields, both
# sides must conform to IT (not merely to each other). Grounding against the
# contract also catches the case the diff-vs-diff net cannot — a pre-existing
# producer endpoint (not in this finalize's diff) whose consumer drifts: there
# are no producer fields to compare, but the contract still declares them.


def contract_response_field_names(response_shape: Any) -> set[str]:
    """Declared response field NAMES from a contract's `response_body`
    JsonShape dict (`{type, required, properties, items}`). Unwraps a
    top-level array to its object `items`. Empty when the shape is absent
    or `type:any` — i.e. there is no treaty to enforce. Pure, never raises."""
    try:
        sh = response_shape if isinstance(response_shape, dict) else {}
        t = str(sh.get("type") or "any").strip().lower()
        if t == "array":                       # list responses: fields live on items
            sh = sh.get("items") if isinstance(sh.get("items"), dict) else {}
            t = str(sh.get("type") or "any").strip().lower()
        if t != "object":
            return set()
        props = sh.get("properties")
        names = set(props.keys()) if isinstance(props, dict) else set()
        names |= {str(r) for r in (sh.get("required") or [])}
        return {n for n in names if n.lower() not in _IGNORE}
    except Exception:
        return set()


def detect_treaty_violation(
    contract_fields: set[str],
    producer_fields: set[str],
    consumer_fields: set[str],
) -> dict[str, Any]:
    """Check BOTH sides against the contract's declared response fields (the
    treaty). Two violation kinds:
      * consumer_undeclared — consumer reads a field the contract never
        promised (→ reads `undefined`);
      * producer_missing    — producer omits a field the contract promised.
    Conservative like `detect_dto_mismatch`: a side is only judged when it
    shares >=1 field with the treaty (proving it's the SAME DTO, not an
    unrelated shape) — so a partially-declared contract can't storm false
    positives. Returns {violation, consumer_undeclared[], producer_missing[]}."""
    out = {"violation": False, "consumer_undeclared": [], "producer_missing": [],
           "contract_fields": sorted(contract_fields or [])}
    try:
        cf = {f.lower() for f in (contract_fields or set())}
        if not cf:
            return out                          # no treaty -> nothing to enforce
        cons = consumer_fields or set()
        if cons and (cf & {f.lower() for f in cons}):     # same DTO on consumer side
            out["consumer_undeclared"] = sorted(
                f for f in cons if f.lower() not in cf)
        prod = producer_fields or set()
        if prod and (cf & {f.lower() for f in prod}):     # producer implements this DTO
            pf = {f.lower() for f in prod}
            out["producer_missing"] = sorted(
                f for f in (contract_fields or set()) if f.lower() not in pf)
        if out["consumer_undeclared"] or out["producer_missing"]:
            out["violation"] = True
    except Exception:
        return out
    return out


def treaty_repair_directive(violation: dict[str, Any]) -> str:
    """Corrective instruction re-grounding a drifted side onto the contract."""
    cu = ", ".join(violation.get("consumer_undeclared") or [])
    pm = ", ".join(violation.get("producer_missing") or [])
    cf = ", ".join(violation.get("contract_fields") or [])
    lines = ["## CRITICAL — response DTO diverges from the locked contract",
             f"The contract's response declares these field names: {cf}. "
             "This is the source of truth — both sides MUST use exactly these "
             "names (same casing)."]
    if cu:
        lines.append(
            f"- The CONSUMER reads field(s) NOT in the contract: {cu}. It will "
            "silently read `undefined`. Rename the consumer to the contract's "
            "names — do NOT invent an alternate name for the same data.")
    if pm:
        lines.append(
            f"- The PRODUCER omits contract field(s): {pm}. Return them from the "
            "response so the consumer can read them.")
    return "\n".join(lines)
