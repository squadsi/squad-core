#!/usr/bin/env node
// Generates the configuration reference (all six locales) from the sources of truth:
//   .env.example                         — the settings an operator sets
//   services/agent/flags/registry.json   — every SQ_* flag the code reads (ratchet-enforced), with
//                                          category (operator | internal), area, description, values
//   docs-site/scripts/extra-env.json     — compose / runtime variables outside both
// Usage: node scripts/gen-config.mjs [--check]   (--check fails if the pages are stale)
import { readFileSync, writeFileSync, existsSync, mkdirSync } from 'node:fs';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';

const here = dirname(fileURLToPath(import.meta.url));
const site = join(here, '..');
const repo = join(site, '..');

export function parseEnvExample(text) {
	const out = [];
	let section = 'General';
	let comments = [];
	for (const raw of text.split('\n')) {
		const line = raw.trim();
		const sec = line.match(/^#\s*──\s*(.+?)\s*─+/);
		if (sec) { section = sec[1].replace(/\s*\(.*\)\s*$/, '').trim(); comments = []; continue; }
		const set = line.match(/^([A-Z][A-Z0-9_]+)=(.*)$/);
		const commented = line.match(/^#\s*([A-Z][A-Z0-9_]+)=(\S*)\s*(?:#\s*(.*))?$/);
		if (set || commented) {
			const [, name, value, inline] = set ? [...set, ''] : commented;
			if (!out.find((v) => v.name === name)) {
				out.push({ name, default: value || '', section, desc: (inline || comments.join(' ')).trim(), optional: !set });
			}
			if (set) comments = [];
			continue;
		}
		if (line.startsWith('#')) {
			const c = line.replace(/^#\s?/, '');
			if (/^[A-Z][A-Z0-9_]+=/.test(c)) continue;
			const inl = c.match(/^(.*?):\s+([A-Z][A-Z0-9_]{3,})=(\S+)\s*$/);
			if (inl) {
				if (!out.find((v) => v.name === inl[2])) out.push({ name: inl[2], default: '', section, desc: inl[1].trim() + ' (e.g. ' + inl[3] + ')', optional: true });
				continue;
			}
			comments.push(c);
		} else if (!line) comments = [];
	}
	return out;
}

export function parseRegistry(text) {
	const reg = JSON.parse(text);
	return Object.entries(reg).map(([name, e]) => ({
		name, type: e.type, default: e.default === null || e.default === undefined ? '' : String(e.default),
		category: e.category, area: e.area, desc: e.description || '', values: e.values || '',
	}));
}

const esc = (s) => String(s ?? '').replace(/\|/g, '\\|').replace(/[<>{}]/g, (ch) => ({ '<': '&lt;', '>': '&gt;', '{': '&#123;', '}': '&#125;' })[ch]);
const code = (s) => (s === '' || s == null ? '—' : '`' + String(s).replace(/`/g, '') + '`');

function table(rows, cols) {
	const head = '| ' + cols.map((c) => c[0]).join(' | ') + ' |\n|' + cols.map(() => '---').join('|') + '|\n';
	return head + rows.map((r) => '| ' + cols.map((c) => c[1](r)).join(' | ') + ' |').join('\n') + '\n';
}

export function build() {
	const env = parseEnvExample(readFileSync(join(repo, '.env.example'), 'utf8'));
	const flags = parseRegistry(readFileSync(join(repo, 'services/agent/flags/registry.json'), 'utf8'));
	const extra = JSON.parse(readFileSync(join(here, 'extra-env.json'), 'utf8')).vars;
	const flagMap = new Map(flags.map((f) => [f.name, f]));
	const envNames = new Set(env.map((e) => e.name));
	for (const e of env) {
		const f = flagMap.get(e.name);
		if (f && !e.default && f.default) e.default = f.default;
		if (f && f.desc && (!e.desc || e.desc.length < 25)) e.desc = f.desc;
	}
	const sections = [];
	for (const e of env) {
		let s = sections.find((x) => x.name === e.section);
		if (!s) sections.push((s = { name: e.section, rows: [] }));
		s.rows.push(e);
	}
	const rest = flags.filter((f) => !envNames.has(f.name) && !extra.find((x) => x.name === f.name));
	const operator = rest.filter((f) => f.category === 'operator').sort((a, b) => a.name.localeCompare(b.name));
	const areas = [];
	for (const f of operator) {
		let g = areas.find((x) => x.area === f.area);
		if (!g) areas.push((g = { area: f.area, rows: [] }));
		g.rows.push(f);
	}
	areas.sort((a, b) => AREA_ORDER.indexOf(a.area) - AREA_ORDER.indexOf(b.area));
	const internal = rest.filter((f) => f.category !== 'operator').length;
	return { env, sections, extra, operator, areas, internal, total: env.length + extra.length + operator.length };
}

const AREA_ORDER = ['models', 'embeddings', 'channels', 'git', 'builder', 'admin', 'security', 'observability', 'cost', 'extensions'];

const T = {
	en: {
		title: 'Configuration reference',
		desc: 'Every setting an operator can change, with its default, allowed values and description — generated from .env.example and the flag registry.',
		intro: 'This page is **generated** by `docs-site/scripts/gen-config.mjs` from `.env.example`, `services/agent/flags/registry.json` and `extra-env.json` — do not edit it by hand.',
		core: 'Core settings (.env)',
		coreIntro: 'What an operator sets in `.env`. *optional* = present as a comment in `.env.example`.',
		compose: 'Runtime & compose',
		ops: 'Operator flags',
		opsIntro: 'Further `SQ_*` settings an operator may set in `.env`, grouped by area. Each is registered in `flags/registry.json` with a description and its allowed values; a test fails the build if a flag is added without them.',
		internalH: 'Internal tuning flags',
		internal: 'The engine also reads **{n}** internal tuning flags (thresholds, timeouts, retry limits, batch sizes). They are not part of the supported configuration: the defaults are what squad-core is tested with. Each one has a one-line description in `services/agent/flags/registry.json`; change one only when a maintainer asks you to.',
		cols: ['Variable', 'Default', 'Description'], colsOps: ['Flag', 'Values', 'Description'], opt: 'optional', total: 'Total',
		areas: { models: 'Models', embeddings: 'Embeddings', channels: 'Channels', git: 'Git host', builder: 'Builder & browser sandbox', admin: 'Operator account', security: 'Security', observability: 'Observability', cost: 'Cost', extensions: 'Extensions' },
	},
	tr: {
		title: 'Yapılandırma başvurusu',
		desc: 'Bir operatörün değiştirebileceği her ayar; varsayılan değeri, izin verilen değerleri ve açıklamasıyla — .env.example ve bayrak kayıt defterinden üretilir.',
		intro: 'Bu sayfa `docs-site/scripts/gen-config.mjs` tarafından `.env.example`, `services/agent/flags/registry.json` ve `extra-env.json` dosyalarından **üretilir** — elle düzenlemeyin. Açıklamalar kayıt defterinden alındığı için İngilizcedir.',
		core: 'Temel ayarlar (.env)',
		coreIntro: 'Bir operatörün `.env` içinde ayarladıkları. *isteğe bağlı* = `.env.example` içinde yorum olarak bulunur.',
		compose: 'Çalışma zamanı ve Compose',
		ops: 'Operatör bayrakları',
		opsIntro: 'Bir operatörün `.env` içinde ayarlayabileceği diğer `SQ_*` ayarları, alanlara göre gruplanmış. Her biri `flags/registry.json` içinde açıklaması ve izin verilen değerleriyle kayıtlıdır; bunlar olmadan eklenen bir bayrak testte derlemeyi durdurur.',
		internalH: 'Dahili ayar bayrakları',
		internal: 'Motor ayrıca **{n}** dahili ayar bayrağı okur (eşikler, zaman aşımları, yeniden deneme sınırları, toplu iş boyutları). Bunlar desteklenen yapılandırmanın parçası değildir: varsayılanlar squad-core’un test edildiği değerlerdir. Her birinin `services/agent/flags/registry.json` içinde tek satırlık bir açıklaması vardır; yalnızca bir bakımcı isterse değiştirin.',
		cols: ['Değişken', 'Varsayılan', 'Açıklama'], colsOps: ['Bayrak', 'Değerler', 'Açıklama'], opt: 'isteğe bağlı', total: 'Toplam',
		areas: { models: 'Modeller', embeddings: 'Gömmeler (embeddings)', channels: 'Kanallar', git: 'Git sunucusu', builder: 'Derleme ve tarayıcı korumalı alanı', admin: 'Operatör hesabı', security: 'Güvenlik', observability: 'Gözlemlenebilirlik', cost: 'Maliyet', extensions: 'Uzantılar' },
	},
	ar: {
		title: 'مرجع الإعدادات',
		desc: 'كل إعداد يستطيع المشغّل تغييره مع قيمته الافتراضية والقيم المسموحة ووصفه — مولّد من .env.example وسجل الأعلام.',
		intro: 'هذه الصفحة **مولّدة** بواسطة `docs-site/scripts/gen-config.mjs` من `.env.example` و`services/agent/flags/registry.json` و`extra-env.json` — لا تعدّلها يدوياً. الأوصاف مأخوذة من السجل ولذلك هي بالإنجليزية.',
		core: 'الإعدادات الأساسية (.env)',
		coreIntro: 'ما يضبطه المشغّل في `.env`. اختياري = موجود كتعليق في `.env.example`.',
		compose: 'التشغيل و Compose',
		ops: 'أعلام المشغّل',
		opsIntro: 'إعدادات `SQ_*` إضافية يمكن للمشغّل ضبطها في `.env`، مجمّعة حسب المجال. كل علم مسجّل في `flags/registry.json` مع وصفه وقيمه المسموحة، ويفشل اختبارٌ البناءَ إذا أُضيف علم بدونهما.',
		internalH: 'أعلام الضبط الداخلية',
		internal: 'يقرأ المحرك أيضاً **{n}** علماً داخلياً للضبط (عتبات، مهل زمنية، حدود إعادة المحاولة، أحجام الدفعات). ليست جزءاً من الإعدادات المدعومة: القيم الافتراضية هي ما يُختبر به squad-core. لكل منها وصف من سطر واحد في `services/agent/flags/registry.json`؛ لا تغيّر أياً منها إلا إذا طلب ذلك أحد المشرفين على المشروع.',
		cols: ['المتغير', 'الافتراضي', 'الوصف'], colsOps: ['العلم', 'القيم', 'الوصف'], opt: 'اختياري', total: 'المجموع',
		areas: { models: 'النماذج', embeddings: 'التضمينات (Embeddings)', channels: 'القنوات', git: 'مستضيف Git', builder: 'بيئة البناء والمتصفح المعزولة', admin: 'حساب المشغّل', security: 'الأمان', observability: 'المراقبة', cost: 'التكلفة', extensions: 'الإضافات' },
	},
	'zh-cn': {
		title: '配置参考',
		desc: '运维人员可以修改的每个设置及其默认值、允许值和说明——由 .env.example 和标志注册表生成。',
		intro: '本页由 `docs-site/scripts/gen-config.mjs` 根据 `.env.example`、`services/agent/flags/registry.json` 和 `extra-env.json` **自动生成**——请勿手动编辑。说明取自注册表，因此为英文。',
		core: '核心设置（.env）',
		coreIntro: '运维人员在 `.env` 中设置的内容。*可选* = 在 `.env.example` 中以注释形式存在。',
		compose: '运行时与 Compose',
		ops: '运维标志',
		opsIntro: '运维人员可以在 `.env` 中设置的其他 `SQ_*` 设置，按领域分组。每个标志都在 `flags/registry.json` 中登记了说明和允许值；缺少这些信息的新标志会导致测试失败。',
		internalH: '内部调优标志',
		internal: '引擎还会读取 **{n}** 个内部调优标志（阈值、超时、重试上限、批量大小）。它们不属于受支持的配置：默认值就是 squad-core 经过测试的取值。每个标志在 `services/agent/flags/registry.json` 中都有一行说明；仅在维护者要求时才修改。',
		cols: ['变量', '默认值', '说明'], colsOps: ['标志', '取值', '说明'], opt: '可选', total: '合计',
		areas: { models: '模型', embeddings: '向量嵌入', channels: '渠道', git: 'Git 托管', builder: '构建与浏览器沙箱', admin: '运维账户', security: '安全', observability: '可观测性', cost: '成本', extensions: '扩展' },
	},
	ko: {
		title: '설정 레퍼런스',
		desc: '운영자가 바꿀 수 있는 모든 설정과 기본값, 허용 값, 설명 — .env.example과 플래그 레지스트리에서 생성됩니다.',
		intro: '이 페이지는 `docs-site/scripts/gen-config.mjs`가 `.env.example`, `services/agent/flags/registry.json`, `extra-env.json`에서 **생성**합니다. 직접 수정하지 마세요. 설명은 레지스트리에서 가져오므로 영어로 표시됩니다.',
		core: '핵심 설정(.env)',
		coreIntro: '운영자가 `.env`에서 설정하는 값입니다. *선택* = `.env.example`에 주석으로 존재합니다.',
		compose: '런타임 및 Compose',
		ops: '운영자 플래그',
		opsIntro: '운영자가 `.env`에서 설정할 수 있는 추가 `SQ_*` 설정을 영역별로 묶었습니다. 각 플래그는 설명과 허용 값과 함께 `flags/registry.json`에 등록되어 있으며, 이것 없이 추가된 플래그는 테스트에서 빌드를 실패시킵니다.',
		internalH: '내부 튜닝 플래그',
		internal: '엔진은 **{n}**개의 내부 튜닝 플래그(임계값, 타임아웃, 재시도 한도, 배치 크기)도 읽습니다. 이들은 지원되는 설정이 아닙니다. 기본값이 squad-core가 테스트된 값입니다. 각 플래그는 `services/agent/flags/registry.json`에 한 줄 설명이 있으며, 메인테이너가 요청할 때만 변경하세요.',
		cols: ['변수', '기본값', '설명'], colsOps: ['플래그', '값', '설명'], opt: '선택', total: '합계',
		areas: { models: '모델', embeddings: '임베딩', channels: '채널', git: 'Git 호스트', builder: '빌드 및 브라우저 샌드박스', admin: '운영자 계정', security: '보안', observability: '관측성', cost: '비용', extensions: '확장' },
	},
	ja: {
		title: '設定リファレンス',
		desc: 'オペレーターが変更できるすべての設定と、そのデフォルト値・許可される値・説明 — .env.example とフラグレジストリから生成。',
		intro: 'このページは `docs-site/scripts/gen-config.mjs` が `.env.example`、`services/agent/flags/registry.json`、`extra-env.json` から**生成**しています。手動で編集しないでください。説明はレジストリから取得しているため英語です。',
		core: 'コア設定（.env）',
		coreIntro: 'オペレーターが `.env` で設定する項目です。*任意* = `.env.example` にコメントとして記載されています。',
		compose: 'ランタイムと Compose',
		ops: 'オペレーターフラグ',
		opsIntro: 'オペレーターが `.env` で設定できるその他の `SQ_*` 設定を領域ごとにまとめています。各フラグは説明と許可される値とともに `flags/registry.json` に登録されており、それらなしで追加されたフラグはテストでビルドが失敗します。',
		internalH: '内部チューニングフラグ',
		internal: 'エンジンは **{n}** 個の内部チューニングフラグ（しきい値、タイムアウト、リトライ上限、バッチサイズ）も読み取ります。これらはサポート対象の設定ではありません。デフォルト値が squad-core のテストで使われている値です。各フラグには `services/agent/flags/registry.json` に 1 行の説明があります。メンテナーに頼まれた場合にのみ変更してください。',
		cols: ['変数', 'デフォルト', '説明'], colsOps: ['フラグ', '値', '説明'], opt: '任意', total: '合計',
		areas: { models: 'モデル', embeddings: '埋め込み', channels: 'チャネル', git: 'Git ホスト', builder: 'ビルド・ブラウザのサンドボックス', admin: 'オペレーターアカウント', security: 'セキュリティ', observability: 'オブザーバビリティ', cost: 'コスト', extensions: '拡張' },
	},
};
export const LOCALES = Object.keys(T);

function page(lang, data) {
	const t = T[lang];
	// tableOfContents: false → wide reference layout (theme.css): no "On this page" column, the
	// tables use the full width between the sidebar and the window edge.
	let md = '---\ntitle: ' + t.title + '\ndescription: ' + t.desc + '\ntableOfContents: false\n---\n\n';
	md += '{/* GENERATED by docs-site/scripts/gen-config.mjs — do not edit. */}\n\n';
	md += t.intro + '\n\n' + t.total + ': **' + data.total + '** · ' + t.core + ': ' + data.env.length + ' · ' + t.compose + ': ' + data.extra.length + ' · ' + t.ops + ': ' + data.operator.length + '\n\n';
	md += '## ' + t.core + '\n\n' + t.coreIntro + '\n\n';
	for (const s of data.sections) {
		md += '### ' + s.name + '\n\n';
		md += table(s.rows, [
			[t.cols[0], (r) => code(r.name) + (r.optional ? ' <small>' + t.opt + '</small>' : '')],
			[t.cols[1], (r) => code(r.default)],
			[t.cols[2], (r) => esc(r.desc) || '—'],
		]) + '\n';
	}
	md += '## ' + t.compose + '\n\n';
	md += table(data.extra, [[t.cols[0], (r) => code(r.name)], [t.cols[1], (r) => code(r.default)], [t.cols[2], (r) => esc(r.desc)]]) + '\n';
	md += '## ' + t.ops + '\n\n' + t.opsIntro + '\n\n';
	for (const g of data.areas) {
		md += '### ' + (t.areas[g.area] || g.area) + '\n\n';
		md += table(g.rows, [
			[t.colsOps[0], (r) => code(r.name)], [t.colsOps[1], (r) => esc(r.values) || '—'], [t.colsOps[2], (r) => esc(r.desc)],
		]) + '\n';
	}
	md += '## ' + t.internalH + '\n\n' + t.internal.replace('{n}', String(data.internal)) + '\n';
	return md.replaceAll('`', '\u0060');
}

if (import.meta.url === 'file://' + process.argv[1]) {
	const data = build();
	const targets = LOCALES.map((l) => [join(site, 'src/content/docs', l === 'en' ? '' : l, 'reference/configuration.mdx'), page(l, data)]);
	let stale = 0;
	for (const [file, text] of targets) {
		if (process.argv.includes('--check')) {
			if (!existsSync(file) || readFileSync(file, 'utf8') !== text) { console.error('stale: ' + file); stale++; }
		} else { mkdirSync(dirname(file), { recursive: true }); writeFileSync(file, text); }
	}
	if (stale) { console.error('run: node scripts/gen-config.mjs'); process.exit(1); }
	console.log((process.argv.includes('--check') ? 'up to date: ' : 'wrote ') + data.total + ' variables (' + data.env.length + ' core, ' + data.extra.length + ' runtime, ' + data.operator.length + ' operator flags; ' + data.internal + ' internal flags noted)');
}
