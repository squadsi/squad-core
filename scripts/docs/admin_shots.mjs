#!/usr/bin/env node
// Admin UI screenshots for the docs (light + dark) from a running stack.
// Usage: PLAYWRIGHT_CORE=<playwright-core> CHROMIUM=<chrome> ADMIN_URL=http://host:3002 \
//        ENV_FILE=.env [ADMIN_LANG=ar] node scripts/docs/admin_shots.mjs <outDir>
// The admin token is read from ENV_FILE (ADMIN_WEB_TOKEN) and never printed.
// ADMIN_LANG=ar: the Arabic (RTL) UI, files named <page>-ar-<theme>.png.
import { readFileSync, mkdirSync } from 'node:fs';
import { createRequire } from 'node:module';
import { join } from 'node:path';

const require = createRequire(import.meta.url);
const { chromium } = require(process.env.PLAYWRIGHT_CORE || 'playwright-core');
const out = process.argv[2] || 'shots';
const base = (process.env.ADMIN_URL || 'http://127.0.0.1:3002').replace(/\/$/, '') + '/ops';
const token = (readFileSync(process.env.ENV_FILE || '.env', 'utf8').match(/^ADMIN_WEB_TOKEN=(.*)$/m) || [])[1]?.trim();
if (!token) { console.error('no ADMIN_WEB_TOKEN in env file'); process.exit(1); }
mkdirSync(out, { recursive: true });

const lang = process.env.ADMIN_LANG === 'ar' ? 'ar' : 'en';
const sfx = lang === 'ar' ? '-ar' : '';
const pages = [
  ['setup', '/setup'], ['models', '/models'], ['outbox', '/outbox'], ['projects', '/projects'], ['project-detail', null],
  ['requests', '/specs'], ['request-detail', null], ['costs', '/costs'], ['today', ''], ['health-indexing', '/infra/indexing'],
];
const browser = await chromium.launch({ executablePath: process.env.CHROMIUM || undefined });
const done = [];
for (const theme of ['light', 'dark']) {
  const ctx = await browser.newContext({ viewport: { width: 1440, height: 900 }, colorScheme: theme, deviceScaleFactor: 1 });
  const page = await ctx.newPage();
  await page.goto(base + '/login', { waitUntil: 'networkidle' });
  await page.fill('input[type=password]', token);
  await Promise.all([page.waitForLoadState('networkidle'), page.click('button[type=submit]')]);
  await page.waitForTimeout(1500);
  await ctx.addCookies([{ name: 'ops_lang', value: lang, url: base }]);
  const detail = {};
  for (const [name, path] of pages) {
    let url = path === null ? detail[name] : base + path;
    if (!url) continue;
    await page.goto(url, { waitUntil: 'networkidle' }).catch(() => {});
    await page.evaluate((t) => document.querySelectorAll('.ov2').forEach((e) => e.setAttribute('data-theme', t)), theme);
    await page.waitForTimeout(1800);
    if (name === 'requests') {
      const all = page.locator('button, [role=tab], .chip, .seg button').filter({ hasText: /^(All|الكل) \(/ }).first();
      if (await all.count()) { await all.click().catch(() => {}); await page.waitForTimeout(1500); }
      detail['request-detail'] = await page.evaluate(() => { const a = [...document.querySelectorAll('a[href*="/specs/"]')].find((x) => /\/specs\/[^/]+$/.test(x.getAttribute('href'))); return a ? a.href : null; });
    }
    if (name === 'projects') {
      detail['project-detail'] = await page.evaluate(() => { const a = [...document.querySelectorAll('a[href*="/projects/"]')].find((x) => /\/projects\/[^/]+$/.test(x.getAttribute('href'))); return a ? a.href : null; });
    }
    const file = join(out, name + sfx + '-' + theme + '.png');
    await page.screenshot({ path: file });
    done.push(file);
  }
  await ctx.close();
}
await browser.close();
console.log(done.join('\n'));
