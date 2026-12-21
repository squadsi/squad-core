# GitHub Integration Best Practices

SquadCode needs access to client repositories. There are three approaches, ordered by recommendation:

---

## Approach Comparison

| Approach | Setup | Security | Maintenance | Best For |
|----------|-------|----------|-------------|----------|
| **GitHub App** | Install once | Best (installation tokens) | None | Production SaaS |
| **OAuth Flow** | Login button | Good (scoped tokens) | Token refresh | Self-service |
| **Per-Project PAT** | Manual entry | Moderate | Token rotation | Testing/MVP |

---

## 1. GitHub App (Recommended for Production)

Create a GitHub App that clients install on their organizations/repos.

### Benefits
- **No token management** - Installation tokens are auto-generated
- **Fine-grained permissions** - Only requested scopes
- **Per-repo access** - Clients choose which repos to expose
- **Audit trail** - GitHub tracks all App activity
- **No expiration** - Installation tokens refresh automatically

### Setup

1. **Create GitHub App** at https://github.com/settings/apps/new

   ```
   App name: <your app name, e.g. squad-core-acme>
   Homepage: https://squad.example.com
   Callback URL: https://squad.example.com/api/github/callback
   Webhook URL: https://squad.example.com/webhook/github
   ```

2. **Permissions needed:**
   ```
   Repository permissions:
   - Contents: Read & Write (code access)
   - Pull requests: Read & Write (create PRs)
   - Issues: Read & Write (link to issues)
   - Workflows: Read & Write (CI/CD)
   - Metadata: Read (repo info)

   Organization permissions:
   - Members: Read (team info)
   ```

3. **Environment variables:**
   ```bash
   GITHUB_APP_ID=12345
   GITHUB_APP_PRIVATE_KEY="-----BEGIN RSA PRIVATE KEY-----\n..."
   GITHUB_WEBHOOK_SECRET=your-webhook-secret
   ```

4. **Token generation (per installation):**
   ```python
   import jwt
   import time
   import requests

   def get_installation_token(installation_id: int) -> str:
       # Generate JWT
       now = int(time.time())
       payload = {
           "iat": now - 60,
           "exp": now + 600,
           "iss": GITHUB_APP_ID,
       }
       jwt_token = jwt.encode(payload, GITHUB_APP_PRIVATE_KEY, algorithm="RS256")

       # Exchange for installation token
       resp = requests.post(
           f"https://api.github.com/app/installations/{installation_id}/access_tokens",
           headers={
               "Authorization": f"Bearer {jwt_token}",
               "Accept": "application/vnd.github+json",
           }
       )
       return resp.json()["token"]
   ```

### Client Flow
1. Client clicks "Install SquadCode" button
2. Redirects to GitHub App installation page
3. Client selects repos to grant access
4. GitHub sends webhook with installation ID
5. SquadCode stores installation ID per tenant
6. Tokens are generated on-demand per request

---

## 2. OAuth Flow (Good for Self-Service)

Client logs in with GitHub, we store their access token.

### Setup

1. **Create OAuth App** at https://github.com/settings/developers

2. **Environment variables:**
   ```bash
   GITHUB_CLIENT_ID=Iv1.abc123
   GITHUB_CLIENT_SECRET=your-secret
   ```

3. **OAuth flow:**
   ```python
   # Step 1: Redirect to GitHub
   def github_auth_url(tenant_id: str) -> str:
       state = encode_state(tenant_id)
       return (
           f"https://github.com/login/oauth/authorize"
           f"?client_id={GITHUB_CLIENT_ID}"
           f"&scope=repo,read:org"
           f"&state={state}"
       )

   # Step 2: Exchange code for token
   async def github_callback(code: str, state: str):
       tenant_id = decode_state(state)
       resp = await httpx.post(
           "https://github.com/login/oauth/access_token",
           data={
               "client_id": GITHUB_CLIENT_ID,
               "client_secret": GITHUB_CLIENT_SECRET,
               "code": code,
           },
           headers={"Accept": "application/json"}
       )
       token = resp.json()["access_token"]

       # Store token for tenant
       save_integration(tenant_id, "github", {
           "type": "oauth",
           "token": encrypt(token),
           "connected_at": datetime.now().isoformat(),
       })
   ```

### Client Flow
1. Client clicks "Connect GitHub" in dashboard
2. Redirects to GitHub OAuth consent
3. Client approves access
4. Callback saves token to `integrations.json`
5. Token used for all repo operations

---

## 3. Per-Project PAT (Current Implementation)

Client provides a Personal Access Token when adding a repo.

### Current Flow
1. Client goes to Dashboard → Projects → Add Repo
2. Enters repo URL and optionally a GitHub token
3. Token stored in project config (or uses default)

### Storage
```json
// integrations.json
{
  "tenant_test001": {
    "github": {
      "type": "pat",
      "token": "ghp_xxx...",  // encrypted in production
      "connected_at": "2026-03-19T00:00:00Z",
      "status": "active"
    }
  }
}
```

### Dashboard Integration

The admin panel already supports this at `services/agent/admin/static/index.html`:

```javascript
// Modal for adding repo with optional token
<div class="form-group">
  <label>GitHub Token (optional)</label>
  <input id="repo-token" placeholder="ghp_xxx — uses default if empty">
</div>
```

---

## Token Resolution Order

When SquadCode needs a GitHub token:

```python
def get_github_token(tenant_id: str, project_id: str = None) -> str:
    """
    Token resolution priority:
    1. Project-specific token (if set)
    2. Tenant integration token
    3. GitHub App installation token
    4. Global GITHUB_TOKEN (fallback)
    """
    # 1. Check project-specific token
    if project_id:
        project = get_project(project_id)
        if project.get("github_token"):
            return decrypt(project["github_token"])

    # 2. Check tenant integration
    integrations = get_integrations(tenant_id)
    github = integrations.get("github", {})
    if github.get("token"):
        return decrypt(github["token"])

    # 3. Check GitHub App installation
    if github.get("installation_id"):
        return get_installation_token(github["installation_id"])

    # 4. Fallback to global token
    return os.getenv("GITHUB_TOKEN")
```

---

## Test Client Setup

Your first test client is created at:

```
services/agent/data/
├── tenants.json        # tenant_test001
├── users.json          # Test Admin (905551234567)
├── projects.json       # test-project
├── memberships.json    # owner role
├── integrations.json   # GitHub token placeholder
└── workspaces.json     # default workspace
```

### To Add GitHub Token for Test Client

**Option A: Via Dashboard**
1. Open http://localhost:8080/admin
2. Go to Projects → test-project → Add Repo
3. Enter token in the "GitHub Token" field

**Option B: Direct Edit**
```bash
# Edit integrations.json
{
  "tenant_test001": {
    "github": {
      "type": "pat",
      "token": "ghp_your_token_here",
      "connected_at": "2026-03-19T00:00:00Z",
      "status": "active"
    }
  }
}
```

**Option C: Via API**
```bash
curl -X POST http://localhost:8080/api/integrations/github \
  -H "X-Admin-Token: your-admin-token" \
  -H "Content-Type: application/json" \
  -d '{"tenant_id": "tenant_test001", "token": "ghp_xxx"}'
```

---

## Security Recommendations

1. **Encrypt tokens at rest** - Use Fernet or similar
2. **Minimum permissions** - Request only needed scopes
3. **Token rotation** - PATs should be rotated quarterly
4. **Audit logging** - Log all GitHub API calls
5. **Rate limiting** - Respect GitHub's 5000 req/hour limit

---

## Migration Path

Start with PAT (quick setup) → Move to GitHub App (production):

```
Phase 1 (MVP):     Per-project PAT entry
Phase 2 (Beta):    OAuth flow for self-service
Phase 3 (Launch):  GitHub App for enterprise
```

---

## Related Documentation

- [ARCHITECTURE.md](../../ARCHITECTURE.md) - Overall architecture
- [DATABASE.md](./DATABASE.md) - Integration storage schema
- [ENVIRONMENT.md](./ENVIRONMENT.md) - GitHub environment variables


## Without GitHub: the local git host

`SQ_GIT_HOST=local` + `SQ_LOCAL_GIT_ROOT=<dir>` switch every clone / push /
default-branch / pull-request call to `githost.local`: bare repositories at
`<dir>/<owner>/<repo>.git`, pull requests as JSON records
(`<repo>.git/squad/prs.json`, `refs/pull/N/head`), URLs `local://owner/repo/pull/N`.
GitHub-only steps (checks, reviews, webhooks) simply see no GitHub PR. Used by the
scripted end-to-end run (`docs/e2e-mock.md`) and for air-gapped installs where
people review branches with plain git.
