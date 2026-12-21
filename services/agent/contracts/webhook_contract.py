"""
contracts/webhook_contract.py — v2 → HTTP webhook return contract.

Pure and dependency-free (no imports from main.py, observability, or the FastAPI
/ http stack) so the contract can be unit-tested without those, AND so the API
edge can use it without pulling Core into its process. Moved here from
v2/orchestration/webhook_contract.py (which now re-exports for back-compat).

Three-way contract from SessionOrchestrator.handle_message:
    None              v2 did NOT handle this message. Caller MUST
                      fall through to the legacy V1 path.
    {"reply": None}   v2 handled it, no user-visible reply (e.g.
                      orchestrator already sent via wa_send, or a
                      stale decision was dropped by the M2 guard).
                      Don't send anything, don't fall through.
    {"reply": "..."}  Send this text to the user.

Collapsing "" to None here would silently re-trigger legacy V1 on
every "already handled" path — including every M2 stale-drop — so the
three-way distinction must stay explicit.
"""


def v2_result_to_reply(v2_result: str | None) -> dict | None:
    """Convert a v2 orchestrator return to an HTTP webhook reply.

    See module docstring for the full three-way contract.
    """
    if v2_result is None:
        return None
    return {"reply": v2_result if v2_result else None}
