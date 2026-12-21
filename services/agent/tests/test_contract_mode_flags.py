"""P0-T3: per-tenant enforce/lock mode flags (canary enabler). Pure, no DB.

Verifies the change is ADDITIVE — no tenant / no flag behaves exactly like
reading the env var — and that a per-tenant flag can flip ONE tenant to
strict (canary) while everyone else stays on the env default.
"""
from __future__ import annotations

from v2.contracts import verifier as V
