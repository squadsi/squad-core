"""Owner-facing lines of the /ask → /build handoff.
Merged into i18n.strings.STRINGS. Arabic in MSA (the send path renders the owner's chat dialect)."""

ASK_BUILD_STRINGS = {
    # ask-build-handoff 2026-11-24: plain ids (a copied «_`/build X`_» was no command); «نفّذ» continues
    "ask_saved_footer": {
        "en": "Saved as {ref}. To turn it into a plan, just reply “build it”.",
        "ar": "تم الحفظ باسم {ref}. لتحويله إلى خطة، اكتب «نفّذ» فقط.",
        "tr": "{ref} olarak kaydedildi. Plana dönüştürmek için «devam» yazman yeterli.",
        "es": "Guardado como {ref}. Para convertirlo en un plan, responde «hazlo».",
        "fr": "Enregistré sous {ref}. Pour en faire un plan, répondez « vas-y ».",
        "pt": "Salvo como {ref}. Para virar um plano, responda «faz».",
        "de": "Gespeichert als {ref}. Für einen Plan antworte einfach „weiter“.",
        "fa": "با کد {ref} ذخیره شد. برای تبدیل به طرح، فقط بنویسید «ادامه».",
        "zh": "已保存为 {ref}。回复「继续」即可生成方案。",
    },
    "build_from_ask_intent": {
        "en": "Build the solution described in the saved answer.",
        "ar": "نفّذ الحل الموضّح في الجواب المحفوظ.",
        "tr": "Kayıtlı cevapta anlatılan çözümü uygula.",
        "es": "Construye la solución descrita en la respuesta guardada.",
        "fr": "Construis la solution décrite dans la réponse enregistrée.",
        "pt": "Construa a solução descrita na resposta salva.",
        "de": "Setze die in der gespeicherten Antwort beschriebene Lösung um.",
        "fa": "راه‌حلی را که در پاسخ ذخیره‌شده آمده پیاده کن.",
        "zh": "实现已保存回答中描述的方案。",
    },
    "build_rederive": {
        "en": "📐 Building from your question in this chat — I'll send the plan shortly…",
        "ar": "📐 أبني انطلاقًا من سؤالك في هذه المحادثة — سأرسل الخطة قريبًا…",
        "tr": "📐 Bu sohbetteki sorundan oluşturuyorum — planı birazdan göndereceğim…",
        "es": "📐 Construyendo a partir de tu pregunta en este chat — te envío el plan en breve…",
        "fr": "📐 Je construis à partir de votre question dans ce fil — je vous envoie le plan sous peu…",
        "pt": "📐 Construindo a partir da sua pergunta nesta conversa — já envio o plano…",
        "de": "📐 Ich baue auf Basis deiner Frage in diesem Chat — der Plan kommt gleich…",
        "fa": "📐 در حال ساخت از سؤال شما در این گفتگو — به‌زودی برنامه را می‌فرستم…",
        "zh": "📐 正在基于你在此对话中的问题构建 — 稍后发送方案…",
    },
    "build_need_request": {
        "en": "📐 I couldn't find {ref}. Write what you want built in one line and I'll start right away.",
        "ar": "📐 لم أجد {ref}. اكتب في سطر واحد ما تريد بناءه وسأبدأ فورًا.",
        "tr": "📐 {ref} bulunamadı. Ne yapılmasını istediğini tek satırda yaz, hemen başlayayım.",
        "es": "📐 No encontré {ref}. Escribe en una línea lo que quieres construir y empiezo enseguida.",
        "fr": "📐 Je n'ai pas trouvé {ref}. Écrivez en une ligne ce que vous voulez construire et je commence tout de suite.",
        "pt": "📐 Não encontrei {ref}. Escreva em uma linha o que quer construir e começo na hora.",
        "de": "📐 {ref} habe ich nicht gefunden. Schreib in einer Zeile, was gebaut werden soll, und ich lege sofort los.",
        "fa": "📐 {ref} را پیدا نکردم. در یک خط بنویسید چه چیزی ساخته شود تا فوراً شروع کنم.",
        "zh": "📐 没有找到 {ref}。用一句话写下你想构建的内容，我马上开始。",
    },
}
