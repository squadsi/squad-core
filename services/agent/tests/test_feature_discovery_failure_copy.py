"""Honest /feature discovery-failure messaging (2026-07-17). The old copy told
EVERY failed discovery to "rephrase" — even our own auth/clone failures. This
picks the message by the ACTUAL cause so we never blame a clear idea.
"""
from v2.feature_design import _discovery_failure_copy


class _R:
    def __init__(self, error="", component_inventory=None, findings=None):
        self.error = error
        self.component_inventory = component_inventory or []
        self.findings = findings or []


def test_internal_error_is_our_fault_not_rephrase():
    en, ar = _discovery_failure_copy(_R(error="discovery failed safely: auth"))
    assert "my side" in en and "isn't a problem with your request" in en
    assert "rephrase" not in en.lower()
    assert "مش مشكلة بطلبك" in ar


def test_no_code_evidence_is_access_issue_not_rephrase():
    # no error, but discovery gathered nothing → code-access issue on our side
    en, ar = _discovery_failure_copy(_R(error="", component_inventory=[], findings=[]))
    assert "accessing your repo" in en and "Squad-side problem to fix" in en
    assert "rephrase" not in en.lower()
    assert "بالوصول لريبوك" in ar


def test_had_evidence_but_stuck_is_the_only_rephrase_case():
    # real code evidence, no error → genuinely needs a clearer request
    en, ar = _discovery_failure_copy(_R(error="", component_inventory=["x"]))
    assert "rephrasing the idea" in en or "adding a bit more detail" in en
    assert "تعيد صياغة" in ar


def test_findings_alone_count_as_evidence():
    en, _ = _discovery_failure_copy(_R(error="", findings=["f"]))
    assert "couldn't pin down" in en   # evidence path, not the access path


def test_never_raises_on_garbage():
    en, ar = _discovery_failure_copy(object())   # missing attrs
    assert en and ar   # falls back to the no-evidence (our-side) copy safely
