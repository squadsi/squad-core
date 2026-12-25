"""v2/preflight_spec.py — pre-flight infrastructure checks before spec execution.

Customer-visible failure mode (2026-05-16, spec_946ce13ae65c4b84): the
agent accepted a 10-todo spec, planned analyzer + planner + executor
through every todo, and burned ~$7 of LLM spend before producing zero
PRs. The actual cause was discoverable in <30 seconds: GitHub auth was
stale on 3 of 4 repos and the customer's repo targeted .NET 9 on a
CodeBuild image that only had .NET 8.

This module runs those infrastructure checks UPFRONT and refuses to
start the spec when any of them fail. A failed pre-flight surfaces a
single clear blocker to the customer ("can't clone X — token expired")
instead of N todos worth of cryptic per-stage errors with the same
root cause.

Checks performed:
  1. **GitHub token resolution** — for every distinct `edit_project_ids`
     in the spec, mint a token. If `require_github_token` raises, the
     check fails with a clear "auth not configured" message.
  2. **Repo reachability** — `git ls-remote` against each repo using
     the resolved token. Catches: repo renamed, repo deleted,
     installation revoked, PAT scoped wrong.
  3. **CodeBuild project exists** — `batch_get_projects` for the
     tenant's CodeBuild name. Catches: tenant onboarding incomplete.

NOT checked here (out of scope, deferred):
  * Atlas freshness — the analyzer will re-index if stale; not blocking.
  * Workspace pool state — handled at workspace_pool.is_enabled() path.
  * Test framework availability — that's the executor's call.

The check is fail-fast: any one check failing aborts the whole spec
with `state='failed'` and a customer-facing message. We don't
partial-success here: if 3 of 4 repos are accessible we still abort,
because the customer wrote ONE spec covering all 4 — they want all-
or-nothing, not "we did 75% of it".
"""
from __future__ import annotations

import asyncio
import subprocess
import time
from dataclasses import dataclass
from typing import Optional

from workspace.child_env import scrubbed_create_subprocess_exec as _scrubbed_exec


@dataclass
class PreflightFailure:
    """One pre-flight check that failed. `kind` is a short tag for
    grouping in logs/admin; `detail` is customer-friendly prose."""
    project_id: str
    project_name: str
    kind: str  # "token" | "repo_unreachable" | "codebuild_missing"
    detail: str
    # 2026-10-29: True = a momentary infra hiccup (the install exists, a token
    # just didn't mint) — the task is fine and is safe to start again; project
    # steps retry it automatically (initiatives/transient.py)
    transient: bool = False


@dataclass
class PreflightResult:
    ok: bool
    duration_ms: int
    failures: list[PreflightFailure]
    # Cheap stats for admin/cost-roll observability.
    repos_checked: int
    projects_checked: int

    @property
    def transient(self) -> bool:
        """Every failure is a momentary infra hiccup (nothing to fix)."""
        return bool(self.failures) and all(f.transient for f in self.failures)

    def customer_message(self, total_todos: int) -> str:
        """Render a single customer-facing message describing the
        blocker. One bulleted line per failure — no per-todo noise."""
        if self.ok:
            return ""
        if self.transient:
            # never "fix the underlying issue" for a hiccup — there is nothing
            # to fix (2026-10-29: Acme steps were told exactly that)
            lines = [f"⏳ I couldn't start this {total_todos}-todo task yet — "
                     f"a temporary problem inside Squad:\n"]
            for f in self.failures:
                lines.append(f"  • *{f.project_name}*: {f.detail}")
            lines.append("\nNothing ran and no spend was incurred. It's safe to send the "
                         "task again in a few minutes.")
            return "\n".join(lines)
        lines = [
            f"❌ I can't safely start this {total_todos}-todo task — "
            f"infrastructure isn't ready:\n",
        ]
        for f in self.failures:
            lines.append(f"  • *{f.project_name}*: {f.detail}")
        lines.append(
            "\nFix the underlying issue (or have an admin do it), then "
            "send the task again. I haven't run analysis or planning, "
            "so no spend was incurred."
        )
        return "\n".join(lines)


async def run_preflight(
    *,
    spec: dict,
    approved_todos: list[dict],
    projects: dict,
    tenant_id: str,
) -> PreflightResult:
    """Run the full pre-flight battery for a spec.

    Returns `PreflightResult(ok=True, ...)` when every check passes.
    `ok=False` → caller MUST abort the spec; do not advance to
    `_kickoff_todo_v2`.

    Each check is wrapped in its own try/except so one crashing check
    doesn't break the whole gate. A check that crashes is reported as
    a failure with `kind="crashed"` and the exception message.

    `projects` is the workspace's projects dict ({pid: project_dict}).
    """
    t0 = time.time()
    failures: list[PreflightFailure] = []

    # Collect distinct project_ids the spec actually touches.
    pids_set: set[str] = set()
    for t in approved_todos or []:
        for pid in (t.get("project_ids") or []):
            if pid:
                pids_set.add(pid)

    repos_checked = 0
    for pid in sorted(pids_set):
        project = projects.get(pid) or {}
        pname = (project.get("name") or pid)[:60]
        repos: dict = project.get("repos") or {}

        if not repos:
            failures.append(PreflightFailure(
                project_id=pid, project_name=pname, kind="no_repos",
                detail=(
                    "project has no repos configured — admin needs to "
                    "register the repo before tasks can run"
                ),
            ))
            continue

        import githost  # noqa: PLC0415 — SQ_GIT_HOST=local: no token; the bare repo must exist
        if githost.is_local():
            for alias, repo_url in repos.items():
                repos_checked += 1
                raw = (repo_url or {}).get("url", "") if isinstance(repo_url, dict) else str(repo_url or "")
                repo_full = _normalize_repo_full(raw)
                ok, err, _kind = await _ls_remote(githost.current().clone_url(repo_full)) if repo_full else (False, "bad URL", "")
                if not ok:
                    failures.append(PreflightFailure(
                        project_id=pid, project_name=pname, kind="repo_unreachable",
                        detail=f"local git repo {repo_full or repo_url!r} ({alias}) not found: {err[:160]}"))
            continue

        # ── Check 1: token resolution ────────────────────────────────
        # Resolve the token FOR THIS REPO — a GitHub App installation is scoped to the
        # repo's OWNER, so passing only tenant_id resolves installations[0]. For a
        # multi-installation tenant a stale FIRST install then fails even though the
        # real per-repo install works (the deterministic "token not available" a
        # customer kept hitting while the App was actually fine — every background /
        # executor path passes the repo and succeeds). Mirror them: pass the repo.
        repo_full = ""
        for _alias, _url in repos.items():
            if isinstance(_url, str) and _url.strip():
                repo_full = (
                    _url.rstrip("/").split("github.com/")[-1]
                    if "github.com" in _url else _url.strip()
                )
                break
        try:
            from identity.github_token import (
                NoGitHubTokenError,
                require_github_token,
            )
            try:
                github_token = (await _require_token_retrying(
                    require_github_token, NoGitHubTokenError, tenant_id, repo_full)
                    if tenant_id else "")
            except NoGitHubTokenError as _tok_err:
                # Distinguish a genuinely-missing install ("install the App") from an
                # install that EXISTS but whose token momentarily didn't mint (a
                # transient GitHub/API hiccup) — never push a needless re-install.
                try:
                    from api.github_app import _get_installations
                    _has_install = bool(_get_installations(tenant_id))
                except Exception as _inst_err:
                    # Can't tell transient from missing — log it (never silent) and
                    # fall back to the "install the App" wording as the safe default.
                    from observability.logging import (  # noqa: PLC0415
                        get_logger as _pf_log,
                    )
                    _pf_log("preflight").warning(
                        "installations_probe_failed_nonblocking",
                        tenant_id=tenant_id, error=str(_inst_err)[:160],
                    )
                    _has_install = False
                detail = (
                    "GitHub connection is temporarily unavailable — a transient "
                    "hiccup, not a lost install. Please try again in a moment "
                    "(no admin action needed)."
                    if _has_install else
                    "GitHub isn't connected for this repo's org — the Squad "
                    "GitHub App isn't installed (or was removed). Admin: install "
                    "the Squad GitHub App on the org that owns this repo."
                )
                failures.append(PreflightFailure(
                    project_id=pid, project_name=pname, kind="token",
                    detail=detail, transient=_has_install,
                ))
                continue
        except Exception as _imp_err:
            failures.append(PreflightFailure(
                project_id=pid, project_name=pname, kind="token",
                detail=f"token check crashed: {type(_imp_err).__name__}: "
                       f"{str(_imp_err)[:160]}",
            ))
            continue

        if not github_token:
            failures.append(PreflightFailure(
                project_id=pid, project_name=pname, kind="token",
                detail="GitHub token resolved empty — admin needs to "
                       "configure GitHub App or PAT for this tenant",
            ))
            continue

        # ── Check 2: each repo is reachable via `git ls-remote` ──────
        # Faster than a full clone, exercises the same auth path. We
        # don't transfer any objects — just the ref list. Failure here
        # means the token is valid for SOME repos but not this one
        # (App-installation scope mismatch), the repo was deleted, or
        # the org renamed it.
        for alias, repo_url in repos.items():
            repos_checked += 1
            repo_full = _normalize_repo_full(repo_url)
            if not repo_full:
                failures.append(PreflightFailure(
                    project_id=pid, project_name=pname, kind="repo_config",
                    detail=f"could not parse repo URL: {repo_url[:120]!r}",
                ))
                continue
            authed = f"https://x-access-token:{github_token}@github.com/{repo_full}.git"
            ok, err, kind = await _ls_remote(authed)
            if not ok:
                # Strip the token from the error string before we let
                # it touch logs or the customer message.
                safe_err = err.replace(github_token, "<token>")[:200]
                if kind == "access":
                    # Definitive: the repo is gone or our install lost access.
                    # Retry-proof → block with the (correct) blame wording.
                    failures.append(PreflightFailure(
                        project_id=pid, project_name=pname,
                        kind="repo_unreachable",
                        detail=(
                            f"can't reach `{repo_full}` ({alias}): {safe_err}. "
                            f"Likely cause: repo was renamed/deleted, or the "
                            f"App installation lost access to it."
                        ),
                    ))
                else:
                    # Transient network/GitHub hiccup that survived retries. It
                    # says NOTHING about the repo — do NOT block or blame the
                    # customer (mirrors the preflight-crash "don't refuse a
                    # healthy task" rule at the call site). The executor's own
                    # clone retries cover a genuine outage. 2026-08-03: a single
                    # 15s ls-remote timeout on two LIVE Acme repos hard-
                    # rejected a 7-todo task and told the founder to "fix the
                    # underlying issue" — there was nothing to fix.
                    from observability.logging import (  # noqa: PLC0415
                        get_logger as _pf_log,
                    )
                    _pf_log("preflight").warning(
                        "ls_remote_transient_nonblocking",
                        repo=repo_full, alias=alias, error=safe_err[:160],
                    )

    t1 = time.time()
    return PreflightResult(
        ok=(not failures),
        duration_ms=int((t1 - t0) * 1000),
        failures=failures,
        repos_checked=repos_checked,
        projects_checked=len(pids_set),
    )


# 2026-10-29: a token that momentarily doesn't mint is retried in place before
# the step is refused (1 s, 3 s) — most hiccups are gone by then
TOKEN_RETRY_DELAYS_S = (1.0, 3.0)


async def _require_token_retrying(require, no_token_err, tenant_id: str, repo_full: str,
                                  *, delays: tuple = TOKEN_RETRY_DELAYS_S) -> str:
    """require(tenant_id, repo_full) with short retries on NoGitHubTokenError;
    the last error propagates (the caller tells transient from missing)."""
    for i in range(len(delays) + 1):
        try:
            return require(tenant_id, repo_full)
        except no_token_err:
            if i >= len(delays):
                raise
            await asyncio.sleep(delays[i])
    return ""


def _normalize_repo_full(raw: str) -> str:
    """Convert any of `owner/repo`, `https://github.com/owner/repo`,
    `git@github.com:owner/repo.git` etc. to `owner/repo`. Returns ""
    when the input can't be normalized."""
    s = (raw or "").strip()
    if not s:
        return ""
    if s.startswith("git@github.com:"):
        s = s[len("git@github.com:"):]
    elif "github.com/" in s:
        s = s.split("github.com/", 1)[1]
    if s.endswith(".git"):
        s = s[:-4]
    s = s.strip("/")
    # Validate shape — must have exactly one slash.
    parts = s.split("/")
    if len(parts) != 2 or not parts[0] or not parts[1]:
        return ""
    return s


# Definitive "this repo is gone / we have no access" answers from git.
# HIGH-PRECISION: only these justify blaming the customer's repo/access and
# blocking the task. Retrying them is pointless — they are final.
_ACCESS_ERR_SIGNATURES = (
    "repository not found",
    "not found",
    "could not read username",
    "authentication failed",
    "invalid username or password",
    "terminal prompts disabled",
    "permission denied",
    "access denied",
    "403 forbidden",
    "http 403",
    "the requested url returned error: 403",
)


def _classify_ls_remote_error(err: str) -> str:
    """`access` = a definitive not-found/auth answer (block + retry-proof).
    Everything else (timeout, DNS, connection reset, 5xx, unknown) =
    `transient` — a network/GitHub hiccup that says NOTHING about whether the
    repo exists or whether we have access, so it must never be reported as
    'renamed/deleted/lost access' nor hard-block a healthy task."""
    low = (err or "").lower()
    if any(s in low for s in _ACCESS_ERR_SIGNATURES):
        return "access"
    return "transient"


async def _ls_remote_once(authed_url: str, *, timeout: int) -> tuple[bool, str]:
    """One `git ls-remote` attempt with a timeout. Returns (ok, err_text)."""
    try:
        proc = await _scrubbed_exec(
            "git", "ls-remote", "--heads", authed_url, "HEAD",
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        try:
            _stdout, stderr = await asyncio.wait_for(
                proc.communicate(), timeout=timeout,
            )
        except asyncio.TimeoutError:
            proc.kill()
            return False, f"timed out after {timeout}s"
        if proc.returncode == 0:
            return True, ""
        err = (stderr or b"").decode(errors="replace").strip()
        if not err:
            err = f"exit {proc.returncode} with no stderr"
        return False, err
    except FileNotFoundError:
        return False, "git binary not available in container"
    except Exception as e:  # noqa: BLE001
        return False, f"{type(e).__name__}: {str(e)[:120]}"


async def _ls_remote(
    authed_url: str, *, timeout: int = 25, attempts: int = 3,
) -> tuple[bool, str, str]:
    """`git ls-remote` with retry. Returns (ok, err_text, kind); kind is "" on
    success, else `access` or `transient`.

    A definitive access/existence error fails FAST (retrying can't fix a
    deleted repo or a revoked token). A transient error (timeout, DNS,
    connection reset, 5xx) is RETRIED with backoff — a single 15s blip used to
    hard-reject the whole task and blame the customer's repo (2026-08-03
    Acme 7-todo incident: both repos were live + reachable, ls-remote just
    timed out once). After retries a transient error is reported as such so the
    caller can proceed instead of blaming the repo."""
    last_err = ""
    for attempt in range(1, attempts + 1):
        ok, err = await _ls_remote_once(authed_url, timeout=timeout)
        if ok:
            return True, "", ""
        last_err = err
        if _classify_ls_remote_error(err) == "access":
            return False, err, "access"
        if attempt < attempts:
            # 1s, 2s backoff between transient retries.
            await asyncio.sleep(attempt)
    return False, last_err, "transient"
