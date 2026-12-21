"""initiatives/plain_question.py — an owner question in plain words, with buttons.

Owner (Alex, 2026-11-03 02:53 UTC, card #442): "the question is unclear, the
request is unclear, even the expected answer is unclear". The plan-assumption
card pasted the planner's own sentence (with "the pending decision" and
"milestone 6" in it) and asked "true?" about three claims at once, with no
options and a "recommendation" that only said "answer in two words".

Now every plan-assumption / step clarification card sent to an owner is
REWRITTEN by one cheap-model pass from the structured facts (the assumption or
the step's question, the step, the goal, what Squad already knows from its own
code index and the project's answered decisions) into the shared card layout:

    ❓ سؤال قبل ما كمّل
    Funnels · الهدف 6 · سعر الدورة بخطوة الدفع          <- step in plain words (<= 60)

    ليش عم إسأل:
    1–2 plain lines: what the step needs, why Squad can't decide alone

    السؤال:
    ONE question, one line

    💡 توصيتي:
    1️⃣ <option> — one-line reason

    اختياراتك:                                          <- the card's REAL buttons
    1️⃣ …   2️⃣ …   (2–4 concrete options)   ✏️ جواب تاني

An assumption that packs several claims is split (<= 3 questions on ONE card;
the buttons are then «✅ ماشي بتوصياتك» + ✏️) or the uncontested claims are
settled by Squad itself and listed. Output with internal jargon (milestone,
pending decision, assumption, decision numbers, file / class names) is
rejected and regenerated; after MAX_TRIES the old text is sent (never no card).

A button press records the option's "answer" — a plain sentence the planner
reads — through the SAME answer path as a typed answer (free text keeps
working). Card kind "qchoice" (chat/cards.py).
(feature_flags tenant > global, then env), default ON; off = today's text.
"""
from __future__ import annotations

import asyncio
import json
import re
from typing import Callable, Optional

from observability.logging import get_logger

log = get_logger(__name__)

SNAP_KEY = "plain_q"
KIND = "qchoice"
MAX_TRIES = 3
LLM_TIMEOUT_S = 45.0
NUMS = ("1️⃣", "2️⃣", "3️⃣", "4️⃣")
# the step name shares the 60-char context line with the project name and the goal
STEP_MAX, Q_MAX, WHY_MAX, OPT_MAX, REASON_MAX = 24, 160, 200, 56, 160

TITLE = ("❓ A question before I continue", "❓ سؤال قبل ما كمّل")
H_WHY = ("Why I'm asking:", "ليش عم إسأل:")
H_SETTLED = ("What I settled myself (tell me if wrong):", "اللي حسمته لحالي (صحّحني إذا غلط):")
H_Q = ("The question:", "السؤال:")
ALL_REC = ("✅ OK, go with your recommendations", "✅ ماشي بتوصياتك")


def _t(en: str, ar: str, lang: str) -> str:
    return ar if (lang or "en").startswith("ar") else en


def enabled(tenant_id: str) -> bool:
    raw = ""
    try:
        raw = ""
    except Exception as e:  # flag store down → env
        log.debug("plain_question_flag_read_failed", error=repr(e)[:160])
    raw = (raw or "on" or "on").strip().lower()
    return raw not in ("0", "off", "false", "no")


# ── validation (PURE) ────────────────────────────────────────────────────

BANNED = [
    (re.compile(r"\bmilestones?\b", re.I), "milestone"),
    (re.compile(r"\bpending decisions?\b", re.I), "pending decision"),
    (re.compile(r"\bassum(e|ed|es|ing|ptions?)\b", re.I), "assumption"),
    (re.compile(r"\bdecision\s*#?\s*\d+", re.I), "decision number"),
    (re.compile(r"\bgoal\s+\d+", re.I), "goal number"),
    (re.compile(r"\bphase\s*\d+", re.I), "phase number"),
    (re.compile(r"\b(stage|phase|milestone)\s*\d+|\b(first|second|third|fourth|fifth|sixth|"
                r"seventh|eighth|ninth|tenth|next|previous)\s+(stage|phase|milestone)s?\b",
                re.I), "stage reference"),
    (re.compile(r"(المرحلة|مرحلة|المراحل)\s*(\d+|الأولى|الاولى|الثانية|التانية|الثالثة|التالتة|"
                r"الرابعة|الخامسة|السادسة|السابعة|الثامنة|التاسعة|العاشرة|الجاية|الجاي|السابقة)"),
     "المرحلة رقم"),
    (re.compile(r"#\s?\d+"), "#number"),
    (re.compile(r"(ميلستون|مايلستون)"), "ميلستون"),
    (re.compile(r"(قرار|القرار|قرارات|القرارات)\s+(ال)?(معلّق|معلق|معلّقة|معلقة)"), "قرار معلّق"),
    (re.compile(r"افتراض"), "افتراض"),
    (re.compile(r"قرار\s*(رقم\s*)?\d+"), "قرار رقم"),
    (re.compile(r"(الهدف|هدف)\s*(رقم\s*)?\d+"), "الهدف رقم"),
    (re.compile(r"\b[\w./-]+\.(py|cs|ts|tsx|js|jsx|json|sql|csproj|sln|ya?ml|md|html|scss)\b",
                re.I), "file name"),
    (re.compile(r"\b(planner|brief|todo|spec|epic|gate|tick)s?\b", re.I), "internal word"),
]
# class / identifier names (FunnelPaymentsController, price_mode) — allowed on option labels only
_CLASS_RX = re.compile(r"\b[A-Z][a-z0-9]+(?:[A-Z][A-Za-z0-9]+){2,}\b|\b[a-z]+_[a-z_]+\b")
_AR_RX = re.compile(r"[\u0600-\u06FF]")


def jargon(s: str, *, names_ok: bool = False) -> list:
    out = [label for rx, label in BANNED if rx.search(s or "")]
    if not names_ok and _CLASS_RX.search(s or ""):
        out.append("class/identifier name")
    return out


def _txt(v) -> str:
    return " ".join(str(v or "").split())


def _pair(d, lang: str) -> str:
    if isinstance(d, dict):
        return _txt(d.get(lang))
    return _txt(d)


def _lines(d, lang: str) -> list:
    v = d.get(lang) if isinstance(d, dict) else None
    return [_txt(x) for x in v if _txt(x)] if isinstance(v, list) else []


def validate(out: dict, langs=("ar", "en")) -> list:
    """Every problem of an LLM card spec (empty list = usable). PURE."""
    errs: list = []
    if not isinstance(out, dict):
        return ["not a JSON object"]
    qs = out.get("questions")
    if not isinstance(qs, list) or not 1 <= len(qs) <= 3:
        return ["questions must be a list of 1 to 3 items"]

    def check(where: str, s: str, lang: str, n: int, *, names_ok=False):
        if not s:
            errs.append(f"{where}.{lang} is empty")
            return
        if len(s) > n:
            errs.append(f"{where}.{lang} is {len(s)} chars (max {n})")
        if lang == "ar" and not names_ok and not _AR_RX.search(s):   # a label may be a repo name
            errs.append(f"{where}.ar is not Arabic")
        if lang == "en" and _AR_RX.search(s):
            errs.append(f"{where}.en contains Arabic")
        for j in jargon(s, names_ok=names_ok):
            errs.append(f"{where}.{lang} uses an internal term ({j})")

    for lang in langs:
        check("step", _pair(out.get("step"), lang), lang, STEP_MAX)
        why = _lines(out.get("why"), lang)
        if not 1 <= len(why) <= 2:
            errs.append(f"why.{lang} must be 1 or 2 lines")
        for i, w in enumerate(why):
            check(f"why[{i}]", w, lang, WHY_MAX)
        st = _lines(out.get("settled") or {}, lang)
        if len(st) > 3:
            errs.append(f"settled.{lang} must hold at most 3 lines")
        for i, w in enumerate(st):
            check(f"settled[{i}]", w, lang, WHY_MAX)
    for qi, q in enumerate(qs):
        if not isinstance(q, dict):
            errs.append(f"questions[{qi}] is not an object")
            continue
        opts = q.get("options")
        if not isinstance(opts, list) or not 2 <= len(opts) <= 4:
            errs.append(f"questions[{qi}].options must be 2 to 4 items")
            opts = []
        rec = q.get("recommended")
        if isinstance(rec, bool) or not isinstance(rec, int) or not 1 <= rec <= max(1, len(opts)):
            errs.append(f"questions[{qi}].recommended must be the number of one option")
        for lang in langs:
            qq = _pair(q.get("q"), lang)
            check(f"questions[{qi}].q", qq, lang, Q_MAX)
            if qq and not qq.endswith(("?", "؟")):
                errs.append(f"questions[{qi}].q.{lang} must be a question ending with ?")
            if qq and qq.count("?") + qq.count("؟") > 1:
                errs.append(f"questions[{qi}].q.{lang} asks more than one thing")
            check(f"questions[{qi}].reason", _pair(q.get("reason"), lang), lang, REASON_MAX)
            labels = []
            for oi, o in enumerate(opts):
                lab = _pair((o or {}).get("label"), lang)
                check(f"questions[{qi}].options[{oi}].label", lab, lang, OPT_MAX, names_ok=True)
                if " — " in lab:
                    errs.append(f"questions[{qi}].options[{oi}].label.{lang} must not hold ' — '")
                labels.append(lab.lower())
            if len(set(labels)) != len(labels):
                errs.append(f"questions[{qi}].options.{lang} repeat each other")
        for oi, o in enumerate(opts):
            if not _txt((o or {}).get("answer")):
                errs.append(f"questions[{qi}].options[{oi}].answer is empty")
    return errs


# ── the card (PURE) ──────────────────────────────────────────────────────

def buttons(spec: dict, lang: str) -> list:
    """[{key, label, answer}] — what each button records. PURE."""
    qs = spec.get("questions") or []
    if len(qs) == 1:
        return [{"key": f"o{i + 1}", "label": f"{NUMS[i]} {_pair(o.get('label'), lang)}",
                 "answer": _txt(o.get("answer"))}
                for i, o in enumerate(qs[0].get("options") or [])]
    answers = []
    for n, q in enumerate(qs, 1):
        opts = q.get("options") or []
        o = opts[int(q.get("recommended") or 1) - 1] if opts else {}
        answers.append(f"{n}) {_txt(o.get('answer'))}")
    return [{"key": "o1", "label": _t(*ALL_REC, lang), "answer": " ".join(answers)}]


def body(spec: dict, lang: str, *, project: str = "", goal: Optional[int] = None) -> str:
    """The card text in the shared layout, ending with the «اختياراتك» block
    (chat/cards.build makes the buttons from it). PURE."""
    from chat import card_layout as cl  # noqa: PLC0415
    ar = (lang or "en").startswith("ar")
    i = 1 if ar else 0
    qs = spec.get("questions") or []
    sections = [(H_WHY[i], _lines(spec.get("why"), lang))]
    settled = _lines(spec.get("settled") or {}, lang)
    if settled:
        sections.append((H_SETTLED[i], [f"• {s}" for s in settled]))
    letters = ("أ", "ب", "ج", "د") if ar else ("a", "b", "c", "d")
    if len(qs) == 1:
        q = qs[0]
        sections.append((H_Q[i], [_pair(q.get("q"), lang)]))
        n = int(q.get("recommended") or 1)
        o = (q.get("options") or [{}])[n - 1]
        rec = f"{NUMS[n - 1]} {_pair(o.get('label'), lang)} — {_pair(q.get('reason'), lang)}"
    else:
        recs = []
        for k, q in enumerate(qs, 1):
            lines = [_pair(q.get("q"), lang)]
            lines += [f"{letters[j]}) {_pair(o.get('label'), lang)}"
                      for j, o in enumerate(q.get("options") or [])]
            sections.append((_t(f"Question {k}:", f"السؤال {k}:", lang), lines))
            n = int(q.get("recommended") or 1)
            recs.append(f"{k}{letters[n - 1]} — {_pair(q.get('reason'), lang)}")
        rec = " · ".join(recs)
    emoji, title = TITLE[i].split(" ", 1)
    lay = cl.Layout(emoji=emoji, title=title, lang=lang, project=project, goal=goal,
                    step=_pair(spec.get("step"), lang), sections=sections, rec=rec)
    text = cl.compose(lay)
    block = "\n".join(["", cl.H_OPTS[i]] + [b["label"] for b in buttons(spec, lang)])
    return text + "\n" + cl._bidi(block, lang)


def answer_for(snap: dict, key: str) -> str:
    """The recorded answer of a pressed option ('' = not an option). PURE."""
    pq = (snap or {}).get(SNAP_KEY) if isinstance(snap, dict) else None
    for b in (pq or {}).get("buttons") or []:
        if b.get("key") == key:
            return str(b.get("answer") or "")
    return ""


def has_choices(snap: dict) -> bool:
    pq = (snap or {}).get(SNAP_KEY) if isinstance(snap, dict) else None
    return bool((pq or {}).get("buttons"))


# ── the LLM pass ─────────────────────────────────────────────────────────

SYSTEM = """You rewrite a question that a software-building assistant ("Squad") must ask the \
owner of a project before it can continue a step. The owner is a busy business person, not \
an engineer of the plan. Write plain, short, everyday words: Arabic in a friendly Levantine \
register (like «شو», «منعمل», «بدك») and English in simple words.

Return ONLY JSON:
{"step": {"ar": "...", "en": "..."},
 "why": {"ar": ["1-2 lines"], "en": ["1-2 lines"]},
 "settled": {"ar": [], "en": []},
 "questions": [{"q": {"ar": "...؟", "en": "...?"},
                "options": [{"label": {"ar": "...", "en": "..."}, "answer": "..."}],
                "recommended": 1,
                "reason": {"ar": "...", "en": "..."}}]}

Rules:
- step: the step's name in plain words, very short (<= 24 chars): what it does for the product.
- why: what the step needs and why Squad can't decide alone (1-2 lines, each <= 200 chars).
- questions: ONE question when possible (one line, ONE thing, ends with ? / ؟). If the input \
packs several claims, decide the uncontested ones yourself (each in "settled", <= 3 short \
lines) and ask only what really needs the owner. At most 3 questions, only if each truly \
needs the owner.
- options: 2-4 CONCRETE choices, each one short line (<= 56 chars, no " — "), built from what \
Squad knows: existing endpoints / services listed in KNOWN (name the real one), "build a new \
endpoint in <repo>", "skip this part for now", etc. Never just yes / no. When KNOWN has a \
GET endpoint that already returns what is needed, offer it as an option and weigh it first: \
using what exists is usually the safest recommendation.
- answer: for each option ONE English sentence the build team will read as the owner's \
decision (concrete: which endpoint / repo, what to build or skip).
- recommended: the number of the option you recommend; reason: one line why.
- NEVER use internal words: milestone, pending decision, assumption, decision numbers, \
goal / phase numbers, "#123", planner, brief, spec, epic, todo, file names, class names (an \
endpoint path like GET /api/courses is fine inside an option label). In Arabic never: \
ميلستون، القرار المعلّق، افتراض.
- Never invent endpoints that are not in KNOWN; if none fits, offer building one or skipping.
- Drop every reference to the internal order or timing of the work ("before milestone 6", \
"the fifth stage", "the pending decision") — the owner can't see those; say what the step \
needs instead.
- Do not ask what DECIDED already answers; use it to settle claims instead."""


def facts(*, project: str, goal_text: str, step: str, step_brief: str, raw: str,
          evidence: list, known: list, decided: list) -> str:
    from security.secret_redactor import redact_text  # noqa: PLC0415
    parts = [f"PROJECT: {project}", f"WHAT THIS PART OF THE PROJECT DELIVERS: {goal_text[:400]}",
             f"STEP: {step}", f"STEP DETAILS: {step_brief[:900]}",
             f"WHAT SQUAD NEEDS ANSWERED (raw, internal wording):\n{raw[:1500]}"]
    if evidence:
        parts.append("WHAT SQUAD'S CODE CHECK FOUND:\n" + "\n".join(f"- {e}" for e in evidence[:6]))
    parts.append("KNOWN (from Squad's code index):\n" + ("\n".join(f"- {k}" for k in known[:20])
                                                         or "- (nothing relevant found)"))
    if decided:
        parts.append("DECIDED by the owner already:\n" + "\n".join(f"- {d}" for d in decided[:12]))
    return redact_text("\n\n".join(parts))


def _parse(raw: str) -> dict:
    s = (raw or "").strip()
    a, b = s.find("{"), s.rfind("}")
    return json.loads(s[a:b + 1]) if 0 <= a < b else {}


def _llm(messages: list) -> str:
    from claude_runner import _get_litellm_model, model_out_limit, quick_llm  # noqa: PLC0415
    cap = min(3000, model_out_limit(_get_litellm_model("metadata")[0]) or 3000)
    return quick_llm(messages, task_type="metadata", max_tokens=cap, temperature=0)


def generate(fact_text: str, llm: Optional[Callable] = None, *, clarity: bool = False,
             known: str = "") -> tuple:
    """(spec, tries, last_errors) — spec {} when no valid output after MAX_TRIES.
    Each retry tells the model exactly what was wrong. clarity (owner_clarity): the extra
    rules — no code-level question, no preset that assumes a list / document exists, and
    "questions": [] + "decide" when nothing needs the owner. PURE when llm is injected."""
    from initiatives import owner_clarity as oc  # noqa: PLC0415
    call = llm or _llm
    system = SYSTEM + (oc.SYSTEM_EXTRA if clarity else "")
    msgs = [{"role": "system", "content": system}, {"role": "user", "content": fact_text}]
    errs: list = []
    for n in range(1, MAX_TRIES + 1):
        raw = ""
        try:
            raw = call(msgs) or ""
            spec = _parse(raw)
            if clarity and oc.decide_spec_ok(spec):
                return spec, n, []
            errs = validate(spec) + (oc.validate_extra(spec, known) if clarity else [])
        except Exception as e:  # noqa: BLE001 — a bad answer is retried
            log.info("plain_question_llm_unusable", attempt=n, error=str(e)[:160])
            spec, errs = {}, [f"no valid JSON ({str(e)[:80]})"]
        if spec and not errs:
            return spec, n, []
        msgs = msgs[:2] + [{"role": "assistant", "content": raw[:6000] or "{}"},
                           {"role": "user", "content": "Rejected — fix ALL of these and return "
                            "the whole JSON again:\n- " + "\n- ".join(errs[:15])}]
    return {}, MAX_TRIES, errs


# ── context from the product's own records (never raises) ───────────────

def known_endpoints(tenant_id: str, text: str, cap: int = 20) -> list:
    """'<repo> · GET /api/x' rows of Squad's code index whose name matches the
    question's nouns (the product's own index — never customer code by hand)."""
    try:
        from atlas.db import tenant_cursor  # noqa: PLC0415
        from initiatives import entities as ent  # noqa: PLC0415
        from initiatives import store  # noqa: PLC0415
        words = [w for w, _ in ent.nouns(text).most_common(6) if len(w) >= 4]
        if not words:
            return []
        repos = {r["project_id"]: r["name"] for r in store.tenant_repos(tenant_id)}
        with tenant_cursor(tenant_id) as cur:
            cur.execute("SET LOCAL statement_timeout = '4s'")
            cur.execute("SELECT project_id, name FROM project_atlas WHERE tenant_id = %s "
                        "AND kind = 'endpoint' AND project_id = ANY(%s) AND name ILIKE ANY(%s) "
                        "ORDER BY (name ILIKE 'GET %%') DESC, length(name) LIMIT 400",
                        (tenant_id, list(repos), [f"%{w}%" for w in words]))
            rows = cur.fetchall() or []

        def rank(r):     # a read (GET) that names more of the question's nouns, short first
            n = str(r["name"]).lower()
            return (-2 * sum(w in n for w in words) - (2 if n.startswith("get ") else 0)
                    + n.count("{") * 0.5, len(n))
        out: list = []
        for r in sorted(rows, key=rank):
            line = f"{repos.get(r['project_id'], '?')} · {r['name']}"
            if line not in out:
                out.append(line)
        return out[:cap]
    except Exception as e:  # noqa: BLE001
        log.debug("plain_question_known_failed", error=str(e)[:160])
        return []


def decided_lines(tenant_id: str, iid: str) -> list:
    try:
        from initiatives import architecture  # noqa: PLC0415
        return [str(a.get("text") or "")[:240] for a in architecture.answered(tenant_id, iid)
                if a.get("text")][-12:]
    except Exception as e:  # noqa: BLE001
        log.debug("plain_question_decided_failed", error=str(e)[:160])
        return []


def goal_of(tenant_id: str, ini: dict, es: dict) -> tuple:
    """(goal number, what the goal delivers)."""
    try:
        from initiatives import plan_store  # noqa: PLC0415
        for m in plan_store.tree(tenant_id, ini["id"]) or []:
            if int(m.get("id") or 0) == int(es.get("phase_id") or 0):
                return m.get("n"), str(m.get("outcome") or m.get("title") or "")
    except Exception as e:  # noqa: BLE001
        log.debug("plain_question_goal_failed", error=str(e)[:160])
    return None, ""


async def rewrite(tenant_id: str, ini: dict, es: dict, *, raw: str,
                  evidence: Optional[list] = None, source: str = "assumption",
                  topic: str = "", llm: Optional[Callable] = None) -> dict:
    """{en, ar, snap} — the two card bodies + the snapshot part (plain_q); {}
    when the flag is off or no valid card came out (the caller sends today's
    text). Never raises."""
    try:
        if not enabled(tenant_id):
            return {}
        iid = ini.get("id") or ""
        goal, goal_text = await asyncio.to_thread(goal_of, tenant_id, ini, es)
        step = str(es.get("title") or "")
        known = await asyncio.to_thread(known_endpoints, tenant_id, f"{topic or raw}\n{step}")
        decided = await asyncio.to_thread(decided_lines, tenant_id, iid)
        ft = facts(project=str(ini.get("name") or ""), goal_text=goal_text, step=step,
                   step_brief=str(es.get("brief") or ""), raw=raw, evidence=list(evidence or []),
                   known=known, decided=decided)
        from initiatives import owner_clarity as oc  # noqa: PLC0415
        clarity = oc.enabled(tenant_id)
        from cost.context import project_scope  # noqa: PLC0415 — the card's LLM cost
        with project_scope(tenant_id=tenant_id, initiative_id=iid, project_stage="execution",
                           milestone_id=es.get("phase_id")):
            spec, tries, errs = await asyncio.wait_for(asyncio.to_thread(
                generate, ft, llm, clarity=clarity, known="\n".join(known + decided)),
                timeout=LLM_TIMEOUT_S)
        if clarity and oc.decide_spec_ok(spec):
            # nothing here needs the owner — the caller records Squad's decision
            log.info("plain_question_squad_decides", tenant_id=tenant_id, initiative_id=iid,
                     epic_spec=es.get("id"), source=source, tries=tries)
            return {"decide": spec.get("decide"), "snap": {SNAP_KEY: {
                "v": 1, "source": source, "spec": spec, "tries": tries, "raw": raw[:1500]}}}
        if not spec and clarity and any("code-level" in e for e in errs):
            # it kept asking the owner about code — that is Squad's to settle
            log.info("plain_question_code_level_decided", tenant_id=tenant_id,
                     initiative_id=iid, epic_spec=es.get("id"), source=source)
            return {"decide": {}, "snap": {}}
        if not spec:
            log.warning("plain_question_rejected", tenant_id=tenant_id, initiative_id=iid,
                        epic_spec=es.get("id"), source=source, tries=tries, errors=errs[:6])
            return {}
        name = str(ini.get("name") or "")
        out = {"en": body(spec, "en", project=name, goal=goal),
               "ar": body(spec, "ar", project=name, goal=goal)}
        out["snap"] = {SNAP_KEY: {"v": 1, "source": source, "spec": spec,
                                  "buttons": buttons(spec, "en"), "tries": tries,
                                  "raw": raw[:1500]}}
        qs = spec.get("questions") or []
        if clarity and len(qs) == 1:
            out["headline"] = {lg: "❓ " + _pair(qs[0].get("q"), lg) for lg in ("en", "ar")}
        log.info("plain_question_card", tenant_id=tenant_id, initiative_id=iid,
                 epic_spec=es.get("id"), source=source, tries=tries,
                 questions=len(spec.get("questions") or []), known=len(known))
        return out
    except Exception as e:  # noqa: BLE001 — the old card still goes out
        log.warning("plain_question_failed", epic_spec=(es or {}).get("id"), error=str(e)[:300])
        return {}


# ── reading rewrite()'s result: ONE place for every caller (2026-11-05) ──
#
# rewrite() returns one of three shapes: a card {en, ar, snap[, headline]}, Squad's own
# decision {decide, snap} (owner_clarity: nothing here needs the owner; decide may be {}
# when the model only kept asking code-level things) or {} (flag off / no usable card).
# step_watch read pq["en"] on a decide result → KeyError 'en' on every tick, no card, no
# decision, no resume (Alex, ini_ecbe33aaaa es162, 08:09 → 11:41). Callers use these two
# helpers instead of indexing the dict.

def decision(pq) -> dict:
    """{en, ar, answer} when rewrite() said Squad settles the point itself and gave a
    usable decision; {} for a card, {}, an empty decide or any odd shape. PURE."""
    if not isinstance(pq, dict) or not isinstance(pq.get("decide"), dict):
        return {}
    d = pq["decide"]
    out = {k: str(d.get(k) or "").strip() for k in ("en", "ar", "answer")}
    return out if (out["answer"] or out["en"] or out["ar"]) else {}


def is_decide(pq) -> bool:
    """rewrite() returned the 'Squad decides' shape (possibly with an empty decide). PURE."""
    return isinstance(pq, dict) and "decide" in pq


def card(pq, en: str, ar: str) -> dict:
    """{en, ar, snap, headline, plain} for an owner card: the rewritten bodies when
    rewrite() produced a whole card (both languages), else the caller's own texts with no
    snapshot part — a decide result, {} or a partial dict never raises. PURE."""
    if (isinstance(pq, dict) and not is_decide(pq) and str(pq.get("en") or "").strip()
            and str(pq.get("ar") or "").strip()):
        snap = pq.get("snap") if isinstance(pq.get("snap"), dict) else {}
        head = pq.get("headline") if isinstance(pq.get("headline"), dict) else None
        return {"en": str(pq["en"]), "ar": str(pq["ar"]), "snap": dict(snap), "headline": head,
                "plain": True}
    return {"en": en, "ar": ar, "snap": {}, "headline": None, "plain": False}


__all__ = ["KIND", "SNAP_KEY", "answer_for", "body", "buttons", "card", "decision", "enabled",
           "generate", "has_choices", "is_decide", "jargon", "rewrite", "validate"]
