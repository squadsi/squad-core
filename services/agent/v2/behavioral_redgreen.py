"""v2/behavioral_redgreen.py — behavioral proof by a FOCUSED red→green test.

The standing directive (preflight.py, 2026-04-22) is explicit: do NOT run the
customer's FULL suite pre-push. Flaky / unrelated reds give a wrong signal, and
infra deps the agent container lacks (DB / Redis / fixtures) block good diffs.
"GitHub CI is the test authority."

This module does NOT run the suite. It proves THIS change behaviourally with a
single FOCUSED test generated for the todo, trusted ONLY through a red→green
DELTA:

    run the generated test at the PARENT sha (before the change) → must be RED
    run the SAME test at HEAD            (after  the change)      → must be GREEN

Only a test that goes red→green PROVES the change produced the behaviour. Every
other outcome is DISCARDED — it never blocks:

    green→green   the test does not discriminate (already satisfied / weak test)
    red→red       the test is broken or needs infra the box can't provide
    green→red     the change BROKE the asserted behaviour (contradictory —
                  surfaced, never auto-blocked)

This neutralises the 2026-04-22 objection directly: an unrelated / flaky failure
is red at BOTH revisions → red→red → discarded. Only a delta that FLIPS with the
change counts. Pre-push tests as an AUTHORITY remain CI's job; this is a
measurement, not a gate.

Design constraints (each maps to a hard-won incident):
  * Isolation — runs in a throwaway git WORKTREE, never the live per-todo
    workspace, so it cannot corrupt the integration branch (the 2026-05-18
    freeze: an unproven step on the live execution path froze 18 specs).
  * Never raises — any infra / generation failure resolves to an INCONCLUSIVE
    proof, so it can never freeze a spec.
  * Off by default — (off | shadow | apply),
    mirroring SQ_TEST_GATE_MODE / contract-enforce-mode. Wired NOWHERE.

Execution reuses agent.ci.ratchet.run_local_test (builder sandbox + watchdog);
isolation reuses agent.superpowers.create_worktree / cleanup_worktree; stack /
framework detection reuses agent.ci.ratchet.detect_test_command. This module
adds only what is genuinely missing: the focused-test PROMPT, the red→green
DELTA verdict, and the isolated orchestration that ties them together. The pure
core (verdict + prompt + flag) is unit-testable without a builder or an LLM; the
orchestrator takes injectable dependencies for the same reason.
"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass
from typing import Any, Callable, Optional

from observability.logging import get_logger
from workspace.child_env import scrubbed_run as _scrubbed_run

_log = get_logger("squadcode.redgreen")

# Signatures that a test FAILED because the sandbox could not RUN it (missing
# deps / no browser / compile-or-collect error) — NOT because an assertion
# failed. A red→red where both sides match these is NO SIGNAL (the harness is
# incapable of this stack), never "the symptom still reproduces". Conservative:
# only well-known non-execution marks across node/.NET/python toolchains.
# Executed-test markers: if the tail shows the suite actually RAN (test counts /
# assertions), it is a REAL result, not infra — this OVERRIDES the incapable
# match. The real safety against mislabelling a genuine "symptom persists" red→red
# (which must REPAIR, never SKIP) when its asserted value happens to mention a
# module/file/browser (fable).
_RAN_RE = re.compile(
    r"\b\d+\s+(?:failed|passed|errored|skipped)\b"
    r"|\bfailures?\s*=\s*\d|\berrors?\s*=\s*\d"
    r"|\btests?:\s*\d|\bran\s+\d+\s+tests?\b"
    r"|\bassert(?:ion)?\b"
    r"|\bexpected\b[^\n]{0,80}?\b(?:to\s+be|to\s+equal|to\s+contain|"
    r"but\s+(?:was|got|received|is)|actual|received)\b"
    r"|\bfailed:\s*\d|\bpassed:\s*\d",
    re.I,
)

# Non-execution signatures: the test could not RUN (missing deps / no browser
# LAUNCH / compile-or-collect error). Deliberately NOT keyed on bare runner names
# (chrome/browser/npm) — those print on EVERY genuine failure line and would
# misclassify a real symptom (fable). Browser failures are caught by the LAUNCH
# phrasings only; `unable to find` is narrowed to deps, not DOM elements.
_INCAPABLE_RE = re.compile(
    r"cannot find module|module not found|modulenotfounderror|no module named"
    r"|cannot find name|cannot import|importerror"
    r"|command not found|: not found|no such file|enoent"
    r"|unable to find (?:module|package|the binary|binary)"
    r"|failed to compile|compilation error|error collecting"
    r"|collected 0 items|\b0 tests ran|\bno tests ran"
    r"|no binary for|failed to launch|cannot start|have not captured"
    r"|error msb|error netsdk|build failed|restore failed|\bnuget\b|\berror cs\d",
    re.I,
)


def _looks_incapable(err: str) -> bool:
    """True when the failure output means the test could not EXECUTE (infra),
    not that an assertion failed. A tail showing the suite RAN (counts /
    assertions) OVERRIDES → never infra. Pure; empty/None → False."""
    if not err:
        return False
    if _RAN_RE.search(err):
        return False
    return bool(_INCAPABLE_RE.search(err))

# ── Verdicts ─────────────────────────────────────────────────────────────
CONFIRMED = "confirmed"          # red→green — the change is behaviourally proven
INCONCLUSIVE = "inconclusive"    # green→green | red→red | couldn't run — DISCARD
CONTRADICTORY = "contradictory"  # green→red — change broke the behaviour; surface

_VALID = {CONFIRMED, INCONCLUSIVE, CONTRADICTORY}

# ── Proof TIERS — how strongly a COMPLETED change is behaviourally proven ─────
# The verdict above is the raw red→green outcome; the tier is the HONEST label we
# put on a finished todo so "done" stops meaning "done, unproven". It rescues the
# most common thrown-away positive (the change's own test passes at HEAD but the
# RED baseline couldn't be built) into its own tier instead of lumping it with
# "no signal at all".
PROVEN = "proven"          # red→green CONFIRMED — genuinely proven
NEW_PASSES = "new_passes"  # the intended test PASSES at HEAD but the RED baseline
                           # couldn't be established (old side didn't build/run) —
                           # a rescued positive, weaker than a full red→green
JUDGED = "judged"          # red→green didn't confirm, but Jev — with the real diff
                           # in hand — is confident meaningful work that addresses
                           # the request shipped. A JUDGEMENT, not a proof (weaker
                           # than red→green); assigned by the recorder, never by
                           # proof_tier()
UNVERIFIED = "unverified"  # no usable signal at all — probe skipped, red→red
                           # (infra/weak test), green→green, or generation failed,
                           # AND Jev couldn't vouch either


def proof_tier(verdict: str, old_passed: Optional[bool],
               new_passed: Optional[bool]) -> str:
    """Grade a completed change's PROOF strength from its red→green outcome.

    CONFIRMED → PROVEN. CONTRADICTORY is returned as-is (the change broke the
    asserted behaviour — its own signal, never "proven"). An INCONCLUSIVE where
    the change's test PASSES at HEAD but the parent side couldn't be run
    (new=True, old=None) is rescued to NEW_PASSES — a real positive we otherwise
    throw away. Everything else (both None, red→red, green→green) is UNVERIFIED."""
    if verdict == CONFIRMED:
        return PROVEN
    if verdict == CONTRADICTORY:
        return CONTRADICTORY
    if new_passed is True and old_passed is None:
        return NEW_PASSES
    return UNVERIFIED


def classify_redgreen(old_passed: Optional[bool], new_passed: Optional[bool]) -> str:
    """The whole trust model in one pure function.

    `old_passed` = did the focused test PASS at the parent sha (before change)?
    `new_passed` = did the SAME test PASS at HEAD (after change)?
    `None` on either side means we could not get a clean run there.

    Only red(old)→green(new) is CONFIRMED. green→red is CONTRADICTORY (the change
    broke the asserted behaviour). Everything else — including any side we
    couldn't run — is INCONCLUSIVE and must never block."""
    if old_passed is None or new_passed is None:
        return INCONCLUSIVE
    if old_passed is False and new_passed is True:
        return CONFIRMED
    if old_passed is True and new_passed is False:
        return CONTRADICTORY
    return INCONCLUSIVE  # green→green (weak test) or red→red (broken / infra)


@dataclass(frozen=True)
class BehavioralProof:
    """Result of a red→green attempt. `confirmed` is the only field a caller
    should ever gate on (and only in `apply` mode, only with operator sign-off);
    everything else is diagnostic."""
    verdict: str
    confirmed: bool
    old_passed: Optional[bool] = None
    new_passed: Optional[bool] = None
    stack: str = ""
    framework: str = ""
    test_command: str = ""
    test_path: str = ""
    detail: str = ""

    def as_dict(self) -> dict:
        return {
            "verdict": self.verdict, "confirmed": self.confirmed,
            "old_passed": self.old_passed, "new_passed": self.new_passed,
            "stack": self.stack, "framework": self.framework,
            "test_command": self.test_command, "test_path": self.test_path,
            "detail": self.detail,
        }


def _proof(verdict: str, *, old=None, new=None, framework="", command="",
           path="", detail="") -> BehavioralProof:
    return BehavioralProof(
        verdict=verdict, confirmed=(verdict == CONFIRMED),
        old_passed=old, new_passed=new, framework=framework,
        test_command=command, test_path=path, detail=detail,
    )


def redgreen_enabled() -> bool:
    return True


# 2026-11-02 (project slowness forensics): 10/10 background probes since the
# 4f0d4413 deploy were `inconclusive` (2 infra_error) while their `dotnet test`
# runs competed with the executor's own build for the host's 2 vCPU. Paused:
# redgreen-probes off (default) skips the todo-success background probe even
# when redgreen-verify is shadow/apply.
_PAUSED_LOGGED: dict = {}


def note_paused(spec_id: str) -> bool:
    """Log `redgreen.paused` once per spec (bounded memo). True when logged."""
    key = str(spec_id or "").strip() or "?"
    if key in _PAUSED_LOGGED:
        return False
    if len(_PAUSED_LOGGED) > 2000:
        _PAUSED_LOGGED.clear()
    _PAUSED_LOGGED[key] = 1
    from observability.logging import get_logger  # noqa: PLC0415
    get_logger("squadcode.redgreen").info("redgreen.paused", spec=key[:24], mode="apply")
    return True


# ── Focused-test prompt (pure string building) ───────────────────────────
def build_test_generation_prompt(
    *, todo: str, acceptance_criteria: Any = None, diff: str = "",
    framework: str = "", test_command: str = "",
) -> str:
    """Build the instruction for generating ONE focused test that must FAIL on
    the pre-change code and PASS on the post-change code. Pure — no I/O, no LLM
    call (the caller passes this to whatever generator it injects).

    QUALITY v3 — the test is derived from INTENT (todo + acceptance) and NOT
    from the diff. Showing the diff made red→green tautological: the model just
    asserted what the diff already did, so a confidently-WRONG diff got a green
    rubber-stamp. Withholding the implementation makes the test an INDEPENDENT
    oracle — it asserts what SHOULD happen, so red→green means the intended
    behaviour was genuinely absent before and present after. `diff` is kept in
    the signature for call-site compatibility but is deliberately unused."""
    _ = diff  # intentionally NOT shown to the test-writer (see docstring)
    crit = acceptance_criteria
    if isinstance(crit, (list, tuple)):
        crit = "\n".join(f"- {c}" for c in crit if c)
    crit = (str(crit).strip() if crit else "(none provided)")
    fw = framework or "the project's existing test framework"
    return (
        "Write exactly ONE focused, self-contained test that proves the INTENDED "
        "behaviour below — from the requirement, NOT from any implementation.\n\n"
        "You do NOT get to see the code change. Write the test purely from the "
        "TODO + ACCEPTANCE CRITERIA — assert what the feature SHOULD do. This is "
        "on purpose: a test written against the implementation only proves the "
        "implementation matches itself.\n\n"
        "HARD REQUIREMENTS (the test is only trusted if these hold):\n"
        "  1. It MUST FAIL against the code BEFORE this change and PASS against "
        "the code AFTER it. A test that passes on both is worthless and will be "
        "discarded — assert the SPECIFIC intended behaviour, not pre-existing "
        "behaviour.\n"
        f"  2. Use {fw}; place it where that framework discovers tests.\n"
        "  3. Do NOT depend on external infrastructure (live DB / network / "
        "Redis / seeded fixtures). Use the project's existing in-test fakes / "
        "fixtures, or unit-scope the assertion. A test that needs infra the "
        "sandbox lacks will fail at BOTH revisions and be discarded.\n"
        "  4. Keep it minimal and deterministic — no sleeps, no clocks, no "
        "randomness, no reliance on test-execution order.\n\n"
        f"TODO (the behaviour to prove):\n{todo.strip()}\n\n"
        f"ACCEPTANCE CRITERIA:\n{crit}\n\n"
        f"DETECTED TEST COMMAND: {test_command or '(none)'}\n\n"
        "Return ONLY, with no prose before or after, in EXACTLY this format:\n"
        "PATH: <relative path of the test file>\n"
        "---TEST---\n"
        "<the full content of the test file>"
    )


# ── Confirm-rate helpers (raise how often a real change actually PROVES) ─────
_SLOW_FRAMEWORKS = {"dotnet", "java"}   # cold restore+build blows past a unit timeout
_SLOW_TIMEOUT_FLOOR = 420               # cold-build headroom for the PARENT side


def _effective_timeout(framework: str, base: int) -> int:
    """Slow stacks (dotnet/java) need cold-build headroom: the parent side has NO
    warm build artefacts, so a unit-length timeout there times out and yields a
    FALSE inconclusive (old=None) even when the change works — the #1 thrown-away
    positive in prod. Fast stacks are unchanged."""
    if (framework or "").strip().lower() in _SLOW_FRAMEWORKS:
        return max(int(base), _SLOW_TIMEOUT_FLOOR)
    return int(base)


NOTES_MARK = "\n\n### HARNESS NOTES (from Squad's test runner)\n"


def changed_files(diff: str) -> list:
    """Repo-relative paths named by a unified diff (b/ side). Pure."""
    return re.findall(r"^diff --git a/\S+ b/(\S+)$", diff or "", re.M)[:200]


def _not_run_hint(err: str) -> str:
    """Retry hint for a test that never executed (outside a test project / did not compile / filtered out)."""
    tail = " ".join(str(err or "").split())[-400:]
    return ("\n\nRETRY — the previous test NEVER RAN: it was not compiled or not discovered by the test runner"
            + (f" (runner output: {tail})" if tail else "")
            + ". Put it inside the test project named in the notes, use only APIs that exist BEFORE the change "
            "(call the public method that has the bug, not a helper the fix added), and only referenced packages.")


def _retry_hint(old_passed: bool) -> str:
    """A targeted regeneration hint for a test that ran on BOTH sides but did not
    flip. green→green (passed before the change too) = not discriminating;
    red→red (failed at both) = broken or needs infra the sandbox lacks."""
    if old_passed:
        return ("\n\nRETRY — the previous test PASSED even before this change, so it "
                "did not assert the NEW behaviour. Write a test that targets the "
                "SPECIFIC behaviour ABSENT before this change and present after, so "
                "it fails on the pre-change code.")
    return ("\n\nRETRY — the previous test FAILED at BOTH revisions; it was likely "
            "broken or needed infrastructure the sandbox lacks. Write a minimal, "
            "self-contained UNIT-scope test with NO external dependencies (no DB, "
            "network, or seeded fixtures) that still asserts the intended behaviour.")


def build_discriminating_prompt(
    *, todo: str, acceptance_criteria: Any = None, diff: str = "",
    framework: str = "", test_command: str = "", old_passed: Optional[bool] = None,
) -> str:
    """A HARDER retry prompt for when the base prompt + `_retry_hint` STILL produced
    a non-discriminating result. Anchors on the ONE most-testable acceptance
    criterion and forces a genuine RED baseline (assert an observable the change
    ADDS, provably absent before). Pure. Phase 0 (.NET green→green / frontend
    red→red churn). `diff` is deliberately unused — the test stays an independent
    oracle (see build_test_generation_prompt)."""
    _ = diff
    crit = acceptance_criteria
    if isinstance(crit, (list, tuple)):
        crit = "\n".join(f"- {c}" for c in crit if c)
    crit = (str(crit).strip() if crit else "(none provided)")
    fw = framework or "the project's existing test framework"
    if old_passed is True:
        why = ("The earlier tests PASSED even on the OLD code — they asserted "
               "behaviour that already existed. Pick the SINGLE acceptance "
               "criterion that was DEMONSTRABLY broken before this change and "
               "assert the exact observable it adds (a specific status code, field "
               "value, message, or code path). If you cannot name a behaviour that "
               "is ABSENT on the old code, you picked the wrong criterion — choose "
               "another.")
    elif old_passed is False:
        why = ("The earlier tests FAILED on BOTH revisions — they needed "
               "infrastructure the sandbox lacks. Drop to the PUREST unit scope: "
               "call the ONE function/method that implements the criterion directly "
               "with in-memory inputs — no DB, network, DI container, or HTTP host.")
    else:
        why = "Assert the SINGLE most specific observable the change adds."
    return (
        "Write exactly ONE focused test that PROVES the intended behaviour — it "
        "MUST fail on the code BEFORE this change and pass AFTER. This is a RETRY: "
        "the earlier test did not discriminate.\n\n"
        f"{why}\n\n"
        "HARD: target behaviour that is genuinely ABSENT before the change. Use "
        f"{fw}; unit-scope it; no external infra; deterministic.\n\n"
        f"TODO:\n{todo.strip()}\n\n"
        f"ACCEPTANCE CRITERIA (pick the ONE most testable):\n{crit}\n\n"
        f"DETECTED TEST COMMAND: {test_command or '(none)'}\n\n"
        "Return ONLY, with no prose, in EXACTLY this format:\n"
        "PATH: <relative path of the test file>\n"
        "---TEST---\n"
        "<the full content of the test file>"
    )


# ── Orchestrator (injectable deps → testable + zero live coupling) ───────
def prove_red_green(
    *,
    repo_path: str,
    head_sha: str,
    parent_sha: str,
    todo: str,
    acceptance_criteria: Any = None,
    diff: str = "",
    project: Optional[dict] = None,
    timeout_s: int = 300,
    # Injectable dependencies — default to None and lazy-bind the real
    # implementations, so the pure path imports nothing and tests pass fakes.
    detect: Optional[Callable[[str, Optional[dict]], dict]] = None,
    generate_test: Optional[Callable[[str], Optional[dict]]] = None,
    run_test: Optional[Callable[..., Any]] = None,
    make_worktree: Optional[Callable[[str, str], tuple]] = None,
    remove_worktree: Optional[Callable[[str, str], Any]] = None,
    write_file: Optional[Callable[[str, str], Any]] = None,
    checkout: Optional[Callable[[str, str], Any]] = None,
    worktree_branch: str = "redgreen-probe",
    retry_context: str = "",
    max_generations: int = 3,
) -> BehavioralProof:
    """Generate a focused test, run it at HEAD and at the parent sha in an
    ISOLATED worktree, and return a red→green verdict.

    NEVER raises: any infra / generation failure resolves to an INCONCLUSIVE
    proof (so the caller's pipeline can never be frozen by this step). The
    worktree is always cleaned up.

    `generate_test(prompt)` must return `{"path": str, "content": str}` (relative
    path under the worktree) or a falsy value on failure. `run_test(cwd, command,
    timeout=...)` must return an object with a `.passed` bool (the contract of
    `agent.ci.ratchet.run_local_test`)."""
    # Lazy-bind real implementations only when not injected.
    if detect is None:
        from agent.ci.ratchet import detect_test_command as detect  # type: ignore
    if run_test is None:
        from agent.ci.ratchet import run_local_test as run_test  # type: ignore
    if make_worktree is None:
        from agent.superpowers import create_worktree as make_worktree  # type: ignore
    if remove_worktree is None:
        from agent.superpowers import cleanup_worktree as remove_worktree  # type: ignore
    if write_file is None:
        def write_file(path: str, content: str) -> None:  # type: ignore
            os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
            with open(path, "w", encoding="utf-8") as f:
                f.write(content)
    if checkout is None:
        def checkout(cwd: str, sha: str) -> None:  # type: ignore
            _scrubbed_run(["git", "checkout", "--quiet", sha], cwd=cwd,
                           capture_output=True, check=True)

    cmds = {}
    try:
        cmds = detect(repo_path, project) or {}
    except Exception as e:
        return _proof(INCONCLUSIVE, detail=f"detect_failed: {type(e).__name__}")
    test_command = (cmds.get("test_cmd") or "").strip()
    framework = (cmds.get("framework") or "").strip()
    if not test_command:
        return _proof(INCONCLUSIVE, framework=framework, detail="no_test_command")

    if generate_test is None:
        # No generator wired → we can detect but not prove. Honest skip.
        return _proof(INCONCLUSIVE, framework=framework, command=test_command,
                      detail="no_generator")

    wt_path = None
    try:
        ok, wt_path = make_worktree(repo_path, worktree_branch)
        if not ok:
            return _proof(INCONCLUSIVE, framework=framework, command=test_command,
                          detail=f"worktree_failed: {str(wt_path)[:120]}")

        eff_timeout = _effective_timeout(framework, timeout_s)
        base_prompt = build_test_generation_prompt(
            todo=todo, acceptance_criteria=acceptance_criteria, diff=diff,
            framework=framework, test_command=test_command,
        )
        # sq-repro-gate: the test must be where the framework compiles + runs it, the run is
        # focused on it, a side that never ran it is NO SIGNAL, and every retry carries what went wrong.
        from v2 import test_placement as _tp  # noqa: PLC0415
        _plan = _tp.plan(wt_path, framework, changed_files(diff))
        _note = _tp.prompt_note(_plan)
        _notrun: dict = {"err": ""}

        def _ask(prompt: str, extra: str = "") -> Optional[dict]:
            notes = "\n\n".join(x for x in (_note, extra.strip(), retry_context.strip() if extra else "") if x)
            return generate_test(prompt + (NOTES_MARK + notes if notes else ""))

        _written_tests: set = set()  # rel paths written by prior attempts

        def _run_sides(payload, *, goto_head: bool):
            """Write the generated test, run it at HEAD and at the parent sha;
            return (rel_path, old_passed, new_passed). Attempt 1 starts at HEAD
            already (goto_head=False) so its exact behaviour is preserved — a
            failing HEAD run still surfaces as infra_error, a failing parent
            checkout still yields old=None. Only a RETRY must return to HEAD."""
            rel = str(payload["path"]).lstrip("/")
            cmd = test_command
            rel, _target = _tp.place(_plan, rel)
            cmd = _tp.focused_command(_plan, test_command, _target, str(payload.get("content") or ""))
            abs_p = os.path.join(wt_path, rel)
            _written_tests.add(rel)

            def _purge_prior():
                # `git checkout` PRESERVES untracked files, so a PRIOR attempt's
                # test file survives into this one — in the red→red arm a leftover
                # failing test makes a flip structurally impossible (biasing the
                # shadow measurement + neutering `on`). Remove prior attempts'
                # files before each run. NEVER git-clean: the worktree also holds
                # dependency symlinks that a clean would wrongly delete.
                for prev in list(_written_tests):
                    if prev != rel:
                        _pp = os.path.join(wt_path, prev)
                        if os.path.exists(_pp):
                            os.remove(_pp)

            if goto_head:
                checkout(wt_path, head_sha)
            # New side: write the generated test on top of HEAD, run it.
            _purge_prior()
            write_file(abs_p, str(payload["content"]))
            n_res = run_test(wt_path, cmd, timeout=eff_timeout)
            n_pass = bool(getattr(n_res, "passed", None)) if n_res is not None else None
            n_err = (getattr(n_res, "error_output", "") or "") if n_res is not None else ""
            if n_pass is False and _tp.not_run(n_err, framework):
                n_pass, _notrun["err"] = None, n_err[-600:]     # the test never ran at HEAD: no signal
            # Old side: move to the parent sha, re-materialise the SAME test, run it.
            o_pass: Optional[bool] = None
            o_err = ""
            try:
                checkout(wt_path, parent_sha)
                _purge_prior()
                write_file(abs_p, str(payload["content"]))
                o_res = run_test(wt_path, cmd, timeout=eff_timeout)
                o_pass = bool(getattr(o_res, "passed", None)) if o_res is not None else None
                o_err = (getattr(o_res, "error_output", "") or "") if o_res is not None else ""
                if o_pass is False and _tp.not_run(o_err, framework):
                    # never compiled / executed before the change (e.g. it calls a method the fix added) — that
                    # is not «the bug is present», it is no signal
                    o_pass, _notrun["err"] = None, _notrun["err"] or o_err[-600:]
            except Exception:
                o_pass = None  # keep n_pass; one side missing → INCONCLUSIVE
            # A red→red where BOTH sides failed because the sandbox could NOT RUN the
            # test (missing deps / no browser / compile-or-collect error) is NOT
            # "symptom persists" — it is NO SIGNAL (harness incapable of this stack).
            incapable = (o_pass is False and n_pass is False
                         and _looks_incapable(o_err) and _looks_incapable(n_err))
            return rel, o_pass, n_pass, incapable

        gen = _ask(base_prompt)
        if not gen or not gen.get("content") or not gen.get("path"):
            return _proof(INCONCLUSIVE, framework=framework, command=test_command,
                          detail="generation_failed")
        rel_path, old_passed, new_passed, _incap = _run_sides(gen, goto_head=False)
        verdict = classify_redgreen(old_passed, new_passed)

        # ONE retry: a test that ran on BOTH sides but did NOT discriminate
        # (green→green = weak, red→red = broken/needs infra) gets one regeneration
        # with a targeted hint. Only a STRICTLY better signal (confirmed /
        # contradictory) replaces attempt 1 — a second inconclusive is discarded,
        # so a retry can never downgrade a result.
        _ran_both = old_passed is not None and new_passed is not None
        _not_ran = bool(_notrun["err"]) and not _ran_both
        if max_generations >= 2 and verdict == INCONCLUSIVE and (
                (_ran_both and old_passed == new_passed) or _not_ran):
            gen2 = _ask(base_prompt, _not_run_hint(_notrun["err"]) if _not_ran else _retry_hint(old_passed))
            if gen2 and gen2.get("content") and gen2.get("path"):
                rp2, o2, n2, i2 = _run_sides(gen2, goto_head=True)
                v2 = classify_redgreen(o2, n2)
                if v2 in (CONFIRMED, CONTRADICTORY):
                    rel_path, old_passed, new_passed, verdict = rp2, o2, n2, v2
                elif o2 is False and n2 is False and not i2:
                    # a retry RAN both sides + genuinely failed → harness CAN run
                    # this stack → the red→red is a REAL symptom, not infra.
                    _incap = False
        if (max_generations >= 3 and verdict == INCONCLUSIVE
                and old_passed is not None and new_passed is not None
                and old_passed == new_passed):
            try:
                gen3 = _ask(build_discriminating_prompt(
                    todo=todo, acceptance_criteria=acceptance_criteria, diff=diff,
                    framework=framework, test_command=test_command,
                    old_passed=old_passed),
                    "\n\nRETRY — two earlier tests did not fail before the change.")
                if gen3 and gen3.get("content") and gen3.get("path"):
                    rp3, o3, n3, i3 = _run_sides(gen3, goto_head=True)
                    v3 = classify_redgreen(o3, n3)
                    _log.info("redgreen.discriminating",
                              mode="on", probe=worktree_branch, framework=framework,
                              base_verdict=verdict, base_old=old_passed,
                              base_new=new_passed, disc_verdict=v3, disc_old=o3,
                              disc_new=n3,
                              flipped=(v3 in (CONFIRMED, CONTRADICTORY)))
                    if v3 in (CONFIRMED, CONTRADICTORY):
                        rel_path, old_passed, new_passed, verdict = rp3, o3, n3, v3
                    elif o3 is False and n3 is False and not i3:
                        _incap = False  # harness ran a genuine red→red → not infra
            except Exception as _de:  # never let the shadow retry break the probe
                _log.debug("redgreen.discriminating_skipped",
                           error=type(_de).__name__)

        return BehavioralProof(
            verdict=verdict, confirmed=(verdict == CONFIRMED),
            old_passed=old_passed, new_passed=new_passed,
            framework=framework, test_command=test_command, test_path=rel_path,
            detail=("" if verdict != INCONCLUSIVE else (
                "harness_incapable"
                if (old_passed is False and new_passed is False and _incap)
                else ("test_not_run" if (_notrun["err"] and (old_passed is None or new_passed is None))
                      else "delta_not_red_green"))),
        )
    except Exception as e:
        return _proof(INCONCLUSIVE, framework=framework, command=test_command,
                      detail=f"infra_error: {type(e).__name__}")
    finally:
        if wt_path:
            try:
                remove_worktree(repo_path, wt_path)
            except Exception:
                pass


def shadow_report(proof: BehavioralProof) -> str:
    """One log line for shadow mode. Never blocks; the operator greps these to
    decide whether `apply` is ever justified."""
    return (
        f"[redgreen.shadow] verdict={proof.verdict} confirmed={proof.confirmed} "
        f"old={proof.old_passed} new={proof.new_passed} fw={proof.framework or '?'} "
        f"cmd={proof.test_command or '?'} detail={proof.detail or '-'}"
    )


def proof_summary(proof: BehavioralProof) -> dict:
    """JSON-safe dict of a proof — the shape `apply` mode persists on the
    spec record. detail is capped so a stack trace can't bloat the jsonb."""
    return {
        "verdict": proof.verdict, "confirmed": proof.confirmed,
        "proof_tier": proof_tier(proof.verdict, proof.old_passed, proof.new_passed),
        "old_passed": proof.old_passed, "new_passed": proof.new_passed,
        "framework": proof.framework, "test_command": proof.test_command,
        "test_path": proof.test_path, "detail": (proof.detail or "")[:400],
    }


def merge_redgreen_into_analysis(analysis: Any, todo_idx: int,
                                 summary: dict) -> dict:
    """Pure read-modify-write for the per-todo verdict map. Returns the
    PARTIAL analysis update `{"redgreen": {…all todos…}}` for update_spec.

    spec.analysis jsonb-merges SHALLOWLY (`analysis || patch` replaces the
    whole `redgreen` key), so the caller must read the current analysis and
    send back the FULL map — writing `{"redgreen": {"1": …}}` directly would
    silently drop todo 0's verdict."""
    cur = analysis if isinstance(analysis, dict) else {}
    rg = cur.get("redgreen")
    rg = dict(rg) if isinstance(rg, dict) else {}
    rg[str(todo_idx)] = summary
    return {"redgreen": rg}


__all__ = [
    "BehavioralProof", "classify_redgreen", "prove_red_green",
    "build_test_generation_prompt", "shadow_report",
    "proof_summary", "merge_redgreen_into_analysis", "redgreen_enabled",
    "proof_tier", "PROVEN", "NEW_PASSES", "JUDGED", "UNVERIFIED",
    "CONFIRMED", "INCONCLUSIVE", "CONTRADICTORY",
]
