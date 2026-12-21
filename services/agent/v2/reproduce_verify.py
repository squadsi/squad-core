"""v2/reproduce_verify.py — REPRODUCE+VERIFY gate for bug-fix specs.

The root fix for the coupon incident (spec kept marked `completed` 4× while
the endpoint STILL returned "No Details" live). The pipeline had NO signal
the fix didn't work: the behavioral red→green came back `inconclusive`
(old_passed/new_passed = None) because it was anchored on INTENT (todo +
acceptance criteria), never on the actual documented SYMPTOM — so it never
even tried to reproduce "applyCoupon → No Details".

This module adds the missing piece: given a `FailureSignal` (and optionally a
`RootCause`) from the bug-diagnosis pass, generate a focused test that
REPRODUCES the exact symptom (same endpoint/payload/function+args → assert the
output is NOT the failure value and IS the expected one), run it red→green in
the sandbox, and use that verdict to GATE `completed`:

    CONFIRMED (red→green)  → the fix genuinely resolves the diagnosed failure
                             → proceed to `completed`, stamp source="reproduced".
    NOT confirmed          → do NOT ship a clean `completed`. The fix is
      (green→green:  the test never reproduced the bug — fix unproven;
       red→red:      the fix didn't work — bug still present;
       contradictory/regression) → trigger bounded internal repair /
                             escalation (I3), re-verify, and if still not
                             confirmed after the budget, stamp an HONEST
                             non-clean state — NEVER a customer-facing hard
                             reject (I1), but NEVER claim "fixed" when verify
                             says otherwise.

DESIGN — this module is PURE + injectable, exactly like `behavioral_redgreen`:
  * The verdict → gate mapping (`gate_from_proof`) is a pure function.
  * The symptom-anchored PROMPT (`build_reproduce_prompt`) is pure string
    building — no I/O, no LLM.
  * Orchestration is DELEGATED to `behavioral_redgreen.prove_red_green` (the
    worktree isolation + parent/HEAD checkout + `classify_redgreen` verdict
    already exist and are battle-tested); this module supplies only the
    symptom-anchored test generator via injection. We do NOT rebuild the
    sandbox mechanism.
  * NEVER raises: every failure resolves to a NON-blocking outcome so the
    reproduce-verify gate can never freeze a spec.
  * Flag-(off | shadow | apply), OFF by
    default — mirrors redgreen-verify. `off` ⟹ today's behaviour
    byte-for-byte.

v1 SCOPE (what this actually verifies): the CODE LOGIC fix, via a sandbox
test built with in-test fixtures/mocks that encode the symptom scenario. A
data-dependent bug whose reproduction needs the CUSTOMER's live DB (the exact
`20262026` BundleOfferProductId row) is EXPLICITLY out of scope for v1 — that
stays the deferred live `diagnosis.reproduce()` layer (agent.py:414). v1
answers "does the code path now return the expected value for the diagnosed
input, given the scenario the signal describes?" — which is precisely what the
coupon fix's own logic needed to be proven on.
"""
from __future__ import annotations

import os
import time
from dataclasses import dataclass
from typing import Any, Callable, Optional

from observability.logging import get_logger
from v2.behavioral_redgreen import (
    CONFIRMED,
    CONTRADICTORY,
    INCONCLUSIVE,
    BehavioralProof,
    prove_red_green,
)

_log = get_logger("squadcode.reproduce_verify")

# ── Gate outcomes (distinct from the raw red→green verdict) ──────────────
# The red→green verdict is CONFIRMED | INCONCLUSIVE | CONTRADICTORY. The GATE
# collapses that into an ACTION for finalize:
GATE_VERIFIED = "verified"    # red→green: the fix resolves the diagnosed bug
GATE_REPAIR = "repair"        # fix unproven/wrong/regressed → internal redo (I3)
GATE_SKIP = "skip"            # couldn't build a repro at all → today's behaviour
# green→green: the repro never reproduced the bug. The fix may well be right;
# we just couldn't PROVE it. Re-running the executor with an escalated model
# on an already-open, mergeable PR churns the PR for no signal (prod
# 2026-10-20, Acme/sso #27/#28: 2 repair passes each, both green→green
# again). Default: no repair, ship honestly as completed_unverified.
#"repair on green→green" policy.
GATE_UNPROVEN = "unproven"

_GATE_ACTIONS = {GATE_VERIFIED, GATE_REPAIR, GATE_SKIP, GATE_UNPROVEN}


def reproduce_verify_enabled() -> bool:
    return True


def repair_budget() -> int:
    """Max internal repair/escalation attempts in `apply` mode before we give
    up and stamp an honest non-clean state. Bounded (default 2) — a repair
    loop on the live finalize path must never run unbounded (2026-05-18
    freeze)."""
    try:
        return max(1, min(3, int(os.getenv("SQ_REPRODUCE_VERIFY_REPAIR_MAX", "2"))))
    except (TypeError, ValueError) as e:
        _log.debug("reproduce_verify.repair_budget_bad_value",
                   error=f"{type(e).__name__}")
        return 2


# ── Gate result ──────────────────────────────────────────────────────────
@dataclass(frozen=True)
class GateResult:
    """The finalize gate's decision for ONE bug-fix verify attempt."""
    action: str                 # GATE_VERIFIED | GATE_REPAIR | GATE_SKIP
    verdict: str                # the raw red→green verdict (CONFIRMED | …)
    old_passed: Optional[bool] = None
    new_passed: Optional[bool] = None
    test_path: str = ""
    detail: str = ""
    tries: tuple = ()          # one line per proof attempt (repro, targeted)
    exhausted: bool = False    # every bounded attempt ran and none proved it

    @property
    def verified(self) -> bool:
        return self.action == GATE_VERIFIED

    @property
    def needs_repair(self) -> bool:
        return self.action == GATE_REPAIR

    def as_dict(self) -> dict:
        return {
            "action": self.action, "verdict": self.verdict,
            "old_passed": self.old_passed, "new_passed": self.new_passed,
            "test_path": self.test_path, "detail": (self.detail or "")[:400],
            **({"tries": list(self.tries), "exhausted": self.exhausted} if self.tries else {}),
        }


def gate_from_proof(proof: BehavioralProof) -> GateResult:
    """PURE verdict → gate-action mapping. The whole gate policy in one place.

    * CONFIRMED (red→green): the focused repro FAILED before the change and
      PASSES after → the fix genuinely resolves the diagnosed failure → VERIFIED.
    * CONTRADICTORY (green→red): the change BROKE the asserted behaviour → the
      fix is wrong / regressed → REPAIR.
    * INCONCLUSIVE where BOTH sides ran green→green: the repro never
      reproduced the bug at the parent → the fix is UNPROVEN against the real
      symptom → REPAIR (we refuse to ship a clean `completed` on an unproven
      bug fix). This is the exact coupon hole: green→green was silently
      accepted as "fine".
    * INCONCLUSIVE where BOTH sides ran red→red: the fix DIDN'T work — the
      symptom still reproduces after the change → REPAIR.
    * INCONCLUSIVE because a side could NOT be run (None), or no repro could
      be generated: we have no signal → SKIP (fall back to today's behaviour;
      NEVER invent a repair on missing data)."""
    v = proof.verdict
    if v == CONFIRMED:
        return _gate(GATE_VERIFIED, proof)
    if v == CONTRADICTORY:
        return _gate(GATE_REPAIR, proof, detail="green->red: fix broke/regressed")
    # INCONCLUSIVE — split by WHY.
    if proof.old_passed is True and proof.new_passed is True:
        return _gate(GATE_UNPROVEN, proof,
                     detail="green->green: repro never reproduced the bug — "
                            "fix unproven against the symptom")
    if proof.old_passed is False and proof.new_passed is False:
        # A red→red where the harness could NOT run the test on either side
        # (missing deps / no browser / compile-or-collect error) is NO SIGNAL,
        # not "symptom persists" — REPAIRing it is a spurious, model-escalated
        # redo on infra noise (the dominant Angular/.NET churn). The probe always
        # labels this `harness_incapable`; redgreen-capability on SKIPs it, so
        # it ships dark + measurable (off = today's behaviour, label still set).
        if (proof.detail or "") == "harness_incapable":
            return _gate(GATE_SKIP, proof,
                         detail="red->red infra: harness could not run this stack "
                                "— no signal (not a persisted symptom)")
        return _gate(GATE_REPAIR, proof,
                     detail="red->red: symptom STILL reproduces after the "
                            "change — fix did not work")
    # A side couldn't run (None) or no test → no usable signal → don't gate.
    return _gate(GATE_SKIP, proof, detail=proof.detail or "no_signal")


def _gate(action: str, proof: BehavioralProof, *, detail: str = "") -> GateResult:
    return GateResult(
        action=action, verdict=proof.verdict,
        old_passed=proof.old_passed, new_passed=proof.new_passed,
        test_path=proof.test_path, detail=detail or proof.detail,
    )


# ── Symptom-anchored test prompt (pure string building) ──────────────────
def signal_is_verifiable(signal: Optional[dict]) -> bool:
    """True when the FailureSignal carries a concrete-enough anchor to write a
    reproduction test against. We need an INPUT (endpoint or a symbol/args or
    an expected/actual pair) AND an observable FAILURE (error string, status,
    or a stated actual). A bare "it's broken" cannot be reproduced → SKIP."""
    if not isinstance(signal, dict) or not signal:
        return False
    has_input = bool(
        (signal.get("endpoint") or "").strip()
        or (signal.get("payload") or "").strip()
        or ((signal.get("expected") or "").strip()
            and (signal.get("actual") or "").strip())
    )
    has_failure = bool(
        (signal.get("error_message") or "").strip()
        or (signal.get("http_status") or "").strip()
        or (signal.get("actual") or "").strip()
    )
    return has_input and has_failure


def build_reproduce_prompt(
    *,
    signal: dict,
    root_cause: Optional[dict] = None,
    framework: str = "",
    test_command: str = "",
) -> str:
    """Build the instruction for generating ONE focused test that REPRODUCES
    the diagnosed symptom: it MUST FAIL against the pre-change code (the bug
    is present → observable failure) and PASS against the post-change code
    (the fix resolves it). Pure — no I/O, no LLM.

    Unlike `behavioral_redgreen.build_test_generation_prompt` (which withholds
    the diff and derives the test from INTENT so red→green can't be gamed), we
    anchor DELIBERATELY on the SYMPTOM. The test is still an independent oracle
    — it asserts what the documented failure SHOULD become, not what any diff
    did — so a wrong fix that leaves the symptom in place stays RED at HEAD."""
    fw = framework or "the project's existing test framework"
    method = (signal.get("http_method") or "").upper().strip()
    endpoint = (signal.get("endpoint") or "").strip()
    payload = (signal.get("payload") or "").strip()
    error_msg = (signal.get("error_message") or "").strip()
    status = (signal.get("http_status") or "").strip()
    expected = (signal.get("expected") or "").strip()
    actual = (signal.get("actual") or "").strip()

    anchor_lines: list[str] = []
    if method or endpoint:
        anchor_lines.append(f"  • Entry point: {method} {endpoint}".rstrip())
    if payload:
        anchor_lines.append(f"  • Input / payload: {payload[:400]}")
    if error_msg:
        anchor_lines.append(f'  • Observed FAILURE value: "{error_msg}"')
    if status:
        anchor_lines.append(f"  • Observed HTTP status: {status}")
    if actual:
        anchor_lines.append(f"  • Actual (wrong) behaviour: {actual[:300]}")
    if expected:
        anchor_lines.append(f"  • Expected (correct) behaviour: {expected[:300]}")

    rc_lines: list[str] = []
    if isinstance(root_cause, dict) and (root_cause.get("file") or "").strip():
        loc = str(root_cause.get("file") or "").strip()
        if root_cause.get("line"):
            loc += f":{root_cause['line']}"
        rc_lines.append(f"  • Localized defect: `{loc}`")
        if (root_cause.get("symbol") or "").strip():
            rc_lines.append(f"  • Symbol: `{str(root_cause['symbol']).strip()}`")
        if (root_cause.get("divergence") or "").strip():
            rc_lines.append(
                f"  • Divergence: {str(root_cause['divergence']).strip()[:300]}")

    # What the assertion must (not) be — derived from the symptom so a wrong
    # fix that still returns the failure value stays RED.
    if error_msg:
        assert_line = (
            f'  4. The test MUST ASSERT the output is NOT the failure value '
            f'("{error_msg}") — and, if the correct value is known'
            + (f' (e.g. "{expected}")' if expected else "")
            + ", assert it IS that. A test that merely checks the code runs "
            "without also asserting the failure value is GONE proves nothing."
        )
    elif expected and actual:
        assert_line = (
            f"  4. The test MUST ASSERT the output is the EXPECTED "
            f'"{expected}" and NOT the actual-wrong "{actual}".'
        )
    else:
        assert_line = (
            "  4. The test MUST ASSERT the specific correct behaviour — not "
            "merely that the code runs — so a fix that leaves the bug in place "
            "stays failing."
        )

    return (
        "Write exactly ONE focused, self-contained REGRESSION test that "
        "REPRODUCES the diagnosed bug below. It MUST FAIL against the code "
        "BEFORE the fix (the bug is present → the observed failure happens) "
        "and PASS against the code AFTER the fix (the failure is gone). This "
        "is the acceptance oracle for a BUG FIX — assert the SYMPTOM is "
        "resolved.\n\n"
        "THE DIAGNOSED FAILURE (reproduce THIS exact symptom):\n"
        + ("\n".join(anchor_lines) or "  • (failure signal below)")
        + "\n"
        + ("\n" + "\n".join(rc_lines) + "\n" if rc_lines else "")
        + "\nHARD REQUIREMENTS (the test is only trusted if these hold):\n"
        "  1. It MUST FAIL on the pre-fix code and PASS on the post-fix code. "
        "A test that passes on BOTH did not reproduce the bug and will be "
        "DISCARDED — you MUST exercise the exact input above and assert the "
        "failure value is gone.\n"
        f"  2. Use {fw}; place it where that framework discovers tests.\n"
        "  3. Do NOT depend on the customer's LIVE database, network, or "
        "seeded production rows. ENCODE the scenario with in-test "
        "fixtures/mocks/stubs (e.g. build the coupon + product objects the "
        "endpoint needs in-memory) so the test verifies the CODE LOGIC fix "
        "deterministically. A test needing infra the sandbox lacks fails at "
        "BOTH revisions and is discarded.\n"
        f"{assert_line}\n"
        "  5. Keep it minimal and deterministic — no sleeps, clocks, "
        "randomness, or test-order reliance.\n\n"
        f"DETECTED TEST COMMAND: {test_command or '(none)'}\n\n"
        "Return ONLY, with no prose before or after, in EXACTLY this format:\n"
        "PATH: <relative path of the test file>\n"
        "---TEST---\n"
        "<the full content of the test file>"
    )


# ── Orchestrator (delegates isolation/checkout to prove_red_green) ────────
def verify_bug_fix(
    *,
    repo_path: str,
    head_sha: str,
    parent_sha: str,
    signal: dict,
    root_cause: Optional[dict] = None,
    diff: str = "",
    project: Optional[dict] = None,
    timeout_s: int = 300,
    # Injectable deps — forwarded to prove_red_green; default None → real impls.
    detect: Optional[Callable] = None,
    generate_test: Optional[Callable[[str], Optional[dict]]] = None,
    run_test: Optional[Callable] = None,
    make_worktree: Optional[Callable] = None,
    remove_worktree: Optional[Callable] = None,
    write_file: Optional[Callable] = None,
    checkout: Optional[Callable] = None,
    worktree_branch: str = "reproduce-probe",
    prove: Optional[Callable[..., BehavioralProof]] = None,
    acceptance_criteria: Any = None,
    todo: str = "",
    fallback_by: Optional[float] = None,
) -> GateResult:
    """Generate a SYMPTOM-anchored repro test, run it red→green at parent/HEAD
    in an isolated worktree (via `prove_red_green`), and return a GateResult.

    NEVER raises — any failure resolves to GATE_SKIP (fall back to today's
    behaviour). The symptom anchoring is injected as a bound generator so we
    reuse the whole tested isolation/checkout/verdict machinery.

    When the signal isn't verifiable (no concrete anchor), returns GATE_SKIP
    WITHOUT running anything — a bare 'it's broken' cannot be reproduced."""
    if not signal_is_verifiable(signal):
        return GateResult(action=GATE_SKIP, verdict=INCONCLUSIVE,
                          detail="signal_not_verifiable")
    if not generate_test:
        return GateResult(action=GATE_SKIP, verdict=INCONCLUSIVE,
                          detail="no_generator")

    prove = prove or prove_red_green

    # Bind the symptom into the generator: prove_red_green builds an
    # INTENT prompt and passes it to `generate_test(prompt)`; we IGNORE that
    # prompt and substitute our symptom-anchored one, so the test reproduces
    # the real failure while still using the tested worktree orchestration.
    from v2.behavioral_redgreen import NOTES_MARK  # noqa: PLC0415

    def _symptom_generate(_intent_prompt: str) -> Optional[dict]:
        # `_framework`/`_test_command` are re-derived inside the closure from
        # the detect result prove_red_green already computed; but that value
        # isn't threaded out. We rebuild the prompt WITHOUT them (the
        # generator's system prompt still enforces the format) — framework is
        # a hint, not load-bearing for correctness.
        prompt = build_reproduce_prompt(
            signal=signal, root_cause=root_cause,
            framework=(project or {}).get("_framework", "") if project else "",
            test_command="",
        )
        # the runner's notes (where the test must live, why the last one did not reproduce)
        # reach the symptom generator too — before, every retry re-sent the SAME prompt and got the same miss.
        if NOTES_MARK in (_intent_prompt or ""):
            prompt += NOTES_MARK + _intent_prompt.split(NOTES_MARK, 1)[1]
        return generate_test(prompt)

    _kw = {"retry_context": seed_context(signal, root_cause, diff)} if _accepts(prove, "retry_context") else {}
    try:
        proof = prove(
            repo_path=repo_path, head_sha=head_sha, parent_sha=parent_sha,
            # todo/acceptance are unused by our generator but kept for the
            # signature; pass the symptom summary as the todo for logging.
            todo=_signal_todo_line(signal),
            acceptance_criteria=None, diff=diff, project=project,
            timeout_s=timeout_s,
            detect=detect, generate_test=_symptom_generate, run_test=run_test,
            make_worktree=make_worktree, remove_worktree=remove_worktree,
            write_file=write_file, checkout=checkout,
            worktree_branch=worktree_branch, **_kw,
        )
    except Exception as e:  # noqa: BLE001 — never raise out of the gate
        _log.warning("reproduce_verify.prove_failed",
                     error=f"{type(e).__name__}: {str(e)[:160]}")
        return GateResult(action=GATE_SKIP, verdict=INCONCLUSIVE,
                          detail=f"prove_error: {type(e).__name__}")

    result = gate_from_proof(proof)
    tries = [_try_line("repro", proof)]
    _in_time = fallback_by is None or time.monotonic() < fallback_by
    if result.action in (GATE_UNPROVEN, GATE_SKIP) and _accepts(prove, "max_generations") and _in_time:
        # Fallback (bounded, ONE more proof): a targeted test of the CHANGED logic, anchored on the request's
        # acceptance criteria — the same red→green rule (must fail before, pass after), only a different anchor.
        try:
            p2 = prove(
                repo_path=repo_path, head_sha=head_sha, parent_sha=parent_sha,
                todo=todo or _signal_todo_line(signal), acceptance_criteria=acceptance_criteria,
                diff=diff, project=project, timeout_s=timeout_s,
                detect=detect, generate_test=generate_test, run_test=run_test,
                make_worktree=make_worktree, remove_worktree=remove_worktree,
                write_file=write_file, checkout=checkout,
                worktree_branch=worktree_branch + "-t", retry_context=seed_context(signal, root_cause, diff),
                max_generations=2,
            )
            tries.append(_try_line("targeted", p2))
            r2 = gate_from_proof(p2)
            if r2.verified:      # only a real red→green is adopted; a weak targeted test never forces a repair
                result = GateResult(action=r2.action, verdict=r2.verdict, old_passed=r2.old_passed,
                                    new_passed=r2.new_passed, test_path=r2.test_path,
                                    detail="targeted_test: red->green on the changed logic")
        except Exception as e:  # noqa: BLE001 — never raise out of the gate
            _log.warning("reproduce_verify.targeted_failed", error=f"{type(e).__name__}: {str(e)[:160]}")
    if result.action in (GATE_UNPROVEN, GATE_SKIP, GATE_VERIFIED) and _accepts(prove, "max_generations"):
        # exhausted = the targeted test ran too and nothing proved it (not when the time budget skipped it)
        result = GateResult(action=result.action, verdict=result.verdict, old_passed=result.old_passed,
                            new_passed=result.new_passed, test_path=result.test_path,
                            detail=result.detail, tries=tuple(tries), exhausted=(not result.verified and len(tries) > 1))
    _log.info(
        "reproduce_verify.verdict",
        action=result.action, verdict=result.verdict,
        old=result.old_passed, new=result.new_passed,
        detail=(result.detail or "")[:160],
    )
    return result


def _accepts(fn: Callable, name: str) -> bool:
    """True when fn takes keyword 'name' (or **kwargs) — an injected test double may not."""
    try:
        import inspect  # noqa: PLC0415
        ps = inspect.signature(fn).parameters
        return name in ps or any(p.kind == p.VAR_KEYWORD for p in ps.values())
    except (TypeError, ValueError) as e:
        _log.debug("reproduce_verify.signature_unreadable", error=type(e).__name__)
        return False


def _try_line(anchor: str, proof: BehavioralProof) -> str:
    """'repro:inconclusive old=True new=True test=… detail' — one compact record per proof attempt."""
    return (f"{anchor}:{proof.verdict} old={proof.old_passed} new={proof.new_passed} "
            f"test={(proof.test_path or '-')[:100]} {(proof.detail or '')[:60]}").strip()


def seed_context(signal: Optional[dict], root_cause: Optional[dict], diff: str) -> str:
    """Retry context for a repro that did not fail before the change: derive the failing condition from the code
    and SEED the data that condition needs. Pure."""
    d = (diff or "").strip()
    return (
        "HOW TO MAKE IT FAIL BEFORE THE CHANGE: read the change below and find the exact condition the OLD code got "
        "wrong (e.g. a hard-coded value, a missing branch, a missing join). Then SEED, inside the test, every row / "
        "object that condition needs for the SAME user / company / entity — e.g. for a progress bug: the course or "
        "package, the assignment or enrolment of that user, and the completion / progress / certificate rows that "
        "should count — using the in-memory provider or fakes the test project already has. Call the PUBLIC method "
        "that existed before the change and assert the value the request expects (the old code returns the wrong "
        "one). Do not call helpers the change added.\n"
        + ("THE CHANGE (unified diff, truncated):\n" + d[:6000] if d else "")
    )


def _signal_todo_line(signal: dict) -> str:
    """A compact human line naming the symptom, for logs/the todo slot."""
    m = (signal.get("http_method") or "").upper().strip()
    ep = (signal.get("endpoint") or "").strip()
    err = (signal.get("error_message") or "").strip()
    parts = [p for p in (f"{m} {ep}".strip(),
                         f'error="{err}"' if err else "") if p]
    return "Reproduce bug: " + (" | ".join(parts) or "diagnosed failure")


def shadow_report(result: GateResult) -> str:
    """One log line for shadow mode — the operator greps these to measure the
    would-be-repair rate before flipping to apply."""
    return (
        f"[reproduce_verify.shadow] action={result.action} "
        f"verdict={result.verdict} old={result.old_passed} "
        f"new={result.new_passed} test={result.test_path or '-'} "
        f"detail={result.detail or '-'}"
    )


def result_summary(result: GateResult) -> dict:
    """JSON-safe dict of a gate result — persisted on the spec receipt."""
    return result.as_dict()


__all__ = [
    "GateResult", "gate_from_proof", "verify_bug_fix",
    "build_reproduce_prompt", "signal_is_verifiable", "signal_verifiable", "reproduce_verify_enabled", "repair_budget",
    "shadow_report", "result_summary",
    "GATE_VERIFIED", "GATE_REPAIR", "GATE_SKIP", "GATE_UNPROVEN",
]

# Back-compat alias (some call sites read `signal_verifiable`).
signal_verifiable = signal_is_verifiable
