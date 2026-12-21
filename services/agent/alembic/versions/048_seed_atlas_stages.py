"""048_seed_atlas_stages — register Atlas stages in stage_model_config

Per founder ask 2026-05-18: three Atlas helpers hardcoded the
Claude Haiku 4.5 model directly via `bedrock-runtime.invoke_model`,
bypassing `stage_model_config`. This:
  1. Made model selection opaque to operators (no admin Models panel
     visibility, no per-tenant override, no migration path to Nova Lite).
  2. Hid Atlas cost in the `unknown` bucket of admin cost views.

Three new stages seeded here:

  atlas_summary    — atlas/summaries.py per-node 1-3 sentence summaries
  atlas_clustering — atlas/clustering.py 1-2 word topic labels
  atlas_glossary   — atlas/glossary.py business-term extraction

All three are pure classification / metadata / summarization tasks
(per `feedback_nova_not_for_reasoning`: Nova IS allowed for these).

Priority chain per stage:
  1. amazon.nova-lite-v1:0           (primary — 13× cheaper input,
                                      16× cheaper output than Haiku 4.5)
  2. us.anthropic.claude-haiku-4-5   (fallback — proven, was the
                                      hardcoded model before this)
  3. us.anthropic.claude-sonnet-4-6  (last resort if cheaper tiers
                                      throttled — Atlas keeps running)

ON CONFLICT DO NOTHING preserves operator edits made between this
migration and the next.

Also drops `stage_model_config_stage_valid` (migration 030). The
hard-coded 10-name enum was already a wart: every new stage required
a schema migration to expand the list, and migration 048's failure on
prod was a direct hit. Stage names are operator-facing strings; the
admin Models panel is the validation surface, not a DB CHECK.
"""
from alembic import op

revision = "048"
down_revision = "047"
branch_labels = None
depends_on = None

_NOVA_LITE = "amazon.nova-lite-v1:0"
_HAIKU_45 = "us.anthropic.claude-haiku-4-5-20251001-v1:0"
_SONNET_46 = "us.anthropic.claude-sonnet-4-6"

_STAGES = ("atlas_summary", "atlas_clustering", "atlas_glossary")


def upgrade() -> None:
    op.execute(
        "ALTER TABLE stage_model_config "
        "DROP CONSTRAINT IF EXISTS stage_model_config_stage_valid"
    )

    values = ",\n            ".join(
        f"('{stage}', {priority}, '{model}', 'bedrock', '{note}')"
        for stage in _STAGES
        for priority, model, note in (
            (1, _NOVA_LITE, "primary — Nova Lite (13x cheaper than Haiku)"),
            (2, _HAIKU_45,  "fallback — Haiku 4.5 (was the hardcoded model)"),
            (3, _SONNET_46, "last resort — Sonnet 4.6"),
        )
    )
    op.execute(f"""
        INSERT INTO stage_model_config (stage, priority, model_id, provider, notes)
        VALUES
            {values}
        ON CONFLICT (stage, priority) DO NOTHING
    """)


def downgrade() -> None:
    stage_list = ", ".join(f"'{s}'" for s in _STAGES)
    op.execute(
        f"DELETE FROM stage_model_config WHERE stage IN ({stage_list})"
    )
    # ── 2026-05-18 (Phase F: F6) ──
    # Pre-fix re-added the original 10-stage CHECK constraint. But by
    # the time anyone runs this downgrade, operators have likely added
    # rows for other stages (atlas_embed from migration 051, plus
    # whatever they configured via the admin Models panel) — those
    # rows would violate the new CHECK and the ADD CONSTRAINT would
    # fail. Defensive: drop all rows OUTSIDE the original 10 first.
    _original_10 = (
        "'spec_generation', 'analysis', 'planning', 'execution',"
        "'exploration', 'classification', 'metadata', 'routing',"
        "'validation', 'escalation'"
    )
    op.execute(
        f"DELETE FROM stage_model_config WHERE stage NOT IN ({_original_10})"
    )
    op.execute(f"""
        ALTER TABLE stage_model_config
        ADD CONSTRAINT stage_model_config_stage_valid CHECK (
            stage IN ({_original_10})
        )
    """)
