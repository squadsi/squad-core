"""contrastive_tuples — the SIEL P0 write-only substrate (self-improving loop)

Additive only. `contrastive_tuples` is the durable, queryable, export-ready
record of verify-gated escalation events: cheap Model A failed a cheap oracle,
the ladder escalated to a stronger Model B, and we captured the pair. This is
the P0 substrate of the Self-Improving Escalation Loop (SIEL_PLAN §5 P0) —
"one table of contrastive tuples; no retrieval/clustering/UI. Prove label yield
+ corroboration first."

A row is a HYPOTHESIS, not trusted gold (SIEL §1): promotion to training happens
later, off this table, behind the evidence-axis + corroboration invariants. This
migration only opens the write-only log.

Written best-effort + flag-gated from
observability/contrastive_oracle.py, mirroring the pipeline_events (068) spine:
never raises into the caller, lazy db import, ships OFF.

INV-9 (SIEL §7): every case is stamped {model_id, prompt_hash, atlas_commit}
(in `substrate`) and carries `a_model` + `expires_at` so cases can be
auto-retired on model swap / TTL — a case is labelled against a *specific* A and
must not outlive it.

Revision ID: 071
Revises: 070
"""
from alembic import op

revision = "071"
down_revision = "070"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS contrastive_tuples (
            id            BIGSERIAL PRIMARY KEY,
            ts            TIMESTAMPTZ NOT NULL DEFAULT now(),
            tenant_id     TEXT,
            spec_id       TEXT,
            session_id    TEXT,
            step          TEXT,          -- stage: spec_gen | planning | execution | finalize
            case_type     TEXT NOT NULL DEFAULT 'contrastive',  -- easy_positive | contrastive | hard
            input_digest  TEXT,          -- hash of the step input (dedup / retrieval key)
            a_model       TEXT,          -- Model A (cheap) id
            a_output      TEXT,          -- A's output (hypothesis, not trusted)
            a_fail_reason TEXT,          -- why A failed the cheap oracle
            b_model       TEXT,          -- Model B (stronger) id
            b_output      TEXT,          -- B's output
            tier_delta    INT,           -- priority jump A -> B in the model chain
            substrate     JSONB,         -- INV-9 stamp {model_id, prompt_hash, atlas_commit}
            provenance    JSONB,         -- {escalation_cause, oracle, axes, ...}
            expires_at    TIMESTAMPTZ    -- INV-9 TTL / auto-retire on model swap
        )
        """
    )
    # Per-spec forensic timeline + the retro-credit join (SIEL §2.2).
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_contrastive_tuples_spec "
        "ON contrastive_tuples (spec_id, ts)"
    )
    # Per-step yield analysis (which stages actually mint contrastive cases).
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_contrastive_tuples_step "
        "ON contrastive_tuples (step, ts)"
    )
    # Dedup / retrieval by input shape.
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_contrastive_tuples_digest "
        "ON contrastive_tuples (input_digest)"
    )
    # INV-9 expiry sweep: retire cases past TTL / on model swap.
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_contrastive_tuples_expiry "
        "ON contrastive_tuples (expires_at)"
    )


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS contrastive_tuples")
