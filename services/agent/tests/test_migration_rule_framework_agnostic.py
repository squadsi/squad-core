"""test_migration_rule_framework_agnostic — 2026-05-28.

SquadCode targets every framework, every language, every model. The
prior approach was framework-specific:

  - `v2/ef_migration_validator.py` (deleted) — regex-policed EF Core
    `Migrations/*.cs` pairs with `.Designer.cs` companions
  - `_detect_ef_core_repos` + `_EF_PKG_RE` in `v2/agents/unified.py`
    (deleted) — detected EF Core in `.csproj` files
  - ~60-line EF-only prompt block (deleted) — dotnet-ef-specific
    guidance gated on the detector firing

Founder principle (2026-05-28): "Squad serves all kind of frameworks
and programming languages, also all models. We must trust the LLM but
help them, not write the codes for them." Per-framework regex policers
are write-codes-for-them. Builder routing (already shipped) +
framework-agnostic prompt rules are help-them.

This file pins the rip-out + the replacement:
  - The three EF-specific modules / blocks are GONE
  - The new `_MIGRATION_RULE_BLOCK` constant exists, names common
    framework CLIs, and forbids hand-authoring migration files
  - The block is injected into the executor system prompt
    unconditionally (not gated on any per-framework detector)
"""
from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
UNIFIED = ROOT / "v2" / "agents" / "unified.py"
CLAUDE_RUNNER = ROOT / "claude_runner.py"
EF_VALIDATOR = ROOT / "v2" / "ef_migration_validator.py"


def _read(p: Path) -> str:
    return p.read_text(encoding="utf-8")


# ── 1) The EF-specific modules / functions / constants are GONE ──────


def test_ef_migration_validator_module_deleted():
    """v2/ef_migration_validator.py was a regex policer for EF Core
    Migrations/*.cs without .Designer.cs companions. Removed 2026-05-28
    per founder directive."""
    assert not EF_VALIDATOR.exists(), (
        "v2/ef_migration_validator.py still exists — should be deleted. "
        "SquadCode is multi-framework; per-ORM validators are a losing "
        "maintenance game."
    )


def test_claude_runner_does_not_import_ef_validator():
    """The Layer-B wiring in claude_runner.py that called
    `find_unpaired_ef_migrations` is gone."""
    src = _read(CLAUDE_RUNNER)
    assert "ef_migration_validator" not in src, (
        "claude_runner.py still references ef_migration_validator — "
        "the import / call needs to be removed"
    )
    assert "find_unpaired_ef_migrations" not in src, (
        "claude_runner.py still calls find_unpaired_ef_migrations — "
        "the EF-specific Layer-B wiring lingers"
    )


def test_unified_no_ef_detector():
    """`_detect_ef_core_repos` + `_EF_PKG_RE` are gone from
    `v2/agents/unified.py`. Only the explanatory comment marker
    that says they were removed should remain."""
    src = _read(UNIFIED)
    # The function `def _detect_ef_core_repos` must NOT exist.
    assert "def _detect_ef_core_repos" not in src, (
        "_detect_ef_core_repos function lingers in unified.py"
    )
    # The regex constant must NOT exist as an assignment.
    # (The comment naming it for context is fine; an actual
    # `_EF_PKG_RE = re.compile(...)` is not.)
    assert "_EF_PKG_RE = " not in src, (
        "_EF_PKG_RE constant lingers in unified.py"
    )
    # No call site either.
    assert "_detect_ef_core_repos(" not in src, (
        "unified.py still calls _detect_ef_core_repos — the EF prompt "
        "section that depended on the detector wasn't fully removed"
    )


# ── 2) The replacement constant exists + spans common frameworks ─────


def test_migration_rule_constant_exists():
    """The framework-agnostic constant must be defined."""
    src = _read(UNIFIED)
    assert "_MIGRATION_RULE_BLOCK" in src, (
        "_MIGRATION_RULE_BLOCK constant missing from unified.py"
    )
    # And it must be injected into the system prompt (not just defined).
    assert "system += _MIGRATION_RULE_BLOCK" in src, (
        "_MIGRATION_RULE_BLOCK exists but isn't appended to the system "
        "prompt — executor won't see the rule"
    )


def test_migration_rule_names_common_clis_across_frameworks():
    """The rule must name CLIs the LLM is likely to encounter so it
    can match the project's tooling. If any major framework is
    missing, the rule is no better than the EF-only version we just
    removed."""
    src = _read(UNIFIED)
    # The expected CLI fragments. Each is the canonical command
    # phrase for that framework — if the prompt no longer mentions
    # it, the LLM won't recognize the framework when scanning the
    # project.
    expected = [
        "dotnet ef migrations add",        # EF Core / .NET
        "python manage.py makemigrations",  # Django
        "alembic revision --autogenerate",  # SQLAlchemy / Alembic
        "rails generate migration",         # Rails
        "prisma migrate",                   # Prisma
        "typeorm migration",                # TypeORM
        "sequelize-cli migration",          # Sequelize
        "knex migrate",                     # Knex
        "golang-migrate",                   # Go migrations
        "flyway",                           # Flyway
        "liquibase",                        # Liquibase
        "goose",                            # Goose
        "diesel migration",                 # Diesel (Rust)
    ]
    missing = [phrase for phrase in expected if phrase not in src]
    assert not missing, (
        f"Migration rule prompt is missing CLIs for {missing}. "
        f"SquadCode targets every framework — pre-fix this was EF-only "
        f"and the LLM hand-wrote Django/Prisma/etc. migrations too."
    )


def test_migration_rule_forbids_handwriting():
    """The principle the rule enforces: never hand-author migration
    files. Without this anchor the LLM falls back to `write_file`
    when the CLI fails or it's unfamiliar with the toolchain."""
    src = _read(UNIFIED)
    # The exact prohibition phrasing the LLM should pattern-match on.
    assert "NEVER hand-write migration files" in src or (
        "never hand-author migration files" in src.lower()
    ), "rule no longer forbids hand-authoring migration files"
    # And the "if CLI fails, STOP" clause — this is what blocks the
    # fallback-to-handwriting failure mode.
    assert "If the CLI fails" in src, (
        "rule missing the 'if the CLI fails, STOP' clause — model will "
        "fall back to hand-authoring when the CLI errors out"
    )
    assert "Do NOT hand-author" in src, (
        "rule missing the explicit 'Do NOT hand-author' on CLI failure"
    )


def test_migration_rule_unconditional_injection():
    """The rule must be injected for EVERY executor invocation, not
    gated on a framework detector. The previous version was gated on
    `_ef_repos` (only fired for .NET-with-EF projects); that's why
    Django / Prisma / Rails / etc. work hand-wrote migrations.
    """
    src = _read(UNIFIED)
    # Find the line where the rule gets appended.
    idx = src.find("system += _MIGRATION_RULE_BLOCK")
    assert idx != -1, (
        "_MIGRATION_RULE_BLOCK is never appended to the system prompt"
    )
    # The line directly preceding the append must NOT contain an `if`
    # condition that gates it. We check a small window for a gating
    # `if`. (The detector previously appeared as `if _ef_repos:`.)
    window = src[max(0, idx - 200):idx]
    assert "if _ef_repos" not in window, (
        "rule injection still gated on `_ef_repos` — should be "
        "unconditional"
    )
    # Sanity: no other framework detector pattern in the window.
    assert "if _detect_" not in window, (
        "rule injection still gated on a per-framework detector — "
        "should be unconditional"
    )
