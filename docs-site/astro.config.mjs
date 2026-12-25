// @ts-check
// squad-core documentation site — Astro + Starlight.
//
// Why Starlight: static HTML with almost no client JS (fast), built-in local
// full-text search (Pagefind — no external account), first-class i18n with
// RTL (Arabic), dark mode, Expressive Code blocks with copy buttons, and a
// content-collection layout that is versioning-ready (starlight-versions).
//
// Published at https://squadsi.github.io/squad-core/ (GitHub Pages project site,
// .github/workflows/docs-pages.yml). The defaults below build exactly that; override for
// another host, e.g. DOCS_BASE=/core-docs/ DOCS_SITE=https://preview.example.com.
// DOCS_BASE      URL prefix the site is served under (default "/squad-core/").
// DOCS_SITE      absolute origin for canonical URLs / sitemap / og:url (default https://squadsi.github.io).
// DOCS_REPO_URL  repository for the header GitHub link and "Edit page" links.
import { defineConfig } from 'astro/config';
import starlight from '@astrojs/starlight';
import mermaid from 'astro-mermaid';
import starlightLinksValidator from 'starlight-links-validator';

const base = process.env.DOCS_BASE || '/squad-core/';

// Docs pages link with site-absolute paths ("/models/presets/"); prefix the
// configured base so the same source works at "/", "/core-docs/" or "/<repo>/".
function rehypeBaseLinks() {
	const prefix = base.replace(/\/$/, '');
	const walk = (node) => {
		if (node.type === 'element' && node.tagName === 'a' && typeof node.properties?.href === 'string') {
			const href = node.properties.href;
			if (prefix && href.startsWith('/') && !href.startsWith('//') && !href.startsWith(prefix + '/')) {
				node.properties.href = prefix + href;
			}
		}
		if (node.type === 'element' && node.tagName === 'img' && typeof node.properties?.src === 'string') {
			const src = node.properties.src;
			if (prefix && src.startsWith('/') && !src.startsWith('//') && !src.startsWith(prefix + '/')) {
				node.properties.src = prefix + src;
			}
		}
		(node.children || []).forEach(walk);
	};
	return (tree) => walk(tree);
}
// Every Markdown table gets a scroll wrapper: wide tables (generated configuration / CLI
// reference) scroll horizontally inside their frame instead of breaking identifiers mid-word
// or widening the page. tabindex makes the scroll region keyboard-reachable.
// Single-token identifiers in a row's first cell (ADMIN_WEB_TOKEN, SQ_* flags) get
// class "sq-nowrap" so they never wrap; multi-word commands still wrap at spaces.
const textOf = (n) => (n.type === 'text' ? n.value : (n.children || []).map(textOf).join(''));
function markIdentifiers(table) {
	const rows = (n) => (n.children || []).flatMap((c) => (c.type === 'element' && c.tagName === 'tr' ? [c] : c.type === 'element' ? rows(c) : []));
	for (const tr of rows(table)) {
		const td = (tr.children || []).find((c) => c.type === 'element' && c.tagName === 'td');
		for (const c of td?.children || []) {
			if (c.type === 'element' && c.tagName === 'code' && !/\s/.test(textOf(c).trim())) {
				c.properties = { ...c.properties, className: [...(c.properties?.className || []), 'sq-nowrap'] };
			}
		}
	}
}
function rehypeTableWrap() {
	const walk = (node) => {
		if (!node.children) return;
		node.children = node.children.map((child) => {
			if (child.type === 'element' && child.tagName === 'table') {
				markIdentifiers(child);
				return { type: 'element', tagName: 'div', properties: { className: ['sq-table-wrap'], tabIndex: 0 }, children: [child] };
			}
			walk(child);
			return child;
		});
	};
	return (tree) => walk(tree);
}
const site = process.env.DOCS_SITE || 'https://squadsi.github.io';
const repoUrl = (process.env.DOCS_REPO_URL || 'https://github.com/squadsi/squad-core').replace(/\/$/, '');

export default defineConfig({
	site,
	base,
	trailingSlash: 'always',
	markdown: { rehypePlugins: [rehypeBaseLinks, rehypeTableWrap] },
	integrations: [
		mermaid({ theme: 'neutral', autoTheme: true, mermaidConfig: { themeVariables: { fontFamily: 'Inter Variable, system-ui, sans-serif' } } }),
		starlight({
			title: 'squad-core',
			description:
				'Self-hosted AI software team: plain-language request → approved plan → code on a branch → verified pull request.',
			logo: { src: './src/assets/mark.svg', alt: 'squad-core' },
			favicon: '/favicon.svg',
			components: { Footer: './src/components/Footer.astro' },
			defaultLocale: 'root',
			locales: {
				// switcher order = key order: English, Türkçe, العربية, 简体中文, 한국어, 日本語
				root: { label: 'English', lang: 'en' },
				tr: { label: 'Türkçe', lang: 'tr' },
				ar: { label: 'العربية', lang: 'ar', dir: 'rtl' },
				'zh-cn': { label: '简体中文', lang: 'zh-CN' },
				ko: { label: '한국어', lang: 'ko' },
				ja: { label: '日本語', lang: 'ja' },
			},
			social: [{ icon: 'github', label: 'GitHub', href: repoUrl }],
			editLink: { baseUrl: repoUrl + '/edit/main/docs-site/' },
			customCss: [
				'@fontsource-variable/inter',
				'@fontsource-variable/space-grotesk',
				'@fontsource-variable/readex-pro',
				'@fontsource-variable/jetbrains-mono',
				'@fontsource-variable/noto-sans-sc',
				'@fontsource-variable/noto-sans-kr',
				'@fontsource-variable/noto-sans-jp',
				'./src/styles/theme.css',
			],
			expressiveCode: {
				themes: ['github-dark-default', 'github-light-default'],
				styleOverrides: {
					borderRadius: '10px',
					codeFontFamily: "'JetBrains Mono Variable', ui-monospace, monospace",
					codeFontSize: '0.86rem',
				},
			},
			lastUpdated: false,
			pagination: true,
			tableOfContents: { minHeadingLevel: 2, maxHeadingLevel: 3 },
			plugins: [
				starlightLinksValidator({ errorOnRelativeLinks: false, errorOnInvalidHashes: true, errorOnLocalLinks: false }),
			],
			sidebar: [
				{
					label: 'Start here',
					translations: { tr: 'Buradan başlayın', ar: 'ابدأ هنا', 'zh-CN': '从这里开始', ko: '시작하기', ja: 'はじめに' },
					items: [{ slug: 'introduction' }, { slug: 'quickstart' }],
				},
				{
					label: 'Concepts',
					translations: { tr: 'Kavramlar', ar: 'المفاهيم', 'zh-CN': '核心概念', ko: '개념', ja: 'コンセプト' },
					items: [
						{ slug: 'concepts/pipeline' },
						{ slug: 'concepts/projects' },
						{ slug: 'concepts/approvals' },
						{ slug: 'concepts/verification' },
						{ slug: 'concepts/atlas' },
						{ slug: 'concepts/channels' },
						{ slug: 'concepts/single-tenant' },
					],
				},
				{
					label: 'Models',
					translations: { tr: 'Modeller', ar: 'النماذج', 'zh-CN': '模型', ko: '모델', ja: 'モデル' },
					items: [
						{ slug: 'models/overview' },
						{ slug: 'models/presets' },
						{ slug: 'models/choosing-per-stage' },
						{ slug: 'models/capabilities' },
						{ slug: 'models/costs' },
					],
				},
				{
					label: 'Guides',
					translations: { tr: 'Kılavuzlar', ar: 'الأدلة', 'zh-CN': '指南', ko: '가이드', ja: 'ガイド' },
					items: [
						{ slug: 'guides/atlas' },
						{ slug: 'guides/admin-ui' },
						{ slug: 'guides/builder-security' },
						{ slug: 'guides/telemetry' },
						{ slug: 'guides/self-hosting' },
						{ slug: 'guides/data-deletion' },
						{ slug: 'guides/benchmark' },
					],
				},
				{
					label: 'Results',
					translations: { tr: 'Sonuçlar', ar: 'النتائج', 'zh-CN': '实测结果', ko: '결과', ja: '実績' },
					items: [{ slug: 'results/real-issues' }],
				},
				{
					label: 'Reference',
					translations: { tr: 'Başvuru', ar: 'المرجع', 'zh-CN': '参考', ko: '레퍼런스', ja: 'リファレンス' },
					items: [{ slug: 'reference/configuration' }, { slug: 'reference/cli' }],
				},
				{
					label: 'Project',
					translations: { tr: 'Proje', ar: 'المشروع', 'zh-CN': '项目', ko: '프로젝트', ja: 'プロジェクト' },
					items: [
						{ slug: 'project/contributing' },
						{ slug: 'project/security' },
						{ slug: 'project/license' },
					],
				},
			],
		}),
	],
});
