"""verbatim_spec.py — pasted code identifiers are a LOCKED contract.

Incident spec_9c73c977 (2026-07-12): the customer pasted 14 exact C#
property declarations ("add `public bool isActive {get;set;}` ... to
MAS_DEF_Trainers"). Squad delivered a technically-clean migration that
RENAMED 12 of them (isActive→active, dateOfBirth→birthdate,
yearsOfExperience int?→totalYearsOfExperience string, ...). Any customer
code written against the requested names breaks — the same
write-field-A/read-field-B drift class as the coupon incident, except
Squad AUTHORED the drift.

Doctrine: when the customer writes literal code, the identifiers and
types are a VERBATIM CONTRACT — Squad may not "improve" them. This module
is the deterministic substrate:

  * extract_verbatim_identifiers(text)  — parse pasted C# property
    declarations out of a customer message. HIGH-PRECISION by design: it
    only fires on explicit `public <type> <name> { get; set; }` lines,
    and only when there are ≥ MIN_DECLARATIONS of them (a lone
    backticked word is NOT a contract). No LLM, no guessing.
  * missing_from_diff(identifiers, diffs) — which contracted names never
    appear in any ADDED line of the delivered diff(s).

Pure functions, no I/O, never raise.
(checked by the callers, not here).
"""
from __future__ import annotations

import re

# Explicit C# auto-property declaration, as customers paste it:
#   public bool isActive { get; set; }
#   public DateTime? dateOfBirth { get; set; }
#   public string city {get;set;}
_CSHARP_PROP_RE = re.compile(
    r"public\s+(?P<type>[A-Za-z_][A-Za-z0-9_.<>\[\]]*\??)\s+"
    r"(?P<name>[A-Za-z_][A-Za-z0-9_]*)\s*\{\s*get\s*;\s*set\s*;\s*\}",
)

# Below this many declarations we do NOT treat the paste as a contract —
# precision over recall (one pasted line could be illustrative).
MIN_DECLARATIONS = 2


def extract_verbatim_identifiers(text: str) -> list[dict]:
    """Return [{name, type}] for every explicit C# property declaration in
    the customer's message, or [] when the paste is too small to be a
    high-confidence contract. Deterministic; never raises."""
    try:
        found = [
            {"name": m.group("name"), "type": m.group("type")}
            for m in _CSHARP_PROP_RE.finditer(text or "")
        ]
        # De-dup by name, preserve order.
        seen: set = set()
        out = []
        for f in found:
            if f["name"] not in seen:
                seen.add(f["name"])
                out.append(f)
        return out if len(out) >= MIN_DECLARATIONS else []
    except Exception:  # noqa: BLE001
        return []


def _added_lines(diff_text: str) -> str:
    """Concatenate the ADDED lines of a unified diff (excluding +++ headers)."""
    try:
        return "\n".join(
            ln for ln in (diff_text or "").splitlines()
            if ln.startswith("+") and not ln.startswith("+++")
        )
    except Exception:  # noqa: BLE001
        return diff_text or ""


def missing_from_diff(identifiers: list[dict], diffs: list[str]) -> list[str]:
    """Names from the verbatim contract that appear in NO added line of any
    delivered diff. Word-boundary match so `active` does not satisfy
    `isActive`. Empty identifiers or empty diffs → [] (nothing provable —
    never block on absence of evidence)."""
    try:
        if not identifiers or not diffs:
            return []
        haystack = "\n".join(_added_lines(d) for d in diffs if d)
        if not haystack.strip():
            return []
        missing = []
        for ident in identifiers:
            name = (ident.get("name") or "").strip()
            if not name:
                continue
            if not re.search(rf"\b{re.escape(name)}\b", haystack):
                missing.append(name)
        return missing
    except Exception:  # noqa: BLE001
        return []


def diff_implements_contract(diffs: list[str]) -> bool:
    """True when the delivered diff WRITES property declarations — i.e. this
    todo is the one implementing the pasted contract. Keeps enforcement
    surgical: a UI/docs todo with no declarations is never checked."""
    try:
        added = "\n".join(_added_lines(d) for d in (diffs or []) if d)
        return bool(_CSHARP_PROP_RE.search(added))
    except Exception:  # noqa: BLE001
        return False


def render_contract_block(identifiers: list[dict]) -> str:
    """Planner/executor prompt block: the pasted identifiers are law."""
    if not identifiers:
        return ""
    lines = ["## VERBATIM SPEC (customer pasted exact code — LOCKED)"]
    for i in identifiers:
        lines.append(f"- `{i.get('name')}` (type: `{i.get('type')}`)")
    lines.append(
        "The customer wrote these identifiers and types LITERALLY. Use them "
        "EXACTLY as written — same casing, same spelling, same type "
        "(including `?` nullability). Do NOT rename, translate, or "
        "\"improve\" them. A delivered change that omits any of these names "
        "verbatim is WRONG and will be re-executed."
    )
    return "\n".join(lines)
