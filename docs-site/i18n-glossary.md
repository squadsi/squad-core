# i18n glossary — squad-core docs

Shared terminology for the six documentation locales. Translators (human or assistant) use these
terms so every page in one language says the same thing the same way. `docs-check` enforces the
structural rules below; the terminology itself is reviewed by people.

Locales: `en` (root, default) · `tr` · `ar` · `zh-cn` · `ko` · `ja` — English and Turkish are the
primary languages; Arabic, Simplified Chinese, Korean and Japanese follow at full page parity.

## Never translate

Keep these exactly as in English, in every locale:

- Code blocks (```…```) and inline code (`…`) — commands, output, config, JSON, YAML, diagrams.
- Environment variables (`SQ_*`, `SQUAD_*`, `ADMIN_WEB_TOKEN`, …), CLI commands and flags
  (`bin/squad run --yes`, `python -m tools.first_run check`), file paths, URLs, HTTP routes.
- Frontmatter **keys** (`title`, `description`, `template`, `hero`, …) — only the values are translated.
- MDX component names and props (`<Aside type="caution">`, `<Steps>`, `<Tabs>`, `<TabItem label=…>`
  — a `label`/`title` value may be translated).
- Product and project names: squad-core, Squad, Atlas, Admin UI, Docker Compose, Postgres, Pagefind,
  GitHub, GitLab, Gitea, Ollama, vLLM, LM Studio, OpenAI, Anthropic, DeepSeek, GLM, Kimi, xAI, OpenRouter.
- Verdict words shown by the product: **VERIFIED**, `draft`, `ready for review` when quoted as output.
- Preset ids: `cheapest`, `best`, `all-chinese`, `fully-local`.

## Links

Internal links point to the same locale: `/quickstart/` → `/tr/quickstart/`, `/zh-cn/quickstart/`,
`/ko/quickstart/`, `/ja/quickstart/`, `/ar/quickstart/`. Screenshot paths (`/screens/…`) stay as they are.
Anchors (`#…`) follow the translated heading slug of the target page.

## Terms

| English | Türkçe | العربية | 简体中文 | 한국어 | 日本語 |
|---|---|---|---|---|---|
| request | istek | طلب | 请求 | 요청 | リクエスト |
| plan / spec | plan / şartname (spec) | خطة / مواصفة | 计划 / 规格（spec） | 계획 / 스펙 | 計画 / 仕様（spec） |
| approval / approve | onay / onaylamak | موافقة | 审批 / 批准 | 승인 | 承認 |
| pipeline | işlem hattı (pipeline) | خط المعالجة | 流水线 | 파이프라인 | パイプライン |
| stage | aşama | مرحلة | 阶段 | 단계 | ステージ |
| stage model | aşama modeli | نموذج المرحلة | 阶段模型 | 단계 모델 | ステージモデル |
| todo (plan step) | yapılacak (todo) | مهمة | 待办项（todo） | 할 일(todo) | ToDo |
| acceptance criteria | kabul kriterleri | معايير القبول | 验收标准 | 수락 기준 | 受け入れ基準 |
| branch | dal (branch) | فرع | 分支 | 브랜치 | ブランチ |
| pull request (PR) | çekme isteği (PR) | طلب دمج (PR) | 拉取请求（PR） | 풀 리퀘스트(PR) | プルリクエスト（PR） |
| draft PR | taslak PR | PR مسودة | 草稿 PR | 초안 PR | ドラフト PR |
| verified / verification | doğrulanmış / doğrulama | تم التحقق / التحقق | 已验证 / 验证 | 검증됨 / 검증 | 検証済み / 検証 |
| build + test gate | derleme + test kapısı | بوابة البناء والاختبار | 构建 + 测试关卡 | 빌드 + 테스트 게이트 | ビルド＋テストゲート |
| builder (sandbox) | builder (yalıtılmış ortam) | الـ builder (بيئة معزولة) | builder（沙箱） | 빌더(샌드박스) | ビルダー（サンドボックス） |
| self-hosted | kendi sunucunuzda barındırılan | مستضاف ذاتياً | 自托管 | 셀프 호스팅 | セルフホスト |
| single tenant | tek kiracılı (single tenant) | مستأجر واحد | 单租户 | 단일 테넌트 | シングルテナント |
| project / contract | proje / sözleşme | مشروع / عقد | 项目 / 契约 | 프로젝트 / 계약 | プロジェクト / コントラクト |
| channel | kanal | قناة | 渠道 | 채널 | チャネル |
| provider | sağlayıcı | مزوّد | 提供商 | 프로바이더 | プロバイダー |
| preset | ön ayar (preset) | إعداد مسبق | 预设 | 프리셋 | プリセット |
| capability | yetenek | قدرة | 能力 | 기능(capability) | 機能（capability） |
| fallback chain | yedek zinciri (fallback) | سلسلة بديلة | 回退链 | 폴백 체인 | フォールバックチェーン |
| embeddings / semantic search | gömme (embedding) / anlamsal arama | التضمينات / البحث الدلالي | 向量嵌入 / 语义搜索 | 임베딩 / 시맨틱 검색 | 埋め込み / セマンティック検索 |
| keyword mode | anahtar kelime modu | وضع الكلمات المفتاحية | 关键词模式 | 키워드 모드 | キーワードモード |
| telemetry | telemetri | القياس عن بُعد | 遥测 | 텔레메트리 | テレメトリー |
| kill switch / flag | kapatma anahtarı / bayrak | مفتاح إيقاف / علم | 开关 / 标志 | 킬 스위치 / 플래그 | キルスイッチ / フラグ |
| environment variable | ortam değişkeni | متغير بيئة | 环境变量 | 환경 변수 | 環境変数 |
| repository | depo | مستودع | 仓库 | 저장소 | リポジトリ |
| super-admin | süper yönetici | مشرف أعلى | 超级管理员 | 최고 관리자 | スーパー管理者 |
| benchmark | kıyaslama (benchmark) | قياس الأداء | 基准测试 | 벤치마크 | ベンチマーク |
| licence | lisans | الترخيص | 许可证 | 라이선스 | ライセンス |

## Tone

- **Türkçe:** "siz" form, clear and direct (`çalıştırın`, `ayarlayın`), standard Turkish
  characters (ç ğ ı İ ö ş ü) — never ASCII-folded.
- **简体中文:** concise technical register, full-width punctuation in prose, half-width around code;
  a space between Chinese and Latin words/code is optional but consistent per page (we use none).
- **한국어:** 합니다체 (formal), widely used loanwords (브랜치, 빌드) over forced native terms.
- **日本語:** です・ます調, katakana for established loanwords, full-width punctuation in prose.
- **العربية:** Modern Standard Arabic; code stays LTR inside RTL text.

## Native review

The tr, zh-cn, ko and ja translations were produced with machine assistance and checked
structurally (`docs-check`). They should get a native-speaker review before a public launch —
Turkish first, as a primary language.
