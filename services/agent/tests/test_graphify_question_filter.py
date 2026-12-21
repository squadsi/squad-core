"""fable R2 (empirical): the grounded reply must SURVIVE _customer_safe_question or
discovery proceeds blind. A file basename WITH an extension (.ts/.cs/.py) trips the
filter — so the builder emits file STEMS. This pipes the real builder format through
the REAL filter. Imports the v2 chain → py3.11 (CI) only; skipped on local 3.9.
"""
from __future__ import annotations

import pytest

try:
    from v2.orchestration.spec_orchestrator import _customer_safe_question as _csq
except Exception as e:  # noqa: BLE001 — py3.9 can't import the v2 chain
    pytest.skip(f"v2 chain needs py3.11 (local: {type(e).__name__})", allow_module_level=True)


def test_stem_format_grounded_question_survives_the_filter():
    # what _graphify_grounded_question emits: symbol + file STEM, no extension/slash
    ar = ("فهمت طلبك — غالبًا المقصود: CaseStudiesComponent (case-studies), "
          "ActivityType (activities). هاد المكان الصح؟ لو أيوة بكمّل، لو لأ قوللي.")
    assert _csq(ar), "Arabic stem-format grounded question must pass the filter"
    en = ("I think this maps to: GetCouponByCode (CouponService). "
          "Is that the right spot? If yes I'll proceed; if not, tell me where.")
    assert _csq(en), ".NET stem-format grounded question must pass the filter"


def test_basename_with_extension_would_be_dropped():
    # the exact bug: an extension trips _FORBIDDEN_QUESTION_PATTERNS and nukes the reply
    assert not _csq("I think this maps to: CaseStudiesComponent (case-studies.component.ts). Confirm?")
    assert not _csq("maps to: GetCouponByCode (CouponService.cs). right spot?")
