"""Ops real_dollars must be priced per (group, model) — not sample_model.

2026-07-13 founder report: "numbers and costs still not reflected correctly
on ops". Root cause: /api/admin/cost/overview computed `real_dollars` for
by_stage / top_specs / top_customers (and /customer/{id} per-spec rows) with
`(ARRAY_AGG(model))[1] AS sample_model` — ALL tokens in a mixed group were
priced at ONE arbitrary member model's rate. Live symptoms that day:

  * stage `analysis`  → $19.43 "real" vs $6.88 metered (deepseek tokens
    priced as Sonnet 5)
  * stage `planning`  → $1.95 "real" vs $11.23 metered (Sonnet tokens
    priced as deepseek)
  * top customer      → $0.67 "real" for $32 of traffic (priced as
    titan-embed)

The fix: `_real_dollars_by()` groups by (keys, model), prices each slice
with its own model via cost_dollars, then sums per group — the same
per-model fold the totals block already used (which is why totals and
by_model were correct while every mixed grouping was wrong).
"""
from __future__ import annotations

import inspect

from cost.pricing import cost_dollars


def _src():
    from api import admin_costs
    return inspect.getsource(admin_costs)


def test_sample_model_pricing_is_gone():
    # The bug pattern: pricing a group off one aggregated member model.
    # It must not exist anywhere in admin_costs any more.
    src = _src()
    assert "AS sample_model" not in src
    assert 'r.get("sample_model")' not in src


def test_mixed_group_diverges_under_sample_model_pricing():
    # Demonstrate WHY sample_model was wrong: the same mixed traffic priced
    # per-model vs all-as-one-model differs by an order of magnitude.
    # 20M deepseek input tokens + 2M sonnet input tokens in one "stage"
    # (2M since migration 112 moved deepseek-v4-pro off its promo price):
    per_model = (
        cost_dollars("openai/deepseek-v4-pro", 20_000_000, 0, 0, 0)
        + cost_dollars("bedrock/us.anthropic.claude-sonnet-5", 2_000_000, 0, 0, 0)
    )
    all_as_sonnet = cost_dollars(
        "bedrock/us.anthropic.claude-sonnet-5", 22_000_000, 0, 0, 0
    )
    all_as_deepseek = cost_dollars(
        "openai/deepseek-v4-pro", 22_000_000, 0, 0, 0
    )
    # sample_model pricing lands wherever ARRAY_AGG happened to point —
    # either far above or far below the true per-model number.
    assert all_as_sonnet > per_model * 2
    assert all_as_deepseek < per_model * 0.9


def test_pricing_upsert_conflict_target_matches_053_pk():
    # Migration 053 widened model_pricing's PK to (model_id, provider).
    # ON CONFLICT (model_id) errors at plan time against that PK, so the
    # ops pricing editor 500'd on every save. The conflict target must
    # name the full composite key.
    from api import admin_costs
    src = inspect.getsource(admin_costs.upsert_pricing)
    assert "ON CONFLICT (model_id, provider)" in src
