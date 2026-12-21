"""cost — internal cost meter and cap enforcement.

This is the INTERNAL cost-tracking layer. It records what serving each spec
actually cost us in cents (LLM tokens, preview hours, build minutes) and
enforces per-spec / per-month spend caps configured on the tenant.

HARD RULE (ROADMAP_1M.md §13): nothing in this package surfaces dollar
amounts to customers. Cents live here for:
  - Auto-pause runaway specs before they exhaust budget
  - Admin margin analysis
  - Anomaly detection
  - Internal billing reconciliation

Customer-facing endpoints translate this into "hours saved" / "PRs shipped"
language. They do NOT join into `costs` directly.

Distinct from `billing/` which is the customer-side Stripe + plans layer
(subscription tiers, per-PR allowances, payment).
"""
from cost import context  # noqa: F401  exported as cost.context
from cost.litellm_hook import install as install_hook  # noqa: F401
from cost.meter import CapBlocked, cap_status, charge  # noqa: F401
from cost.pricing import price_for_model  # noqa: F401
