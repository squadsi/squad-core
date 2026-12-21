"""test_cheap_wins_2026_08_11.py — the SQUAD_LINE_AUDIT cheap-wins batch.

Six high-impact, low-effort fixes, each hitting a root the audit named:

1. zombie_sweep terminal list — the raw-SQL specs repaint used a 4-state list
   and repainted honest terminal specs (no_changes_needed / partial_success /
   expired / generation_failed / rejected) as `failed`. Use canonical SPEC_TERMINAL.
2. tenant_learner prompt noise — anti-pattern failure records ("Avoid: Session
   failed") were rendered under "Patterns that work" into every executor prompt.
3. C#/.NET endpoint slash mismatch — atlas stores `api/x`, grounding queried
   `/api/x` → every existing endpoint read as "likely new" (route invention).
4. per-tool result caps — a flat result[:4000] for ALL tools truncated files /
   build errors / greps mid-stream.
5. completed_unverified — the REPRODUCE+VERIFY gate stamps it, but it was never
   a legal state.
6. empty-plan REPAIR loop flipped on + honest-BLOCKED detection
   so a genuine external block is surfaced honestly, not re-prompted-into-invention.
"""
import pathlib

_AGENT = pathlib.Path(__file__).resolve().parents[1]


def _src(rel: str) -> str:
    return (_AGENT / rel).read_text()


# ── 1. zombie_sweep uses the canonical 8-state terminal set ──────────────────
def test_recovery_uses_canonical_spec_terminal():
    src = _src("v2/recovery_agent.py")
    assert "from v2.states import SPEC_TERMINAL as _CANON_SPEC_TERMINAL" in src
    assert "_SPEC_TERMINAL_IN =" in src
    # the corrupting repaint + the stranded-milestone guard both reference it
    assert "WHERE state NOT IN {_SPEC_TERMINAL_IN}" in src
    assert "sp.state NOT IN {_SPEC_TERMINAL_IN}" in src
    # the old 4-state repaint literal is gone (it repainted honest terminals)
    assert "NOT IN ('completed','failed','rejected','cancelled')" not in src


def test_recovery_terminal_in_renders_all_8_states():
    # replicate the module-level construction to prove every terminal state is
    # present (so no honest terminal spec is ever re-swept to `failed`).
    from v2.states import SPEC_TERMINAL
    rendered = "(" + ", ".join(f"'{s}'" for s in sorted(SPEC_TERMINAL)) + ")"
    for st in ("no_changes_needed", "partial_success", "expired",
               "generation_failed", "rejected", "completed", "failed", "cancelled"):
        assert f"'{st}'" in rendered


# ── 2. tenant_learner prompt-noise quarantine ────────────────────────────────
def test_learn_hooks_quarantines_antipattern_noise():
    src = _src("memory/learn_hooks.py")
    assert "def _is_noise(" in src
    # positive patterns only, with a confidence floor
    assert 'getattr(s, "type", "pattern") in ("pattern", "convention")' in src
    assert 'getattr(s, "confidence", 0.0) >= 0.5' in src
    # anti-patterns render under a CORRECT heading, never "Patterns that work"
    assert 'getattr(s, "type", "") == "anti-pattern"' in src
    assert "Known pitfalls to avoid" in src
    # the generic-failure noise set is filtered
    assert '"session failed"' in src and '"failed"' in src


# ── 3. C#/.NET endpoint leading-slash normalization ──────────────────────────
def test_atlas_endpoint_strips_leading_slash():
    src = _src("atlas/db.py")
    assert 'norm_path = path.strip().lstrip("/") or path.strip()' in src


# ── 4. per-tool executor result caps ─────────────────────────────────────────
def test_claude_runner_per_tool_result_caps():
    src = _src("claude_runner.py")
    assert "_READ_TOOLS =" in src
    assert '"read_file"' in src and '"list_dir"' in src
    assert "24000" in src and "16000" in src
    # the flat 4000-for-everything cap is gone; a paging hint is appended
    assert "content: result[:4000]" not in src
    assert "truncated" in src


# ── 5. completed_unverified is a legal terminal state ────────────────────────
def test_completed_unverified_is_legal_state():
    from v2.states import SPEC_STATES, SPEC_TERMINAL
    assert "completed_unverified" in SPEC_STATES
    assert "completed_unverified" in SPEC_TERMINAL


def test_migration_079_relaxes_specs_state_valid():
    mig = _src("alembic/versions/079_completed_unverified_state.py")
    assert "specs_state_valid" in mig
    assert "completed_unverified" in mig
    assert 'down_revision = "078"' in mig


def test_db_init_relaxes_specs_state_valid_for_prod():
    # prod applies schema via db.py::_run_init_schema_locked (alembic is CI-only)
    src = _src("db.py")
    assert "specs_state_valid" in src
    assert "'completed_unverified'" in src


# ── 6. empty-plan REPAIR on + honest-BLOCKED detection ───────────────────────


def test_plan_pipeline_skips_repair_on_honest_block():
    src = _src("v2/orchestration/spec_pipeline.py")
    # reclassifies an empty plan whose prose is an honest external blocker
    assert "def _plan_declares_blocked(" in src
    assert "elif _plan_declares_blocked(_plan_obj):" in src
    # it runs BEFORE the repair loop so the loop is skipped for honest blocks
    i_blocked = src.find("elif _plan_declares_blocked(_plan_obj):")
    # 2026-09-16/17: the repair loop also fires on a fuzzy-no-diff refusal (gap
    # localized OR bug-intent), forced even when the flag is off — still AFTER the
    # blocked branch.
    i_repair = src.find("if _empty_machine_plan and (_plan_repair_enabled() or _refuse_fuzzy_no_diff):")
    assert 0 < i_blocked < i_repair


def test_plan_declares_blocked_behaviour():
    import pytest
    pytest.importorskip("structlog")  # spec_pipeline needs full deps (CI has them)
    from v2.orchestration.spec_pipeline import _plan_declares_blocked as b
    # honest external blockers → surfaced as blocked (repair can't clear them)
    assert b({"customer_summary": "This requires access to the payment provider dashboard"}) is True
    assert b({"executor_brief": "The config lives outside the repository"}) is True
    assert b({"customer_summary": "هذا خارج المستودع ويتطلب صلاحية"}) is True
    # a "couldn't localize" empty plan must NOT block — the repair loop retries it
    assert b({"executor_brief": "I could not find the handler in the code"}) is False
    # no-change prose is not a block
    assert b({"customer_summary": "already implemented, nothing to change"}) is False
    assert b({}) is False
    assert b(None) is False
