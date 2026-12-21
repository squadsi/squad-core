import { test } from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { LEGACY_ROUTES } from "../src/lib/legacy-routes.ts";

// CI guard for the Ops v1 removal (owner, 2026-10-26: "NOTHING from v1 at all").
// Ops has ONE shell: src/app/layout.tsx (html/body) + src/app/(ops)/layout.tsx
// (the Ops shell) for every page except /login. These checks keep it that way.
const here = path.dirname(fileURLToPath(import.meta.url));
const admin = path.resolve(here, "..");
const src = path.join(admin, "src");
const app = path.join(src, "app");

const walk = (d, out = []) => {
  for (const f of fs.readdirSync(d, { withFileTypes: true })) {
    const p = path.join(d, f.name);
    if (f.isDirectory()) walk(p, out); else out.push(p);
  }
  return out;
};
const files = walk(src).filter((f) => /\.(tsx?|css|mjs)$/.test(f));
const read = (f) => fs.readFileSync(f, "utf8");

// Route patterns from the app tree: "(ops)/specs/[id]/page.tsx" -> /^\/specs\/[^/]+$/.
const esc = (s) => s.replace(/[.*+?^$(){}|[\]\\]/g, "\\$&");
const pages = walk(app).filter((f) => f.endsWith("page.tsx")).map((f) => path.relative(app, path.dirname(f)).split(path.sep).filter((s) => s && !/^\(.*\)$/.test(s)));
const routes = pages.map((segs) => ({ segs, re: new RegExp("^/" + segs.map((s) => (/^\[.*\]$/.test(s) ? "[^/]+" : esc(s))).join("/") + "$") }));
const exists = (href) => {
  const p = href.split(/[?#]/)[0].replace(/\/$/, "") || "/";
  return routes.some((r) => (p === "/" ? r.segs.length === 0 : r.re.test(p)));
};

// A literal (non-dynamic) page at exactly this path — a redirect there would hide it.
const existsStatic = (href) => pages.some((segs) => "/" + segs.join("/") === href && !segs.some((x) => x.startsWith("[")));

const REMOVED = ["/work", "/triage", "/performance", "/tenants/billing", "/infra/database", "/infra/engine", "/infra/audit",
  "/models/bakeoff", "/models/experiment", "/v2", "/ops2"];
const isRemoved = (h) => REMOVED.some((r) => h === r || h.startsWith(r + "/") || h.startsWith(r + "?"));

test("one root layout; every page except /login renders inside the Ops shell", () => {
  assert.ok(fs.existsSync(path.join(app, "layout.tsx")));
  for (const gone of ["(classic)", "(standalone)", "v2"]) assert.equal(fs.existsSync(path.join(app, gone)), false, gone);
  assert.match(read(path.join(app, "(ops)/layout.tsx")), /<Shell>/);
  for (const f of walk(app).filter((x) => x.endsWith("page.tsx"))) {
    const rel = path.relative(app, f);
    if (rel === path.join("login", "page.tsx")) continue;
    assert.ok(rel.startsWith("(ops)" + path.sep), rel + " is outside the (ops) shell group");
  }
  const layouts = walk(app).filter((x) => x.endsWith("layout.tsx")).map((x) => path.relative(app, x));
  assert.deepEqual(layouts.sort(), [path.join("(ops)", "layout.tsx"), "layout.tsx"].sort());
});

test("no v1 shell code, components, styles or dependencies", () => {
  assert.equal(fs.existsSync(path.join(src, "components")), false, "src/components (v1 shell) is gone");
  assert.equal(fs.existsSync(path.join(src, "styles")), false, "v1 Tailwind globals are gone");
  for (const f of files) {
    const s = read(f);
    for (const bad of ["@/components/", "globals.css", "ml-[220px]", "CommandPaletteProvider", "from \"sonner\"", "lucide-react", "@/lib/nav", "spec-types"]) {
      assert.equal(s.includes(bad), false, path.relative(admin, f) + " references v1: " + bad);
    }
  }
  const pkg = JSON.parse(read(path.join(admin, "package.json")));
  for (const d of ["tailwindcss", "@tailwindcss/postcss", "sonner", "cmdk", "lucide-react", "recharts", "framer-motion", "clsx", "tailwind-merge"]) {
    assert.equal(Boolean(pkg.dependencies[d] || pkg.devDependencies[d]), false, "v1-only dependency " + d);
  }
});

test("no classic toggle: no ops_v2 cookie gate, no /v2/enable, no ?classic", () => {
  for (const f of files) {
    const s = read(f);
    const rel = path.relative(admin, f);
    // legacy-routes.ts is the redirect map: it must name /v2/enable (→ /) so old bookmarks land on Ops.
    if (!rel.endsWith("legacy-routes.ts")) assert.equal(/ops_v2\b|V2_COOKIE|v2-flag|\/v2\/enable/.test(s), false, rel + " still has the v2 cookie gate");
    assert.equal(/classic/i.test(s), false, rel + " mentions a classic (v1) mode");
  }
  assert.equal(/classic|v2Route/.test(read(path.join(src, "middleware.ts"))), false);
});

test("no link to a removed v1 path; every in-app href resolves to a page", () => {
  const hrefRe = /(?:href=|href:\s*|push\(|goTo\()\s*\{?\s*["'\x60](\/[^"'\x60$]*)/g;
  for (const f of files.filter((x) => x.endsWith(".tsx"))) {
    const s = read(f);
    for (const m of s.matchAll(hrefRe)) {
      const h = m[1];
      if (h.startsWith("/api/") || h.startsWith("/auth/")) continue;
      assert.equal(isRemoved(h), false, path.relative(admin, f) + " links to removed " + h);
    }
  }
});

test("navigation and section tabs only point at real pages", () => {
  const shell = read(path.join(src, "v2/Shell.tsx"));
  const navBlock = shell.split("export const NAV")[1].split("\n];")[0];
  const navHrefs = [...navBlock.matchAll(/\{ href: "([^"]+)", key:/g)].map((m) => m[1]);
  assert.ok(navHrefs.length >= 14, "nav entries found: " + navHrefs.length);   // squad-core: no tenants / billing / triage
  const sub = read(path.join(src, "v2/SubNav.tsx"));
  const subHrefs = [...sub.matchAll(/\{ href: "([^"]+)", key:/g)].map((m) => m[1]);
  for (const h of [...navHrefs, ...subHrefs]) {
    assert.ok(exists(h), "no page for " + h);
    assert.equal(isRemoved(h), false, h);
  }
  assert.equal(/soon|v1:/.test(navBlock), false, "nav has no v1 / soon entries");
});

test("old URLs (v2, v1, pre-consolidation) redirect to real pages, without chains or shadowing", () => {
  const sources = new Set(LEGACY_ROUTES.map((r) => r.source));
  for (const r of LEGACY_ROUTES) {
    const dest = r.destination.replace(/:[a-z]+\*?/g, "x");
    assert.ok(exists(dest), r.source + " -> " + r.destination + " is not a page");
    assert.equal(sources.has(r.destination.split("?")[0]), false, "redirect chain via " + r.destination);
    if (!r.source.includes(":")) assert.equal(existsStatic(r.source), false, r.source + " is a real page and must not redirect");
  }
  for (const v1 of ["/work", "/work/:id", "/triage", "/triage/incidents", "/performance", "/performance/cost", "/performance/projects",
    "/tenants/billing", "/models/bakeoff", "/models/experiment", "/infra/database", "/infra/audit", "/infra/engine",
    "/v2", "/v2/attention", "/v2/triage", "/v2/jobs", "/v2/costs", "/v2/tenants", "/v2/tenants/:id", "/v2/projects", "/v2/projects/:id", "/v2/enable"]) {
    assert.ok(sources.has(v1), "missing redirect for " + v1);
  }
});

test("links the backend hands to Ops (attention, search) resolve to pages", () => {
  const be = path.resolve(admin, "../../services/agent/api/ops_v2");
  for (const f of ["attention.py", "search.py"]) {
    const s = read(path.join(be, f));
    const hrefs = [...s.matchAll(/href["']?\s*[:=]\s*f?["'](\/[^"'{]*)/g)].map((m) => m[1]);
    assert.ok(hrefs.length > 3, f);
    for (const h of hrefs) {
      const probe = h.endsWith("/") ? h + "x" : h;
      assert.ok(exists(probe), f + " builds " + h + " which is not an Ops page");
      assert.equal(isRemoved(h), false, f + " builds removed " + h);
    }
  }
});
