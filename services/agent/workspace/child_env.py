"""workspace/child_env.py — allowlisted environment for untrusted subprocesses.

Why this exists (W1 security, audit S1/S4)
==========================================
The agent and worker containers receive the WHOLE production environment via
``env_file: .env`` — database URL, Stripe keys, every LLM key, GitHub App
secrets, admin/internal tokens, AWS keys. Every subprocess that runs an
LLM-chosen command (run_command / executor bash) or repository-controlled code
(npm lifecycle scripts, MSBuild targets, test runners, git hooks/filters a
prompt-injected agent wrote into .git/) used to inherit that environment,
guarded only by a substring command blocklist that printenv /
cat /proc/self/environ / python3 -c walk straight past.

The fix is structural: the child env is built from an explicit ALLOWLIST
(toolchain + locale + a minimal POSIX set). It is NEVER a copy of os.environ.
A secret the child legitimately needs (e.g. a short-lived GitHub installation
token for one git push) is passed explicitly, per call, through `extra`
— see git_auth_env.

Defence in depth, applied to the inherited part only (never to `extra`):
  * names that LOOK like secrets (...TOKEN, ...SECRET, ...KEY, PASSWORD, DSN,
    *_URL, ...) are dropped even if an allowlisted prefix (DOTNET_*, LC_*,
    PYTHON*) matched;
  * the AWS / ECS credential + metadata families (AWS_*, ECS_*,
    AWS_CONTAINER_*) are dropped, and AWS_EC2_METADATA_DISABLED=true is set so
    any AWS SDK/CLI the child runs never asks IMDS for credentials (the network
    block itself is done on the EB host: an iptables DOCKER-USER DROP for
    docker bridges -> 169.254.169.254, .platform/hooks/prebuild/
    00-sq-host-guard.sh — the instance's hop limit is 2, so EC2-level
    settings alone do not stop containers).

Operators can pass an extra NON-secret toolchain variable through with
SQ_CHILD_ENV_EXTRA_ALLOW=NAME1,NAME2 (still secret-shape filtered) — the
rollback knob for "a build broke because it needed variable X", which never
re-opens the secret firehose.
"""

from __future__ import annotations

import asyncio
import os
import re
import subprocess
from collections.abc import Mapping
from typing import Any, Optional

# Exact names a build / test / git child may inherit from the parent.
ALLOWED_ENV_NAMES: frozenset[str] = frozenset({
    # POSIX / shell basics
    "PATH", "HOME", "USER", "LOGNAME", "SHELL", "TERM", "TZ",
    "TMPDIR", "TMP", "TEMP",
    # locale
    "LANG", "LANGUAGE",
    # TLS trust stores (paths, not secrets)
    "SSL_CERT_FILE", "SSL_CERT_DIR", "REQUESTS_CA_BUNDLE", "NODE_EXTRA_CA_CERTS",
    # Rust
    "CARGO_HOME", "RUSTUP_HOME", "RUSTUP_TOOLCHAIN",
    # Go
    "GOPATH", "GOCACHE", "GOMODCACHE", "GOROOT", "GOFLAGS", "GO111MODULE", "GOTOOLCHAIN",
    # JVM
    "JAVA_HOME", "GRADLE_USER_HOME", "MAVEN_USER_HOME", "MAVEN_HOME", "M2_HOME",
    # JS
    "NPM_CONFIG_CACHE", "NODE_PATH",
    # .NET
    "NUGET_PACKAGES",
    # CI-ish hint some toolchains key off
    "CI",
})

# Prefix families that are toolchain/locale configuration. Still subject to the
# secret-shape filter below (so a hypothetical DOTNET_FOO_TOKEN never passes).
ALLOWED_ENV_PREFIXES: tuple[str, ...] = ("LC_", "DOTNET_", "PYTHON")

# Families that are NEVER inherited — credentials and cloud metadata endpoints.
DENIED_ENV_PREFIXES: tuple[str, ...] = ("AWS_", "ECS_", "AMAZON_", "GITHUB_", "GH_")

# A name that looks like a secret is dropped even when allowlisted by prefix.
_SECRET_NAME_RE = re.compile(
    r"(SECRET|TOKEN|PASSW|PWD$|API_?KEY|_KEY$|^KEY$|_KEY_|PRIVATE|CREDENTIAL|"
    r"AUTH|SESSION|COOKIE|DSN|SIGNING|WEBHOOK|_URL$|_URI$)",
    re.IGNORECASE,
)

# Values the child always gets (not secrets; hardening).
FORCED_CHILD_ENV: dict[str, str] = {
    # AWS SDKs / CLI in the child must never fall back to IMDS for creds.
    "AWS_EC2_METADATA_DISABLED": "true",
}

_EXTRA_ALLOW_FLAG = "SQ_CHILD_ENV_EXTRA_ALLOW"


def is_secret_like(name: str) -> bool:
    """True for env names that must never be inherited implicitly."""
    up = (name or "").upper()
    if up.startswith(DENIED_ENV_PREFIXES):
        return True
    return bool(_SECRET_NAME_RE.search(up))


def _operator_extra_allow(base: Mapping[str, str]) -> frozenset[str]:
    raw = str(base.get(_EXTRA_ALLOW_FLAG) or os.environ.get(_EXTRA_ALLOW_FLAG) or "")
    names = {n.strip() for n in raw.split(",") if n.strip()}
    return frozenset(n for n in names if not is_secret_like(n))


def _inheritable(name: str, extra_allow: frozenset[str]) -> bool:
    if is_secret_like(name):
        return False
    if name in ALLOWED_ENV_NAMES or name in extra_allow:
        return True
    return name.startswith(ALLOWED_ENV_PREFIXES)


def build_child_env(
    extra: Optional[Mapping[str, Any]] = None,
    *,
    base: Optional[Mapping[str, str]] = None,
) -> dict[str, str]:
    """Return the environment for an untrusted / repo-controlled subprocess.

    ``base`` (default os.environ) is FILTERED through the allowlist — never
    copied. ``extra`` is applied last and verbatim: it is the explicit, per-call
    channel for anything the child genuinely needs (including a short-lived
    secret such as a git installation token). None values in extra delete the
    key.
    """
    src = os.environ if base is None else base
    allow = _operator_extra_allow(src)
    env: dict[str, str] = {
        k: str(v) for k, v in src.items() if _inheritable(k, allow)
    }
    env.setdefault("PATH", "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin")
    env.setdefault("LANG", "C.UTF-8")
    env.update(FORCED_CHILD_ENV)
    for k, v in (extra or {}).items():
        if v is None:
            env.pop(k, None)
        else:
            env[str(k)] = str(v)
    return env


def secret_like_names(env: Mapping[str, str]) -> list[str]:
    """Names in env that look like secrets (empty list == clean). Pure; used
    by tests and by callers that want to assert before spawning."""
    return sorted(k for k in env if is_secret_like(k) and k not in FORCED_CHILD_ENV)


# ── Git authentication, per call ──────────────────────────────────────────
# The installation token reaches git through an inline credential helper that
# reads it from the git process's own env — never written to .git/config,
# never embedded in the remote URL, never visible in argv. Hooks are disabled
# for the authenticated call (core.hooksPath=/dev/null) so a hook the agent
# planted in .git/hooks cannot run while the token is in scope.
GIT_TOKEN_ENV = "SQUADCODE_GIT_TOKEN"
_CRED_HELPER = (
    '!f() { test "$1" = get || exit 0; echo username=x-access-token; '
    'echo "password=$' + GIT_TOKEN_ENV + '"; }; f'
)


def git_auth_env(token: Optional[str], *, disable_hooks: bool = True) -> dict[str, str]:
    """Explicit per-call env for an authenticated git network op (clone /
    fetch / push). Pass as safe_run(env=...) / scrubbed_run(env=...).

    Uses GIT_CONFIG_COUNT (git >= 2.31) so the helper is scoped to this one git
    invocation. The first entry resets any helper configured in the repo."""
    entries: list[tuple[str, str]] = []
    if token:
        entries += [("credential.helper", ""), ("credential.helper", _CRED_HELPER)]
    if disable_hooks:
        entries.append(("core.hooksPath", "/dev/null"))
    env: dict[str, str] = {"GIT_TERMINAL_PROMPT": "0"}
    if token:
        env[GIT_TOKEN_ENV] = token
    if entries:
        env["GIT_CONFIG_COUNT"] = str(len(entries))
        for i, (k, v) in enumerate(entries):
            env[f"GIT_CONFIG_KEY_{i}"] = k
            env[f"GIT_CONFIG_VALUE_{i}"] = v
    return env


# ── Drop-in spawners for call sites that used raw subprocess ──────────────
# env= passed by the caller is treated as EXPLICIT EXTRAS layered over the
# allowlisted base — so a caller can never accidentally re-inherit os.environ.

def scrubbed_run(*args: Any, env: Optional[Mapping[str, Any]] = None, **kwargs: Any):
    """subprocess.run with an allowlisted child env."""
    return subprocess.run(*args, env=build_child_env(env), **kwargs)  # noqa: S603


def scrubbed_check_output(*args: Any, env: Optional[Mapping[str, Any]] = None, **kwargs: Any):
    """subprocess.check_output with an allowlisted child env."""
    return subprocess.check_output(*args, env=build_child_env(env), **kwargs)  # noqa: S603


async def scrubbed_create_subprocess_exec(
    *args: Any, env: Optional[Mapping[str, Any]] = None, **kwargs: Any,
):
    """asyncio.create_subprocess_exec with an allowlisted child env."""
    return await asyncio.create_subprocess_exec(*args, env=build_child_env(env), **kwargs)


__all__ = [
    "ALLOWED_ENV_NAMES", "ALLOWED_ENV_PREFIXES", "DENIED_ENV_PREFIXES",
    "FORCED_CHILD_ENV", "GIT_TOKEN_ENV", "build_child_env", "git_auth_env",
    "is_secret_like", "scrubbed_check_output", "scrubbed_create_subprocess_exec",
    "scrubbed_run", "secret_like_names",
]
