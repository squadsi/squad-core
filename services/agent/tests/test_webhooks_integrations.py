"""
test_webhooks_integrations.py — Tests for webhooks/jira.py, linear.py, sentry.py

Coverage:
  1. Jira signature verification
  2. Jira payload parsing
  3. Linear signature verification
  4. Linear payload parsing
  5. Sentry signature verification
  6. Sentry payload parsing
  7. ADF text extraction
"""
from __future__ import annotations

import hashlib
import hmac
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))


# ─────────────────────────────────────────────
# 1. Jira Signature Verification
# ─────────────────────────────────────────────

class TestJiraSignatureVerification:
    def test_valid_signature_returns_true(self):
        from webhooks.jira import verify_jira_signature
        body = b'{"webhookEvent": "jira:issue_created"}'
        secret = "test_secret"
        signature = "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
        assert verify_jira_signature(body, signature, secret) is True

    def test_invalid_signature_returns_false(self):
        from webhooks.jira import verify_jira_signature
        body = b'{"webhookEvent": "jira:issue_created"}'
        secret = "test_secret"
        assert verify_jira_signature(body, "sha256=invalid", secret) is False

    def test_no_secret_fails_closed(self, monkeypatch):
        """2026-06-17 security: no secret configured → REJECT (fail closed).
        Was fail-open (accept everything) pre-hardening."""
        from webhooks.jira import verify_jira_signature
        monkeypatch.delenv("SQ_ALLOW_UNSIGNED_WEBHOOKS", raising=False)
        body = b'{"webhookEvent": "jira:issue_created"}'
        assert verify_jira_signature(body, "anything", "") is False

    def test_no_secret_dev_override_accepts(self, monkeypatch):
        """SQ_ALLOW_UNSIGNED_WEBHOOKS=true restores accept for local/dev."""
        from webhooks.jira import verify_jira_signature
        monkeypatch.setenv("SQ_ALLOW_UNSIGNED_WEBHOOKS", "true")
        body = b'{"webhookEvent": "jira:issue_created"}'
        assert verify_jira_signature(body, "anything", "") is True

    def test_secret_set_but_no_signature_rejects(self):
        """Secret configured but request unsigned → REJECT."""
        from webhooks.jira import verify_jira_signature
        body = b'{"webhookEvent": "jira:issue_created"}'
        assert verify_jira_signature(body, "", "secret") is False


# ─────────────────────────────────────────────
# 2. Jira Payload Parsing
# ─────────────────────────────────────────────

class TestJiraPayloadParsing:
    def test_parses_issue_created_with_squadcode_label(self):
        from webhooks.jira import parse_jira_payload
        payload = {
            "webhookEvent": "jira:issue_created",
            "baseUrl": "https://mycompany.atlassian.net",
            "issue": {
                "key": "PROJ-123",
                "fields": {
                    "summary": "Fix login bug",
                    "description": "Users can't login",
                    "project": {"name": "My Project"},
                    "labels": ["squadcode", "urgent"],
                    "issuetype": {"name": "Bug"},
                    "priority": {"name": "High"}
                }
            }
        }
        result = parse_jira_payload(payload)
        assert result is not None
        assert result["platform"] == "jira"
        assert result["project_key"] == "PROJ"
        assert "PROJ-123" in result["title"]
        assert result["message"] == "Users can't login"
        assert result["url"] == "https://mycompany.atlassian.net/browse/PROJ-123"

    def test_parses_urgent_bug_without_label(self):
        from webhooks.jira import parse_jira_payload
        payload = {
            "webhookEvent": "jira:issue_created",
            "baseUrl": "https://mycompany.atlassian.net",
            "issue": {
                "key": "BUG-456",
                "fields": {
                    "summary": "Critical production error",
                    "description": "App is down",
                    "labels": [],
                    "issuetype": {"name": "Bug"},
                    "priority": {"name": "Urgent"}
                }
            }
        }
        result = parse_jira_payload(payload)
        assert result is not None
        assert result["issue_type"] == "bug"
        assert result["priority"] == "urgent"

    def test_ignores_non_urgent_without_label(self):
        from webhooks.jira import parse_jira_payload
        payload = {
            "webhookEvent": "jira:issue_created",
            "issue": {
                "key": "TASK-789",
                "fields": {
                    "summary": "Regular task",
                    "description": "Nothing special",
                    "labels": [],
                    "issuetype": {"name": "Task"},
                    "priority": {"name": "Medium"}
                }
            }
        }
        result = parse_jira_payload(payload)
        assert result is None

    def test_ignores_unknown_event(self):
        from webhooks.jira import parse_jira_payload
        payload = {
            "webhookEvent": "jira:issue_deleted",
            "issue": {"key": "PROJ-123"}
        }
        result = parse_jira_payload(payload)
        assert result is None

    def test_handles_adf_description(self):
        from webhooks.jira import parse_jira_payload
        payload = {
            "webhookEvent": "jira:issue_created",
            "issue": {
                "key": "PROJ-123",
                "fields": {
                    "summary": "Test issue",
                    "description": {
                        "type": "doc",
                        "content": [
                            {"type": "paragraph", "content": [
                                {"type": "text", "text": "This is ADF text"}
                            ]}
                        ]
                    },
                    "labels": ["squadcode"],
                    "issuetype": {"name": "Bug"},
                    "priority": {"name": "Medium"}
                }
            }
        }
        result = parse_jira_payload(payload)
        assert result is not None
        assert "ADF text" in result["message"]


# ─────────────────────────────────────────────
# 3. ADF Text Extraction
# ─────────────────────────────────────────────

class TestAdfTextExtraction:
    def test_extracts_simple_text(self):
        from webhooks.jira import _extract_adf_text
        adf = {
            "type": "doc",
            "content": [
                {"type": "text", "text": "Hello World"}
            ]
        }
        result = _extract_adf_text(adf)
        assert "Hello World" in result

    def test_extracts_nested_paragraphs(self):
        from webhooks.jira import _extract_adf_text
        adf = {
            "type": "doc",
            "content": [
                {"type": "paragraph", "content": [
                    {"type": "text", "text": "First paragraph"}
                ]},
                {"type": "paragraph", "content": [
                    {"type": "text", "text": "Second paragraph"}
                ]}
            ]
        }
        result = _extract_adf_text(adf)
        assert "First paragraph" in result
        assert "Second paragraph" in result

    def test_handles_empty_adf(self):
        from webhooks.jira import _extract_adf_text
        adf = {"type": "doc", "content": []}
        result = _extract_adf_text(adf)
        assert result == ""

    def test_respects_depth_limit(self):
        from webhooks.jira import _extract_adf_text
        # Create deeply nested structure
        adf = {"type": "doc", "content": []}
        current = adf
        for _ in range(10):
            nested = {"type": "paragraph", "content": []}
            current["content"].append(nested)
            current = nested
        current["content"].append({"type": "text", "text": "Deep text"})

        result = _extract_adf_text(adf)
        # Should not crash, may or may not contain deep text


# ─────────────────────────────────────────────
# 4. Linear Signature Verification
# ─────────────────────────────────────────────

class TestLinearSignatureVerification:
    def test_valid_signature_returns_true(self):
        from webhooks.linear import verify_linear_signature
        body = b'{"type": "Issue", "action": "create"}'
        secret = "test_secret"
        signature = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
        assert verify_linear_signature(body, signature, secret) is True

    def test_invalid_signature_returns_false(self):
        from webhooks.linear import verify_linear_signature
        body = b'{"type": "Issue", "action": "create"}'
        secret = "test_secret"
        assert verify_linear_signature(body, "invalid", secret) is False

    def test_no_secret_fails_closed(self, monkeypatch):
        """2026-06-17 security: no secret → REJECT (fail closed)."""
        from webhooks.linear import verify_linear_signature
        monkeypatch.delenv("SQ_ALLOW_UNSIGNED_WEBHOOKS", raising=False)
        body = b'{"type": "Issue", "action": "create"}'
        assert verify_linear_signature(body, "anything", "") is False

    def test_no_secret_dev_override_accepts(self, monkeypatch):
        from webhooks.linear import verify_linear_signature
        monkeypatch.setenv("SQ_ALLOW_UNSIGNED_WEBHOOKS", "true")
        body = b'{"type": "Issue", "action": "create"}'
        assert verify_linear_signature(body, "anything", "") is True


# ─────────────────────────────────────────────
# 5. Linear Payload Parsing
# ─────────────────────────────────────────────

class TestLinearPayloadParsing:
    def test_parses_issue_with_squadcode_label(self):
        from webhooks.linear import parse_linear_payload
        payload = {
            "type": "Issue",
            "action": "create",
            "data": {
                "identifier": "ENG-123",
                "title": "Fix authentication bug",
                "description": "Users getting logged out",
                "team": {"key": "ENG", "id": "team-123"},
                "state": {"name": "Backlog"},
                "labels": [{"name": "squadcode"}],
                "priority": 3,
                "url": "https://linear.app/company/issue/ENG-123"
            }
        }
        result = parse_linear_payload(payload)
        assert result is not None
        assert result["platform"] == "linear"
        assert result["project_key"] == "ENG"
        assert "ENG-123" in result["title"]
        assert result["url"] == "https://linear.app/company/issue/ENG-123"

    def test_parses_urgent_issue_without_label(self):
        from webhooks.linear import parse_linear_payload
        payload = {
            "type": "Issue",
            "action": "create",
            "data": {
                "identifier": "ENG-456",
                "title": "Critical production bug",
                "description": "App is crashing",
                "team": {"key": "ENG"},
                "labels": [],
                "priority": 1,  # Urgent
            }
        }
        result = parse_linear_payload(payload)
        assert result is not None
        assert result["priority"] == 1

    def test_ignores_low_priority_without_label(self):
        from webhooks.linear import parse_linear_payload
        payload = {
            "type": "Issue",
            "action": "create",
            "data": {
                "identifier": "ENG-789",
                "title": "Minor improvement",
                "labels": [],
                "priority": 4,  # Low
            }
        }
        result = parse_linear_payload(payload)
        assert result is None

    def test_ignores_non_issue_type(self):
        from webhooks.linear import parse_linear_payload
        payload = {
            "type": "Comment",
            "action": "create",
            "data": {}
        }
        result = parse_linear_payload(payload)
        assert result is None

    def test_ignores_delete_action(self):
        from webhooks.linear import parse_linear_payload
        payload = {
            "type": "Issue",
            "action": "remove",
            "data": {"labels": [{"name": "squadcode"}]}
        }
        result = parse_linear_payload(payload)
        assert result is None

    def test_parses_ai_fix_label(self):
        from webhooks.linear import parse_linear_payload
        payload = {
            "type": "Issue",
            "action": "create",
            "data": {
                "identifier": "ENG-999",
                "title": "Auto-fix candidate",
                "labels": [{"name": "ai-fix"}],
                "priority": 4,
            }
        }
        result = parse_linear_payload(payload)
        assert result is not None


# ─────────────────────────────────────────────
# 6. Sentry Signature Verification
# ─────────────────────────────────────────────

class TestSentrySignatureVerification:
    def test_valid_signature_returns_true(self):
        from webhooks.sentry import verify_sentry_signature
        body = b'{"action": "triggered"}'
        secret = "test_secret"
        signature = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
        assert verify_sentry_signature(body, signature, secret) is True

    def test_valid_signature_with_prefix(self):
        from webhooks.sentry import verify_sentry_signature
        body = b'{"action": "triggered"}'
        secret = "test_secret"
        signature = "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
        assert verify_sentry_signature(body, signature, secret) is True

    def test_invalid_signature_returns_false(self):
        from webhooks.sentry import verify_sentry_signature
        body = b'{"action": "triggered"}'
        secret = "test_secret"
        assert verify_sentry_signature(body, "invalid", secret) is False

    def test_no_secret_fails_closed(self, monkeypatch):
        """2026-06-17 security: no secret → REJECT (fail closed)."""
        from webhooks.sentry import verify_sentry_signature
        monkeypatch.delenv("SQ_ALLOW_UNSIGNED_WEBHOOKS", raising=False)
        body = b'{"action": "triggered"}'
        assert verify_sentry_signature(body, "anything", "") is False

    def test_no_secret_dev_override_accepts(self, monkeypatch):
        from webhooks.sentry import verify_sentry_signature
        monkeypatch.setenv("SQ_ALLOW_UNSIGNED_WEBHOOKS", "true")
        body = b'{"action": "triggered"}'
        assert verify_sentry_signature(body, "anything", "") is True


# ─────────────────────────────────────────────
# 7. Sentry Payload Parsing — Issue Alert Format
# ─────────────────────────────────────────────

class TestSentryIssueAlertParsing:
    def test_parses_issue_alert_with_exception(self):
        from webhooks.sentry import parse_sentry_payload
        payload = {
            "action": "triggered",
            "data": {
                "event": {
                    "title": "TypeError: Cannot read property 'x' of undefined",
                    "message": "Error in user authentication",
                    "project": "backend-api",
                    "level": "error",
                    "web_url": "https://sentry.io/issues/123",
                    "exception": {
                        "values": [{
                            "type": "TypeError",
                            "value": "Cannot read property 'x' of undefined",
                            "stacktrace": {
                                "frames": [
                                    {"filename": "app.js", "lineno": 42, "function": "handleAuth"},
                                    {"filename": "utils.js", "lineno": 10, "function": "validateUser"}
                                ]
                            }
                        }]
                    }
                }
            }
        }
        result = parse_sentry_payload(payload)
        assert result is not None
        assert result["project_slug"] == "backend-api"
        assert "TypeError" in result["title"]
        assert result["level"] == "error"
        assert "handleAuth" in result["stack_trace"]
        assert "app.js:42" in result["stack_trace"]

    def test_parses_issue_alert_without_exception(self):
        from webhooks.sentry import parse_sentry_payload
        payload = {
            "data": {
                "event": {
                    "title": "Warning: Performance degradation",
                    "message": "API response time exceeded threshold",
                    "project": "web-app",
                    "level": "warning",
                    "url": "https://sentry.io/issues/456"
                }
            }
        }
        result = parse_sentry_payload(payload)
        assert result is not None
        assert result["title"] == "Warning: Performance degradation"
        assert result["level"] == "warning"


# ─────────────────────────────────────────────
# 8. Sentry Payload Parsing — Simple Error Format
# ─────────────────────────────────────────────

class TestSentrySimpleErrorParsing:
    def test_parses_simple_error_format(self):
        from webhooks.sentry import parse_sentry_payload
        payload = {
            "title": "ValueError: Invalid input",
            "project": "data-pipeline",
            "message": "Data validation failed",
            "level": "error",
            "url": "https://sentry.io/issues/789",
            "exception": {
                "values": [{
                    "type": "ValueError",
                    "value": "Invalid input",
                    "stacktrace": {
                        "frames": [
                            {"filename": "validator.py", "lineno": 55, "function": "validate"}
                        ]
                    }
                }]
            }
        }
        result = parse_sentry_payload(payload)
        assert result is not None
        assert result["project_slug"] == "data-pipeline"
        assert "ValueError" in result["stack_trace"]

    def test_handles_empty_stacktrace(self):
        from webhooks.sentry import parse_sentry_payload
        payload = {
            "title": "Error",
            "project": "my-app",
            "exception": {
                "values": [{
                    "type": "Error",
                    "value": "Something went wrong"
                }]
            }
        }
        result = parse_sentry_payload(payload)
        assert result is not None


# ─────────────────────────────────────────────
# 9. Sentry Edge Cases
# ─────────────────────────────────────────────

class TestSentryEdgeCases:
    def test_returns_none_for_unknown_format(self):
        from webhooks.sentry import parse_sentry_payload
        payload = {"some": "random", "unknown_key": "value"}
        result = parse_sentry_payload(payload)
        assert result is None

    def test_handles_empty_payload(self):
        from webhooks.sentry import parse_sentry_payload
        result = parse_sentry_payload({})
        assert result is None

    def test_handles_missing_exception_values(self):
        from webhooks.sentry import parse_sentry_payload
        payload = {
            "title": "Error",
            "project": "app",
            "exception": {}
        }
        result = parse_sentry_payload(payload)
        assert result is not None


# ─────────────────────────────────────────────
# 10. Cross-Platform Consistency
# ─────────────────────────────────────────────

class TestCrossPlatformConsistency:
    def test_jira_result_has_platform_field(self):
        from webhooks.jira import parse_jira_payload
        payload = {
            "webhookEvent": "jira:issue_created",
            "issue": {
                "key": "PROJ-1",
                "fields": {
                    "summary": "Test",
                    "labels": ["squadcode"],
                    "issuetype": {"name": "Bug"},
                    "priority": {"name": "Medium"}
                }
            }
        }
        result = parse_jira_payload(payload)
        assert result["platform"] == "jira"

    def test_linear_result_has_platform_field(self):
        from webhooks.linear import parse_linear_payload
        payload = {
            "type": "Issue",
            "action": "create",
            "data": {
                "identifier": "ENG-1",
                "title": "Test",
                "labels": [{"name": "squadcode"}],
            }
        }
        result = parse_linear_payload(payload)
        assert result["platform"] == "linear"

    def test_all_have_title_field(self):
        from webhooks.jira import parse_jira_payload
        from webhooks.linear import parse_linear_payload
        from webhooks.sentry import parse_sentry_payload

        jira_result = parse_jira_payload({
            "webhookEvent": "jira:issue_created",
            "issue": {
                "key": "P-1",
                "fields": {
                    "summary": "Jira Title",
                    "labels": ["squadcode"],
                    "issuetype": {"name": "Bug"},
                    "priority": {"name": "Medium"}
                }
            }
        })
        linear_result = parse_linear_payload({
            "type": "Issue",
            "action": "create",
            "data": {
                "identifier": "E-1",
                "title": "Linear Title",
                "labels": [{"name": "squadcode"}],
            }
        })
        sentry_result = parse_sentry_payload({
            "data": {
                "event": {
                    "title": "Sentry Title",
                    "project": "app"
                }
            }
        })

        assert "title" in jira_result
        assert "title" in linear_result
        assert "title" in sentry_result


# ─────────────────────────────────────────────
# 11. Label Detection
# ─────────────────────────────────────────────

class TestLabelDetection:
    def test_jira_case_insensitive_label(self):
        from webhooks.jira import parse_jira_payload
        payload = {
            "webhookEvent": "jira:issue_created",
            "issue": {
                "key": "P-1",
                "fields": {
                    "summary": "Test",
                    "labels": ["SQUADCODE"],  # uppercase
                    "issuetype": {"name": "Task"},
                    "priority": {"name": "Low"}
                }
            }
        }
        result = parse_jira_payload(payload)
        assert result is not None

    def test_linear_multiple_labels(self):
        from webhooks.linear import parse_linear_payload
        payload = {
            "type": "Issue",
            "action": "create",
            "data": {
                "identifier": "E-1",
                "title": "Test",
                "labels": [
                    {"name": "enhancement"},
                    {"name": "auto-fix"},
                    {"name": "needs-review"}
                ],
                "priority": 4,
            }
        }
        result = parse_linear_payload(payload)
        assert result is not None  # auto-fix label triggers
