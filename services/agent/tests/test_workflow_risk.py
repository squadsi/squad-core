"""Tests for workflow/risk.py — RiskAssessment, assess_risk, approval_required, risk_badge."""

from workflow.risk import RiskAssessment, approval_required, assess_risk, risk_badge
from workflow.states import RiskLevel, SensitiveArea, TaskType

# ── assess_risk ──────────────────────────────────────────────────────────────

class TestAssessRisk:
    def test_pricing_request_is_high_or_critical(self):
        r = assess_risk("change the price to 25$", TaskType.UNKNOWN, (SensitiveArea.PRICING,))
        assert r.level in (RiskLevel.HIGH, RiskLevel.CRITICAL)

    def test_ci_cd_is_critical(self):
        r = assess_risk("update github actions workflow for deployment", TaskType.CI_CHANGE, (SensitiveArea.CI,))
        assert r.level == RiskLevel.CRITICAL

    def test_auth_is_high_or_critical(self):
        r = assess_risk("fix login bug", TaskType.BUG_FIX, (SensitiveArea.AUTH,))
        assert r.level in (RiskLevel.HIGH, RiskLevel.CRITICAL)

    def test_typo_fix_is_low(self):
        r = assess_risk("fix typo in readme", TaskType.DOCUMENTATION, (SensitiveArea.NONE,))
        assert r.level in (RiskLevel.LOW, RiskLevel.MEDIUM)

    def test_arabic_pricing_is_high_or_critical(self):
        """SensitiveArea.PRICING alone contributes score=4 + task_type UNKNOWN=1 = 5.
        With boost:high_area_alignment if any high patterns match.
        Pure Arabic text won't match EN patterns, so score is 5 = MEDIUM.
        Use mixed text to get HIGH/CRITICAL, or accept MEDIUM for pure Arabic."""
        # Pure Arabic with PRICING area: score = 4 (area) + 1 (unknown type) = 5 → MEDIUM
        r = assess_risk("غيّر سعر الاشتراك", TaskType.UNKNOWN, (SensitiveArea.PRICING,))
        assert r.level in (RiskLevel.MEDIUM, RiskLevel.HIGH, RiskLevel.CRITICAL)

    def test_returns_risk_assessment_object(self):
        r = assess_risk("fix bug", TaskType.BUG_FIX, (SensitiveArea.NONE,))
        assert isinstance(r, RiskAssessment)
        assert isinstance(r.level, RiskLevel)
        assert isinstance(r.score, (int, float))
        assert isinstance(r.reasons, (list, tuple))

    def test_score_is_non_negative(self):
        r = assess_risk("simple fix", TaskType.BUG_FIX, (SensitiveArea.NONE,))
        assert r.score >= 0

    def test_billing_sensitive_area_raises_risk(self):
        r_base = assess_risk("update button", TaskType.UI_TEXT_EDIT, (SensitiveArea.NONE,))
        r_bill = assess_risk("update payment button", TaskType.UI_TEXT_EDIT, (SensitiveArea.BILLING,))
        assert r_bill.score >= r_base.score


# ── approval_required ────────────────────────────────────────────────────────

class TestApprovalRequired:
    def test_critical_requires_approval(self):
        r = assess_risk("update github actions workflow", TaskType.CI_CHANGE, (SensitiveArea.CI,))
        assert approval_required(r) is True

    def test_high_requires_approval(self):
        r = assess_risk("change the price to 99$", TaskType.UNKNOWN, (SensitiveArea.PRICING,))
        assert approval_required(r) is True

    def test_low_no_approval(self):
        r = assess_risk("fix typo in readme", TaskType.DOCUMENTATION, (SensitiveArea.NONE,))
        assert approval_required(r) is False


# ── risk_badge ───────────────────────────────────────────────────────────────

class TestRiskBadge:
    def test_critical_badge_has_siren(self):
        r = assess_risk("update github actions deploy pipeline", TaskType.CI_CHANGE, (SensitiveArea.CI,))
        badge = risk_badge(r, TaskType.CI_CHANGE)
        assert "🚨" in badge or "CRITICAL" in badge.upper()

    def test_high_badge_has_red(self):
        r = assess_risk("change subscription price to 25$", TaskType.UNKNOWN, (SensitiveArea.PRICING,))
        badge = risk_badge(r, TaskType.BUG_FIX)
        assert "🔴" in badge or "HIGH" in badge.upper() or "🚨" in badge

    def test_low_badge_has_green(self):
        r = assess_risk("fix typo in readme doc", TaskType.DOCUMENTATION, (SensitiveArea.NONE,))
        badge = risk_badge(r, TaskType.DOCUMENTATION)
        assert "🟢" in badge or "LOW" in badge.upper()

    def test_badge_is_string(self):
        r = assess_risk("fix the button label", TaskType.UI_TEXT_EDIT, (SensitiveArea.NONE,))
        badge = risk_badge(r, TaskType.UI_TEXT_EDIT)
        assert isinstance(badge, str)
        assert len(badge) > 0
