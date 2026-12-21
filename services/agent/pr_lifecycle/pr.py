"""pr_lifecycle/pr.py — open / update / mark-ready / close PRs via GitHub API.

Uses the existing GitHub App token chain (identity.github_token.get_github_token).
Does NOT shell out to `gh` — direct REST calls so we don't depend on the
binary being present in builder containers.

Operations:
  - open_or_update_draft_pr(...)    Idempotent: opens DRAFT if absent,
                                    updates title/body if present.
  - mark_ready_for_review(...)      Flips draft → ready.
  - close_pr_and_delete_branch(...) For spec cancellation. Optionally
                                    keeps branch (admin override).

State persistence:
  After every successful op, writes pr_url + pr_number + branch_name
  back onto the v2_sessions row so the next call can find the existing
  PR without re-querying GitHub.

NEVER force-pushes. NEVER reuses someone else's branch.
"""
from __future__ import annotations

import asyncio
import json
import os
import re
from dataclasses import dataclass
from typing import Any, Optional

import httpx

import db

# ── Feature flag (week-2 rollout) ───────────────────────────────────────

def is_enabled(tenant_id: Optional[str] = None) -> bool:
    """Default off — explicit on per tenant via flag during canary."""
    try:
        from flags import is_on
        return is_on("single_pr_lifecycle", tenant_id=tenant_id, default=False)
    except Exception:
        return False


# ── PR identifier ───────────────────────────────────────────────────────

@dataclass
class PRRef:
    repo: str          # "owner/name"
    number: int
    url: str
    branch: str
    state: str         # "open" | "closed" | "merged"
    is_draft: bool


# ── GitHub API helpers ──────────────────────────────────────────────────

_GH_API = "https://api.github.com"

# Per-repo default-branch cache. GitHub's default branch is stable per
# repo (changes are rare operator actions); avoid hitting the API on
# every PR creation.
#
# ── 2026-05-18 (Phase D: D6) ──
# Pre-fix this was a process-lifetime dict — once cached, frozen
# forever. If an operator renamed `master` → `main` on a repo, every
# PR-create against that repo returned 422 forever until the agent
# process restarted. Now: 1-hour TTL stored as (value, expires_at).
# `invalidate_default_branch(repo_full)` is also exported so the
# PR-create call sites can flush the cache on any 422 from the create.
_DEFAULT_BRANCH_CACHE: dict[str, tuple[str, float]] = {}
_DEFAULT_BRANCH_CACHE_TTL_S = 3600  # 1 hour


def invalidate_default_branch(repo_full: str) -> None:
    """Drop the cached default branch for a repo. Call from PR-create
    sites on any 422 from GitHub — the most common reason for 422 on
    `base` is the cached default-branch name being stale."""
    _DEFAULT_BRANCH_CACHE.pop(repo_full, None)


async def resolve_default_branch(repo_full: str, token: str) -> str:
    """Return the repo's actual default branch (master | main | develop
    | trunk | whatever the operator set). Cached per-repo with a
    1-hour TTL.

    Falls back to "main" only when the GET fails — so a transient
    network blip doesn't break PR creation, but the founder-facing 422
    "invalid base" failure mode is gone for healthy GitHub calls.

    Was the root cause of the 2026-05-17 Apple Pay incident:
    `Acme/acmev1` has default branch other than "main",
    every PR creation hardcoded `base="main"`, GitHub returned 422
    "field: base, code: invalid", finalize crashed before opening any
    PRs even though the build was green.
    """
    import githost  # noqa: PLC0415
    if githost.is_local():
        return githost.current().default_branch(repo_full)
    import time as _t
    cached = _DEFAULT_BRANCH_CACHE.get(repo_full)
    if cached:
        value, expires_at = cached
        if _t.time() < expires_at and value:
            return value
        # Expired — drop it; re-fetch below.
        _DEFAULT_BRANCH_CACHE.pop(repo_full, None)
    if not token:
        return "main"  # fail-soft — caller will surface the 422 if wrong
    try:
        data = await _gh_get(f"{_GH_API}/repos/{repo_full}", token)
        if data and isinstance(data.get("default_branch"), str):
            default = data["default_branch"].strip()
            if default:
                _DEFAULT_BRANCH_CACHE[repo_full] = (
                    default, _t.time() + _DEFAULT_BRANCH_CACHE_TTL_S,
                )
                return default
    except Exception as e:
        print(
            f"[pr_lifecycle] resolve_default_branch({repo_full}) failed: {e} "
            f"— falling back to 'main'",
            flush=True,
        )
    return "main"


def _gh_token(repo_full: str) -> str:
    """Fresh installation token via the GitHub App identity layer.

    Uses `get_github_token_for_repo(repo_full)` — the repo-keyed
    resolver — NOT `get_github_token(repo_full)` which interprets
    its first arg as `tenant_id` and returns "" for any repo string.
    Verified failure mode 2026-05-04 session 0b5772ed: every PR
    creation failed silently with `[pr_lifecycle] no token for
    Example-Academy/b2bService — cannot open/update PR` because
    `get_github_token("Example-Academy/b2bService")` returned ""
    on the wrong-arg path. push worked because it uses a token
    resolved upstream in claude_runner; PR creation calls _gh_token
    independently and missed.
    """
    try:
        from identity.github_token import get_github_token_for_repo
        return get_github_token_for_repo(repo_full) or ""
    except Exception as e:  # noqa: BLE001
        print(f"[pr_lifecycle] token fetch failed: {e}", flush=True)
        return ""


def _headers(token: str) -> dict[str, str]:
    return {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "squad-core-pr-lifecycle/1",
    }


async def _gh_get(url: str, token: str) -> Optional[dict]:
    """Plain GET. Returns parsed JSON on 200, None on 404 or other
    error.

    NOTE: this loses the distinction between "404 / empty list" and
    "network/server error" — call sites that need that distinction
    must use `_gh_get_with_status` instead (Phase E: E13).
    """
    status, data = await _gh_get_with_status(url, token)
    if status == 200:
        return data
    return None


async def _gh_get_with_status(url: str, token: str) -> tuple[int, Optional[dict]]:
    """GET that returns `(status_code, parsed_json_or_none)`. Status 0
    means a network/transport error (no HTTP response at all) — let
    the caller distinguish that from a real 404.

    ── 2026-05-18 (Phase E: E13) ──
    Pre-fix: `_gh_get` returned None for BOTH 404 and any network
    error. `_find_open_pr` treated None as "no PR exists" and the
    PR-create caller then opened a SECOND PR on the same branch on a
    transient network blip. Now: callers (like _find_open_pr) can
    distinguish status=0 (bail — don't risk a duplicate) from
    status=404 (proceed — really no PR open).
    """
    try:
        async with httpx.AsyncClient(timeout=15) as c:
            r = await c.get(url, headers=_headers(token))
            if r.status_code == 200:
                try:
                    return r.status_code, r.json()
                except Exception:
                    return r.status_code, None
            if r.status_code == 404:
                return 404, None
            print(f"[pr_lifecycle] GET {url} → {r.status_code}: {r.text[:200]}", flush=True)
            return r.status_code, None
    except Exception as e:  # noqa: BLE001
        print(f"[pr_lifecycle] GET {url} failed (network): {e}", flush=True)
        return 0, None


async def _gh_post(url: str, token: str, body: dict) -> tuple[int, Optional[dict]]:
    try:
        async with httpx.AsyncClient(timeout=20) as c:
            r = await c.post(url, headers=_headers(token), json=body)
            try:
                payload = r.json()
            except Exception:
                payload = None
            return r.status_code, payload
    except Exception as e:  # noqa: BLE001
        print(f"[pr_lifecycle] POST {url} failed: {e}", flush=True)
        return 0, None


async def _gh_patch(url: str, token: str, body: dict) -> tuple[int, Optional[dict]]:
    try:
        async with httpx.AsyncClient(timeout=20) as c:
            r = await c.patch(url, headers=_headers(token), json=body)
            try:
                payload = r.json()
            except Exception:
                payload = None
            return r.status_code, payload
    except Exception as e:  # noqa: BLE001
        print(f"[pr_lifecycle] PATCH {url} failed: {e}", flush=True)
        return 0, None


async def _gh_delete(url: str, token: str) -> int:
    try:
        async with httpx.AsyncClient(timeout=15) as c:
            r = await c.delete(url, headers=_headers(token))
            return r.status_code
    except Exception as e:  # noqa: BLE001
        print(f"[pr_lifecycle] DELETE {url} failed: {e}", flush=True)
        return 0


# ── Find existing PR for a branch ───────────────────────────────────────

class PRLookupNetworkError(RuntimeError):
    """Raised by `_find_open_pr` when GitHub returns no HTTP response
    (network/transport error). Callers MUST NOT proceed to create a
    PR — duplicate-PR risk on a flaky network. Phase E: E13."""
    pass


async def _find_open_pr(repo_full: str, branch: str, token: str) -> Optional[PRRef]:
    """Look up an open PR whose head ref matches `branch`.

    Returns:
      - PRRef when an open PR exists.
      - None when GitHub returned 200 (no matches) OR 404.
    Raises:
      - PRLookupNetworkError on transport failure (status 0).

    ── 2026-05-18 (Phase E: E13) ──
    Pre-fix: `_gh_get` returned None for both 404 and network errors.
    Callers treated None as "no PR exists" and the PR-create path
    then opened a SECOND PR on the same branch when the lookup had
    actually failed transiently. Now: raise on transport failure so
    the create-PR caller bails out (or retries) instead of risking a
    duplicate.
    """
    import githost  # noqa: PLC0415
    if githost.is_local():
        pr = await githost.current().find_open_pull_request(repo_full, branch)
        return PRRef(repo=repo_full, number=pr.number, url=pr.url, branch=branch, state=pr.state,
                     is_draft=pr.draft) if pr else None
    owner = repo_full.split("/")[0]
    url = f"{_GH_API}/repos/{repo_full}/pulls?state=open&head={owner}:{branch}&per_page=1"
    status, data = await _gh_get_with_status(url, token)
    if status == 0:
        raise PRLookupNetworkError(
            f"_find_open_pr: GitHub unreachable for {repo_full}@{branch} — "
            f"refusing to risk duplicate PR"
        )
    if not data:
        return None
    if isinstance(data, list) and data:
        pr = data[0]
        return PRRef(
            repo=repo_full,
            number=int(pr.get("number") or 0),
            url=pr.get("html_url") or "",
            branch=branch,
            state=pr.get("state") or "open",
            is_draft=bool(pr.get("draft")),
        )
    return None


# ── Open or update a draft PR ───────────────────────────────────────────

async def open_or_update_draft_pr(
    *,
    repo_full: str,
    branch: str,
    base: str,
    title: str,
    body: str,
    spec_id: Optional[str] = None,
) -> Optional[PRRef]:
    """Idempotent: if a PR for this branch exists, update its body+title.
    Otherwise create a new DRAFT PR. Returns PRRef or None on failure.

    The first-call path expects the branch to already be pushed (caller
    pushes before invoking). Update path is safe to call after each new
    commit pushes more changes.
    """
    from pr_lifecycle import pii_guard as _pii  # noqa: PLC0415 — no phone/email in title/body
    title, body = _pii.scrub(title), _pii.scrub_markdown(body)
    import githost  # noqa: PLC0415
    if githost.is_local():   # SQ_GIT_HOST=local: a PR record next to the bare repo
        pr = await githost.current().open_pull_request(repo_full, head=branch, base=base, title=title, body=body,
                                                        draft=True)
        if pr is None:
            return None
        if spec_id:
            _persist_pr_to_session(spec_id, pr.url, pr.number, branch)
        return PRRef(repo=repo_full, number=pr.number, url=pr.url, branch=branch, state=pr.state,
                     is_draft=pr.draft)
    token = _gh_token(repo_full)
    if not token:
        print(f"[pr_lifecycle] no token for {repo_full} — cannot open/update PR", flush=True)
        return None

    existing = await _find_open_pr(repo_full, branch, token)
    if existing:
        # Update title + body
        url = f"{_GH_API}/repos/{repo_full}/pulls/{existing.number}"
        try:   # the owner layout from the PR's current state (unchanged when off / no state)
            from v2 import pr_body_v2 as _pbv2  # noqa: PLC0415
            body = await asyncio.to_thread(_pbv2.for_write, body, "", existing.url)
        except Exception as _v2e:  # noqa: BLE001
            __import__("observability.logging", fromlist=["_"]).get_logger("pr_lifecycle.pr").warning("pr_body_v2_skipped", error=type(_v2e).__name__)
        status, payload = await _gh_patch(url, token, {"title": title, "body": body})
        if status >= 400:
            print(f"[pr_lifecycle] update PR #{existing.number} failed: {status}", flush=True)
            return existing  # stale but better than None
        if spec_id:
            _persist_pr_to_session(spec_id, existing.url, existing.number, branch)
        return PRRef(
            repo=repo_full,
            number=existing.number,
            url=(payload or {}).get("html_url") or existing.url,
            branch=branch,
            state="open",
            is_draft=existing.is_draft,
        )

    # Create new draft
    url = f"{_GH_API}/repos/{repo_full}/pulls"
    status, payload = await _gh_post(url, token, {
        "title": title,
        "body": body,
        "head": branch,
        "base": base,
        "draft": True,
        "maintainer_can_modify": True,
    })
    if status >= 400 or not payload:
        print(f"[pr_lifecycle] create PR for {repo_full}@{branch} failed: {status}", flush=True)
        return None

    ref = PRRef(
        repo=repo_full,
        number=int(payload.get("number") or 0),
        url=payload.get("html_url") or "",
        branch=branch,
        state="open",
        is_draft=True,
    )
    if spec_id:
        _persist_pr_to_session(spec_id, ref.url, ref.number, branch)
    try:   # lay the new PR out at once (status from state; the owner summary follows on the sweep)
        from v2 import pr_body_v2 as _pbv2  # noqa: PLC0415
        if _pbv2.enabled():
            await asyncio.to_thread(_pbv2.rerender, ref.url, summarize=False)
    except Exception as _v2e:  # noqa: BLE001
        __import__("observability.logging", fromlist=["_"]).get_logger("pr_lifecycle.pr").warning("pr_body_v2_skipped", error=type(_v2e).__name__)
    return ref


# ── Flip draft → ready ──────────────────────────────────────────────────

async def mark_ready_for_review(*, repo_full: str, pr_number: int) -> bool:
    """Flip a draft PR to ready-for-review.

    Uses the GraphQL `markPullRequestReadyForReview` mutation since the
    REST API doesn't expose this directly.
    """
    token = _gh_token(repo_full)
    if not token:
        return False

    # First fetch the node_id
    url = f"{_GH_API}/repos/{repo_full}/pulls/{pr_number}"
    data = await _gh_get(url, token)
    if not data:
        return False
    node_id = data.get("node_id")
    if not node_id:
        return False

    # GraphQL call
    gql = {
        "query": (
            "mutation($id: ID!) { markPullRequestReadyForReview(input: "
            "{ pullRequestId: $id }) { pullRequest { number isDraft } } }"
        ),
        "variables": {"id": node_id},
    }
    try:
        async with httpx.AsyncClient(timeout=15) as c:
            r = await c.post(
                f"{_GH_API}/graphql",
                headers=_headers(token),
                json=gql,
            )
            if r.status_code != 200:
                print(f"[pr_lifecycle] mark_ready PR #{pr_number} → {r.status_code}", flush=True)
                return False
            resp = r.json()
            errors = resp.get("errors") or []
            if errors:
                print(f"[pr_lifecycle] mark_ready PR #{pr_number} GraphQL errors: {errors}", flush=True)
                return False
            return True
    except Exception as e:  # noqa: BLE001
        print(f"[pr_lifecycle] mark_ready PR #{pr_number} failed: {e}", flush=True)
        return False


# ── Close + delete branch (cancellation) ────────────────────────────────

async def close_pr_and_delete_branch(
    *,
    repo_full: str,
    pr_number: Optional[int],
    branch: str,
    keep_branch: bool = False,
    reason: str = "",
) -> bool:
    """Close PR (if number given) and delete the branch.

    `keep_branch=True` skips the deletion (used when the user might
    resume the spec later)."""
    token = _gh_token(repo_full)
    if not token:
        return False

    closed = True
    if pr_number:
        # Close the PR
        url = f"{_GH_API}/repos/{repo_full}/pulls/{pr_number}"
        status, _ = await _gh_patch(url, token, {"state": "closed"})
        if status >= 400:
            print(f"[pr_lifecycle] close PR #{pr_number} failed: {status}", flush=True)
            closed = False
        else:
            # Add a comment with the cancellation reason for the audit trail
            if reason:
                cm_url = f"{_GH_API}/repos/{repo_full}/issues/{pr_number}/comments"
                await _gh_post(cm_url, token, {"body": f"_Squad: spec cancelled — {reason[:300]}_"})

    if not keep_branch:
        # Delete the branch ref. Returns 422 if it doesn't exist; safe to ignore.
        ref_url = f"{_GH_API}/repos/{repo_full}/git/refs/heads/{branch}"
        status = await _gh_delete(ref_url, token)
        if status >= 400 and status != 404 and status != 422:
            print(f"[pr_lifecycle] delete branch {branch} → {status}", flush=True)

    return closed


# ── PR body renderer ────────────────────────────────────────────────────

# ── PR provenance (who asked + what they asked) ─────────────────────────
# 2026-06-29: customers wanted PRs that name WHO requested the work and WHAT
# they originally asked (in their own words), alongside the slice of the plan
# for this repo. We render the requester's NAME (never a phone) and a
# PII-scrubbed copy of the original task. The 2026-05-20 phone-leak incident
# is guarded two ways: `customer_label`/`triggered_by` stay ignored, AND
# everything we DO render runs through `_scrub_pii`, so a stray phone/email
# in free text can never land in a public PR body.

# 7+ digits, optionally grouped by spaces / dashes / dots / parens / leading
# '+' — long enough to be a phone or account number, not a year or port.
_PHONE_RE = re.compile(r"\+?\d[\d\s().-]{6,}\d")
_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")


def _looks_like_phone(s: str) -> bool:
    return len(re.sub(r"\D", "", s or "")) >= 7


def _scrub_pii(text: str) -> str:
    """Redact phone-like digit runs and emails from free text before it goes
    into a public PR body. Defense-in-depth for the original-task echo."""
    if not text:
        return ""
    out = _EMAIL_RE.sub("[redacted]", text)
    out = _PHONE_RE.sub("[redacted]", out)
    return out


def _clean_title_core(s: str) -> str:
    """First non-empty line, collapsed whitespace, stripped of markdown noise,
    sentence-cased. Empty string if nothing usable."""
    if not s:
        return ""
    line = next((ln for ln in s.splitlines() if ln.strip()), "")
    line = re.sub(r"\s+", " ", line).strip().strip("#*`_-—– ").strip()
    return (line[0].upper() + line[1:]) if line else ""


def human_pr_title(spec_title: str, project_name: str = "", *, max_len: int = 72) -> str:
    """Human, expressive PR title that keeps the 'Squad' mark and names the
    project so each repo's PR is distinguishable, e.g.

        'Squad · Fix 401 on the bundle-select endpoint (Backend)'

    Falls back gracefully when inputs are thin. Never returns PII."""
    from v2.orchestration import pr_title_clean as _ptc  # noqa: PLC0415 — no «I want…» wrapper
    core = (_ptc.clean_core(spec_title) if _ptc.enabled() else "") or _clean_title_core(spec_title) or "Apply the approved changes"
    proj = _clean_title_core(project_name)
    suffix = f" ({proj})" if proj and proj.lower() not in core.lower() else ""
    budget = max_len - len("Squad · ") - len(suffix)
    if budget > 8 and len(core) > budget:
        core = core[: budget - 1].rstrip() + "…"
    from pr_lifecycle import pii_guard as _pii  # noqa: PLC0415 — commit-trailer-no-pii
    return _pii.scrub(f"Squad · {core}{suffix}")


def render_pr_body(
    *,
    spec_title: str,
    spec_id: str,
    change_summary: str = "",
    preview_url: str = "",
    todos: Optional[list[dict]] = None,
    final: bool = False,
    # Provenance (2026-06-29): rendered, but PII-safe. `requested_by_name`
    # is the customer's NAME only — callers resolve it from the owner's
    # phone → users.name/email and pass the resolved name, never the phone.
    # `original_task` is the customer's own words, scrubbed of any phone/email.
    requested_by_name: str = "",
    original_task: str = "",
    # Accepted-but-IGNORED. A PR description must never carry customer
    # PII — 2026-05-20 incident: a raw phone number ("905348707240")
    # landed in a public PR body via `customer_label`. The kwargs stay
    # so existing call sites don't break; they are not rendered.
    customer_label: str = "",  # noqa: ARG001 — intentionally ignored
    triggered_by: str = "",    # noqa: ARG001 — intentionally ignored
    # Success gate (2026-10-29): a final PR reads "✅ Ready for review" ONLY
    # with build evidence (sandbox build green on the final head). Otherwise
    # "🔎 Ready for review — ⚠️ build not verified yet"; the CI watcher flips
    # the line once CI decides (v2/orchestration/success_gate).
    build_verified: Optional[bool] = None,
    # howtouse: the grounded «## How to use» section
    # (v2/orchestration/pr_how_to_use.py) — rendered near the top, right after
    # "Requested by". '' renders nothing.
    how_to_use: str = "",
) -> str:
    """Render the PR body markdown.

    `change_summary` is the developer-facing technical brief (per-file
    changes + reasons, acceptance criteria, risk, tests). Rendered as
    the "What changed" section so a reviewer immediately understands the
    PR. The customer's plain-language summary is sent over the chat
    channel separately and never appears here.

    Each entry in `todos` is:
      {"index": int, "title": str,
       "status": "accepted"|"auto_approved"|"approved"|"in_review"|"pending"|"skipped"|"failed",
       "files_changed": int, "commits": int}
    The progress table renders only for multi-todo specs — for a
    single change it is noise.

    `final=True` flips the header to "ready for review".
    """
    short_id = (spec_id or "")[:8]
    from v2.orchestration.success_gate import pr_header_status as _sg_pr_status  # noqa: PLC0415
    header_status = _sg_pr_status(build_verified) if final else "🟡 Draft — work in progress"

    lines = [
        f"> **{header_status}** · opened by Squad",
        f"> **Spec:** SQ-{short_id} — _{spec_title}_",
        "",
    ]

    # ── Provenance: who asked + their original words (PII-safe) ──
    _name = (requested_by_name or "").strip()
    if _name and not _looks_like_phone(_name):
        lines.append(f"**Requested by:** {_scrub_pii(_name)}")
        lines.append("")

    if (how_to_use or "").strip():
        lines.append(how_to_use.strip())
        lines.append("")

    _task = _scrub_pii(original_task or "").strip()
    if _task:
        lines.append("## Original request")
        lines.append("")
        for _ln in _task.splitlines():
            lines.append(f"> {_ln}" if _ln.strip() else ">")
        lines.append("")

    if change_summary.strip():
        lines.append("## What changed")
        lines.append("")
        lines.append(change_summary.strip())
        lines.append("")

    if preview_url:
        lines.append(f"**Preview:** {preview_url}")
        lines.append("")

    # Progress table — only meaningful for a multi-todo spec.
    if todos and len(todos) > 1:
        done = sum(
            1 for t in todos
            if (t or {}).get("status") in ("accepted", "auto_approved", "approved")
        )
        total = len(todos)
        lines.append(f"## Progress ({done} of {total} todos)")
        lines.append("")
        lines.append("| # | Todo | Status | Files | Commits |")
        lines.append("|---|---|---|---|---|")
        for t in todos:
            t = t or {}
            idx = t.get("index", "?")
            title = (t.get("title") or "")[:80]
            status_raw = t.get("status", "pending")
            status_display = {
                "accepted":      "✅ done",
                "auto_approved": "✅ done",
                "approved":      "✅ done",
                "in_review":     "🟡 in review",
                "pending":       "⏳ pending",
                "skipped":       "↪ skipped",
                "failed":        "❌ failed",
            }.get(status_raw, status_raw)
            files = t.get("files_changed") or 0
            commits = t.get("commits") or 0
            lines.append(f"| {idx} | {title} | {status_display} | {files} | {commits} |")
        lines.append("")

    # Phase 9: the runtime diagnosis that reproduced the bug before the fix
    # (before/after page text, red→green test, screenshots). '' when none.
    try:
        from v2.runtime_diag.report import pr_section_for  # noqa: PLC0415
        _rd_sec = pr_section_for(spec_id)
        if _rd_sec:
            lines += [_rd_sec, ""]
    except Exception as _rd_err:  # noqa: BLE001
        from observability.logging import get_logger  # noqa: PLC0415
        get_logger("pr_lifecycle.pr").warning("runtime_diag_section_failed", error=type(_rd_err).__name__)

    lines.append("---")
    lines.append("_Generated by Squad._")
    legacy_body = "\n".join(lines)

    # ── A+++ 2.2: evidence-cited PR bodies (flag `pr_evidence`, default
    # OFF). `append_evidence_if_enabled` is fail-open BY CONTRACT — it
    # flag-gates, catches + logs every internal error, and returns the
    # body unchanged on any failure, so evidence can never block a PR.
    # The try here only guards the module import itself.
    try:
        from pr_lifecycle.evidence import append_evidence_if_enabled  # noqa: PLC0415
        return append_evidence_if_enabled(
            legacy_body, spec_id=spec_id, todos=todos,
        )
    except Exception as _ev_err:  # noqa: BLE001
        from observability.logging import get_logger  # noqa: PLC0415
        get_logger("pr_lifecycle.pr").warning(
            "pr_evidence_hook_failed", error=str(_ev_err)[:200],
        )
        return legacy_body


# ── Persistence helper ──────────────────────────────────────────────────

def _persist_pr_to_session(spec_id: str, pr_url: str, pr_number: int, branch: str) -> None:
    """Stamp PR coords back to v2_sessions for fast lookup on subsequent commits."""
    try:
        with db.get_cursor() as cur:
            cur.execute(
                """
                UPDATE v2_sessions
                   SET pr_url       = %s,
                       pr_number    = %s,
                       branch_name  = %s,
                       updated_at   = now()
                 WHERE id = %s
                """,
                (pr_url, int(pr_number) if pr_number else None, branch, spec_id),
            )
    except Exception as e:  # noqa: BLE001
        print(f"[pr_lifecycle] persist PR coords failed: {e}", flush=True)
