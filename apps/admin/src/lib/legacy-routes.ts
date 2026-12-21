/**
 * Old URL → current Ops page. Permanent (308) so bookmarks, Slack/Telegram/
 * email links, runbooks and PR comments that point at an older Ops keep
 * working. Every destination is a real page (tests/no-v1.test.mjs checks it)
 * and there are no chains.
 *
 *  - /v2/*   Ops v2 lived under /ops/v2 behind the ops_v2 cookie until the
 *            2026-10-26 cutover; it is now simply /ops/*.
 *  - v1      the old Ops v1 pages (/work, /triage, /performance, /models/bakeoff,
 *            /infra/database, …) were removed; each maps to its v2 page.
 *  - older   the pre-consolidation routes (/ops2/*, /specs/*, /costs-era pages).
 */
/** Hosted-only (Squad Cloud) pages that squad-core does not ship. */
export const CLOUD_ONLY = ["/tenants", "/tenants/:id", "/billing", "/billing/:path*", "/conversations", "/conversations/:path*"];

export const LEGACY_ROUTES: { source: string; destination: string }[] = [
  // Ops v2's old home under /v2.
  { source: "/v2", destination: "/" },
  { source: "/v2/enable", destination: "/" },
  { source: "/v2/attention", destination: "/attention" },
  { source: "/v2/triage", destination: "/outbox" },
  { source: "/v2/jobs", destination: "/jobs" },
  { source: "/v2/costs", destination: "/costs" },
  { source: "/v2/tenants", destination: "/" },
  { source: "/v2/tenants/:id", destination: "/" },
  { source: "/v2/projects", destination: "/projects" },
  { source: "/v2/projects/:id", destination: "/projects/:id" },
  { source: "/v2/:path*", destination: "/" },

  // Ops v1 pages → their v2 replacement.
  { source: "/work", destination: "/specs" },
  { source: "/work/:id", destination: "/specs/:id" },
  { source: "/triage", destination: "/specs?filter=stuck" },
  { source: "/triage/incidents", destination: "/incidents" },
  { source: "/performance", destination: "/quality" },
  { source: "/performance/cost", destination: "/costs" },
  { source: "/performance/projects", destination: "/projects" },
  { source: "/tenants/billing", destination: "/" },
  { source: "/models/bakeoff", destination: "/models" },
  { source: "/models/experiment", destination: "/models" },
  { source: "/infra/database", destination: "/admin" },
  { source: "/infra/audit", destination: "/admin/audit" },
  { source: "/infra/engine", destination: "/admin/engine" },

  // Pre-consolidation routes.
  { source: "/ops2", destination: "/" },
  { source: "/ops2/work", destination: "/specs" },
  { source: "/ops2/work/:id", destination: "/specs/:id" },
  { source: "/ops2/triage", destination: "/specs?filter=stuck" },
  { source: "/ops2/performance", destination: "/quality" },
  { source: "/ops2/tenants", destination: "/" },
  { source: "/ops2/tenants/:id", destination: "/" },
  { source: "/ops2/config", destination: "/models" },
  { source: "/ops2/infra", destination: "/infra" },
  { source: "/specs/detail/:id", destination: "/specs/:id" },
  { source: "/specs/live", destination: "/specs" },
  { source: "/specs/all", destination: "/specs?filter=all" },
  { source: "/specs/stuck", destination: "/specs?filter=stuck" },
  { source: "/specs/zombie", destination: "/specs?filter=zombie" },
  { source: "/specs/failed", destination: "/specs?filter=failed" },
  { source: "/sessions", destination: "/specs" },
  { source: "/stuck", destination: "/specs?filter=stuck" },
  { source: "/roi", destination: "/quality" },
  { source: "/saved", destination: "/quality" },
  { source: "/benchmark", destination: "/quality" },
  { source: "/customers", destination: "/" },
  { source: "/customers/:id", destination: "/" },
  { source: "/subscriptions", destination: "/" },
  { source: "/coupons", destination: "/" },
  { source: "/billing-reports", destination: "/" },
  { source: "/stage-models", destination: "/models" },
  { source: "/stage-presets", destination: "/models" },
  { source: "/llm-providers", destination: "/models/providers" },
  { source: "/eval", destination: "/models" },
  { source: "/experiment", destination: "/models" },
  { source: "/health", destination: "/infra" },
  { source: "/agents", destination: "/infra" },
  { source: "/infrastructure", destination: "/infra" },
  { source: "/logs", destination: "/infra/logs" },
  { source: "/db", destination: "/admin" },
  { source: "/indexing", destination: "/infra/indexing" },
  { source: "/ops", destination: "/admin/engine" },
  { source: "/audit", destination: "/admin/audit" },

  // squad-core: hosted-only pages (multi-tenant, billing, chat-platform triage)
  // are not shipped — their URLs land on Today instead of a 404.
  ...CLOUD_ONLY.map((source) => ({ source, destination: "/" })),
];
