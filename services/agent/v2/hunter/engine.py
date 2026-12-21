"""v2/hunter/engine.py — the bug-hunt engine (scan → skeptical-triage → PROVE).

The moat is NOT the scanner — it's the PROOF stage. Every AI bug-hunter drowns
its user in false positives ("AI slop"); this one surfaces ONLY findings it has
PROVEN with a red→green reproduction (the exact behavioral_redgreen mechanism
Squad already ships). Spike (2026-07-26) validated the chain end-to-end on a real
repo (pallets/click: localized a real `if fg:` truthiness bug, 38 red @ parent →
100 green @ fix).

Design (mirrors behavioral_redgreen): the pure core here — the orchestration and
the two invariants — takes INJECTED async stages, so it is unit-testable without
atlas, an LLM, or a worktree. The real stages (atlas candidate retrieval,
`_llm_structured_call` triage, `behavioral_redgreen.prove_red_green`) are wired
by the caller. Never raises into the command; a stage failure drops that
candidate, never the whole hunt.

Two invariants, both "nothing surfaces unless earned":
  * skeptical triage — a candidate the adversarial pass MAJORITY-refutes is a
    false positive and is dropped before we ever spend a prove run on it.
  * prove-or-discard — a survivor is surfaced ONLY if its reproduction goes
    red→green (CONFIRMED). green→green / red→red / errored → discarded.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Awaitable, Callable, Optional

from observability.logging import get_logger

_log = get_logger("squadcode.hunter")

CONFIRMED = "confirmed"        # reproduction went red→green — surfaced
REFUTED = "refuted"            # triage killed it as a false positive
UNPROVEN = "unproven"          # survived triage but no red→green — discarded


@dataclass
class Candidate:
    """A suspected bug the scan localized."""
    file: str
    symbol: str                 # function / class / route it lives in
    hypothesis: str             # the suspected bug + root cause, in words
    severity: str = "medium"    # low | medium | high | critical


@dataclass
class Finding:
    """A PROVEN bug — the only thing a hunt ever surfaces to the customer."""
    candidate: Candidate
    proof: str                  # red→green evidence (test path + the delta)
    severity: str = "medium"
    fix_hint: str = ""


@dataclass
class HuntReport:
    findings: list[Finding] = field(default_factory=list)   # PROVEN only
    scanned: int = 0
    triaged_out: int = 0        # killed by skeptical triage (FPs)
    unproven: int = 0           # survived triage, failed the proof — discarded
    errors: int = 0
    budget_stopped: bool = False  # hit the per-hunt time/cost cap → finalized early


# ── the two invariants (pure, unit-tested) ───────────────────────────────────

def survives_triage(verdict: dict) -> bool:
    """LENIENT pre-filter (2026-07-28 tuning). PROVE (red↔green) is the real
    gate — it can't be fooled — so triage should only drop candidates it is
    CONFIDENT are not bugs, and let everything else through to prove. Dropping a
    real bug here is unrecoverable; a false keep just costs one prove run.
    So: drop ONLY when the model explicitly says `plausible=false`, or when it
    UNANIMOUSLY refutes (refute==total, total≥2). A bare majority no longer
    kills (that was too aggressive — it dropped the real bug in the 07c909f
    validation, 4/5 triaged out, 0 proven)."""
    if not isinstance(verdict, dict):
        return False
    if verdict.get("plausible") is False:
        return False
    total = int(verdict.get("total_votes") or 0)
    refute = int(verdict.get("refute_votes") or 0)
    if total >= 2 and refute >= total:         # unanimous refute only
        return False
    return True


def is_proven(proof: dict) -> bool:
    """True ONLY on a red↔green DELTA a focused test flips across the two SHAs:
    `red_green` (a fix confirmed — repo hunt / benchmark) OR `green_red` (a
    regression the PR introduced — `/hunter pr`). green→green / red→red /
    inconclusive / error / missing are NOT proven → discarded."""
    if not isinstance(proof, dict):
        return False
    return bool(proof.get("proven")) and (
        proof.get("verdict") in ("red_green", "green_red"))


# ── orchestration (injected stages → unit-testable) ──────────────────────────

ScanFn = Callable[[], Awaitable[list[Candidate]]]
TriageFn = Callable[[Candidate], Awaitable[dict]]
ProveFn = Callable[[Candidate], Awaitable[dict]]


async def run_hunt(
    *,
    scan: ScanFn,
    triage: TriageFn,
    prove: ProveFn,
    max_candidates: int = 25,
    time_budget_s: Optional[float] = None,
    on_finding: Optional[Callable[[Finding], Awaitable[None]]] = None,
) -> HuntReport:
    """Run scan → triage → prove and return ONLY proven findings. Never raises;
    a per-candidate failure drops that candidate and is counted, never the hunt.

    `time_budget_s` is a per-hunt COST CAP: prove (a model test-gen + two
    worktree test runs per candidate) is the expensive part, so once the wall
    clock crosses the budget we stop taking NEW candidates and finalize with
    whatever proved so far. Deterministic + billing-agnostic — a dollar-precise
    cap can wire into cost.meter later; this bounds the blast radius today."""
    import time as _time  # noqa: PLC0415
    _start = _time.monotonic()
    report = HuntReport()
    try:
        candidates = list(await scan())
    except Exception as e:  # noqa: BLE001
        _log.warning("hunter_scan_failed", error=str(e)[:200])
        return report
    candidates = candidates[:max_candidates]
    report.scanned = len(candidates)

    for c in candidates:
        if time_budget_s is not None and (_time.monotonic() - _start) > time_budget_s:
            report.budget_stopped = True
            _log.info("hunter_budget_stop", spent_s=round(_time.monotonic() - _start, 1),
                      budget_s=time_budget_s, proven=len(report.findings))
            break
        try:
            verdict = await triage(c)
        except Exception as e:  # noqa: BLE001
            _log.warning("hunter_triage_failed", file=c.file, error=str(e)[:160])
            report.errors += 1
            continue
        if not survives_triage(verdict):
            report.triaged_out += 1
            continue
        try:
            proof = await prove(c)
        except Exception as e:  # noqa: BLE001
            _log.warning("hunter_prove_failed", file=c.file, error=str(e)[:160])
            report.errors += 1
            continue
        if not is_proven(proof):
            report.unproven += 1
            continue
        finding = Finding(
            candidate=c,
            proof=str(proof.get("detail") or ""),
            severity=c.severity,
            fix_hint=str(proof.get("fix_hint") or ""),
        )
        report.findings.append(finding)
        if on_finding is not None:
            try:
                await on_finding(finding)
            except Exception as e:  # noqa: BLE001
                _log.warning("hunter_on_finding_failed", error=str(e)[:160])
    _log.info("hunter_report", scanned=report.scanned,
              proven=len(report.findings), triaged_out=report.triaged_out,
              unproven=report.unproven, errors=report.errors)
    return report


def summarize(report: HuntReport) -> str:
    """A short, honest customer-facing summary — proven count first, and an
    explicit note that unproven/FP candidates were dropped (no slop)."""
    n = len(report.findings)
    if n == 0:
        return (f"🎯 Hunt done — scanned {report.scanned} spot(s), "
                f"0 PROVEN bugs (dropped {report.triaged_out} false-positive "
                f"lead(s) + {report.unproven} unproven). Nothing to fix.")
    lines = [f"🎯 {n} PROVEN bug(s) (each with a red→green reproduction):"]
    for i, f in enumerate(report.findings, 1):
        lines.append(f"{i}. [{f.severity}] {f.candidate.symbol} — "
                     f"{f.candidate.hypothesis[:120]}")
    lines.append(f"_(dropped {report.triaged_out} FP + {report.unproven} "
                 f"unproven — proven only.)_")
    return "\n".join(lines)
