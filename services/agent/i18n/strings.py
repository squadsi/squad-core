"""
Squad — Internationalization (i18n)
Supported languages: ar, en, es, fr, tr, fa, pt, de, zh
"""

SUPPORTED_LANGS = {
    "ar": "العربية 🇸🇦",
    "en": "English 🇬🇧",
    "es": "Español 🇪🇸",
    "fr": "Français 🇫🇷",
    "tr": "Türkçe 🇹🇷",
    "fa": "فارسی 🇮🇷",
    "pt": "Português 🇧🇷",
    "de": "Deutsch 🇩🇪",
    "zh": "中文 🇨🇳",
}

DEFAULT_LANG = "en"

STRINGS = {

    # ── Inbound message acknowledgment ──────────────────────────────────
    # Fires within ~500ms of receiving a message so non-instant
    # responses don't feel ignored. See main.py::_send_ack_async.
    "received_processing": {
        "en": "📥 Got it — taking a look now...",
        "ar": "📥 وصلتني — أبدأ بإلقاء نظرة الآن...",
        "tr": "📥 Aldım — hemen bakıyorum...",
        "es": "📥 Recibido — le echo un vistazo ahora...",
        "fr": "📥 Bien reçu — j'y jette un œil tout de suite...",
        "pt": "📥 Recebido — já vou dar uma olhada...",
        "de": "📥 Hab's — ich schaue es mir gleich an...",
        "fa": "📥 دریافت شد — همین حالا نگاهی می‌اندازم...",
        "zh": "📥 收到了 — 这就看一下...",
    },

    # ── Spec generation progress heartbeats ─────────────────────────────
    # Fired every 10-15s while spec generation is in flight so the user
    # never sits in silence for 30+ seconds. Localized so non-English
    # customers see updates in their own language. See
    # spec_orchestrator::_handle_new_message.
    "progress_reading_code": {
        "en": "🔎 Looking through your projects...",
        "ar": "🔎 أتصفّح مشاريعك...",
        "tr": "🔎 Projelerine göz atıyorum...",
        "es": "🔎 Revisando tus proyectos...",
        "fr": "🔎 Je parcours vos projets...",
        "pt": "🔎 Dando uma olhada nos seus projetos...",
        "de": "🔎 Ich sehe mir deine Projekte an...",
        "fa": "🔎 در حال مرور پروژه‌های شما...",
        "zh": "🔎 正在查看您的项目...",
    },
    # Fast ack fired the moment a parked-gate reply arrives, BEFORE the
    # routing LLM classifies it (which can take 10s+). Keeps the session
    # from ever looking idle while classification runs — the gap that made
    # a user cancel a healthy spec in the 2026-07-04 signup incident.
    "progress_reply_received": {
        "en": "📝 Got it — one moment…",
        "ar": "📝 قرأت رسالتك، لحظة…",
        "tr": "📝 Anladım — bir saniye…",
        "es": "📝 Recibido — un momento…",
        "fr": "📝 Bien reçu — un instant…",
        "pt": "📝 Recebido — um momento…",
        "de": "📝 Verstanden — einen Moment…",
        "fa": "📝 پیام‌تان را دیدم — یک لحظه…",
        "zh": "📝 收到 — 请稍候…",
    },
    "progress_drafting_plan": {
        "en": "✍️ Putting a plan together...",
        "ar": "✍️ أجهّز لك خطة...",
        "tr": "✍️ Bir plan hazırlıyorum...",
        "es": "✍️ Armando un plan...",
        "fr": "✍️ Je prépare un plan...",
        "pt": "✍️ Montando um plano...",
        "de": "✍️ Ich stelle einen Plan zusammen...",
        "fa": "✍️ در حال آماده‌کردن یک برنامه...",
        "zh": "✍️ 正在制定方案...",
    },
    "progress_almost_ready": {
        "en": "🧩 Almost there — finishing the plan...",
        "ar": "🧩 اقتربنا — أُنهي الخطة...",
        "tr": "🧩 Az kaldı — planı bitiriyorum...",
        "es": "🧩 Casi listo — terminando el plan...",
        "fr": "🧩 Presque fini — je termine le plan...",
        "pt": "🧩 Quase lá — finalizando o plano...",
        "de": "🧩 Fast geschafft — ich stelle den Plan fertig...",
        "fa": "🧩 نزدیک شد — برنامه را تمام می‌کنم...",
        "zh": "🧩 快好了 — 正在完成方案...",
    },
    # Continuous heartbeat after the initial 3 progress beats — fired
    # every 30s so the user is never silent for more than ~30s while
    # an unusually long spec gen / orchestrator step is running. Three
    # variants (_still_working, _2, _3) cycle so a long wait never
    # repeats the exact same sentence (see spec_orchestrator
    # `_progress_heartbeat` Phase 2).
    "progress_still_working": {
        "en": "⏳ Still on it — this one's a bit involved...",
        "ar": "⏳ ما زلت أعمل عليها — هذه تحتاج وقتًا أطول قليلًا...",
        "tr": "⏳ Hâlâ üzerinde çalışıyorum — bu biraz kapsamlı...",
        "es": "⏳ Sigo en ello — esta es un poco más compleja...",
        "fr": "⏳ Toujours dessus — celle-ci est un peu plus longue...",
        "pt": "⏳ Ainda nisso — esta é um pouco mais complexa...",
        "de": "⏳ Ich bin noch dran — das ist etwas umfangreicher...",
        "fa": "⏳ هنوز رویش کار می‌کنم — این یکی کمی زمان‌بر است...",
        "zh": "⏳ 还在处理 — 这个稍微复杂一些...",
    },
    "progress_still_working_2": {
        "en": "⏳ Hang tight — still working through it...",
        "ar": "⏳ لحظات — ما زلت أعمل عليها...",
        "tr": "⏳ Birazcık sabır — hâlâ ilerliyorum...",
        "es": "⏳ Un momento — sigo avanzando...",
        "fr": "⏳ Encore un instant — je continue...",
        "pt": "⏳ Só um instante — ainda avançando...",
        "de": "⏳ Einen Moment — ich arbeite weiter daran...",
        "fa": "⏳ کمی صبر — هنوز در حال پیشروی هستم...",
        "zh": "⏳ 请稍候 — 仍在推进中...",
    },
    "progress_still_working_3": {
        "en": "⏳ Nearly there — thanks for your patience...",
        "ar": "⏳ اقتربنا — شكرًا على صبرك...",
        "tr": "⏳ Az kaldı — sabrın için teşekkürler...",
        "es": "⏳ Ya casi — gracias por tu paciencia...",
        "fr": "⏳ Bientôt fini — merci de votre patience...",
        "pt": "⏳ Quase lá — obrigado pela paciência...",
        "de": "⏳ Fast fertig — danke für deine Geduld...",
        "fa": "⏳ نزدیک شد — ممنون از صبرتان...",
        "zh": "⏳ 就快好了 — 感谢您的耐心...",
    },

    # ── Failure notifications (proactive — never let the user wait
    # in the dark thinking the system died) ─────────────────────────────

    # Prefix the orchestrator emits ABOVE the sentinel's own reason text
    # whenever spec_gen returns a parsed.error explanation. Pre-2026-05-23
    # this key was missing → spec_orchestrator.py:1654 always fell back
    # to the English default. Add full coverage so non-English customers
    # see the prefix in their language.
    "spec_failed_prefix": {
        "en": "⚠️ I couldn't build the spec yet. Here's what's missing:",
        "ar": "⚠️ ما قدرت أحضّر الخطة بعد. هذا اللي ناقص:",
        "tr": "⚠️ Spec'i henüz hazırlayamadım. Eksik olan:",
        "es": "⚠️ Aún no pude armar el plan. Esto es lo que falta:",
        "fr": "⚠️ Je n'ai pas encore pu construire le plan. Voici ce qui manque :",
        "pt": "⚠️ Ainda não consegui montar o plano. Falta isto:",
        "de": "⚠️ Ich konnte den Plan noch nicht erstellen. Folgendes fehlt:",
        "fa": "⚠️ هنوز نتوانستم برنامه را آماده کنم. این چیزی است که کم است:",
        "zh": "⚠️ 我还无法构建方案。这里需要补充：",
    },
    # 2026-05-23 — Example clar_5e38cfa23d8c2604: Sonnet 4.6 produced a
    # valid spec but self-rated 0.82 because it wanted one detail
    # clarified. The system threw the spec away and the customer got
    # the generic "couldn't analyze" copy. With Bug 1c the customer now
    # gets a clarification-request frame — followed by the model's own
    # question (rendered after this prefix). MUCH better UX: the
    # customer answers ONE question and the spec proceeds, instead of
    # retyping a "shorter" version of an already-clear request.
    "error_spec_needs_clarification": {
        "en": "🤔 I have one quick question before I can plan this:",
        "ar": "🤔 عندي سؤال صغير قبل ما أقدر أخطّط:",
        "tr": "🤔 Planlamadan önce küçük bir sorum var:",
        "es": "🤔 Tengo una pregunta rápida antes de planificar:",
        "fr": "🤔 J'ai une petite question avant de planifier :",
        "pt": "🤔 Tenho uma pergunta rápida antes de planejar:",
        "de": "🤔 Eine kurze Frage, bevor ich das plane:",
        "fa": "🤔 یک سؤال کوتاه قبل از برنامه‌ریزی دارم:",
        "zh": "🤔 在规划之前我有一个小问题：",
    },

    # ── Clarification gate header/footer ─────────────────────────────────
    # Wrap the LLM-generated clarifying questions in clarification/gate.py
    # `format_question_message`. Previously hardcoded ar/en only there;
    # moved here for full 9-language coverage. The questions themselves
    # are generated in the user's language upstream.
    "clarification_header": {
        "en": "🤔 Quick question to get this right:",
        "ar": "🤔 سؤال سريع حتى أنفّذ طلبك بالشكل الصحيح:",
        "tr": "🤔 Bunu doğru yapmak için kısa bir soru:",
        "es": "🤔 Una pregunta rápida para hacerlo bien:",
        "fr": "🤔 Une petite question pour bien faire les choses :",
        "pt": "🤔 Uma pergunta rápida para acertar nisto:",
        "de": "🤔 Eine kurze Frage, damit es passt:",
        "fa": "🤔 یک سؤال کوتاه تا درست انجامش دهیم:",
        "zh": "🤔 一个小问题，确保我做对：",
    },
    "clarification_footer": {
        "en": "_Answer once and I'll take it from there._",
        "ar": "_يكفي جواب قصير، وأنا سأكمل الباقي._",
        "tr": "_Bir kez cevapla, gerisini ben hallederim._",
        "es": "_Respóndelo una vez y yo sigo desde ahí._",
        "fr": "_Répondez une fois et je m'occupe du reste._",
        "pt": "_Responda uma vez e eu cuido do resto._",
        "de": "_Einmal antworten, den Rest übernehme ich._",
        "fa": "_یک بار پاسخ بده، بقیه‌اش با من._",
        "zh": "_回答一次，剩下的交给我。_",
    },

    # ── Bug-report bypass banner (2026-06-02) ────────────────────────
    # Prepended to the spec card when spec_gen's bug-report bypass
    # shipped a sub-confidence spec. The trigger is the model's
    # self-rated confidence falling below the gate — the CAUSE could
    # be Atlas links still backfilling OR the model just hedging on
    # an unfamiliar code area. Older copy ("Atlas links are still
    # being built") asserted a specific cause we can't verify in this
    # path — replaced 2026-06-04 with a cause-agnostic ask: "please
    # verify the project/file choices before approving." Triggered
    # by feedback_bug_reports_are_fixes rule.
    "low_atlas_grounding_banner": {
        "en": "⚠️ I'm not fully sure about which project and files this fix belongs in. The spec below is my best read of your bug report — please double-check the project + files I picked before approving.",
        "ar": "⚠️ لست متأكدًا تمامًا من المشروع والملفات التي يخص هذا الإصلاح. الخطة أدناه هي أفضل قراءة لتقرير الخطأ — يرجى التحقق من المشروع والملفات المختارة قبل الموافقة.",
        "tr": "⚠️ Bu düzeltmenin hangi projeye ve dosyalara ait olduğundan tam emin değilim. Aşağıdaki spec, hata raporunuzun en iyi okumam — onaylamadan önce seçtiğim proje ve dosyaları gözden geçirin.",
        "es": "⚠️ No estoy completamente seguro de a qué proyecto y archivos pertenece este fix. La spec a continuación es mi mejor lectura de tu reporte de bug — verifica el proyecto y archivos elegidos antes de aprobar.",
        "fr": "⚠️ Je ne suis pas totalement sûr du projet et des fichiers concernés par ce correctif. La spec ci-dessous est ma meilleure lecture de votre rapport de bug — vérifiez le projet et les fichiers choisis avant d'approuver.",
        "pt": "⚠️ Não tenho certeza total sobre qual projeto e arquivos este fix pertence. A spec abaixo é minha melhor leitura do seu relatório de bug — verifique o projeto e arquivos escolhidos antes de aprovar.",
        "de": "⚠️ Ich bin mir nicht ganz sicher, zu welchem Projekt und welchen Dateien dieser Fix gehört. Die Spec unten ist meine beste Auslegung Ihres Fehlerberichts — prüfen Sie das ausgewählte Projekt und die Dateien vor der Freigabe.",
        "fa": "⚠️ کاملاً مطمئن نیستم این فیکس به کدام پروژه و فایل‌ها تعلق دارد. spec زیر بهترین قرائت من از گزارش خطای شماست — لطفاً پروژه و فایل‌های انتخاب‌شده را قبل از تأیید بررسی کنید.",
        "zh": "⚠️ 我不完全确定此修复属于哪个项目和文件。以下规范是我对你的 bug 报告的最佳解读 — 请在批准前确认所选项目和文件。",
    },
    # INTERNAL failure (provider/parse/crash) — honest temporary-problem wording.
    # 2026-10-21 (sid 49a4f579): the old copy told the customer to "send a
    # shorter version", blaming input that was never too long. Input-length
    # advice lives only in the keys whose failure IS length-related.
    "error_spec_failed": {
        "en": "⚠️ Something went wrong on our side while preparing the plan — this is a temporary problem, not your request. Please try again in a few minutes.",
        "ar": "⚠️ صار عندنا خلل مؤقت أثناء تجهيز الخطة — المشكلة من جهتنا مو من طلبك. جرّب مرة ثانية بعد دقائق.",
        "tr": "⚠️ Plan hazırlanırken bizim tarafımızda bir sorun oluştu — bu geçici bir sorun, isteğinizle ilgili değil. Lütfen birkaç dakika sonra tekrar deneyin.",
        "es": "⚠️ Algo falló de nuestro lado al preparar el plan — es un problema temporal, no de tu solicitud. Vuelve a intentarlo en unos minutos.",
        "fr": "⚠️ Un problème est survenu de notre côté pendant la préparation du plan — c'est temporaire, pas lié à votre demande. Réessayez dans quelques minutes.",
        "pt": "⚠️ Algo deu errado do nosso lado ao preparar o plano — é um problema temporário, não do seu pedido. Tente novamente em alguns minutos.",
        "de": "⚠️ Bei uns ist beim Erstellen des Plans etwas schiefgelaufen — ein vorübergehendes Problem, nicht Ihre Anfrage. Bitte in ein paar Minuten erneut versuchen.",
        "fa": "⚠️ هنگام آماده‌سازی برنامه مشکلی از سمت ما پیش آمد — این مشکل موقتی است و به درخواست شما مربوط نیست. لطفاً چند دقیقه دیگر دوباره امتحان کنید.",
        "zh": "⚠️ 我们这边在准备方案时出了点问题 — 这是临时问题，与您的请求无关。请几分钟后重试。",
    },
    # Clarification could not be sent (phantom/unsafe question) — honest ask.
    "error_spec_needs_detail": {
        "en": "🤔 I need a bit more detail to plan this precisely — could you name the exact page/feature or rephrase it, and I'll get right on it?",
        "ar": "🤔 ناقصني تفصيل صغير لأخطّط بدقة — ممكن تحددلي الصفحة أو الميزة بالضبط، أو توضّح المطلوب بطريقة ثانية، وببلّش فوراً؟",
    },
    # Grounded-clarification FALLBACK questions (used when discovery/spec_gen
    # produced no usable question of its own). These are real, answerable
    # questions — NOT the error_spec_needs_clarification preamble, which a
    # past bug used here: that key resolves, so its string shadowed the
    # intended fallback and the customer got a non-question. en+ar authored;
    # other langs fall back to en via _localize.
    "clarify_no_specific_change": {
        "en": "🤔 I couldn't pin down a specific change to make from that. Could you tell me what to build or fix, and where?",
        "ar": "🤔 ما قدرت أحدّد تغيير معيّن من طلبك. ممكن تقللي شو بدّك أبني أو أصلّح، ووين بالضبط؟",
    },
    "clarify_confirm_change": {
        "en": "🤔 I drafted a plan but need one detail to finalize it — could you confirm exactly what should change?",
        "ar": "🤔 جهّزت خطة بس ناقصني تفصيل واحد لأثبّتها — ممكن تأكّدلي شو بالضبط لازم يتغيّر؟",
    },
    # User replied with a cancel intent to a clarification question —
    # confirm loudly (silence here read as "Cancel did nothing").
    "clarify_cancelled": {
        "en": "👍 Cancelled — nothing was started. Send a new request whenever you're ready.",
        "ar": "👍 تم الإلغاء — ما بلّشنا بشي. ابعت طلب جديد وقت ما تكون جاهز.",
        "tr": "👍 İptal edildi — hiçbir şey başlatılmadı. Hazır olduğunuzda yeni bir istek gönderin.",
        "es": "👍 Cancelado — no se inició nada. Envía una nueva solicitud cuando quieras.",
    },
    # Spec_gen returned non-empty raw text but our parsers couldn't
    # extract valid JSON (truncation, prose-wrapped, etc.). Customer-
    # actionable hint: usually splitting helps because each split spec
    # gen call has more output budget.
    "error_spec_unparseable": {
        "en": "⚠️ The model returned an unexpected format and we couldn't read its plan. Try splitting your request into a few smaller, more specific changes.",
        "ar": "⚠️ النموذج رجّع تنسيق غير متوقع وما قدرنا نقرأ خطته. جرّب تقسيم طلبك إلى تغييرات أصغر وأوضح.",
        "tr": "⚠️ Model beklenmeyen bir biçim döndürdü ve planı okuyamadık. İsteğinizi daha küçük, daha belirli birkaç parçaya bölmeyi deneyin.",
        "es": "⚠️ El modelo devolvió un formato inesperado y no pudimos leer su plan. Divide tu solicitud en cambios más pequeños y específicos.",
        "fr": "⚠️ Le modèle a retourné un format inattendu et nous n'avons pas pu lire son plan. Divisez votre demande en changements plus petits et plus précis.",
        "pt": "⚠️ O modelo retornou um formato inesperado e não conseguimos ler o plano. Divida sua solicitação em mudanças menores e mais específicas.",
        "de": "⚠️ Das Modell hat ein unerwartetes Format zurückgegeben. Teilen Sie Ihre Anfrage in kleinere, spezifischere Änderungen auf.",
        "fa": "⚠️ مدل قالبی غیرمنتظره برگرداند و نتوانستیم برنامه را بخوانیم. درخواست خود را به چند تغییر کوچک‌تر و مشخص‌تر تقسیم کنید.",
        "zh": "⚠️ 模型返回了意外格式，我们无法读取计划。请将请求拆分为更小、更具体的更改。",
    },
    # Spec_gen ran but the validator rejected the structure (missing
    # edit_project_ids, unknown project, etc.). Customer should clarify
    # which project(s) need changes.
    "error_spec_schema_invalid": {
        "en": "⚠️ I couldn't structure your request into actionable changes. Could you specify which project(s) need editing — and what should change in each?",
        "ar": "⚠️ ما قدرت أحوّل طلبك لخطوات تنفيذ. ممكن تحدد أي مشروع/مشاريع لازم نعدّل عليها وش المطلوب بالضبط؟",
        "tr": "⚠️ İsteğinizi uygulanabilir değişikliklere dönüştüremedim. Hangi proje(lerin) düzenlenmesi gerektiğini ve her birinde ne değişmesi gerektiğini belirtir misiniz?",
        "es": "⚠️ No pude estructurar tu solicitud en cambios accionables. ¿Puedes especificar qué proyecto(s) necesitan edición y qué debe cambiar en cada uno?",
        "fr": "⚠️ Je n'ai pas pu structurer votre demande en changements actionnables. Pouvez-vous préciser quel(s) projet(s) doivent être modifiés et ce qui doit changer dans chacun ?",
        "pt": "⚠️ Não consegui estruturar seu pedido em mudanças acionáveis. Pode especificar quais projeto(s) precisam de edição e o que deve mudar em cada um?",
        "de": "⚠️ Ich konnte Ihre Anfrage nicht in umsetzbare Änderungen strukturieren. Welche Projekte müssen bearbeitet werden und was soll sich jeweils ändern?",
        "fa": "⚠️ نتوانستم درخواست شما را به تغییرات قابل‌اجرا تبدیل کنم. می‌توانید مشخص کنید کدام پروژه(ها) باید ویرایش شود و چه تغییری در هر کدام لازم است؟",
        "zh": "⚠️ 无法将您的请求转化为可执行的更改。请指定需要修改的项目以及每个项目应该改什么。",
    },
    # Bug-gate hard-reject — bug detected, but LLM couldn't pin down
    # a concrete fix even after corrective re-prompt. Ask the customer
    # to point at the file / page / feature.
    "error_spec_bug_unclear": {
        "en": "⚠️ I can see you reported a problem, but I couldn't pin down a concrete fix from your message alone. Could you tell me which page, screen, or file is involved — and what you expected to happen vs what actually happened?",
        "ar": "⚠️ شفت إنك تبلّغ عن مشكلة، بس ما قدرت أحدد إصلاح ملموس من رسالتك لحالها. ممكن تقول لي أي صفحة / شاشة / ملف فيها المشكلة — وش كنت تتوقع يصير، ووش اللي صار فعلاً؟",
    },
    # Bedrock / litellm rate-limit or throttling.
    "error_spec_busy": {
        "en": "⚠️ The model is busy right now. Please retry in a moment.",
        "ar": "⚠️ النموذج مشغول حالياً. حاول مرة ثانية بعد لحظات.",
        "tr": "⚠️ Model şu anda meşgul. Lütfen biraz sonra tekrar deneyin.",
        "es": "⚠️ El modelo está ocupado ahora. Vuelve a intentarlo en un momento.",
        "fr": "⚠️ Le modèle est occupé. Veuillez réessayer dans un instant.",
        "pt": "⚠️ O modelo está ocupado agora. Tente novamente em instantes.",
        "de": "⚠️ Das Modell ist gerade ausgelastet. Bitte versuchen Sie es gleich erneut.",
        "fa": "⚠️ مدل در حال حاضر مشغول است. لطفاً لحظه‌ای دیگر دوباره امتحان کنید.",
        "zh": "⚠️ 模型当前繁忙，请稍后重试。",
    },
    # AccessDeniedException, invalid model identifier — config issue,
    # not a customer issue. Don't promise retry will help; tell them
    # the team is on it.
    "error_spec_model_config": {
        "en": "⚠️ A model configuration issue prevented this request. The team has been notified — no need to retry yet.",
        "ar": "⚠️ في مشكلة بإعدادات النموذج عطّلت طلبك. الفريق صار عنده تنبيه — مو محتاج تعيد المحاولة الحين.",
        "tr": "⚠️ Bir model yapılandırma sorunu bu isteği engelledi. Ekip bilgilendirildi — şimdilik tekrar denemeye gerek yok.",
        "es": "⚠️ Un problema de configuración del modelo impidió esta solicitud. El equipo ha sido notificado — no es necesario reintentar aún.",
        "fr": "⚠️ Un problème de configuration du modèle a bloqué cette demande. L'équipe a été notifiée — pas besoin de réessayer pour l'instant.",
        "pt": "⚠️ Um problema de configuração do modelo impediu esta solicitação. A equipe foi notificada — não precisa tentar novamente ainda.",
        "de": "⚠️ Ein Modellkonfigurationsproblem hat diese Anfrage verhindert. Das Team wurde benachrichtigt — kein erneuter Versuch nötig.",
        "fa": "⚠️ مشکلی در پیکربندی مدل از انجام این درخواست جلوگیری کرد. تیم مطلع شده — فعلاً نیازی به تلاش مجدد نیست.",
        "zh": "⚠️ 模型配置问题阻止了此请求。团队已收到通知 — 暂不需要重试。",
    },
    "error_spec_timeout": {
        "en": "⏱️ This request is taking longer than usual. We're still trying — but if you don't see a result in a minute, please send a shorter version of your task.",
        "ar": "⏱️ الطلب آخذ وقت أطول من المعتاد. ما زلنا نحاول — وإذا ما وصلتك النتيجة بعد دقيقة، أرسل النص أقصر.",
        "tr": "⏱️ Bu istek normalden uzun sürüyor. Hâlâ deniyoruz — bir dakika içinde sonuç gelmezse daha kısa bir istek gönderin.",
        "es": "⏱️ Esta solicitud está tardando más de lo habitual. Seguimos intentando — si no ves un resultado en un minuto, envía una versión más corta.",
        "fr": "⏱️ Cette demande prend plus de temps que d'habitude. Nous essayons toujours — si rien dans une minute, envoyez une version plus courte.",
        "pt": "⏱️ Esta solicitação está demorando mais que o normal. Ainda tentando — se nada em um minuto, envie uma versão mais curta.",
        "de": "⏱️ Diese Anfrage dauert länger als üblich. Wir versuchen weiterhin — falls in einer Minute kein Ergebnis, kürzere Anfrage senden.",
        "fa": "⏱️ این درخواست بیشتر از حد معمول طول می‌کشد. هنوز در حال تلاش — اگر یک دقیقه دیگر نتیجه نگرفتید، درخواست کوتاه‌تری بفرستید.",
        "zh": "⏱️ 此请求比平常耗时更长。仍在处理 — 一分钟内未见结果，请发送较短请求。",
    },
    # Orphaned approval — user typed ✅/❌ but their last task already
    # closed (expired, completed, cancelled). Don't feed the bare emoji
    # to spec_generator — it would invent a "task" out of nothing.
    "orphan_approval_no_session": {
        "en": "ℹ️ No active task to approve or cancel. Send a new request when you're ready.",
        "ar": "ℹ️ ما عندك مهمة شغّالة الآن. أرسل طلب جديد لما تكون جاهز.",
        "tr": "ℹ️ Onaylanacak veya iptal edilecek aktif görev yok. Hazır olduğunuzda yeni bir istek gönderin.",
        "es": "ℹ️ No hay tarea activa para aprobar o cancelar. Envía una nueva solicitud cuando estés listo.",
        "fr": "ℹ️ Aucune tâche active à approuver ou annuler. Envoyez une nouvelle demande quand vous êtes prêt.",
        "pt": "ℹ️ Nenhuma tarefa ativa para aprovar ou cancelar. Envie uma nova solicitação quando estiver pronto.",
        "de": "ℹ️ Keine aktive Aufgabe zum Genehmigen oder Abbrechen. Senden Sie eine neue Anfrage, wenn Sie bereit sind.",
        "fa": "ℹ️ هیچ وظیفه فعالی برای تأیید یا لغو وجود ندارد. وقتی آماده شدید، درخواست جدیدی بفرستید.",
        "zh": "ℹ️ 没有要批准或取消的活动任务。准备好后请发送新请求。",
    },

    # ── No projects ─────────────────────────────────────────────────────
    "working_on_it": {
        "ar": "⏳ *جاري تحليل الكود وتنفيذ الطلب...*\n_{project}_\n\nهذا قد يأخذ دقيقة أو دقيقتين ⚡",
        "en": "⏳ *Analyzing code and working on your request...*\n_{project}_\n\nThis may take a minute or two ⚡",
        "tr": "⏳ *Kod analiz ediliyor...*\n_{project}_\n\nBu bir iki dakika sürebilir ⚡",
        "fr": "⏳ *Analyse du code en cours...*\n_{project}_\n\nCela peut prendre une à deux minutes ⚡",
        "es": "⏳ *Analizando el código...*\n_{project}_\n\nEsto puede tardar uno o dos minutos ⚡",
        "de": "⏳ *Code wird analysiert...*\n_{project}_\n\nDies kann ein bis zwei Minuten dauern ⚡",
        "pt": "⏳ *Analisando o código...*\n_{project}_\n\nIsso pode levar um ou dois minutos ⚡",
        "fa": "⏳ *در حال تحلیل کد...*\n_{project}_\n\nممکن است یک یا دو دقیقه طول بکشد ⚡",
        "zh": "⏳ *正在分析代码...*\n_{project}_\n\n这可能需要一两分钟 ⚡",
    },

    # ── Execution / approval handoff ─────────────────────────────────────
    # These fire AFTER the customer approves, when work starts. They go
    # out via direct wa_send (NOT through the outbound translate layer),
    # so they MUST be localized by key here. One consistent voice; ⚙️ is
    # reserved for "executing" (planning uses 🧩 — see progress_* above).
    # Spec-gen enqueued (spec_orchestrator) — the request is being planned.
    # 2026-11-03: was a key with no entry → English for every reader.
    "spec_processing_ack": {
        "en": "✅ Got it — drafting your plan now. I'll send it here shortly.",
        "ar": "✅ وصلني — عم جهّز خطتك هلّق، وبتوصلك هون بعد شوي.",
    },

    "executing_changes": {
        "en": "⚙️ Approved — making the changes now...",
        "ar": "⚙️ تمت الموافقة — أبدأ بالتنفيذ الآن...",
        "tr": "⚙️ Onaylandı — değişiklikleri şimdi yapıyorum...",
        "es": "⚙️ Aprobado — aplicando los cambios ahora...",
        "fr": "⚙️ Approuvé — j'effectue les changements maintenant...",
        "pt": "⚙️ Aprovado — fazendo as alterações agora...",
        "de": "⚙️ Genehmigt — ich nehme die Änderungen jetzt vor...",
        "fa": "⚙️ تأیید شد — همین حالا تغییرات را اعمال می‌کنم...",
        "zh": "⚙️ 已批准 — 正在进行更改...",
    },
    "executing_project": {
        "en": "⚙️ Working on *{project}* now...",
        "ar": "⚙️ أعمل على *{project}* الآن...",
        "tr": "⚙️ Şimdi *{project}* üzerinde çalışıyorum...",
        "es": "⚙️ Trabajando en *{project}* ahora...",
        "fr": "⚙️ Je travaille sur *{project}* maintenant...",
        "pt": "⚙️ Trabalhando em *{project}* agora...",
        "de": "⚙️ Ich arbeite jetzt an *{project}*...",
        "fa": "⚙️ همین حالا روی *{project}* کار می‌کنم...",
        "zh": "⚙️ 正在处理 *{project}*...",
    },
    "reanalyzing_correction": {
        "en": "🔄 Thanks — taking another look with your note...",
        "ar": "🔄 شكرًا — أراجع من جديد مع ملاحظتك...",
        "tr": "🔄 Teşekkürler — notunla tekrar bakıyorum...",
        "es": "🔄 Gracias — lo reviso de nuevo con tu nota...",
        "fr": "🔄 Merci — je reprends avec votre remarque...",
        "pt": "🔄 Obrigado — revendo com a sua observação...",
        "de": "🔄 Danke — ich schaue es mit deinem Hinweis nochmal an...",
        "fa": "🔄 ممنون — با توضیح شما دوباره بررسی می‌کنم...",
        "zh": "🔄 谢谢 — 我会结合您的说明再看一遍...",
    },
    "revising_spec": {
        "en": "📝 Updating the plan...",
        "ar": "📝 أُحدّث الخطة...",
        "tr": "📝 Planı güncelliyorum...",
        "es": "📝 Actualizando el plan...",
        "fr": "📝 Je mets à jour le plan...",
        "pt": "📝 Atualizando o plano...",
        "de": "📝 Ich aktualisiere den Plan...",
        "fa": "📝 در حال به‌روزرسانی برنامه...",
        "zh": "📝 正在更新方案...",
    },
    "analysis_started_projects": {
        "en": "⚙️ Started on {count} projects — this may take a couple of minutes...",
        "ar": "⚙️ بدأت العمل على {count} مشاريع — قد يأخذ هذا بضع دقائق...",
        "tr": "⚙️ {count} proje üzerinde başladım — bu birkaç dakika sürebilir...",
        "es": "⚙️ Empecé con {count} proyectos — esto puede tardar unos minutos...",
        "fr": "⚙️ J'ai démarré sur {count} projets — cela peut prendre quelques minutes...",
        "pt": "⚙️ Comecei em {count} projetos — isso pode levar alguns minutos...",
        "de": "⚙️ Ich habe mit {count} Projekten begonnen — das kann ein paar Minuten dauern...",
        "fa": "⚙️ کار روی {count} پروژه را شروع کردم — ممکن است چند دقیقه طول بکشد...",
        "zh": "⚙️ 已开始处理 {count} 个项目 — 这可能需要几分钟...",
    },

    # ── /analyze + /build commands ───────────────────────────────────────
    # Sent via direct wa_send / CommandResult (NOT the outbound translator)
    # → localized by key here. `{ref}` = analysis ref code (AN-XXXXXX).
    "analyze_usage": {
        "en": "Usage: /analyze <what should I look into?>",
        "ar": "الاستخدام: /analyze <ما الذي تريد أن أبحث فيه؟>",
        "tr": "Kullanım: /analyze <neyi incelememi istersin?>",
        "es": "Uso: /analyze <¿qué quieres que investigue?>",
        "fr": "Utilisation : /analyze <que dois-je examiner ?>",
        "pt": "Uso: /analyze <o que devo investigar?>",
        "de": "Verwendung: /analyze <was soll ich untersuchen?>",
        "fa": "نحوه استفاده: /analyze <چه چیزی را بررسی کنم؟>",
        "zh": "用法：/analyze <你想让我调查什么？>",
    },
    "analyze_started": {
        "en": "🔍 Looking into it — I'll send what I find in a moment…",
        "ar": "🔍 أبحث في الأمر — سأرسل لك ما أجده بعد قليل…",
        "tr": "🔍 İnceliyorum — bulduklarımı birazdan göndereceğim…",
        "es": "🔍 Lo estoy investigando — te envío lo que encuentre en un momento…",
        "fr": "🔍 Je m'en occupe — je vous envoie ce que je trouve dans un instant…",
        "pt": "🔍 Investigando — já envio o que encontrar…",
        "de": "🔍 Ich sehe es mir an — ich schicke dir gleich, was ich finde…",
        "fa": "🔍 در حال بررسی — تا لحظاتی دیگر یافته‌ها را می‌فرستم…",
        "zh": "🔍 正在研究 — 稍后把我的发现发给你…",
    },
    "analyze_failed": {
        "en": "⚠️ I couldn't finish the analysis because of a problem on our side — nothing was changed, and it's logged for our team.",
        "ar": "⚠️ ما قدرت أكمّل التحليل بسبب مشكلة من جهتنا — ما تغيّر شي، وانسجّلت المشكلة عند فريقنا.",
        "tr": "⚠️ Bizim tarafımızdaki bir sorun yüzünden analizi tamamlayamadım — hiçbir şey değiştirilmedi ve ekibimiz için kaydedildi.",
        "es": "⚠️ No pude terminar el análisis por un problema de nuestro lado — no se cambió nada y quedó registrado para nuestro equipo.",
        "fr": "⚠️ Je n'ai pas pu terminer l'analyse à cause d'un problème de notre côté — rien n'a été modifié, et c'est signalé à notre équipe.",
        "pt": "⚠️ Não consegui concluir a análise por um problema do nosso lado — nada foi alterado e ficou registrado para a nossa equipe.",
        "de": "⚠️ Ich konnte die Analyse wegen eines Problems auf unserer Seite nicht abschließen — nichts wurde geändert, und es ist für unser Team protokolliert.",
        "fa": "⚠️ به‌دلیل مشکلی از سمت ما نتوانستم تحلیل را کامل کنم — چیزی تغییر نکرد و برای تیم ما ثبت شد.",
        "zh": "⚠️ 由于我们这边的问题，未能完成分析 — 没有做任何更改，问题已记录给我们的团队。",
    },
    "analyze_saved_footer": {
        "en": "_Saved as `{ref}`. Reply `/build {ref}` to turn it into a PR._",
        "ar": "_تم الحفظ باسم `{ref}`. أرسل `/build {ref}` لتحويله إلى PR._",
        "tr": "_`{ref}` olarak kaydedildi. PR'a dönüştürmek için `/build {ref}` yaz._",
        "es": "_Guardado como `{ref}`. Responde `/build {ref}` para convertirlo en un PR._",
        "fr": "_Enregistré sous `{ref}`. Répondez `/build {ref}` pour en faire une PR._",
        "pt": "_Salvo como `{ref}`. Responda `/build {ref}` para virar um PR._",
        "de": "_Gespeichert als `{ref}`. Antworte `/build {ref}`, um daraus eine PR zu machen._",
        "fa": "_با کد `{ref}` ذخیره شد. برای تبدیل به PR بنویسید `/build {ref}`._",
        "zh": "_已保存为 `{ref}`。回复 `/build {ref}` 即可生成 PR。_",
    },
    # ── /ask (guardrailed Q&A) ──
    "ask_usage": {
        "en": "Usage: /ask <your question about the workspace>",
        "ar": "الاستخدام: /ask <سؤالك عن مساحة العمل>",
        "tr": "Kullanım: /ask <çalışma alanı hakkındaki sorun>",
        "es": "Uso: /ask <tu pregunta sobre el espacio de trabajo>",
        "fr": "Utilisation : /ask <votre question sur l'espace de travail>",
        "pt": "Uso: /ask <sua pergunta sobre o workspace>",
        "de": "Verwendung: /ask <deine Frage zum Workspace>",
        "fa": "نحوه استفاده: /ask <سؤال شما درباره فضای کاری>",
        "zh": "用法：/ask <关于工作区的问题>",
    },
    "ask_started": {
        "en": "💭 Looking into your question — I'll reply in a moment…",
        "ar": "💭 أبحث في سؤالك — سأرد عليك بعد قليل…",
        "tr": "💭 Sorunu inceliyorum — birazdan yanıtlayacağım…",
        "es": "💭 Estoy revisando tu pregunta — te respondo en un momento…",
        "fr": "💭 J'examine votre question — je réponds dans un instant…",
        "pt": "💭 Analisando sua pergunta — respondo já…",
        "de": "💭 Ich sehe mir deine Frage an — ich antworte gleich…",
        "fa": "💭 در حال بررسی سؤال شما — تا لحظاتی دیگر پاسخ می‌دهم…",
        "zh": "💭 正在研究你的问题 — 稍后回复…",
    },
    "ask_failed": {
        "en": "⚠️ Couldn't answer that just now — please try again.",
        "ar": "⚠️ ما قدرت أجيب على سؤالك الآن — جرّب مرة أخرى.",
        "tr": "⚠️ Şu an yanıtlayamadım — lütfen tekrar dene.",
        "es": "⚠️ No pude responder ahora — inténtalo de nuevo.",
        "fr": "⚠️ Je n'ai pas pu répondre — réessayez.",
        "pt": "⚠️ Não consegui responder agora — tente de novo.",
        "de": "⚠️ Ich konnte das gerade nicht beantworten — bitte versuche es erneut.",
        "fa": "⚠️ الان نتوانستم پاسخ دهم — لطفاً دوباره تلاش کنید.",
        "zh": "⚠️ 暂时无法回答 — 请重试。",
    },
    "build_started": {
        "en": "📐 Building from {ref} — I'll send the plan shortly…",
        "ar": "📐 أبني انطلاقًا من {ref} — سأرسل الخطة قريبًا…",
        "tr": "📐 {ref} üzerinden oluşturuyorum — planı birazdan göndereceğim…",
        "es": "📐 Construyendo a partir de {ref} — te envío el plan en breve…",
        "fr": "📐 Je construis à partir de {ref} — je vous envoie le plan sous peu…",
        "pt": "📐 Construindo a partir de {ref} — já envio o plano…",
        "de": "📐 Ich baue auf Basis von {ref} — der Plan kommt gleich…",
        "fa": "📐 در حال ساخت از {ref} — به‌زودی برنامه را می‌فرستم…",
        "zh": "📐 正在基于 {ref} 构建 — 稍后发送方案…",
    },
    "build_analysis_not_found": {
        "en": "⚠️ No saved analysis `{ref}`. Run /analyze first, then /build its code.",
        "ar": "⚠️ ما في تحليل محفوظ باسم `{ref}`. شغّل /analyze أولاً ثم /build برمزه.",
        "tr": "⚠️ `{ref}` adlı kayıtlı analiz yok. Önce /analyze çalıştır, sonra koduyla /build.",
        "es": "⚠️ No hay análisis guardado `{ref}`. Ejecuta /analyze primero y luego /build con su código.",
        "fr": "⚠️ Aucune analyse enregistrée `{ref}`. Lancez /analyze d'abord, puis /build avec son code.",
        "pt": "⚠️ Nenhuma análise salva `{ref}`. Execute /analyze primeiro e depois /build com o código.",
        "de": "⚠️ Keine gespeicherte Analyse `{ref}`. Führe zuerst /analyze aus, dann /build mit dem Code.",
        "fa": "⚠️ تحلیلی با کد `{ref}` ذخیره نشده. ابتدا /analyze را اجرا کنید سپس /build با کدش.",
        "zh": "⚠️ 没有已保存的分析 `{ref}`。请先运行 /analyze，再用其代码 /build。",
    },

    "no_projects": {
        "ar": "⚠️ ما عندك مشاريع مرتبطة. تواصل مع المسؤول.",
        "en": "⚠️ You have no projects assigned. Contact your admin.",
        "es": "⚠️ No tienes proyectos asignados. Contacta al administrador.",
        "fr": "⚠️ Aucun projet assigné. Contactez votre administrateur.",
        "tr": "⚠️ Atanmış proje yok. Yöneticinizle iletişime geçin.",
        "fa": "⚠️ هیچ پروژه‌ای تخصیص داده نشده. با مدیر تماس بگیرید.",
        "pt": "⚠️ Nenhum projeto atribuído. Contacte o administrador.",
        "de": "⚠️ Keine Projekte zugewiesen. Kontaktieren Sie Ihren Admin.",
        "zh": "⚠️ 没有分配的项目。请联系管理员。",
    },

    # ── Choose project ───────────────────────────────────────────────────
    "choose_project": {
        "ar": "📁 *شو المشروع اللي بدك تشتغل عليه؟*",
        "en": "📁 *Which project do you want to work on?*",
        "es": "📁 *¿En qué proyecto quieres trabajar?*",
        "fr": "📁 *Sur quel projet voulez-vous travailler ?*",
        "tr": "📁 *Hangi proje üzerinde çalışmak istiyorsunuz?*",
        "fa": "📁 *می‌خواهید روی کدام پروژه کار کنید؟*",
        "pt": "📁 *Em qual projeto quer trabalhar?*",
        "de": "📁 *An welchem Projekt möchten Sie arbeiten?*",
        "zh": "📁 *您想处理哪个项目？*",
    },

    # ── Project selected ─────────────────────────────────────────────────
    "project_selected": {
        "ar": "✅ مشروع *{name}* — شو المشكلة؟",
        "en": "✅ Project *{name}* — what's the issue?",
        "es": "✅ Proyecto *{name}* — ¿cuál es el problema?",
        "fr": "✅ Projet *{name}* — quel est le problème ?",
        "tr": "✅ Proje *{name}* — sorun nedir?",
        "fa": "✅ پروژه *{name}* — مشکل چیست؟",
        "pt": "✅ Projeto *{name}* — qual é o problema?",
        "de": "✅ Projekt *{name}* — was ist das Problem?",
        "zh": "✅ 项目 *{name}* — 有什么问题？",
    },

    # ── Session reset ────────────────────────────────────────────────────
    "session_reset": {
        "ar": "🔄 تم إعادة الضبط. شو المشروع؟",
        "en": "🔄 Reset done. Which project?",
        "es": "🔄 Restablecido. ¿Qué proyecto?",
        "fr": "🔄 Réinitialisé. Quel projet ?",
        "tr": "🔄 Sıfırlandı. Hangi proje?",
        "fa": "🔄 بازنشانی شد. کدام پروژه؟",
        "pt": "🔄 Redefinido. Qual projeto?",
        "de": "🔄 Zurückgesetzt. Welches Projekt?",
        "zh": "🔄 已重置。哪个项目？",
    },

    # ── Workspace selection ──────────────────────────────────────────────
    "choose_workspace": {
        "ar": "🗂️ *اختار workspace:*",
        "en": "🗂️ *Choose a workspace:*",
        "es": "🗂️ *Elige un workspace:*",
        "fr": "🗂️ *Choisissez un workspace :*",
        "tr": "🗂️ *Bir workspace seçin:*",
        "fa": "🗂️ *یک workspace انتخاب کنید:*",
        "pt": "🗂️ *Escolha um workspace:*",
        "de": "🗂️ *Wähle einen Workspace:*",
        "zh": "🗂️ *选择工作区：*",
    },
    "send_number_only": {
        "ar": "أرسل رقم من القائمة فقط",
        "en": "Send a number from the list only",
        "es": "Envía solo un número de la lista",
        "fr": "Envoyez uniquement un numéro de la liste",
        "tr": "Listeden yalnızca bir numara gönderin",
        "fa": "فقط یک عدد از لیست ارسال کنید",
        "pt": "Envie apenas um número da lista",
        "de": "Sende nur eine Nummer aus der Liste",
        "zh": "仅从列表发送一个数字",
    },
    "no_projects_in_ws": {
        "ar": "📭 ما في مشاريع لك في *{ws_name}*.\n\nأرسل /workspace للتغيير",
        "en": "📭 No projects assigned to you in *{ws_name}*.\n\nSend /workspace to switch",
        "es": "📭 No tienes proyectos en *{ws_name}*.\n\nEnvía /workspace para cambiar",
        "fr": "📭 Aucun projet dans *{ws_name}*.\n\nEnvoyez /workspace pour changer",
        "tr": "📭 *{ws_name}* içinde projeniz yok.\n\n/workspace gönderin",
        "fa": "📭 هیچ پروژه‌ای در *{ws_name}* ندارید.\n\n/workspace ارسال کنید",
        "pt": "📭 Sem projetos em *{ws_name}*.\n\nEnvie /workspace para mudar",
        "de": "📭 Keine Projekte in *{ws_name}*.\n\n/workspace senden",
        "zh": "📭 在 *{ws_name}* 中没有项目。\n\n发送 /workspace 切换",
    },
    "projects_label": {
        "ar": "مشروع",
        "en": "project",
        "es": "proyecto",
        "fr": "projet",
        "tr": "proje",
        "fa": "پروژه",
        "pt": "projeto",
        "de": "Projekt",
        "zh": "项目",
    },

    # ── Project not found ────────────────────────────────────────────────
    "project_not_found": {
        "ar": "⚠️ المشروع غير موجود، تم إعادة ضبط الجلسة.",
        "en": "⚠️ Project not found, session reset.",
        "es": "⚠️ Proyecto no encontrado, sesión restablecida.",
        "fr": "⚠️ Projet introuvable, session réinitialisée.",
        "tr": "⚠️ Proje bulunamadı, oturum sıfırlandı.",
        "fa": "⚠️ پروژه یافت نشد، نشست بازنشانی شد.",
        "pt": "⚠️ Projeto não encontrado, sessão redefinida.",
        "de": "⚠️ Projekt nicht gefunden, Sitzung zurückgesetzt.",
        "zh": "⚠️ 未找到项目，会话已重置。",
    },

    # ── Admin wizard strings ─────────────────────────────────────────────
    "admin_cancelled": {
        "ar": "❌ تم إلغاء العملية",
        "en": "❌ Operation cancelled",
        "es": "❌ Operación cancelada",
        "fr": "❌ Opération annulée",
        "tr": "❌ İşlem iptal edildi",
        "fa": "❌ عملیات لغو شد",
        "pt": "❌ Operação cancelada",
        "de": "❌ Vorgang abgebrochen",
        "zh": "❌ 操作已取消",
    },
    "admin_invalid_number": {
        "ar": "❌ رقم غير صحيح",
        "en": "❌ Invalid number",
        "es": "❌ Número inválido",
        "fr": "❌ Numéro invalide",
        "tr": "❌ Geçersiz numara",
        "fa": "❌ عدد نامعتبر",
        "pt": "❌ Número inválido",
        "de": "❌ Ungültige Nummer",
        "zh": "❌ 无效数字",
    },
    "admin_invalid_number_retry": {
        "ar": "❌ رقم غير صحيح، حاول مرة ثانية",
        "en": "❌ Invalid number, try again",
        "es": "❌ Número inválido, intenta de nuevo",
        "fr": "❌ Numéro invalide, réessayez",
        "tr": "❌ Geçersiz numara, tekrar deneyin",
        "fa": "❌ عدد نامعتبر، دوباره امتحان کنید",
        "pt": "❌ Número inválido, tente novamente",
        "de": "❌ Ungültige Nummer, erneut versuchen",
        "zh": "❌ 无效数字，请重试",
    },
    "admin_wizard_error": {
        "ar": "❌ حصل خطأ في الـ wizard، حاول مرة ثانية",
        "en": "❌ Wizard error, please try again",
        "es": "❌ Error en el asistente, intenta de nuevo",
        "fr": "❌ Erreur dans l'assistant, réessayez",
        "tr": "❌ Sihirbaz hatası, tekrar deneyin",
        "fa": "❌ خطای wizard، دوباره امتحان کنید",
        "pt": "❌ Erro no assistente, tente novamente",
        "de": "❌ Wizard-Fehler, bitte erneut versuchen",
        "zh": "❌ 向导出错，请重试",
    },
    "admin_no_workspaces": {
        "ar": "❌ ما في workspaces",
        "en": "❌ No workspaces found",
        "es": "❌ No hay workspaces",
        "fr": "❌ Aucun workspace",
        "tr": "❌ Workspace bulunamadı",
        "fa": "❌ هیچ workspace‌ای وجود ندارد",
        "pt": "❌ Nenhum workspace encontrado",
        "de": "❌ Keine Workspaces gefunden",
        "zh": "❌ 未找到工作区",
    },
    "admin_no_projects": {
        "ar": "❌ ما في مشاريع",
        "en": "❌ No projects found",
        "es": "❌ No hay proyectos",
        "fr": "❌ Aucun projet",
        "tr": "❌ Proje bulunamadı",
        "fa": "❌ هیچ پروژه‌ای وجود ندارد",
        "pt": "❌ Nenhum projeto encontrado",
        "de": "❌ Keine Projekte gefunden",
        "zh": "❌ 未找到项目",
    },
    "admin_add_workspace_prompt": {
        "ar": "🗂️ إنشاء Workspace جديد\n\nشو اسم الـ workspace؟ (مثل: `Acme` أو `Startup`)",
        "en": "🗂️ Create new Workspace\n\nWhat's the workspace name? (e.g. `Acme` or `Startup`)",
        "es": "🗂️ Crear nuevo Workspace\n\n¿Nombre del workspace? (ej: `Acme` o `Startup`)",
        "fr": "🗂️ Créer un nouveau Workspace\n\nNom du workspace ? (ex: `Acme` ou `Startup`)",
        "tr": "🗂️ Yeni Workspace oluştur\n\nWorkspace adı? (örn: `Acme` veya `Startup`)",
        "fa": "🗂️ ایجاد Workspace جدید\n\nنام workspace چیست؟ (مثل: `Acme` یا `Startup`)",
        "pt": "🗂️ Criar novo Workspace\n\nQual o nome do workspace? (ex: `Acme` ou `Startup`)",
        "de": "🗂️ Neuen Workspace erstellen\n\nWie heißt der Workspace? (z.B. `Acme` oder `Startup`)",
        "zh": "🗂️ 创建新工作区\n\n工作区名称？（例如：`Acme` 或 `Startup`）",
    },
    "admin_delete_workspace_prompt": {
        "ar": "🗑️ احذف أي workspace؟",
        "en": "🗑️ Delete which workspace?",
        "es": "🗑️ ¿Qué workspace eliminar?",
        "fr": "🗑️ Quel workspace supprimer ?",
        "tr": "🗑️ Hangi workspace silinsin?",
        "fa": "🗑️ کدام workspace حذف شود؟",
        "pt": "🗑️ Qual workspace excluir?",
        "de": "🗑️ Welchen Workspace löschen?",
        "zh": "🗑️ 删除哪个工作区？",
    },
    "admin_add_project_prompt": {
        "ar": "📁 إنشاء مشروع جديد\n\nشو اسم المشروع؟ (مثل: `My App`)",
        "en": "📁 Create new project\n\nWhat's the project name? (e.g. `My App`)",
        "es": "📁 Crear nuevo proyecto\n\n¿Nombre del proyecto? (ej: `My App`)",
        "fr": "📁 Créer un nouveau projet\n\nNom du projet ? (ex: `My App`)",
        "tr": "📁 Yeni proje oluştur\n\nProje adı? (örn: `My App`)",
        "fa": "📁 ایجاد پروژه جدید\n\nنام پروژه چیست؟ (مثل: `My App`)",
        "pt": "📁 Criar novo projeto\n\nQual o nome do projeto? (ex: `My App`)",
        "de": "📁 Neues Projekt erstellen\n\nWie heißt das Projekt? (z.B. `My App`)",
        "zh": "📁 创建新项目\n\n项目名称？（例如：`My App`）",
    },
    "admin_delete_project_prompt": {
        "ar": "🗑️ احذف أي مشروع؟",
        "en": "🗑️ Delete which project?",
        "es": "🗑️ ¿Qué proyecto eliminar?",
        "fr": "🗑️ Quel projet supprimer ?",
        "tr": "🗑️ Hangi proje silinsin?",
        "fa": "🗑️ کدام پروژه حذف شود؟",
        "pt": "🗑️ Qual projeto excluir?",
        "de": "🗑️ Welches Projekt löschen?",
        "zh": "🗑️ 删除哪个项目？",
    },
    "admin_add_user_prompt": {
        "ar": "👤 إضافة مستخدم\n\nشو رقم هاتفه؟ (مع رمز الدولة، مثل: +963xxxxxxx)",
        "en": "👤 Add user\n\nWhat's their phone number? (with country code, e.g. +1xxxxxxxxx)",
        "es": "👤 Agregar usuario\n\n¿Número de teléfono? (con código de país, ej: +1xxxxxxxxx)",
        "fr": "👤 Ajouter un utilisateur\n\nNuméro de téléphone ? (avec indicatif, ex: +33xxxxxxxxx)",
        "tr": "👤 Kullanıcı ekle\n\nTelefon numarası? (ülke koduyla, örn: +90xxxxxxxxx)",
        "fa": "👤 افزودن کاربر\n\nشماره تلفن چیست؟ (با کد کشور، مثل: +98xxxxxxxxx)",
        "pt": "👤 Adicionar usuário\n\nNúmero de telefone? (com código do país, ex: +55xxxxxxxxx)",
        "de": "👤 Benutzer hinzufügen\n\nTelefonnummer? (mit Ländervorwahl, z.B. +49xxxxxxxxx)",
        "zh": "👤 添加用户\n\n电话号码？（含国家代码，例如：+86xxxxxxxxx）",
    },
    "admin_delete_user_prompt": {
        "ar": "🗑️ احذف أي مستخدم؟\n\n{users}\n\nاكتب رقم الهاتف:",
        "en": "🗑️ Delete which user?\n\n{users}\n\nEnter phone number:",
        "es": "🗑️ ¿Qué usuario eliminar?\n\n{users}\n\nIngresa el número:",
        "fr": "🗑️ Quel utilisateur supprimer ?\n\n{users}\n\nEntrez le numéro :",
        "tr": "🗑️ Hangi kullanıcı silinsin?\n\n{users}\n\nTelefon numarası girin:",
        "fa": "🗑️ کدام کاربر حذف شود؟\n\n{users}\n\nشماره تلفن وارد کنید:",
        "pt": "🗑️ Qual usuário excluir?\n\n{users}\n\nDigite o número:",
        "de": "🗑️ Welchen Benutzer löschen?\n\n{users}\n\nTelefonnummer eingeben:",
        "zh": "🗑️ 删除哪个用户？\n\n{users}\n\n输入电话号码：",
    },
    "admin_assign_prompt": {
        "ar": "🔑 تعيين صلاحية\n\nشو رقم هاتف المستخدم؟",
        "en": "🔑 Assign permission\n\nWhat's the user's phone number?",
        "es": "🔑 Asignar permiso\n\n¿Número de teléfono del usuario?",
        "fr": "🔑 Assigner une permission\n\nNuméro du téléphone de l'utilisateur ?",
        "tr": "🔑 İzin ata\n\nKullanıcının telefon numarası?",
        "fa": "🔑 تخصیص مجوز\n\nشماره تلفن کاربر چیست؟",
        "pt": "🔑 Atribuir permissão\n\nNúmero do usuário?",
        "de": "🔑 Berechtigung zuweisen\n\nTelefonnummer des Benutzers?",
        "zh": "🔑 分配权限\n\n用户的电话号码？",
    },
    "admin_unassign_prompt": {
        "ar": "🔓 إلغاء تعيين\n\n{users}\n\nاكتب رقم الهاتف:",
        "en": "🔓 Remove assignment\n\n{users}\n\nEnter phone number:",
        "es": "🔓 Eliminar asignación\n\n{users}\n\nIngresa el número:",
        "fr": "🔓 Supprimer l'assignation\n\n{users}\n\nEntrez le numéro :",
        "tr": "🔓 Atamayı kaldır\n\n{users}\n\nTelefon numarası girin:",
        "fa": "🔓 حذف تخصیص\n\n{users}\n\nشماره تلفن وارد کنید:",
        "pt": "🔓 Remover atribuição\n\n{users}\n\nDigite o número:",
        "de": "🔓 Zuweisung entfernen\n\n{users}\n\nTelefonnummer eingeben:",
        "zh": "🔓 移除分配\n\n{users}\n\n输入电话号码：",
    },
    "admin_set_usage": {
        "ar": "❌ الاستخدام: /set [مفتاح] [قيمة]\nمثال: /set github-token ghp_xxx",
        "en": "❌ Usage: /set [key] [value]\nExample: /set github-token ghp_xxx",
        "es": "❌ Uso: /set [clave] [valor]\nEjemplo: /set github-token ghp_xxx",
        "fr": "❌ Usage : /set [clé] [valeur]\nExemple : /set github-token ghp_xxx",
        "tr": "❌ Kullanım: /set [anahtar] [değer]\nÖrnek: /set github-token ghp_xxx",
        "fa": "❌ استفاده: /set [کلید] [مقدار]\nمثال: /set github-token ghp_xxx",
        "pt": "❌ Uso: /set [chave] [valor]\nExemplo: /set github-token ghp_xxx",
        "de": "❌ Verwendung: /set [Schlüssel] [Wert]\nBeispiel: /set github-token ghp_xxx",
        "zh": "❌ 用法：/set [键] [值]\n例如：/set github-token ghp_xxx",
    },
    "admin_repo_ask": {
        "ar": "هلق أضف الريبوات.\nشو اسم أول ريبو؟ (مثل: `website`) أو اكتب `skip` إذا ما في",
        "en": "Now add repositories.\nFirst repo name? (e.g. `website`) or type `skip` if none",
        "es": "Ahora agrega repositorios.\n¿Nombre del primer repo? (ej: `website`) o escribe `skip`",
        "fr": "Ajoutez les dépôts.\nNom du premier repo ? (ex: `website`) ou tapez `skip`",
        "tr": "Şimdi depolar ekleyin.\nİlk repo adı? (örn: `website`) veya `skip` yazın",
        "fa": "حالا مخازن را اضافه کنید.\nنام اول repo؟ (مثل: `website`) یا `skip` بنویسید",
        "pt": "Agora adicione repositórios.\nNome do primeiro repo? (ex: `website`) ou digite `skip`",
        "de": "Jetzt Repositories hinzufügen.\nErster Repo-Name? (z.B. `website`) oder `skip` eingeben",
        "zh": "现在添加仓库。\n第一个仓库名称？（例如：`website`）或输入 `skip`",
    },
    "admin_repo_url_ask": {
        "ar": "شو مسار الريبو على GitHub؟ (مثل: `org/{repo}`)",
        "en": "What's the GitHub repo path? (e.g. `org/{repo}`)",
        "es": "¿Ruta del repo en GitHub? (ej: `org/{repo}`)",
        "fr": "Chemin du repo GitHub ? (ex: `org/{repo}`)",
        "tr": "GitHub repo yolu? (örn: `org/{repo}`)",
        "fa": "مسیر repo در GitHub چیست؟ (مثل: `org/{repo}`)",
        "pt": "Caminho do repo no GitHub? (ex: `org/{repo}`)",
        "de": "GitHub Repo-Pfad? (z.B. `org/{repo}`)",
        "zh": "GitHub 仓库路径？（例如：`org/{repo}`）",
    },
    "admin_repo_added": {
        "ar": "✅ تمت إضافة `{repo}`\n\nفي ريبو ثاني؟ (اكتب الاسم أو `no`)",
        "en": "✅ Added `{repo}`\n\nAnother repo? (type name or `no`)",
        "es": "✅ Se agregó `{repo}`\n\n¿Otro repo? (escribe el nombre o `no`)",
        "fr": "✅ `{repo}` ajouté\n\nUn autre repo ? (tapez le nom ou `no`)",
        "tr": "✅ `{repo}` eklendi\n\nBaşka repo? (ad veya `no` yazın)",
        "fa": "✅ `{repo}` اضافه شد\n\nrepo دیگری؟ (نام یا `no` بنویسید)",
        "pt": "✅ `{repo}` adicionado\n\nOutro repo? (digite o nome ou `no`)",
        "de": "✅ `{repo}` hinzugefügt\n\nNoch ein Repo? (Name oder `no` eingeben)",
        "zh": "✅ 已添加 `{repo}`\n\n还有仓库吗？（输入名称或 `no`）",
    },
    "admin_tools_ask": {
        "ar": "شو الأدوات المسموحة؟ (اختر الأرقام مفصولة بفواصل)\n\n1. Push\n2. Create PR\n3. Deploy\n4. DB Read\n5. DB Write\n\nمثال: `1,2` أو اكتب `none` للقراءة فقط",
        "en": "Which tools are allowed? (pick numbers, comma-separated)\n\n1. Push\n2. Create PR\n3. Deploy\n4. DB Read\n5. DB Write\n\nExample: `1,2` or type `none` for read-only",
        "es": "¿Qué herramientas están permitidas? (elige números separados por coma)\n\n1. Push\n2. Create PR\n3. Deploy\n4. DB Read\n5. DB Write\n\nEjemplo: `1,2` o escribe `none`",
        "fr": "Quels outils sont autorisés ? (choisissez des numéros séparés par virgule)\n\n1. Push\n2. Create PR\n3. Deploy\n4. DB Read\n5. DB Write\n\nExemple : `1,2` ou tapez `none`",
        "tr": "Hangi araçlara izin var? (virgülle numaralar seçin)\n\n1. Push\n2. Create PR\n3. Deploy\n4. DB Read\n5. DB Write\n\nÖrnek: `1,2` veya `none`",
        "fa": "کدام ابزارها مجاز هستند؟\n\n1. Push\n2. Create PR\n3. Deploy\n4. DB Read\n5. DB Write\n\nمثال: `1,2` یا `none`",
        "pt": "Quais ferramentas são permitidas?\n\n1. Push\n2. Create PR\n3. Deploy\n4. DB Read\n5. DB Write\n\nExemplo: `1,2` ou `none`",
        "de": "Welche Tools sind erlaubt?\n\n1. Push\n2. Create PR\n3. Deploy\n4. DB Read\n5. DB Write\n\nBeispiel: `1,2` oder `none`",
        "zh": "允许哪些工具？\n\n1. Push\n2. Create PR\n3. Deploy\n4. DB Read\n5. DB Write\n\n例如：`1,2` 或输入 `none`",
    },
    "admin_workspace_pick": {
        "ar": "آخر شيء — في أي workspace؟",
        "en": "Last step — which workspace?",
        "es": "Último paso — ¿en qué workspace?",
        "fr": "Dernière étape — dans quel workspace ?",
        "tr": "Son adım — hangi workspace?",
        "fa": "آخرین مرحله — کدام workspace؟",
        "pt": "Último passo — em qual workspace?",
        "de": "Letzter Schritt — welcher Workspace?",
        "zh": "最后一步 — 选择哪个工作区？",
    },
    "admin_move_dest_ask": {
        "ar": "🗂️ *لأي workspace تنقله؟*",
        "en": "🗂️ *Move to which workspace?*",
        "es": "🗂️ *¿A qué workspace moverlo?*",
        "fr": "🗂️ *Vers quel workspace le déplacer ?*",
        "tr": "🗂️ *Hangi workspace'e taşınsın?*",
        "fa": "🗂️ *به کدام workspace منتقل شود؟*",
        "pt": "🗂️ *Para qual workspace mover?*",
        "de": "🗂️ *In welchen Workspace verschieben?*",
        "zh": "🗂️ *移动到哪个工作区？*",
    },
    "admin_new_ws_name_ask": {
        "ar": "🗂️ شو اسم الـ workspace الجديد؟",
        "en": "🗂️ What's the new workspace name?",
        "es": "🗂️ ¿Cuál es el nombre del nuevo workspace?",
        "fr": "🗂️ Quel est le nom du nouveau workspace ?",
        "tr": "🗂️ Yeni workspace'in adı ne?",
        "fa": "🗂️ نام workspace جدید چیست؟",
        "pt": "🗂️ Qual o nome do novo workspace?",
        "de": "🗂️ Wie heißt der neue Workspace?",
        "zh": "🗂️ 新工作区叫什么名字？",
    },
    "admin_user_name_ask": {
        "ar": "شو اسمه؟",
        "en": "What's their name?",
        "es": "¿Cuál es su nombre?",
        "fr": "Quel est son nom ?",
        "tr": "Adı ne?",
        "fa": "نامشان چیست؟",
        "pt": "Qual o nome?",
        "de": "Wie heißt die Person?",
        "zh": "他们的名字是？",
    },
    "admin_au_role_ask": {
        "ar": "شو دوره؟\n\n1. مطور 💻 (Feature Enabler)\n2. دعم فني 🎧 (Tech Support)",
        "en": "What's their role?\n\n1. Feature Enabler 💻\n2. Tech Support 🎧",
        "es": "¿Cuál es su rol?\n\n1. Feature Enabler 💻\n2. Soporte Técnico 🎧",
        "fr": "Quel est son rôle ?\n\n1. Feature Enabler 💻\n2. Support Technique 🎧",
        "tr": "Rolü ne?\n\n1. Feature Enabler 💻\n2. Teknik Destek 🎧",
        "fa": "نقش چیست؟\n\n1. توسعه‌دهنده 💻\n2. پشتیبانی فنی 🎧",
        "pt": "Qual o papel?\n\n1. Feature Enabler 💻\n2. Suporte Técnico 🎧",
        "de": "Was ist ihre Rolle?\n\n1. Feature Enabler 💻\n2. Technischer Support 🎧",
        "zh": "他们的角色是？\n\n1. 功能开发者 💻\n2. 技术支持 🎧",
    },
    "admin_au_workspace_ask": {
        "ar": "في أي workspace؟\n\n{workspaces}",
        "en": "Which workspace?\n\n{workspaces}",
        "es": "¿En qué workspace?\n\n{workspaces}",
        "fr": "Dans quel workspace ?\n\n{workspaces}",
        "tr": "Hangi workspace?\n\n{workspaces}",
        "fa": "کدام workspace؟\n\n{workspaces}",
        "pt": "Em qual workspace?\n\n{workspaces}",
        "de": "Welcher Workspace?\n\n{workspaces}",
        "zh": "哪个工作区？\n\n{workspaces}",
    },
    "admin_assign_project_ask": {
        "ar": "أي مشروع؟\n\n{projects}\n\nأو اكتب `*` لكل المشاريع",
        "en": "Which project?\n\n{projects}\n\nOr type `*` for all projects",
        "es": "¿Qué proyecto?\n\n{projects}\n\nO escribe `*` para todos",
        "fr": "Quel projet ?\n\n{projects}\n\nOu tapez `*` pour tous",
        "tr": "Hangi proje?\n\n{projects}\n\nVeya tüm projeler için `*`",
        "fa": "کدام پروژه؟\n\n{projects}\n\nیا `*` برای همه پروژه‌ها",
        "pt": "Qual projeto?\n\n{projects}\n\nOu `*` para todos",
        "de": "Welches Projekt?\n\n{projects}\n\nOder `*` für alle",
        "zh": "哪个项目？\n\n{projects}\n\n或输入 `*` 选择所有项目",
    },
    "admin_assign_role_ask": {
        "ar": "أي دور؟\n1. 🔑 Super Admin\n2. ✅ Senior Reviewer\n3. 💻 Feature Enabler\n4. 🎧 Tech Support",
        "en": "Which role?\n1. 🔑 Super Admin\n2. ✅ Senior Reviewer\n3. 💻 Feature Enabler\n4. 🎧 Tech Support",
        "es": "¿Qué rol?\n1. 🔑 Super Admin\n2. ✅ Senior Reviewer\n3. 💻 Feature Enabler\n4. 🎧 Tech Support",
        "fr": "Quel rôle ?\n1. 🔑 Super Admin\n2. ✅ Senior Reviewer\n3. 💻 Feature Enabler\n4. 🎧 Tech Support",
        "tr": "Hangi rol?\n1. 🔑 Super Admin\n2. ✅ Senior Reviewer\n3. 💻 Feature Enabler\n4. 🎧 Tech Support",
        "fa": "کدام نقش؟\n1. 🔑 Super Admin\n2. ✅ Senior Reviewer\n3. 💻 Feature Enabler\n4. 🎧 Tech Support",
        "pt": "Qual papel?\n1. 🔑 Super Admin\n2. ✅ Senior Reviewer\n3. 💻 Feature Enabler\n4. 🎧 Tech Support",
        "de": "Welche Rolle?\n1. 🔑 Super Admin\n2. ✅ Senior Reviewer\n3. 💻 Feature Enabler\n4. 🎧 Tech Support",
        "zh": "哪个角色？\n1. 🔑 Super Admin\n2. ✅ Senior Reviewer\n3. 💻 Feature Enabler\n4. 🎧 Tech Support",
    },
    "admin_unassign_project_ask": {
        "ar": "أي مشروع تلغي منه التعيين؟\n\n{projects}",
        "en": "Remove from which project?\n\n{projects}",
        "es": "¿De qué proyecto eliminar?\n\n{projects}",
        "fr": "De quel projet supprimer ?\n\n{projects}",
        "tr": "Hangi projeden kaldırılsın?\n\n{projects}",
        "fa": "از کدام پروژه حذف شود؟\n\n{projects}",
        "pt": "Remover de qual projeto?\n\n{projects}",
        "de": "Von welchem Projekt entfernen?\n\n{projects}",
        "zh": "从哪个项目移除？\n\n{projects}",
    },

    # ── Help ─────────────────────────────────────────────────────────────
    "help": {
        "ar": (
            "🤖 *Squad — أوامر*\n\n"
            "• اكتب مشكلتك أو سؤالك بأي لغة\n"
            "• /workspace — تغيير الـ workspace\n"
            "• /switch — بداية من جديد\n"
            "• /status — حالة مشروعك\n"
            "• /report — تقرير ROI الشهري\n"
            "• /stats — إحصائيات\n"
            "• /history [n] — آخر n إصلاح مع روابط PRs\n"
            "• /team — فريق المشروع وأدوارهم\n"
            "• /my-role — دورك وصلاحياتك\n"
            "• /rollback <id> — عكس تغيير ✅\n"
            "• /pending — طلبات الموافقة\n"
            "• /lang — تغيير اللغة\n"
            "• /privacy — الخصوصية والأمان"
        ),
        "en": (
            "🤖 *Squad — Commands*\n\n"
            "• Type your issue or question in any language\n"
            "• /workspace — switch workspace\n"
            "• /switch — start over\n"
            "• /status — current project status\n"
            "• /report — monthly ROI report\n"
            "• /stats — statistics\n"
            "• /history [n] — last n fixes with PR links\n"
            "• /rollback <id> — revert a change ✅\n"
            "• /pending — pending approvals\n"
            "• /lang — change language\n"
            "• /privacy — privacy & security"
        ),
        "es": (
            "🤖 *Squad — Comandos*\n\n"
            "• Escribe tu problema en cualquier idioma\n"
            "• /switch — cambiar proyecto\n"
            "• /status — estado del proyecto\n"
            "• /report — informe ROI mensual\n"
            "• /stats — estadísticas\n"
            "• /rollback <id> — revertir un cambio ✅\n"
            "• /pending — aprobaciones pendientes\n"
            "• /lang — cambiar idioma\n"
            "• /privacy — privacidad y seguridad"
        ),
        "fr": (
            "🤖 *Squad — Commandes*\n\n"
            "• Tapez votre problème dans n'importe quelle langue\n"
            "• /switch — changer de projet\n"
            "• /status — statut du projet\n"
            "• /report — rapport ROI mensuel\n"
            "• /stats — statistiques\n"
            "• /rollback <id> — annuler un changement ✅\n"
            "• /pending — approbations en attente\n"
            "• /lang — changer de langue\n"
            "• /privacy — confidentialité et sécurité"
        ),
        "tr": (
            "🤖 *Squad — Komutlar*\n\n"
            "• Sorununuzu herhangi bir dilde yazın\n"
            "• /switch — proje değiştir\n"
            "• /status — proje durumu\n"
            "• /report — aylık ROI raporu\n"
            "• /stats — istatistikler\n"
            "• /rollback <id> — değişikliği geri al ✅\n"
            "• /pending — bekleyen onaylar\n"
            "• /lang — dil değiştir\n"
            "• /privacy — gizlilik ve güvenlik"
        ),
        "fa": (
            "🤖 *Squad — دستورات*\n\n"
            "• مشکل خود را به هر زبانی بنویسید\n"
            "• /switch — تغییر پروژه\n"
            "• /status — وضعیت پروژه\n"
            "• /report — گزارش ROI ماهانه\n"
            "• /stats — آمار\n"
            "• /rollback <id> — برگرداندن تغییر ✅\n"
            "• /pending — تأییدیه‌های معلق\n"
            "• /lang — تغییر زبان\n"
            "• /privacy — حریم خصوصی و امنیت"
        ),
        "pt": (
            "🤖 *Squad — Comandos*\n\n"
            "• Digite seu problema em qualquer idioma\n"
            "• /switch — trocar projeto\n"
            "• /status — status do projeto\n"
            "• /report — relatório ROI mensal\n"
            "• /stats — estatísticas\n"
            "• /rollback <id> — reverter mudança ✅\n"
            "• /pending — aprovações pendentes\n"
            "• /lang — mudar idioma\n"
            "• /privacy — privacidade e segurança"
        ),
        "de": (
            "🤖 *Squad — Befehle*\n\n"
            "• Schreiben Sie Ihr Problem in einer beliebigen Sprache\n"
            "• /switch — Projekt wechseln\n"
            "• /status — Projektstatus\n"
            "• /report — monatlicher ROI-Bericht\n"
            "• /stats — Statistiken\n"
            "• /rollback <id> — Änderung rückgängig ✅\n"
            "• /pending — ausstehende Genehmigungen\n"
            "• /lang — Sprache ändern\n"
            "• /privacy — Datenschutz & Sicherheit"
        ),
        "zh": (
            "🤖 *Squad — 命令*\n\n"
            "• 用任何语言输入您的问题\n"
            "• /switch — 切换项目\n"
            "• /status — 项目状态\n"
            "• /report — 月度ROI报告\n"
            "• /stats — 统计\n"
            "• /rollback <id> — 撤销更改 ✅\n"
            "• /pending — 待审批\n"
            "• /lang — 更改语言\n"
            "• /privacy — 隐私与安全"
        ),
    },

    # ── Lang menu ────────────────────────────────────────────────────────
    "lang_menu": {
        "ar": "🌐 *اختر لغتك:*\n\n{list}\n\nأرسل رقم اللغة",
        "en": "🌐 *Choose your language:*\n\n{list}\n\nSend the language number",
        "es": "🌐 *Elige tu idioma:*\n\n{list}\n\nEnvía el número del idioma",
        "fr": "🌐 *Choisissez votre langue :*\n\n{list}\n\nEnvoyez le numéro de la langue",
        "tr": "🌐 *Dilinizi seçin:*\n\n{list}\n\nDil numarasını gönderin",
        "fa": "🌐 *زبان خود را انتخاب کنید:*\n\n{list}\n\nشماره زبان را ارسال کنید",
        "pt": "🌐 *Escolha seu idioma:*\n\n{list}\n\nEnvie o número do idioma",
        "de": "🌐 *Wählen Sie Ihre Sprache:*\n\n{list}\n\nSenden Sie die Sprachnummer",
        "zh": "🌐 *选择您的语言：*\n\n{list}\n\n发送语言编号",
    },

    # ── Lang changed ─────────────────────────────────────────────────────
    "lang_changed": {
        "ar": "✅ تم تغيير اللغة إلى *{lang_name}*",
        "en": "✅ Language changed to *{lang_name}*",
        "es": "✅ Idioma cambiado a *{lang_name}*",
        "fr": "✅ Langue changée en *{lang_name}*",
        "tr": "✅ Dil *{lang_name}* olarak değiştirildi",
        "fa": "✅ زبان به *{lang_name}* تغییر یافت",
        "pt": "✅ Idioma alterado para *{lang_name}*",
        "de": "✅ Sprache geändert zu *{lang_name}*",
        "zh": "✅ 语言已更改为 *{lang_name}*",
    },

    # ── Rollback admin only ──────────────────────────────────────────────
    "rollback_admin_only": {
        "ar": "❌ الـ rollback للمسؤولين فقط",
        "en": "❌ Rollback is for admins only",
        "es": "❌ El rollback es solo para administradores",
        "fr": "❌ Le rollback est réservé aux administrateurs",
        "tr": "❌ Rollback yalnızca adminler içindir",
        "fa": "❌ بازگشت فقط برای مدیران است",
        "pt": "❌ Rollback é apenas para administradores",
        "de": "❌ Rollback ist nur für Admins",
        "zh": "❌ 回滚仅限管理员",
    },

    # ── Pending admin only ───────────────────────────────────────────────
    "pending_admin_only": {
        "ar": "❌ هاد الأمر للمسؤولين فقط",
        "en": "❌ This command is for admins only",
        "es": "❌ Este comando es solo para administradores",
        "fr": "❌ Cette commande est réservée aux administrateurs",
        "tr": "❌ Bu komut yalnızca adminler içindir",
        "fa": "❌ این دستور فقط برای مدیران است",
        "pt": "❌ Este comando é apenas para administradores",
        "de": "❌ Dieser Befehl ist nur für Admins",
        "zh": "❌ 此命令仅限管理员",
    },

    # ── No pending ───────────────────────────────────────────────────────
    "no_pending": {
        "ar": "✅ ما في طلبات بانتظار الموافقة",
        "en": "✅ No pending approval requests",
        "es": "✅ No hay solicitudes de aprobación pendientes",
        "fr": "✅ Aucune demande d'approbation en attente",
        "tr": "✅ Bekleyen onay isteği yok",
        "fa": "✅ درخواست تأییدیه‌ای در انتظار نیست",
        "pt": "✅ Nenhuma solicitação de aprovação pendente",
        "de": "✅ Keine ausstehenden Genehmigungsanfragen",
        "zh": "✅ 没有待审批的请求",
    },

    # ── Privacy ──────────────────────────────────────────────────────────
    "privacy": {
        "ar": (
            "🔒 *Squad — الأمان والخصوصية*\n\n"
            "✅ كودك لا يُخزَّن على servers تبعتنا\n"
            "✅ كل طلبات الكود تذهب مباشرة لـ GitHub API\n"
            "✅ الـ index محفوظ على server تبعتك أنت فقط\n"
            "✅ المحادثات محلية فقط (SQLite)\n"
            "✅ AI يرى الكود وقت الطلب فقط\n\n"
            "🔑 كل الـ API keys عندك أنت\n"
            "📍 Squad لا يرسل بياناتك لأي طرف ثالث"
        ),
        "en": (
            "🔒 *Squad — Security & Privacy*\n\n"
            "✅ Your code is never stored on our servers\n"
            "✅ All code requests go directly to GitHub API\n"
            "✅ Index stored only on your server\n"
            "✅ Conversations are local only (SQLite)\n"
            "✅ AI sees code only at request time\n\n"
            "🔑 All API keys are yours\n"
            "📍 Squad never shares your data with third parties"
        ),
        "es": (
            "🔒 *Squad — Seguridad y Privacidad*\n\n"
            "✅ Tu código nunca se almacena en nuestros servidores\n"
            "✅ Todas las solicitudes van directamente a la API de GitHub\n"
            "✅ Índice almacenado solo en tu servidor\n"
            "✅ Conversaciones solo locales (SQLite)\n"
            "✅ La IA ve el código solo cuando se solicita\n\n"
            "🔑 Todas las claves API son tuyas\n"
            "📍 Squad nunca comparte tus datos"
        ),
        "fr": (
            "🔒 *Squad — Sécurité et Confidentialité*\n\n"
            "✅ Votre code n'est jamais stocké sur nos serveurs\n"
            "✅ Toutes les requêtes vont directement à l'API GitHub\n"
            "✅ Index stocké uniquement sur votre serveur\n"
            "✅ Conversations locales uniquement (SQLite)\n"
            "✅ L'IA voit le code uniquement à la demande\n\n"
            "🔑 Toutes les clés API vous appartiennent\n"
            "📍 Squad ne partage jamais vos données"
        ),
        "tr": (
            "🔒 *Squad — Güvenlik ve Gizlilik*\n\n"
            "✅ Kodunuz hiçbir zaman sunucularımızda saklanmaz\n"
            "✅ Tüm kod istekleri doğrudan GitHub API'ye gider\n"
            "✅ İndeks yalnızca sizin sunucunuzda\n"
            "✅ Konuşmalar yalnızca yerel (SQLite)\n"
            "✅ AI kodu yalnızca istek anında görür\n\n"
            "🔑 Tüm API anahtarları sizindir\n"
            "📍 Squad verilerinizi asla paylaşmaz"
        ),
        "fa": (
            "🔒 *Squad — امنیت و حریم خصوصی*\n\n"
            "✅ کد شما هرگز روی سرورهای ما ذخیره نمی‌شود\n"
            "✅ تمام درخواست‌ها مستقیماً به GitHub API می‌روند\n"
            "✅ ایندکس فقط روی سرور شما\n"
            "✅ مکالمات فقط محلی (SQLite)\n"
            "✅ AI فقط در زمان درخواست کد را می‌بیند\n\n"
            "🔑 تمام کلیدهای API متعلق به شماست\n"
            "📍 Squad هرگز داده‌های شما را به اشتراک نمی‌گذارد"
        ),
        "pt": (
            "🔒 *Squad — Segurança e Privacidade*\n\n"
            "✅ Seu código nunca é armazenado em nossos servidores\n"
            "✅ Todas as solicitações vão diretamente para a API do GitHub\n"
            "✅ Índice armazenado apenas no seu servidor\n"
            "✅ Conversas apenas locais (SQLite)\n"
            "✅ A IA vê o código apenas no momento da solicitação\n\n"
            "🔑 Todas as chaves API são suas\n"
            "📍 Squad nunca compartilha seus dados"
        ),
        "de": (
            "🔒 *Squad — Sicherheit & Datenschutz*\n\n"
            "✅ Ihr Code wird niemals auf unseren Servern gespeichert\n"
            "✅ Alle Anfragen gehen direkt an die GitHub API\n"
            "✅ Index nur auf Ihrem Server gespeichert\n"
            "✅ Gespräche nur lokal (SQLite)\n"
            "✅ KI sieht Code nur bei Anfrage\n\n"
            "🔑 Alle API-Schlüssel gehören Ihnen\n"
            "📍 Squad teilt Ihre Daten nie"
        ),
        "zh": (
            "🔒 *Squad — 安全与隐私*\n\n"
            "✅ 您的代码从不存储在我们的服务器上\n"
            "✅ 所有代码请求直接发送到GitHub API\n"
            "✅ 索引仅存储在您的服务器上\n"
            "✅ 对话仅在本地（SQLite）\n"
            "✅ AI仅在请求时查看代码\n\n"
            "🔑 所有API密钥都是您的\n"
            "📍 Squad从不与第三方共享您的数据"
        ),
    },
    # ── Pickers ────────────────────────────────────────────────────────
    "choose_workspace_q": {
        "ar": "🗂️ *أي workspace تقصد؟*",
        "en": "🗂️ *Which workspace?*",
        "tr": "🗂️ *Hangi workspace?*",
        "fr": "🗂️ *Quel workspace ?*",
        "es": "🗂️ *¿Qué workspace?*",
        "de": "🗂️ *Welcher Workspace?*",
        "pt": "🗂️ *Qual workspace?*",
        "fa": "🗂️ *کدام workspace؟*",
        "zh": "🗂️ *哪个workspace？*",
    },
    "choose_project_q": {
        "ar": "📂 *اختر المشروع الصح:*",
        "en": "📂 *Choose the correct project:*",
        "tr": "📂 *Doğru projeyi seçin:*",
        "fr": "📂 *Choisissez le bon projet :*",
        "es": "📂 *Elige el proyecto correcto:*",
        "de": "📂 *Wähle das richtige Projekt:*",
        "pt": "📂 *Escolha o projeto correto:*",
        "fa": "📂 *پروژه درست را انتخاب کنید:*",
        "zh": "📂 *选择正确的项目：*",
    },
    "send_number": {
        "ar": "اختر رقم:",
        "en": "Choose a number:",
        "tr": "Bir numara seçin:",
        "fr": "Choisissez un numéro :",
        "es": "Elige un número:",
        "de": "Wähle eine Nummer:",
        "pt": "Escolha um número:",
        "fa": "یک عدد انتخاب کنید:",
        "zh": "选择一个数字：",
    },
    # ── Collaborate mode ────────────────────────────────────────────────
    "collab_analyzing": {
        "ar": "⏳ عم يحلل المشكلة...",
        "en": "⏳ Analyzing the problem...",
        "tr": "⏳ Problem analiz ediliyor...",
        "fr": "⏳ Analyse du problème...",
        "es": "⏳ Analizando el problema...",
        "de": "⏳ Problem wird analysiert...",
        "pt": "⏳ Analisando o problema...",
        "fa": "⏳ در حال تحلیل مشکل...",
        "zh": "⏳ 正在分析问题...",
    },
    "collab_executing": {
        "ar": "⚙️ *كمّل التنفيذ...* 🔧",
        "en": "⚙️ *Executing the fix...* 🔧",
        "tr": "⚙️ *Düzeltme uygulanıyor...* 🔧",
        "fr": "⚙️ *Exécution du correctif...* 🔧",
        "es": "⚙️ *Ejecutando la corrección...* 🔧",
        "de": "⚙️ *Fix wird ausgeführt...* 🔧",
        "pt": "⚙️ *Executando a correção...* 🔧",
        "fa": "⚙️ *در حال اجرا...* 🔧",
        "zh": "⚙️ *正在执行修复...* 🔧",
    },
    "collab_opening_pr": {
        "ar": "📤 *عم يفتح الـ PR...* 🔀",
        "en": "📤 *Opening the PR...* 🔀",
        "tr": "📤 *PR açılıyor...* 🔀",
        "fr": "📤 *Ouverture du PR...* 🔀",
        "es": "📤 *Abriendo el PR...* 🔀",
        "de": "📤 *PR wird geöffnet...* 🔀",
        "pt": "📤 *Abrindo o PR...* 🔀",
        "fa": "📤 *در حال باز کردن PR...* 🔀",
        "zh": "📤 *正在打开PR...* 🔀",
    },
    "collab_analysis_title": {
        "ar": "تحليل المشكلة",
        "en": "Problem Analysis",
        "tr": "Problem Analizi",
        "fr": "Analyse du problème",
        "es": "Análisis del problema",
        "de": "Problemanalyse",
        "pt": "Análise do problema",
        "fa": "تحلیل مشکل",
        "zh": "问题分析",
    },
    "collab_continue": {
        "ar": "✅ كمّل التنفيذ | ❌ راجع مكان ثاني",
        "en": "✅ Continue execution | ❌ Check another place",
        "tr": "✅ Devam et | ❌ Başka yere bak",
        "fr": "✅ Continuer | ❌ Vérifier ailleurs",
        "es": "✅ Continuar | ❌ Revisar otro lugar",
        "de": "✅ Weiter | ❌ Woanders prüfen",
        "pt": "✅ Continuar | ❌ Verificar outro lugar",
        "fa": "✅ ادامه بده | ❌ جای دیگری بررسی کن",
        "zh": "✅ 继续执行 | ❌ 检查其他地方",
    },
    "collab_open_pr": {
        "ar": "✅ افتح PR | ❌ تراجع",
        "en": "✅ Open PR | ❌ Revert",
        "tr": "✅ PR Aç | ❌ Geri Al",
        "fr": "✅ Ouvrir PR | ❌ Annuler",
        "es": "✅ Abrir PR | ❌ Revertir",
        "de": "✅ PR öffnen | ❌ Rückgängig",
        "pt": "✅ Abrir PR | ❌ Reverter",
        "fa": "✅ PR باز کن | ❌ برگشت",
        "zh": "✅ 打开PR | ❌ 撤销",
    },
    # ── Preflight / task confirmation ───────────────────────────────────
    "wrong_workspace": {
        "ar": "غلط الـ workspace؟ أرسل /sw للتبديل",
        "en": "Wrong workspace? Send /sw to switch",
        "tr": "Yanlış workspace? Geçiş için /sw gönderin",
        "fr": "Mauvais workspace ? Envoyez /sw pour changer",
        "es": "¿Workspace equivocado? Envía /sw para cambiar",
        "de": "Falscher Workspace? Sende /sw zum Wechseln",
        "pt": "Workspace errado? Envie /sw para trocar",
        "fa": "Workspace اشتباه؟ برای تغییر /sw ارسال کنید",
        "zh": "Workspace错误？发送/sw切换",
    },
    "confirm_task": {
        "ar": "✅ صح، اشتغل | ❌ غلط",
        "en": "✅ Correct, go ahead | ❌ Wrong",
        "tr": "✅ Doğru, devam et | ❌ Yanlış",
        "fr": "✅ Correct, lancez | ❌ Mauvais",
        "es": "✅ Correcto, adelante | ❌ Incorrecto",
        "de": "✅ Korrekt, loslegen | ❌ Falsch",
        "pt": "✅ Correto, avance | ❌ Errado",
        "fa": "✅ درست، ادامه بده | ❌ اشتباه",
        "zh": "✅ 正确，继续 | ❌ 错误",
    },
    "send_lang_number": {
        "ar": "أرسل رقم اللغة",
        "en": "Send the language number",
        "tr": "Dil numarasını gönderin",
        "fr": "Envoyez le numéro de langue",
        "es": "Envía el número de idioma",
        "de": "Sende die Sprachnummer",
        "pt": "Envie o número do idioma",
        "fa": "شماره زبان را ارسال کنید",
        "zh": "发送语言编号",
    },
    "pr_merged_notify": {
        "ar": "✅ *تم دمج الإصلاح!*\n_{title}_\n🔗 {url}\n\n📊 تم تسجيل الإصلاح في التقارير",
        "en": "✅ *Fix merged to main!*\n_{title}_\n🔗 {url}\n\n📊 Recorded in reports",
        "tr": "✅ *Düzeltme birleştirildi!*\n_{title}_\n🔗 {url}\n\n📊 Raporlara kaydedildi",
        "fr": "✅ *Correction fusionnée!*\n_{title}_\n🔗 {url}\n\n📊 Enregistré dans les rapports",
        "es": "✅ *¡Fix fusionado!*\n_{title}_\n🔗 {url}\n\n📊 Registrado en informes",
        "de": "✅ *Fix zusammengeführt!*\n_{title}_\n🔗 {url}\n\n📊 In Berichten erfasst",
        "pt": "✅ *Fix mesclado!*\n_{title}_\n🔗 {url}\n\n📊 Registrado nos relatórios",
        "fa": "✅ *اصلاح ادغام شد!*\n_{title}_\n🔗 {url}\n\n📊 در گزارش‌ها ثبت شد",
        "zh": "✅ *修复已合并！*\n_{title}_\n🔗 {url}\n\n📊 已记录在报告中",
    },
    "rating_prompt": {
        "ar": "⭐ *كيف كانت تجربتك مع هذا الإصلاح؟*\nقيّم من 1 إلى 5",
        "en": "⭐ *How was your experience with this fix?*\nRate from 1 to 5",
        "tr": "⭐ *Bu düzeltmeyle deneyiminiz nasıldı?*\n1-5 arası puan verin",
        "fr": "⭐ *Comment s'est passée cette correction ?*\nNotez de 1 à 5",
        "es": "⭐ *¿Cómo fue tu experiencia con esta corrección?*\nCalifica del 1 al 5",
        "de": "⭐ *Wie war Ihre Erfahrung mit diesem Fix?*\nBewerten Sie von 1 bis 5",
        "pt": "⭐ *Como foi sua experiência com essa correção?*\nAvalie de 1 a 5",
        "fa": "⭐ *تجربه شما با این رفع مشکل چطور بود؟*\nاز 1 تا 5 امتیاز دهید",
        "zh": "⭐ *您对此次修复的体验如何？*\n请评分 1 到 5",
    },
    "rating_thanks_great": {
        "ar": "ممتاز! 🙌",
        "en": "Excellent! 🙌",
        "tr": "Mükemmel! 🙌",
        "fr": "Excellent ! 🙌",
        "es": "¡Excelente! 🙌",
        "de": "Ausgezeichnet! 🙌",
        "pt": "Excelente! 🙌",
        "fa": "عالی! 🙌",
        "zh": "很棒！🙌",
    },
    "rating_thanks_ok": {
        "ar": "شكراً على الصراحة 🙏",
        "en": "Thanks for the feedback 🙏",
        "tr": "Geri bildirim için teşekkürler 🙏",
        "fr": "Merci pour votre honnêteté 🙏",
        "es": "Gracias por los comentarios 🙏",
        "de": "Danke für das Feedback 🙏",
        "pt": "Obrigado pelo feedback 🙏",
        "fa": "ممنون از نظرت 🙏",
        "zh": "感谢反馈 🙏",
    },
    "rating_thanks_bad": {
        "ar": "آسفين على التجربة — رح نتحسن 💪",
        "en": "Sorry about that — we'll do better 💪",
        "tr": "Üzgünüz — daha iyi yapacağız 💪",
        "fr": "Désolé pour ça — on s'améliorera 💪",
        "es": "Lo sentimos — mejoraremos 💪",
        "de": "Tut uns leid — wir werden besser 💪",
        "pt": "Desculpe — vamos melhorar 💪",
        "fa": "معذرت می‌خوایم — بهتر می‌شیم 💪",
        "zh": "抱歉 — 我们会改进 💪",
    },
    "rating_session_closed": {
        "ar": "الجلسة مقفولة ✅\nلو في تكت جديد، ابعثه وبرجع معك 🚀",
        "en": "Session closed ✅\nFor a new task, just send it and I'll get back to you 🚀",
        "tr": "Oturum kapandı ✅\nYeni bir görev için gönderin 🚀",
        "fr": "Session fermée ✅\nPour une nouvelle tâche, envoyez-la 🚀",
        "es": "Sesión cerrada ✅\nPara una nueva tarea, envíala 🚀",
        "de": "Sitzung geschlossen ✅\nFür eine neue Aufgabe, senden Sie sie 🚀",
        "pt": "Sessão fechada ✅\nPara uma nova tarefa, envie-a 🚀",
        "fa": "جلسه بسته شد ✅\nبرای وظیفه جدید بفرستید 🚀",
        "zh": "会话已关闭 ✅\n如有新任务，请发送 🚀",
    },
}


WELCOME_MSG = """*Welcome to Squad!*

Your AI-powered code assistant. Describe bugs, request features, or ask questions — Squad analyzes your codebase and delivers fixes as pull requests.

*What you can do:*
- Describe a bug or feature in plain language
- Get code fixes with real PRs to your repo
- Ask questions about your codebase

*Quick commands:*
/help — all commands
/status — project status

Just type what you need and we'll handle the rest."""


def t(key: str, lang: str, **kwargs) -> str:
    """Translate a string key to the given language."""
    lang = lang if lang in SUPPORTED_LANGS else DEFAULT_LANG
    strings = STRINGS.get(key, {})
    text = strings.get(lang) or strings.get(DEFAULT_LANG) or key
    if kwargs:
        try:
            text = text.format(**kwargs)
        except Exception:
            pass
    return text


def lang_list_text() -> str:
    """Returns numbered list of languages."""
    lines = []
    for i, (code, label) in enumerate(SUPPORTED_LANGS.items(), 1):
        lines.append(f"{i}. {label} ({code})")
    return "\n".join(lines)


def code_to_lang(code: str) -> str | None:
    """Validate and return language code."""
    code = code.strip().lower()
    if code in SUPPORTED_LANGS:
        return code
    return None


def number_to_lang(n: int) -> str | None:
    """Return lang code by position (1-based)."""
    codes = list(SUPPORTED_LANGS.keys())
    if 1 <= n <= len(codes):
        return codes[n - 1]
    return None


from i18n.strings_askbuild import ASK_BUILD_STRINGS as _ASK_BUILD  # noqa: E402 — ask-build-handoff
from i18n.strings_isolation import ISOLATION_STRINGS as _ISOLATION  # noqa: E402 — 2026-11-08 deploy 3

STRINGS.update(_ISOLATION)
STRINGS.update(_ASK_BUILD)
