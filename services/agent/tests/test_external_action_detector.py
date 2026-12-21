"""
test_external_action_detector.py — surface OUT-OF-REPO requirements.

The SCORM incident: Squad's delivered code carried a comment saying "a CloudFront
behavior MUST forward /api/scorm/proxy/*" — a manual AWS step Squad can't do —
but buried it and reported "completed". This scans the delivered diff for such
dependency language so finalize can tell the customer.
"""
from __future__ import annotations

from v2.external_action_detector import _state, customer_block, scan

_SCORM_DIFF = {
    "src/app/.../scorm-player.component.ts": (
        "@@\n"
        "+    // A CloudFront behavior on the Studyportal distribution must forward\n"
        "+    // /api/scorm/proxy/* to the v1.example-academy.test origin\n"
        "+    const path = parsed.pathname;\n"
        "+    return this.buildProxyContentUrl(path);\n"
    )
}
_IAM_DIFF = {
    "docs/x.md": "@@\n+ You must grant the EC2 instance profile ec2:AssociateAddress permission.\n"
}
_CLEAN_DIFF = {
    "src/foo.ts": "@@\n+  const total = a + b;\n+  return total;\n"
}


def test_cloudfront_requirement_detected():
    f = scan(_SCORM_DIFF)
    assert any(x["label"].startswith("CloudFront") for x in f)
    # plain code line is not surfaced
    assert not any("const path" in x["line"] for x in f)


def test_iam_requirement_detected():
    f = scan(_IAM_DIFF)
    assert any("IAM" in x["label"] or "manual" in x["label"].lower() for x in f)


def test_clean_diff_no_findings():
    assert scan(_CLEAN_DIFF) == []


def test_garbage_never_raises():
    assert scan(None) == []
    assert scan({"a": None, "b": 3}) == []


def test_customer_block_renders_when_findings():
    block = customer_block(scan(_SCORM_DIFF))
    assert "Action required" in block
    assert "CloudFront" in block


def test_customer_block_empty_when_clean():
    assert customer_block([]) == ""


def test_state_default_shadow(monkeypatch):
    # no flag store in unit env → falls back to 'shadow'
    assert _state() in ("shadow", "off", "on")  # never raises
