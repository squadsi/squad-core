# Admin guide (Ops UI at /ops)

The Admin UI is a Next.js app (`apps/admin`) served by the `admin` compose
service at `http://localhost:3002/ops`. Sign in with the admin token
(`ADMIN_WEB_TOKEN` in `.env`) or SSO; the browser keeps an HttpOnly cookie,
never the token. Every page reads the same API the CLI uses.

## Start

- **Setup** — the first-run checklist, wired to the real API:
  1. database + admin access (`GET /api/setup/status`);
  2. model providers with a **Test** button per provider (`POST /api/admin/llm-providers/{id}/test`);
  3. **presets** — the model per tier, providers it needs, key variables missing
     on the server, **Apply** (`POST /api/setup/presets/{name}/apply`);
  4. first operator (`POST /api/setup/operator`);
  5. GitHub App status (or `SQ_GIT_HOST=local` for offline use).
- **Chat & Outbox** — your conversation with Squad over the built-in web
  channel: send a request (optionally scoped to repos), answer plan cards with
  buttons (`POST /api/chat/click`) or plain replies (✅ / 📝 / ❌). The right pane
  is the raw outbox (`GET /api/channels/outbox`) — what every channel adapter
  delivers, cards flagged.

## Operate

- **Today** — what needs you now, last requests, system health.
- **Attention** — failed jobs, stuck specs, provider errors, each with one action.
- **Jobs & Queue** — background jobs, dead jobs re-queue.
- **Incidents** — log-derived incidents.

## Work

- **Projects** — repos grouped as a project (+ allowed tools, approvals).
- **Specs** — every request: state, plan, PRs, costs; open one for the timeline.
- **Costs** — spend per stage / model / project (your provider bills; no Squad billing).

## Quality / Platform

- **Approvals**, **Quality**, **Models** (providers, models per stage,
  presets), **Flags** (DB runtime flags: off / shadow / on), **Deploys**,
  **Infra & Logs** (logs, indexing), **Admin** (engine, audit log).

## Not in squad-core

Multi-tenant pages (tenants, billing, subscriptions) and chat-platform triage
(WhatsApp / Telegram / Slack conversations) belong to the hosted product and
are not shipped; their old URLs land on Today (`apps/admin/src/lib/legacy-routes.ts`,
`CLOUD_ONLY`).

## Building the UI yourself

```bash
cd apps/admin && npm ci && BASE_PATH=/ops npm run build && npm test
API_URL=http://127.0.0.1:8000 BASE_PATH=/ops npx next start -p 3002
```
