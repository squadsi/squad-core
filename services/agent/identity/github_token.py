"""
identity/github_token.py — Single source of truth for GitHub tokens.

NEVER use os.getenv("GITHUB_TOKEN") for customer operations.
Always use get_github_token(tenant_id) which checks:
  1. Tenant's GitHub App installation token
  2. Tenant's stored PAT (github_token field)
  3. Empty string (no token available)
"""

import concurrent.futures as _cf
import os
import time
from typing import Optional

# ── 2026-05-18 (Phase B: B4) ──
# Cache key includes repo OWNER (lowercase) so multi-installation
# tenants (personal + org) don't return the wrong installation's
# token for the second repo touched. Pre-fix: keyed only on
# tenant_id → first installation that hit the cache served all
# subsequent repos regardless of owner.
# Key shape: (tenant_id, repo_owner_lowercase). repo_owner is ""
# when caller doesn't pass repo_full_name (legacy path — falls back
# to first installation, same as pre-fix behavior).
#
# Value shape: (token, expires_at_unix). `expires_at_unix` is GitHub's
# real expiry (from the lower cache in api/github_app.py) minus a
# safety buffer — NOT a wall-clock TTL anchored to write time.
#
# ── 2026-06-07 incident fix (13:14:38 UTC, Acme payment spec) ──
# Pre-fix this cache used `time.time() + _CACHE_TTL` (50 min wall-clock
# from write time). The lower cache in api/github_app.py correctly
# tracks GitHub's installation-token expiry (1 hour real lifetime, with
# a 10-min refresh buffer) — but the upper cache ignored that and
# applied its own independent 50-min wall-clock TTL. The two caches
# drifted apart: the upper cache could hold a token past the real
# expiry whenever the lower cache had been warm before the upper one
# wrote (e.g. process started, lower cache filled at minute 0, upper
# cache wrote on first user call at minute 8, upper TTL says fresh
# until minute 58, real token died at minute 60 — every pull in the
# minute-60-to-minute-58 window failed with GitHub "Invalid username
# or token"). At 13:14:38 UTC this fired across the Acme repos
# in the same second; the in-flight executor couldn't read source
# files, fell back to LLM priors, and wrote new files instead of
# editing the real ones (customer's payment-spec complaint).
#
# Fix: store the lower cache's real `expires_at`, subtract a 60s
# safety buffer, never reach for a fixed TTL. The lower cache is the
# only source of truth for token freshness; the upper cache just
# memoizes the (tenant, owner) → token resolution lookup.
_token_cache: dict[tuple[str, str], tuple[str, float]] = {}
# Safety buffer subtracted from GitHub's real expires_at. Belt-and-
# braces against the lower cache's own buffer (600s) — even if a
# caller bypassed the lower cache somehow, the upper cache still
# refuses to serve a token within 60s of real expiry.
_CACHE_EXPIRY_SAFETY_BUFFER = 60

# ── 2026-05-18 (Phase B: B5) ──
# Shared thread-pool bridge for the sync→async path. Pre-fix every
# call created its own ThreadPoolExecutor + new asyncio loop, leaking
# connections and orphaning httpx clients on timeout. Module-level
# pool with a small bounded worker count: token resolution is
# I/O-bound but rare, and a process-wide pool prevents the burst of
# new threads that the per-call pattern caused under load.
_BRIDGE_POOL: _cf.ThreadPoolExecutor | None = None
_BRIDGE_POOL_LOCK = __import__("threading").Lock()


def _get_bridge_pool() -> _cf.ThreadPoolExecutor:
    """Lazy module-level thread pool for the sync→async token bridge.

    Single pool reused across all `_get_app_token` calls. Bounded at 4
    workers so concurrent token resolution doesn't fan out beyond a
    reasonable cap (this isn't a hot path — typical resolver TTL is
    50 minutes, so contention is rare even at 100+ spec fan-out).
    """
    global _BRIDGE_POOL
    if _BRIDGE_POOL is None:
        with _BRIDGE_POOL_LOCK:
            if _BRIDGE_POOL is None:
                _BRIDGE_POOL = _cf.ThreadPoolExecutor(
                    max_workers=4,
                    thread_name_prefix="gh-token-bridge",
                )
    return _BRIDGE_POOL


def _extract_owner(repo_full_name: str) -> str:
    """Lower-case repo owner for cache keying. Empty input → ''."""
    if not repo_full_name or "/" not in repo_full_name:
        return ""
    return repo_full_name.split("/", 1)[0].strip().lower()


class NoGitHubTokenError(RuntimeError):
    """Raised by require_github_token when no installation/PAT resolves for a
    tenant. Fail loud — silent anonymous clones return GitHub's
    "Repository not found" 404 on private repos, which masquerades as a
    stale repo URL and triggers operator runbook noise.
    """
    pass


def get_github_token(tenant_id: str = "", repo_full_name: str = "") -> str:
    """
    Get GitHub token for a tenant. Sync-safe.

    Returns token string or empty string if no token available.
    This is the ONLY function that should be used to get GitHub tokens
    for customer operations. Never use os.getenv("GITHUB_TOKEN").

    Customer-touching V2 paths should prefer require_github_token() —
    it raises NoGitHubTokenError instead of silently returning "" so
    anonymous-clone-on-private-repo (which surfaces as 404 "Repository
    not found") can't happen.
    """
    if not tenant_id:
        return ""

    owner = _extract_owner(repo_full_name)
    cache_key = (tenant_id, owner)

    # Check cache first — keyed on (tenant_id, repo_owner) so
    # multi-installation tenants don't return the wrong token for the
    # second repo touched (Phase B: B4).
    #
    # `expires_at` is GitHub's real installation-token expiry minus a
    # safety buffer (App-token path) or `now + 50min` (PAT path; PATs
    # don't have a server-side expiry we can read). Either way, this
    # cache REFUSES stale tokens — the 2026-06-07 stale-cache bug is
    # impossible here because we no longer fabricate our own TTL for
    # the App-token path.
    cached = _token_cache.get(cache_key)
    if cached:
        token, expires_at = cached
        if time.time() < expires_at and token:
            return token

    # Try GitHub App installation token. `_get_app_token` returns
    # (token, real_expires_at) so we cache the same expiry GitHub gave
    # us, minus a 60s safety buffer. Never `time.time() + _CACHE_TTL`
    # for App tokens — that's the bug.
    app_token, app_expires_at = _get_app_token(tenant_id, repo_full_name)
    if app_token:
        _token_cache[cache_key] = (
            app_token,
            app_expires_at - _CACHE_EXPIRY_SAFETY_BUFFER,
        )
        return app_token

    # Fall back to tenant's stored PAT — PAT is tenant-scoped (no
    # per-owner variation) so write it under the same key for parity.
    # PATs don't carry a server-side expiry in our store; cache for
    # 50min wall-clock here (acceptable because PATs don't have the
    # 1-hour installation-token lifetime; user-rotated PATs would
    # bypass via process restart).
    pat = _get_tenant_pat(tenant_id)
    if pat:
        _token_cache[cache_key] = (pat, time.time() + 3000)
        return pat

    return ""


#: placeholder credential on a local git host (never sent anywhere: githost builds the URLs)
LOCAL_HOST_TOKEN = "local-git-host"


def require_github_token(tenant_id: str, repo_full_name: str = "") -> str:
    """Resolve a GitHub token for the tenant, or raise NoGitHubTokenError.

    Use this in V2 customer-touching paths (analysis / planning / executor
    / clones). The non-raising get_github_token() silently returns "" on
    missing tenant_id, which downstream becomes an anonymous clone URL
    and fails with GitHub's "Repository not found" on private repos —
    indistinguishable from a stale repo registration. Failing here
    surfaces "tenant lost in call chain" loud and immediately, with the
    actual call site in the stack trace.
    """
    if not tenant_id:
        raise NoGitHubTokenError(
            "tenant_id is empty — V2 customer path called without a "
            "tenant. Token cannot be resolved. Check the call chain "
            "above this frame for a dropped tenant_id arg."
        )
    import githost  # noqa: PLC0415
    if githost.is_local():
        # SQ_GIT_HOST=local: repos are bare repos on disk (githost.local); clone /
        # push URLs come from the host, so no GitHub credential exists or is needed.
        return LOCAL_HOST_TOKEN
    token = get_github_token(tenant_id, repo_full_name)
    if not token:
        raise NoGitHubTokenError(
            f"no GitHub token for tenant {tenant_id} — GitHub App "
            f"installation may be missing/uninstalled, or tenant has "
            f"no stored PAT. Operator: check admin → tenants → GitHub "
            f"App status."
        )
    return token


def get_github_token_for_repo(repo_full_name: str) -> str:
    """Return a GitHub installation token whose installation account owns the
    repo. Iterates every tenant's installations to find one whose `account.login`
    matches the repo's owner. Returns empty string if nothing matches.

    Used by the Coolify preview path — we don't know the tenant at Coolify-call
    time, but the repo slug IS enough since each GitHub App installation is
    scoped to one GitHub account/org."""
    if not repo_full_name or "/" not in repo_full_name:
        return ""
    import githost  # noqa: PLC0415
    if githost.is_local():   # SQ_GIT_HOST=local: no credential exists; PR reads go through githost.rest_shim
        return LOCAL_HOST_TOKEN
    owner = repo_full_name.split("/", 1)[0].strip().lower()
    if not owner:
        return ""
    try:
        import asyncio
        import concurrent.futures

        from api.github_app import get_installation_token
        from identity.resolver import load_json

        tenants = load_json("tenants") or {}
        candidate_inst_id: int | None = None
        for _tid, tenant in tenants.items():
            if not isinstance(tenant, dict):
                continue
            raw = tenant.get("github_app")
            installs = [raw] if isinstance(raw, dict) else (raw or [])
            for inst in installs:
                if not isinstance(inst, dict):
                    continue
                # Two shapes seen in stored installations:
                #   nested:  {"account": {"login": "..."}, "installation_id": N}
                #   flat:    {"account_login": "...",      "installation_id": N}
                # Real prod data on Example tenant uses the FLAT shape;
                # the nested-only read returned empty and broke pr_lifecycle
                # (verified 2026-05-04 session c0430975 — every PR creation
                # logged "no token for Example-Academy/b2bService").
                login_nested = (inst.get("account") or {}).get("login") if isinstance(inst.get("account"), dict) else None
                login_flat = inst.get("account_login")
                login = (login_nested or login_flat or "").strip().lower()
                if login == owner and inst.get("installation_id"):
                    candidate_inst_id = int(inst["installation_id"])
                    break
            if candidate_inst_id:
                break
        if not candidate_inst_id:
            # No installation for this owner — a legitimate empty (caller falls
            # back to unauth, which is fine for genuinely public repos).
            return ""
        # An installation EXISTS for this owner. If the mint fails/races here we
        # return "" and the caller clones unauth → "repository not found" on a
        # private repo. That 404 is NOT evidence the repo is dead (see the
        # local_repo unauth-cache guard, 2026-06-20). Log loudly so a token
        # mint failure is never again misdiagnosed as a missing repo.
        try:
            import threading
            if threading.current_thread() is not threading.main_thread():
                # A worker thread (asyncio.to_thread / run_in_executor) has no
                # event loop: get_event_loop() RAISES there, which used to end
                # in the outer except → "" → an UNAUTH 404 on every private
                # repo (sandbox real run 2026-10-25: the Projects merge watch
                # never saw a merged PR). Mint on a fresh loop in a helper
                # thread (never touches this thread's loop, if it has one).
                with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
                    future = pool.submit(asyncio.run, get_installation_token(candidate_inst_id))
                    return future.result(timeout=10) or ""
            loop = asyncio.get_event_loop()
            if loop.is_running():
                with concurrent.futures.ThreadPoolExecutor() as pool:
                    future = pool.submit(asyncio.run, get_installation_token(candidate_inst_id))
                    return future.result(timeout=10) or ""
            return loop.run_until_complete(get_installation_token(candidate_inst_id)) or ""
        except Exception as _mint_err:
            print(
                f"[github_token] mint FAILED for installation "
                f"{candidate_inst_id} (owner={owner}): {_mint_err} — caller will "
                f"fall back to UNAUTH clone (expect a misleading 'repository not "
                f"found'); this is a TOKEN issue, not a missing repo",
                flush=True,
            )
            return ""
    except Exception as _outer:
        print(f"[github_token] get_github_token_for_repo error for "
              f"{repo_full_name}: {_outer}", flush=True)
        return ""


def _get_tenant_pat(tenant_id: str) -> str:
    """Get PAT from tenant record.

    DEPRECATED (2026-10-21, S1/L1): tenants.github_token is a legacy raw PAT.
    New ones are no longer written (security/legacy_pat.py); this read path
    stays only for back-compat with tenants that still have one, and logs a
    deprecation warning when it is actually used.

    ── 2026-05-18 (Phase E: E2) ──
    Pre-fix wrapped the DB call in `except Exception: pass` — any
    error returned "" indistinguishable from "tenant has no PAT".
    A DB blip during the App-token-failed fallback path silently
    produced an unauthenticated clone → "Repository not found" 404
    that masqueraded as a stale repo URL and triggered operator
    runbook noise. Now: log DB errors loudly so admin can tell
    real "no PAT row" from "DB is broken right now". Still returns
    "" so the caller chain continues (an unauthenticated path is
    bounded by `AppTokenUnavailable` upstream after Phase A:#1).
    """
    try:
        import db
        tenant = db.get_tenant(tenant_id)
        if tenant:
            pat = tenant.get("github_token") or ""
            if pat:
                from security.legacy_pat import note_legacy_pat_read
                note_legacy_pat_read(tenant_id)
            return pat
        return ""
    except Exception as e:
        print(
            f"[github_token] _get_tenant_pat DB lookup failed for "
            f"tenant={tenant_id}: {type(e).__name__}: {str(e)[:200]}",
            flush=True,
        )
        return ""


def _get_app_token(tenant_id: str, repo_full_name: str = "") -> tuple[str, float]:
    """Get GitHub App installation token + its real GitHub-side expiry.

    Returns `(token, expires_at_unix)`. On any failure returns `("", 0)`
    — the empty token signals "no auth" and the 0 expiry guarantees
    callers that cache the result never serve a stale token (any
    later `time.time() < 0` check is always False).

    ── 2026-06-07 incident fix ──
    Pre-fix this returned just the token string. Caller (get_github_token)
    then applied its own 50-min wall-clock TTL, which drifted past the
    real 1-hour GitHub expiry and caused the 13:14:38 UTC Acme
    failure. Returning the real expires_at lets the caller cache with
    the true freshness window.

    Works in both sync and async contexts.
    """
    try:
        import asyncio
        import concurrent.futures

        from api.github_app import (
            _get_installations,
            get_installation_token_with_expiry,
        )

        installations = _get_installations(tenant_id)
        if not installations:
            return ("", 0.0)

        inst_id = None
        # If repo specified, find matching installation. Handle both
        # storage shapes: nested {"account": {"login": ...}} and the
        # flat {"account_login": ...} that Example tenant uses.
        if repo_full_name and "/" in repo_full_name:
            owner = repo_full_name.split("/")[0].lower()
            for inst in installations:
                _nested = inst.get("account")
                login_nested = (
                    _nested.get("login") if isinstance(_nested, dict) else None
                )
                login_flat = inst.get("account_login")
                account = (login_nested or login_flat or "").lower()
                if account == owner and inst.get("installation_id"):
                    inst_id = inst["installation_id"]
                    break

        # Default to first installation
        if not inst_id:
            inst_id = installations[0].get("installation_id")

        if not inst_id:
            return ("", 0.0)

        # Run the async function regardless of context.
        #
        # ── 2026-05-18 incident fix (spec_f8daeff87e9e4fea) ──
        # Pre-fix: one 30s timeout → return "". LocalRepoManager then
        # built an UNAUTHENTICATED clone URL ("https://github.com/...")
        # which GitHub rejects on private repos. Customer burned 6
        # retries × $1.22 before the per-spec budget capped it.
        # Now: 3 attempts with budgets [30s, 20s, 15s]. Each retry
        # re-submits — but `get_installation_token` caches into
        # `api/github_app.py:_token_cache`, so if the first call
        # eventually completes (just slowly), the second attempt grabs
        # the cached token nearly instantly. Worst-case 65s.
        #
        # ── 2026-05-18 (Phase B: B5) ──
        # Refactor the bridge: use a single module-level
        # ThreadPoolExecutor (`_get_bridge_pool()`) instead of
        # creating + destroying a pool per attempt. The per-call
        # pattern leaked httpx connections on timeout (worker thread
        # still running after future.result returned, no way to cancel)
        # and bursted threads under load. Module-level pool with 4
        # workers absorbs the burst; orphaned in-flight calls die when
        # the process restarts. Also avoids `loop.run_until_complete`
        # (which RuntimeErrors when a loop is already running) — we
        # always go through the thread pool, which works in both sync
        # and async caller contexts.
        _BUDGETS = (30, 20, 15)
        try:
            _pool = _get_bridge_pool()
            for _attempt_idx, _budget in enumerate(_BUDGETS, start=1):
                future = _pool.submit(
                    asyncio.run,
                    get_installation_token_with_expiry(inst_id),
                )
                try:
                    result = future.result(timeout=_budget)
                    tok, expires_at = (result or ("", 0.0))
                    if tok:
                        return (tok, float(expires_at))
                    # Empty token without timeout — broken
                    # installation, not a transient slowdown.
                    # Don't retry; let caller surface it.
                    return ("", 0.0)
                except concurrent.futures.TimeoutError:
                    # Cancel the future so the worker thread doesn't
                    # hold onto an httpx connection waiting forever.
                    # cancel() may not actually stop a running future,
                    # but at minimum it marks the future done so the
                    # caller's reference can be GC'd.
                    try:
                        future.cancel()
                    except Exception:
                        pass
                    print(
                        f"[github_token] _get_app_token attempt "
                        f"{_attempt_idx}/{len(_BUDGETS)} timed out "
                        f"after {_budget}s for tenant={tenant_id} "
                        f"inst={inst_id}",
                        flush=True,
                    )
                    continue
            # All attempts exhausted.
            print(
                f"[github_token] _get_app_token exhausted "
                f"{len(_BUDGETS)} attempts for tenant={tenant_id} "
                f"inst={inst_id} — caller will raise so the higher "
                f"pipeline retries this todo cleanly",
                flush=True,
            )
            return ("", 0.0)
        except Exception as e:
            # Don't try asyncio.run() — it RuntimeErrors from inside a
            # running loop, which is exactly when we got here. Loud-log
            # so this stops being invisible during incidents.
            print(
                f"[github_token] _get_app_token failed for tenant={tenant_id} "
                f"inst={inst_id}: {type(e).__name__}: {e}",
                flush=True,
            )
            return ("", 0.0)
    except Exception as e:
        print(
            f"[github_token] _get_app_token outer error for tenant={tenant_id}: "
            f"{type(e).__name__}: {e}",
            flush=True,
        )
    return ("", 0.0)


def get_github_token_for_project(project_id: str) -> str:
    """Get GitHub token using project's tenant_id. Convenience wrapper."""
    try:
        import db
        project = db.get_project(project_id)
        if project:
            tenant_id = project.get("tenant_id", "")
            repos = project.get("repos", {})
            # Get first repo's full name for installation matching
            repo_full = ""
            for alias, url in repos.items():
                if isinstance(url, str) and "/" in url:
                    repo_full = url.rstrip("/").split("github.com/")[-1] if "github.com" in url else url
                    break
            return get_github_token(tenant_id, repo_full)
    except Exception:
        pass
    return ""


def invalidate_cache(tenant_id: str = ""):
    """Clear cached tokens. Call when GitHub connection changes."""
    if tenant_id:
        # keys are (tenant_id, owner) tuples — popping the bare id was a no-op
        for k in [k for k in _token_cache if isinstance(k, tuple) and k and k[0] == tenant_id]:
            _token_cache.pop(k, None)
    else:
        _token_cache.clear()
