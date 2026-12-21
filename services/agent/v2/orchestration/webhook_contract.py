"""
v2/orchestration/webhook_contract.py — back-compat shim.

The contract moved to the neutral, dependency-free `contracts.webhook_contract`
so the API edge can use it without importing Core (see
scripts/check_api_core_boundary.py). This module re-exports it so existing
`from v2.orchestration.webhook_contract import v2_result_to_reply` callers keep
working. New code should import from `contracts.webhook_contract` directly.
"""

from contracts.webhook_contract import v2_result_to_reply

__all__ = ["v2_result_to_reply"]
