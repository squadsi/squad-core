"""113_squad_core_defaults — squad-core first-run defaults (single tenant + BYO-key providers).

* Single-tenant mode: one default tenant row ('tenant_default') when the
  tenants table is empty. tenant_id columns stay; everything belongs to it.
* Provider presets for bring-your-own-key installs (all openai_compatible /
  anthropic_direct, keys read from the named env var):
    openai_direct      https://api.openai.com/v1        OPENAI_API_KEY
    anthropic_api      (anthropic_direct)               ANTHROPIC_API_KEY
    openrouter         https://openrouter.ai/api/v1     OPENROUTER_API_KEY
    local_openai       http://host.docker.internal:11434/v1 (Ollama; no key)
* The seeded Bedrock providers are DISABLED (AWS is optional in core); the
  operator re-enables them in Admin -> Models when they use Bedrock.
  Stage rows that still point at a disabled provider make the resolver raise
  a clear ModelNotConfigured error until a model is picked
  (python -m tools.first_run use-model ...).

Additive and idempotent.
"""
from alembic import op
from sqlalchemy import text

revision = "113"
down_revision = "112"
branch_labels = None
depends_on = None

_PROVIDERS = [
    ("openai_direct", "openai_compatible", "OpenAI", "https://api.openai.com/v1", "OPENAI_API_KEY"),
    ("anthropic_api", "anthropic_direct", "Anthropic API", None, "ANTHROPIC_API_KEY"),
    ("openrouter", "openai_compatible", "OpenRouter", "https://openrouter.ai/api/v1", "OPENROUTER_API_KEY"),
    ("local_openai", "openai_compatible", "Local OpenAI-compatible (Ollama / vLLM / LM Studio)",
     "http://host.docker.internal:11434/v1", ""),
]


def upgrade() -> None:
    bind = op.get_bind()
    n = bind.execute(text("SELECT COUNT(*) FROM tenants")).scalar() or 0
    if n == 0:
        bind.execute(text(
            "INSERT INTO tenants (id, name, plan, status) VALUES ('tenant_default', 'Default workspace', 'self_hosted', 'active') "
            "ON CONFLICT (id) DO NOTHING"))
    for pid, kind, name, base, env in _PROVIDERS:
        bind.execute(text(
            "INSERT INTO llm_providers (provider_id, kind, display_name, api_base, api_key_env, enabled, notes) "
            "VALUES (:pid, :kind, :name, :base, :env, TRUE, 'squad-core preset') "
            "ON CONFLICT (provider_id) DO NOTHING"), {"pid": pid, "kind": kind, "name": name, "base": base, "env": env})
    bind.execute(text(
        "UPDATE llm_providers SET enabled = FALSE, notes = notes || ' [squad-core: AWS optional, enable when used]' "
        "WHERE kind IN ('bedrock', 'bedrock_mantle') AND enabled = TRUE"))


def downgrade() -> None:
    bind = op.get_bind()
    bind.execute(text("DELETE FROM llm_providers WHERE notes = 'squad-core preset'"))
