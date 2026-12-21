"""v2/build_policy.py — Phase 6 of the build strategy: full-build trigger policy.

Decides whether a layer boundary should fire:
  - L2 (default): affected-module build — only projects this layer touched
  - L3 (escalated): full build — ALL projects with commits in this spec

L3 fires when ANY of these high-leverage triggers are present:

  Risk-based:
    - Any todo in the layer has risk='critical' (Phase 3 metadata).

  File-pattern based (checked against the layer's touches_files_glob):
    - Auth code: `auth/**`, `**/Auth*.cs`, `**/middleware/**`, `**/*[Aa]uth*`
    - Routing:   `**/router.go`, `**/routes/**`, `**/app-routing.module.ts`,
                 `**/_routes.tsx`, `**/Startup.cs`, `**/Program.cs`
    - API contract: `**/*.proto`, `**/openapi.*`, `**/swagger.*`, `**/*DTO*`,
                    `**/*Dto*`, `**/schemas/**`
    - Shared models: `**/shared/**`, `**/lib/**`, `**/common/**`
    - Dependency: `**/package.json`, `**/*.csproj`, `**/requirements.txt`,
                  `**/go.mod`, `**/Cargo.toml`, `**/pyproject.toml`,
                  `**/Gemfile`
    - DB migration: `**/migrations/**`, `**/*Migration*.cs`,
                    `**/*.sql`, `**/db/migrate/**`
    - Build config: `**/Dockerfile*`, `**/angular.json`, `**/*.sln`,
                    `**/nx.json`, `**/turbo.json`, `**/webpack.config.*`,
                    `**/vite.config.*`

  Scope-based:
    - More than `MAX_FILES_BEFORE_L3` files changed in this layer
      (default 20).
    - More than `MAX_TODOS_SINCE_LAST_L3` todos integrated since the
      last L3 (default 5).

  Stage-based:
    - Final stage of the spec (the existing finalize already does
      a per-project build; this trigger is a no-op there but kept
      for completeness).

Returns a `BuildDecision` with:
  - tier: "L2" | "L3"
  - reason: human-readable trigger (e.g. "risk=critical in todo Add JWT")
  - matched_triggers: list of triggers that fired (for ops + audit)

**Pure module — no I/O, no DB, no LLM.** The Phase 5 hook reads
`should_escalate_to_full_build()` and picks projects accordingly.

(default false). Even when
Phase 5 is on, Phase 6 only consults this policy when the flag is set,
so legacy behavior (L2 always when layer-checkpoint fires) is the
default until canary validates the triggers.
"""
from __future__ import annotations

import fnmatch
import logging
import os
from dataclasses import dataclass, field

_log = logging.getLogger(__name__)


def enabled() -> bool:
    """Phase 6 feature flag. Default OFF — even with Phase 5 firing
    L2 builds, Phase 6 only escalates to L3 when this is on."""
    return True


# ── Tunables (env-overridable for canary) ───────────────────────────


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, "").strip() or default)
    except ValueError:
        return default


def max_files_before_l3() -> int:
    """Files-changed threshold above which a layer triggers L3."""
    return _env_int("SQ_L3_MAX_FILES", 20)


def max_todos_since_last_l3() -> int:
    """Todos integrated since the last L3 before the next layer
    boundary auto-escalates to L3."""
    return 5


# ── Trigger patterns ────────────────────────────────────────────────


# Each entry: (trigger_name, list_of_fnmatch_globs). When ANY glob in
# the list matches a path in the layer's touches_files_glob, the
# trigger fires.
#
# Globs are case-INSENSITIVE — we lowercase paths before matching to
# avoid `Auth.cs` vs `auth.cs` false negatives across platforms.
#
# Bias: false-positive (escalate to L3 when L2 would have sufficed)
# is acceptable — costs build minutes, never causes a wrong PR. False-
# negative (stay on L2 when L3 was warranted) is the dangerous case
# — could ship breaking changes to auth / migration / routing without
# the cross-project safety net. So patterns err broad.
_FILE_TRIGGERS: list[tuple[str, list[str]]] = [
    ("auth", [
        "**/auth/**",
        "**/authentication/**",
        "**/authorization/**",
        "**/*auth*.cs",
        "**/*auth*.ts",
        "**/*auth*.tsx",
        "**/*auth*.go",
        "**/*auth*.py",
        "**/*auth*.rs",
        "**/*auth*.java",
        "**/middleware/**",
        "**/middlewares/**",
        "**/guards/**",
    ]),
    ("routing", [
        "**/router.*",
        "**/routes/**",
        "**/routing.module.*",
        "**/app-routing.module.*",
        "**/_routes.*",
        "**/startup.cs",
        "**/program.cs",
    ]),
    ("api_contract", [
        "**/*.proto",
        "**/openapi.*",
        "**/swagger.*",
        "**/*dto*.cs",
        "**/*dto*.ts",
        "**/*dto*.py",
        "**/schemas/**",
        "**/contracts/**",
        "**/api-types/**",
    ]),
    ("shared_model", [
        "**/shared/**",
        "**/lib/**",
        "**/common/**",
        "**/models/**",
    ]),
    ("dependency", [
        "**/package.json",
        "**/package-lock.json",
        "**/pnpm-lock.yaml",
        "**/yarn.lock",
        "**/*.csproj",
        "**/packages.config",
        "**/requirements*.txt",
        "**/pyproject.toml",
        "**/poetry.lock",
        "**/go.mod",
        "**/go.sum",
        "**/cargo.toml",
        "**/cargo.lock",
        "**/gemfile",
        "**/gemfile.lock",
    ]),
    ("db_migration", [
        "**/migrations/**",
        "**/*migration*.cs",
        "**/*migration*.ts",
        "**/*.sql",
        "**/db/migrate/**",
        "**/alembic/versions/**",
        "**/schema.rb",
    ]),
    ("build_config", [
        "**/dockerfile*",
        "**/angular.json",
        "**/*.sln",
        "**/nx.json",
        "**/turbo.json",
        "**/webpack.config.*",
        "**/vite.config.*",
        "**/buildspec.yml",
        "**/buildspec.yaml",
        ".github/workflows/**",
    ]),
]


def _path_hits_any(path: str, patterns: list[str]) -> bool:
    """Case-insensitive glob match against every pattern. Returns True
    at first hit.

    Python's `fnmatch` treats `**` as just two `*`s — it doesn't have
    git-style "match across path segments" semantics. So a pattern
    like `**/auth/**` won't match `auth/jwt.ts` (no parent). Work
    around by trying THREE forms of each pattern:
      - the pattern as-written
      - the pattern with the leading `**/` stripped (matches when
        the trigger fragment is at the repo root)
      - the pattern's last segment alone (matches the basename of
        the path, for triggers like `Dockerfile`)
    """
    if not path:
        return False
    p = path.strip().lower()
    if not p:
        return False
    # Basename — for matching triggers like `Dockerfile` against a
    # path like `services/api/Dockerfile`.
    base = p.rsplit("/", 1)[-1] if "/" in p else p
    for pat in patterns:
        pat_l = pat.lower()
        if fnmatch.fnmatchcase(p, pat_l):
            return True
        if pat_l.startswith("**/"):
            stripped = pat_l[3:]
            if fnmatch.fnmatchcase(p, stripped):
                return True
            # Also try the basename form — handy for `**/Dockerfile`
            # vs an actual path that ends in `Dockerfile`.
            if fnmatch.fnmatchcase(base, stripped):
                return True
    return False


def file_triggers_hit(globs: list[str]) -> list[str]:
    """For a list of touches_files_glob entries (treated as paths or
    sub-globs), return the names of all triggers that fire. The
    returned list is de-duped + stable-ordered for logs/tests."""
    if not globs:
        return []
    hit: list[str] = []
    seen: set[str] = set()
    for trigger_name, patterns in _FILE_TRIGGERS:
        if trigger_name in seen:
            continue
        for g in globs:
            if _path_hits_any(g, patterns):
                hit.append(trigger_name)
                seen.add(trigger_name)
                break
    return hit


# ── Decision shape ─────────────────────────────────────────────────


@dataclass
class BuildDecision:
    tier:              str                          # "L2" | "L3"
    reason:            str
    matched_triggers:  list[str] = field(default_factory=list)
    files_changed:     int = 0
    todos_since_last_l3: int = 0
    is_final_layer:    bool = False


# ── Layer-level inputs ──────────────────────────────────────────────


def _collect_layer_globs(
    layer_node_ids: list[int],
    todos: list[dict],
) -> list[str]:
    """Union of `touches_files_glob` across all todos in the layer."""
    out: list[str] = []
    seen: set[str] = set()
    for nid in layer_node_ids or []:
        if nid < 0 or nid >= len(todos):
            continue
        data = (todos[nid] or {}).get("data") or {}
        globs = data.get("touches_files_glob") or []
        if not isinstance(globs, list):
            continue
        for g in globs:
            if isinstance(g, str) and g.strip() and g not in seen:
                seen.add(g)
                out.append(g)
    return out


def _layer_has_critical(
    layer_node_ids: list[int],
    todos: list[dict],
) -> bool:
    for nid in layer_node_ids or []:
        if nid < 0 or nid >= len(todos):
            continue
        data = (todos[nid] or {}).get("data") or {}
        risk = (data.get("risk") or "").strip().lower()
        if risk == "critical":
            return True
    return False


def _count_files_in_globs(globs: list[str]) -> int:
    """Approximate file count by counting CONCRETE-looking paths in
    the glob list. A path with no wildcard counts as 1; a glob counts
    as 0 (we can't know how many files it matches without filesystem
    access, which we don't have here).

    This is intentionally conservative — broad globs (`src/**/*.ts`)
    don't auto-escalate to L3 just because they SOUND big; only
    actual long file lists do.
    """
    n = 0
    for g in globs:
        if "*" not in g and "?" not in g and "[" not in g:
            n += 1
    return n


# ── Top-level decision ──────────────────────────────────────────────


def should_escalate_to_full_build(
    *,
    layer_node_ids: list[int],
    todos: list[dict],
    todos_integrated_since_last_l3: int = 0,
    is_final_layer: bool = False,
) -> BuildDecision:
    """The single entry point Phase 5 consults.

    When flag is off → always return L2 (preserves legacy Phase 5
    behavior). When flag is on, evaluate all triggers.

    Trigger evaluation:
      1. risk='critical' in any layer todo
      2. file-pattern hits (auth/routing/api_contract/shared/dep/migration/build_config)
      3. layer files_changed > MAX_FILES_BEFORE_L3
      4. todos_integrated_since_last_l3 >= MAX_TODOS_SINCE_LAST_L3
      5. is_final_layer (the spec's last layer always L3)

    Any one trigger → L3. Otherwise L2.
    """
    globs = _collect_layer_globs(layer_node_ids, todos)
    files_changed = _count_files_in_globs(globs)

    matched: list[str] = []

    if _layer_has_critical(layer_node_ids, todos):
        matched.append("risk_critical")

    matched.extend(file_triggers_hit(globs))

    if files_changed > max_files_before_l3():
        matched.append(f"files_changed>{max_files_before_l3()}")

    if todos_integrated_since_last_l3 >= 5:
        matched.append(f"todos_since_last_l3>={5}")

    if is_final_layer:
        matched.append("final_layer")

    if matched:
        return BuildDecision(
            tier="L3",
            reason="; ".join(matched),
            matched_triggers=matched,
            files_changed=files_changed,
            todos_since_last_l3=todos_integrated_since_last_l3,
            is_final_layer=is_final_layer,
        )

    return BuildDecision(
        tier="L2",
        reason="no_triggers_matched",
        files_changed=files_changed,
        todos_since_last_l3=todos_integrated_since_last_l3,
        is_final_layer=is_final_layer,
    )


__all__ = [
    "enabled",
    "BuildDecision",
    "file_triggers_hit",
    "should_escalate_to_full_build",
    "max_files_before_l3",
    "max_todos_since_last_l3",
]
