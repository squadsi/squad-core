"""Research validator — TRUTH, not transcription (pure; no DB, no network).

Turns a raw `ResearchResult` into a `ValidatedResearch` by enforcing, in code:

  per-finding:  provenance · transcription(verbatim quote) · authority(allowlist)
                · freshness · entailment(quote ⊢ claim)
  cross-check:  limit/constraint claims need ≥2 independent (distinct eTLD+1,
                non-near-duplicate) sources
  recommendation gate (the anti-"true-facts-wrong-architecture" guard):
                (a) every cited finding survived + ≥1 is a *corroborated*
                    best_practice, AND
                (b) the surviving facts ⊢ recommended_approach  (the LEAP itself)
                else fail-closed → must_ask (surface a question, don't invent)
  thresholds:   new-vendor / security-boundary derived in code (fail-safe = ASK)

The entailment judge + "now" are INJECTED so this module is fully testable with
fakes and never imports an LLM or a clock. See EXTERNAL_RESEARCH_PLAN.md §4/§7.
"""
from __future__ import annotations

import re
from typing import Callable, Iterable

from v2.research.schema import (
    AUTHORITY_REQUIRED_KINDS,
    FRESHNESS_KINDS,
    KNOWN_VENDORS,
    OFFICIAL_DOCS_ALLOWLIST,
    Finding,
    ResearchResult,
    ValidatedResearch,
    etld1,
)

EntailFn = Callable[[str, str], bool]   # (supporting_text, claim) -> supported?

# limit/constraint findings are DROPPED if they lack independent corroboration.
_DROP_IF_UNCORROBORATED = frozenset({"limit", "constraint"})

_SECURITY_TERMS = (
    "tls termination", "terminate tls", "ssl termination", "data residency",
    "move auth", "offload auth", "at the edge", "edge termination",
    "decrypt traffic", "mitm", "proxy all traffic",
)


def _norm(s: str) -> str:
    return re.sub(r"\s+", " ", (s or "").strip().lower())


def _near_dup(a: str, b: str) -> bool:
    """True if two quotes are effectively the same text (mirror detection)."""
    na, nb = _norm(a), _norm(b)
    if not na or not nb:
        return False
    if na == nb or na in nb or nb in na:
        return True
    ta, tb = set(na.split()), set(nb.split())
    if not ta or not tb:
        return False
    jac = len(ta & tb) / len(ta | tb)
    return jac >= 0.8


def _ym(date_str: str) -> tuple[int, int] | None:
    """Parse a YYYY / YYYY-MM / YYYY-MM-DD… prefix into (year, month)."""
    m = re.match(r"\s*(\d{4})(?:-(\d{1,2}))?", date_str or "")
    if not m:
        return None
    y = int(m.group(1))
    mo = int(m.group(2)) if m.group(2) else 1
    if not (1 <= mo <= 12):
        mo = 1
    return y, mo


def _fresh(source_date: str | None, now_iso: str, months: int) -> bool:
    sd, nd = _ym(source_date or ""), _ym(now_iso or "")
    if sd is None or nd is None:
        return False
    age = (nd[0] - sd[0]) * 12 + (nd[1] - sd[1])
    return 0 <= age <= months


def _finding_survives(
    f: Finding, fetched: dict, entail_fn: EntailFn, now_iso: str,
    allowlist: frozenset, months: int,
) -> tuple[bool, str]:
    text = fetched.get(f.source_url)
    if not f.source_url or text is None:
        return False, "provenance: source_url not fetched this run"
    if not f.quote or _norm(f.quote) not in _norm(text):
        return False, "transcription: quote not a verbatim substring of source"
    if f.kind in AUTHORITY_REQUIRED_KINDS and etld1(f.source_url) not in allowlist:
        return False, f"authority: {f.kind} source not on official-docs allowlist"
    if f.kind in FRESHNESS_KINDS and not _fresh(f.source_date, now_iso, months):
        return False, "freshness: missing/stale source_date for limit/constraint"
    if not entail_fn(f.quote, f.claim):
        return False, "entailment: quote does not support claim"
    return True, ""


def _is_corroborated(f: Finding, pool: Iterable[Finding]) -> bool:
    fe = etld1(f.source_url)
    for g in pool:
        if g.id != f.id and etld1(g.source_url) != fe and not _near_dup(f.quote, g.quote):
            return True
    return False


def detect_new_vendor(
    recommended_approach: str, cited: list[Finding], repo_hosts: Iterable[str],
) -> set:
    """Code-derived threshold flags (G2). Layer-1 (hosts) is deterministic;
    layer-2 (prose vendor dict) is soft; the FAIL-SAFE (default-to-ask) lives in
    `validate` via must_ask whenever a recommendation can't be proven vendor-free.
    """
    flags: set = set()
    repo_e = {etld1(h) for h in repo_hosts if h}
    # layer 1 — a cited source host not already used by the repo ⇒ new vendor
    for f in cited:
        e = etld1(f.source_url)
        if e and e not in repo_e and e not in OFFICIAL_DOCS_ALLOWLIST:
            flags.add("new_vendor")
    # layer 2 — a known-SaaS-vendor name in the recommendation prose
    prose = _norm(recommended_approach)
    for v in KNOWN_VENDORS:
        if re.search(rf"\b{re.escape(v)}\b", prose):
            flags.add("new_vendor")
            break
    if any(t in prose for t in _SECURITY_TERMS):
        flags.add("security_boundary")
    return flags


def validate(
    result: ResearchResult,
    fetched: dict,
    *,
    entail_fn: EntailFn,
    now_iso: str,
    repo_hosts: Iterable[str] = (),
    allowlist: frozenset = OFFICIAL_DOCS_ALLOWLIST,
    freshness_months: int = 18,
) -> ValidatedResearch:
    out = ValidatedResearch()

    # 1) per-finding gates
    stage1: list[Finding] = []
    for f in result.findings or []:
        ok, reason = _finding_survives(
            f, fetched, entail_fn, now_iso, allowlist, freshness_months)
        (stage1.append(f) if ok else out.dropped.append((f.id, reason)))

    # 2) cross-check: drop uncorroborated limit/constraint findings
    survivors: list[Finding] = []
    for f in stage1:
        if f.kind in _DROP_IF_UNCORROBORATED and not _is_corroborated(f, stage1):
            out.dropped.append((f.id, "cross-check: no independent corroborating source"))
        else:
            survivors.append(f)
    out.findings = survivors

    # 3) recommendation gate (two parts) — fail closed to ASK
    rec = (result.recommended_approach or "").strip()
    cited = [f for f in survivors if f.id in (result.recommended_from_finding_ids or [])]
    want = set(result.recommended_from_finding_ids or [])
    all_cited_survived = bool(want) and want <= {f.id for f in survivors}
    has_corroborated_bp = any(
        f.kind == "best_practice" and _is_corroborated(f, survivors) for f in cited)
    part_a = all_cited_survived and has_corroborated_bp
    support = "\n".join(f"{f.claim} — {f.quote}" for f in cited)
    part_b = bool(rec) and bool(cited) and entail_fn(support, rec)

    if rec and part_a and part_b:
        out.recommended_approach = rec
        out.recommendation_valid = True
    else:
        out.recommendation_valid = False
        out.recommended_approach = None
        out.must_ask = True   # fail-closed: surface a question, never invent

    # 4) thresholds (code-derived ∪ model) — any flag ⇒ must surface the choice
    flags = detect_new_vendor(rec, cited, repo_hosts)
    flags |= {str(x) for x in (result.crosses_threshold or [])}
    out.crosses_threshold = sorted(flags)
    if flags:
        out.must_ask = True

    return out


__all__ = ["validate", "detect_new_vendor", "EntailFn"]
