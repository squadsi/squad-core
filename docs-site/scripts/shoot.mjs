#!/usr/bin/env node
// Screenshots + light performance / accessibility metrics of the built docs.
// Usage: PLAYWRIGHT_CORE=<path to playwright-core> CHROMIUM=<chromium binary> \
//        node scripts/shoot.mjs <baseUrl> <outDir> [--pages=a,b] [--langs=en,tr,…] [--quick]
import { mkdirSync, writeFileSync, readFileSync } from 'node:fs';
import { createRequire } from 'node:module';
import { join } from 'node:path';

const require = createRequire(import.meta.url);
const { chromium } = require(process.env.PLAYWRIGHT_CORE || 'playwright-core');
const [baseUrl, outDir] = process.argv.slice(2);
const quick = process.argv.includes('--quick');
const pagesArg = process.argv.find((a) => a.startsWith('--pages='));
const pages = pagesArg ? pagesArg.slice(8).split(',') : ['', 'introduction/', 'quickstart/', 'concepts/pipeline/', 'models/presets/', 'guides/atlas/', 'guides/admin-ui/', 'reference/configuration/'];
const viewports = { desktop: { width: 1440, height: 900 }, mobile: { width: 390, height: 844 } };
mkdirSync(outDir, { recursive: true });

// AUTH_FILE: a file holding a bearer token for sites behind auth (never printed)
const extraHTTPHeaders = process.env.AUTH_FILE ? { Authorization: 'Bearer ' + readFileSync(process.env.AUTH_FILE, 'utf8').trim() } : undefined;
const browser = await chromium.launch({ executablePath: process.env.CHROMIUM || undefined });
const metrics = [];
const langsArg = process.argv.find((a) => a.startsWith('--langs='));
const langs = langsArg ? langsArg.slice(8).split(',') : ['en', 'tr', 'ar', 'zh-cn', 'ko', 'ja'];
for (const lang of langs) {
	for (const [vpName, vp] of Object.entries(viewports)) {
		for (const theme of quick ? ['dark'] : ['dark', 'light']) {
			const ctx = await browser.newContext({ viewport: vp, deviceScaleFactor: vpName === 'mobile' ? 2 : 1, colorScheme: theme, extraHTTPHeaders });
			await ctx.addInitScript((t) => localStorage.setItem('starlight-theme', t), theme);
			const page = await ctx.newPage();
			const errors = [];
			page.on('console', (m) => m.type() === 'error' && errors.push(m.text()));
			page.on('pageerror', (e) => errors.push(String(e)));
			for (const p of pages) {
				const url = baseUrl.replace(/\/?$/, '/') + (lang === 'en' ? '' : lang + '/') + p;
				const t0 = Date.now();
				const resp = await page.goto(url, { waitUntil: 'networkidle' });
				const wall = Date.now() - t0;
				await page.waitForTimeout(p === '' ? 4800 : 600);
				const m = await page.evaluate(() => {
					const nav = performance.getEntriesByType('navigation')[0];
					const res = performance.getEntriesByType('resource');
					const bytes = res.reduce((s, r) => s + (r.transferSize || 0), 0) + (nav?.transferSize || 0);
					const imgsNoAlt = [...document.images].filter((i) => !i.hasAttribute('alt')).length;
					const btnNoName = [...document.querySelectorAll('button,a')].filter((b) => !(b.textContent.trim() || b.getAttribute('aria-label') || b.querySelector('img[alt],svg[aria-label],title,.sr-only'))).length;
					const hs = [...document.querySelectorAll('main h1, main h2, main h3, main h4')].map((h) => +h.tagName[1]);
					let skips = 0; for (let i = 1; i < hs.length; i++) if (hs[i] - hs[i - 1] > 1) skips++;
					const overflowX = document.documentElement.scrollWidth > window.innerWidth + 1;
					return { dcl: Math.round(nav?.domContentLoadedEventEnd || 0), load: Math.round(nav?.loadEventEnd || 0), bytes, requests: res.length + 1,
						lang: document.documentElement.lang, dir: document.documentElement.dir, imgsNoAlt, btnNoName, headingSkips: skips, overflowX };
				});
				const name = [lang, vpName, theme, (p.replace(/\/$/, '').replace(/\//g, '-') || 'home')].join('_') + '.png';
				const shotMobileFull = vpName === 'mobile' && p === '';
				await page.screenshot({ path: join(outDir, name), fullPage: shotMobileFull });
				metrics.push({ page: p || '/', lang, viewport: vpName, theme, status: resp?.status(), wall_ms: wall, ...m, console_errors: errors.splice(0).length, file: name });
			}
			await ctx.close();
		}
	}
}
await browser.close();
writeFileSync(join(outDir, 'metrics.json'), JSON.stringify(metrics, null, 1));
const bad = metrics.filter((m) => m.status !== 200 || m.console_errors || m.imgsNoAlt || m.overflowX);
console.log(JSON.stringify({ shots: metrics.length, max_dcl_ms: Math.max(...metrics.map((m) => m.dcl)), max_kb: Math.round(Math.max(...metrics.map((m) => m.bytes)) / 1024), issues: bad.map((m) => [m.file, m.status, m.console_errors, m.imgsNoAlt, m.overflowX]) }, null, 1));
