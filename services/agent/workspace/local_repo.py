"""
local_repo.py — Local Repository Manager

Single source of truth for all repo operations. Clones repos locally,
keeps them updated, and provides fast file access.

Architecture:
- Repos cloned to: /workspaces/{project_id}/{repo_alias}/
- Auto-pull on first access if stale (configurable)
- All file reads/writes happen locally
- GitHub API only for push/PR operations
"""

import os
import shutil
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from threading import Lock

from identity.github_token import get_github_token
from workspace.safe_subprocess import safe_run

# Base path for all local repos.
# MUST be a persistent directory — /tmp is wiped on restart, which forces
# a re-clone on every server restart and breaks tool access when auth is unavailable.
# Default: ./data/workspaces relative to the agent service CWD.
WORKSPACES_ROOT = Path(os.getenv("WORKSPACES_PATH", "./data/workspaces"))

# How long before a repo is considered stale (seconds)
STALE_THRESHOLD = int(os.getenv("REPO_STALE_SECONDS", "300"))  # 5 minutes default

# How long an on-disk clone can survive without a successful sync before
# we refuse to serve it as if it were current. If pulls fail with auth
# errors AND the last successful sync is older than this, `ensure_repo`
# raises `PullAuthError` instead of silently returning the (now stale)
# on-disk version. Tunable via env for incident response; default 30 min.
_STALE_TOLERANCE_S = int(os.getenv("REPO_STALE_TOLERANCE_S", "1800") or 1800)

# ── 2026-06-07 incident fix — adaptive stale tolerance ────────────────
# After the first auth failure for an owner, drop the tolerance to 5 min
# for any SUBSEQUENT auth failure within the recurrence window. Rationale:
# a single transient auth failure with a fresh disk copy is fine to serve
# stale (network blip, GitHub burp); a SECOND auth failure within 60s
# proves the failure isn't transient and that we're shipping arbitrarily
# stale code to the executor (the Acme payment-spec failure mode).
# Per-owner because installation tokens are owner-scoped — one rotted
# installation shouldn't shrink the tolerance for unrelated repos.
_STALE_TOLERANCE_DEGRADED_S = int(
    os.getenv("REPO_STALE_TOLERANCE_DEGRADED_S", "300") or 300
)
_AUTH_FAIL_RECURRENCE_WINDOW_S = int(
    os.getenv("REPO_AUTH_FAIL_RECURRENCE_WINDOW_S", "60") or 60
)
# Per-owner timestamp of the most recent auth failure. Keyed on lowercase
# owner so cache B's keying scheme is consistent.
_AUTH_FAIL_LAST_SEEN: dict[str, float] = {}


def _record_auth_failure(repo_full_name: str) -> None:
    """Mark a repo owner as having a recent auth failure. Called by
    `pull()` whenever git rejects credentials. The recurrence-window
    check downstream uses this to tighten the stale tolerance."""
    if not repo_full_name or "/" not in repo_full_name:
        return
    owner = repo_full_name.split("/", 1)[0].strip().lower()
    if owner:
        _AUTH_FAIL_LAST_SEEN[owner] = time.time()


def _stale_tolerance_for(repo_full_name: str) -> int:
    """Return the stale tolerance to apply RIGHT NOW for this repo.
    If the owner has had an auth failure within the recurrence window,
    return the degraded (shorter) tolerance. Otherwise the default."""
    if not repo_full_name or "/" not in repo_full_name:
        return _STALE_TOLERANCE_S
    owner = repo_full_name.split("/", 1)[0].strip().lower()
    last = _AUTH_FAIL_LAST_SEEN.get(owner)
    if last and (time.time() - last) <= _AUTH_FAIL_RECURRENCE_WINDOW_S:
        return _STALE_TOLERANCE_DEGRADED_S
    return _STALE_TOLERANCE_S

# ── 2026-05-18 (Phase B: B3) ──
# Clone-lock cache. Key shape changed from `repo_alias` (str) to
# `(project_id, repo_alias)` so two unrelated projects that happen to
# share an alias (e.g. both have a "frontend" repo) don't serialize
# against each other. The Lock dict itself is initialized via
# `setdefault` so concurrent first-time access can't create two
# different Lock objects for the same key.
_clone_locks: dict[tuple[str, str], Lock] = {}
_clone_locks_init_lock = Lock()

# Permanent-failure memoization for clone attempts. Without this every
# tool call (read_file / list_directory / find_files / ...) that touches
# a broken repo runs `git clone` from scratch — discovery's 44 LLM
# rounds × ~3 tool calls each = ~130 git invocations per stuck session,
# all returning the same exit-128 error.
#
# ── 2026-05-18 (Phase B: B9) ──
# Key shape was `(project_id, repo_alias)`. With multi-tenant shared
# project_ids that was too coarse: one tenant's broken installation
# could block every other tenant on the same project for 120s. Now
# `(tenant_id, project_id, repo_alias)`. Tenants without a tenant_id
# (operator/admin paths) hash under `("",...)`.
# Value: (error_text, expires_ts). The TTL lets the system self-heal
# if the operator fixes auth (PAT rotated, App installed). Bypass
# entirely with SQ_CLONE_FAILURE_CACHE_DISABLED=true for debugging.
_CLONE_FAILURE_CACHE: dict[tuple[str, str, str], tuple[str, float]] = {}
_CLONE_FAILURE_TTL_SEC = int(os.getenv("SQ_CLONE_FAILURE_TTL_SEC", "120") or 120)


class CloneFailedPermanently(RuntimeError):
    """Raised when a clone has failed and the failure is cached. Distinct
    from CalledProcessError so callers can short-circuit retry loops
    (discovery gateway, executor read_file) instead of treating it like
    a transient git error."""

    def __init__(self, project_id: str, repo_alias: str, message: str):
        self.project_id = project_id
        self.repo_alias = repo_alias
        super().__init__(message)


class PullAuthError(RuntimeError):
    """Raised by `pull()` when git rejects authentication (token stale,
    PAT revoked, App uninstalled). `ensure_repo` propagates this when
    the on-disk clone is too stale to trust — that's the signal the
    pipeline needs to fail the milestone loudly instead of analyzing
    a snapshot from N hours ago. Distinct from `CloneFailedPermanently`
    so callers can tell "we already have a checkout but can't refresh"
    from "we never got off the ground"."""

    def __init__(self, project_id: str, repo_alias: str, message: str):
        self.project_id = project_id
        self.repo_alias = repo_alias
        super().__init__(message)


class ExecutorAuthDegraded(RuntimeError):
    """Raised by V2 write tools (edit_file, write_file, create_branch,
    commit, push) when a prior READ in the same `build_local_tools`
    instance failed with `PullAuthError` / `CloneFailedPermanently` /
    `AppTokenUnavailable` against the same repo. Carries `repo_alias`
    + `project_id` so the executor wrapper can mark the milestone
    failed with a clean classified reason.

    Why this exception exists
    -------------------------
    2026-06-07 Acme payment-spec incident: stale GitHub App
    installation token caused `read_file` to return the literal string
    `"Error reading file: remote: invalid username or token ..."` —
    the executor LLM treated that as a normal tool result, fell back
    on its prior conversation context, and wrote a NEW file based on
    what it thought the code should look like instead of editing the
    real one. Customer received a PR with garbage code.

    With this guard: any write tool attempted against a repo that has
    auth-failed reads in the same milestone raises immediately. The
    milestone fails cleanly (no PR opened, no half-edit committed) and
    the customer sees a real explanation instead of garbage.
    """

    def __init__(self, project_id: str, repo_alias: str, prior_failure: str):
        self.project_id = project_id
        self.repo_alias = repo_alias
        self.prior_failure = prior_failure
        super().__init__(
            f"auth_degraded: refusing to write to {repo_alias!r} in "
            f"project {project_id} — a prior read in this milestone "
            f"failed with: {prior_failure[:200]}. The milestone is "
            f"aborting cleanly; no PR will be opened. Operator: check "
            f"that the Squad GitHub App is installed on {repo_alias} "
            f"and the prod agent has fresh installation tokens."
        )


class AppTokenUnavailable(RuntimeError):
    """Raised when `_resolve_token` returns "" for a tenant-scoped
    manager. Distinct from `PullAuthError` (real auth rejection by
    GitHub) — this means OUR token resolution timed out / hit a
    transient internal hang BEFORE git even talked to GitHub. The
    cascade-abort classifier maps the `app_token_unavailable:` prefix
    to a customer-friendly "temporary internal issue" message, never
    surfacing the implementation jargon."""

    def __init__(self, project_id: str, repo_alias: str, tenant_id: str):
        self.project_id = project_id
        self.repo_alias = repo_alias
        self.tenant_id = tenant_id
        super().__init__(
            f"app_token_unavailable: token resolution returned empty for "
            f"tenant={tenant_id} repo={repo_alias} (project={project_id}). "
            f"Internal-side retry needed; the customer's GitHub App "
            f"installation is healthy."
        )


def _clone_failure_disabled() -> bool:
    return (os.getenv("SQ_CLONE_FAILURE_CACHE_DISABLED") or "").lower() in ("1", "true", "yes")


def _record_clone_failure(tenant_id: str, project_id: str, repo_alias: str, stderr: str) -> None:
    if _clone_failure_disabled():
        return
    msg = (stderr or "git clone failed").strip()[:400]
    _CLONE_FAILURE_CACHE[(tenant_id or "", project_id, repo_alias)] = (
        msg, time.time() + _CLONE_FAILURE_TTL_SEC,
    )


def _check_clone_failure(tenant_id: str, project_id: str, repo_alias: str) -> str | None:
    if _clone_failure_disabled():
        return None
    cached = _CLONE_FAILURE_CACHE.get((tenant_id or "", project_id, repo_alias))
    if not cached:
        return None
    msg, expires = cached
    if time.time() >= expires:
        _CLONE_FAILURE_CACHE.pop((tenant_id or "", project_id, repo_alias), None)
        return None
    return msg


def _clear_clone_failure(tenant_id: str, project_id: str, repo_alias: str) -> None:
    _CLONE_FAILURE_CACHE.pop((tenant_id or "", project_id, repo_alias), None)


# Patterns in `git clone` stderr that indicate the failure is TRANSIENT
# (race with a sibling clone, transient network, ENOSPC) — NOT a
# permanent repo-missing / auth-rejected condition. Transient failures
# must NOT be cached, otherwise one race poisons the next 120 s of
# every spec on the project.
_TRANSIENT_CLONE_PATTERNS = (
    "destination path",                        # exists / not empty
    "already exists and is not empty",
    "fatal: cannot create directory",
    "no space left on device",
    "could not resolve host",                  # DNS hiccup
    "could not read from remote",              # often transient
    "early eof",                               # mid-clone network drop
    "the remote end hung up unexpectedly",
    "operation timed out",
    "connection reset by peer",
    "ssl_read",                                 # tls flap
    "rpc failed; curl",                        # transient HTTP/2 issue
    "index-pack failed",                        # corrupt mid-clone
)

# Patterns that mean the repo is genuinely unreachable — caching IS
# correct (saves customer-facing rounds + bedrock $ for dead repos).
_PERMANENT_CLONE_PATTERNS = (
    "repository not found",                    # 404
    "could not read username",                 # cred prompt (no token)
    "authentication failed",                   # 401
    "permission denied",                        # 403
    "support for password authentication was removed",
    "invalid username or token",
    "remote: write access not granted",
)


def _is_transient_clone_error(returncode: int, stderr: str) -> bool:
    """True when the clone error is a TRANSIENT failure (network blip,
    sibling-process race, disk pressure). False when it's a PERMANENT
    failure (repo missing, auth dead).

    On ambiguous text we fall back to PERMANENT — better to cache a
    real auth issue 120s than to retry a dead URL forever."""
    if not stderr:
        return False
    low = stderr.lower()
    # Permanent patterns trump transient — if BOTH match, classify as permanent.
    for p in _PERMANENT_CLONE_PATTERNS:
        if p in low:
            return False
    for p in _TRANSIENT_CLONE_PATTERNS:
        if p in low:
            return True
    return False

# Process-wide read cache. Key = (abs_path, mtime_ns, size, encoding).
# Sibling analyses on the same workspace reuse content instead of re-
# reading from disk. Invalidates automatically on mtime/size change.
# Capped at 256 entries to keep memory bounded.
_FILE_READ_CACHE: dict[tuple, str] = {}
_FILE_CACHE_STATS: dict[str, int] = {"hits": 0, "misses": 0}


def _invalidate_file_cache_for(abs_path: str) -> None:
    """Drop every `_FILE_READ_CACHE` entry whose first key element
    matches `abs_path`. Called from `write_file` so a same-path read
    immediately after a write never serves stale content on coarse-
    mtime filesystems. O(N) in cache size; cap is 256 so worst-case
    a few microseconds.

    Phase B: B7 fix.
    """
    stale_keys = [k for k in _FILE_READ_CACHE if k and k[0] == abs_path]
    for k in stale_keys:
        _FILE_READ_CACHE.pop(k, None)


def file_cache_stats() -> dict[str, int]:
    """Snapshot of read-cache hit/miss counters for admin/debug views."""
    return dict(_FILE_CACHE_STATS)


@dataclass
class RepoInfo:
    """Information about a local repository."""
    path: Path
    remote_url: str
    current_branch: str
    last_pull: float  # timestamp
    is_dirty: bool


class LocalRepoManager:
    """
    Manages local repository clones for a project.

    Usage:
        mgr = LocalRepoManager(project_id, repos={"api": "org/api-repo"}, github_token="...")

        # Get local path (clones if needed, pulls if stale)
        path = mgr.ensure_repo("api")

        # Read file
        content = mgr.read_file("api", "src/main.py")

        # Write file
        mgr.write_file("api", "src/main.py", new_content)

        # Push changes
        mgr.push_branch("api", "feature/fix-bug")
    """

    def __init__(self, project_id: str, repos: dict, github_token: str = "",
                 tenant_id: str = None):
        """
        Args:
            project_id: Unique project identifier
            repos: Dict of {alias: "owner/repo"} OR {alias: {"url": ..., "branch": ...}}.
                The rich-dict form lets project metadata pin a non-`main`
                default branch (added 2026-05-11; before that the cloner
                always tried `-b main` first and only retried without
                `-b` on failure — slow + fragile).
            github_token: GitHub token for clone/push operations. If empty,
                falls back to (1) the tenant's GitHub App installation
                token via api.github_app.get_token_for_tenant when
                tenant_id is supplied, then (2) the global PAT via
                identity.github_token.get_github_token(). Resolution
                runs lazily on first auth-needing op.
            tenant_id: Optional tenant identifier used for App-token lookup.
        """
        self.project_id = project_id
        self.tenant_id = tenant_id
        # Normalize to flat {alias: "owner/repo"} for self.repos; capture
        # any per-alias branch hints on self.repo_branches.
        self.repos: dict[str, str] = {}
        self.repo_branches: dict[str, str] = {}
        for alias, info in (repos or {}).items():
            if isinstance(info, dict):
                url = info.get("url") or info.get("full_repo") or ""
                br = info.get("branch")
                self.repos[alias] = url
                if br:
                    self.repo_branches[alias] = br
            else:
                self.repos[alias] = str(info or "")
        # Lazy token: callers that pass empty string get the App / global
        # fallback when an auth-needing op actually runs. Storing "" here
        # (instead of eagerly resolving) lets _resolve_token re-fetch
        # after a token rotation without recreating the manager.
        self._explicit_token = github_token or ""
        self.github_token = self._resolve_token()
        self.workspace_path = WORKSPACES_ROOT / project_id
        self.workspace_path.mkdir(parents=True, exist_ok=True)

        # Track last pull times
        self._last_pull: dict[str, float] = {}
        # Track last SUCCESSFUL sync with remote (clone or pull that
        # actually completed). `_last_pull` updates on attempt; this
        # only updates on success. `ensure_repo` checks the latter when
        # a pull's auth fails — if the last successful sync is too old,
        # we refuse to serve the on-disk version because we have no
        # idea how far behind remote it is.
        self._last_successful_sync: dict[str, float] = {}

    def _resolve_token(self) -> str:
        """Return the best available GitHub token for this manager. Order:
        tenant App installation (sync path via identity.github_token,
        which has its own 50min cache that auto-refreshes when
        installation tokens expire) → explicit constructor arg →
        global PAT.

        ── 2026-05-15 fix (b2bService failure) ──
        Previous order put `self._explicit_token` FIRST. If a caller
        passed in an App-installation token at construction time, that
        token would be returned forever — even after its 1-hour
        installation token lifetime expired. By minute 60 GitHub
        rejected every clone/pull with "Invalid username or token". By
        minute 60+, the only way to recover was to restart the process
        (clears the cached LocalRepoManager). Customers observed:
        b2bService failing on fresh clones while v1API/Studyportal
        worked because their workspaces were already on disk.

        Putting the central token cache (`get_github_token(tenant_id)`)
        FIRST means stale tokens self-heal: when the cache TTL passes
        (50 min < 60 min token lifetime), the next call fetches a
        fresh installation token. The explicit token is now only a
        fallback for the no-tenant-id case (admin / operator).

        The sync `get_github_token(tenant_id)` handles the
        async-in-async case via its own cache, so we delegate to it.
        """
        if self.tenant_id:
            try:
                tok = get_github_token(self.tenant_id) or ""
                if tok:
                    return tok
            except Exception as e:
                print(f"[local_repo] App token resolution failed for {self.tenant_id}: {e}", flush=True)
        # Explicit token from constructor — usable only when the central
        # tenant-scoped cache failed (or tenant_id was empty). Beware:
        # explicit tokens are NOT auto-refreshed; if a caller passes a
        # short-lived App-installation token here, it WILL go stale.
        if self._explicit_token:
            return self._explicit_token
        # Last-ditch global PAT — operator paths only; customer paths
        # should have set tenant_id by now. We don't raise here because
        # repo_manager.py and admin paths legitimately construct managers
        # without tenant context.
        try:
            return get_github_token() or ""  # noqa: empty-tenant-token
        except Exception:
            return ""

    def default_branch(self, repo_alias: str) -> str | None:
        """Return the per-alias pinned default branch if metadata supplied one,
        else None (caller should fall back to `main` with the cloner's
        branch-not-found retry as the safety net).
        """
        return self.repo_branches.get(repo_alias)

    def _get_repo_path(self, repo_alias: str) -> Path:
        """Get local path for a repo."""
        return self.workspace_path / repo_alias

    def _repo_slug(self, repo_alias: str) -> str:
        """Normalize the configured repo value to a bare `owner/repo` slug
        (no scheme, no token, no .git). Shared by the authed + clean URL
        builders so they can't drift."""
        full_repo = (self.repos.get(repo_alias, "") or "").strip()
        if not full_repo:
            raise ValueError(f"Unknown repo alias: {repo_alias}")
        if full_repo.startswith("git@github.com:"):
            full_repo = full_repo[len("git@github.com:"):]
        elif "github.com/" in full_repo:
            full_repo = full_repo.split("github.com/", 1)[1]
        if full_repo.endswith(".git"):
            full_repo = full_repo[:-4]
        return full_repo

    def _clean_remote_url(self, repo_alias: str) -> str:
        """Tokenless https remote URL for `repo_alias`. Used to scrub the
        embedded App token out of .git/config after fetch/clone so the
        secret never rests on disk (2026-06-16 secret-leak fix)."""
        return f"https://github.com/{self._repo_slug(repo_alias)}.git"

    def _run_git_authed(self, repo_alias, repo_path, *git_args, check: bool = True):
        """Run a network git op (fetch/push) with the App token injected
        into origin JUST-IN-TIME, then scrub origin back to the tokenless
        URL in `finally` (2026-06-16 secret-leak fix).

        origin is kept tokenless AT REST so no clone's .git/config ever
        holds a live token. Any op that talks to the remote must route
        through here so it (a) has a valid token and (b) doesn't re-persist
        it. `finally` guarantees the scrub even if the op raises.
        """
        _clean = self._clean_remote_url(repo_alias)
        try:
            try:
                self._run_git(
                    repo_path, "remote", "set-url", "origin",
                    self._get_remote_url(repo_alias), check=False,
                )
            except Exception:
                pass
            return self._run_git(repo_path, *git_args, check=check)
        finally:
            self._run_git(
                repo_path, "remote", "set-url", "origin", _clean, check=False,
            )

    def _get_remote_url(self, repo_alias: str) -> str:
        """Get authenticated remote URL.

        Always re-resolves the token via `_resolve_token` so a stale
        installation token (1h lifetime) can never be sent to GitHub.
        The underlying identity.github_token cache (50min TTL) makes
        this nearly free — single dict lookup on the hot path; only
        crosses the GitHub API on actual expiry.

        ── 2026-05-15 fix (b2bService failure) ──
        Previous implementation only refreshed when `self.github_token`
        was empty. A stale-but-non-empty token would be sent forever,
        producing GitHub's "Invalid username or token" after the App
        token's 1h lifetime expired. With LocalRepoManager cached
        per-project for the whole process lifetime, that meant any
        clone/pull attempted >60min after manager construction failed
        permanently until the agent process restarted.

        ── 2026-05-18 fix (spec_f8daeff87e9e4fea) ──
        When `_resolve_token` returned "" (App token fetch timed out
        upstream) for a tenant-scoped manager, this method used to
        fall through to the UNAUTHENTICATED URL. Git clone on a
        private repo with no creds yields GitHub's "Invalid username
        or token" — a misleading error that points at the customer's
        installation when the real cause is OUR token bridge timing
        out. Customer burned 6 retries × $1.22 on a healthy install.
        Now: when `self.tenant_id` is set and token resolution failed,
        raise `AppTokenUnavailable` — let the higher pipeline retry
        the todo cleanly with a fresh token resolution. Never silently
        degrade to unauth on a tenant-scoped manager.
        """
        full_repo = self.repos.get(repo_alias, "")
        if not full_repo:
            raise ValueError(f"Unknown repo alias: {repo_alias}")

        # Normalize: strip any existing URL prefix to get owner/repo
        full_repo = full_repo.strip()
        if full_repo.startswith("git@github.com:"):
            full_repo = full_repo[len("git@github.com:"):]
        elif "github.com/" in full_repo:
            full_repo = full_repo.split("github.com/", 1)[1]
        if full_repo.endswith(".git"):
            full_repo = full_repo[:-4]

        if __import__("githost").is_local(): return __import__("githost").current().clone_url(full_repo)  # SQ_GIT_HOST=local
        # ALWAYS re-resolve. The token cache in identity.github_token handles dedup + refresh.
        self.github_token = self._resolve_token()

        if self.github_token:
            return f"https://x-access-token:{self.github_token}@github.com/{full_repo}.git"
        # Tenant-scoped manager with empty token = upstream resolution
        # failed transiently. Raise so the higher pipeline retries this
        # todo with a fresh resolution instead of cloning unauth and
        # getting GitHub's misleading "Invalid username or token".
        if self.tenant_id:
            raise AppTokenUnavailable(
                project_id=self.project_id,
                repo_alias=repo_alias,
                tenant_id=self.tenant_id,
            )
        # No tenant_id = operator/admin/CLI path.
        # Phase D: D8 — before falling back to an UNAUTH URL (which
        # 404s on private repos with the misleading "Repository not
        # found"), try the owner-based token lookup. The repo owner
        # is in `full_repo`; some tenant somewhere has an installation
        # on that owner — `get_github_token_for_repo` scans all
        # tenants for the matching installation and returns its
        # token. Used by Coolify preview + indexer paths where there's
        # no tenant context but the repo IS owned by a known tenant.
        if "/" in full_repo:
            try:
                from identity.github_token import get_github_token_for_repo  # noqa: PLC0415
                _operator_token = get_github_token_for_repo(full_repo) or ""
                if _operator_token:
                    return f"https://x-access-token:{_operator_token}@github.com/{full_repo}.git"
            except Exception as _op_tok_err:
                print(
                    f"[local_repo] operator-path token-by-repo lookup "
                    f"failed for {full_repo}: {_op_tok_err}",
                    flush=True,
                )
        # Last-ditch unauth fallback — public repos still need to clone.
        return f"https://github.com/{full_repo}.git"

    def _get_lock(self, repo_alias: str) -> Lock:
        """Get a lock for a specific repo to prevent concurrent clones.

        ── 2026-05-18 (Phase B: B3) ──
        Key on `(project_id, repo_alias)` not just `repo_alias`. Two
        projects that both call their first repo "frontend" (common
        pattern) no longer serialize their clones against each other.

        The `setdefault` + outer `_clone_locks_init_lock` makes the
        dict-write itself thread-safe. Pre-fix the racy
        `if alias not in d: d[alias] = Lock()` pattern could create
        two different Lock objects for the same key.
        """
        key = (self.project_id, repo_alias)
        existing = _clone_locks.get(key)
        if existing is not None:
            return existing
        with _clone_locks_init_lock:
            return _clone_locks.setdefault(key, Lock())

    def _run_git(self, repo_path: Path, *args, check: bool = True, deadline: int = 900):
        """Run a git command in the repo directory via safe_run.

        Returns a SafeRunResult. When check=True and the command failed,
        raises CalledProcessError for backward compatibility with existing
        callers. The 900s deadline is a deadlock-breaker for git operations
        that deadlock on inherited pipes — real git ops finish in seconds.
        """
        cmd = ["git"] + list(args)
        r = safe_run(cmd, cwd=str(repo_path), deadline_seconds=deadline)
        if check and not r.ok:
            raise subprocess.CalledProcessError(
                returncode=r.returncode or -1,
                cmd=cmd,
                output=r.stdout,
                stderr=r.stderr or r.error,
            )
        # Return a CompletedProcess-shaped object so legacy .stdout / .returncode
        # accessors keep working.
        return subprocess.CompletedProcess(
            args=cmd, returncode=r.returncode,
            stdout=r.stdout, stderr=r.stderr,
        )

    def is_cloned(self, repo_alias: str) -> bool:
        """Check if repo is already cloned."""
        repo_path = self._get_repo_path(repo_alias)
        return (repo_path / ".git").exists()

    def is_stale(self, repo_alias: str) -> bool:
        """Check if repo needs a pull (based on time threshold)."""
        last_pull = self._last_pull.get(repo_alias, 0)
        return (time.time() - last_pull) > STALE_THRESHOLD

    def _last_sync_ts(self, repo_alias: str) -> float:
        """Return the last successful sync timestamp for this repo.
        In-memory dict first; if empty (process just started but
        checkout pre-dates this process), fall back to the mtime of
        `.git/FETCH_HEAD` which git rewrites on every successful fetch.
        Returns 0 if the repo has never been synced or fetch info is
        unreadable."""
        ts = self._last_successful_sync.get(repo_alias, 0)
        if ts:
            return ts
        try:
            fh = self._get_repo_path(repo_alias) / ".git" / "FETCH_HEAD"
            if fh.exists():
                ts = fh.stat().st_mtime
                self._last_successful_sync[repo_alias] = ts
                return ts
        except Exception:
            pass
        return 0

    def clone(self, repo_alias: str, branch: str | None = None) -> Path:
        """Clone a repository. Thread-safe.

        Branch semantics:
          - branch=None or empty → clone WITHOUT `-b`; git picks the
            remote's default branch. Use this when the caller doesn't
            know the default (most common path) — saves a guaranteed
            failed attempt on repos whose default isn't `main`.
          - branch="some_name" → clone with `-b some_name`. On
            "remote ref not found" we still retry without `-b` as a
            safety net.

        Short-circuits with CloneFailedPermanently when a recent clone
        attempt for the same (project, repo) failed and the failure is
        still within the TTL window (default 120s). Without that, broken
        repos cause discovery / executor LLMs to loop indefinitely
        re-cloning on every tool call (a private repo without a tenant
        token spends ~$3/min burning Bedrock tokens while git keeps
        returning exit 128).
        """
        if branch is not None and not isinstance(branch, str):
            branch = None
        if isinstance(branch, str) and not branch.strip():
            branch = None
        repo_path = self._get_repo_path(repo_alias)

        # Permanent-failure short circuit. We check BEFORE _get_remote_url
        # so we don't even build the auth URL on the hot path.
        # 2026-05-14: if the dir LOOKS cloned (has .git/) we trust that
        # over the cached error — a previous race could have cached a
        # failure for a clone that subsequently succeeded in a sibling
        # thread/process. Without this check, the cache strands a
        # ready-to-use workspace for 120s.
        cached_err = _check_clone_failure(self.tenant_id or "", self.project_id, repo_alias)
        if cached_err and not self.is_cloned(repo_alias):
            try:
                from workspace.index_events import emit as _ev
                _ev(self.project_id, "clone.cached_failure", repo_name=repo_alias,
                    level="warn",
                    message="Skipping clone — recent failure cached",
                    error=cached_err)
            except Exception:
                pass
            raise CloneFailedPermanently(self.project_id, repo_alias, cached_err)

        # 2026-05-14: cheap pre-lock check — if already cloned by a
        # sibling process before we got here, skip the lock + url
        # building entirely. Hot-path optimization that ALSO closes
        # the race window observed at 07:00:37 today (two threads
        # both passing the lock check + both starting clones).
        if self.is_cloned(repo_alias):
            return repo_path

        remote_url = self._get_remote_url(repo_alias)

        with self._get_lock(repo_alias):
            if self.is_cloned(repo_alias):
                return repo_path

            # Remove partial clone if exists
            if repo_path.exists():
                shutil.rmtree(repo_path)

            print(f"[local_repo] Cloning {repo_alias} to {repo_path} (branch={branch or '<remote default>'})")

            # branch=None → no `-b` flag, git uses remote's default branch.
            # 2026-05-11 fix: callers that don't know the default no longer
            # waste a failed attempt on `-b main` before falling back.
            # The branch-not-found retry stays as a safety net for callers
            # that DO pass a specific branch that turns out to be wrong.
            if branch:
                base_args = ["git", "clone", "--depth", "1", "-b", branch, remote_url, str(repo_path)]
            else:
                base_args = ["git", "clone", "--depth", "1", remote_url, str(repo_path)]
            _clone = safe_run(
                base_args,
                deadline_seconds=1800,  # 30 min — a real clone is seconds; watchdog only trips on deadlock
            )
            # Phase D: D5 — repo-rename detection. GitHub returns a 301
            # to the new URL when a repo has been renamed; git's clone
            # follows it transparently and prints a "warning: redirecting
            # to <new_url>" line on stderr. The clone usually still
            # succeeds — but `projects.repos.{alias: "owner/old"}` is
            # now stale, and the next clone (different machine, fresh
            # cache, etc.) may not benefit from the redirect. Emit a
            # REPO_RENAMED event with the new slug so the admin panel
            # can surface a "click to update repo registration" prompt.
            _redirect_line = ""
            for _line in (_clone.stderr or "").splitlines():
                _low = _line.lower()
                if "redirecting to" in _low or "repository moved" in _low:
                    _redirect_line = _line.strip()
                    break
            if _redirect_line:
                try:
                    import re as _re
                    _m = _re.search(
                        r"https?://[^\s]*github\.com/([^/\s]+/[^/\s]+?)(?:\.git)?\b",
                        _redirect_line,
                    )
                    _new_slug = _m.group(1) if _m else ""
                    from workspace.index_events import emit as _ev_rn
                    _ev_rn(
                        self.project_id, "repo.renamed",
                        repo_name=repo_alias,
                        level="warn",
                        message=(
                            f"GitHub reports the repo was renamed/moved "
                            f"— update projects.repos.{repo_alias}"
                        ),
                        details={
                            "registered_slug": self.repos.get(repo_alias, ""),
                            "new_slug_observed": _new_slug,
                            "stderr_line": _redirect_line[:200],
                        },
                    )
                    print(
                        f"[local_repo] REPO_RENAMED detected for {repo_alias}: "
                        f"new_slug={_new_slug or '<not parsed>'}",
                        flush=True,
                    )
                except Exception:
                    pass
            if not _clone.ok:
                _err = (_clone.stderr or _clone.error or "")[:300]
                # Branch-not-found: fall back to the remote's actual default
                if branch and any(m in _err.lower() for m in ("remote branch", "not found in upstream", "couldn't find remote ref")):
                    # retry without -b (repo default); log + heal the stored branch
                    from workspace.branch_resolver import heal_missing_branch  # noqa: PLC0415
                    heal_missing_branch(self._repo_slug(repo_alias), branch, self.project_id)
                    # Cleanup partial clone before retry
                    if repo_path.exists():
                        shutil.rmtree(repo_path)
                    _clone = safe_run(
                        ["git", "clone", "--depth", "1", remote_url, str(repo_path)],
                        deadline_seconds=1800,
                    )
                if not _clone.ok:
                    final_err = (_clone.stderr or _clone.error or "git clone failed")[:400]
                    # 2026-05-14: classify the failure. Cache permanent
                    # failures aggressively (404, auth refusal, repo
                    # actually missing) so callers don't burn rounds
                    # banging on a dead URL. Skip cache for transient
                    # failures (race-with-sibling-process, ENOSPC, network
                    # timeout, exit 128 on "destination exists") so the
                    # next retry actually retries.
                    _is_transient = _is_transient_clone_error(
                        _clone.returncode, final_err,
                    )
                    # Root-cause guard (2026-06-20): a "repository not found" /
                    # auth-style failure on an UNAUTHENTICATED clone URL is NOT
                    # evidence the repo is dead — a private repo always 404s to
                    # an anonymous request. This happens when token resolution
                    # lost a cold-start race (get_github_token_for_repo returned
                    # "" → unauth fallback URL). Caching it "permanent" poisoned
                    # 120s of every read in the run (→ empty discovery →
                    # "couldn't analyze"). Never cache an unauth 404/401.
                    _was_authed = "x-access-token:" in (remote_url or "")
                    _auth_style = any(
                        p in final_err.lower() for p in (
                            "repository not found", "authentication failed",
                            "invalid username or token", "could not read username",
                            "support for password authentication was removed",
                        )
                    )
                    _skip_cache = _is_transient or (_auth_style and not _was_authed)
                    if _skip_cache and _auth_style and not _was_authed:
                        print(
                            f"[local_repo] unauth clone 404/401 for {repo_alias} "
                            f"— token resolution failed, NOT caching as dead "
                            f"(would poison the run)", flush=True)
                    if not _skip_cache:
                        _record_clone_failure(self.tenant_id or "", self.project_id, repo_alias, final_err)
                    try:
                        from workspace.index_events import emit as _ev
                        _ev(self.project_id, "clone.git_exit_nonzero",
                            repo_name=repo_alias,
                            level="warn" if _is_transient else "error",
                            message=(
                                f"git clone {'transient-failed' if _is_transient else 'failed'}"
                                f" (exit {_clone.returncode})"
                            ),
                            details={"branch_tried": branch,
                                     "returncode": _clone.returncode,
                                     "transient": _is_transient,
                                     "stderr_tail": final_err[-300:]},
                            error=final_err)
                    except Exception:
                        pass
                    raise CloneFailedPermanently(
                        self.project_id, repo_alias, final_err,
                    )

            # Fetch all branches (shallow)
            self._run_git(repo_path, "fetch", "--depth", "1", "origin", "+refs/heads/*:refs/remotes/origin/*")

            # ── 2026-06-16 secret-leak fix ──────────────────────────────
            # `git clone <tokenized url>` persists the App token in
            # .git/config's origin. Scrub it to the tokenless URL now that
            # the clone+fetch are done; pull() re-injects it just-in-time
            # for each fetch and scrubs again. Keeps secrets off disk.
            self._run_git(
                repo_path, "remote", "set-url", "origin",
                self._clean_remote_url(repo_alias), check=False,
            )

            self._last_pull[repo_alias] = time.time()
            self._last_successful_sync[repo_alias] = time.time()
            _clear_clone_failure(self.tenant_id or "", self.project_id, repo_alias)
            print(f"[local_repo] Cloned {repo_alias} successfully")

        return repo_path

    def pull(self, repo_alias: str, branch: str = None, force: bool = False) -> bool:
        """Pull latest changes. Returns True if updated. Raises
        `PullAuthError` (auth dead) so callers can fail loud instead of
        reading stale code. Transient failures (network blip) still
        return False — caller's choice whether to bail.

        `force=True` bypasses the post-lock staleness re-check (added
        2026-05-26). Default False is the right choice for the
        ensure_repo hot path — see below for the race it closes.
        Callers like webhook pulls that ALWAYS want a fresh fetch
        should pass force=True explicitly.
        """
        repo_path = self._get_repo_path(repo_alias)

        if not self.is_cloned(repo_alias):
            # branch=None falls through to clone's "use remote default" path.
            self.clone(repo_alias, branch)
            return True

        with self._get_lock(repo_alias):
            # ── 2026-05-26 race-guard: skip redundant pull ──
            # `ensure_repo` checks `is_stale` BEFORE acquiring this
            # lock. When N threads all see stale=True before any of
            # them gets the lock, they each enqueue a pull — and the
            # lock just serializes them: thread 1 pulls and updates
            # `_last_pull`, thread 2 acquires the lock and re-pulls
            # the same just-fetched HEAD, thread 3 same. Observed in
            # production 2026-05-26 (`acmev1` pulled 3× in 5
            # seconds on a single discovery round burst).
            #
            # Re-check inside the lock: if a sibling thread already
            # refreshed within the staleness window, our pull is
            # wasted git work. Skip and return False (matches the
            # existing semantics for "no pull happened"). `force=True`
            # bypasses for callers that genuinely want a fresh fetch
            # regardless (e.g. github webhook handlers reacting to a
            # push event).
            if not force and not self.is_stale(repo_alias):
                return False
            try:
                # ── 2026-06-16 secret-leak fix ──────────────────────────
                # Tokens must NEVER rest in .git/config. Pre-fix this set
                # origin to `https://x-access-token:<token>@github.com/...`
                # and left it there — so every clone's .git/config held a
                # live GitHub App token (observed in a prod workspace's
                # `git remote get-url origin`). The token is only needed
                # for the duration of the fetch. Set it just-in-time, then
                # ALWAYS restore the clean tokenless URL in `finally` — even
                # if the fetch fails — so the secret never persists on disk.
                current_branch = branch or self.get_current_branch(repo_alias)
                _clean_url = self._clean_remote_url(repo_alias)
                try:
                    fresh_url = self._get_remote_url(repo_alias)
                    self._run_git(repo_path, "remote", "set-url", "origin", fresh_url, check=False)
                except Exception:
                    pass
                try:
                    # Stash any local changes
                    self._run_git(repo_path, "stash", "--include-untracked", check=False)
                    # Fetch and reset to origin
                    self._run_git(repo_path, "fetch", "origin", current_branch)
                    self._run_git(repo_path, "reset", "--hard", f"origin/{current_branch}")
                finally:
                    # Scrub the token back out of .git/config regardless of
                    # fetch outcome. check=False: a restore failure must not
                    # mask the real fetch error below.
                    self._run_git(
                        repo_path, "remote", "set-url", "origin",
                        _clean_url, check=False,
                    )

                self._last_pull[repo_alias] = time.time()
                self._last_successful_sync[repo_alias] = time.time()
                print(f"[local_repo] Pulled {repo_alias}/{current_branch}")
                return True
            except subprocess.CalledProcessError as e:
                err_text = (e.stderr or "")
                err_low = (err_text.decode() if isinstance(err_text, bytes) else str(err_text)).lower()
                # ── 2026-05-16 incident fix ──
                # Pre-fix: pull returned False silently on ANY failure.
                # `ensure_repo` ignored the return value, callers kept
                # reading from the on-disk clone. Observed on Example
                # session 267429c3: pulls failed for 73+ min with
                # "Invalid username or token", but tool calls happily
                # served stale code from a checkout that was N days old.
                # The customer thought the agent was analyzing current
                # state; it was analyzing a snapshot.
                # Fix: classify the failure. Permanent auth errors raise
                # `PullAuthError` so ensure_repo can refuse to serve
                # stale code. Transient errors still return False so
                # network blips don't kill in-flight work.
                print(f"[local_repo] Pull failed for {repo_alias}: {err_text}", flush=True)
                if any(p in err_low for p in _PERMANENT_CLONE_PATTERNS):
                    # 2026-06-07 fix: record the owner so subsequent
                    # ensure_repo calls within the recurrence window
                    # use the tighter `_STALE_TOLERANCE_DEGRADED_S`
                    # (5 min instead of 30 min). One auth failure can
                    # be a transient; two within 60s means something
                    # is actually broken and serving stale code lets
                    # the executor commit garbage based on it.
                    _record_auth_failure(self.repos.get(repo_alias, ""))
                    raise PullAuthError(self.project_id, repo_alias, err_low[:300])
                return False

    def ensure_repo(self, repo_alias: str, branch=None, force_pull: bool = False) -> Path:
        """
        Ensure repo is cloned and up-to-date. Main entry point.

        Args:
            repo_alias: Repo alias from project config
            branch: Branch to checkout (default: main)
            force_pull: Force pull even if not stale

        Returns:
            Path to local repo

        Raises:
            CloneFailedPermanently: initial clone failed (auth/404/missing).
            PullAuthError: existing clone, pull failed with auth error,
                AND the on-disk version is too stale to trust (no
                successful sync in this process, or last sync >
                _STALE_TOLERANCE_S ago). Callers must surface this as a
                milestone failure — DO NOT silently use the on-disk
                version.
        """
        # Guard: branch must be a string, not a function/callback
        if branch and not isinstance(branch, str):
            branch = None
        # Honor project-pinned default branch when the caller didn't specify one.
        if not branch:
            branch = self.default_branch(repo_alias)
        repo_path = self._get_repo_path(repo_alias)

        # branch may still be None here — that's intentional. clone() now
        # treats None as "use remote default" instead of coercing to 'main'.
        if not self.is_cloned(repo_alias):
            return self.clone(repo_alias, branch)

        if force_pull or self.is_stale(repo_alias):
            try:
                # Thread `force_pull` into pull() so the new
                # post-lock skip-redundant-pull guard doesn't
                # silently no-op when the caller genuinely wants a
                # fresh fetch regardless of staleness.
                self.pull(repo_alias, branch, force=force_pull)
            except PullAuthError:
                # Auth is permanently broken. Decide whether to serve
                # the on-disk version (tolerable staleness) or fail.
                #
                # 2026-06-07 fix: adaptive tolerance — drops from
                # _STALE_TOLERANCE_S (default 30 min) to
                # _STALE_TOLERANCE_DEGRADED_S (default 5 min) whenever
                # the same owner has had another auth failure in the
                # last `_AUTH_FAIL_RECURRENCE_WINDOW_S` seconds. The
                # pull() call above just recorded THIS failure, so the
                # tightened tolerance kicks in on the SECOND consecutive
                # auth failure for the same owner — a single transient
                # still gets the 30-min benefit-of-the-doubt, but a
                # sustained outage shrinks the stale-serve window to
                # 5 min so we stop committing arbitrarily stale code.
                last_sync = self._last_sync_ts(repo_alias)
                stale_age = time.time() - last_sync if last_sync else float("inf")
                tolerance = _stale_tolerance_for(self.repos.get(repo_alias, ""))
                if stale_age > tolerance:
                    print(
                        f"[local_repo] {repo_alias}: pull auth failed AND last "
                        f"successful sync was {stale_age:.0f}s ago "
                        f"(> {tolerance}s tolerance"
                        f"{' [DEGRADED]' if tolerance == _STALE_TOLERANCE_DEGRADED_S else ''}"
                        f") — refusing to serve stale code, raising PullAuthError",
                        flush=True,
                    )
                    raise
                print(
                    f"[local_repo] {repo_alias}: pull auth failed but on-disk "
                    f"version is fresh ({stale_age:.0f}s old, within "
                    f"{tolerance}s tolerance"
                    f"{' [DEGRADED]' if tolerance == _STALE_TOLERANCE_DEGRADED_S else ''}"
                    f") — serving stale, operator should fix GitHub auth",
                    flush=True,
                )

        # Switch branch if needed
        if branch:
            current = self.get_current_branch(repo_alias)
            if current != branch:
                self.checkout(repo_alias, branch)

        return repo_path

    # ── 2026-05-18 (Phase B: B2) — async wrappers ──────────────────────
    # `clone()` / `pull()` / `ensure_repo()` hold a `threading.Lock`
    # across up to 1800s of synchronous subprocess execution. When
    # called directly from an asyncio coroutine, that freezes the
    # WHOLE event loop — heartbeats miss, cancel polls die, every
    # other in-flight spec starves. The fix is NOT to make these async-
    # native (~30 callers; impractical right now); the fix is to route
    # async callers through `asyncio.to_thread`, which moves both the
    # lock acquisition and the subprocess into a worker thread.
    #
    # These thin wrappers exist so async hot-path callers can drop in
    # an `await mgr.aensure_repo(...)` without rewriting their call.
    # Sync callers continue to use the underlying sync methods unchanged.

    async def aensure_repo(self, repo_alias: str, branch=None, force_pull: bool = False) -> Path:
        """Async-safe `ensure_repo`. Use this from coroutines instead
        of calling `ensure_repo` directly — the underlying subprocess
        + lock can hold the event loop for 30 min on big monorepo
        clones, freezing every other spec."""
        import asyncio as _aio
        return await _aio.to_thread(self.ensure_repo, repo_alias, branch, force_pull)

    async def aclone(self, repo_alias: str, branch: str | None = None) -> Path:
        """Async-safe `clone`. See `aensure_repo` for rationale."""
        import asyncio as _aio
        return await _aio.to_thread(self.clone, repo_alias, branch)

    async def apull(self, repo_alias: str, branch: str = None) -> bool:
        """Async-safe `pull`. See `aensure_repo` for rationale."""
        import asyncio as _aio
        return await _aio.to_thread(self.pull, repo_alias, branch)

    def get_current_branch(self, repo_alias: str) -> str:
        """Get current branch name."""
        repo_path = self._get_repo_path(repo_alias)
        result = self._run_git(repo_path, "rev-parse", "--abbrev-ref", "HEAD")
        return result.stdout.strip()

    def get_head_sha(self, repo_alias: str) -> str:
        """Get the current HEAD commit SHA."""
        repo_path = self._get_repo_path(repo_alias)
        result = self._run_git(repo_path, "rev-parse", "HEAD")
        return result.stdout.strip()

    def checkout(self, repo_alias: str, branch: str, create: bool = False) -> bool:
        """Checkout or create a branch."""
        repo_path = self._get_repo_path(repo_alias)

        try:
            if create:
                # Create new branch from current HEAD
                self._run_git(repo_path, "checkout", "-b", branch)
            else:
                # Try to checkout existing branch
                try:
                    self._run_git(repo_path, "checkout", branch)
                except subprocess.CalledProcessError:
                    # Branch doesn't exist locally, try to fetch it
                    self._run_git_authed(repo_alias, repo_path, "fetch", "origin", branch, check=False)
                    self._run_git(repo_path, "checkout", "-b", branch, f"origin/{branch}")

            print(f"[local_repo] Checked out {repo_alias}/{branch}")
            return True
        except subprocess.CalledProcessError as e:
            print(f"[local_repo] Checkout failed: {e.stderr}")
            return False

    def create_branch(self, repo_alias: str, branch_name: str, base: str = "main") -> bool:
        """Create a new branch from base."""
        repo_path = self._get_repo_path(repo_alias)

        try:
            # Ensure we have latest base
            self._run_git_authed(repo_alias, repo_path, "fetch", "origin", base)
            self._run_git(repo_path, "checkout", "-b", branch_name, f"origin/{base}")
            print(f"[local_repo] Created branch {branch_name} from {base}")
            return True
        except subprocess.CalledProcessError as e:
            print(f"[local_repo] Create branch failed: {e.stderr}")
            return False

    # ═══════════════════════════════════════════════════════════════════
    # File Operations (Local)
    # ═══════════════════════════════════════════════════════════════════

    def read_file(self, repo_alias: str, file_path: str, encoding: str = "utf-8") -> str:
        """Read a file from local repo. Uses a process-wide mtime-keyed cache so
        sibling analyses on the same workspace reuse file reads. Founder-observed
        waste 2026-04-30: 6 parallel analyses re-read `course.component.html`
        (24 KB) 5+ times in 30 seconds. Cache invalidates on file mtime change.
        """
        if (_rr := __import__("workspace.read_ref", fromlist=["_"]).serve(self, "read_file", repo_alias, file_path)) is not None: return _rr  # F2: open-PR read scope (workspace/read_ref.py)
        repo_path = self.ensure_repo(repo_alias)
        full_path = (repo_path / file_path).resolve()

        # Prevent path traversal — file must stay inside repo
        if not str(full_path).startswith(str(repo_path.resolve())):
            raise PermissionError(f"Path traversal blocked: {file_path}")

        if not full_path.exists():
            raise FileNotFoundError(f"File not found: {file_path}")

        if not full_path.is_file():
            raise IsADirectoryError(f"Path is a directory: {file_path}")

        # Cache lookup. Key = (absolute path string, mtime_ns, size, encoding).
        # Any of the three changing invalidates the entry.
        try:
            st = full_path.stat()
            cache_key = (str(full_path), st.st_mtime_ns, st.st_size, encoding)
        except OSError:
            cache_key = None

        if cache_key is not None:
            cached = _FILE_READ_CACHE.get(cache_key)
            if cached is not None:
                _FILE_CACHE_STATS["hits"] += 1
                return cached

        content = full_path.read_text(encoding=encoding)

        if cache_key is not None:
            # Cap cache size at 256 entries (~ tens of MB at typical file
            # sizes; LRU-ish via dict insertion order).
            if len(_FILE_READ_CACHE) >= 256:
                _FILE_READ_CACHE.pop(next(iter(_FILE_READ_CACHE)), None)
            _FILE_READ_CACHE[cache_key] = content
            _FILE_CACHE_STATS["misses"] += 1

        return content

    def read_file_lines(self, repo_alias: str, file_path: str,
                        start: int = 1, end: int = None) -> tuple[str, int]:
        """
        Read specific lines from a file.

        Returns:
            (content, total_lines)
        """
        content = self.read_file(repo_alias, file_path)
        lines = content.splitlines()
        total = len(lines)

        # Convert to 0-indexed
        start_idx = max(0, start - 1)
        end_idx = end if end else total

        selected = lines[start_idx:end_idx]
        return "\n".join(selected), total

    def write_file(self, repo_alias: str, file_path: str, content: str,
                   encoding: str = "utf-8") -> bool:
        """Write content to a file."""
        repo_path = self.ensure_repo(repo_alias)
        full_path = (repo_path / file_path).resolve()

        # Prevent path traversal
        if not str(full_path).startswith(str(repo_path.resolve())):
            raise PermissionError(f"Path traversal blocked: {file_path}")

        # Create parent directories if needed
        full_path.parent.mkdir(parents=True, exist_ok=True)

        full_path.write_text(content, encoding=encoding)
        # ── 2026-05-18 (Phase B: B7) ──
        # Invalidate any `_FILE_READ_CACHE` entries for this path.
        # The cache key includes mtime_ns + size; on filesystems with
        # coarse mtime resolution (some Docker bind mounts, NFS), two
        # writes within the same nanosecond produce the same key —
        # and concurrent readers can serve stale content for the
        # window between writes. Explicit invalidation closes that
        # window. Cheap: a sibling write to the same path is rare.
        _invalidate_file_cache_for(str(full_path))
        return True

    def edit_file(self, repo_alias: str, file_path: str,
                  old_str: str, new_str: str) -> bool:
        """
        Edit a file by replacing old_str with new_str.
        More precise than full file write.
        """
        content = self.read_file(repo_alias, file_path)

        if old_str not in content:
            raise ValueError(f"String not found in file: {old_str[:50]}...")

        # Count occurrences for safety
        count = content.count(old_str)
        if count > 1:
            print(f"[local_repo] Warning: {count} occurrences of old_str found, replacing all")

        new_content = content.replace(old_str, new_str)
        return self.write_file(repo_alias, file_path, new_content)

    def list_dir(self, repo_alias: str, dir_path: str = "") -> list[dict]:
        if (_rr := __import__("workspace.read_ref", fromlist=["_"]).serve(self, "list_dir", repo_alias, dir_path)) is not None: return _rr  # F2: open-PR read scope (workspace/read_ref.py)
        repo_path = self.ensure_repo(repo_alias)
        full_path = repo_path / dir_path if dir_path else repo_path

        if not full_path.exists():
            raise FileNotFoundError(f"Directory not found: {dir_path}")

        items = []
        for item in sorted(full_path.iterdir()):
            # Skip .git directory
            if item.name == ".git":
                continue

            items.append({
                "name": item.name,
                "type": "dir" if item.is_dir() else "file",
                "size": item.stat().st_size if item.is_file() else 0,
            })

        return items

    def file_exists(self, repo_alias: str, file_path: str) -> bool:
        if (_rr := __import__("workspace.read_ref", fromlist=["_"]).serve(self, "file_exists", repo_alias, file_path)) is not None: return _rr  # F2: open-PR read scope (workspace/read_ref.py)
        repo_path = self._get_repo_path(repo_alias)
        return (repo_path / file_path).exists()

    def search_files(self, repo_alias: str, pattern: str, file_glob: str = "*") -> list[dict]:
        """Search for pattern in files using grep extended-regex (ERE).

        Engine is `grep -rEn`. ERE — NOT BRE — so alternation `a|b|c`,
        `+`, `?`, `(group)`, `{n,m}` are all metacharacters with no
        backslash. This matches what callers (the analyzer/executor LLM)
        naturally write and what local_tools.search_codebase documents.

        ── 2026-06-25 root-cause fix ──
        Pre-fix this ran plain `grep -rn` (BRE), where `|` is a LITERAL
        pipe. A model search for `payrequestoffers|PayRequestOffers|...`
        was grepping for the literal string with embedded pipes → 0
        matches for a symbol that was sitting in the clone. The analyzer
        burned all 20 rounds on empty alternation searches, concluded the
        code didn't exist, emitted placeholder analysis, and the planner
        downstream emitted an empty plan (spec_051b8bd2e0fb4bb1, "World
        Cup payrequestoffers"). Every alternation search any agent ever
        ran silently returned nothing. `-E` makes `|` mean alternation.

        Returns:
            List of {file, line_number, content}
        """
        if (_rr := __import__("workspace.read_ref", fromlist=["_"]).serve(self, "search_files", repo_alias, pattern, file_glob)) is not None: return _rr  # F2: open-PR read scope (workspace/read_ref.py)
        repo_path = self.ensure_repo(repo_alias)
        from workspace.search_pattern import normalize  # noqa: PLC0415 — (?i) / \d → ERE (routefix)
        pattern, _icase, _lits = normalize(pattern)

        try:
            result = safe_run(
                ["grep", "-rEn" + ("i" if _icase else ""), "--include", file_glob, "-e", pattern, "."],
                cwd=str(repo_path),
                deadline_seconds=300,  # grep on a large repo shouldn't take >5 min
            )

            matches = []
            for line in result.stdout.splitlines()[:50]:  # Limit results
                parts = line.split(":", 2)
                if len(parts) >= 3:
                    matches.append({
                        "file": parts[0].lstrip("./"),
                        "line": int(parts[1]),
                        "content": parts[2][:200],
                    })

            return matches
        except Exception as e:
            print(f"[local_repo] Search failed: {e}")
            return []

    # ═══════════════════════════════════════════════════════════════════
    # Git Operations (Push to Remote)
    # ═══════════════════════════════════════════════════════════════════

    def commit(self, repo_alias: str, message: str, files: list[str] = None) -> str:
        """
        Commit changes.

        Args:
            files: Specific files to commit. None = all changes.

        Returns:
            Commit SHA
        """
        repo_path = self._get_repo_path(repo_alias)

        # Stage files
        if files:
            for f in files:
                self._run_git(repo_path, "add", f)
        else:
            self._run_git(repo_path, "add", "-A")

        # Check if there are changes to commit
        status = self._run_git(repo_path, "status", "--porcelain")
        if not status.stdout.strip():
            print("[local_repo] No changes to commit")
            return ""

        # Commit
        self._run_git(repo_path, "commit", "-m", message)

        # Get commit SHA
        result = self._run_git(repo_path, "rev-parse", "HEAD")
        sha = result.stdout.strip()
        print(f"[local_repo] Committed: {sha[:8]}")
        return sha

    def push(self, repo_alias: str, branch: str = None, force: bool = False) -> bool:
        """Push branch to remote."""
        repo_path = self._get_repo_path(repo_alias)
        branch = branch or self.get_current_branch(repo_alias)

        # ── 2026-06-16 secret-leak fix ──────────────────────────────────
        # origin is now kept TOKENLESS at rest (clone/pull scrub it), so
        # push must inject the App token just-in-time and scrub it back out
        # in `finally` — same pattern as pull(). Pre-fix push relied on a
        # token persisted in .git/config; that's exactly the leak we
        # removed. A fresh token also dodges the 1h-expiry "Invalid
        # username or token" push failures.
        _clean_url = self._clean_remote_url(repo_alias)
        try:
            try:
                self._run_git(
                    repo_path, "remote", "set-url", "origin",
                    self._get_remote_url(repo_alias), check=False,
                )
            except Exception:
                pass
            args = ["push", "-u", "origin", branch]
            if force:
                args.insert(1, "--force")

            self._run_git(repo_path, *args)
            print(f"[local_repo] Pushed {repo_alias}/{branch}")
            return True
        except subprocess.CalledProcessError as e:
            print(f"[local_repo] Push failed: {e.stderr}")
            return False
        finally:
            # Scrub the token back out regardless of push outcome.
            self._run_git(
                repo_path, "remote", "set-url", "origin", _clean_url,
                check=False,
            )

    def get_diff(self, repo_alias: str, staged: bool = False) -> str:
        """Get diff of changes."""
        repo_path = self._get_repo_path(repo_alias)

        args = ["diff"]
        if staged:
            args.append("--staged")

        result = self._run_git(repo_path, *args)
        return result.stdout

    def get_changed_files(self, repo_alias: str) -> list[str]:
        """Get list of changed files."""
        repo_path = self._get_repo_path(repo_alias)

        result = self._run_git(repo_path, "status", "--porcelain")
        files = []
        for line in result.stdout.splitlines():
            if line.strip():
                # Format: "XY filename" where X=staged, Y=unstaged
                files.append(line[3:].strip())

        return files

    def changed_files_vs_base(
        self, repo_alias: str, branch: str, base: str | None = None,
        *, max_files: int = 60,
    ) -> list[str]:
        """List the files changed on `branch` relative to its merge-base with
        `base` — i.e. the files a sibling milestone JUST created/edited on its
        in-flight branch (2026-09-30 cross-project-visibility fix).

        Fetches `branch` (and `base`) from origin so the answer reflects the
        pushed sibling work even when THIS clone has never seen that branch.
        Uses `git diff --name-only origin/base...origin/branch` (three-dot ⇒
        merge-base range, so unrelated commits already on base don't leak in).

        Bounded + fail-open: any git error → [] (caller treats as "no sibling
        info", planning unchanged). Result is capped at `max_files`.
        """
        branch = (branch or "").strip()
        if not branch:
            return []
        repo_path = self._get_repo_path(repo_alias)
        base_ref = (base or self.default_branch(repo_alias) or "main").strip() or "main"
        try:
            # Ensure the clone exists (base checkout is fine — we only diff refs).
            self.ensure_repo(repo_alias)
            # Fetch both refs JUST-IN-TIME (authed). check=False: a missing
            # branch simply yields no diff below rather than raising.
            self._run_git_authed(repo_alias, repo_path, "fetch", "origin",
                                 branch, base_ref, check=False)
            result = self._run_git(
                repo_path, "diff", "--name-only",
                f"origin/{base_ref}...origin/{branch}",
                check=False,
            )
            if result.returncode not in (0, None):
                return []
            out: list[str] = []
            for line in (result.stdout or "").splitlines():
                p = line.strip()
                if p:
                    out.append(p)
                if len(out) >= max_files:
                    break
            return out
        except Exception as e:  # noqa: BLE001 — advisory read, never fail planning
            print(
                f"[local_repo] changed_files_vs_base({repo_alias}, {branch}) "
                f"skipped: {type(e).__name__}: {str(e)[:120]}",
                flush=True,
            )
            return []

    async def achanged_files_vs_base(
        self, repo_alias: str, branch: str, base: str | None = None,
        *, max_files: int = 60,
    ) -> list[str]:
        """Async-safe `changed_files_vs_base` (fetch + diff can block ~seconds
        on a cold clone). See `aensure_repo` for rationale."""
        import asyncio as _aio
        return await _aio.to_thread(
            self.changed_files_vs_base, repo_alias, branch, base,
            max_files=max_files,
        )

    def read_file_at_ref(
        self, repo_alias: str, file_path: str, ref: str, encoding: str = "utf-8",
    ) -> str:
        """Read a file's contents AT a specific git ref (e.g. a sibling's
        in-flight `origin/<branch>`) WITHOUT switching the working tree —
        `git show ref:path`. Fail-open: any error → "" (caller skips the file).
        Used to surface a sibling milestone's just-created file to the planner.
        """
        repo_path = self._get_repo_path(repo_alias)
        rel = (file_path or "").strip()
        if not rel or ref is None:
            return ""
        try:
            result = self._run_git(
                repo_path, "show", f"{ref}:{rel}", check=False,
            )
            if result.returncode not in (0, None):
                return ""
            return result.stdout or ""
        except Exception as e:  # noqa: BLE001 — advisory read, never fail planning
            print(
                f"[local_repo] read_file_at_ref({repo_alias}, {rel}@{ref}) "
                f"skipped: {type(e).__name__}: {str(e)[:120]}",
                flush=True,
            )
            return ""

    def reset_hard(self, repo_alias: str, branch: str = "main") -> bool:
        """Reset repo to clean state (discards all local changes)."""
        repo_path = self._get_repo_path(repo_alias)

        try:
            self._run_git_authed(repo_alias, repo_path, "fetch", "origin", branch)
            self._run_git(repo_path, "checkout", branch)
            self._run_git(repo_path, "reset", "--hard", f"origin/{branch}")
            self._run_git(repo_path, "clean", "-fd")
            print(f"[local_repo] Reset {repo_alias} to origin/{branch}")
            return True
        except subprocess.CalledProcessError as e:
            print(f"[local_repo] Reset failed: {e.stderr}")
            return False

    # ═══════════════════════════════════════════════════════════════════
    # Repo Info
    # ═══════════════════════════════════════════════════════════════════

    def get_info(self, repo_alias: str) -> RepoInfo:
        """Get information about a repo."""
        repo_path = self._get_repo_path(repo_alias)

        if not self.is_cloned(repo_alias):
            raise ValueError(f"Repo not cloned: {repo_alias}")

        # Check for uncommitted changes
        status = self._run_git(repo_path, "status", "--porcelain")
        is_dirty = bool(status.stdout.strip())

        return RepoInfo(
            path=repo_path,
            remote_url=self.repos.get(repo_alias, ""),
            current_branch=self.get_current_branch(repo_alias),
            last_pull=self._last_pull.get(repo_alias, 0),
            is_dirty=is_dirty,
        )

    def cleanup(self, repo_alias: str = None):
        """Remove local repo clone(s)."""
        if repo_alias:
            repo_path = self._get_repo_path(repo_alias)
            if repo_path.exists():
                shutil.rmtree(repo_path)
                print(f"[local_repo] Removed {repo_alias}")
        else:
            # Remove entire workspace
            if self.workspace_path.exists():
                shutil.rmtree(self.workspace_path)
                print(f"[local_repo] Removed workspace {self.project_id}")


# ═══════════════════════════════════════════════════════════════════════════
# Global manager cache
# ═══════════════════════════════════════════════════════════════════════════
#
# ── 2026-05-18 (Phase B: B1) ──
# Cache key changed from `project_id` to `(project_id, tenant_id)` so
# the same project_id accessed by two different tenants gets two
# isolated managers. Pre-fix: a single shared manager mutated its
# `tenant_id` field in place every time a different tenant called
# `get_manager` for the same project_id. The race could leak Tenant A's
# installation token into Tenant B's clone URL, OR the second tenant
# would skip the upgrade entirely and serve Tenant A's token forever.
#
# Operator/admin paths (no tenant_id) hash under `(project_id, "")` —
# isolated from every customer tenant.
_managers: dict[tuple[str, str], LocalRepoManager] = {}
_managers_init_lock = Lock()


def get_manager(project_id: str, repos: dict[str, str] = None,
                github_token: str = "",
                tenant_id: str = "") -> LocalRepoManager:
    """
    Get or create a LocalRepoManager for a (project_id, tenant_id) pair.

    Caches managers so we don't recreate them. The cache key includes
    tenant_id (Phase B: B1) so concurrent customers on the same
    project never share a manager — and the manager's `tenant_id`
    field is set at construction time and NEVER mutated afterwards.
    Pre-fix the in-place mutation could leak Tenant A's token into
    Tenant B's clone URL during a key-collision race.

    tenant_id is the permanent fix for the 2026-05-14 Example clone
    failure: without it, _resolve_token has no tenant context, the App
    installation token can never be fetched, and the only fallback is
    the global PAT — which for private repos in tenants the global PAT
    doesn't see returns "Repository not found" (404). Pass tenant_id
    from every V2 customer-touching call site (analyzer, executor,
    explorer, planner, classifier).
    """
    cache_key = (project_id, tenant_id or "")
    existing = _managers.get(cache_key)
    if existing is None:
        if not repos:
            raise ValueError(f"Repos dict required for new manager: {project_id} (tenant={tenant_id or '<none>'})")
        with _managers_init_lock:
            existing = _managers.get(cache_key)
            if existing is None:
                existing = LocalRepoManager(
                    project_id, repos, github_token,
                    tenant_id=tenant_id or None,
                )
                _managers[cache_key] = existing
        return existing
    # Cached manager — only honor an explicit token override when the
    # manager has no tenant_id (operator / admin path). With tenant_id
    # set, `_resolve_token` drives — never poison with an opaque token.
    if github_token and not existing.github_token and not existing.tenant_id:
        existing.github_token = github_token
    return existing


def clear_manager(project_id: str, tenant_id: str = "") -> None:
    """Remove a cached manager. When tenant_id is empty, clears EVERY
    cached manager for this project_id (useful for operator cleanup
    paths that don't know which tenants are cached)."""
    if tenant_id:
        _managers.pop((project_id, tenant_id), None)
        return
    # No tenant_id passed — clear all entries for this project_id.
    for key in list(_managers.keys()):
        if key[0] == project_id:
            _managers.pop(key, None)
