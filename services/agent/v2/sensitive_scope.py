"""v2/sensitive_scope.py — deny-list pattern scanner for the
approval-gate.

The agent is allowed to PLAN any change. Before the plan is EXECUTED,
this module scans the planned file list against scope categories that
require explicit human approval (owner or super_admin). If any file
matches, the pipeline pauses and asks for approval.

This replaces the older blanket "never edit Dockerfile / nginx / CI /
IaC / .env" rule (`feedback_infra_files_forbidden.md`). Under the new
rule the agent can plan those changes, but it cannot execute them
without explicit human ack.

Categories (deliberately narrow — only operations a customer cares
about reviewing before they ship):

  db_schema      DB migrations, schema SQL
  deployment     Container / IaC / cloud config
  ci_cd          GitHub Actions, GitLab CI, Jenkins, CodeBuild
  secrets        .env files, *.pem/*.key, k8s Secret manifests
  prod_config    Production-mode service configs (nginx.conf,
                 appsettings.Production.json, etc.)
  repo_governance CODEOWNERS, branch-protection manifests

The scanner is purely structural — it doesn't try to reason about
intent. If a path matches a pattern, it's a hit. Approval gives the
agent the green light; denial fails the todo.
"""
from __future__ import annotations

import fnmatch
import re
from dataclasses import dataclass
from typing import Iterable

# ── Category definitions ────────────────────────────────────────────
#
# Each category lists glob patterns (matched against the FULL repo-
# relative path, case-insensitive) plus optional content predicates
# (callables that take the path's basename and return a bool).
#
# Globs match path segments separated by `/`. Use `**` for "any
# nesting depth". Patterns are pre-lowercased so the matcher can be
# case-insensitive without per-call overhead.

@dataclass(frozen=True)
class _CategoryDef:
    """One sensitive-scope category and what triggers it."""
    key: str
    label: str
    globs: tuple[str, ...]


CATEGORIES: tuple[_CategoryDef, ...] = (
    # DB SCHEMA — alembic, Django, Rails, EF Core, Sequelize, Prisma,
    # Knex, Flyway, plus bare *.sql that ALTERs / CREATEs / DROPs.
    _CategoryDef(
        key="db_schema",
        label="DB schema migration",
        globs=(
            # alembic / sqlalchemy
            "**/alembic/versions/*.py",
            "**/migrations/versions/*.py",
            # django
            "**/migrations/[0-9]*.py",
            # rails / activerecord
            "**/db/migrate/*.rb",
            "**/db/schema.rb",
            "**/db/structure.sql",
            # EF Core (.NET)
            "**/Migrations/*.cs",
            "**/migrations/*.cs",
            # Sequelize / Knex
            "**/migrations/*-*.js",
            "**/migrations/*-*.ts",
            "**/knex_migrations/*.js",
            "**/knex_migrations/*.ts",
            # Prisma
            "**/prisma/schema.prisma",
            "**/prisma/migrations/**",
            # Flyway / Liquibase
            "**/db/changelog/**",
            "**/db/migration/V*__*.sql",
            "**/db/migration/U*__*.sql",
            # Sqitch
            "**/sqitch/deploy/*.sql",
            "**/sqitch/revert/*.sql",
        ),
    ),
    # DEPLOYMENT — containers, k8s, terraform, helm, cloudformation,
    # ansible, EB extensions, Coolify / Vercel / Netlify configs.
    _CategoryDef(
        key="deployment",
        label="deployment / IaC",
        globs=(
            "Dockerfile", "**/Dockerfile", "**/Dockerfile.*",
            "docker-compose.yml", "docker-compose.yaml",
            "docker-compose.*.yml", "docker-compose.*.yaml",
            "**/docker-compose*.yml", "**/docker-compose*.yaml",
            "compose.yml", "compose.yaml",
            "compose.*.yml", "compose.*.yaml",
            # k8s manifests at common locations
            "**/k8s/**/*.yml", "**/k8s/**/*.yaml",
            "**/kubernetes/**/*.yml", "**/kubernetes/**/*.yaml",
            "**/manifests/**/*.yml", "**/manifests/**/*.yaml",
            # helm
            "**/helm/**/Chart.yaml", "**/helm/**/values*.yaml",
            "**/charts/**/Chart.yaml", "**/charts/**/values*.yaml",
            # terraform
            "**/*.tf", "**/*.tfvars",
            # cloudformation
            "**/cloudformation/*.yml", "**/cloudformation/*.yaml",
            "**/cloudformation/*.json",
            # ansible
            "**/ansible/**/*.yml", "**/ansible/**/*.yaml",
            "**/playbooks/*.yml", "**/playbooks/*.yaml",
            # AWS Elastic Beanstalk
            ".ebextensions/**", ".elasticbeanstalk/**",
            "**/.ebextensions/**",
            # buildpacks / nixpacks
            "nixpacks.toml", "Procfile",
            # Coolify / Vercel / Netlify / Render / Fly
            "coolify*.json", "vercel.json", "netlify.toml",
            "render.yaml", "fly.toml",
            # systemd
            "**/*.service",
        ),
    ),
    # CI/CD pipelines.
    _CategoryDef(
        key="ci_cd",
        label="CI/CD pipeline",
        globs=(
            ".github/workflows/**",
            ".gitlab-ci.yml", ".gitlab/ci/**",
            "Jenkinsfile", "**/Jenkinsfile",
            "buildspec.yml", "buildspec*.yml",  # AWS CodeBuild
            "azure-pipelines.yml", "azure-pipelines/*.yml",
            ".circleci/config.yml",
            "bitbucket-pipelines.yml",
            "appveyor.yml", ".appveyor.yml",
            ".drone.yml", ".drone.yaml",
        ),
    ),
    # SECRETS / env / credentials. The customer's repo .env is the
    # most common; never assume "the agent knows" what's safe to write.
    _CategoryDef(
        key="secrets",
        label="secrets / environment",
        globs=(
            ".env", ".env.*", "**/.env", "**/.env.*",
            "*.pem", "*.key", "**/*.pem", "**/*.key",
            "*.crt", "**/*.crt",  # certs — schema-relevant for prod
            "*.p12", "*.pfx", "**/*.p12", "**/*.pfx",
            "**/secrets/**",
            "**/credentials.json", "**/credentials/**",
            # k8s Secret manifests live alongside others — match by
            # name; the content check (kind: Secret) is a second-pass
            # responsibility outside this scanner.
            "**/secret*.yml", "**/secret*.yaml",
        ),
    ),
    # PRODUCTION CONFIG — non-development service configs.
    _CategoryDef(
        key="prod_config",
        label="production config",
        globs=(
            "**/nginx.conf", "**/nginx/*.conf",
            "**/apache.conf", "**/httpd.conf",
            "**/gunicorn*.conf.py", "**/gunicorn*.py",
            "**/uwsgi.ini",
            "**/pm2.config.js", "**/ecosystem.config.js",
            # .NET prod config
            "**/appsettings.Production.json",
            "**/appsettings.Prod.json",
            # Rails prod
            "**/config/environments/production.rb",
            # Django prod
            "**/settings/production.py",
            "**/settings_production.py",
            # Spring prod
            "**/application-prod.properties",
            "**/application-prod.yml",
            "**/application-production.properties",
            "**/application-production.yml",
        ),
    ),
    # REPO GOVERNANCE — anything that changes who can merge / review.
    _CategoryDef(
        key="repo_governance",
        label="repository governance",
        globs=(
            "CODEOWNERS", ".github/CODEOWNERS",
            "docs/CODEOWNERS",
            "**/CODEOWNERS",
        ),
    ),
)


# Pre-compile a flat case-insensitive matcher for fast hot-path use.
# fnmatch handles `*` and `?` but not `**`; we translate `**` ourselves
# into a regex equivalent so deeply-nested paths match.
def _glob_to_re(glob: str) -> re.Pattern:
    """Translate a glob (with `**` and `[...]` support) to a regex.

    Rules:
      `**`     → matches any number of path segments (including zero).
      `*`      → matches anything except `/`.
      `?`      → matches one char except `/`.
      `[abc]`  → character class (passed through to regex).
      `[!abc]` → negated class (`!` → `^` for regex compat).
      everything else: literal.

    Patterns are pre-lowercased so the matcher is case-insensitive
    without per-call regex flag overhead.
    """
    g = glob.lower()
    parts = []
    i = 0
    while i < len(g):
        c = g[i]
        if c == "*":
            if i + 1 < len(g) and g[i + 1] == "*":
                # `**` — any nesting depth
                parts.append(".*")
                i += 2
                # If followed by `/`, consume it so `a/**/b` matches `a/b`
                # in addition to `a/x/b`.
                if i < len(g) and g[i] == "/":
                    i += 1
            else:
                parts.append("[^/]*")
                i += 1
        elif c == "?":
            parts.append("[^/]")
            i += 1
        elif c == "[":
            # Character class — consume up to the matching `]`. Glob
            # uses `[!...]` for negation; regex uses `[^...]`. Inside
            # the class, regex special chars don't need escaping.
            j = i + 1
            if j < len(g) and g[j] == "!":
                cls = "^"
                j += 1
            else:
                cls = ""
            while j < len(g) and g[j] != "]":
                cls += g[j]
                j += 1
            if j >= len(g):
                # Unclosed bracket — treat the `[` as literal and back up.
                parts.append("\\[")
                i += 1
                continue
            parts.append("[" + cls + "]")
            i = j + 1
        elif c in r"\.+(){}|^$":
            parts.append("\\" + c)
            i += 1
        else:
            parts.append(c)
            i += 1
    return re.compile("^" + "".join(parts) + "$")


# Pre-compiled patterns by category. Built once at import time.
_COMPILED: list[tuple[_CategoryDef, list[re.Pattern]]] = [
    (cat, [_glob_to_re(g) for g in cat.globs])
    for cat in CATEGORIES
]


@dataclass(frozen=True)
class ScopeHit:
    """One sensitive file flagged by the scanner."""
    path: str
    category: str            # e.g. "db_schema"
    category_label: str      # human-readable, e.g. "DB schema migration"


# Cross-project workspace prefix: planner machine_plan paths arrive as
# `proj_<hex>/<label>/<repo-relative>` (the same prefix behind the planner-read
# and plan-verify path bugs). The deny globs are repo-ROOT-anchored (regex
# `^…$`), so a root-anchored pattern like `.github/workflows/**` NEVER matches
# `proj_ab12/v1API/.github/workflows/deploy.yml` — the file sails past the
# approval gate (the #464 customer-prod-hijack class; SISA 2026-09-21). Globs
# with a `**/` sibling (Dockerfile, docker-compose, CODEOWNERS) absorbed the
# prefix and were safe; the root-anchored ones (.github/workflows, buildspec,
# .gitlab-ci, .circleci, bitbucket, Procfile, vercel/render/fly/netlify, …) were
# not. Fix: scan BOTH the raw path AND its prefix-stripped repo-relative form so
# the anchored globs see the real repo path. Stripping only ADDS coverage — it
# can never let a formerly-flagged path pass — the safe direction for a gate.
_PROJ_PREFIX_2 = re.compile(r"^proj_[0-9a-z]+/[^/]+/(.+)$")
_PROJ_PREFIX_1 = re.compile(r"^proj_[0-9a-z]+/(.+)$")


def _scan_candidates(p: str) -> list[str]:
    """The normalized path plus its repo-relative form(s) with the cross-project
    `proj_<hex>/<label>/` workspace prefix stripped (2-segment, then a 1-segment
    fallback). De-duped, order preserved."""
    cands = [p]
    for rx in (_PROJ_PREFIX_2, _PROJ_PREFIX_1):
        m = rx.match(p)
        if m and m.group(1) not in cands:
            cands.append(m.group(1))
    return cands


def scan_paths(paths: Iterable[str]) -> list[ScopeHit]:
    """Return every (path, category) pair where path matches a deny-list
    glob. One path can hit multiple categories (e.g. an .env file under
    .ebextensions is both secrets + deployment) — caller can dedupe.

    `paths` may be repo-relative OR carry the cross-project `proj_<hex>/<label>/`
    workspace prefix; BOTH forms are scanned (see `_scan_candidates`) so a
    root-anchored deny glob can't be bypassed by the prefix. Case-insensitive.
    """
    hits: list[ScopeHit] = []
    for raw in paths:
        if not raw:
            continue
        p = str(raw).strip()
        # Tolerate "./foo" and stray leading slashes; the scanner is a
        # filter, not a validator.
        if p.startswith("./"):
            p = p[2:]
        p = p.lstrip("/").lower()
        if not p:
            continue
        candidates = _scan_candidates(p)
        for cat, patterns in _COMPILED:
            if any(pat.match(cand) for cand in candidates for pat in patterns):
                hits.append(ScopeHit(
                    path=raw, category=cat.key,
                    category_label=cat.label,
                ))
    return hits


def scan_machine_plan(machine_plan: dict | None) -> list[ScopeHit]:
    """Pull paths from a planner machine_plan and run scan_paths on them.

    Accepts the shape produced by spec_pipeline._parse_plan_json:
        {"files_to_modify": [{"path": "..."}, ...],
         "files_to_create": [{"path": "..."}, ...],
         "files_to_delete": [{"path": "..."}, ...]}

    Tolerates strings or dicts (some prompts return either). Missing /
    malformed buckets are silently skipped — this is a security filter,
    not a contract validator.
    """
    if not isinstance(machine_plan, dict):
        return []
    collected: list[str] = []
    for bucket in ("files_to_modify", "files_to_create", "files_to_delete"):
        items = machine_plan.get(bucket) or []
        if not isinstance(items, list):
            continue
        for item in items:
            if isinstance(item, str):
                collected.append(item)
            elif isinstance(item, dict):
                path = item.get("path") or item.get("file") or ""
                if path:
                    collected.append(path)
    return scan_paths(collected)


def summarize_hits(hits: list[ScopeHit]) -> dict[str, list[str]]:
    """Group hits by category for display.

    Returns:
        {"db_schema": ["...migrations/X.py", ...],
         "deployment": [...],
         ...}
    """
    out: dict[str, list[str]] = {}
    for h in hits:
        out.setdefault(h.category, []).append(h.path)
    return out


# Convenience constants for callers that want a single boolean rather
# than enumerating hits.

def requires_approval(machine_plan: dict | None) -> bool:
    """True if the plan touches ANY sensitive category."""
    return bool(scan_machine_plan(machine_plan))
