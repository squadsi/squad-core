#!/usr/bin/env node
// docs-check — every documented behaviour must exist in the code.
//   1. environment variables named in the docs exist in .env.example, the SQ_* flag
//      registry, or are read by code / compose files;
//   2. CLI commands and flags (bin/squad and the server-side python -m tools.*)
//      exist in their argparse definitions;
//   3. every English page has a counterpart in each locale (tr, ar, zh-cn, ko, ja) with the
//      same code blocks (byte-identical), heading outline, env vars, CLI references and
//      locale-internal links, and no untranslated English prose (scripts/i18n-allowed.json).
// Links and anchors are checked on the built site by check-links.mjs (and by
// starlight-links-validator during the build).
import { readFileSync, readdirSync, statSync, existsSync } from 'node:fs';
import { join, relative } from 'node:path';
import { execFileSync } from 'node:child_process';
import { fileURLToPath } from 'node:url';

const site = fileURLToPath(new URL('..', import.meta.url));
const repo = join(site, '..');
const docsRoot = join(site, 'src/content/docs');
const errors = [];
const fail = (msg) => errors.push(msg);

const walk = (d) => readdirSync(d).flatMap((f) => {
	const p = join(d, f);
	return statSync(p).isDirectory() ? walk(p) : /\.mdx?$/.test(f) ? [p] : [];
});
const pages = walk(docsRoot);
const generated = (p) => p.endsWith('reference/configuration.mdx');

// ── 1. environment variables ───────────────────────────────────────────────
const ENV_RE = /\b(?:SQ_[A-Z0-9_]+|SQUAD_[A-Z0-9_]+|NO_COLOR|[A-Z][A-Z0-9]*_(?:[A-Z0-9]+_)*(?:API_KEY|KEY_FILE|TOKEN|SECRET|URL|BASE_URL|ID|PORT|DIM|HOST|ROOT|EMAILS?|ORIGINS|WORKERS|JOBS|REGION|VERSION|USER|PASSWORD|DB|SLUG|RUNTIME|FILE|DOTNET|GO|CODE))\b/g;
const NOT_ENV = new Set(['INSTALL_CLAUDE_CODE']); // build arg checked below
const known = new Set();
const envExample = readFileSync(join(repo, '.env.example'), 'utf8');
for (const m of envExample.matchAll(/^#?\s*([A-Z][A-Z0-9_]+)=/gm)) known.add(m[1]);
const registry = JSON.parse(readFileSync(join(repo, 'services/agent/flags/registry.json'), 'utf8'));
for (const [name, e] of Object.entries(registry)) {
	known.add(name);
	// the generated configuration page renders these; an empty description would ship a blank row
	if (!e.description || !['operator', 'internal'].includes(e.category)) fail('flags/registry.json: ' + name + ' needs a description and category operator|internal');
	if (e.category === 'operator' && !e.values) fail('flags/registry.json: operator flag ' + name + ' needs its allowed values');
}
for (const v of JSON.parse(readFileSync(join(site, 'scripts/extra-env.json'), 'utf8')).vars) known.add(v.name);

const inCode = (name) => {
	try {
		execFileSync('git', ['grep', '-q', '-w', '-F', name, '--', 'services', 'cli', 'scripts', 'apps/admin/src', 'docker-compose*.yml', '.github'], { cwd: repo });
		return true;
	} catch { return false; }
};
const documented = new Map();
for (const p of pages) {
	if (generated(p)) continue;
	for (const m of readFileSync(p, 'utf8').matchAll(ENV_RE)) {
		if (!documented.has(m[0])) documented.set(m[0], relative(docsRoot, p));
	}
}
let envChecked = 0;
for (const [name, where] of documented) {
	envChecked++;
	if (NOT_ENV.has(name)) { if (!inCode(name)) fail('build arg ' + name + ' (' + where + ') not found in code'); continue; }
	if (known.has(name)) {
		// registered or in .env.example: must still be read somewhere (no dead docs)
		if (!inCode(name) && !envExample.includes(name + '=')) fail('env ' + name + ' (' + where + ') is registered but never read');
		continue;
	}
	if (!inCode(name)) fail('env ' + name + ' (' + where + ') does not exist in .env.example, the flag registry or the code');
}
for (const v of JSON.parse(readFileSync(join(site, 'scripts/extra-env.json'), 'utf8')).vars) {
	if (!inCode(v.name)) fail('extra-env.json: ' + v.name + ' is not read by any code / compose file');
}

// ── 2. CLI commands and flags ──────────────────────────────────────────────
const py = (args) => execFileSync('python3', args, { cwd: repo, encoding: 'utf8' });
const squadHelp = { '': py(['cli/squad.py', '--help']) };
for (const sub of ['run', 'chat', 'whoami', 'admin']) squadHelp[sub] = py(['cli/squad.py', sub, '--help']);
squadHelp['admin create'] = py(['cli/squad.py', 'admin', 'create', '--help']);
const toolSrc = {};
const tool = (name) => (toolSrc[name] ??= (() => {
	const f = join(repo, 'services/agent/tools', name + '.py');
	return existsSync(f) ? readFileSync(f, 'utf8') : null;
})());

let cliChecked = 0;
for (const p of pages) {
	const text = readFileSync(p, 'utf8');
	const rel = relative(docsRoot, p);
	// bin/squad / squad <sub> [flags]
	for (const m of text.matchAll(/(?:^|[\s`(])(?:bin\/)?squad (admin create|run|chat|whoami|admin)\b([^\n`|]*)/g)) {
		cliChecked++;
		const help = squadHelp[m[1]];
		if (!help) { fail(rel + ': unknown squad command "' + m[1] + '"'); continue; }
		for (const f of m[2].matchAll(/(?<![\w-])--[a-z][a-z-]*/g)) {
			if (!help.includes(f[0]) && !squadHelp[''].includes(f[0])) fail(rel + ': "squad ' + m[1] + '" has no flag ' + f[0]);
		}
	}
	// python -m tools.<name> <sub> [flags]   (also table cells "tools.first_run check")
	for (const m of text.matchAll(/tools\.([a-z_]+)\s+([a-z][a-z-]*)?([^\n`|]*)/g)) {
		const src = tool(m[1]);
		if (src === null) continue; // not a server tool path (e.g. prose "tools.")
		cliChecked++;
		const sub = m[2];
		if (sub && !src.includes('"' + sub + '"')) fail(rel + ': tools.' + m[1] + ' has no subcommand "' + sub + '"');
		for (const f of (m[3] || '').matchAll(/(?<![\w-])--[a-z][a-z-]*/g)) {
			if (!src.includes('"' + f[0] + '"')) fail(rel + ': tools.' + m[1] + ' has no flag ' + f[0]);
		}
	}
}
if (!squadHelp[''].includes('--no-color')) fail('cli: --no-color is documented but missing');

// ── 3. locale parity (tr, ar, zh-cn, ko, ja against English) ───────────────
// Same page set; byte-identical code blocks; same heading outline; same env vars and CLI
// references; internal links stay in the locale; no untranslated English prose left behind.
const LOCALES = ['tr', 'ar', 'zh-cn', 'ko', 'ja'];
const isTranslation = (rel) => LOCALES.some((l) => rel.startsWith(l + '/'));
const body = (t) => t.replace(/^---\n[\s\S]*?\n---\n/, '');
const codeBlocks = (t) => [...t.matchAll(/^([ \t]*)(`{3,})[^\n]*\n[\s\S]*?\n\1\2[ \t]*$/gm)].map((m) => m[0].trim());
const fences = (t) => (t.match(/^\s*```/gm) || []).length;
const outline = (t) => (body(t).replace(/^\s*```[\s\S]*?^\s*```/gm, '').match(/^#{2,3} /gm) || []).map((h) => h.trim()).join('');
const envSet = (t) => [...new Set([...t.matchAll(ENV_RE)].map((m) => m[0]))].sort().join(' ');
const cliSet = (t) => [...new Set([...t.matchAll(/(?:bin\/)?squad (?:admin create|run|chat|whoami|admin)\b|tools\.[a-z_]+/g)].map((m) => m[0].replace(/^bin\//, '')))].sort().join(' ');
// prose: drop frontmatter keys, code, inline code, URLs, imports, JSX tags and attributes
const prose = (t) => t
	.replace(/^---\n[\s\S]*?\n---\n/, (fm) => fm.replace(/^\s*[\w-]+:\s*/gm, ' '))
	.replace(/^([ \t]*)(`{3,})[\s\S]*?^\1\2[ \t]*$/gm, ' ')
	.replace(/`[^`\n]*`/g, ' ')
	.replace(/^(?:import|export) .*$/gm, ' ')
	.replace(/\]\([^)]*\)/g, '] ')
	.replace(/<[^>\n]*>/g, ' ')
	.replace(/https?:\/\/\S+/g, ' ');
const words = (s) => s.toLowerCase().match(/[a-z][a-z'’-]*/g) || [];
// Allowed English inside translations: product UI labels and quoted product output.
const ALLOWED = JSON.parse(readFileSync(join(site, 'scripts/i18n-allowed.json'), 'utf8')).phrases.map((p) => words(p).join(' '));
const SHINGLE = 7;
// a run counts as prose only if it reads like a sentence (≥ 2 function words), so lists of
// product names / stage ids ("OpenAI, Anthropic, DeepSeek, …") are not flagged
const STOP = new Set('the a an is are be to of and or in on for with that this it you your not no by as at from when if can will do does has have was'.split(' '));
const shingles = (t) => {
	const out = new Set();
	for (const sentence of prose(t).split(/[.!?;:\n|—()"“”*]+/)) {
		const w = words(sentence);
		for (let i = 0; i + SHINGLE <= w.length; i++) {
			const run = w.slice(i, i + SHINGLE);
			if (run.filter((x) => STOP.has(x)).length >= 2) out.add(run.join(' '));
		}
	}
	return out;
};
const parity = Object.fromEntries(LOCALES.map((l) => [l, 0]));
const sources = pages.filter((p) => !isTranslation(relative(docsRoot, p)));
const sourceRels = new Set(sources.map((p) => relative(docsRoot, p)));
for (const loc of LOCALES) {
	for (const p of pages) {
		const rel = relative(docsRoot, p);
		if (rel.startsWith(loc + '/') && !sourceRels.has(rel.slice(loc.length + 1))) fail(rel + ': no English source page');
	}
}
for (const p of sources) {
	const rel = relative(docsRoot, p);
	const en = readFileSync(p, 'utf8');
	const enCode = codeBlocks(en);
	const enShingles = generated(p) ? new Set() : shingles(en);
	for (const loc of LOCALES) {
		const tp = join(docsRoot, loc, rel);
		const tag = loc + '/' + rel;
		if (!existsSync(tp)) { fail('missing ' + loc + ' page: ' + tag); continue; }
		parity[loc]++;
		const tx = readFileSync(tp, 'utf8');
		if (fences(en) !== fences(tx)) fail('code-block count differs: ' + rel + ' (' + fences(en) + ') vs ' + tag + ' (' + fences(tx) + ')');
		// mermaid diagrams may carry translated labels (count still checked); all other code is verbatim
		const txCode = new Set(codeBlocks(tx));
		const changed = enCode.filter((c) => !c.startsWith('```mermaid') && !txCode.has(c)).length;
		if (changed) fail(tag + ': ' + changed + ' code block(s) differ from English (code is never translated)' + (process.env.DOCS_CHECK_VERBOSE ? '\n' + enCode.filter((c) => !txCode.has(c)).filter((c) => !c.startsWith('```mermaid')).map((c) => c.slice(0, 300)).join('\n---\n') : ''));
		if (outline(en) !== outline(tx)) fail(tag + ': heading outline differs from English (' + outline(en).length / 3 + ' vs ' + outline(tx).length / 3 + ' ##/### headings)');
		if (envSet(en) !== envSet(tx)) fail(tag + ': env vars differ from English — en [' + envSet(en) + '] ' + loc + ' [' + envSet(tx) + ']');
		if (cliSet(en) !== cliSet(tx)) fail(tag + ': CLI references differ from English — en [' + cliSet(en) + '] ' + loc + ' [' + cliSet(tx) + ']');
		for (const m of tx.matchAll(/\]\((\/[^)\s#]*)[^)]*\)|href=\{b \+ '([^']*)'\}/g)) {
			const href = m[1] ?? '/' + m[2];
			if (!href.startsWith('/' + loc + '/') && !href.startsWith('/screens/')) fail(tag + ': link ' + href + ' leaves the ' + loc + ' locale');
		}
		const left = [...shingles(tx)].filter((s) => enShingles.has(s) && !ALLOWED.some((a) => a.includes(s)));
		if (left.length) fail(tag + ': untranslated English left in prose: "' + left[0] + '…"' + (left.length > 1 ? ' (+' + (left.length - 1) + ' more)' : '') + (process.env.DOCS_CHECK_VERBOSE ? '\n      ' + left.join('\n      ') : ''));
	}
}
// redaction guard: an editor that masks secrets must not have rewritten docs
for (const p of pages) {
	const t = readFileSync(p, 'utf8');
	for (const m of t.matchAll(/[=:]\s*\*\*\*(?!\*)/g)) fail(relative(docsRoot, p) + ': masked value "' + m[0] + '"');
}

console.log('docs-check: ' + envChecked + ' env vars, ' + cliChecked + ' CLI references, ' + sources.length + ' English pages; parity ' + LOCALES.map((l) => l + ' ' + parity[l] + '/' + sources.length).join(', '));
if (errors.length) {
	console.error(errors.map((e) => '  ✗ ' + e).join('\n'));
	console.error(errors.length + ' problem(s)');
	process.exit(1);
}
console.log('docs-check: OK');
