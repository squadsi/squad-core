"""chat/card_layout.py — ONE layout for every Projects decision card (2026-11-02).

Owner ask (Alex, 2026-11-02 08:55 UTC): the project cards were unreadable — a
phase breadcrumb on top, one dense paragraph, the three options inline in the
recommendation, and a raw "**" on channels without Markdown. Every decision
card now has the same shape, built HERE and nowhere else (cards.build calls
finalize(); the channel renderers call html_text / mrkdwn_text /
numbered_text / plain):

    ⛔ خطوة ما خلصت                                  <- emoji + short title
    Funnels · الهدف 3 · Expose the ordered step…     <- project · goal N · step (<= 60)

    شو صار:
    • one short sentence per line (1–3)

    💡 توصيتي:
    one sentence

    اختياراتك:
    🔧 صلّحها — بعيد الخطوة بحدودها                  <- the card's REAL buttons, one per line
    ✅ مقبولة هيك — استثناء صريح منك

Rules: no phase breadcrumb on a decision card (status messages keep the compact
«المرحلة: التنفيذ (8/8)», initiatives/guide.tracker); no raw Markdown markers
in the body (cleaned here; bold is applied per channel: Telegram HTML <b>,
Slack *…*, WhatsApp *…*, plain = none); Arabic lines start with RLM and every
Latin run (step titles, code, PR) is wrapped in FSI…PDI so it can't scramble
the line; Western digits only. Producers that know the facts build a Layout
(step_bounds.bounds_card, gates check-in / goal-done, approvals.send_question,
merge_batch_card); any other card body is normalize()d into the same shape —
nothing in it is dropped except the tracker, typed-command lines and inline
option legends (the options block replaces them).
"""
from __future__ import annotations

import html
import re
from dataclasses import dataclass, field
from typing import Iterable, Optional

from chat import links

LRM, RLM, FSI, PDI = "\u200e", "\u200f", "\u2068", "\u2069"
BIDI = (LRM, RLM, FSI, PDI, "\u202a", "\u202b", "\u202c", "\u2066", "\u2067")
CONTEXT_MAX = 60
TITLE_MAX = 48

H_WHAT = ("What happened:", "شو صار:")
H_REC = ("💡 My recommendation:", "💡 توصيتي:")
H_OPTS = ("Your options:", "اختياراتك:")
H_QUESTION = ("The question:", "السؤال:")     # «شو صار» of a question card
QUESTION_KINDS = ("question", "consult", "arch", "brief_choice", "reuse", "qchoice")
HEADERS = set(H_WHAT + H_REC + H_OPTS + H_QUESTION)


def is_ar(lang: str) -> bool:
    return (lang or "en").startswith("ar")


def _t(en: str, ar: str, lang: str) -> str:
    return ar if is_ar(lang) else en


# ── text hygiene ─────────────────────────────────────────────────────────

_AR_DIGITS = str.maketrans("٠١٢٣٤٥٦٧٨٩۰۱۲۳۴۵۶۷۸۹", "01234567890123456789")
_MD_LINK = re.compile(r"\[([^\[\]\n]+)\]\((https?://[^\s)]+)\)")
_MD_BOLD2 = re.compile(r"(\*\*|__)(?=\S)(.+?)(?<=\S)\1")
_MD_BOLD1 = re.compile(r"(?<![\w*])\*(?=\S)([^\n*]+?)(?<=\S)\*(?![\w*])")
_MD_CODE = re.compile(r"\x60{1,3}([^\x60\n]*)\x60{1,3}")
_MD_HEAD = re.compile(r"^\s{0,3}#{1,6}\s+")


def strip_bidi(s: str) -> str:
    return "".join(c for c in (s or "") if c not in BIDI)


def _md_link(m) -> str:
    label, url = m.group(1).strip(), m.group(2)
    if links.enabled() and links.strip(label) == url:   # [url](url) -> the URL once
        return url
    return f"{m.group(1)} ({url})"


def clean(s: str) -> str:
    """No raw Markdown markers, no Arabic-Indic digits, no stray bidi marks. PURE.
    a URL is masked first, so '__' / '*' / a backtick inside it survive."""
    s = strip_bidi(str(s or "")).translate(_AR_DIGITS)
    s = _MD_LINK.sub(_md_link, s)
    urls: list = []
    if links.enabled():
        s, urls = links.mask(s)
    s = _MD_CODE.sub(lambda m: m.group(1), s)
    for _ in range(2):
        s = _MD_BOLD2.sub(lambda m: m.group(2), s)
    s = _MD_BOLD1.sub(lambda m: m.group(1), s)
    s = s.replace("**", "").replace("__", "")
    s = "\n".join(_MD_HEAD.sub("", ln).rstrip() for ln in s.splitlines())
    return links.unmask(s, urls)


# a Latin run: starts with a Latin letter / digit / '#' / '/', may hold spaces and code
# punctuation, ends on a letter / digit / closing bracket — never an Arabic letter
_LATIN_RUN = re.compile(
    r"[A-Za-z0-9#/@$][A-Za-z0-9 _\-./#:+'\"(){}\[\]@&=?%~,$*<>]*[A-Za-z0-9)\]}/]|[A-Za-z]")


def isolate(s: str) -> str:
    """Arabic text: every run that holds a Latin letter is wrapped in FSI…PDI. PURE.
    clean-links (2026-11-06): a URL is never wrapped — only the text around it is
    isolated, and no mark is glued to the URL (chat/links.py)."""
    if links.enabled() and links.has_url(s or ""):
        return links.unglue(links.map_text(s or "", _isolate_runs))
    return _isolate_runs(s)


def _isolate_runs(s: str) -> str:
    def wrap(m):
        run, tail = m.group(0), ""
        for o, c in (("(", ")"), ("[", "]"), ("{", "}")):
            while run.endswith(c) and run.count(c) > run.count(o):   # "(GET /x)" → keep ")" out
                run, tail = run[:-1], c + tail
        if not re.search(r"[A-Za-z]", run):
            return m.group(0)
        return f"{FSI}{run}{PDI}{tail}"
    return _LATIN_RUN.sub(wrap, s or "")


def rtl_line(s: str) -> str:
    """One Arabic line: RLM first (paragraph direction = RTL), Latin runs isolated."""
    s = strip_bidi(s)
    if not s.strip():
        return s
    out = f"{RLM}{isolate(s)}"
    return links.unglue(out) if links.enabled() else out


def short(s: str, n: int) -> str:
    s = " ".join(clean(s).split())
    if len(s) <= n:
        return s
    cut = max(1, n - 1)
    if links.enabled():   # never cut a URL in half (a dead link): cut before it
        for a, b, _u in links.spans(s):
            if a < cut < b:
                cut = max(1, a)
                break
    return s[:cut].rstrip(" ,.;:-—(") + "…"


def sentence(s: str, n: int = 160) -> str:
    """One short sentence (the first one; clipped)."""
    s = " ".join(clean(s).split())
    m = re.match(r"(.+?[.!?؟])(\s|$)", s)
    return short(m.group(1) if m and len(m.group(1)) >= 12 else s, n)


# ── the layout ───────────────────────────────────────────────────────────

@dataclass
class Layout:
    emoji: str
    title: str
    lang: str = "en"
    project: str = ""
    goal: Optional[int] = None
    step: str = ""
    what: list = field(default_factory=list)      # 1–3 short sentences
    sections: list = field(default_factory=list)  # [(header, [lines])] — lists that must stay
    rec: str = ""
    notes: list = field(default_factory=list)     # lines right under the context line
    step_n: Optional[int] = None                  # the step's number in its goal (ar context)


_AR_LETTER = re.compile(r"[\u0600-\u06FF]")


def _ctx_step(step: str, step_n: Optional[int], lang: str) -> str:
    """2026-11-03 (owner): an Arabic card never mixes a (truncated) English step title into
    its context line — «الخطوة N» instead (or nothing). bounds-modify-endpoint off = as before."""
    if not is_ar(lang) or not step or _AR_LETTER.search(step):
        return step
    return f"الخطوة {int(step_n)}" if step_n else ""


def context_line(project: str, goal: Optional[int], step: str, lang: str,
                 step_n: Optional[int] = None) -> str:
    """'Funnels · goal 3 · Expose the ordered…' — the step name fills what is left of
    CONTEXT_MAX (never under 24 chars)."""
    parts = []
    if project:
        parts.append(short(project, 28))
    if goal:
        parts.append(_t(f"goal {int(goal)}", f"الهدف {int(goal)}", lang))
    head = " · ".join(parts)
    step = _ctx_step(step, step_n, lang)
    if step:
        room = max(24, CONTEXT_MAX - len(head) - (3 if head else 0))
        parts.append(short(step, room))
    return " · ".join(parts)


def compose(lay: Layout) -> str:
    """The card body WITHOUT the options block (finalize adds the buttons). PURE."""
    ar = is_ar(lay.lang)
    head = f"{lay.emoji} {short(lay.title, TITLE_MAX)}".strip()
    lines = [head]
    ctx = context_line(lay.project, lay.goal, lay.step, lay.lang, lay.step_n)
    if ctx:
        lines.append(ctx)
    lines += [clean(n).strip() for n in lay.notes if clean(n).strip()]
    what = [w for w in (clean(x).strip() for x in lay.what) if w][:3]
    if what:
        lines += ["", H_WHAT[1 if ar else 0]] + [_bullet(w) for w in what]
    for header, items in lay.sections:
        items = [clean(i).strip() for i in items if clean(i).strip()]
        if items:
            lines += ["", clean(header).strip()] + items
    if lay.rec.strip():
        lines += ["", H_REC[1 if ar else 0], clean(lay.rec).strip()]
    return _bidi("\n".join(lines), lay.lang)


def _bullet(s: str) -> str:
    s = s.strip()
    return s if s[:1] in ("•", "-", "✓", "⚠", "🧹") else f"• {s}"


def _bidi(text: str, lang: str) -> str:
    if not is_ar(lang):
        return strip_bidi(text)
    return "\n".join(rtl_line(ln) for ln in text.split("\n"))


def _plain_line(ln: str) -> str:
    return strip_bidi(ln).strip()


def is_layout(text: str) -> bool:
    return any(_plain_line(ln) in HEADERS for ln in (text or "").splitlines())


def has_options(text: str) -> bool:
    return any(_plain_line(ln) in H_OPTS for ln in (text or "").splitlines())


def without_options(text: str) -> str:
    out = []
    for ln in (text or "").splitlines():
        if _plain_line(ln) in H_OPTS:
            break
        out.append(ln)
    while out and not _plain_line(out[-1]):
        out.pop()
    return "\n".join(out)


# ── options: the card's real buttons, one per line, with what each does ──

# (kind, key) -> (en, ar); kind '' = any kind
EFFECTS: dict = {
    ("replan", "approve"): ("I build the new plan", "ببني الخطة الجديدة"),
    ("replan", "change"): ("tell me what to change; nothing is built meanwhile",
                           "قلّي شو غيّر؛ ما ببني شي بالنص"),
    ("spec_fix", "retry"): ("I redo the step inside its bounds", "بعيد الخطوة بحدودها"),
    ("spec_fix", "accept"): ("your explicit exception; the step counts as done",
                             "استثناء صريح منك، والخطوة بتنحسب خالصة"),
    ("spec_cleared", "accept"): ("the step continues as it is", "الخطوة بتكمّل متل ما هي"),
    ("spec_hold", "retry"): ("I run the stopped step again", "بعيد الخطوة اللي وقفت"),
    ("spec_run", "ran"): ("paste or attach the results; I record them and the step continues",
                          "الصق النتايج أو ارفقها؛ بسجّلها والخطوة بتكمّل"),
    ("spec_run", "nomerge"): ("the step counts as done; you confirm what happens to its PR",
                              "الخطوة بتنحسب خالصة، وبتأكّد شو بصير بالـPR تبعها"),
    ("spec_run", "skip"): ("the step is dropped; steps that need it are asked about",
                           "الخطوة بتنشال، والخطوات المحتاجتها بسألك عنها"),
    ("spec_run", "change"): ("tell me what to change; I redo the artifacts",
                             "قلّي شو بدك تغيّر وبعيد تجهيز الملفات"),
    ("spec_hold", "change"): ("tell me how to re-plan the goal", "قلّي كيف نعيد تخطيط الهدف"),
    ("spec_hold", "skip"): ("the waiting steps are skipped too", "الخطوات اللي ناطرة بتنتخطّى كمان"),
    ("spec_retry", "retry"): ("I run the step again", "بشغّل الخطوة مرة تانية"),
    ("spec_no_pr", "skip"): ("the step is dropped from the goal", "الخطوة بتنشال من الهدف"),
    ("checkin", "approve"): ("I start the goal with these steps", "ببلّش الهدف بهالخطوات"),
    ("checkin", "change"): ("tell me what changed; I re-split the goal",
                            "قلّي شو تغيّر وبعيد تقسيم الهدف"),
    ("milestone_done", "approve"): ("the goal is closed and the next one starts",
                                    "الهدف بيتسكّر وبيبلّش اللي بعده"),
    ("milestone_done", "attest"): ("you tested it; the goal closes as owner-tested",
                                   "إنت جرّبته؛ الهدف بيتسكّر على مسؤوليتك"),
    ("milestone_done", "change"): ("tell me what's missing; I add the work",
                                   "قلّي شو ناقص وبضيف الشغل"),
    ("milestone_done", "dead_rm"): ("I add one cleanup step that deletes them",
                                    "بضيف خطوة تنظيف بتحذفهم"),
    ("milestone_done", "dead_keep"): ("they stay; not counted as dead again",
                                      "بيضلّوا، وما بينحسبوا ميتين مرة تانية"),
    ("plan", "approve"): ("building starts with this plan", "التنفيذ بيبلّش بهالخطة"),
    ("charter", "approve"): ("the sheet is final; I move on", "الورقة بتصير نهائية وبكمّل"),
    ("stale_decision", "keep"): ("the decision stays as it is", "القرار بيضل متل ما هو"),
    ("stale_decision", "retire"): ("the decision is dropped", "القرار بينلغى"),
    ("arch", "keep"): ("my recommendation stands", "توصيتي بتمشي"),
    ("reuse", "reuse"): ("Squad uses the existing code", "Squad بيستعمل الكود الموجود"),
    ("reuse", "extend"): ("Squad extends the existing code", "Squad بيوسّع الكود الموجود"),
    ("reuse", "new"): ("Squad builds a new one", "Squad بيبني واحد جديد"),
    ("phase_next", "approve"): ("the next phase starts", "بتبلّش المرحلة الجاية"),
    ("", "approve"): ("approved; I continue", "بينعتمد وبكمّل"),
    ("", "change"): ("tell me what to change", "قلّي شو لازم يتغيّر"),
    ("", "answer"): ("send the answer as your next message", "ابعت الجواب برسالتك الجاية"),
    ("", "ask"): ("ask me; the card waits", "اسألني، والبطاقة بتستنى"),
    ("", "details"): ("the full context", "كل التفاصيل"),
    ("", "skip"): ("skipped", "بتنتخطّى"),
    ("", "retry"): ("I try again", "بجرّب مرة تانية"),
    ("", "note"): ("your note goes to the decision-maker", "ملاحظتك بتوصل لصاحب القرار"),
    ("", "redraft"): ("I rewrite the sheet from the whole chat", "بعيد كتابة الورقة من كل المحادثة"),
    ("", "kind"): ("switches the project kind", "بيغيّر نوع المشروع"),
    ("", "o1"): ("option 1 above", "الخيار 1 فوق"),
    ("", "o2"): ("option 2 above", "الخيار 2 فوق"),
    ("", "o3"): ("option 3 above", "الخيار 3 فوق"),
}


def effect(kind: str, key: str, lang: str) -> str:
    if kind == "qchoice" and key.startswith("o"):   # the option line says it all
        return ""
    e = EFFECTS.get((kind, key)) or EFFECTS.get(("", key))
    return (e[1] if is_ar(lang) else e[0]) if e else ""


def options_lines(kind: str, buttons: Iterable, lang: str) -> list:
    out = []
    for b in buttons or []:
        key = b.get("key") if isinstance(b, dict) else getattr(b, "key", "")
        label = b.get("label") if isinstance(b, dict) else getattr(b, "label", "")
        if not label or key == "cancel":
            continue
        eff = effect(kind, key, lang)
        out.append(f"{clean(label)} — {eff}" if eff else clean(label))
    return out


def finalize(text: str, kind: str, buttons: Iterable, lang: str) -> str:
    """The ONE place a decision card body gets its final shape: legacy text is
    normalized, the options block is (re)built from the real buttons. PURE."""
    body = text or ""
    if not is_layout(body):
        body = normalize(body, lang, kind=kind)
    body = without_options(body)
    opts = options_lines(kind, buttons, lang)
    if opts:
        block = "\n".join(["", H_OPTS[1 if is_ar(lang) else 0]] + opts)
        body = body + "\n" + _bidi(block, lang)
    return body


# ── legacy text -> the layout (nothing dropped) ──────────────────────────

_TRACKER_RX = re.compile(r"(✓|▶).*(←|→)|(←|→).*(✓|▶)")
_TYPED_RX = re.compile(r"^\s*(Reply|ردّ|رد|Or type|Your input helps)\s*[:：]?\s*/project\b|"
                       r"/project (answer|approve|change|go|comment)\b", re.I)
_LEGEND_SENT_RX = re.compile(r"^\s*\S{1,3}\s+[^=.]{1,40}\s=\s")
_EMOJI_HEAD = re.compile(r"^([^\w\s«\"'(\[\u0600-\u06FF]{1,3})\s+")
_ITEM_RX = re.compile(r"^(•|-|✓|\d+[.)]|✅|⚠️|⚠|❌|🧹|🗑️|⏳)\s*")
_DEFAULT_TITLE = {
    "spec_fix": ("⛔ Step not done", "⛔ خطوة ما خلصت"),
    "spec_cleared": ("✅ Re-checked: step is fine", "✅ إعادة الفحص: الخطوة سليمة"),
    "spec_hold": ("⏸️ Steps on hold", "⏸️ خطوات واقفة"),
    "spec_run": ("🧪 Needs your run", "🧪 بدها تشغيل منكم"),
    "spec_retry": ("🔁 Step stopped", "🔁 خطوة وقفت"),
    "spec_no_pr": ("❓ Step has no PR", "❓ خطوة بلا PR"),
    "question": ("❓ I need your answer", "❓ بحاجة جوابك"),
    "qchoice": ("❓ A question before I continue", "❓ سؤال قبل ما كمّل"),
    "replan": ("🧭 I changed the plan", "🧭 غيّرت الخطة"),
    "checkin": ("🧭 Before the next goal", "🧭 قبل الهدف الجاي"),
    "milestone_done": ("🏁 Goal done?", "🏁 الهدف خلص؟"),
    "plan": ("🗺️ The plan", "🗺️ الخطة"),
    "charter": ("📄 Project sheet", "📄 ورقة المشروع"),
    "stale_decision": ("🗂️ Old decision", "🗂️ قرار قديم"),
    "consult": ("📝 Your input", "📝 رأيك"),
    "arch": ("🏗️ Architecture", "🏗️ المعمارية"),
    "reuse": ("♻️ It already exists", "♻️ في شي موجود"),
}
_DEFAULT_REC = {
    "spec_fix": ("Fix it — the step is redone inside its bounds.",
                 "صلّحها — بعيد الخطوة بحدودها."),
    "spec_hold": ("Retry the stopped step first.", "جرّب الخطوة اللي وقفت أول."),
    "spec_retry": ("Try again — it was an infrastructure hiccup.",
                   "جرّب مرة تانية — كانت مشكلة بالبنية."),
    "question": ("Answer in a few words — I won't guess.", "جاوب بكلمتين — ما رح خمّن."),
    "checkin": ("If nothing changed on your side, press ✅ Go.",
                "إذا ما تغيّر شي عندك، اكبس ✅ يلا."),
    "milestone_done": ("Try it; if it works, press ✅ Done.", "جرّبه، وإذا مزبوط اكبس ✅ خلص."),
    "consult": ("Add a note if you see a risk.", "ضيف ملاحظة إذا شايف خطر."),
}


def default_title(kind: str, lang: str) -> str:
    d = _DEFAULT_TITLE.get(kind)
    return (d[1] if is_ar(lang) else d[0]) if d else ""


def default_rec(kind: str, lang: str) -> str:
    d = _DEFAULT_REC.get(kind)
    return (d[1] if is_ar(lang) else d[0]) if d else ""


def _rec_of(line: str) -> str:
    s = re.sub(r"^💡\s*", "", line)
    s = re.sub(r"^(My recommendation|Recommendation|توصيتي|التوصية)\s*[:：]\s*", "", s)
    sents = [x.strip() for x in re.split(r"(?<=[.!؟?])\s+", s) if x.strip()]
    keep = [x for x in sents if not _LEGEND_SENT_RX.match(x)]
    return " ".join(keep[:1] or sents[:1])


def _is_legend(line: str) -> bool:
    parts = [p.strip() for p in line.split(" · ")]
    return len(parts) >= 2 and all(_EMOJI_HEAD.match(p + " ") and len(p) <= 40 for p in parts)


def normalize(body: str, lang: str, *, kind: str = "") -> str:
    """Any card text -> the layout. Tracker / typed-command lines and inline option
    legends are dropped (the options block replaces them); every other line is
    kept: plain lines under «شو صار», a 'Header:' line followed by a list becomes
    its own section, the 💡 line the recommendation. PURE."""
    if is_layout(body):
        return body
    raw = [ln for ln in clean(body).splitlines()
           if not _TRACKER_RX.search(ln) and not _TYPED_RX.search(ln)]
    project = ""
    while raw and not raw[0].strip():
        raw.pop(0)
    if raw and raw[0].strip().startswith("📁 "):
        project = raw.pop(0).strip()[2:].strip()
    rec, rest = "", []
    for ln in raw:
        s = ln.strip()
        if s.startswith("💡"):
            rec = rec or _rec_of(s)
        elif s and _is_legend(s):
            continue
        else:
            rest.append(ln)
    while rest and not rest[0].strip():
        rest.pop(0)
    first = rest.pop(0).strip() if rest else ""
    title, lead = first, ""
    if len(first) > TITLE_MAX:
        m = re.match(r"^(.{4,}?)(?::\s+|\s+—\s+|:$)(.*)$", first)
        if m and len(m.group(1).strip()) <= TITLE_MAX:
            title, lead = m.group(1).strip(), m.group(2).strip()
        else:
            title, lead = default_title(kind, lang) or short(first, TITLE_MAX), first
    if not title:
        title = default_title(kind, lang) or "📌"
    if not _EMOJI_HEAD.match(title + " "):
        dt = default_title(kind, lang)
        title = f"{dt.split(' ', 1)[0] if dt else '📌'} {title}"
    what, sections, cur = ([lead] if lead else []), [], None
    for ln in rest:
        s = ln.strip()
        if not s:
            cur = None
            continue
        item = bool(_ITEM_RX.match(s)) or ln.startswith(" ")
        if s.endswith(":") and len(s) <= 90 and not item:
            cur = (s, [])
            sections.append(cur)
        elif cur is not None and item:
            cur[1].append(s)
        else:
            cur = None
            what.append(s)
    emoji, _, ttl = title.partition(" ")
    lay = Layout(emoji=emoji, title=ttl, lang=lang, project=project, what=[],
                 sections=sections, rec=rec or default_rec(kind, lang))
    text = compose(lay).split("\n")
    if what:   # compose() keeps 3 "what" lines max — a legacy body keeps all of its lines
        at = 2 if project else 1
        head = (H_QUESTION if kind in QUESTION_KINDS else H_WHAT)[1 if is_ar(lang) else 0]
        block = ["", head] + [_bullet(w) for w in what]
        text[at:at] = [rtl_line(x) if is_ar(lang) else x for x in block]
    return "\n".join(text)


def insert_notes(body: str, notes: Iterable[str], lang: str) -> str:
    """Lines right under the title / context (e.g. «سؤال 2 من 3», a lost-answer notice)."""
    notes = [clean(n).strip() for n in notes or [] if clean(n).strip()]
    if not notes:
        return body
    lines = (body or "").split("\n")
    i = 1
    while i < len(lines) and _plain_line(lines[i]) and _plain_line(lines[i]) not in HEADERS:
        i += 1
    lines[i:i] = [rtl_line(n) if is_ar(lang) else n for n in notes]
    return "\n".join(lines)


def parse(body: str) -> dict:
    """{title, context, notes, what, sections, rec, options} — the web inbox shows the
    same card as the chat. PURE."""
    lines = [strip_bidi(x) for x in (body or "").split("\n")]
    out = {"title": "", "context": "", "notes": [], "what": [], "sections": [], "rec": "",
           "options": []}
    if not lines or not lines[0].strip():
        return out
    out["title"] = lines[0].strip()
    i = 1
    while i < len(lines) and lines[i].strip() and lines[i].strip() not in HEADERS:
        if not out["context"]:
            out["context"] = lines[i].strip()
        else:
            out["notes"].append(lines[i].strip())
        i += 1
    cur = None
    for ln in lines[i:]:
        s = ln.strip()
        if not s:
            cur = None
        elif s in H_WHAT or s in H_QUESTION:
            cur = "what"
        elif s in H_REC:
            cur = "rec"
        elif s in H_OPTS:
            cur = "options"
        elif cur is None:
            cur = "sec"
            out["sections"].append({"header": s, "lines": []})
        elif cur == "what":
            out["what"].append(re.sub(r"^•\s*", "", s))
        elif cur == "rec":
            out["rec"] = (out["rec"] + " " + s).strip()
        elif cur == "options":
            label, _, eff = s.partition(" — ")
            out["options"].append({"label": label.strip(), "effect": eff.strip()})
        else:
            out["sections"][-1]["lines"].append(s)
    return out


# ── per-channel rendering ────────────────────────────────────────────────

def _strong(lines: list) -> set:
    """Indexes of the lines shown bold: the title + every section header."""
    out = {0} if lines else set()
    for i, ln in enumerate(lines):
        p = _plain_line(ln)
        if i and p and (p in HEADERS or (p.endswith(":") and len(p) <= 90 and i > 1
                                         and not _plain_line(lines[i - 1]))):
            out.add(i)
    return out


def _split_lead(e: str) -> tuple:
    lead = e[: len(e) - len(e.lstrip(RLM))]
    return lead, e[len(lead):]


def html_text(text: str) -> str:
    """parse_mode=HTML: everything escaped; the title + headers <b>. PURE."""
    lines = (text or "").strip("\n").split("\n")
    strong = _strong(lines)
    out = []
    on = links.enabled()
    for i, ln in enumerate(lines):
        e = links.html_line(ln) if on else html.escape(ln, quote=False)
        if i in strong and _plain_line(e):
            lead, rest = _split_lead(e)
            e = f"{lead}<b>{rest}</b>"
        out.append(e)
    return "\n".join(out)


def _mrkdwn_esc(s: str) -> str:
    s = s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    # a literal * _ ~ in content must never pair up into formatting
    return re.sub(r"([*_~\x60])", "\u2060\\1\u2060", s)


def mrkdwn_text(text: str) -> str:
    lines = (text or "").strip("\n").split("\n")
    strong = _strong(lines)
    out = []
    on = links.enabled()
    for i, ln in enumerate(lines):
        # a URL is a <url|label> link, never escaped / U+2060-split
        e = links.angle_line(ln, _mrkdwn_esc) if on else _mrkdwn_esc(ln)
        if i in strong and _plain_line(e):
            lead, rest = _split_lead(e)
            e = f"{lead}*{rest}*"
        out.append(e)
    return "\n".join(out)


def numbered_text(text: str, numbered: bool = True) -> str:
    """WhatsApp: title + headers *bold*; option lines numbered (reply 1 / 2 / 3)."""
    lines = (text or "").strip("\n").split("\n")
    strong = _strong(lines)
    out, in_opts, n = [], False, 0
    for i, ln in enumerate(lines):
        p = _plain_line(ln)
        e = ln if i in strong else _wa_soft(ln)
        if p in H_OPTS:
            in_opts = True
        elif in_opts and p and numbered:
            n += 1
            lead, rest = _split_lead(e)
            e = f"{lead}{n}. {rest}"
        if i in strong and p:
            lead, rest = _split_lead(e)
            e = f"{lead}*{rest}*"
        out.append(e)
    return "\n".join(out)


def _wa_soft(ln: str) -> str:
    """A literal * / ~ can't pair into WhatsApp bold / strike — outside URLs only."""
    def soft(x: str) -> str:
        return x.replace("*", "∗").replace("~", "∼")
    return links.map_text(ln, soft) if links.enabled() else soft(ln)


def plain(text: str) -> str:
    return (text or "").strip("\n")
