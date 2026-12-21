"""
webhooks/linear.py — Linear webhook handler
Linear sends POST to /webhook/linear
Header: linear-signature (HMAC-SHA256)

We capture:
  - Issue created (type=Issue, action=create)
  - Issue assigned to Squad (later)
  - Issue with label "squadcode" or "ai-fix"
"""
import hashlib
import hmac
import os


def verify_linear_signature(body: bytes, signature: str, secret: str) -> bool:
    if not secret:
        # Secure default: reject when no secret is configured (fail closed).
        # Set SQ_ALLOW_UNSIGNED_WEBHOOKS=true ONLY for local/dev testing.
        return os.getenv("SQ_ALLOW_UNSIGNED_WEBHOOKS", "").lower() in ("1", "true", "yes")
    if not signature:
        return False
    expected = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature)


def parse_linear_payload(payload: dict) -> dict | None:
    """
    Converts Linear webhook to a unified format.
    Returns None if there's nothing to do.
    """
    action  = payload.get("action", "")       # create / update / remove
    ev_type = payload.get("type", "")         # Issue / Comment / etc.
    data    = payload.get("data", {})

    # We only care about issue created (or updated to In Progress)
    if ev_type != "Issue":
        return None
    if action not in ("create", "update"):
        return None

    state      = data.get("state", {}).get("name", "").lower()
    labels     = [l.get("name", "").lower() for l in data.get("labels", [])]
    team_key   = data.get("team", {}).get("key", "")
    team_id    = data.get("team", {}).get("id", "")
    title      = data.get("title", "")
    desc       = data.get("description", "")
    issue_id   = data.get("identifier", data.get("id", ""))
    issue_url  = data.get("url", "")
    priority   = data.get("priority", 0)  # 1=urgent, 2=high, 3=medium, 4=low

    # Filter: we only act if
    # 1. label "squadcode" or "ai-fix" exists
    # 2. or priority urgent/high on creation
    has_squad_label = any(l in ("squadcode", "ai-fix", "auto-fix") for l in labels)
    is_urgent = action == "create" and priority <= 2

    if not has_squad_label and not is_urgent:
        return None

    # Build full description
    full_desc = f"#{issue_id}: {title}"
    if desc:
        full_desc += f"\n\n{desc[:1000]}"

    return {
        "platform":   "linear",
        "project_key": team_key or team_id,
        "title":      f"[Linear #{issue_id}] {title}",
        "message":    desc[:500] if desc else "",
        "stack_trace": "",
        "url":        issue_url,
        "priority":   priority,
        "labels":     labels,
        "action":     action,
    }
