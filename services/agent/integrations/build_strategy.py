"""
integrations/build_strategy.py — single source of truth for "how do we
build this repo?" decisions across the Squad pipeline.

The pipeline has TWO distinct build needs and they must NOT share a
single tool:

  validation
      Does the LLM's edit compile / build?  Run BEFORE the agent
      pushes a branch. Speaks to the agent with native build errors
      so the LLM can self-fix. Today this runs on AWS CodeBuild
      (preflight) executing native framework commands. nixpacks is
      forbidden here — it adds an opaque layer between the agent and
      the real toolchain.

  preview_image
      Produce a deployable Docker image for Coolify so the customer
      can click a preview URL. Runs AFTER validation passes and the
      branch is pushed. Tool of last resort is nixpacks against a
      sanitized temp clone of the workspace.

Decision tree:

    repo has Dockerfile?
        yes →  validation:    dockerfile (docker build)
               preview_image: dockerfile
        no  →  validation:    native commands (npm ci && npm run build, etc.)
               preview_image: nixpacks_sanitized

`Native commands` are inferred from the project's manifest files —
package.json scripts for Node, *.csproj for .NET, requirements.txt /
pyproject.toml for Python. The agent's preflight runner already does
this; this resolver gives the rest of the codebase one place to read
the strategy off.

History: 2026-05-06 — customer's preview build kept failing because
nixpacks 1.41 crashes on Latin-1 vendored files (saveAs.js in
src/assets/) regardless of `.nixpacksignore` / `.dockerignore`.
The fix split was the founder's call: never let nixpacks own validation;
sanitize a temp clone before letting it produce a preview image.
See memory: feedback_builder_codebuild_parity.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path


@dataclass
class ValidationStrategy:
    """How the agent's preflight verifies the LLM's edit builds."""

    type: str  # "dockerfile" | "native"
    commands: list[str] = field(default_factory=list)
    dockerfile_path: str | None = None
    reason: str = ""

    def as_dict(self) -> dict:
        return {
            "type": self.type,
            "commands": list(self.commands),
            "dockerfile_path": self.dockerfile_path,
            "reason": self.reason,
        }


@dataclass
class PreviewImageStrategy:
    """How we produce the Coolify-deployable Docker image."""

    type: str  # "dockerfile" | "nixpacks_sanitized"
    dockerfile_path: str | None = None
    reason: str = ""

    def as_dict(self) -> dict:
        return {
            "type": self.type,
            "dockerfile_path": self.dockerfile_path,
            "reason": self.reason,
        }


@dataclass
class BuildStrategy:
    """Combined validation + preview decision for a repo checkout."""

    validation: ValidationStrategy
    preview_image: PreviewImageStrategy
    framework: str = ""  # "angular" | "next" | "node" | "dotnet" | "python" | ...

    def as_dict(self) -> dict:
        return {
            "framework": self.framework,
            "validation": self.validation.as_dict(),
            "preview": self.preview_image.as_dict(),
        }


# Native build-command profiles per framework. First entry is the
# default; later entries are alternates picked when the corresponding
# lockfile is present (pnpm-lock.yaml → pnpm, yarn.lock → yarn, etc.).
_NODE_BASE_COMMANDS_BY_LOCKFILE: tuple[tuple[str, list[str]], ...] = (
    ("pnpm-lock.yaml", ["pnpm install --frozen-lockfile", "pnpm run build"]),
    ("yarn.lock",       ["yarn install --frozen-lockfile",  "yarn build"]),
    ("package-lock.json", ["npm ci",                         "npm run build"]),
    ("bun.lockb",       ["bun install --frozen-lockfile",   "bun run build"]),
)


def _node_build_commands(repo: Path) -> list[str] | None:
    """Pick install + build commands for a Node project.

    Returns None when there is no `package.json` or no `build` script —
    the caller can then fall back to a docker build or skip validation.
    """
    pkg_json = repo / "package.json"
    if not pkg_json.is_file():
        return None
    try:
        pkg = json.loads(pkg_json.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return None
    scripts = (pkg.get("scripts") or {}) if isinstance(pkg, dict) else {}
    if "build" not in scripts:
        # No `build` script — common for libraries. Fall back to install
        # only; the framework-specific resolver may add more.
        for lock, cmds in _NODE_BASE_COMMANDS_BY_LOCKFILE:
            if (repo / lock).is_file():
                return [cmds[0]]
        return ["npm install --no-audit --no-fund"]
    for lock, cmds in _NODE_BASE_COMMANDS_BY_LOCKFILE:
        if (repo / lock).is_file():
            return list(cmds)
    # Default to npm if no lockfile exists.
    return ["npm install --no-audit --no-fund", "npm run build"]


def _dotnet_build_commands(repo: Path) -> list[str] | None:
    """Pick restore + build commands for a .NET solution / project."""
    has_sln = any(repo.glob("*.sln"))
    has_csproj = any(repo.glob("**/*.csproj"))
    has_fsproj = any(repo.glob("**/*.fsproj"))
    if not (has_sln or has_csproj or has_fsproj):
        return None
    return [
        "dotnet restore",
        "dotnet build --no-restore --configuration Release",
    ]


def _python_build_commands(repo: Path) -> list[str] | None:
    """Pick install + (best-effort) build commands for a Python project."""
    if (repo / "pyproject.toml").is_file():
        if (repo / "poetry.lock").is_file():
            return ["poetry install --no-interaction --no-ansi"]
        if (repo / "uv.lock").is_file():
            return ["uv sync --frozen"]
        return ["pip install -e ."]
    if (repo / "requirements.txt").is_file():
        return ["pip install -r requirements.txt"]
    return None


def _detect_framework(repo: Path) -> str:
    """Return a coarse framework label derived from manifest files.

    Order matters: more-specific frameworks come before generic ones
    so e.g. "angular" wins over "node" on a repo that has both.
    """
    if (repo / "angular.json").is_file():
        return "angular"
    if (repo / "next.config.js").is_file() or (repo / "next.config.ts").is_file():
        return "next"
    if (repo / "nuxt.config.ts").is_file() or (repo / "nuxt.config.js").is_file():
        return "nuxt"
    if (repo / "vite.config.ts").is_file() or (repo / "vite.config.js").is_file():
        return "vite"
    if (repo / "package.json").is_file():
        return "node"
    if any(repo.glob("*.sln")) or any(repo.glob("**/*.csproj")):
        return "dotnet"
    if (repo / "pyproject.toml").is_file() or (repo / "requirements.txt").is_file():
        return "python"
    if (repo / "go.mod").is_file():
        return "go"
    if (repo / "Cargo.toml").is_file():
        return "rust"
    return ""


def _native_validation_commands(repo: Path, framework: str) -> list[str] | None:
    """Resolve native install + build commands for the detected framework."""
    if framework in ("angular", "next", "nuxt", "vite", "node"):
        return _node_build_commands(repo)
    if framework == "dotnet":
        return _dotnet_build_commands(repo)
    if framework == "python":
        return _python_build_commands(repo)
    if framework == "go":
        return ["go build ./..."]
    if framework == "rust":
        return ["cargo build --release"]
    return None


def resolve(repo_dir: str | Path) -> BuildStrategy:
    """Return the build strategy for a repo checkout.

    `repo_dir` is the absolute path to the workspace clone the agent
    or builder is about to act on. The function reads only manifest
    files; it never executes anything.

    The returned `BuildStrategy` is purely advisory data — call sites
    decide whether to honor it. Today:

      - `agent/ci/preflight.py` reads `validation` to pick the
        CodeBuild buildspec / docker invocation.
      - `services/builder/runner.py` reads `preview_image` to choose
        between docker build and nixpacks-against-a-sanitized-clone.
    """
    repo = Path(repo_dir)
    framework = _detect_framework(repo)

    # 1) Dockerfile — exact prod parity, beats everything.
    dockerfile = None
    for candidate in ("Dockerfile", "Dockerfile.prod", "Dockerfile.production"):
        if (repo / candidate).is_file():
            dockerfile = candidate
            break

    if dockerfile:
        return BuildStrategy(
            framework=framework or "dockerfile",
            validation=ValidationStrategy(
                type="dockerfile",
                dockerfile_path=dockerfile,
                reason=f"Dockerfile detected ({dockerfile}) — using exact prod parity for validation.",
            ),
            preview_image=PreviewImageStrategy(
                type="dockerfile",
                dockerfile_path=dockerfile,
                reason=f"Dockerfile detected ({dockerfile}) — using it for the preview image.",
            ),
        )

    # 2) No Dockerfile — split: native for validation, sanitized
    #    nixpacks for the preview image.
    native = _native_validation_commands(repo, framework) or []
    if not native:
        # No framework signature we recognize — punt validation to
        # nixpacks-sanitized as well. The caller can override.
        return BuildStrategy(
            framework=framework,
            validation=ValidationStrategy(
                type="nixpacks_sanitized",
                reason=(
                    "No Dockerfile and no recognized manifest "
                    "(package.json / *.csproj / pyproject.toml / etc.) — "
                    "falling back to nixpacks-sanitized for validation. "
                    "Add a Dockerfile or a build script to get native errors."
                ),
            ),
            preview_image=PreviewImageStrategy(
                type="nixpacks_sanitized",
                reason="No Dockerfile and no recognized manifest.",
            ),
        )
    return BuildStrategy(
        framework=framework,
        validation=ValidationStrategy(
            type="native",
            commands=native,
            reason=(
                f"No Dockerfile — running native {framework} commands directly "
                "for validation so the agent gets real toolchain errors. "
                "Nixpacks is NOT used for validation (founder rule, see memory: "
                "feedback_builder_codebuild_parity)."
            ),
        ),
        preview_image=PreviewImageStrategy(
            type="nixpacks_sanitized",
            reason=(
                "No Dockerfile — preview image goes through nixpacks against "
                "a sanitized temp clone (see services/builder/runner.py: "
                "_prepare_nixpacks_workspace)."
            ),
        ),
    )


__all__ = [
    "BuildStrategy",
    "ValidationStrategy",
    "PreviewImageStrategy",
    "resolve",
]
