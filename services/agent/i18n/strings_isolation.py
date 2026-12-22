"""i18n/strings_isolation.py — strings of v2/session_isolation.py (deploy 3, 2026-11-08),
merged into i18n.strings.STRINGS (kept apart: strings.py sits at the module-size ceiling).

Strict thread routing: a bare approve / cancel typed top-level while a request is running
in its own thread.
"""

ISOLATION_STRINGS = {
    # 2026-12-22 (pytest #14853 run 2): keys with no entry sent the bilingual fallback
    # («… shortly. · لسا عم جهّز خطتك …») to an English reader.
    "spec_still_drafting": {
        "en": "⏳ Still drafting your plan — I'll send it here shortly.",
        "ar": "⏳ لسا عم جهّز خطتك، بتوصلك بعد لحظات.",
    },
    "spec_cancelled_drafting": {
        "en": "🛑 Cancelled — I stopped drafting. Send a new request whenever you're ready.",
        "ar": "🛑 تم الإلغاء — وقّفت التجهيز. ابعت طلبك من جديد وقت ما بدك.",
    },
    # v2/request_scope.py: an in-thread message while the request is still being prepared.
    "inthread_followup_joined": {
        "en": "👍 Got it — I'm adding this to the same request.",
        "ar": "👍 تمام، ضفت هالشي لنفس الطلب.",
        "tr": "👍 Anladım — bunu aynı isteğe ekliyorum.",
        "es": "👍 Entendido — lo añado a la misma solicitud.",
        "fr": "👍 Bien reçu — je l'ajoute à la même demande.",
        "pt": "👍 Entendido — estou adicionando isso à mesma solicitação.",
        "de": "👍 Verstanden — ich nehme das in dieselbe Anfrage auf.",
        "fa": "👍 گرفتم — این را به همان درخواست اضافه می‌کنم.",
        "zh": "👍 收到 — 我会把这个加到同一个请求里。",
    },
    "orphan_reply_in_thread": {
        "en": "ℹ️ To approve or cancel a request that is already running, reply inside its thread or use its buttons. A new message here starts a new request.",
        "ar": "ℹ️ لتوافق على طلب شغّال أو تلغيه، ردّ جوّا الـ thread تبعه أو استعمل أزراره. أي رسالة جديدة هون بتبدأ طلب جديد.",
        "tr": "ℹ️ Çalışan bir isteği onaylamak veya iptal etmek için kendi konu dizisinde yanıtlayın ya da düğmelerini kullanın. Buraya yazılan yeni bir mesaj yeni bir istek başlatır.",
        "es": "ℹ️ Para aprobar o cancelar una solicitud que ya está en marcha, responde dentro de su hilo o usa sus botones. Un mensaje nuevo aquí inicia una nueva solicitud.",
        "fr": "ℹ️ Pour approuver ou annuler une demande déjà en cours, répondez dans son fil ou utilisez ses boutons. Un nouveau message ici lance une nouvelle demande.",
        "pt": "ℹ️ Para aprovar ou cancelar uma solicitação já em andamento, responda dentro da conversa dela ou use os botões. Uma nova mensagem aqui inicia uma nova solicitação.",
        "de": "ℹ️ Um eine laufende Anfrage zu genehmigen oder abzubrechen, antworten Sie in ihrem Thread oder nutzen Sie ihre Schaltflächen. Eine neue Nachricht hier startet eine neue Anfrage.",
        "fa": "ℹ️ برای تأیید یا لغو درخواستی که در حال اجراست، داخل رشتهٔ همان درخواست پاسخ دهید یا از دکمه‌هایش استفاده کنید. پیام جدید اینجا یک درخواست جدید شروع می‌کند.",
        "zh": "ℹ️ 要批准或取消正在进行的请求，请在该请求的对话串中回复或使用其按钮。在这里发送新消息会开始一个新请求。",
    },
}
