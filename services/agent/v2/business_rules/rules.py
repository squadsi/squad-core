"""Business acceptance rules - the PURE core.

Squad checked that the code RUNS, not that the business logic is RIGHT: the Acme funnel wizard let a
Downsell priced above its Upsell publish, sold the main product again as the Upsell, and nobody - planner,
executor, journey - had a rule saying it was wrong. Before planning, Squad now writes the request's acceptance
rules from three sources:

  code      the rules the product already enforces (code_rules.extract: validators, publish rules, DB
            constraints of the feature the domain map picked) - keep them, extend them, never weaken them;
  practice  well-known domain practice, each stated with a one-line WHY (practice.RULES + what the model adds);
  request   what the request itself asks for.

Each rule is tagged must (blocks: the executor implements it, the journey asserts it) or advice, and how it is
tested: journey | unit | manual. A rule may depend on a business DECISION the code and the request do not
settle (block vs warn, a ratio ...). Squad asks ONE question (the first unsettled, unsafe decision of a must
rule) with a recommended default - never one per rule, never when the default is safe.

  SYSTEM / prompt(...)   the model call that merges the three sources
  normalize(...)         model answer (or {} -> deterministic fallback) -> the rule record
  pick_question(rec, t)  the ONE decision to ask about, or None
  planner_section(rec)   binding protected-planner block
  executor_law(rec)      must rules for the executor's task
  journey_goals(rec)     testable rules as journey goals (fix #1 turns them into steps / assertions)
  table(rec, rows)       the rules ✅/❌ table for the PR body
  plan_missing(rec, p)   must rules a plan does not reference (one corrective re-plan)
"""
from __future__ import annotations

import hashlib
import json
import re
from typing import Any, Optional

from v2.business_rules import code_rules as cr
from v2.business_rules import practice as pr

VERSION = 1
KEY = "business_rules"
ANSWER_MARK = "[business-rule decision answered"
MAX_RULES = 12
LEVELS = ("must", "advice")
TESTS = ("journey", "unit", "manual")
SOURCES = ("code", "practice", "request")
# Explicit wording only: "advise the owner" or "fix the publish error" must not settle block-vs-warn.
_SETTLE = {
    "block": re.compile(r"\b(?:block|prevent|refuse|reject|stop|disallow|forbid)\w*\s+(?:the\s+)?(?:publish\w*|"
                        r"sav(?:e|ing)|it|them)\b|\b(?:must|should|can)\s*(?:not|n't)\s+(?:be\s+)?publish\w*|"
                        r"منع النشر|امنع النشر|يمنع النشر|يمنع نشر|ما ينشر|لا ينشر|ما ينحفظ|لا يسمح بالنشر", re.I),
    "warn": re.compile(r"\b(?:just|only)\s+(?:warn|advise|suggest)\w*|\bwarn(?:ing)?s?\b|"
                       r"(?:publish|save)\w*\s+(?:anyway|with a warning)|تحذير|ينبه|نبه|بس ينصح|بس نصيحة", re.I),
}
_RATIO = re.compile(r"\d+\s*(%|x\b|×|percent|بالمية|بالمئة|ضعف|اضعاف|أضعاف)", re.I)

SYSTEM = """You write the BUSINESS ACCEPTANCE RULES of a software change request before it is planned: the rules that must be true for the result to be RIGHT for the business, not just for the code to run.

Sources (use all three):
1. CODE: rules the product already enforces (given below with file names). Keep the ones this request touches.
2. PRACTICE: well-known practice of the domain. Candidates are given; keep the ones that apply to THIS request, drop the others, and add any other well-known rule a domain expert would expect. State each with a one-line why.
3. REQUEST: what the request itself asks for, as checkable rules.

For every rule return:
{"text": one checkable sentence, "why": one line, "source": "code"|"practice"|"request", "practice_id": the candidate id or "",
 "level": "must" (the result is wrong without it) | "advice" (good practice, never blocks),
 "test": "journey" (provable by a user walking the product: an action that must succeed or must be refused) | "unit" (provable by a unit test) | "manual",
 "check": how a test proves it (e.g. "publish with a Downsell above the Upsell -> refused 422"),
 "covered_by_code": the code rule code/text that already enforces it, or "",
 "decision": only when the rule needs a BUSINESS choice that neither the code nor the request settles (block vs warn, a ratio or threshold): {"key", "question", "question_ar", "options": [2-3 short options], "options_ar", "default": index of the recommended option, "safe": true when applying the default without asking cannot hurt the owner, "why"} - else null}

Rules: at most 12 rules, most important first; only rules relevant to this request; never invent code that is not listed; do not restate generic engineering hygiene (tests, logging, code style) as business rules; a routine change (copy, styling, a bug fix with an obvious expected behaviour) needs few or no rules and no decision.
Return JSON only: {"domain": short name, "rules": [ ... ]}"""


def _s(v: Any, n: int = 300) -> str:
    return re.sub(r"\s+", " ", str(v or "")).strip()[:n]


def req_hash(text: Any) -> str:
    return hashlib.sha256(_s(text, 20000).encode()).hexdigest()[:16]


def prompt(request: str, *, practice: list, code: list, domain_map: str = "") -> str:
    """The user message of the model call (JSON)."""
    return json.dumps({
        "request": str(request or "")[:5000],
        "practice_candidates": [{k: r.get(k) for k in ("id", "text", "why", "level", "test", "check")}
                                | ({"decision": {k: v for k, v in pr.decision_of(r).items() if k != "key"}
                                    | {"key": pr.decision_of(r).get("key")}} if pr.decision_of(r) else {})
                                for r in practice][:24],
        "code_rules": [{"code": r.get("code"), "text": r.get("text"), "where": r.get("where")} for r in code][:30],
        "feature_domain_map": str(domain_map or "")[:2500],
    }, ensure_ascii=False)


def answered(text: Any) -> dict:
    """PURE. {decision key: answer} the request text already carries (from the ONE question)."""
    out = {}
    for m in re.finditer(re.escape(ANSWER_MARK) + r":\s*([\w.\-]+)\]\s*Question:.*?Answer:\s*(.+)", str(text or "")):
        out[m.group(1)] = _s(m.group(2), 200)
    return out


def settled(decision: dict, text: str, code_covered: bool) -> Optional[str]:
    """PURE. How the code / request already settle a decision ('' / None = not settled)."""
    key = str(decision.get("key") or "")
    ans = answered(text)
    if key and key in ans:
        return f"owner answer: {ans[key]}"
    if ANSWER_MARK in str(text or "") and not key:
        return "owner answered"
    if code_covered:
        return "the code already enforces it"
    low = str(text or "")
    opts = " ".join(str(o) for o in decision.get("options") or []).lower()
    if "block" in opts or "warn" in opts:
        b, w = bool(_SETTLE["block"].search(low)), bool(_SETTLE["warn"].search(low))
        if b != w:
            return "the request says: " + ("block" if b else "warn")
    if re.search(r"ratio|percent|threshold|range|%|x\b", opts + " " + str(decision.get("question") or ""), re.I) \
            and _RATIO.search(low):
        return "the request gives the numbers"
    return None


def _decision(d: Any) -> dict:
    if not isinstance(d, dict) or not d.get("question"):
        return {}
    opts = [_s(o, 140) for o in (d.get("options") or []) if _s(o)][:3]
    if len(opts) < 2:
        return {}
    raw = str(d.get("default") if d.get("default") is not None else "0").strip()
    dflt = max(0, min(len(opts) - 1, int(raw))) if raw.isdigit() else 0
    opts_ar = [_s(o, 140) for o in (d.get("options_ar") or []) if _s(o)][:3]
    return {"key": _s(d.get("key") or re.sub(r"\W+", "_", _s(d.get("question"), 40).lower()), 60),
            "question": _s(d.get("question"), 400), "question_ar": _s(d.get("question_ar"), 400),
            "options": opts, "options_ar": opts_ar if len(opts_ar) == len(opts) else [],
            "default": dflt, "safe": d.get("safe") is not False, "why": _s(d.get("why"), 240)}


def _rule(raw: dict, practice_ids: dict) -> Optional[dict]:
    if not isinstance(raw, dict):
        return None
    base = practice_ids.get(str(raw.get("practice_id") or "")) or {}
    text = _s(raw.get("text") or base.get("text"), 300)
    if not text:
        return None
    src = str(raw.get("source") or ("practice" if base else "request")).lower()
    lvl = str(raw.get("level") or base.get("level") or "must").lower()
    tst = str(raw.get("test") or base.get("test") or "unit").lower()
    dec = _decision(raw.get("decision")) or (_decision(pr.decision_of(base)) if base else {})
    if base and pr.decision_of(base):          # a curated decision is asked exactly as the table states it
        dec = _decision(pr.decision_of(base))
        cur = pr.decision_of(base)
        dec.update(key=cur["key"], safe=bool(cur.get("safe")), options_ar=list(cur.get("options_ar") or []),
                   question_ar=cur.get("question_ar") or "")
    return {"text": text, "why": _s(raw.get("why") or base.get("why"), 240),
            "source": src if src in SOURCES else "practice",
            "practice_id": base.get("id") or "", "level": lvl if lvl in LEVELS else "must",
            "test": tst if tst in TESTS else "unit", "check": _s(raw.get("check") or base.get("check"), 240),
            "covered_by_code": _s(raw.get("covered_by_code"), 160), "decision": dec or None}


def _fallback(request: str, practice: list, code: list) -> list:
    """No model: the domain's practice rules + the code rules the request names (deterministic)."""
    words = {w for w in re.findall(r"[a-z]{4,}", str(request or "").lower())}
    out = [dict(r, source="practice", practice_id=r["id"]) for r in practice]
    for c in code:
        hay = (c.get("code", "") + " " + c.get("text", "")).lower().replace("_", " ")
        if len(words & set(re.findall(r"[a-z]{4,}", hay))) >= 2:
            out.append({"text": f"Keep: {c['text']}", "why": f"the product already enforces it ({c['where']}).",
                        "source": "code", "level": "must", "test": "unit", "check": c.get("code") or "",
                        "covered_by_code": c.get("code") or c["text"]})
    return out


def normalize(answer: Any, *, request: str, practice: list, code: list, term: str = "",
              model_used: bool = True) -> dict:
    """PURE. The rule record: ids BR-1.., levels, tests, decisions resolved against code + request."""
    ids = {r["id"]: r for r in practice}
    raws = (answer or {}).get("rules") if isinstance(answer, dict) else None
    src = "model" if isinstance(raws, list) and raws else "fallback"
    if src == "fallback":
        raws = _fallback(request, practice, code)
    rules: list = []
    seen: set = set()
    for raw in raws or []:
        r = _rule(raw, ids)
        if not r or r["text"].lower() in seen:
            continue
        seen.add(r["text"].lower())
        rules.append(r)
        if len(rules) >= MAX_RULES:
            break
    for i, r in enumerate(rules, 1):
        r["id"] = f"BR-{i}"
        if r.get("practice_id") and not r.get("covered_by_code"):
            r["covered_by_code"] = pr.covered_by(r["practice_id"], code)
        d = r.get("decision")
        if d:
            how = settled(d, request, bool(r.get("covered_by_code")))
            ans = answered(request).get(d["key"])
            d["settled"] = how or ""
            d["chosen"] = ans or d["options"][d["default"]]
    return {"v": VERSION, "rules": rules, "code_rules": code[:cr.MAX_RULES], "term": term,
            "domain": _s((answer or {}).get("domain") if isinstance(answer, dict) else "", 40),
            "source": src if model_used else "fallback", "req": req_hash(request)}


def pick_question(rec: Optional[dict]) -> Optional[dict]:
    """PURE. The ONE decision worth asking: a must rule's decision that is unsafe to default and that neither the
    code nor the request settles. Rules sharing that decision are listed with it. None = ask nothing."""
    rules = (rec or {}).get("rules") or []
    for r in rules:
        d = r.get("decision") or {}
        if r.get("level") != "must" or not d or d.get("safe") is not False or d.get("settled"):
            continue
        same = [x["id"] for x in rules if (x.get("decision") or {}).get("key") == d["key"]]
        return {**d, "rule_ids": same, "rule_text": r["text"]}
    return None


def _ar(lang: str, text: str = "") -> bool:
    return str(lang or "").startswith("ar") or bool(re.search(r"[\u0600-\u06FF]", str(text or "")))


def question_text(q: dict, lang: str = "en", text: str = "") -> str:
    """The ONE plain question with the recommended default first."""
    ar = _ar(lang, text) and bool(q.get("question_ar"))
    opts = q.get("options_ar") if ar and q.get("options_ar") else q.get("options") or []
    d = int(q.get("default") or 0)
    nums = ["1️⃣", "2️⃣", "3️⃣"]
    lines = ["❓ سؤال واحد قبل ما خطط:" if ar else "❓ One question before I plan:",
             q.get("question_ar") if ar else q.get("question")]
    for i, o in enumerate(opts):
        tag = (" (أنصح فيه)" if ar else " (recommended)") if i == d else ""
        lines.append(f"{nums[i]} {o}{tag}")
    if q.get("why") and not ar:
        lines.append(f"Why it matters: {q['why']}")
    lines.append(f"جاوب بـ {' أو '.join(str(i + 1) for i in range(len(opts)))} (أو اكتب جوابك). إذا ما في فرق "
                 f"عندك، رح أمشي بـ {d + 1}." if ar else
                 f"Reply {' or '.join(str(i + 1) for i in range(len(opts)))} (or write your answer). If you have "
                 f"no preference I'll go with {d + 1}.")
    return "\n".join(x for x in lines if x)


def map_answer(q: dict, text: Any) -> str:
    """'1' / '2' / words -> the chosen option (English); free text is kept as written."""
    s = _s(text, 400)
    low = s.lower()
    opts = q.get("options") or []
    digits = {"1": 0, "١": 0, "1️⃣": 0, "2": 1, "٢": 1, "2️⃣": 1, "3": 2, "٣": 2, "3️⃣": 2}
    tok = re.sub(r"[\s.!،,)]+$", "", low)
    if tok in digits and digits[tok] < len(opts):
        return opts[digits[tok]]
    if re.fullmatch(r"(ok|okay|yes|sure|fine|default|recommended|تمام|ماشي|اوكي|نعم|اي|أي|موافق)\W*", low):
        return opts[int(q.get("default") or 0)] if opts else s
    b, w = bool(_SETTLE["block"].search(s)), bool(_SETTLE["warn"].search(s))
    for i, o in enumerate(opts):
        ol = o.lower()
        if (b and not w and "block" in ol) or (w and not b and "warn" in ol):
            return opts[i]
    return s


def clarified(original: str, q: dict, answer: str) -> str:
    return (f"{str(original or '').strip()}\n\n{ANSWER_MARK}: {q.get('key')}] Question: {q.get('question')} "
            f"Answer: {map_answer(q, answer)}")


def _line(r: dict, with_why: bool = True) -> str:
    d = r.get("decision") or {}
    dec = ""
    if d:
        how = d.get("settled") or ("default, not asked" if d.get("safe") is not False else "recommended default")
        dec = f" Decision: {d.get('chosen')} ({how})."
    cov = f" Already enforced by code: {r['covered_by_code']} - keep it." if r.get("covered_by_code") else ""
    return (f"- {r['id']} [{r['level']} · {r['test']} · {r['source']}] {r['text']}"
            + (f" Why: {r['why']}" if with_why and r.get("why") else "")
            + (f" Check: {r['check']}." if r.get("check") else "") + dec + cov)


def planner_section(rec: Optional[dict], limit: int = 4200) -> str:
    """PURE. The binding block of the protected planner context ('' when there is no rule)."""
    rules = (rec or {}).get("rules") or []
    code = (rec or {}).get("code_rules") or []
    if not rules and not code:
        return ""
    out = ["## BUSINESS ACCEPTANCE RULES (binding - the result must be RIGHT for the business, not only run)"]
    if rules:
        out.append("Every MUST rule has to hold when this request is done. Implement each one in the canonical "
                   "owner of its concept (see the domain map) - server-side where the data is saved / published, "
                   "never only in the UI. In your plan, name the rule id (BR-n) in the step / executor_brief that "
                   "implements it, or write 'BR-n: not in this step - <which step does it>'. Advice rules may be "
                   "shown to the user as hints but never block.")
        out += [_line(r) for r in rules]
    if code:
        out.append("Rules the code already enforces for this feature (keep them; extend, never weaken or "
                   "duplicate them):")
        out += ["- " + ln for ln in cr.render(code[:14])]
    text = "\n".join(out)
    return text if len(text) <= limit else text[:limit - 30].rsplit("\n", 1)[0] + "\n[rules truncated]"


def must_rules(rec: Optional[dict]) -> list:
    return [r for r in (rec or {}).get("rules") or [] if r.get("level") == "must"]


def executor_law(rec: Optional[dict], limit: int = 2400) -> str:
    """PURE. Prepended to the executor's task: the must rules it has to keep true."""
    must = must_rules(rec)
    if not must:
        return ""
    body = "\n".join(_line(r, with_why=False) for r in must)
    return ("BUSINESS RULES (MUST) for this request - written before planning from the product's code, domain "
            "practice and the request. If the code you change is where a rule is decided (validation, publish, "
            "save, checkout ...), implement it there, server-side, with a clear error the user can read. Never "
            "weaken a rule the code already enforces.\n" + body)[:limit] + "\n\n"


def journey_goals(rec: Optional[dict]) -> list:
    """PURE. One goal per journey-testable rule; fix #1's journey derivation turns each into steps/assertions."""
    out = []
    for r in (rec or {}).get("rules") or []:
        if r.get("test") != "journey":
            continue
        dec = (r.get("decision") or {}).get("chosen")
        out.append(f"RULE {r['id']} ({r['level']}): {r['text']}" + (f" [decision: {dec}]" if dec else "")
                   + (f" - assert: {r['check']}" if r.get("check") else ""))
    return out


def rule_status(rule: dict, rows: list) -> tuple:
    """PURE. (mark, detail) of one rule from the journey rows: steps whose id starts with the rule id."""
    rid = rule["id"].lower()
    hits = [s for r in rows or [] for s in r.get("steps") or []
            if str(s.get("id") or "").lower().replace("_", "-").startswith(rid)]
    if rule.get("test") != "journey":
        return ("☐", "unit test" if rule.get("test") == "unit" else "manual check")
    if not hits:
        return ("—", "not walked")
    bad = [s for s in hits if not s.get("ok")]
    if bad:
        return ("❌", _s(bad[0].get("detail"), 110))
    return ("✅", _s(hits[-1].get("detail"), 80))


def table(rec: Optional[dict], rows: Optional[list] = None) -> str:
    """PURE. Markdown table of the rules for the PR body ('' when none)."""
    rules = (rec or {}).get("rules") or []
    if not rules:
        return ""
    lines = ["#### 📏 Business rules", "", "| Rule | Level | Test | Result |", "|---|---|---|---|"]
    for r in rules:
        mark, det = rule_status(r, rows or [])
        cell = _s(f"{r['id']} {r['text']}", 150).replace("|", "/")
        lines.append(f"| {cell} | {r['level']} | {r['test']} | {mark} {det.replace('|', '/')} |")
    return "\n".join(lines)


_LEVEL_AR = {"must": "إلزامية", "should": "مستحسنة", "may": "اختيارية"}
_TEST_AR = {"journey": "مسار المستخدم", "unit": "اختبار وحدة", "manual": "فحص يدوي"}
_DET_AR = {"not walked": "لم يُجرَّب", "unit test": "اختبار وحدة", "manual check": "فحص يدوي"}


def table_ar(rec: Optional[dict], rows: Optional[list] = None, tr: Optional[dict] = None) -> str:
    """PURE. The rules table in Modern Standard Arabic: fixed
    headers / levels / results; a rule's text is its MSA rendering from tr (else as written when it is
    already Arabic, else the rule id only); step details verbatim in code spans."""
    rules = (rec or {}).get("rules") or []
    if not rules:
        return ""
    lines = ["#### 📏 قواعد العمل", "", "| القاعدة | المستوى | الاختبار | النتيجة |", "|---|---|---|---|"]
    for r in rules:
        mark, det = rule_status(r, rows or [])
        txt = (tr or {}).get(str(r.get("text") or "")) or (
            str(r.get("text") or "") if re.search("[\u0600-\u06FF]", str(r.get("text") or "")) else "")
        cell = ("`" + str(r["id"]) + "` " + _s(txt, 150)).replace("|", "/").strip()
        d = _DET_AR.get(det) or ("`" + det.replace("`", "'").replace("|", "/") + "`" if det else "")
        lines.append(f"| {cell} | {_LEVEL_AR.get(str(r.get('level')), str(r.get('level')))} | "
                     f"{_TEST_AR.get(str(r.get('test')), str(r.get('test')))} | {mark} {d} |")
    return "\n".join(lines)


def failed_must(rec: Optional[dict], rows: Optional[list]) -> list:
    return [r["id"] for r in must_rules(rec) if rule_status(r, rows or [])[0] == "❌"]


def plan_missing(rec: Optional[dict], plan_obj: Any) -> list:
    """PURE. NEW must rules (journey / unit; not already enforced by the code) the plan never names. Rules the code
    already enforces are kept by the executor law and need no plan line (no re-plan for routine work)."""
    text = json.dumps(plan_obj, ensure_ascii=False, default=str) if not isinstance(plan_obj, str) else plan_obj
    low = text.lower()
    return [r for r in must_rules(rec) if r.get("test") != "manual" and not r.get("covered_by_code")
            and r.get("source") != "code" and not re.search(rf"\b{re.escape(r['id'].lower())}\b", low)]


def plan_directive(missing: list) -> str:
    return "\n".join(["## BUSINESS RULES - repair pass",
                      "Your plan does not say how these MUST business rules are met. For each one, name its id in "
                      "the step / executor_brief that implements it (server-side, in the canonical owner), or "
                      "write 'BR-n: not in this step - <which step does it>'. Resubmit submit_plan."]
                     + [f"- {r['id']}: {r['text']}" for r in missing])


__all__ = ["table_ar", "ANSWER_MARK", "KEY", "SYSTEM", "VERSION", "answered", "clarified", "executor_law", "failed_must",
           "journey_goals", "map_answer", "must_rules", "normalize", "pick_question", "plan_directive",
           "plan_missing", "planner_section", "prompt", "question_text", "req_hash", "rule_status", "settled",
           "table"]
