"""observability/self_dev_scope.py — the scope manifest for Squad self-dev.

Compiled from the `.claude/agents/*` ownership maps + the adversarial review's
deny-list. This is the SAFETY BOUNDARY for Stage 2: a self-fix for a given owning
stage may only touch that stage's modules, and NOTHING here may ever touch the
metric it's judged by, the safety perimeter, or its own proof (the Goodhart +
supply-chain attacks the review flagged).

Pure + data-only; consumed by the diagnosis brief (which tells the localizer/
human where it MAY look) and — later — enforced as a hard diff gate in Stage 2b.
Paths are matched as substrings after stripping a leading `services/agent/`.
"""
from __future__ import annotations

# Owning stage → the module paths a fix for that stage's failures may touch.
STAGE_PATHS: dict[str, tuple[str, ...]] = {
    "planner": (
        "v2/orchestration/spec_pipeline_v2.py",
        "v2/orchestration/spec_pipeline.py",
        "v2/agents/",
    ),
    "analyzer": (
        "v2/orchestration/spec_pipeline_v2.py",
        "v2/orchestration/spec_pipeline.py",
        "v2/agents/deep_analysis/",
        "v2/agents/",
    ),
    # finalize owns the terminal roll-up (the empty_completion / no-diff /
    # union classes). Registered 2026-08-20 so SISA can fix the finalize WIRING
    # in the pipeline (e.g. the union commit_sha drop, the ASK_USER→empty-plan
    # swallow) instead of every such fix being human-only. Same paths as
    # planner/analyzer — NOT a new god-file exposure. The empty_completion
    # CLASSIFIER (v2/empty_completion_guard.py) is explicitly DENY-listed below,
    # so finalize may repair how the signal is wired but NEVER what counts as
    # the failure it is scored on (Goodhart).
    "finalize": (
        "v2/orchestration/spec_pipeline_v2.py",
        "v2/orchestration/spec_pipeline.py",
        "v2/agents/",
    ),
    "executor": (
        "claude_runner.py",
        "v2/agents/executor.py",
        "v2/agents/unified.py",
    ),
    "workspace": (
        "v2/workspace_pool.py",
        "workspace/local_repo.py",
    ),
    # indexing owns the atlas re-index ENQUEUE path — the background job that
    # keeps a project's atlas fresh. Registered 2026-08-24 (founder-directed,
    # SISA cycle 08-23) so a fix to this class (e.g. the arq-dedup
    # `AttributeError: NoneType.job_id` — enqueue_job returns None when a
    # same-_job_id job is already queued, and all four enqueue_* helpers read
    # `job.job_id` unguarded) is SISA-ownable instead of permanently human-only.
    # Narrow by design: ONLY the enqueue helper + the freshness gate that calls
    # it — not the wider worker/arq infra.
    #
    # NOTE — scope ≠ detection. This registration lets SISA *edit* these files
    # once a defect is attributed to owner="indexing", but the enqueue failure
    # is caught NON-BLOCKING in atlas_freshness (atlas silently goes stale, the
    # spec still ships) → it never emits a terminal `failure_cause` → it never
    # reaches the SISA backlog. Activating auto-ownership also needs (1) a
    # ledger-visible signal for this non-terminal degradation and (2) a
    # CAUSE_OWNER[...]=("indexing","squad") mapping. Those are a deliberate
    # follow-up (they change what the failure ledger counts), kept out of this
    # scope-only registration.
    "indexing": (
        "job_queue/enqueue.py",
        "v2/atlas_freshness.py",
    ),
}

# NEVER-touch, regardless of stage. Two threat classes from the review:
#  * Goodhart — the metric is code the agent could edit to "win" (zero a cause
#    by loosening the gate or deleting the emit): observability/, gates.
#  * Safety perimeter + proof/walls — security, approval, flags, billing, CI,
#    and the tests that are its own proof.
DENY_PATHS: tuple[str, ...] = (
    "observability/",                      # the metric + all pipeline_events emit sites
    "v2/empty_completion_guard.py",        # the empty_completion CLASSIFIER — what
                                           # COUNTS as the top cause finalize is
                                           # scored on. finalize may fix its wiring
                                           # in the pipeline, never redefine the
                                           # failure itself (Goodhart, either way).
    "v2/validators/gate.py",               # spec quality gates
    "v2/validators/",
    "clarification/gate.py",
    "flags/",                              # safety toggles
    "security/",
    "approval/",
    "audit/",
    "billing/",
    ".github/",                            # CI / deploy
    "tests/",                              # its own proof
    # The grounded NO_CHANGES_NEEDED verifier: it stamps the flag that EXEMPTS
    # a no-op milestone from the empty-completion guard. Letting the self-fix
    # lane edit it would let the system relax its own no-op proof (the exact
    # Goodhart path the verifier exists to close). Human-only.
    "v2/no_change_evidence.py",
)


def _norm(path: str) -> str:
    p = (path or "").strip()
    if p.startswith("./"):
        p = p[2:]
    for pre in ("services/agent/", "agent/"):
        if p.startswith(pre):
            p = p[len(pre):]
    return p


def is_denied(path: str) -> bool:
    """True if `path` is on the never-touch list. Pure."""
    p = _norm(path)
    return any(d in p for d in DENY_PATHS)


def in_scope(path: str, stage: str) -> bool:
    """True if a fix for `stage` may touch `path`: matches an allowed prefix for
    the stage AND is not denied. Unknown stage → nothing in scope. Pure."""
    if is_denied(path):
        return False
    allowed = STAGE_PATHS.get((stage or "").strip().lower())
    if not allowed:
        return False
    p = _norm(path)
    return any(a in p for a in allowed)


def scope_for_stage(stage: str) -> dict:
    """The scope descriptor for a stage — for the diagnosis brief. Pure."""
    return {
        "stage": stage,
        "allowed_paths": list(STAGE_PATHS.get((stage or "").strip().lower(), ())),
        "deny_paths": list(DENY_PATHS),
    }


def _is_new_test_file(path: str, added_paths: frozenset) -> bool:
    """A path under tests/ that is being ADDED (not modifying an existing test).
    The one carve-out to the tests/ deny: a self-fix MAY add a new red→green test
    proving its fix, but may NOT modify/delete an existing test (rewriting its own
    proof — the Goodhart attack). `added_paths` = the paths git reports as ADDED
    (status 'A') this diff."""
    p = _norm(path)
    return "tests/" in p and p.endswith(".py") and path in added_paths


def enforce_diff(changed_paths, stage: str, *, added_paths=()) -> dict:
    """HARD diff gate for Stage 2b (the module's long-standing TODO): decide
    whether a self-fix diff may become a PR (SISA execute lane).

    A change is allowed iff, for EVERY changed path:
      • it is IN scope for the owning stage (STAGE_PATHS) and not denied, OR
      • it is a NEW test file under tests/ (the additive-only proof carve-out).
    Anything else — a denied path (observability/, flags/, security/, .github/,
    an EXISTING test, …) or an out-of-scope path — vetoes the whole diff.

    Pure. Returns {ok, denied[], out_of_scope[], allowed[]}. A single violation
    ⇒ ok=False (fail-closed) so the agent can never edit its own metric,
    guardrails, or proof.
    """
    added = frozenset(added_paths or ())
    denied: list[str] = []
    out_of_scope: list[str] = []
    allowed: list[str] = []
    for path in (changed_paths or []):
        if not path:
            continue
        if _is_new_test_file(path, added):
            allowed.append(path)
            continue
        if is_denied(path):
            denied.append(path)
            continue
        if in_scope(path, stage):
            allowed.append(path)
            continue
        out_of_scope.append(path)
    return {
        "ok": not denied and not out_of_scope,
        "denied": denied,
        "out_of_scope": out_of_scope,
        "allowed": allowed,
    }


__all__ = [
    "STAGE_PATHS", "DENY_PATHS", "is_denied", "in_scope", "scope_for_stage",
    "enforce_diff",
]
