from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Iterable

from workflow.states import RiskLevel, SensitiveArea, TaskType


@dataclass(frozen=True)
class RiskAssessment:
    level: RiskLevel
    score: int
    matched_high_patterns: tuple[str, ...] = field(default_factory=tuple)
    matched_critical_patterns: tuple[str, ...] = field(default_factory=tuple)
    reasons: tuple[str, ...] = field(default_factory=tuple)


_HIGH_PATTERNS: list[tuple[re.Pattern[str], int, str]] = [
    # Pricing / plans / subscriptions (EN)
    (re.compile(r"\bpric(?:e|ing|ed)\b", re.IGNORECASE), 3, "pricing_keyword"),
    (re.compile(r"\bsubscri\w+\b", re.IGNORECASE), 3, "subscription_keyword"),
    (re.compile(r"\bmonthly\b", re.IGNORECASE), 2, "billing_cycle_keyword"),
    (re.compile(r"\bannual\b", re.IGNORECASE), 2, "billing_cycle_keyword"),
    (re.compile(r"\byearly\b", re.IGNORECASE), 2, "billing_cycle_keyword"),
    (re.compile(r"\bdiscount\b", re.IGNORECASE), 3, "discount_keyword"),
    (re.compile(r"\bplan\b", re.IGNORECASE), 2, "plan_keyword"),
    (re.compile(r"\bquota\b", re.IGNORECASE), 2, "quota_keyword"),
    (re.compile(r"\binvoice\b", re.IGNORECASE), 3, "invoice_keyword"),
    (re.compile(r"\bcheckout\b", re.IGNORECASE), 3, "checkout_keyword"),
    (re.compile(r"\brenew\w*\b", re.IGNORECASE), 2, "renewal_keyword"),
    (re.compile(r"\bcharg\w*\b", re.IGNORECASE), 3, "charging_keyword"),
    # Currency patterns
    (re.compile(r"\$\s*\d|\d\s*\$", re.IGNORECASE), 2, "usd_amount"),
    (re.compile(r"€\s*\d|\d\s*€", re.IGNORECASE), 2, "eur_amount"),
    (re.compile(r"£\s*\d|\d\s*£", re.IGNORECASE), 2, "gbp_amount"),
    (re.compile(r"₺\s*\d|\d\s*₺", re.IGNORECASE), 2, "try_amount"),
    (re.compile(r"\b(?:usd|eur|gbp|try|sar|aed)\b", re.IGNORECASE), 2, "currency_code"),
    # Auth / permissions
    (re.compile(r"\bauth\w*\b", re.IGNORECASE), 3, "auth_keyword"),
    (re.compile(r"\blogin\b", re.IGNORECASE), 3, "login_keyword"),
    (re.compile(r"\bpassword\b", re.IGNORECASE), 3, "password_keyword"),
    (re.compile(r"\bpermission\w*\b", re.IGNORECASE), 3, "permission_keyword"),
    (re.compile(r"\brole\b", re.IGNORECASE), 2, "role_keyword"),
    (re.compile(r"\btoken\b", re.IGNORECASE), 3, "token_keyword"),
    (re.compile(r"\bjwt\b", re.IGNORECASE), 3, "jwt_keyword"),
    (re.compile(r"\boauth\b", re.IGNORECASE), 3, "oauth_keyword"),
    (re.compile(r"\bsso\b", re.IGNORECASE), 3, "sso_keyword"),
    (re.compile(r"\bsession\b", re.IGNORECASE), 2, "session_keyword"),
    # API surface (lighter weight)
    (re.compile(r"\bendpoint\b", re.IGNORECASE), 1, "endpoint_keyword"),
    (re.compile(r"\bapi\b", re.IGNORECASE), 1, "api_keyword"),
    (re.compile(r"\broute\b", re.IGNORECASE), 1, "route_keyword"),
    (re.compile(r"\bwebhook\b", re.IGNORECASE), 2, "webhook_keyword"),
]

_CRITICAL_PATTERNS: list[tuple[re.Pattern[str], int, str]] = [
    (re.compile(r"\bci\b", re.IGNORECASE), 3, "ci_keyword"),
    (re.compile(r"\bcd\b", re.IGNORECASE), 3, "cd_keyword"),
    (re.compile(r"\bworkflow\b", re.IGNORECASE), 3, "workflow_keyword"),
    (re.compile(r"\bdeploy\w*\b", re.IGNORECASE), 4, "deploy_keyword"),
    (re.compile(r"\bproduction\b", re.IGNORECASE), 3, "production_keyword"),
    (re.compile(r"\bsecret\w*\b", re.IGNORECASE), 4, "secret_keyword"),
    (re.compile(r"\b\.env\b", re.IGNORECASE), 4, "env_file_keyword"),
    (re.compile(r"\bencrypt\w*\b", re.IGNORECASE), 4, "encryption_keyword"),
    (re.compile(r"\bssl\b", re.IGNORECASE), 3, "ssl_keyword"),
    (re.compile(r"\btls\b", re.IGNORECASE), 3, "tls_keyword"),
    (re.compile(r"\bcertificate\b", re.IGNORECASE), 3, "certificate_keyword"),
    (re.compile(r"\bbilling\b", re.IGNORECASE), 4, "billing_keyword"),
    (re.compile(r"\bpayment\b", re.IGNORECASE), 4, "payment_keyword"),
    (re.compile(r"\brefund\w*\b", re.IGNORECASE), 4, "refund_keyword"),
    (re.compile(r"\bdelete\s+(?:user|users|account|accounts|data|record|records|file|files|repo|repos|repository|repositories)\b", re.IGNORECASE), 5, "destructive_delete_phrase"),
    (re.compile(r"\bdrop\s+(?:table|database|db|schema|column|columns)\b", re.IGNORECASE), 5, "destructive_drop_phrase"),
    (re.compile(r"\bwipe\s+(?:data|database|db|workspace|project|repo|repository)\b", re.IGNORECASE), 5, "destructive_wipe_phrase"),
]

_EXECUTION_VERB_PATTERNS: list[tuple[re.Pattern[str], int, str]] = [
    (re.compile(r"\bfix\b", re.IGNORECASE), 1, "execution_fix"),
    (re.compile(r"\bchange\b", re.IGNORECASE), 1, "execution_change"),
    (re.compile(r"\bupdate\b", re.IGNORECASE), 1, "execution_update"),
    (re.compile(r"\bremove\b", re.IGNORECASE), 2, "execution_remove"),
    (re.compile(r"\bdelete\b", re.IGNORECASE), 2, "execution_delete"),
    (re.compile(r"\bmodify\b", re.IGNORECASE), 1, "execution_modify"),
    (re.compile(r"\brename\b", re.IGNORECASE), 1, "execution_rename"),
]

_TASK_TYPE_SCORES: dict[TaskType, int] = {
    TaskType.UI_TEXT_EDIT: 0,
    TaskType.STYLE_CHANGE: 0,
    TaskType.DOCUMENTATION: 0,
    TaskType.BUG_FIX: 1,
    TaskType.I18N_UPDATE: 1,
    TaskType.FEATURE_REQUEST: 2,
    TaskType.REFACTOR: 2,
    TaskType.ANALYSIS_ONLY: 0,
    TaskType.CONFIG_CHANGE: 4,
    TaskType.CI_CHANGE: 6,
    TaskType.UNSUPPORTED: 0,
    TaskType.UNKNOWN: 1,
}

_SENSITIVE_AREA_SCORES: dict[SensitiveArea, int] = {
    SensitiveArea.NONE: 0,
    SensitiveArea.PRICING: 4,
    SensitiveArea.AUTH: 4,
    SensitiveArea.BILLING: 5,
    SensitiveArea.PERMISSIONS: 4,
    SensitiveArea.CONFIG: 4,
    SensitiveArea.CI: 6,
    SensitiveArea.SHARED_COMPONENT: 3,
    SensitiveArea.DEPLOYMENT: 6,
    SensitiveArea.SECURITY: 6,
}


def _normalize_text(text: str | None) -> str:
    if not text:
        return ""
    return " ".join(text.strip().split())


def _collect_matches(
    text: str,
    patterns: list[tuple[re.Pattern[str], int, str]],
) -> tuple[int, list[str], list[str]]:
    score = 0
    labels: list[str] = []
    reasons: list[str] = []
    for pattern, weight, label in patterns:
        if pattern.search(text):
            score += weight
            labels.append(label)
            reasons.append(f"matched:{label}")
    return score, labels, reasons


def _dedupe_preserve_order(values: Iterable[str]) -> tuple[str, ...]:
    seen: set[str] = set()
    result: list[str] = []
    for value in values:
        if value not in seen:
            seen.add(value)
            result.append(value)
    return tuple(result)


def _risk_from_score(score: int) -> RiskLevel:
    if score >= 10:
        return RiskLevel.CRITICAL
    if score >= 6:
        return RiskLevel.HIGH
    if score >= 2:
        return RiskLevel.MEDIUM
    return RiskLevel.LOW


def assess_risk(
    request_text: str,
    task_type: TaskType,
    sensitive_areas: Iterable[SensitiveArea] | None = None,
) -> RiskAssessment:
    text = _normalize_text(request_text)
    areas = tuple(sensitive_areas or (SensitiveArea.NONE,))

    score = 0
    reasons: list[str] = []
    matched_high_patterns: list[str] = []
    matched_critical_patterns: list[str] = []

    # 1) Task type baseline
    task_type_score = _TASK_TYPE_SCORES.get(task_type, 1)
    score += task_type_score
    reasons.append(f"task_type:{task_type.value}:{task_type_score}")

    # 2) Sensitive areas
    for area in areas:
        area_score = _SENSITIVE_AREA_SCORES.get(area, 0)
        score += area_score
        reasons.append(f"sensitive_area:{area.value}:{area_score}")

    # 3) Request text patterns
    high_score, high_labels, high_reasons = _collect_matches(text, _HIGH_PATTERNS)
    critical_score, critical_labels, critical_reasons = _collect_matches(text, _CRITICAL_PATTERNS)
    verb_score, _, verb_reasons = _collect_matches(text, _EXECUTION_VERB_PATTERNS)

    score += high_score + critical_score + verb_score
    matched_high_patterns.extend(high_labels)
    matched_critical_patterns.extend(critical_labels)
    reasons.extend(high_reasons + critical_reasons + verb_reasons)

    # 4) Multi-signal boosts
    if len(high_labels) >= 2:
        score += 1
        reasons.append("boost:multiple_high_signals")
    if len(critical_labels) >= 1 and len(high_labels) >= 1:
        score += 2
        reasons.append("boost:critical_plus_high")
    if len([a for a in areas if a != SensitiveArea.NONE]) >= 2:
        score += 2
        reasons.append("boost:multiple_sensitive_areas")
    if task_type in {TaskType.CONFIG_CHANGE, TaskType.CI_CHANGE} and critical_labels:
        score += 2
        reasons.append("boost:critical_task_type_alignment")
    if any(a in {SensitiveArea.CI, SensitiveArea.DEPLOYMENT, SensitiveArea.SECURITY} for a in areas) and critical_labels:
        score += 2
        reasons.append("boost:critical_area_alignment")
    if any(a in {SensitiveArea.PRICING, SensitiveArea.BILLING, SensitiveArea.AUTH, SensitiveArea.PERMISSIONS} for a in areas) and high_labels:
        score += 1
        reasons.append("boost:high_area_alignment")

    # 5) Safety floors
    if any(a in {SensitiveArea.CI, SensitiveArea.DEPLOYMENT, SensitiveArea.SECURITY} for a in areas):
        score = max(score, 6)
        reasons.append("floor:critical_sensitive_area")
    if any(a == SensitiveArea.BILLING for a in areas) and critical_labels:
        score = max(score, 10)
        reasons.append("floor:billing_with_critical_signal")

    level = _risk_from_score(score)

    return RiskAssessment(
        level=level,
        score=score,
        matched_high_patterns=_dedupe_preserve_order(matched_high_patterns),
        matched_critical_patterns=_dedupe_preserve_order(matched_critical_patterns),
        reasons=_dedupe_preserve_order(reasons),
    )


# ── Convenience helpers (used by machine.py / intake.py) ─────────────

def approval_required(assessment: RiskAssessment) -> bool:
    return assessment.level in (RiskLevel.HIGH, RiskLevel.CRITICAL)


def inferred_values_allowed(assessment: RiskAssessment) -> bool:
    return assessment.level not in (RiskLevel.HIGH, RiskLevel.CRITICAL)


def verification_level(assessment: RiskAssessment) -> str:
    return {
        RiskLevel.LOW:      "light",
        RiskLevel.MEDIUM:   "standard",
        RiskLevel.HIGH:     "strict",
        RiskLevel.CRITICAL: "blocking",
    }[assessment.level]


def risk_badge(assessment: RiskAssessment, task_type: TaskType) -> str:
    icons = {
        RiskLevel.LOW:      "🟢",
        RiskLevel.MEDIUM:   "🟡",
        RiskLevel.HIGH:     "🔴",
        RiskLevel.CRITICAL: "🚨",
    }
    return f"{icons[assessment.level]} *{assessment.level.value.upper()}* — {task_type.value} (score: {assessment.score})"
