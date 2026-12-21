"""051_seed_missing_stages — seed the long-tail stages the resolver was
falling back to emergency-Sonnet for, plus new stages added in Phase A.

Audit on 2026-05-18 found 12+ task_type strings passed to
`_get_litellm_model()` / `get_anthropic_client()` / `quick_llm()` that
had NO row in `stage_model_config`. The resolver logs a one-shot
warning and falls back to `_EMERGENCY_MODEL = "bedrock/us.anthropic.
claude-sonnet-4-6"` — the MOST EXPENSIVE Anthropic-on-Bedrock model —
on every call to those stages.

Each new stage gets a 4-model priority chain. Two tiers:

  CHEAP tier — Haiku primary, Sonnet fallback:
    - `compaction`             (message-history compaction, mid-loop)
    - `conversation_summary`   (per-todo summary writer)
    - `preview_classify`       (✅/📝/❌ reply classifier)
    - `dialogue_classification` (inbound message classifier)

  DEFAULT tier — Sonnet primary, GLM/DeepSeek/Qwen fallback
  (matches migration 030 + 037 seed shape):
    - `clarification`          (planner-asks-a-question)
    - `analysis_synthesis`     (heavy reasoning over collected evidence)
    - `discovery`              (Atlas grounding agentic loop)
    - `bug_fix` / `refactor` / `ci_setup` / `simple_text` /
      `complex_logic` / `cross_repo` / `url_routing_change` /
      `pricing_edit` / `retrieval_query` / `unknown`
      (these are passed to `_get_litellm_model` as variants of the
      execution stage — without explicit seeds the resolver emergency-
      fallbacks them all to Sonnet 4.6, defeating the per-stage tuning
      point of the table)

  EMBEDDING tier — Titan v2 primary, v1 fallback (different invocation
  path; this row is admin-visible so operators can see/change it,
  even though `atlas/embeddings.py` uses boto3.invoke_model directly
  rather than litellm.completion):
    - `atlas_embed`

ON CONFLICT DO NOTHING preserves operator edits made between this
migration and the next.

Revision ID: 051
Revises: 050
"""
from alembic import op

revision = "051"
down_revision = "050"
branch_labels = None
depends_on = None

_SONNET_46 = "us.anthropic.claude-sonnet-4-6"
_HAIKU_45 = "us.anthropic.claude-haiku-4-5-20251001-v1:0"
_GLM_5 = "zai.glm-5"
_DEEPSEEK = "deepseek.v3.2"
_QWEN_VL_235B = "qwen.qwen3-vl-235b-a22b"
_TITAN_EMBED_V2 = "amazon.titan-embed-text-v2:0"
_TITAN_EMBED_V1 = "amazon.titan-embed-text-v1"

# Stages that benefit from Haiku-primary routing — cheap classification /
# summarization / compaction. Operators can swap to Nova in the admin
# panel (`api/admin_stage_models._NOVA_ALLOWED_STAGES` includes most of
# these) for further cost savings on these workloads.
_CHEAP_STAGES = (
    "compaction",
    "conversation_summary",
    "preview_classify",
    "dialogue_classification",
)

# Stages that need reasoning — Sonnet primary, matching the founder's
# seed shape from migrations 030 + 037.
_DEFAULT_STAGES = (
    "clarification",
    "analysis_synthesis",
    "discovery",
    "bug_fix",
    "refactor",
    "ci_setup",
    "simple_text",
    "complex_logic",
    "cross_repo",
    "url_routing_change",
    "pricing_edit",
    "retrieval_query",
    "unknown",
)


def upgrade() -> None:
    cheap_rows = []
    for stage in _CHEAP_STAGES:
        cheap_rows.extend([
            f"('{stage}', 1, '{_HAIKU_45}',    'bedrock', 'primary — Haiku 4.5 (cheap tier)')",
            f"('{stage}', 2, '{_SONNET_46}',   'bedrock', 'fallback — Sonnet 4.6')",
            f"('{stage}', 3, '{_GLM_5}',       'bedrock', 'tertiary — GLM 5')",
            f"('{stage}', 4, '{_DEEPSEEK}',    'bedrock', 'quaternary — DeepSeek V3.2')",
        ])

    default_rows = []
    for stage in _DEFAULT_STAGES:
        default_rows.extend([
            f"('{stage}', 1, '{_SONNET_46}',    'bedrock', 'primary — Sonnet 4.6 [1M]')",
            f"('{stage}', 2, '{_GLM_5}',        'bedrock', 'secondary — GLM 5')",
            f"('{stage}', 3, '{_DEEPSEEK}',     'bedrock', 'tertiary — DeepSeek V3.2')",
            f"('{stage}', 4, '{_QWEN_VL_235B}', 'bedrock', 'quaternary — Qwen3 VL 235B')",
        ])

    embed_rows = [
        f"('atlas_embed', 1, '{_TITAN_EMBED_V2}', 'bedrock', 'primary — Titan Embed v2 (1024 dim)')",
        f"('atlas_embed', 2, '{_TITAN_EMBED_V1}', 'bedrock', 'fallback — Titan Embed v1 (1536 dim)')",
    ]

    values_sql = ",\n            ".join(cheap_rows + default_rows + embed_rows)
    op.execute(f"""
        INSERT INTO stage_model_config (stage, priority, model_id, provider, notes)
        VALUES
            {values_sql}
        ON CONFLICT (stage, priority) DO NOTHING
    """)


def downgrade() -> None:
    all_stages = list(_CHEAP_STAGES) + list(_DEFAULT_STAGES) + ["atlas_embed"]
    stage_list = ", ".join(f"'{s}'" for s in all_stages)
    op.execute(
        f"DELETE FROM stage_model_config WHERE stage IN ({stage_list})"
    )
