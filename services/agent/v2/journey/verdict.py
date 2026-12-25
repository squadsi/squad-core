"""v2/journey/verdict.py — PURE: journey rows → the ✅/❌ table (PR body), the result-
card line, the success-gate blocker, and the honest "journey not run: <reason>".

Record shape (spec analysis key "journey", one per spec):
  {"status": "running" | "passed" | "failed" | "not_run", "reason": str,
   "rows": [walk rows], "items": n, "passed": n, "at": iso, "stack": {...}, "spec": {...}}
"""
from __future__ import annotations

import re
from typing import Optional

KEY = "journey"
BLOCKER_KIND = "journey_failed"
RUNNING, PASSED, FAILED, NOT_RUN = "running", "passed", "failed", "not_run"

SECTION_START = "<!-- sq:journey:start -->"
SECTION_END = "<!-- sq:journey:end -->"
_SECTION_RX = re.compile(re.escape(SECTION_START) + r"[\s\S]*?" + re.escape(SECTION_END) + r"\n?")


def _cell(s: str) -> str:
    return re.sub(r"\s+", " ", str(s or "")).replace("|", "/").strip()


def items(rows: list) -> list:
    """PURE. [(key, label, [rows of that item in journey order])] in first-seen order."""
    order: list = []
    by: dict = {}
    for r in rows or []:
        k = str(r.get("key") or r.get("journey") or "")
        if k not in by:
            by[k] = []
            order.append((k, str(r.get("label") or k)))
        by[k].append(r)
    return [(k, lbl, by[k]) for k, lbl in order]


def summarize(rows: list) -> dict:
    """PURE. {"status", "items", "passed", "failed": [(label, row)], "not_checkable": n}. sq-draft r7: a row the
    local copy cannot check at all (only screens of a front it does not build) is shown, never counted."""
    nc = [r for r in rows or [] if isinstance(r, dict) and r.get("not_checkable")]
    its = items([r for r in rows or [] if not (isinstance(r, dict) and r.get("not_checkable"))])
    failed = [(lbl, next(r for r in rs if not r.get("ok"))) for _k, lbl, rs in its if not all(r.get("ok") for r in rs)]
    out = {"status": (PASSED if its and not failed else FAILED), "items": len(its),
           "passed": len(its) - len(failed), "failed": failed}
    if nc:
        out["not_checkable"] = len(nc)
    return out


# sq-e2e r6 (acmeapp#135): the table cell read "… HTTP 400: A non-empty request body is" — cut mid-sentence.
# A reason is shortened only at a sentence / clause end; the first sentence is always kept whole.
_CLAUSE_END = re.compile(r"(?<=[.!?…])\s+|;\s+|\s+—\s+")


def clip(s: str, n: int) -> str:
    """PURE. s (one line) cut to <= n chars at a sentence / clause end, never inside a sentence; '…' marks more."""
    s = _cell(s)
    if len(s) <= n:
        return s
    best = 0
    for m in _CLAUSE_END.finditer(s):
        if m.start() > n:
            break
        best = m.start()
    if best:
        return s[:best].rstrip(" ;—") + " …"
    m = _CLAUSE_END.search(s)
    first = s[:m.start()] if m else s
    if len(first) <= 400:
        return first + (" …" if m else "")
    cut = first.rfind(" ", 0, 400)
    return first[:cut if cut > 0 else 400] + " …"


def short_reason(r: dict, n: int = 140) -> str:
    step = str(r.get("failed_step") or "")
    why = str(r.get("reason") or "")
    if r.get("needs_ui"):
        why = f"no UI control for {', '.join(r['needs_ui'])} — {why}"
    return clip((f"{step}: " if step and not why.startswith("not walked") else "") + why, n)


# sq-e2e r6: the journey table's column titles and ❌ cells are in the PR reader's language (rec["i18n"], filled by
# run.localize before the body is written; journey-table-lang). Calls, ids and the server's own words are inline
# code so the language layer keeps them verbatim (no half-translated "A non-empty request نص الرسالة is مطلوب").
_CALL_RX = re.compile(r"\b(?:GET|POST|PUT|PATCH|DELETE|HEAD|OPTIONS) /[^\s`]+")
_SRV_RX = re.compile(r"(HTTP \d{3}): ([^;`—…]+?)(?=;\s|\s—\s|\s…$|$)")


def _outside_code(s: str, rx: "re.Pattern", fn) -> str:
    parts = str(s or "").split("`")
    for i in range(0, len(parts), 2):
        parts[i] = rx.sub(fn, parts[i])
    return "`".join(parts)


def _wrap(m: "re.Match") -> str:
    t = m.group(0)
    core = t.rstrip(".,;:)")
    return "`" + core + "`" + t[len(core):]


def ids_of(rec: Optional[dict]) -> list:
    """PURE. The journey / step ids of a record (the only names codeify wraps — "thank-you" in a title is prose)."""
    out: set = set()
    for r in (rec or {}).get("rows") or [] if isinstance(rec, dict) else []:
        out |= {str(x) for x in (r.get("journey"), r.get("key"), r.get("failed_step")) if x}
        out |= {str(st.get("id")) for st in r.get("steps") or [] if isinstance(st, dict) and st.get("id")}
    for j in ((rec or {}).get("spec") or {}).get("journeys") or [] if isinstance(rec, dict) else []:
        out.add(str(j.get("id") or ""))
        out |= {str(s.get("id")) for s in j.get("steps") or [] if isinstance(s, dict) and s.get("id")}
    return sorted((x for x in out if x), key=len, reverse=True)


_JPATH_RX = re.compile(r"!?\$(?:\.[\w\[\]]+)+")
_SAVE_AS_RX = re.compile(r"save as ([A-Za-z_]\w*(?:, [A-Za-z_]\w*)*)")
_FIELDS_RX = re.compile(r"answer fields: ([^)`]+?)(?=\))")


def _fixups_on() -> bool:
    try:
        from v2 import pr_text_verbatim as _pvt  # noqa: PLC0415
        return _pvt.fixups_on()
    except Exception as e:  # noqa: BLE001
        _log().debug("journey.verdict.fixups_flag_failed", error=type(e).__name__)
        return False


def cut_words(s: str, n: int) -> str:
    """PURE. s cut to <= n chars at a word / list boundary (never mid-word); ' …' marks more."""
    s = str(s or "")
    if len(s) <= n:
        return s
    k = max(s.rfind(x, 0, n) for x in (" ", ",", ";", "(", ")"))
    return s[:k if k > 0 else n].rstrip(" ,;(") + " …"


def codeify(s: str, ids: Optional[list] = None) -> str:
    """PURE. API calls, the record's step / journey ids and the server's message after "HTTP nnn:" as inline code."""
    s = _outside_code(s, _SRV_RX, lambda m: f"{m.group(1)}: `{m.group(2).strip()}`")
    s = _outside_code(s, _CALL_RX, _wrap)
    if _fixups_on():
        # sq-e2e r7 (#135): «$.slug … save as slug (answer fields: id, name, type)» came back «الاسم في الرابط» /
        # «الاسم، النوع» — JSONPaths, saved variable names and answer field lists are code, kept verbatim
        s = _outside_code(s, _FIELDS_RX, lambda m: f"answer fields: `{m.group(1).strip()}`")
        s = _outside_code(s, _SAVE_AS_RX, lambda m: f"save as `{m.group(1)}`")
        s = _outside_code(s, _JPATH_RX, _wrap)
    if ids:
        rx = re.compile(r"(?<![\w`/.:-])(?:" + "|".join(re.escape(x) for x in ids) + r")(?![\w`/-])")
        s = _outside_code(s, rx, _wrap)
    return s


def _col_title(actor: str, title: str) -> str:
    return f"{actor.capitalize()} — {title}"


def texts_for(rec: Optional[dict]) -> list:
    """PURE. The English strings of the journey table a reader-language render needs (codeified)."""
    if not isinstance(rec, dict):
        return []
    out: list = []
    rows = rec.get("rows") or []
    ids = ids_of(rec)
    for r in rows:
        t = codeify(_col_title(str(r.get("actor") or ""), str(r.get("title") or r.get("journey") or "")), ids)
        if t not in out:
            out.append(t)
    for r in rows:
        if not r.get("ok"):
            for t in (codeify(short_reason(r, 160), ids), codeify(clip(str(r.get("reason") or ""), 400), ids)):
                if t and t not in out:
                    out.append(t)
    br = rec.get("business_rules") if isinstance(rec.get("business_rules"), dict) else {}
    if br.get("rules") and _verbatim_on():   # fusha3-squad: the Arabic rules table needs their MSA text too
        for r in br["rules"]:
            t = codeify(_cell(r.get("text") or ""))
            if t and t not in out and not _AR_RX.search(t):
                out.append(t)
    return out[:40]


def _tr(rec: dict, s: str) -> str:
    """The reader-language form of an English table string (as is without rec["i18n"])."""
    i18n = rec.get("i18n") if isinstance(rec, dict) else None
    if not isinstance(i18n, dict):
        return s
    c = codeify(s, ids_of(rec))
    return _cell((i18n.get("t") or {}).get(c) or c)


def _unreach_en(r: dict) -> str:
    """sq-e2e r8: a passed row with steps the local copy could not check (an AI / outside call) says which."""
    u = [str(x.get("id") or "") for x in r.get("unreachable") or [] if isinstance(x, dict)]
    return (" — ⚠️ not checkable on the local copy (AI / outside service): " + ", ".join(f"`{i}`" for i in u[:3])) if u else ""


def _unreach_ar(r: dict) -> str:
    u = [str(x.get("id") or "") for x in r.get("unreachable") or [] if isinstance(x, dict)]
    return (" — ⚠️ لا يمكن التحقق منها على النسخة المحلية (خدمة ذكاء اصطناعي أو خدمة خارجية): "
            + "، ".join(f"`{i}`" for i in u[:3])) if u else ""


def table(rows: list, rec: Optional[dict] = None) -> str:
    """PURE. Markdown: one line per item, one column per journey (actor — title)."""
    rec = rec if isinstance(rec, dict) else {}
    cols: list = []
    for r in rows or []:
        c = (str(r.get("journey")), str(r.get("actor") or ""), str(r.get("title") or r.get("journey") or ""))
        if c not in cols:
            cols.append(c)
    head = "| | " + " | ".join(_tr(rec, _cell(_col_title(a, t))) for _j, a, t in cols) + " |"
    sep = "|---|" + "---|" * len(cols)
    lines = [head, sep]
    for _k, lbl, rs in items(rows):
        by = {str(r.get("journey")): r for r in rs}
        cells = []
        for j, _a, _t in cols:
            r = by.get(j)
            if r is None:
                cells.append("—")
            elif r.get("not_checkable"):
                cells.append("⚠️ not checkable on the local copy: " + _cell(r["not_checkable"])[:120])
            elif r.get("ok"):
                last = (r.get("steps") or [{}])[-1]
                hit = re.match(r"reached ([\w\-]+)", str(last.get("detail") or ""))
                cells.append("✅" + (f" {hit.group(1)}" if hit else "") + _unreach_en(r))
            else:
                cells.append("❌ " + (_tr(rec, short_reason(r, 160)) if rec.get("i18n") else short_reason(r, 90)))
        lines.append(f"| {_cell(lbl)[:60]} | " + " | ".join(cells) + " |")
    return "\n".join(lines)


def section(rec: Optional[dict], lang: str = "en") -> str:
    """PURE. The replaceable PR-body block for a journey record ('' when none). An Arabic reader gets
    the block wholly in Modern Standard Arabic — ids and errors verbatim."""
    if not isinstance(rec, dict) or not rec.get("status"):
        return ""
    if _ar(lang) and _verbatim_on():
        return section_ar(rec)
    st = rec["status"]
    out = [SECTION_START, "### 🧭 User journeys (walked on a throwaway local copy — synthetic data, no production)", ""]
    if st == NOT_RUN:
        out.append(f"**Journey not run:** {_cell(rec.get('reason') or 'unknown reason')}.")
        out.append("")
        out.append(_nc().JOURNEY_NOT_RUN["en"] if _nc().on() else  # pr-hold-no-chores
                   "_Nothing proves yet that a real user can complete the requested journey — try it yourself "
                   "before merging._")
    elif st == RUNNING:
        out.append("⏳ Squad is building a local copy of the project and walking the user journeys of this "
                   "request (owner + logged-out visitor). The ✅/❌ table replaces this note when it finishes.")
    else:
        rows = rec.get("rows") or []
        s = summarize(rows)
        out.append(f"**{s['passed']}/{s['items']} ✅**" + (f" — {s['items'] - s['passed']} ❌" if s["failed"] else ""))
        out.append("")
        out.append(table(rows, rec))
        if s["failed"]:
            out += ["", "<details><summary>❌ what failed</summary>", ""]
            for lbl, r in s["failed"][:12]:
                why = _tr(rec, clip(str(r.get("reason") or ""), 400)) if rec.get("i18n") else _cell(r.get("reason"))[:400]
                out.append(f"- **{_cell(lbl)}** ({r.get('actor')}): {why}")
            out += ["", "</details>"]
        sr = _sr_notes(rec, "en")       # what Squad fixed itself before this result
        if sr:
            out += [""] + sr
        ev = evidence_line(rec)
        if ev:
            out += ["", ev]
        st_info = rec.get("stack") or {}
        if st_info:
            bits = [f"{k}: {_cell(v)}" for k, v in st_info.items() if v not in (None, "", [], {})][:6]
            out += ["", "_Stack: " + "; ".join(bits) + "_"]
    br = rules_table(rec)
    if br:
        out += ["", br]
    out.append(SECTION_END)
    return "\n".join(out) + "\n"


EVIDENCE_EN = "verified by the local full-stack check (built from this PR)"
EVIDENCE_AR = "انتأكّد إنه بيشتغل بالفحص المحلي الكامل (انبنى من هالـ PR)"


def _evidence_ar() -> str:
    """The Arabic build-evidence words: MSA (EVIDENCE_AR_MSA) unless pr-text-msa-fixups is off."""
    return EVIDENCE_AR_MSA if _fixups_on() else EVIDENCE_AR


def _short(repo: str) -> str:
    return str(repo or "").split("/")[-1]


def evidence_line(rec: Optional[dict], lang: str = "en") -> str:
    """PURE. sq-journey-complete: the build-evidence line of a PASSED journey that built repos
    from their PR heads ('' otherwise — ❌ / not run never count)."""
    if not isinstance(rec, dict) or rec.get("status") != PASSED:
        return ""
    built = [b for b in rec.get("built") or [] if isinstance(b, dict) and b.get("repo") and b.get("parts")]
    if not built:
        return ""
    names = ", ".join(f"{_short(b['repo'])} ({'/'.join(b['parts'])}"
                      + (f" @ {str(b.get('sha'))[:8]}" if b.get("sha") else "") + ")" for b in built[:6])
    if str(lang or "").lower().startswith("ar"):
        return f"🏗️ {names}: {_evidence_ar()}"
    return f"🏗️ **Build:** {names} — {EVIDENCE_EN}."


def rules_table(rec: dict) -> str:
    """PURE. Fix C: the request's business rules with their ✅/❌ from the journey rows ('' when none)."""
    from v2.business_rules import rules as _br  # noqa: PLC0415
    return _br.table(rec.get("business_rules") if isinstance(rec.get("business_rules"), dict) else None,
                     rec.get("rows") or [])


def with_section(body: str, sec: str) -> str:
    """PURE. Replace / append / remove (sec == '') the journey block at the end of the body."""
    b = _SECTION_RX.sub("", body or "").rstrip("\n")
    return (b + "\n\n" + sec) if sec else b + "\n"


def card_line(rec: Optional[dict], lang: str = "en") -> str:
    """PURE. One result-card line (English; Arabic fixed copy)."""
    if not isinstance(rec, dict) or not rec.get("status"):
        return ""
    ar = str(lang or "").lower().startswith("ar")
    st = rec["status"]
    if st == NOT_RUN:
        r = _cell(rec.get("reason") or "")[:220]
        if ar and _verbatim_on():
            r = _as_code(r)
        if ar and _fixups_on():
            return f"🧭 لم تُجرَّب رحلة المستخدم: {r}"
        return (f"🧭 رحلة المستخدم ما تجرّبت: {r}" if ar else f"🧭 Journey not run: {r}")
    if st == RUNNING:
        if ar and _fixups_on():     # sq-e2e r7: Squad's fixed Arabic lines are MSA (they are copied into the PR too)
            return "🧭 تُجرَّب رحلة المستخدم على نسخة محلية — يُضاف جدول ✅/❌ إلى طلب الدمج."
        return ("🧭 Squad عم يجرّب رحلة المستخدم على نسخة محلية — جدول ✅/❌ بيوصل على الـ PR."
                if ar else "🧭 Walking the user journeys on a local copy — the ✅/❌ table follows on the PR.")
    s = summarize(rec.get("rows") or [])
    if not s["failed"]:
        built = ", ".join(_short(b.get("repo")) for b in rec.get("built") or [] if isinstance(b, dict) and b.get("parts"))
        if built:
            return (f"🧭 رحلات المستخدم: {s['passed']}/{s['items']} ✅ — {built}: {_evidence_ar()}" if ar
                    else f"🧭 User journeys: {s['passed']}/{s['items']} ✅ — {built}: {EVIDENCE_EN}")
        nc = s.get("not_checkable") or 0
        return (f"🧭 رحلات المستخدم: {s['passed']}/{s['items']} ✅" + (f" — ⚠️ {nc} لا يمكن التحقق منها محليًا" if nc else "")
                if ar else f"🧭 User journeys: {s['passed']}/{s['items']} ✅"
                + (f" — ⚠️ {nc} not checkable on the local copy (front not built)" if nc else ""))
    lbl, r = s["failed"][0]
    if ar and _verbatim_on():   # fusha3-squad: never English prose inside the Arabic line — ids / errors as code
        return f"🧭 رحلات المستخدم: {s['passed']}/{s['items']} ✅ — أول ❌ `{_cell(lbl)[:50]}`: {reason_ar(r, 160)}"
    first = f"{_cell(lbl)[:50]}: {short_reason(r, 160)}"
    return (f"🧭 رحلات المستخدم: {s['passed']}/{s['items']} ✅ — أول ❌ {first}" if ar
            else f"🧭 User journeys: {s['passed']}/{s['items']} ✅ — first ❌ {first}")


# ── fusha3-squad: the journey block / line for an Arabic reader ─────────
# acmeapp#135: the PR body's journey section and the owner card line were English
# («🧭 User journeys: 0/2 ✅ — first ❌ …») under an Arabic description. PR text is wholly Modern Standard
# Arabic; journey ids, steps, API calls and the server's error strings stay verbatim in code spans.
EVIDENCE_AR_MSA = "تحقّق منه الفحص المحلي الكامل (بُني من طلب الدمج هذا)"
_ACTOR_AR = {"owner": "المالك", "visitor": "الزائر", "member": "العضو", "admin": "المسؤول",
             "customer": "العميل", "student": "الطالب"}
_NOT_WALKED = re.compile(r"^not walked: the (\w+) journey failed at (.+)$")
_REACHED = re.compile(r"reached ([\w\-]+)")
_AR_RX = re.compile("[\u0600-\u06FF]")


def i18n_ar(rec: Optional[dict], en: str) -> str:
    """The reader-language (run.localize) form of an English journey string, ONLY when it is clean MSA
    text: Arabic, every code span verbatim, no English fragment / run (pr_text_verbatim.problems); else ''."""
    i18n = rec.get("i18n") if isinstance(rec, dict) else None
    if not isinstance(i18n, dict) or not str(i18n.get("lang") or "").startswith("ar"):
        return ""
    c = codeify(_cell(en))
    out = _cell((i18n.get("t") or {}).get(c) or "")
    try:
        from v2 import pr_text_verbatim as _pvt  # noqa: PLC0415
        if out and _pvt.has_arabic(out) and not _pvt.problems(c, out, "ar"):
            return _pvt.restore_quotes(c, _pvt.msa_terms(out))   # r12: «labels» verbatim
    except Exception as e:  # noqa: BLE001
        _log().debug("journey.verdict.i18n_check_failed", error=type(e).__name__)
    return ""


def _log():
    from observability.logging import get_logger  # noqa: PLC0415 — the module stays import-light (PURE)
    return get_logger("squadcode.journey.verdict")


def _ar(lang: str) -> bool:
    return str(lang or "").lower().startswith("ar")


def _verbatim_on() -> bool:
    try:
        from v2 import pr_text_verbatim as _pvt  # noqa: PLC0415
        return _pvt.enabled()
    except Exception as e:  # noqa: BLE001
        _log().debug("journey.verdict.verbatim_flag_failed", error=type(e).__name__)
        return False


def _as_code(s: str) -> str:
    """A string as ONE code span (backticks inside → ')."""
    s = str(s or "").replace("`", "'").strip()
    return f"`{s}`" if s else ""


def actor_ar(a: str) -> str:
    a = str(a or "")
    return _ACTOR_AR.get(a.lower()) or _as_code(a)


def reason_ar(r: dict, n: int = 140) -> str:
    """PURE. A failed row's reason in Arabic: fixed MSA for the known shapes, otherwise the step and
    the reason verbatim (code spans) — never a half-English sentence."""
    from v2 import pr_text_verbatim as _pvt  # noqa: PLC0415
    step = str(r.get("failed_step") or "")
    why = _cell(r.get("reason") or "")
    if r.get("needs_ui"):
        return ("لا يوجد عنصر في الواجهة لإدخال " + "، ".join(_as_code(x) for x in r["needs_ui"][:6])
                + (f" ({_as_code(why[:n])})" if why else ""))
    m = _NOT_WALKED.match(why)
    if m:
        return f"لم يُجرَّب: فشل مسار {actor_ar(m.group(1))} عند {_as_code(m.group(2)[:80])}"
    if why.startswith("not walked"):
        return "لم يُجرَّب: " + _as_code(why[len("not walked"):].lstrip(": ")[:n])
    cut = cut_words(why, n) if _fixups_on() else why[:n]   # sq-e2e r7: «answer fields: i» was cut mid-word
    body = _pvt.protect_detail(cut)
    if _pvt.has_arabic(body) or re.search(r"[A-Za-z]{2,}", _pvt.prose(body)):
        body = _as_code(cut)       # English prose left outside the spans → the whole reason verbatim
    return (f"{_as_code(step)}: " if step and step != "(owner)" else "") + body


_EN_ACTOR_HEAD = re.compile(r"^\s*(Owner|Visitor|Member|Admin|Customer|Student)\s*[—:-]\s*", re.I)


def _ar_title(rec: Optional[dict], actor: str, title: str) -> str:
    """A column title in Arabic: the translated "Actor — title" with an English actor word left at its start (#135 f15:
    «Owner — المالك ينشئ …») swapped for the Arabic actor; '' = no clean translation."""
    out = i18n_ar(rec, _col_title(actor, title))
    if out and _fixups_on():
        m = _EN_ACTOR_HEAD.match(out)
        if m:
            rest = out[m.end():]
            ar = _ACTOR_AR.get(m.group(1).lower(), "")
            out = rest if (ar and rest.startswith(ar)) else (f"{ar} — {rest}" if ar else rest)
        from v2 import pr_text_verbatim as _pvt  # noqa: PLC0415
        out = _pvt.msa_terms(out)
    return out


def table_ar(rows: list, rec: Optional[dict] = None) -> str:
    """PURE. The ✅/❌ table with Arabic headers; journey ids / reasons verbatim."""
    cols: list = []
    for r in rows or []:
        c = (str(r.get("journey")), str(r.get("actor") or ""), str(r.get("title") or ""))
        if c not in cols:
            cols.append(c)
    head = "| | " + " | ".join(_ar_title(rec, a, t or j).replace("|", "/") or f"{actor_ar(a)} — {_as_code(j)}"
                               for j, a, t in cols) + " |"
    lines = [head, "|---|" + "---|" * len(cols)]
    for _k, lbl, rs in items(rows):
        by = {str(r.get("journey")): r for r in rs}
        cells = []
        for j, _a, _t in cols:
            r = by.get(j)
            if r is None:
                cells.append("—")
            elif r.get("not_checkable"):
                cells.append("⚠️ لا يمكن التحقق منها على النسخة المحلية: " + _as_code(_cell(r["not_checkable"])[:120]))
            elif r.get("ok"):
                last = (r.get("steps") or [{}])[-1]
                hit = _REACHED.match(str(last.get("detail") or ""))
                cells.append("✅" + (f" {_as_code(hit.group(1))}" if hit else "") + _unreach_ar(r))
            else:
                cells.append("❌ " + (i18n_ar(rec, short_reason(r, 160)) or reason_ar(r, 90)).replace("|", "/"))
        lines.append(f"| {_as_code(_cell(lbl)[:60])} | " + " | ".join(cells) + " |")
    return "\n".join(lines)


def summary_ar(rec: dict) -> str:
    """PURE. «🧭 مسارات المستخدم: 0/2 ✅ — أول إخفاق: …» (MSA, PR text)."""
    s = summarize(rec.get("rows") or [])
    line = f"🧭 مسارات المستخدم: {s['passed']}/{s['items']} ✅"
    if s["failed"]:
        lbl, r = s["failed"][0]
        line += f" — أول إخفاق: {_as_code(_cell(lbl)[:50])}: {reason_ar(r, 160)}"
    return line


def section_ar(rec: dict) -> str:
    """PURE. The journey PR-body block wholly in Modern Standard Arabic."""
    st = rec.get("status")
    out = [SECTION_START, "### 🧭 مسارات المستخدم (جُرِّبت على نسخة محلية مؤقتة — بيانات اصطناعية، دون بيئة الإنتاج)", ""]
    if st == NOT_RUN:
        out.append(f"**لم تُجرَّب المسارات:** {_as_code(_cell(rec.get('reason') or 'unknown reason'))}.")
        out.append("")
        out.append(_nc().JOURNEY_NOT_RUN["ar"] if _nc().on() else
                   "_لا شيء يثبت حتى الآن أن مستخدمًا حقيقيًا يستطيع إتمام المسار المطلوب — جرّبه بنفسك قبل الدمج._")
    elif st == RUNNING:
        out.append("⏳ يبني Squad نسخة محلية من المشروع ويجرّب مسارات المستخدم لهذا الطلب (المالك وزائر غير مسجَّل "
                   "الدخول). يحلّ جدول ✅/❌ محلّ هذه الملاحظة عند الانتهاء.")
    else:
        rows = rec.get("rows") or []
        s = summarize(rows)
        out.append(f"**{summary_ar(rec)}**" if not s["failed"] else
                   f"**🧭 مسارات المستخدم: {s['passed']}/{s['items']} ✅** — أول إخفاق: "
                   + summary_ar(rec).split(" — أول إخفاق: ", 1)[1])
        out.append("")
        out.append(table_ar(rows, rec))
        if s["failed"]:
            out += ["", "<details><summary>❌ ما الذي فشل</summary>", ""]
            for lbl, r in s["failed"][:12]:
                why = i18n_ar(rec, clip(str(r.get("reason") or ""), 400)) or reason_ar(r, 400)
                out.append(f"- **{_as_code(_cell(lbl))}** ({actor_ar(r.get('actor'))}): {why}")
            out += ["", "</details>"]
        sr = _sr_notes(rec, "ar")
        if sr:
            out += [""] + sr
        built = [b for b in rec.get("built") or [] if isinstance(b, dict) and b.get("repo") and b.get("parts")]
        if st == PASSED and built:
            names = "، ".join(_as_code(f"{_short(b['repo'])} ({'/'.join(b['parts'])}"
                                       + (f" @ {str(b.get('sha'))[:8]}" if b.get("sha") else "") + ")")
                             for b in built[:6])
            out += ["", f"🏗️ **البناء:** {names} — {EVIDENCE_AR_MSA}."]
        st_info = rec.get("stack") or {}
        if st_info:
            bits = [_as_code(f"{k}: {_cell(v)}") for k, v in st_info.items() if v not in (None, "", [], {})][:6]
            out += ["", "_البيئة: " + "؛ ".join(bits) + "_"]
    from v2.business_rules import rules as _br  # noqa: PLC0415
    brec = rec.get("business_rules") if isinstance(rec.get("business_rules"), dict) else None
    tr = {str(r.get("text") or ""): i18n_ar(rec, str(r.get("text") or "")) for r in (brec or {}).get("rules") or []}
    br = _br.table_ar(brec, rec.get("rows") or [], {k: v for k, v in tr.items() if v})
    if br:
        out += ["", br]
    out.append(SECTION_END)
    return "\n".join(out) + "\n"


def _nc():
    from v2.orchestration import hold_no_chores  # noqa: PLC0415
    return hold_no_chores


def _sr_notes(rec: dict, lang: str) -> list:
    try:
        from v2.journey import self_repair  # noqa: PLC0415
        return self_repair.notes(rec, lang)
    except Exception as e:  # noqa: BLE001 — notes are optional decoration
        _log().debug("journey.self_repair_notes_failed", error=type(e).__name__)
        return []


def blocker_detail(rec: dict) -> str:
    s = summarize(rec.get("rows") or [])
    if not s["failed"]:
        return ""
    lbl, r = s["failed"][0]
    return clip(f"{s['items'] - s['passed']} of {s['items']} user journeys failed — first: {lbl}: {short_reason(r, 240)}",
                300)


__all__ = ["KEY", "BLOCKER_KIND", "RUNNING", "PASSED", "FAILED", "NOT_RUN", "SECTION_START", "SECTION_END",
           "items", "summarize", "table", "section", "with_section", "card_line", "blocker_detail", "short_reason",
           "evidence_line", "EVIDENCE_EN", "EVIDENCE_AR", "clip", "codeify", "texts_for",
           "EVIDENCE_AR_MSA", "section_ar", "summary_ar", "table_ar", "reason_ar", "actor_ar", "i18n_ar"]
