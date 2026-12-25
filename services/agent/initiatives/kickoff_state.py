"""initiatives/kickoff_state.py — the kickoff discussion state (R3.1). Pure.

Reuses the /feature design-loop shape (v2/feature_design*: one owner of the
loop, explicit exit words, bounded rounds, decided-vs-open state) at PROJECT
scope. The state lives on initiatives.charter_json["kickoff"], NOT on the 30-min
chat session, so the discussion is resumable after the session expires.

Stages: repos → discuss → review → approved (| cancelled)
  repos    — pick the tenant repos this project touches (skippable: "skip").
  discuss  — Squad asks one question at a time (slot bank below), challenges
             contradictions, proposes alternatives and flags risks. An LLM turn
             (kickoff.py) may enrich it; the deterministic rules here always
             guarantee >= 1 question, >= 1 challenge/alternative and a risks
             list BEFORE a charter is drafted.
  review   — charter vN shown; the A approves (exact words) or replies with a
             change (→ back to discuss, then vN+1).

Quality fix 2026-10-26 (owner run, "The funnels in acme"): the sheet is a
SYNTHESIS. Each turn the LLM rewrites the whole understanding from the full
conversation (merge_synthesis) and REPLACES the slots — the raw reply that
apply_answer files as a fallback never survives a synthesis; fillers ("you
guide me", "yes 3-5 steps") and verbatim lines are never slot items; "I don't
know / you guide me" become open questions where Squad proposes; resolved
topics are never re-asked; risks are recorded once (similar() dedupe).
"""
from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Any, Optional

from initiatives import charter as ch

STAGES = ("repos", "discuss", "review", "approved", "cancelled")
MAX_ROUNDS = 12

# Slot question bank (en, ar). Order = asking order. "existing" is asked for
# continuation projects only.
SLOTS: tuple = (
    ("goal", "What should be true when this project is done? How will you know it worked?",
     "شو لازم يكون صار لما يخلص المشروع؟ وكيف رح تعرف إنه نجح؟"),
    ("users", "Who will use this — your customers, your team, or both?",
     "مين رح يستخدم هالشي — عملاءك، فريقك، ولا الاثنين؟"),
    ("existing", "What already exists today that must keep working?",
     "شو الموجود هلأ ولازم يضل شغّال؟"),
    ("scope_in", "What must this project include? List the main things.",
     "شو لازم يكون داخل المشروع؟ عدّد الأشياء الرئيسية."),
    ("scope_out", "What should be deliberately left OUT for now?",
     "شو الأشياء اللي منتركها برّا المشروع حالياً؟"),
    ("constraints", "Any deadline, provider, budget or rule that must be respected?",
     "في موعد، مزوّد خدمة، ميزانية أو قاعدة لازم نلتزم فيها؟"),
    # Phase 5: NEW builds only — asked once; "you choose" → Squad proposes one
    ("stack", "Any tech stack you need (language, framework, database, hosting)? If you're not "
              "sure, say 'you choose' and I'll propose one that fits.",
     "في تقنيات لازم نستعملها (لغة، framework، قاعدة بيانات، استضافة)؟ إذا مش متأكد قول «انت "
     "اختار» وبقترح شي بيناسب."),
)
REQUIRED = ("goal", "scope_in", "scope_out")
_LIST_SLOTS = ("scope_in", "scope_out")

_APPROVE = {"approve", "approved", "i approve", "yes approve", "موافق", "موافقة", "اعتمد",
            "اعتمدها", "أوافق", "اوافق"}
_CANCEL = {"cancel", "stop", "abort", "exit", "quit", "إلغاء", "الغاء", "ألغِ", "بطّل", "بطل"}
_DRAFT = {"draft", "charter", "write it", "write the charter", "write the sheet", "done",
          "اكتب الورقة", "اكتبها", "خلصنا", "جاهز"}
_SKIP = {"skip", "later", "تخطي", "تخطى", "بعدين"}
# A reply (or one line of it) that answers nothing by itself: "I don't know",
# "you guide me", "yes 3-5 steps". It is NEVER a slot item (owner run
# 2026-10-26: these landed under "Not included"); "don't know / guide me"
# become an open question where Squad proposes.
_FILLER = re.compile(r"(\b(i\s+)?(don'?t|do not|dont)\s+know\b|\byou\s+(guide|decide|choose|tell|"
                     r"suggest|pick)\b|\bguide me\b|\bnot sure\b|\bno idea\b|\bup to you\b|"
                     r"\bwhatever you\b|"
                     r"ما\s*بعرف|مش\s*عارف|مو\s*متأكد|مش\s*متأكد|انت\s*قرر|إنت\s*قرر|اقترح\s*علي)",
                     re.I)
# a bare confirmation ("Yes 3-5 steps", "ok", "إي") answers the question it
# follows — short only, so "No mobile app for now" stays a real item
_AFFIRM = re.compile(r"^\s*(yes|yeah|yep|ok|okay|sure|right|exactly|correct|اي|إي|ايوه|نعم|"
                     r"أكيد|اكيد|تمام)\b", re.I)
_DELEGATE = re.compile(r"(\byou\s+(guide|decide|choose|tell|suggest|pick)\b|\bguide me\b|"
                       r"\bup to you\b|\b(i\s+)?(don'?t|do not|dont)\s+know\b|\bno idea\b|"
                       r"انت\s*قرر|إنت\s*قرر|ما\s*بعرف|مش\s*عارف|اقترح)", re.I)
_UNSURE = re.compile(r"(not sure|don'?t know|no idea|\?\s*$|مش متأكد|مو متأكد|ما بعرف|مش عارف)",
                     re.I)
# measurable / observable goal: a number, a time, or "X can <do something>"
_MEASURE = re.compile(r"(\d|%|when |once |after | can | able to |لما|بعد|عندما|نسبة|يقدر|بقدر|"
                      r"تقدر|يستطيع)", re.I)

_RISK_RULES: tuple = (
    (re.compile(r"(pay|stripe|tamara|tabby|checkout|refund|دفع|تمارا|تابي|سترايب|فلوس)", re.I),
     "Payments: refunds, failed webhooks and double charges need careful tests.",
     "الدفع: الاسترجاع وفشل الـwebhooks والدفع المكرر بدهم اختبار دقيق."),
    (re.compile(r"(login|auth|sso|password|otp|تسجيل الدخول|كلمة السر|دخول)", re.I),
     "Login changes can lock users out — a safe way back is needed.",
     "تغييرات الدخول ممكن تقفل الحساب على المستخدمين — لازم طريق رجوع آمن."),
    # moving / changing data only — reading data (e.g. "academy data by
    # academyId") is not a data-loss risk (owner run 2026-10-26)
    (re.compile(r"(migrat|database change|schema change|move (the |our )?data|moving data|"
                r"data (migration|import|move)|import(ing)? (the |our )?data|delete data|"
                r"نقل البيانات|ترحيل|قاعدة البيانات)", re.I),
     "Moving or changing data can lose records — needs a backup and a check.",
     "نقل أو تغيير البيانات ممكن يضيّع سجلات — بدها نسخة احتياطية وفحص."),
    (re.compile(r"(deadline|asap|urgent|week|موعد|بسرعة|مستعجل|أسبوع|اسبوع)", re.I),
     "Tight timing: scope may need trimming to make the date.",
     "الوقت ضيق: ممكن نحتاج نقلل الشغل لنلحق الموعد."),
)


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def t(en: str, ar: str, lang: str) -> str:
    return ar if (lang or "").startswith("ar") else en


def _norm(text: str) -> str:
    return (text or "").strip().lower().strip(".!؟?")


def is_approve(text: str) -> bool:
    return _norm(text) in _APPROVE


def is_cancel(text: str) -> bool:
    if _norm(text) in _CANCEL:
        return True
    # Same cancel vocabulary as every other intake ("الغي", "وقف", "stop please",
    # "cancel — …"); a cancel word followed by real content stays an answer.
    try:
        from v2.orchestration.text_intents import is_cancel_intent  # noqa: PLC0415
        return is_cancel_intent(text)
    except Exception as e:  # noqa: BLE001
        from observability.logging import get_logger  # noqa: PLC0415
        get_logger("initiatives.kickoff_state").warning("kickoff.cancel_intent_failed",
                                                        error=type(e).__name__)
        return False


def is_draft_request(text: str) -> bool:
    return _norm(text) in _DRAFT


def is_skip(text: str) -> bool:
    return _norm(text) in _SKIP


def new_state(*, kind: str, lang: str, idea: str = "") -> dict:
    st = {"stage": "repos", "kind": kind, "lang": lang, "round": 0, "turns": [],
          "slots": {}, "asked": [], "pending": None, "challenges": [], "alternatives": [],
          "risks": [], "contradictions": [], "decisions": [], "assumptions": [],
          "unsure": [], "charter_version": 0, "jev": [],
          # kickoff quality fix 2026-10-26: the sheet is a SYNTHESIS
          "open_questions": [], "resolved": [], "context_repos": [], "facts": {},
          "shown_risks": [], "raw_slots": [], "summary": ""}
    if idea:
        st["slots"]["goal"] = idea.strip()[:1000]
    return st


def add_turn(state: dict, role: str, text: str, user_id: str = "") -> None:
    turns = state.setdefault("turns", [])
    turns.append({"role": role, "text": (text or "")[:2000], "at": now_iso(),
                  **({"user_id": user_id} if user_id else {})})
    del turns[:-60]  # bounded transcript


def slot_bank(kind: str) -> list:
    if kind == "continuation":
        return [s for s in SLOTS if s[0] != "stack"]
    return [s for s in SLOTS if s[0] != "existing"]


def next_question(state: dict) -> Optional[tuple]:
    """(slot, en, ar) for the first empty slot that is not resolved, or None."""
    filled = state.get("slots") or {}
    resolved = set(state.get("resolved") or [])
    for slot, en, ar in slot_bank(state.get("kind") or "continuation"):
        if slot not in filled and slot not in resolved:
            if slot == "stack":
                return (slot, *stack_question(state.get("stacks") or ""))
            return slot, en, ar
    return None


def stack_question(stacks_line: str) -> tuple:
    """(en, ar) — the new build's stack question, grounded in the existing
    systems' stacks (initiatives/stacks.py) when known. PURE."""
    if not stacks_line:
        return (next(s[1] for s in SLOTS if s[0] == "stack"),
                next(s[2] for s in SLOTS if s[0] == "stack"))
    return (f"Which language/framework and which database should the new code use? Your "
            f"existing systems: {stacks_line}. The same as one of them, or something else? "
            f"(Hosting too, if it matters.)",
            f"شو اللغة/الـframework وشو قاعدة البيانات للكود الجديد؟ أنظمتك الموجودة: "
            f"{stacks_line}. نفس واحد منهم، ولا شي تاني؟ (والاستضافة إذا بتفرق.)")


def _plain(text: str) -> str:
    return (text or "").replace("\u2019", "'").replace("\u2018", "'").replace("\u02bc", "'")


def is_filler(text: str) -> bool:
    s = _plain(text)
    return bool(_FILLER.search(s)) or (bool(_AFFIRM.search(s)) and len(s.split()) <= 6)


def _words(text: str) -> set:
    return {w for w in re.findall(r"\w+", (text or "").lower()) if len(w) > 2}


def similar(a: str, b: str, threshold: float = 0.5) -> bool:
    """Same point said twice (word-set overlap) — risks / questions dedupe."""
    wa, wb = _words(a), _words(b)
    if not wa or not wb:
        return (a or "").strip().lower() == (b or "").strip().lower()
    return len(wa & wb) / max(1, min(len(wa), len(wb))) >= threshold


_RISK_STOP = frozenset((
    "the", "and", "for", "with", "from", "this", "that", "these", "those", "into", "over",
    "may", "might", "will", "would", "could", "can", "should", "must", "not", "nobody", "no",
    "one", "any", "all", "its", "our", "your", "their", "them", "they", "you", "are", "was",
    "were", "been", "being", "have", "has", "had", "does", "did", "doing", "than", "then",
    "much", "more", "most", "very", "also", "only", "just", "later", "time", "when", "where",
    "what", "which", "who", "how", "there", "here", "out", "off", "too", "get", "gets",
    "take", "takes", "make", "makes", "so", "if", "it", "be", "is", "of", "to", "in", "on",
    "at", "by", "or", "an", "as"))


def _stem(w: str) -> str:
    for suf in ("ing", "ed", "es", "er", "ly", "s"):
        if len(w) > len(suf) + 3 and w.endswith(suf):
            return w[: -len(suf)]
    return w


def _risk_stems(text: str) -> set:
    return {_stem(w) for w in re.findall(r"[^\W\d_]+", (text or "").lower())
            if len(w) > 2 and w not in _RISK_STOP}


def similar_risk(a: str, b: str) -> bool:
    """Same risk said twice in other words (Phase-4 dry run: two phrasings of
    'the copied design drifts / nobody owns it'). Content-word stems: most of
    the shorter one's stems shared, or a solid Jaccard overlap. Pure."""
    if similar(a, b):
        return True
    sa, sb = _risk_stems(a), _risk_stems(b)
    if not sa or not sb:
        return False
    shared = len(sa & sb)
    if shared < 3:
        return False
    return shared / min(len(sa), len(sb)) >= 0.5 or shared / len(sa | sb) >= 0.34


def dedupe_risks(risks: list) -> list:
    """Keep the first of every group of near-duplicate risks. Pure."""
    out: list = []
    for r in risks or []:
        s = str(r or "").strip()
        if s and not any(similar_risk(s, x) for x in out):
            out.append(s)
    return out


def add_risk(state: dict, text: str) -> bool:
    """Record a risk once — a re-worded repeat of a known risk is dropped."""
    s = str(text or "").strip()[:400]
    if not s or any(similar_risk(s, r) for r in state.get("risks") or []):
        return False
    state.setdefault("risks", []).append(s)
    return True


def add_open_question(state: dict, text: str, proposal: str = "") -> bool:
    q = str(text or "").strip()[:300]
    if not q:
        return False
    oq = state.setdefault("open_questions", [])
    for o in oq:
        if similar(q, o.get("text") or "", 0.6):
            if proposal and not o.get("proposal"):
                o["proposal"] = str(proposal)[:300]
            return False
    oq.append({"text": q, "proposal": str(proposal or "").strip()[:300]})
    del oq[:-12]
    return True


_EXCLUDE_CUE = re.compile(r"\b(not|no|later|out|without|skip|exclud\w*|won'?t|don'?t|never|"
                          r"postpone\w*|defer\w*|phase 2|next version)\b|بدون|مش|بعدين|لاحق|"
                          r"ما رح|مو", re.I)


def raw_looks_pasted(item: str, user_lines: list[str], *, exclusion: bool = False) -> bool:
    """A slot item that is a user's raw words, not a synthesis: a filler; for
    an exclusion slot (scope_out) also a whole user line of >= 6 words copied
    verbatim that does not say "leave out / later"."""
    s = (item or "").strip().lower().strip(".!?؟ ")
    if not s:
        return True
    if is_filler(s):
        return True
    if not exclusion or len(s.split()) < 6 or _EXCLUDE_CUE.search(s):
        return False
    for ln in user_lines:
        for part in re.split(r"[\n]+", ln or ""):
            p = part.strip().lower().strip(".!?؟ ")
            if p and (p == s or (len(p.split()) >= 6 and p in s and len(p) > 0.8 * len(s))):
                return True
    return False


def ask(state: dict) -> Optional[str]:
    """Pick the next question, mark it pending, return its text (in lang)."""
    q = next_question(state)
    if not q:
        state["pending"] = None
        return None
    slot, en, ar = q
    state["pending"] = slot
    text = t(en, ar, state.get("lang") or "en")
    if text not in state.setdefault("asked", []):
        state["asked"].append(text)
    return text


def earlier_answers(state: dict) -> list[str]:
    """The user's replies — clarifying questions excluded (never answers)."""
    return [tr["text"] for tr in state.get("turns") or []
            if tr.get("role") == "user" and tr.get("kind") != "question"]


# ── the open question (owner bug 2026-10-26: a counter-question was filed as
# the answer and the sheet was drafted) ──────────────────────────────────
# state["open_ask"] = the ONE question Squad is waiting on: {question,
# suggestion, topic, blocking, at}. A reply only closes it when
# initiatives/clarify.py says it is an answer / change — a clarifying
# question keeps it open (Squad explains and asks it again). No sheet is
# drafted while a BLOCKING ask (repo scope, stack / language / database, a
# required slot) is open.

BLOCKING_TOPICS = {"target_repos", "repos", "repo_scope", "repo", "scope", "stack",
                   "language", "framework", "database", "db", "architecture",
                   "build_location", "goal", "scope_in", "scope_out"}
_BLOCKING_RX = re.compile(
    r"(\brepos?\b|\brepositor|\bstack\b|\blanguage\b|\bframework\b|\bdatabase\b|\bdb\b|"
    r"\bsql\b|\bwhich (systems?|apps?|services?)\b|ريبو|لغة|قاعدة البيانات|قاعدة بيانات|"
    r"framework)", re.I)
_LABELLED = re.compile(r"^\s*(?:❓\s*)?(question|سؤال)\s*:\s*(.+)$", re.I)
_LABELLED_SUG = re.compile(r"^\s*(?:💡\s*)?(suggestion|اقتراح)\s*:\s*(.+)$", re.I)


def is_blocking(question: str, topic: str = "") -> bool:
    return (topic or "").strip().lower() in BLOCKING_TOPICS or bool(
        _BLOCKING_RX.search(question or ""))


def set_open(state: dict, question: str, *, suggestion: str = "", topic: str = "") -> None:
    if not (question or "").strip():
        state.pop("open_ask", None)
        return
    state["open_ask"] = {"question": question.strip()[:600], "suggestion": (suggestion or "")
                         .strip()[:600], "topic": (topic or "").strip()[:60],
                         "blocking": is_blocking(question, topic), "at": now_iso()}


def close_open(state: dict, how: str) -> None:
    ask = state.pop("open_ask", None)
    if ask:
        done = state.setdefault("answered_asks", [])
        done.append({"question": ask.get("question"), "topic": ask.get("topic"), "how": how,
                     "at": now_iso()})
        del done[:-40]


def parse_ask(text: str) -> dict:
    """{question, suggestion} from a labelled Squad turn ("❓ Question: …"). PURE."""
    q = s = ""
    for ln in (text or "").split("\n"):
        m = _LABELLED.match(ln)
        if m and not q:
            q = m.group(2).strip()
        m = _LABELLED_SUG.match(ln)
        if m and not s:
            s = m.group(2).strip()
    return {"question": q, "suggestion": s} if q else {}


def last_ask(state: dict, before: Optional[int] = None) -> dict:
    """The open ask, else the last labelled question Squad sent (states from
    before 2026-10-26 have no open_ask). before = a turn index bound."""
    if before is None and state.get("open_ask"):
        return dict(state["open_ask"])
    turns = (state.get("turns") or [])[:before]
    for tr in reversed(turns):
        if tr.get("role") == "squad":
            ask = parse_ask(tr.get("text") or "")
            if ask:
                return {**ask, "topic": "", "blocking": is_blocking(ask["question"])}
    return {}


def mark_question_turn(state: dict) -> None:
    """The latest user turn is a clarifying question, not an answer."""
    turns = state.get("turns") or []
    if turns and turns[-1].get("role") == "user":
        turns[-1]["kind"] = "question"


def apply_answer(state: dict, text: str) -> Optional[str]:
    """Record a reply into the pending slot. Returns the slot filled."""
    slot = state.get("pending")
    if not slot:
        return None
    raw = (text or "").strip()
    if _UNSURE.search(_plain(raw)):
        state.setdefault("unsure", []).append(slot)
    question = next((t(en, ar, state.get("lang") or "en") for s, en, ar in SLOTS if s == slot), "")
    if slot in _LIST_SLOTS:
        items = ch.split_items(raw)
        kept = [x for x in items if not is_filler(x) and not (
            slot == "scope_out" and raw_looks_pasted(x, [x], exclusion=True))]
        if items and not kept:
            # "I don't know / you guide me" is not an item → an open question
            # where Squad proposes; the slot is resolved (not re-asked)
            add_open_question(state, question, "")
            _add_unique(state, "resolved", slot)
            state["pending"] = None
            state["_raw_slot"] = slot
            return slot
        state["slots"][slot] = kept or ([ch.NONE] if ch.is_none_answer(raw) else [raw[:300]])
    elif slot not in REQUIRED and _DELEGATE.search(_plain(raw)) and len(raw.split()) <= 12:
        add_open_question(state, question, "")
        _add_unique(state, "resolved", slot)
        state["pending"] = None
        state["_raw_slot"] = slot
        return slot
    else:
        state["slots"][slot] = raw[:1000]
    _add_unique(state, "raw_slots", slot)
    state["pending"] = None
    # The raw reply is the fallback for this slot; the LLM pass of the SAME turn
    # (merge_llm) may replace it with what it read from these words — a reply
    # that answers several things at once must not land whole in one slot
    # (sandbox run 2026-10-25: a long answer to "leave OUT?" became 10 bogus
    # out-of-scope items and false "both included and left out" challenges).
    state["_raw_slot"] = slot
    return slot


def _add_unique(state: dict, key: str, item: str) -> bool:
    lst = state.setdefault(key, [])
    if item and item not in lst:
        lst.append(item)
        return True
    return False


def scope_overlap(state: dict) -> list[str]:
    """Deterministic contradiction: the same thing both in and out of scope."""
    s = state.get("slots") or {}
    ins = [x.lower() for x in s.get("scope_in") or [] if x != ch.NONE]
    outs = [x.lower() for x in s.get("scope_out") or [] if x != ch.NONE]
    return [o for o in outs if any(o in i or i in o for i in ins)]


def challenge_rules(state: dict) -> list[str]:
    """Deterministic challenges/alternatives for the current slots. Adds new
    ones to the state; returns the NEW texts (in lang)."""
    lang = state.get("lang") or "en"
    s = state.get("slots") or {}
    new: list[str] = []
    goal = s.get("goal") or ""
    if goal and not _MEASURE.search(goal) and "goal" not in state.get("_ch_done", []):
        state.setdefault("_ch_done", []).append("goal")
        txt = t("Challenge: how will success be measured? A number or a visible result helps "
                "(e.g. 'customers can pay with Tamara at checkout').",
                "تحدّي: كيف رح ينقاس النجاح؟ رقم أو نتيجة واضحة بتساعد "
                "(مثلاً «العميل بقدر يدفع بتمارا بصفحة الدفع»).", lang)
        if _add_unique(state, "challenges", txt):
            new.append(txt)
    if s.get("scope_out") == [ch.NONE] and "out" not in state.get("_ch_done", []):
        state.setdefault("_ch_done", []).append("out")
        last = next((x for x in reversed(s.get("scope_in") or []) if x != ch.NONE), "")
        txt = t("Challenge: leaving nothing out usually makes projects slip."
                + (f" Could '{last}' wait for a later project?" if last else ""),
                "تحدّي: لما ما نترك شي برّا، المشروع عادة بيتأخر."
                + (f" ممكن «{last}» يستنى لمشروع بعدين؟" if last else ""), lang)
        if _add_unique(state, "challenges", txt):
            new.append(txt)
    ins = [x for x in s.get("scope_in") or [] if x != ch.NONE]
    if len(ins) > 5 and "big" not in state.get("_ch_done", []):
        state.setdefault("_ch_done", []).append("big")
        txt = t(f"Alternative: start with {', '.join(ins[:3])} as the first goal, then the rest.",
                f"بديل: البداية بـ {', '.join(ins[:3])} كهدف أول، وبعدين الباقي.", lang)
        if _add_unique(state, "alternatives", txt):
            new.append(txt)
    for o in scope_overlap(state):
        txt = t(f"This looks contradictory: '{o}' is both included and left out. Which one?",
                f"في تناقض: «{o}» داخل المشروع وبرّاه بنفس الوقت. أيّا الصح؟", lang)
        if _add_unique(state, "challenges", txt):
            state.setdefault("contradictions", []).append({"source": "rules", "item": o})
            new.append(txt)
    return new


def ensure_alternative(state: dict) -> Optional[str]:
    """R3.1: at least one challenge/alternative before drafting."""
    if state.get("challenges") or state.get("alternatives"):
        return None
    lang = state.get("lang") or "en"
    first = next((x for x in (state.get("slots") or {}).get("scope_in") or []
                  if x != ch.NONE), "")
    txt = t(f"Alternative: deliver '{first}' first as a small win, then the rest."
            if first else "Alternative: start with the smallest useful piece first, then grow.",
            f"بديل: منسلّم «{first}» أول كخطوة صغيرة ناجحة، وبعدين الباقي."
            if first else "بديل: البداية بأصغر جزء مفيد، وبعدين التكبير.", lang)
    state.setdefault("alternatives", []).append(txt)
    return txt


def risk_rules(state: dict) -> list[str]:
    """Deterministic risks from the discussion text. Always >= 1 (kind risk)."""
    lang = state.get("lang") or "en"
    s = state.get("slots") or {}
    blob = " ".join([str(v) if not isinstance(v, list) else " ".join(v) for v in s.values()]
                    + earlier_answers(state))
    new: list[str] = []
    for rx, en, ar in _RISK_RULES:
        if rx.search(blob) and _add_unique(state, "risks", t(en, ar, lang)):
            new.append(t(en, ar, lang))
    if state.get("kind") == "continuation":
        txt = t("Existing code may already do part of this — the inventory step checks it "
                "before anything is built.",
                "ممكن يكون في كود موجود بيعمل جزء من هالشي — خطوة الجرد بتتأكد قبل ما نبني.", lang)
    else:
        txt = t("New work may clash with existing pages, tables or settings — a conflict "
                "check runs first.",
                "الشغل الجديد ممكن يتعارض مع صفحات أو جداول أو إعدادات موجودة — رح ينعمل فحص "
                "تعارض أول.", lang)
    if _add_unique(state, "risks", txt):
        new.append(txt)
    return new


def requirements_met(state: dict) -> bool:
    """Deterministic floor before ANY charter draft (R3.1)."""
    s = state.get("slots") or {}
    resolved = set(state.get("resolved") or [])
    return (all(s.get(k) or (k == "scope_out" and k in resolved) for k in REQUIRED)
            and bool(state.get("asked"))
            and bool(state.get("challenges") or state.get("alternatives"))
            and bool(state.get("risks")))


def ready_to_draft(state: dict, *, forced: bool = False) -> bool:
    """Deterministic 'enough info to plan?': requirements met AND (every slot
    asked, or the user explicitly asked for the draft, or the round cap)."""
    if not requirements_met(state):
        return False
    return forced or next_question(state) is None or int(state.get("round") or 0) >= MAX_ROUNDS


def assumptions_from(state: dict) -> list[dict]:
    lang = state.get("lang") or "en"
    out = list(state.get("assumptions") or [])
    names = {"goal": t("the goal", "الهدف", lang), "users": t("who uses it", "المستخدمين", lang),
             "existing": t("what exists today", "الموجود حالياً", lang),
             "scope_in": t("what is included", "المحتوى", lang),
             "scope_out": t("what is left out", "المستثنى", lang),
             "constraints": t("deadlines and rules", "المواعيد والقواعد", lang)}
    for slot in state.get("unsure") or []:
        out.append({"text": t(f"Assumed: a best guess for {names.get(slot, slot)} — to confirm.",
                              f"افتراض: أفضل تخمين لـ{names.get(slot, slot)} — بدها تأكيد.", lang),
                    "impact": "high" if slot in REQUIRED else "medium"})
    if state.get("kind") == "continuation":
        out.append({"text": t("Assumed: the selected repos hold the current, live code.",
                              "افتراض: الريبوهات المختارة فيها الكود الحالي الشغّال.", lang),
                    "impact": "high"})
    return out


def decisions_from(state: dict) -> list[str]:
    lang = state.get("lang") or "en"
    s = state.get("slots") or {}
    out = list(state.get("decisions") or [])
    if s.get("users") and not ch.is_none_answer(s["users"]):
        out.append(t(f"Main users: {s['users']}", f"المستخدمين الأساسيين: {s['users']}", lang))
    if s.get("constraints") and isinstance(s["constraints"], str) \
            and not ch.is_none_answer(s["constraints"]):
        out.append(t(f"Must respect: {s['constraints']}", f"لازم نلتزم بـ: {s['constraints']}",
                     lang))
    return out


def charter_from(state: dict, *, repos: Any = ()) -> dict:
    s = state.get("slots") or {}
    version = int(state.get("charter_version") or 0) + 1
    oq = [(o.get("text") or "") + (f" (Squad proposes: {o['proposal']})" if o.get("proposal")
                                   else "")
          for o in state.get("open_questions") or [] if o.get("text")]
    cons = list(s.get("constraints")) if isinstance(s.get("constraints"), list) else []
    stack = str(s.get("stack") or "").strip()
    if (state.get("kind") == "new" and stack and not is_filler(stack)
            and not any(str(c).lower().startswith("stack:") for c in cons)):
        cons.append(f"Stack: {stack[:300]}")
    return ch.build(goal=s.get("goal") or "", scope_in=s.get("scope_in") or [],
                    scope_out=s.get("scope_out") or [], decisions=decisions_from(state),
                    assumptions=assumptions_from(state),
                    risks=dedupe_risks(state.get("risks") or []),
                    version=version, kind=state.get("kind") or "continuation", repos=repos,
                    summary=state.get("summary") or "", open_questions=oq,
                    context_repos=[c.get("name") or c.get("project_id")
                                   for c in state.get("context_repos") or []],
                    constraints=cons)


SYNTH_SLOTS = ("goal", "users", "existing", "scope_in", "scope_out", "constraints", "stack")
_SYNTH_LISTS = ("scope_in", "scope_out", "constraints")


def _clean_items(v, user_lines: list[str], limit: int = 12, *,
                 exclusion: bool = False) -> list[str]:
    raw = v if isinstance(v, (list, tuple)) else ch.split_items(v)
    out: list[str] = []
    for x in raw:
        s = str(x or "").strip()[:300]
        if s and not ch.is_none_answer(s) \
                and not raw_looks_pasted(s, user_lines, exclusion=exclusion) and s not in out:
            out.append(s)
    return out[:limit]


def valid_synthesis(out) -> bool:
    return isinstance(out, dict) and isinstance(out.get("understanding"), dict) and bool(
        str((out["understanding"] or {}).get("goal") or "").strip())


def merge_synthesis(state: dict, out: dict, *, fresh: bool = False) -> dict:
    """Fold the LLM's per-turn SYNTHESIS of the whole conversation into the
    state (kickoff quality fix 2026-10-26). The synthesis REPLACES the slots:
    a raw reply filled by apply_answer never survives it (root cause of the
    owner run: the raw reply stayed whenever the LLM did not echo that slot);
    a slot synthesised earlier is kept when this turn says nothing about it.
    Every item is checked: fillers ("you guide me", "yes 3-5 steps") and
    verbatim user lines are dropped. fresh=True (redraft): nothing from the
    old slots survives. Returns {"next", "noted", "context_systems", "ready",
    "new_risks"} for the turn composer."""
    state.pop("_raw_slot", None)
    user_lines = earlier_answers(state)
    und = out.get("understanding") or {}
    slots = state.setdefault("slots", {})
    raw = set(state.get("raw_slots") or [])
    if fresh:
        raw |= set(slots)
    for key in SYNTH_SLOTS:
        val = und.get(key)
        if key in _SYNTH_LISTS:
            items = _clean_items(val, user_lines, exclusion=(key == "scope_out"))
            if items:
                slots[key] = items
            elif key in raw:
                slots.pop(key, None)
        else:
            s = " ".join(str(x) for x in val) if isinstance(val, list) else str(val or "")
            s = s.strip()[:1000]
            if s and not raw_looks_pasted(s, user_lines):
                slots[key] = s
            elif key in raw:
                slots.pop(key, None)
    state["raw_slots"] = []
    decisions: list[str] = []
    new_risks: list[str] = []
    for d in (out.get("decisions") or [])[:12]:
        text = (d.get("text") if isinstance(d, dict) else d) or ""
        text = str(text).strip()[:300]
        if not text or raw_looks_pasted(text, user_lines):
            continue
        risk = str((d.get("risk") if isinstance(d, dict) else "") or "").strip()
        decisions.append(text)
        if risk and add_risk(state, risk[:300]):
            new_risks.append(risk[:300])
    if decisions or fresh:
        state["decisions"] = decisions
    oqs = out.get("open_questions")
    if isinstance(oqs, list) and (oqs or fresh):
        state["open_questions"] = []
        for o in oqs[:10]:
            if isinstance(o, dict):
                add_open_question(state, o.get("text") or "", o.get("proposal") or "")
            else:
                add_open_question(state, str(o or ""), "")
    for a in (out.get("assumptions") or [])[:8]:
        if isinstance(a, dict) and a.get("text"):
            txt = str(a["text"])[:300]
            if not any(similar(txt, x.get("text") or "", 0.7)
                       for x in state.get("assumptions") or []):
                state.setdefault("assumptions", []).append(
                    {"text": txt, "impact": str(a.get("impact") or "medium")})
    for r in (out.get("risks") or [])[:5]:
        if add_risk(state, r):
            new_risks.append(str(r).strip()[:400])
    for topic in out.get("resolved_topics") or []:
        _add_unique(state, "resolved", str(topic or "").strip().lower()[:60])
    for k in SYNTH_SLOTS:   # a synthesised slot is a resolved topic
        if k in slots:
            _add_unique(state, "resolved", k)
    summary = str(out.get("summary") or "").strip()
    if summary:
        state["summary"] = summary[:1200]
    nxt = out.get("next") if isinstance(out.get("next"), dict) else {}
    if nxt.get("risk") and add_risk(state, nxt["risk"]):
        new_risks.append(str(nxt["risk"]).strip()[:400])
    if nxt.get("suggestion"):
        _add_unique(state, "alternatives", str(nxt["suggestion"]).strip()[:400])
    if nxt.get("challenge"):
        _add_unique(state, "challenges", str(nxt["challenge"]).strip()[:400])
    return {"next": nxt, "noted": str(out.get("noted") or "").strip()[:400],
            "context_systems": [str(x)[:80] for x in (out.get("context_systems") or [])][:8],
            "ready": bool(out.get("ready")), "new_risks": new_risks}


def merge_llm(state: dict, out: dict, *, override: bool = False) -> list[str]:
    """Fold a validated LLM turn into the state; returns the new lines to show
    (challenges / alternatives / risks / a follow-up question).

    Slots: an empty slot is filled; the slot this turn's raw reply just filled
    (apply_answer) is replaced by the LLM's reading of the same words; an
    explicit change request (override=True, the review stage) may correct any
    slot. Slots answered in EARLIER turns are never overwritten otherwise."""
    raw_slot = state.pop("_raw_slot", None) if isinstance(state, dict) else None
    if not isinstance(out, dict):
        return []
    shown: list[str] = []
    for key in ("challenges", "alternatives", "risks"):
        for item in (out.get(key) or [])[:3]:
            s = str(item or "").strip()[:400]
            if s and _add_unique(state, key, s):
                shown.append(s)
    for d in (out.get("decisions") or [])[:5]:
        _add_unique(state, "decisions", str(d or "").strip()[:300])
    for a in (out.get("assumptions") or [])[:5]:
        if isinstance(a, dict) and a.get("text"):
            state.setdefault("assumptions", []).append(
                {"text": str(a["text"])[:300], "impact": str(a.get("impact") or "medium")})
    for slot, val in (out.get("slots") or {}).items():
        if slot in dict((s[0], 1) for s in SLOTS) and val and (
                slot not in state["slots"] or override or slot == raw_slot):
            state["slots"][slot] = (ch.split_items(val) if slot in _LIST_SLOTS
                                    else str(val)[:1000])
    return shown
