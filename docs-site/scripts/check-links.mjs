#!/usr/bin/env node
// check-links — crawl the built site (dist/) and verify every internal link and
// #anchor resolves. Usage: [DOCS_BASE=/squad-core/] node scripts/check-links.mjs dist
import { readFileSync, readdirSync, statSync, existsSync } from 'node:fs';
import { join, dirname, resolve } from 'node:path';

const dist = resolve(process.argv[2] || 'dist');
const base = (process.env.DOCS_BASE || '/squad-core/').replace(/\/?$/, '/');
const walk = (d) => readdirSync(d).flatMap((f) => {
	const p = join(d, f);
	return statSync(p).isDirectory() ? walk(p) : f.endsWith('.html') ? [p] : [];
});
const files = walk(dist);
const idsCache = new Map();
const ids = (file) => {
	if (!idsCache.has(file)) {
		const html = readFileSync(file, 'utf8');
		idsCache.set(file, new Set([...html.matchAll(/\sid="([^"]+)"/g)].map((m) => m[1])));
	}
	return idsCache.get(file);
};
const target = (pathname) => {
	let p = decodeURIComponent(pathname);
	if (!p.startsWith(base)) return null;
	p = join(dist, p.slice(base.length));
	if (existsSync(p) && statSync(p).isDirectory()) p = join(p, 'index.html');
	return existsSync(p) ? p : (existsSync(p + '.html') ? p + '.html' : '');
};
const bad = [];
let n = 0;
for (const f of files) {
	const html = readFileSync(f, 'utf8');
	const pageUrl = new URL('http://x' + base + f.slice(dist.length + 1).replace(/index\.html$/, ''));
	for (const m of html.matchAll(/<a\s[^>]*href="([^"]+)"/g)) {
		const href = m[1].replace(/&amp;/g, '&');
		if (/^(https?:|mailto:|tel:|javascript:)/.test(href) || href.startsWith('//')) continue;
		n++;
		const u = new URL(href, pageUrl);
		const t = u.pathname === pageUrl.pathname ? f : target(u.pathname);
		if (t === null) { bad.push(f.slice(dist.length) + ' → ' + href + ' (outside base ' + base + ')'); continue; }
		if (!t) { bad.push(f.slice(dist.length) + ' → ' + href + ' (no such page)'); continue; }
		const hash = decodeURIComponent(u.hash.slice(1));
		if (hash && hash !== '_top' && !ids(t).has(hash)) bad.push(f.slice(dist.length) + ' → ' + href + ' (no #' + hash + ')');
	}
}
// i18n: every page declares its language, links its translations (hreflang) and carries the
// "Made with ❤️ in Istanbul" footer.
const LANGS = { '': 'en', 'tr/': 'tr', 'ar/': 'ar', 'zh-cn/': 'zh-CN', 'ko/': 'ko', 'ja/': 'ja' };
const perLang = {};
for (const f of files) {
	const rel = f.slice(dist.length + 1);
	if (rel === '404.html' || rel.endsWith('/404.html')) continue;
	const prefix = Object.keys(LANGS).find((k) => k && rel.startsWith(k)) ?? '';
	const want = LANGS[prefix];
	const html = readFileSync(f, 'utf8');
	const lang = (html.match(/<html[^>]*\slang="([^"]+)"/) || [])[1];
	if (lang !== want) bad.push('/' + rel + ' → <html lang="' + lang + '"> (expected ' + want + ')');
	if (want === 'ar' && !/<html[^>]*\sdir="rtl"/.test(html)) bad.push('/' + rel + ' → Arabic page is not dir="rtl"');
	const alts = new Set([...html.matchAll(/<link rel="alternate" hreflang="([^"]+)"/g)].map((m) => m[1]));
	if (alts.size < 6) bad.push('/' + rel + ' → ' + alts.size + ' hreflang alternates (expected 6: ' + Object.values(LANGS).join(', ') + ')');
	if (!html.includes('Made with <span class="sq-heart"')) bad.push('/' + rel + ' → missing "Made with ❤️ in Istanbul" footer');
	perLang[want] = (perLang[want] || 0) + 1;
}
console.log('check-links: ' + files.length + ' pages, ' + n + ' internal links; per locale ' + JSON.stringify(perLang));
if (bad.length) { console.error([...new Set(bad)].map((b) => '  ✗ ' + b).join('\n')); process.exit(1); }
console.log('check-links: OK');
