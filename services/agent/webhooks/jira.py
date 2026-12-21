"""
webhooks/jira.py — Jira webhook handler
Jira sends POST to /webhook/jira
Header: x-hub-signature (HMAC-SHA256) — if you configured secret in Jira

We capture:
  - jira:issue_created
  - jira:issue_updated (if label "squadcode" was added)
"""
import hashlib
import hmac
import os


def verify_jira_signature(body: bytes, signature: str, secret: str) -> bool:
    if not secret:
        # Secure default: reject when no secret is configured (fail closed).
        # Set SQ_ALLOW_UNSIGNED_WEBHOOKS=true ONLY for local/dev testing.
        return os.getenv("SQ_ALLOW_UNSIGNED_WEBHOOKS", "").lower() in ("1", "true", "yes")
    if not signature:
        return False
    expected = "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature)


def parse_jira_payload(payload: dict) -> dict | None:
    """
    Converts Jira webhook to a unified format.
    """
    event = payload.get("webhookEvent", "")

    # We only care about created (or updated with label)
    if event not in ("jira:issue_created", "jira:issue_updated"):
        return None

    issue   = payload.get("issue", {})
    fields  = issue.get("fields", {})
    key     = issue.get("key", "")       # e.g.: MAST-123
    summary = fields.get("summary", "")
    desc    = fields.get("description", "") or ""

    # Clean Atlassian Document Format (ADF) — try to extract text
    if isinstance(desc, dict):
        desc = _extract_adf_text(desc)

    proj_key = key.split("-")[0] if "-" in key else ""
    proj_info = fields.get("project", {})
    proj_name = proj_info.get("name", proj_key)

    labels      = fields.get("labels", [])
    issue_type  = fields.get("issuetype", {}).get("name", "").lower()
    priority    = fields.get("priority", {}).get("name", "Medium").lower()

    # We act if:
    # 1. label "squadcode" exists
    # 2. or issue type = "bug" with priority urgent/highest
    has_squad = "squadcode" in [l.lower() for l in labels]
    is_urgent_bug = (issue_type == "bug" and priority in ("urgent", "highest", "blocker"))

    if not has_squad and not is_urgent_bug:
        return None

    # URL
    base_url = payload.get("baseUrl") or fields.get("self", "").split("/rest/")[0]
    issue_url = f"{base_url}/browse/{key}" if base_url else ""

    return {
        "platform":    "jira",
        "project_key": proj_key,
        "title":       f"[Jira {key}] {summary}",
        "message":     desc[:500] if desc else "",
        "stack_trace": "",
        "url":         issue_url,
        "issue_type":  issue_type,
        "priority":    priority,
        "labels":      labels,
    }


def _extract_adf_text(adf: dict, depth: int = 0) -> str:
    """Extracts raw text from Atlassian Document Format"""
    if depth > 5:
        return ""
    text = ""
    content = adf.get("content", [])
    for node in content:
        node_type = node.get("type", "")
        if node_type == "text":
            text += node.get("text", "")
        elif node_type in ("paragraph", "heading", "bulletList", "orderedList", "listItem", "blockquote"):
            text += _extract_adf_text(node, depth + 1) + "\n"
        elif node_type == "codeBlock":
            text += _extract_adf_text(node, depth + 1)
    return text.strip()
