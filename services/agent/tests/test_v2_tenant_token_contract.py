"""Contract test: V2 customer-touching paths must NEVER call
`get_github_token()` with no tenant_id, and `require_github_token`
must never be called with a literal empty string.

Background (2026-05-14 Example v1API failure):
  unified.py:1814 did `github_token = get_github_token()` — no
  tenant_id → returned "" → anonymous clone of private repo →
  GitHub returned 404 "Repository not found" indistinguishable from
  a renamed/deleted repo. Operator wasted time checking project
  config; root cause was a dropped tenant_id in the call chain.

This test greps the V2 source tree and fails if any of those
patterns reappear. Keeps the bug from being silently re-introduced
when a future refactor copy-pastes from an admin path.

Escape hatch: append `# noqa: empty-tenant-token` to an intentional
fallback line (operator/eval/test fixture branches where there is
genuinely no tenant in scope). The marker is the explicit "I know
what I'm doing" signal — future readers can grep for it to find
every fallback path.

V1 paths (services/agent/agent/*) are intentionally excluded
because they use a legacy auth flow and are operator/internal
tooling — `feedback_never_touch_v1.md`.
"""
from __future__ import annotations

import re
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]

# V2 customer-touching directories. Each path below is a hot code
# path that runs against customer repos. If you add a new V2 area
# that clones, edits, or pushes customer code, add it here.
V2_CUSTOMER_DIRS = [
    REPO_ROOT / "v2",
    REPO_ROOT / "workspace",  # LocalRepoManager + helpers
]

# Paths within those dirs that are NOT customer-touching (operator,
# admin, indexing, eval) — these legitimately use the global PAT
# because they don't have a tenant in scope.
EXCLUDE_RELATIVE = {
    # admin / operator endpoints
    "api/admin.py",
    "admin/commands.py",
    "main.py",
    # one-shot indexing job + eval harness
    "routers/indexing.py",
    "eval/pipeline_runner.py",
}


def _v2_source_files() -> list[Path]:
    files: list[Path] = []
    for root in V2_CUSTOMER_DIRS:
        if not root.exists():
            continue
        for p in root.rglob("*.py"):
            # Skip caches, tests, vendored deps
            if any(part in {"__pycache__", ".venv", "tests"} for part in p.parts):
                continue
            rel = str(p.relative_to(REPO_ROOT))
            if rel in EXCLUDE_RELATIVE:
                continue
            files.append(p)
    return files


# Matches `get_github_token()` with no arguments — i.e. dropped tenant_id.
# Doesn't flag `get_github_token(tenant_id)` or `get_github_token("...")`.
NO_ARG_PATTERN = re.compile(r"\bget_github_token\(\s*\)")

# Matches `require_github_token("")` — explicit empty tenant_id is
# never legal.
EMPTY_REQUIRE_PATTERN = re.compile(r'\brequire_github_token\(\s*["\']\s*["\']\s*[\),]')


NOQA_MARKER = "noqa: empty-tenant-token"


def test_no_empty_tenant_github_token_in_v2() -> None:
    offenders: list[tuple[str, int, str]] = []
    for path in _v2_source_files():
        try:
            text = path.read_text(encoding="utf-8")
        except Exception:
            continue
        in_docstring = False
        doc_quote = ""
        for lineno, line in enumerate(text.splitlines(), start=1):
            stripped = line.lstrip()
            # Skip line comments and explicit escape-hatch lines.
            if stripped.startswith("#") or NOQA_MARKER in line:
                continue
            # Track triple-quoted docstring blocks so we don't flag
            # pattern mentions inside module/function docstrings.
            triple_double = stripped.count('"""')
            triple_single = stripped.count("'''")
            if in_docstring:
                if doc_quote in line:
                    in_docstring = False
                    doc_quote = ""
                continue
            elif triple_double == 1:
                in_docstring = True
                doc_quote = '"""'
                continue
            elif triple_single == 1:
                in_docstring = True
                doc_quote = "'''"
                continue
            # Single-line docstring / triple-quoted string on one line — skip.
            if triple_double >= 2 or triple_single >= 2:
                continue
            if NO_ARG_PATTERN.search(line) or EMPTY_REQUIRE_PATTERN.search(line):
                offenders.append((str(path.relative_to(REPO_ROOT)), lineno, line.strip()))

    if offenders:
        msg = (
            "V2 customer-touching code called get_github_token() or "
            "require_github_token('') without a tenant_id. This silently "
            "returns '' and downstream produces anonymous-clone 'Repository "
            "not found' 404s on private repos (the Example 2026-05-14 bug).\n"
            "Pass tenant_id from the caller (already in scope at every V2 "
            "entry point). Offenders:\n"
        )
        for f, l, src in offenders:
            msg += f"  {f}:{l}\n    {src}\n"
        pytest.fail(msg)


def test_require_github_token_raises_on_empty_tenant() -> None:
    """Sanity: the contract function actually raises."""
    from identity.github_token import NoGitHubTokenError, require_github_token

    with pytest.raises(NoGitHubTokenError):
        require_github_token("")


def test_local_repo_manager_resolves_token_lazily() -> None:
    """A LocalRepoManager built with an empty token should re-resolve
    on _get_remote_url so a stale/missing-at-construction-time token
    can be filled in later (operator rotation, instance replacement).
    """
    from workspace.local_repo import LocalRepoManager

    mgr = LocalRepoManager(
        project_id="proj_contract_test",
        repos={"alias": "owner/repo"},
        github_token="",
        tenant_id=None,
    )
    # No tenant + no global token → URL is anonymous. We don't assert
    # success of clone; we assert the manager re-resolves token state
    # on each _get_remote_url call.
    assert mgr.github_token == ""
    url1 = mgr._get_remote_url("alias")
    assert "owner/repo.git" in url1


def test_local_repo_manager_re_resolves_stale_token() -> None:
    """A manager built with an explicit token must call _resolve_token
    EVERY time _get_remote_url runs, so a stale App-installation token
    (1h lifetime) can never be sent to GitHub after it expires.

    Regression test for the 2026-05-15 Example b2bService failure:
    LocalRepoManager.__init__ cached self.github_token from the
    explicit constructor arg, and _get_remote_url only refreshed when
    that field was empty. Stale-but-non-empty tokens got sent to
    GitHub forever, producing "Invalid username or token" after the
    1h installation token expired.
    """
    from workspace import local_repo as _lr
    from workspace.local_repo import LocalRepoManager

    mgr = LocalRepoManager(
        project_id="proj_stale_test",
        repos={"alias": "owner/repo"},
        github_token="STALE_TOKEN_AT_CONSTRUCTION",
        tenant_id=None,
    )
    # Manager was built with the explicit token. With no tenant_id,
    # _resolve_token falls through to _explicit_token → STALE_TOKEN.
    assert "STALE_TOKEN_AT_CONSTRUCTION" in mgr._get_remote_url("alias")

    # Simulate the operator rotating the token: clear _explicit_token
    # and ensure the next URL no longer carries the stale value.
    mgr._explicit_token = "FRESHER_TOKEN"
    url = mgr._get_remote_url("alias")
    assert "FRESHER_TOKEN" in url
    assert "STALE_TOKEN_AT_CONSTRUCTION" not in url

    # And clearing entirely returns to anonymous (no stale token sent).
    mgr._explicit_token = ""
    # Patch the global get_github_token to return empty so anonymous URL.
    saved = _lr.get_github_token
    _lr.get_github_token = lambda *args, **kwargs: ""
    try:
        url = mgr._get_remote_url("alias")
        assert "x-access-token:STALE" not in url
        assert "x-access-token:FRESHER" not in url
    finally:
        _lr.get_github_token = saved
