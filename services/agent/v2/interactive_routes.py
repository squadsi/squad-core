"""v2/interactive_routes.py — which module owns an INTERACTIVE session state.

Interactive states (in SPEC_FLOW_STATES, deliberately NOT work states) route
every plain reply to one owner module with the same signature
(session, text, *, channel, chat_id, wa_send) -> str:

  feature_designing → v2.feature_design.feature_refine   (/feature)
  project_kickoff → initiatives.kickoff.kickoff_reply
  project_review → initiatives.review.review_reply
"""
from __future__ import annotations


def refine_handler(state: str):
    if state == "project_kickoff":
        from initiatives.kickoff import kickoff_reply  # noqa: PLC0415
        return kickoff_reply
    if state == "project_review":
        from initiatives.review import review_reply  # noqa: PLC0415
        return review_reply
    from v2.feature_design import feature_refine  # noqa: PLC0415
    return feature_refine
