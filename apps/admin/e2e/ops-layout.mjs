#!/usr/bin/env node
// Ops layout check: every Ops page at phone + desktop widths, EN + AR.
// Asserts, per page/viewport/lang:
//   • no horizontal page overflow   (document.documentElement.scrollWidth <= innerWidth)
//   • exactly one Ops shell, and no leftover Ops v1 chrome (v1 sidebar / v1 <main>)
//   • phone: shell tap targets (menu, search, nav items, drawer buttons) are >= 44px
// plus: old URLs (/ops/v2/*, v1 pages) 308 to their canonical page, anonymous /ops
// → 307 /ops/login, and in-app navigation keeps a single shell.
//
// Runs against a local fixture rig (synthetic data only — never prod):
//   OPS_BASE=http://127.0.0.1:3900 [SHOTS_DIR=out/] npm run test:layout
// Playwright is not an app dependency: set PLAYWRIGHT_NODE_MODULES to a
// node_modules dir that has it (CI/dev box), or install it globally.
import { createRequire } from "node:module";
import fs from "node:fs";
import path from "node:path";

const req = createRequire(path.join(process.env.PLAYWRIGHT_NODE_MODULES || process.cwd() + "/node_modules", "noop.js"));
const { chromium } = req("playwright");
const BASE = (process.env.OPS_BASE || "http://127.0.0.1:3900").replace(/\/$/, "");
const PREFIX = process.env.OPS_PREFIX ?? "/ops";
const SHOTS = process.env.SHOTS_DIR || "";
const VIEWPORTS = (process.env.VIEWPORTS || "390x844,1440x900").split(",").map((v) => {
  const [width, height] = v.split("x").map(Number);
  return { width, height };
});
const LANGS = (process.env.LANGS || "en,ar").split(",");

// [slug, path, action]
export const PAGES = [
  ["today", "/"],
  ["attention", "/attention"],
  ["tenants", "/tenants"],
  ["tenant-360", "/tenants/t_acad"],
  ["projects", "/projects"],
  ["project-detail", "/projects/ini_payouts"],
  ["costs", "/costs"],
  ["conversations", "/conversations?key=user:u_sabaa"],
  ["conversations-replay-drawer", "/conversations?key=user:u_sabaa", "replay"],
  ["jobs", "/jobs"],
  ["search-palette", "/", "palette"],
  ["nav-drawer", "/", "nav"],
  ["error-state", "/conversations?key=msg:999999"],
  ["incidents", "/incidents"],
  ["specs", "/specs"],
  ["specs-stuck", "/specs?filter=stuck"],
  ["spec-detail", "@spec"],
  ["spec-heal-drawer", "@spec", "click:[data-act=heal]"],
  ["approvals", "/approvals"],
  ["costs-ledger", "/costs/ledger"],
  ["costs-pricing", "/costs/pricing"],
  ["billing", "/billing"],
  ["billing-coupons", "/billing", "click:.tabs a[href='#coupons']"],
  ["tenant-plan-drawer", "/tenants/t_acad", "click:.page-head .actions .btn"],
  ["quality", "/quality"],
  ["models", "/models"],
  ["models-providers", "/models/providers"],
  ["flags", "/flags"],
  ["flags-edit-drawer", "/flags", "click:.table .btn.sm"],
  ["deploys", "/deploys"],
  ["infra", "/infra"],
  ["infra-logs", "/infra/logs"],
  ["infra-indexing", "/infra/indexing"],
  ["admin-db", "/admin"],
  ["admin-audit", "/admin/audit"],
  ["admin-engine", "/admin/engine"],
  ["login", "/login?reason=forbidden", "anon"],
];

// "@spec" → a real spec id from the fixture API (synthetic data).
let SPEC = "spec_missing";
try {
  const r = await fetch(BASE + "/api/admin/specs/lifecycle?status=all&limit=1", { headers: { cookie: "admin_token=fixture" } });
  SPEC = (await r.json()).specs?.[0]?.id || SPEC;
} catch { /* rig without fixture API: the spec pages will show their error state */ }
const resolve = (p) => (p === "@spec" ? "/specs/" + SPEC : p);

const failures = [];
const fail = (m) => { failures.push(m); console.log("FAIL " + m); };

const browser = await chromium.launch();
for (const vp of VIEWPORTS) {
  const phone = vp.width <= 640;
  for (const lang of LANGS) {
    for (const [slug, p, action] of PAGES) {
      if (action === "nav" && vp.width > 900) continue; // drawer exists only on narrow screens
      const id = `${slug} ${vp.width}x${vp.height} ${lang}`;
      const ctx = await browser.newContext({ viewport: vp, deviceScaleFactor: 1, hasTouch: phone, isMobile: phone });
      const cookies = [{ name: "ops_lang", value: lang, url: BASE }];
      if (action !== "anon") cookies.push(
        { name: "admin_token", value: "fixture", url: BASE, httpOnly: true });
      await ctx.addCookies(cookies);
      const page = await ctx.newPage();
      const errs = [];
      page.on("pageerror", (e) => errs.push(String(e).slice(0, 160)));
      try {
        await page.goto(BASE + PREFIX + resolve(p), { waitUntil: "load", timeout: 60000 });
        await page.waitForTimeout(2500);
        if (action === "palette") {
          if (phone) await page.locator(".top .search").click(); else await page.keyboard.press("Control+k");
          await page.keyboard.type("sab");
          await page.waitForTimeout(1200);
        }
        if (action === "replay") {
          await page.locator('[data-act="replay"]').first().click();
          await page.waitForTimeout(800);
        }
        if (action && action.startsWith("click:")) {
          await page.locator(action.slice(6)).first().click();
          await page.waitForTimeout(900);
        }
        if (action === "nav") {
          await page.locator(".top .icon-btn").first().click();
          await page.waitForTimeout(500);
        }
        const m = await page.evaluate(() => {
          const de = document.documentElement;
          const box = (sel) => [...document.querySelectorAll(sel)].filter((e) => e.offsetParent !== null || getComputedStyle(e).position === "fixed")
            .map((e) => { const r = e.getBoundingClientRect(); return { sel, w: Math.round(r.width), h: Math.round(r.height), t: (e.textContent || "").trim().slice(0, 20) }; })
            .filter((b) => b.w > 0 && b.h > 0);
          return {
            scrollWidth: de.scrollWidth, innerWidth: window.innerWidth,
            v1Chrome: document.querySelectorAll("aside.fixed, main.min-h-screen").length,
            opsShell: document.querySelectorAll(".ov2 .app").length,
            dir: document.documentElement.getAttribute("dir"),
            small: [...box(".top .icon-btn"), ...box(".top .search"), ...box(".app.nav-open .side .nav-item"), ...box(".palette .it"), ...box(".drawer .df .btn")]
              .filter((b) => b.h < 44 || b.w < 44),
          };
        });
        if (m.scrollWidth > m.innerWidth) fail(`${id}: horizontal overflow ${m.scrollWidth} > ${m.innerWidth}`);
        if (action !== "anon") {
          if (m.opsShell !== 1) fail(`${id}: expected exactly one Ops shell, got ${m.opsShell}`);
          if (m.v1Chrome) fail(`${id}: Ops v1 chrome rendered (${m.v1Chrome})`);
          if (m.dir !== (lang === "ar" ? "rtl" : "ltr")) fail(`${id}: <html dir> is ${m.dir}`);
        }
        if (phone && m.small.length) fail(`${id}: tap targets < 44px: ${JSON.stringify(m.small.slice(0, 4))}`);
        if (errs.length) fail(`${id}: page errors ${JSON.stringify(errs.slice(0, 2))}`);
        if (SHOTS) {
          fs.mkdirSync(SHOTS, { recursive: true });
          await page.screenshot({ path: path.join(SHOTS, `${slug}-${lang}-${vp.width}.png`), fullPage: !action || action === "anon" });
        }
        console.log(`ok   ${id} (scrollWidth ${m.scrollWidth}/${m.innerWidth})`);
      } catch (e) {
        fail(`${id}: ${String(e).slice(0, 200)}`);
      }
      await ctx.close();
    }
  }
}

// Old URLs → canonical pages (permanent), anonymous → login, one shell across navigation.
{
  const REDIRECTS = [
    ["/v2", "/"], ["/v2/attention", "/attention"], ["/v2/triage?key=x", "/conversations?key=x"], ["/v2/jobs", "/jobs"], ["/v2/costs", "/costs"],
    ["/v2/tenants/t_acad", "/tenants/t_acad"], ["/v2/projects/ini_payouts", "/projects/ini_payouts"], ["/v2/enable", "/"],
    ["/work", "/specs"], ["/work/spec_1", "/specs/spec_1"], ["/triage", "/specs?filter=stuck"], ["/triage/incidents", "/incidents"],
    ["/performance", "/quality"], ["/performance/cost", "/costs"], ["/performance/projects", "/projects"], ["/tenants/billing", "/billing"],
    ["/models/bakeoff", "/models"], ["/models/experiment", "/models"], ["/infra/database", "/admin"], ["/infra/audit", "/admin/audit"], ["/infra/engine", "/admin/engine"],
  ];
  for (const [from, to] of REDIRECTS) {
    try {
      const r = await fetch(BASE + PREFIX + from, { redirect: "manual", headers: { cookie: "admin_token=fixture" } });
      const loc = (r.headers.get("location") || "").replace(BASE, "");
      const want = PREFIX + (to === "/" ? "" : to);
      if (r.status !== 308 || (loc !== want && loc !== want + "/" && !(to === "/" && loc === PREFIX + "/"))) fail(`redirect ${from}: ${r.status} → ${loc} (want 308 → ${want})`);
      else console.log(`ok   ${from} → ${loc}`);
    } catch (e) { fail(`redirect ${from}: ${String(e).slice(0, 120)}`); }
  }
  try {
    const r = await fetch(BASE + PREFIX, { redirect: "manual" });
    const loc = r.headers.get("location") || "";
    if (r.status !== 307 || !loc.includes(PREFIX + "/login")) fail(`anonymous ${PREFIX}: ${r.status} → ${loc}`);
    else console.log(`ok   anonymous ${PREFIX} → 307 ${loc}`);
  } catch (e) { fail("anonymous: " + String(e).slice(0, 120)); }

  const ctx = await browser.newContext({ viewport: { width: 1440, height: 900 } });
  await ctx.addCookies([{ name: "admin_token", value: "fixture", url: BASE, httpOnly: true }]);
  const page = await ctx.newPage();
  const shells = () => page.evaluate(() => ({ path: location.pathname, v1: document.querySelectorAll("aside.fixed, main.min-h-screen").length, ops: document.querySelectorAll(".ov2 .app").length }));
  try {
    await page.goto(BASE + PREFIX + "/", { waitUntil: "load" });
    await page.waitForTimeout(1500);
    for (const href of ["/specs", "/billing", "/models", "/admin", "/"]) {
      await page.locator(`.ov2 .side a[href="${PREFIX}${href === "/" ? "" : href}"]`).first().click();
      await page.waitForTimeout(1500);
      const s = await shells();
      if (s.ops !== 1 || s.v1 !== 0) fail(`nav → ${href}: expected one Ops shell, got ${JSON.stringify(s)}`);
      else console.log(`ok   nav → ${href} keeps one shell`);
    }
  } catch (e) {
    fail("navigation: " + String(e).slice(0, 200));
  }
  await ctx.close();
}
await browser.close();
console.log(failures.length ? `\n${failures.length} failure(s)` : "\nall layout checks passed");
process.exit(failures.length ? 1 : 0);
