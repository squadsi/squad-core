"""security/squadcode_artifacts.py — single source of truth for Squad-
internal + secret files that MUST NEVER be committed, pushed, or uploaded.

Three callers depend on this list staying coherent:
  1. claude_runner — pre-commit cleanup + .gitignore append + post-flight filter
  2. build_source — CodeBuild S3 upload exclude
  3. The pre-commit git hook installed in every L-heavy workspace

Before this module they were 6+ hardcoded lists scattered across two files.
Drift between them was the failure path that allowed `.sq_askpass.sh` (with
a live GitHub App token) to land on Example-Academy/v1API/main on
2026-03-31 — six weeks before today's discovery.

Two layers:
  • EXACT — never let these specific filenames through
  • GLOBS — never let any file matching these patterns through

Add a Squad-internal file? Add the pattern HERE, nowhere else.
"""
from __future__ import annotations

import fnmatch
import os
from pathlib import PurePosixPath
from typing import Iterable

# ── Exact filenames (root-level OR any subdirectory) ──────────────────────
SECRET_EXACT_NAMES: frozenset[str] = frozenset({
    ".env",
    ".env.local",
    ".env.production",
    ".env.development",
    ".env.staging",
    ".env.test",
    ".npmrc",
    "credentials",
    "credentials.json",
    "id_rsa",
    "id_ed25519",
    "id_ecdsa",
})

# ── Glob patterns ─────────────────────────────────────────────────────────
# All SquadCode-internal artifacts use a stable prefix so we can deny by
# pattern rather than maintaining an exact-name list that drifts every
# time a new feature creates a new internal file.
SQUADCODE_GLOBS: tuple[str, ...] = (
    # Anything we prefix with .sq_ is ours — askpass helpers, token
    # caches, future internal scratch files.
    ".sq_*",
    # Persistent conversation files (visible/hidden variants).
    "_squadcode_*",
    ".squadcode_*",
    # Anything we prefix with .squadcode_ or _squadcode_ explicitly.
    "_squadcode_conversation.json",
    ".squadcode_conversation.json",
)

# ── PEM / private-key extension blanket ────────────────────────────────────
SECRET_EXT_PATTERNS: tuple[str, ...] = (
    "*.pem",
    "*.key",
    "*_rsa",
    "*_ed25519",
)


def _basename_matches(basename: str, pattern: str) -> bool:
    """fnmatch on the bare basename (no directory)."""
    return fnmatch.fnmatchcase(basename, pattern)


def is_denied_path(path: str) -> bool:
    """Return True if this repo-relative path must NEVER be committed.

    Checks both:
      • Exact filename anywhere (e.g. ANY `.env` in the tree)
      • Glob patterns anywhere (e.g. ANY `*/.sq_askpass.sh`)

    Tolerates leading `./` and Windows-style backslashes — both get
    normalized to POSIX before matching.
    """
    if not path:
        return False
    # Normalize: backslashes → forward, strip leading './' (NOT lstrip,
    # which would also strip a leading dot from `.env` and `.sq_*`).
    norm = path.replace("\\", "/")
    while norm.startswith("./"):
        norm = norm[2:]
    base = os.path.basename(norm) or norm
    if base in SECRET_EXACT_NAMES:
        return True
    # Match basename against globs (catches subdirectory cases too,
    # since we only care about the filename).
    for pat in SQUADCODE_GLOBS:
        if _basename_matches(base, pat):
            return True
    for pat in SECRET_EXT_PATTERNS:
        if _basename_matches(base, pat):
            return True
    # Defensive: also walk parent directories for `.env` style names —
    # someone might check in `config/.env.local` thinking it's harmless.
    # Already covered by basename check above; this is a no-op duplicate
    # but kept explicit for future readers.
    return False


def filter_safe(paths: Iterable[str]) -> list[str]:
    """Return the subset that are SAFE to commit (i.e. NOT denied)."""
    return [p for p in paths if not is_denied_path(p)]


def denied_in(paths: Iterable[str]) -> list[str]:
    """Return the subset that ARE denied — handy for logging which files
    the safety net blocked before pushing back to a customer."""
    return [p for p in paths if is_denied_path(p)]


# ── Deploy / CI / infra + IDE/OS junk (customer repos) ─────────────────────
# A customer feature/bug fix must NEVER introduce these into their repo: a code
# fix does not add a deploy pipeline, EB/infra config, editor settings, or OS
# junk. Incident 2026-09-08: a spec added `.github/workflows/deploy-ebs.yml` +
# `.ebextensions/` + `.platform/` + `.DS_Store` + `.kiro/` specs to
# Example/v1API, hijacked their Elastic Beanstalk deployment, and broke prod
# pricing ($1 / free courses). Same class as the .sq_askpass token leak above
# — Squad must not take deploy control of, or pollute, a customer repo. The
# caller strips ONLY newly-ADDED such files (never deletes a pre-existing file
# the executor legitimately edited). Auto-setting-up CI/deploy is intentionally
# out of scope — too high-stakes to add unattended.
_SENSITIVE_DIRS: frozenset[str] = frozenset({
    ".ebextensions",   # Elastic Beanstalk config
    ".platform",       # EB platform hooks (nginx, etc.)
    ".kiro",           # Kiro IDE specs (unrelated dumped junk)
    ".vscode",         # editor settings
    ".idea",           # JetBrains settings
})
_SENSITIVE_EXACT_NAMES: frozenset[str] = frozenset({
    ".DS_Store",       # macOS folder junk
    "buildspec.yml",   # AWS CodeBuild
    "appspec.yml", "appspec.yaml",  # AWS CodeDeploy
})


def is_sensitive_deploy_path(path: str) -> bool:
    """True if `path` is a deploy/CI/infra or IDE/OS-junk artifact a customer
    CODE fix must not introduce. Path-aware (unlike basename-only
    is_denied_path): matches `.github/workflows/**` anywhere, any sensitive dir
    as a path segment (so `backend/.vscode/x` counts too), and exact junk/
    deploy filenames. `.github/` alone is fine (CODEOWNERS, issue templates)."""
    norm = (path or "").replace("\\", "/")
    while norm.startswith("./"):
        norm = norm[2:]
    if not norm:
        return False
    if os.path.basename(norm) in _SENSITIVE_EXACT_NAMES:
        return True
    segs = norm.split("/")
    if _SENSITIVE_DIRS.intersection(segs[:-1]):   # sensitive dir as a path segment
        return True
    for i in range(len(segs) - 1):                # `.github/workflows/` anywhere
        if segs[i] == ".github" and segs[i + 1] == "workflows":
            return True
    return False


def sensitive_deploy_in(paths: Iterable[str]) -> list[str]:
    """The deploy/CI/infra/junk paths in `paths`. The caller applies this ONLY
    to newly-added files, so it never deletes a pre-existing customer file."""
    return [p for p in paths if is_sensitive_deploy_path(p)]


def gitignore_lines() -> list[str]:
    """The lines to append to .gitignore so fresh `git add -A` skips
    these files. Combines exact + glob patterns into a single list."""
    return sorted({
        *SECRET_EXACT_NAMES,
        *SQUADCODE_GLOBS,
        *SECRET_EXT_PATTERNS,
    })


# ── Pre-commit hook installer ─────────────────────────────────────────────
# Real git-level safety net. Belt + suspenders with the Python cleanup
# in claude_runner._collect_changed_files: even if a future code path
# bypasses the Python cleanup (e.g. the executor LLM runs `git commit`
# directly via the bash tool), the hook refuses the commit at git level.
#
# Idempotent — calling twice overwrites the same file with the same
# content. Safe to re-run on every workspace setup.

_PRE_COMMIT_HOOK_SCRIPT = r"""#!/bin/sh
# Squad pre-commit safety net — reject internal/secret files.
# Installed automatically by claude_runner on workspace setup.
# Source of truth: services/agent/security/squadcode_artifacts.py
set -e

STAGED="$(git diff --cached --name-only)"
if [ -z "$STAGED" ]; then
    exit 0
fi

# Patterns sync with SQUADCODE_GLOBS + SECRET_EXACT_NAMES + SECRET_EXT_PATTERNS.
# Match BASENAME at end-of-path (no leading-dir constraint).
DENY_REGEX='(^|/)(\.sq_|_squadcode_|\.squadcode_|\.env(\..+)?$|\.npmrc$|credentials(\.json)?$|id_rsa$|id_ed25519$|id_ecdsa$)'
DENY_EXT_REGEX='\.(pem|key)$|_rsa$|_ed25519$'

# Env TEMPLATE files (.env.example / .sample / .template / .dist / .defaults /
# .tpl) hold placeholders, NOT real secrets, and are MEANT to be committed —
# they are literally how a repo documents its env vars. The broad `\.env(\..+)?`
# deny above also matched these, so a task that had to ADD or EDIT an env
# example got its ENTIRE commit rejected by this hook (exit 1) → no commit →
# empty branch → GitHub 422 "No commits between" → the work was silently lost
# and the spec mislabeled (Acme MCP_JWKS_URL, spec_8ff6878b, 2026-10-15).
# Exempt the template variants here; real `.env` / `.env.local|production|...`
# stay blocked, and the content-level secret scan (find_secrets_in_diff) still
# catches a real secret VALUE in any file regardless of name.
# Anchored with (^|/) — same as the deny arm — so ONLY a basename that STARTS
# with `.env.` is exempted. Without the anchor, an internal-artifact hit that
# merely ends with a template suffix (`.sq_x.env.example`, `_squadcode_y.env.*`)
# would be wrongly un-blocked, weakening the very arm this hook exists for
# (the `.sq_askpass.sh` live-token leak class, 2026-03-31). fable R1.
ENV_TEMPLATE_REGEX='(^|/)\.env\.(example|sample|template|dist|defaults|tpl)$'

# Use grep -E with the combined regex. Exit non-zero on match. Env templates
# are filtered back out of the deny hits (they are safe to commit).
HITS="$(printf '%s\n' "$STAGED" | grep -E -i -- "$DENY_REGEX" | grep -E -i -v -- "$ENV_TEMPLATE_REGEX" || true)"
HITS_EXT="$(printf '%s\n' "$STAGED" | grep -E -i -- "$DENY_EXT_REGEX" || true)"
ALL_HITS="$(printf '%s\n%s\n' "$HITS" "$HITS_EXT" | sed '/^$/d' | sort -u)"

if [ -n "$ALL_HITS" ]; then
    printf '\nERROR: Squad pre-commit hook blocked these staged files:\n' >&2
    printf '  %s\n' $ALL_HITS >&2
    printf '\nThese are internal/secret patterns and must never be committed.\n' >&2
    printf 'Unstage with: git restore --staged <file>\n' >&2
    exit 1
fi

exit 0
"""


def install_pre_commit_hook(repo_path: str) -> bool:
    """Write `.git/hooks/pre-commit` in the workspace. Returns True on
    success, False if the .git directory is missing or write failed.

    Safe to call multiple times — overwrites the prior content.
    """
    try:
        git_dir = os.path.join(repo_path, ".git")
        if not os.path.isdir(git_dir):
            return False
        hooks_dir = os.path.join(git_dir, "hooks")
        os.makedirs(hooks_dir, exist_ok=True)
        hook_path = os.path.join(hooks_dir, "pre-commit")
        with open(hook_path, "w") as f:
            f.write(_PRE_COMMIT_HOOK_SCRIPT)
        os.chmod(hook_path, 0o755)
        return True
    except Exception:
        return False
