"""Pin for the 2026-09-11 "planner asked for info the customer already gave".

spec_ad2f27bd: the customer's request literally contained the failing URL
(`/api/certificates/26228/downloadRequest`, 404) and the repo already has a
`CuzCourseCertificateService`. The planner still emitted ASK_USER: "what is the
full URL the button calls?" — asking for what was in front of it, instead of
grounding + BUILDING the missing endpoint.

The planner's ASK_USER instruction now explicitly forbids asking for info the
request already provides, and requires grounding in the codebase before
declaring a route/feature doesn't exist.

File-level pin (unified.py needs a live provider + 3.10 unions to import).
"""
from __future__ import annotations

import os

_SRC = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "v2", "agents", "unified.py",
)


def _src() -> str:
    with open(_SRC, encoding="utf-8") as fh:
        return fh.read()


def test_ask_user_instruction_forbids_asking_for_given_info():
    src = _src()
    assert "NEVER ask them for information they already provided" in src, (
        "the ASK_USER instruction must forbid asking for info the request "
        "already contains (URL/path/id/example)."
    )


def test_ask_user_instruction_requires_grounding_before_not_exist():
    src = _src()
    assert "Before deciding a route/endpoint/feature 'doesn't exist', GROUND" in src, (
        "the ASK_USER instruction must require grounding in the codebase before "
        "declaring a route/feature missing (build from the existing service)."
    )
