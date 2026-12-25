"""v2/orchestration/result_card.py — ONE final result card per request (2026-11-03, Alex 07:20).

Example Panel PR #75: ONE result reached the customer as FOUR messages — an English
«⚠️ Applied — but not yet verified» summary (to an Arabic user) with an English footer,
then «⛔ لا تدمج هالـ PR» naming «المراجع الآلي (Jev)» (contradicting the first), then
«⚠️ تم تطبيق الإصلاح، لكن الفحص الآلي ما قدر يتأكد…» twice (a bilingual line; one copy
came out «ما قدر NOT»).

one-result-card on (default):
* the verdict is computed ONCE — merge_safe | review_first | do_not_merge — and the
  card's title says it (never «Applied» next to «لا تدمج»);
* every warning (success-gate blockers / CI / no build evidence, reproduce-unverified,
  the critic's unproven red→green) is a bullet INSIDE that card — no hold card, no
  follow-up warning lines; identical lines are deduped;
* the card is in the user's language (title, warnings, recommendation, the per-PR lines
  the summary formatter writes, the footer), in the shared layout (chat/card_layout:
  title, context, blank line, bullets, recommendation; Latin isolated in RTL lines);
* internal tool / vendor / model names never reach the customer (scrub()).
off = the previous behavior (summary + hold card + follow-up lines).
"""
from __future__ import annotations

import re
from typing import Any, Awaitable, Callable, Optional

from agent.ci import ci_presence as _cip  # fix #8a: "no automatic checks on branch X"
from chat import card_layout as cl
from observability.logging import get_logger

_log = get_logger("squadcode.result_card")

MERGE_SAFE, REVIEW_FIRST, DO_NOT_MERGE = "merge_safe", "review_first", "do_not_merge"
# never shown to a customer: internal reviewers, vendors, model families
INTERNAL_NAMES = ("Jev", "Bedrock", "Claude", "Anthropic", "Titan", "Nova", "Sonnet", "Haiku",
                  "Opus", "GPT", "OpenAI", "Gemini", "Kimi", "GLM", "DeepSeek", "Llama",
                  "Mistral", "Qwen", "LiteLLM", "litellm")
_NAME_RX = re.compile(r"\s*\((?:" + "|".join(INTERNAL_NAMES) + r")\)|\b(?:"
                      + "|".join(INTERNAL_NAMES) + r")(?:[- ]?\d[\w.]*)?\b")


def on() -> bool:
    return True


def _ar(lang: Any) -> bool:
    return str(lang or "").lower().startswith("ar")


def scrub(text: str, lang: str = "en") -> str:
    """PURE. Internal tool / vendor / model names → «فحص Squad» / "Squad's check"."""
    rep = "فحص Squad" if _ar(lang) else "Squad's check"
    out = _NAME_RX.sub(lambda m: "" if m.group(0).lstrip().startswith("(") else rep, text or "")
    return re.sub(r"(فحص Squad|Squad's check|فحصنا|our check)(\s+\1)+", r"\1", out)


# ── the verdict (computed once) ──────────────────────────────────────────

def verdict(gate: Optional[dict], unverified: bool = False, critic: bool = False) -> str:
    from v2.orchestration import success_gate as sg  # noqa: PLC0415
    g = gate or {}
    if sg.blocks_merge(g) or sg.migration_hold(g) or g.get("status") in (sg.CI_RED, sg.RED_AFTER_POSITIVE):
        return DO_NOT_MERGE
    if (g and not g.get("positive")) or unverified or critic or _held(g):
        return REVIEW_FIRST
    return MERGE_SAFE


def _journey_built_all(gate: Optional[dict]) -> bool:
    """Every PR of the gate was built from its head by a PASSED journey (build evidence)."""
    g = gate or {}
    prs = [p for p in g.get("prs") or [] if isinstance(p, dict) and p.get("url")]
    if not prs or not isinstance(g.get("journey"), dict):
        return False
    from v2.orchestration import pr_ready_gate as _prg  # noqa: PLC0415
    return all(_prg.journey_build_proof({"journey": g["journey"]}, str(p["url"])) for p in prs)


def _held(gate: Optional[dict]) -> bool:
    """a PR of a positive gate the rule still holds (fix unproven)."""
    if not any(isinstance(h, dict) and not h.get("ready") for h in (gate or {}).get("draft_holds") or []):
        return False
    from v2.orchestration import pr_ready_gate as _prg  # noqa: PLC0415
    return _prg.enabled()


def _sg_mig(gate: Optional[dict]) -> bool:
    from v2.orchestration import success_gate as sg  # noqa: PLC0415
    return sg.migration_hold(gate)


def no_merge_offer(gate: Optional[dict]) -> bool:
    """No 🔀 merge-order block while the card says «don't merge»."""
    from v2.orchestration import success_gate as sg  # noqa: PLC0415
    return sg.blocks_merge(gate) or sg.migration_hold(gate) or verdict(gate) == DO_NOT_MERGE


_TITLE = {
    MERGE_SAFE: ("✅", "Done — ready for review", "خلص — جاهز للمراجعة"),
    REVIEW_FIRST: ("⚠️", "Applied — review it before merging", "انطبّق — راجعه قبل الدمج"),
    DO_NOT_MERGE: ("⛔", "Do not merge this pull request yet", "لا تدمج هالـ PR هلق"),
}
# a «NOT safe to merge» contract-drift header is a note under this
# title (it used to BE the title, clipped to 48 chars mid-sentence)
DRIFT_TITLE = ("⚠️", "Ready — but not safe to merge yet", "جاهز — بس لسا ما بينفع تدمجه")
_REC = {
    MERGE_SAFE: ("Review the pull request and merge it when you are happy with it.",
                 "راجع الـ PR وادمجه لما تكون مرتاح عليه."),
    REVIEW_FIRST: ("Build it and try the real page before merging — reply with what you see "
                   "and it gets fixed from that.",
                   "ابنيه وجرّب الصفحة الحقيقية قبل الدمج — وردّ بشو بتشوف وبينصلّح على هالأساس."),
    DO_NOT_MERGE: ("Don't merge it; check the real page or reply with what you see and it gets fixed "
                   "from that.",
                   "لا تدمجه؛ جرّب الصفحة الحقيقية أو ردّ بشو بتشوف وبينصلّح على هالأساس."),
}
FOOTER = ("Send your next task whenever you're ready.", "ابعتلي المهمة الجاية وقت ما تكون جاهز.")


def held_wording_on() -> bool:
    """card-held-wording (default on; owner 2026-11-19): a card whose verdict is not «merge-safe»
    never says «review AND merge» on its PR links (the header said «review it before merging / the build
    wasn't verified» while each link said «راجع وادمج»), and the «send your next task» footer goes only
    on a clean success card (not under held / unverified results)."""
    return True


def _review_label(k: str, ar: bool) -> str:
    if k == MERGE_SAFE or not held_wording_on():
        return "راجع وادمج" if ar else "Review & merge"
    return "راجع" if ar else "Review"
REC_MIGRATION = ("Don't merge it until its database change file is there — the card below says what's "
                 "missing and what you can do.",
                 "لا تدمجه قبل ما ينضاف ملف تغيير قاعدة البيانات — البطاقة تحت بتقلّك شو ناقص وشو فيك تعمل.")


def unverified_line(lang: str = "en") -> str:
    from v2 import owner_no_chores as _nc  # noqa: PLC0415
    if _nc.on():   # no «flagged for a human to verify» — Squad re-checks it itself
        return _nc.CHECK_LINE["unverified"][1 if _ar(lang) else 0]
    return ("فحص Squad ما قدر يتأكد إن التعديل بيحل المشكلة المذكورة — انعلّم للمراجعة اليدوية."
            if _ar(lang) else "Squad's check could not confirm the change fixes the reported issue "
            "— flagged for a human to verify.")


def critic_line(lang: str = "en") -> str:
    from v2 import owner_no_chores as _nc  # noqa: PLC0415
    if _nc.on():
        return _nc.CHECK_LINE["critic"][1 if _ar(lang) else 0]
    return ("فحص Squad ما قدر يثبت إن التعديل حقّق المطلوب فعلاً — انعلّم للمراجعة اليدوية."
            if _ar(lang) else "Squad's check could not prove the change meets the request — "
            "flagged for a human to review.")


def warnings(gate: Optional[dict], unverified: bool = False, critic: bool = False,
             lang: str = "en") -> list:
    """PURE. Every warning of the result, localized, deduped, no internal names."""
    from v2.orchestration import success_gate as sg  # noqa: PLC0415
    ar, g, out = _ar(lang), gate or {}, []
    st = g.get("status")
    if g and not g.get("positive"):
        if st in (sg.CI_RED, sg.RED_AFTER_POSITIVE):
            for f in g.get("failing") or []:
                checks = ", ".join(f.get("checks") or []) or "CI"
                out.append((f"فحص البناء/الـ CI فشل: {f.get('url')} — {checks}" if ar else
                            f"The build/CI check failed: {f.get('url')} — {checks}"))
            if not out:
                out.append("فحص البناء/الـ CI فشل." if ar else "The build/CI check failed.")
        elif st == sg.AWAITING_CI:
            mins = max(1, sg.ci_wait_s() // 60)
            refs = _waiting_refs(g)   # which PR waits (another one may have no CI at all)
            on_ar, on_en = (f" على {'، '.join(refs)}", f" on {', '.join(refs)}") if refs else ("", "")
            out.append((f"لسا عم يستنّى Squad نتيجة الـ CI{on_ar} (لحد {mins} دقيقة) — والتحديث بيوصلك هون." if ar else
                        f"Still waiting for CI{on_en} (up to {mins} min) — an update follows here."))
        elif st == sg.BLOCKED:
            from v2.orchestration import card_truth as _ct  # noqa: PLC0415 — names the step
            out += [_ct.blocker_line(b, ar) for b in g.get("blockers") or []]
        elif st == sg.NO_CI and _journey_built_all(g):
            pass      # sq-journey-complete: the journey card line says «verified by the local full-stack check»
        elif _held_says_unverified(g):
            pass      # the held PR's own bullet says it (no second «not verified» line)
        elif _cip.first_presence(g.get("prs")):   # fix #8a: name the branch the repo's CI skips
            pres, bld = _cip.first_presence(g.get("prs")), _cip.first_build(g.get("prs"))
            out.append(_cip.unverified_ar(pres, bld) + "." if ar else
                       f"The build was not verified — {_cip.build_part_en(bld)} and {_cip.no_checks_en(pres)}.")
        else:
            out.append(("ما انتأكّد إنه بيبني — فحص البناء مطفي وما في CI على الريبو." if ar else
                        "The build was not verified — the build check is off and the repo has "
                        "no CI."))
    for p in g.get("prs") or []:   # «البناء احتاج ذاكرة أكبر فمشي على سيرفر بناء خارجي»
        if isinstance(p, dict) and p.get("offload"):
            from integrations import build_offload as _bo  # noqa: PLC0415
            out.append(_bo.card_line(str(p["offload"]), "ar" if ar else "en", p.get("offload_cap")))
    if g and isinstance(g.get("journey"), dict):   # running / not run: <reason> / ✅❌ summary
        jl = journey_line(g["journey"], lang)
        if jl:
            out.append(jl)
        if isinstance(g["journey"].get("visual"), dict):   # pages / high findings / cost
            from v2.journey import visual as _vis  # noqa: PLC0415
            vl = _vis.card_line(g["journey"]["visual"], lang)
            if vl:
                out.append(vl)
    if g and g.get("draft_holds"):   # per held PR why + next (positive gate too)
        from v2.orchestration import pr_ready_gate as _prg  # noqa: PLC0415
        out += _prg.card_bullets(g.get("draft_holds"), lang) if _prg.enabled() else []
    if unverified:
        out.append(unverified_line(lang))
    if critic:
        out.append(critic_line(lang))
    seen, res = set(), []
    for w in out:
        w = scrub(str(w or "").strip(), lang)
        w = w if ar else w[:1].upper() + w[1:]
        if w and w not in seen:
            seen.add(w)
            res.append(w)
    return res


def _held_says_unverified(g: dict) -> bool:
    from v2.orchestration import pr_ready_gate as _prg  # noqa: PLC0415
    return _prg.facts_on() and _prg.enabled() and any(
        str(r.get("kind") or "") == _prg.UNVERIFIED for h in g.get("draft_holds") or []
        if isinstance(h, dict) and not h.get("ready") for r in h.get("reasons") or [] if isinstance(r, dict))


def _waiting_refs(g: dict) -> list:
    from v2.orchestration import pr_ready_gate as _prg  # noqa: PLC0415
    if not _prg.facts_on():
        return []
    from v2.orchestration import result_settle as _rs  # noqa: PLC0415
    return _rs.ci_waiting_refs(g)


def journey_line(rec: Optional[dict], lang: str = "en") -> str:
    """The journey line of the OWNER card. journey.card_line's Arabic is MSA (it is PR text too); for the owner chat
 the English line goes as a slot, rendered once in the reader's register."""
    from v2 import card_sentences as _cs  # noqa: PLC0415
    from v2 import owner_gate as _og  # noqa: PLC0415
    from v2.journey import verdict as _jv  # noqa: PLC0415
    if not (_ar(lang) and _og.register_on()):
        return _jv.card_line(rec, lang)
    en = _jv.card_line(rec, "en")
    if isinstance(rec, dict) and rec.get("status") in (_jv.PASSED, _jv.FAILED):
        s = _jv.summarize(rec.get("rows") or [])   # fixed sentences (fixed_sentences templates); the ❌ detail is on the PR
        en = (f"🧭 User journeys: {s['passed']}/{s['items']} ✅ — first ❌ `{_jv._cell(s['failed'][0][0])[:50]}` "
              "(details in the journey table on the pull request)." if s["failed"] else
              f"🧭 User journeys: {s['passed']}/{s['items']} ✅.")
    return _cs.slot(en) if en else ""


# the recommendation fits the change (a back-end + agent change has no page to try)
_REC_FIT = {
    "page": ("Build it and try the changed page before merging — reply with what you see and it gets fixed from that.",
             "ابنيه وجرّب الصفحة يلّي تغيّرت قبل الدمج — وردّ بشو بتشوف وبينصلّح على هالأساس."),
    "server": ("Build it and try the change on a test environment (call the API that changed, or use the feature "
               "that depends on it) before merging — reply with what you see and it gets fixed from that.",
               "ابنيه وجرّب التغيير على بيئة تجريبية (نادِ على الـ API يلّي تغيّر أو استعمل الميزة يلّي بتعتمد "
               "عليه) قبل الدمج — وردّ بشو بتشوف وبينصلّح على هالأساس."),
    "journey": ("Look at the ❌ row of the journey table on the pull request and reply whether it is a real "
                "problem — it gets fixed from that.",
                "شوف صف الـ ❌ بجدول الرحلات على طلب الدمج وردّ إذا هي مشكلة حقيقية — وبينصلّح على هالأساس."),
    "dnm_server": ("Don't merge it; try the change on a test environment or reply with what you see and it gets fixed "
                   "from that.",
                   "لا تدمجه؛ جرّب التغيير على بيئة تجريبية أو ردّ بشو بتشوف وبينصلّح على هالأساس."),
}


def recommendation(kind: str, gate: Optional[dict], surface: str = "") -> tuple:
    """(en, ar) recommendation for this verdict and what the change touched ('page' | 'server' | '' = legacy)."""
    from v2 import owner_no_chores as _nc  # noqa: PLC0415
    from v2.orchestration import pr_ready_gate as _prg  # noqa: PLC0415
    if kind != MERGE_SAFE and _nc.on():   # what Squad does — never «build it and try it»
        j = (gate or {}).get("journey")
        k = "dnm" if kind == DO_NOT_MERGE else (
            "journey" if isinstance(j, dict) and j.get("status") == "failed" else "review")
        return _nc.REC[k]
    if kind == MERGE_SAFE or not surface or not _prg.facts_on():
        return _REC[kind]
    j = (gate or {}).get("journey")
    if kind == REVIEW_FIRST and isinstance(j, dict) and j.get("status") == "failed":
        return _REC_FIT["journey"]
    if kind == DO_NOT_MERGE:
        return _REC[kind] if surface == "page" else _REC_FIT["dnm_server"]
    return _REC_FIT["page" if surface == "page" else "server"]


def critic_pending(session: Optional[dict], v2: Optional[dict]) -> bool:
    """Would the critic gate (mode on) flag this spec? Read-only, never raises."""
    try:
        return False
    except Exception as e:  # noqa: BLE001
        _log.warning("result_card.critic_read_failed", error=type(e).__name__)
        return False


# ── the summary formatter's fixed English lines → the user's language ────

_KNOWN_HEAD = re.compile(r"^\*?(✅ Done\b|⚠️ Applied — but not yet verified)")
_AR_LINES = (
    (re.compile(r"^\*What was fixed:\*$"), lambda m, k: "شو تصلّح:"),
    (re.compile(r"^\*What the plan was:\*$"), lambda m, k: "الخطة كانت:"),   # card_sentences.PLAN_LABELS (fixed)
    (re.compile(r"^🔗 Review & merge: (\S+)$"),
     lambda m, k: (f"🔗 الـ PR (لا تدمجه هلق): {m.group(1)}" if k == DO_NOT_MERGE
                   else f"🔗 {_review_label(k, True)}: {m.group(1)}")),
    (re.compile(r"^📝 (\d+) files? changed(?: — (.*?))?(?:\s+\+(\d+) more)?$"),
     lambda m, k: ("📝 تغيّر ملف واحد" if m.group(1) == "1" else f"📝 {m.group(1)} ملفات تغيّرت")
                  + (f" — {m.group(2)}" if m.group(2) else "")
                  + (f" +{m.group(3)}" if m.group(3) else "")),
    (re.compile(r"^_(\d+) related changes shipped in this PR\._$"),
     lambda m, k: f"{m.group(1)} تعديلات مرتبطة بهالـ PR."),
    (re.compile(r"^_Built on attempt (\d+)\._$"), lambda m, k: f"انبنى بالمحاولة رقم {m.group(1)}."),
)
_EN_LINES = (
    (re.compile(r"^🔗 Review & merge: (\S+)$"),
     lambda m, k: f"🔗 Pull request (do not merge yet): {m.group(1)}" if k == DO_NOT_MERGE
     else (f"🔗 {_review_label(k, False)}: {m.group(1)}" if k != MERGE_SAFE and held_wording_on() else m.group(0))),
)
_FOOTER_RX = re.compile(r"^_?Send your next task whenever you're ready\._?$")


def _body_line(ln: str, kind: str, ar: bool) -> str:
    from v2 import card_sentences as _cs  # noqa: PLC0415 — slot / pre-localized markers never break a match
    from v2 import prelocalized as _pl  # noqa: PLC0415
    probe = _pl.strip(_cs.strip(ln)).strip() if (_cs.SLOT_START in ln or _pl.START in ln) else ln.strip()
    for rx, fn in (_AR_LINES if ar else _EN_LINES):
        m = rx.match(probe)
        if m:
            return fn(m, kind)
    return ln


_LINK_RX = re.compile(r"^(\s*)🔗 [^:\n]{2,60}: (https?://\S+/pull/\d+)\s*$")
DRAFT_LINK_EN = "🔗 Draft pull request (kept as a draft until Squad's checks pass): {url}"


def _draft_link(ln: str, gate: Optional[dict], ar: bool) -> str:
    """a held PR's link line never says «Review & merge» /
    «ready»; it says the PR is a draft until the checks pass (English source, a slot for
    an Arabic reader → rendered once by the language layer). Never raises."""
    try:
        held = {str(h.get("url")) for h in (gate or {}).get("draft_holds") or []
                if isinstance(h, dict) and not h.get("ready")}
        m = _LINK_RX.match(ln or "") if held else None
        if not m or m.group(2) not in held:
            return ln
        from v2.orchestration import pr_ready_gate as _prg  # noqa: PLC0415
        if not _prg.enabled():
            return ln
        from v2 import card_sentences as _cs  # noqa: PLC0415
        txt = DRAFT_LINK_EN.format(url=m.group(2))
        return m.group(1) + (_cs.slot(txt) if ar else txt)
    except Exception as e:  # noqa: BLE001
        _log.debug("result_card.draft_link_failed", error=type(e).__name__)
        return ln


def build(summary: str, *, gate: Optional[dict] = None, unverified: bool = False,
          critic: bool = False, lang: str = "en", tail: Optional[list] = None, surface: str = "") -> str:
    """The ONE final result card: the formatter's summary re-headed with the single
    verdict, every warning as a bullet, the recommendation, the user's language."""
    if not summary:
        return summary
    try:
        ar = _ar(lang)
        L = "ar" if ar else "en"
        kind = verdict(gate, unverified, critic)
        warns = warnings(gate, unverified, critic, L)
        core = list(warns)   # the state notices / acceptance line are bullets of this card
        warns += [str(t).strip() for t in tail or [] if str(t or "").strip() and str(t).strip() not in warns]
        lines = summary.split("\n")
        head, body = lines[0], lines[1:]
        from v2 import card_sentences as _cs  # noqa: PLC0415
        drift = kind != DO_NOT_MERGE and _cs.not_safe_head(head)   # contract drift: header kept whole
        emoji, t_en, t_ar = DRIFT_TITLE if drift else _TITLE[kind]
        notes: list = []
        if not _KNOWN_HEAD.search(head.strip()):
            # partly done / couldn't finish / drift: the formatter's own header stays —
            # under a ⛔ title when the verdict is «don't merge»
            if kind == DO_NOT_MERGE or drift:
                notes = [head]
            elif ar and (_ah := _ar_head(head)):   # no English title on an Arabic card
                emoji, t_en, t_ar, notes = _ah[0], _ah[1], _ah[1], [_ah[2]]
            else:
                emoji, t_en, t_ar = "", cl.clean(head).strip(), cl.clean(head).strip()
        top = cl.compose(cl.Layout(
            emoji=emoji, title=t_ar if ar else t_en, lang=L, notes=notes,
            sections=[(cl.H_WHAT[1 if ar else 0], [f"• {w}" for w in warns])] if warns else [],
            rec=((REC_MIGRATION if _sg_mig(gate) else recommendation(kind, gate, surface))[1 if ar else 0]
                 if (core or kind != MERGE_SAFE) else "")))
        out, prev = [], None
        for ln in body:
            s = ln.strip()
            if s == "---" or _FOOTER_RX.match(s):
                continue
            ln = _draft_link(scrub(_body_line(ln, kind, ar), L), gate, ar)
            if s and ln == prev:
                continue
            out.append(ln)
            prev = ln if s else prev
        from v2.orchestration import card_truth as _ct  # noqa: PLC0415 — English left in an Arabic card → slots
        text = "\n".join(_ct.slot_leftovers(out, L)).strip("\n")
        if ar:
            text = "\n".join(cl.rtl_line(x) if x.strip() else x for x in text.split("\n"))
        foot = FOOTER[1] if ar else FOOTER[0]
        from v2 import prelocalized  # noqa: PLC0415 — already in the reader's language: no re-translate
        clean = kind == MERGE_SAFE and not core and not drift and not notes
        if held_wording_on() and not clean:   # no «next task» under a held result
            card = f"{top}\n\n{text}"
        else:
            card = f"{top}\n\n{text}\n---\n{cl.rtl_line(foot) if ar else '_' + foot + '_'}"
        from v2 import card_sentences as _cs  # noqa: PLC0415 — tr/de…: the outbound layer translates it once
        if not ar and _cs.wants(lang):
            return card
        return prelocalized.mark(prelocalized.strip(card))   # one span, never nested
    except Exception as e:  # noqa: BLE001 — the message goes out as before
        _log.warning("result_card.build_failed", error=type(e).__name__)
        return summary


_AR_CHARS = re.compile(r"[\u0600-\u06ff]")
# an English formatter header on an Arabic card: a fixed Arabic title + the full sentence as a slot
_AR_HEADS = ((re.compile(r"^\*?⚠️ Partly done\b"), "⚠️", "انعمل جزء من الطلب"),
             (re.compile(r"^\*?❌ Couldn't finish\b"), "❌", "ما قدر Squad يخلّص الطلب"))


def _ar_head(head: str) -> Optional[tuple]:
    """(emoji, Arabic title, slotted English note) for an English header, or None."""
    from v2 import card_sentences as _cs  # noqa: PLC0415
    h = (head or "").strip()
    if _AR_CHARS.search(h) or _cs.SLOT_START in h:
        return None
    for rx, emoji, title in _AR_HEADS:
        if rx.match(h):
            sentence = cl.clean(h).strip()
            sentence = re.sub(r"^(?:⚠️|❌)\s*", "", sentence)
            return emoji, title, _cs.slot(sentence)
    return None


def one_lang(text: str, lang: str = "en") -> str:
    """PURE-ish. A bilingual (English line + Arabic line) notice → only the reader's lines,
    marked pre-localized (the translator re-translating the English half sent the same
    notice twice, once with a stray «NOT»). Flag off → unchanged."""
    if not text:
        return text
    ar = _ar(lang)
    keep = [ln for ln in text.split("\n") if bool(_AR_CHARS.search(ln)) == ar and ln.strip()]
    from v2 import prelocalized  # noqa: PLC0415
    return prelocalized.mark(scrub("\n".join(keep) or text, lang))


async def follow_up(send: Callable[[str], Awaitable[Any]], text: str) -> None:
    """A warning that used to be a separate line after the result: folded into the card
    when one-result-card is on (nothing sent), else sent as before."""
    _log.info("result_card.follow_up_folded", chars=len(text or ""))
    return


async def notice(send: Callable[[str], Awaitable[Any]], text: str, lang: str) -> None:
    """A state-downgrade notice computed AFTER the card (unjustified-empty / acceptance /
    honest-completion): still its own message, but in ONE language, pre-localized."""
    await send(one_lang(text, lang))
