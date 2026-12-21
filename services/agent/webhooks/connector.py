"""
webhooks/connector.py
━━━━━━━━━━━━━━━━━━━━━
Auto-registers Squad as a webhook on external platforms.
Registers Squad automatically as a webhook on Jira / Linear / Sentry
without any manual setup from the user.
"""
import os
import secrets

import httpx

from webhooks.integrations import get_all, set_integration

try:
    from reliability.circuit_breaker import jira_circuit, linear_circuit, sentry_circuit
    from reliability.retry import retry_transient
    _reliability_available = True
except ImportError:
    # Graceful degradation if reliability deps not installed yet
    def retry_transient(func=None, **kwargs):
        return func if func is not None else (lambda f: f)
    jira_circuit = linear_circuit = sentry_circuit = lambda f: f
    _reliability_available = False

# Public server URL
def _public_url() -> str:
    return os.getenv("SQUADCODE_PUBLIC_URL", f"http://{os.getenv('SERVER_IP','54.166.23.180')}:8000")


# ══════════════════════════════════════════════════════
# JIRA
# ══════════════════════════════════════════════════════

@retry_transient
async def jira_validate(jira_url: str, email: str, token: str) -> dict:
    """Validates credentials and returns account info"""
    base = jira_url.rstrip("/")
    auth = (email, token)
    async with httpx.AsyncClient(timeout=10) as c:
        r = await c.get(f"{base}/rest/api/3/myself", auth=auth)
    if r.status_code == 200:
        data = r.json()
        return {"ok": True, "display_name": data.get("displayName",""), "account_id": data.get("accountId","")}
    return {"ok": False, "error": f"HTTP {r.status_code}: {r.text[:200]}"}


@retry_transient
async def jira_list_projects(jira_url: str, email: str, token: str) -> list:
    """Gets list of projects from Jira"""
    base = jira_url.rstrip("/")
    auth = (email, token)
    async with httpx.AsyncClient(timeout=10) as c:
        r = await c.get(f"{base}/rest/api/3/project/search?maxResults=50", auth=auth)
    if r.status_code != 200:
        return []
    return [{"key": p["key"], "name": p["name"]} for p in r.json().get("values", [])]


@retry_transient
async def jira_register_webhook(
    jira_url: str, email: str, token: str,
    jira_project_key: str, sq_project_id: str
) -> dict:
    """
    Automatically registers webhook on Jira.
    Returns {"ok": bool, "webhook_id": str, "secret": str}
    """
    base    = jira_url.rstrip("/")
    auth    = (email, token)
    secret  = secrets.token_hex(16)
    wh_url  = f"{_public_url()}/webhook/jira"

    body = {
        "name": f"Squad — {sq_project_id}",
        "url": wh_url,
        "events": ["jira:issue_created", "jira:issue_updated"],
        "jqlFilter": f'project = "{jira_project_key}" AND labels = "squadcode"',
        "excludeBody": False,
    }

    async with httpx.AsyncClient(timeout=10) as c:
        r = await c.post(f"{base}/rest/webhooks/1.0/webhook", auth=auth, json=body)

    if r.status_code in (200, 201):
        wh_id = str(r.json().get("self","").split("/")[-1] or "")
        # Save
        set_integration("jira", jira_project_key, sq_project_id, secret, {
            "jira_url":    base,
            "email":       email,
            "api_token":   token,   # legacy key
            "jira_email":  email,   # poller key
            "jira_token":  token,   # poller key
            "webhook_id":  wh_id,
        })
        return {"ok": True, "webhook_id": wh_id, "secret": secret}

    return {"ok": False, "error": f"HTTP {r.status_code}: {r.text[:300]}"}


async def jira_delete_webhook(jira_project_key: str) -> dict:
    """Deletes webhook from Jira"""
    cfg = get_all().get("jira", {}).get(jira_project_key, {})
    if not cfg:
        return {"ok": False, "error": "integration not found"}
    base     = cfg.get("jira_url", "")
    email    = cfg.get("email", "")
    token    = cfg.get("api_token", "")
    wh_id    = cfg.get("webhook_id", "")
    if not wh_id:
        return {"ok": False, "error": "no webhook_id stored"}
    auth = (email, token)
    async with httpx.AsyncClient(timeout=10) as c:
        r = await c.delete(f"{base}/rest/webhooks/1.0/webhook/{wh_id}", auth=auth)
    return {"ok": r.status_code in (200, 204)}


# ══════════════════════════════════════════════════════
# LINEAR
# ══════════════════════════════════════════════════════

@retry_transient
async def linear_validate(api_key: str) -> dict:
    """Validates Linear API key"""
    async with httpx.AsyncClient(timeout=10) as c:
        r = await c.post(
            "https://api.linear.app/graphql",
            headers={"Authorization": api_key, "Content-Type": "application/json"},
            json={"query": "{ viewer { id name email } }"},
        )
    if r.status_code == 200 and not r.json().get("errors"):
        viewer = r.json().get("data", {}).get("viewer", {})
        return {"ok": True, "name": viewer.get("name",""), "email": viewer.get("email","")}
    return {"ok": False, "error": r.text[:200]}


@retry_transient
async def linear_list_teams(api_key: str) -> list:
    """Gets list of teams"""
    async with httpx.AsyncClient(timeout=10) as c:
        r = await c.post(
            "https://api.linear.app/graphql",
            headers={"Authorization": api_key, "Content-Type": "application/json"},
            json={"query": "{ teams { nodes { id key name } } }"},
        )
    if r.status_code != 200:
        return []
    return r.json().get("data", {}).get("teams", {}).get("nodes", [])


@retry_transient
async def linear_register_webhook(api_key: str, team_id: str, team_key: str, sq_project_id: str) -> dict:
    """Automatically registers webhook on Linear"""
    secret = secrets.token_hex(16)
    wh_url = f"{_public_url()}/webhook/linear"

    mutation = """
    mutation WebhookCreate($input: WebhookCreateInput!) {
      webhookCreate(input: $input) {
        success
        webhook { id url }
      }
    }
    """
    variables = {
        "input": {
            "url": wh_url,
            "teamId": team_id,
            "resourceTypes": ["Issue"],
            "secret": secret,
            "label": "Squad",
        }
    }
    async with httpx.AsyncClient(timeout=10) as c:
        r = await c.post(
            "https://api.linear.app/graphql",
            headers={"Authorization": api_key, "Content-Type": "application/json"},
            json={"query": mutation, "variables": variables},
        )

    data = r.json()
    if r.status_code == 200 and data.get("data", {}).get("webhookCreate", {}).get("success"):
        wh_id = data["data"]["webhookCreate"]["webhook"]["id"]
        set_integration("linear", team_key, sq_project_id, secret, {
            "api_key":    api_key,
            "team_id":    team_id,
            "webhook_id": wh_id,
        })
        return {"ok": True, "webhook_id": wh_id, "secret": secret}

    errors = data.get("errors", [])
    return {"ok": False, "error": str(errors[0].get("message","Unknown")) if errors else r.text[:200]}


async def linear_delete_webhook(team_key: str) -> dict:
    cfg = get_all().get("linear", {}).get(team_key, {})
    if not cfg:
        return {"ok": False, "error": "not found"}
    api_key = cfg.get("api_key","")
    wh_id   = cfg.get("webhook_id","")
    mutation = "mutation Delete($id: String!) { webhookDelete(id: $id) { success } }"
    async with httpx.AsyncClient(timeout=10) as c:
        r = await c.post(
            "https://api.linear.app/graphql",
            headers={"Authorization": api_key, "Content-Type": "application/json"},
            json={"query": mutation, "variables": {"id": wh_id}},
        )
    return {"ok": r.status_code == 200}


# ══════════════════════════════════════════════════════
# SENTRY
# ══════════════════════════════════════════════════════

@retry_transient
async def sentry_validate(auth_token: str, org_slug: str) -> dict:
    """Validates Sentry token"""
    async with httpx.AsyncClient(timeout=10) as c:
        r = await c.get(
            f"https://sentry.io/api/0/organizations/{org_slug}/",
            headers={"Authorization": f"Bearer {auth_token}"},
        )
    if r.status_code == 200:
        return {"ok": True, "name": r.json().get("name","")}
    return {"ok": False, "error": f"HTTP {r.status_code}"}


@retry_transient
async def sentry_list_projects(auth_token: str, org_slug: str) -> list:
    """Gets list of Sentry projects"""
    async with httpx.AsyncClient(timeout=10) as c:
        r = await c.get(
            f"https://sentry.io/api/0/organizations/{org_slug}/projects/",
            headers={"Authorization": f"Bearer {auth_token}"},
        )
    if r.status_code != 200:
        return []
    return [{"slug": p["slug"], "name": p["name"]} for p in r.json()]


@retry_transient
async def sentry_register_webhook(
    auth_token: str, org_slug: str,
    sentry_project_slug: str, sq_project_id: str
) -> dict:
    """Automatically registers webhook on Sentry"""
    secret = secrets.token_hex(16)
    wh_url = f"{_public_url()}/webhook/sentry"

    async with httpx.AsyncClient(timeout=10) as c:
        r = await c.post(
            f"https://sentry.io/api/0/projects/{org_slug}/{sentry_project_slug}/hooks/",
            headers={"Authorization": f"Bearer {auth_token}", "Content-Type": "application/json"},
            json={"url": wh_url, "events": ["error"]},
        )

    if r.status_code in (200, 201):
        wh_id = r.json().get("id","")
        secret = r.json().get("secret", secret)  # Sentry returns its own secret
        set_integration("sentry", sentry_project_slug, sq_project_id, secret, {
            "auth_token":   auth_token,
            "org_slug":     org_slug,
            "webhook_id":   wh_id,
        })
        # Never echo the Sentry webhook signing secret (stored encrypted).
        return {"ok": True, "webhook_id": wh_id}

    return {"ok": False, "error": f"HTTP {r.status_code}: {r.text[:300]}"}


async def sentry_delete_webhook(project_slug: str) -> dict:
    cfg = get_all().get("sentry", {}).get(project_slug, {})
    if not cfg:
        return {"ok": False, "error": "not found"}
    token    = cfg.get("auth_token","")
    org_slug = cfg.get("org_slug","")
    wh_id    = cfg.get("webhook_id","")
    async with httpx.AsyncClient(timeout=10) as c:
        r = await c.delete(
            f"https://sentry.io/api/0/projects/{org_slug}/{project_slug}/hooks/{wh_id}/",
            headers={"Authorization": f"Bearer {token}"},
        )
    return {"ok": r.status_code in (200, 204)}
