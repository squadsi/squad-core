"""v2/orchestration/pr_base_guard.py — empty-repo "no base branch" PR-open guard.

ROOT CAUSE (prod Example-Academy/superagent, 2026-10-17): a customer pointed
Squad at a brand-NEW EMPTY repo. The first spec committed + pushed branch
`squadcode/<ts>`. On an empty repo GitHub makes the FIRST pushed branch the repo
default, so `resolve_default_branch` returns that same `squadcode/<ts>` branch.
PR-open then POSTs base==head → GitHub 422 "No commits between X and X" → both
PR-open paths swallow it → "returned no URL" → `finalize_pr_open_pending_recoverable`
→ the zombie sweep retried the SAME impossible self-PR to the attempt cap, then
flipped genuinely-shipped work to `failed`. The customer got NO actionable signal.

This is NOT recoverable by retry — the customer's repo needs a base branch distinct
from the build branch. Per the standing boundary Squad must NEVER mutate the
customer's repo (create `main`, change the default branch). So we:
  - DETECT the doomed self-PR (base==head) from a LIVE default-branch read and skip
    the POST entirely (`check_pr_base`), returning the structured `NO_BASE_ERR_CODE`;
  - keep the milestone `complete` (its work shipped — branch+commit are durable) and
    stamp the spec `partial_success` (delivered, PR surface blocked on repo state) —
    never the `no_changes_needed` "already in place" lie;
  - SURFACE a clear bilingual, actionable notice (`customer_no_base_notice`) telling
    the customer to create a base branch + set it as default in THEIR repo;
  - PARK the zombie (no attempt burned) so that once the customer fixes the repo the
    sweep re-resolves the now-distinct default and opens the PR AUTOMATICALLY — the
    notice becomes true, not a dead end.

PURE helpers (`is_self_pr_base`, `err_is_no_base`, `no_base_branch_error`,
`customer_no_base_notice`, `spec_state_with_no_base_block`) are unit-tested; the one
async orchestrator (`check_pr_base`) lazy-imports pr_lifecycle. Gated
pr-no-base-guard (on | off; default on — the guard only suppresses a POST that
deterministically cannot succeed). Never raises on well-formed input.
"""
from __future__ import annotations

from typing import Any, Optional

NO_BASE_ERR_CODE = "no_base_branch_empty_repo"


def no_base_guard_mode() -> str:
    """on (default) | off. off → callers resolve the base the
    legacy way and attempt the (doomed) POST exactly as before."""
    return "on"


def is_self_pr_base(base: Any, head: Any) -> bool:
    """True iff `base` and `head` are both non-empty and the SAME branch (stripped).
    A PR from a branch to itself is the empty-repo signature: GitHub 422s
    "No commits between X and X" forever. Pure."""
    b = (str(base or "")).strip()
    h = (str(head or "")).strip()
    return bool(b) and b == h


def no_base_branch_error(repo_full: Any, branch: Any) -> str:
    """Structured error string carrying NO_BASE_ERR_CODE so the finalize + recovery
    layers can classify this as the PERMANENT-until-customer-acts condition (vs a
    transient, retryable PR-open failure). Pure."""
    return (
        f"{NO_BASE_ERR_CODE}: repo {str(repo_full or '')} has no base branch distinct "
        f"from the build branch {str(branch or '')} (brand-new/empty repo — its only "
        f"branch is the one Squad built on, so there is nothing to open a PR against)"
    )


def err_is_no_base(err: Any) -> bool:
    """True when an (err) string carries the no-base code. Pure."""
    return NO_BASE_ERR_CODE in str(err or "")


def customer_no_base_notice(repo_full: Any, branch: Any) -> str:
    """Bilingual (Arabic + English) customer notice for the no-base-branch case.

    HONEST: the work is SAFE on the branch; there is genuinely no PR yet; the customer
    must add a base branch + set it as default in THEIR repo; Squad will then open
    the PR AUTOMATICALLY (park-and-poll) and will NOT modify their repo. Deliberately
    asserts only "on branch X" (not "@ <sha>") — the stamped commit_sha can be ahead of
    the actually-pushed ref. Pure; single message, house bilingual style."""
    repo = str(repo_full or "your repo")
    br = str(branch or "")
    return (
        "⚠️ Couldn't open a Pull Request — your repo is brand-new and empty.\n"
        f"Its only branch is the one I just built on (`{br}`), so there's no base "
        "branch to open the PR against. *Your work is safe on that branch — nothing "
        "was lost.*\n"
        f"To let me open the PR: in `{repo}`, create a base branch (e.g. `main` with an "
        "initial commit / README) and set it as the repository's *default branch*. "
        "Once you do, I'll open the PR automatically within a few minutes. I won't "
        "modify your repo myself.\n"
        "\n"
        "⚠️ ما قدرت افتح Pull Request — الريبو جديد وفاضي.\n"
        f"الفرع الوحيد الموجود هو اللي اشتغلت عليه (`{br}`)، فما في فرع أساسي (base) "
        "افتح الـPR عليه. *شغلك محفوظ على نفس الفرع — ما ضاع شي.*\n"
        f"عشان افتح الـPR: من داخل `{repo}` أنشئ فرع أساسي (مثلاً `main` فيه أول commit "
        "أو ملف README) وخليه الفرع الافتراضي (default branch) للريبو. أول ما تعملها، "
        "رح افتح الـPR تلقائياً خلال دقائق. ما رح المس الريبو تبعك بنفسي."
    )


def spec_state_with_no_base_block(
    any_no_base_blocked: bool, computed_spec_state: str,
) -> str:
    """Spec terminal state when ≥1 milestone is blocked on the no-base condition.

    The blocked milestone stays `complete` (its work shipped) with pr_url='' — which
    would otherwise drive the finalize rollup to `no_changes_needed` (the "already in
    place" lie, #586 class) or, if a sibling forced ok=False, to `failed`. Neither is
    honest: a real feature was delivered to a branch; only the PR surface is blocked on
    the customer's repo state. Force `partial_success` (never clean `completed`, never
    `no_changes_needed`) — including mixed multi-project specs where other projects DID
    open PRs. Pure; returns the input state unchanged when nothing is blocked."""
    if any_no_base_blocked:
        return "partial_success"
    return computed_spec_state


async def check_pr_base(repo_full: str, branch: str, token: str) -> dict:
    """Resolve the base branch to open a PR against, and detect the empty-repo
    self-PR (base==head) condition from a LIVE read.

    Returns one of:
      {"blocked": False, "base": <base>}                 normal — open against <base>
      {"blocked": False, "existing_pr_url": <url>, "base": <base>}
                                                          a PR is already open — reuse it
      {"blocked": True,  "base": <base>}                 self-PR (no base) — do NOT POST

    Classifies `blocked` ONLY from a FRESH default-branch read (the resolver caches 1h
    and its only invalidation trigger is a 422 the guard now prevents) AND only after a
    find-first check rules out an already-open PR. On a PR-lookup NETWORK error it
    declines to classify (returns not-blocked) so a transient blip never strands a
    deliverable spec. Resolve/import failures propagate to the caller, which wraps this
    in a fail-open try (falls back to the legacy base resolution) — so the guard never
    strands a spec on an unexpected error."""
    from pr_lifecycle.pr import (  # noqa: PLC0415
        PRLookupNetworkError,
        _find_open_pr,
        invalidate_default_branch,
        resolve_default_branch,
    )

    base = await resolve_default_branch(repo_full, token)
    if not is_self_pr_base(base, branch):
        return {"blocked": False, "base": base}

    # base==head on the (possibly 1h-cached) read — get a LIVE read before deciding.
    invalidate_default_branch(repo_full)
    base = await resolve_default_branch(repo_full, token)
    if not is_self_pr_base(base, branch):
        return {"blocked": False, "base": base}

    # Still a self-PR after a fresh read. Before classifying blocked, make sure there
    # isn't already an open PR for this branch (e.g. a PR opened earlier against a base
    # the customer has since removed / re-pointed the default at).
    existing: Optional[Any] = None
    try:
        existing = await _find_open_pr(repo_full, branch, token)
    except PRLookupNetworkError:
        # Network doubt → never classify blocked; fall through to a normal attempt.
        return {"blocked": False, "base": base}
    except Exception:  # noqa: BLE001 — lookup failure is non-fatal; treat as "no PR"
        existing = None
    if existing is not None and getattr(existing, "url", ""):
        return {"blocked": False, "existing_pr_url": existing.url, "base": base}

    return {"blocked": True, "base": base}


__all__ = [
    "NO_BASE_ERR_CODE",
    "no_base_guard_mode",
    "is_self_pr_base",
    "no_base_branch_error",
    "err_is_no_base",
    "customer_no_base_notice",
    "spec_state_with_no_base_block",
    "check_pr_base",
]
