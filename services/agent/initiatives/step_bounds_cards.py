"""initiatives/step_bounds_cards.py — the step-bounds cards (2026-11-02 split from
step_bounds.py, god-module ratchet): ⛔ a step broke its bounds, ✅ Squad's re-check cleared
it, ⏸️ dependants held. All in the shared card layout (chat/card_layout.py). PURE."""
from __future__ import annotations

import re
from typing import Optional


def _pr_ref(u: str) -> str:
    m = re.search(r"github\.com/[^/]+/([^/]+)/pull/(\d+)", u or "")
    return f" ({m.group(1)}#{m.group(2)})" if m else ""


def _viol_line(v: dict, lang: str) -> str:
    s = str(v.get("ar" if lang == "ar" else "en") or "").strip()
    s = s[:1].upper() + s[1:] if lang != "ar" else s
    return f"{s}{_pr_ref(v.get('pr'))}" + ("" if s.endswith((".", "؟", "!")) else ".")


def bounds_card(title: str, viol: list, *, project: str = "", goal: Optional[int] = None,
                step_n: Optional[int] = None) -> tuple:
    """(en, ar) — ONE card for a step that broke its bounds, in the shared card layout
    (chat/card_layout.py): ⛔ title · project · goal · step / «شو صار» (≤ 3 lines) /
    «💡 توصيتي» (one sentence) — the buttons are added by cards.build."""
    from chat import card_layout as cl  # noqa: PLC0415
    foreign = any(v["check"] in ("repo", "other_step", "kind") for v in viol)
    mig = any(v["check"] == "migration_edit" for v in viol)   # B1 (2026-11-02, PR #77)
    others = sorted({v["other_title"] for v in viol if v.get("other_title")})
    out = []
    for lang in ("en", "ar"):
        what = [_viol_line(v, lang) for v in viol[:3 if not others else 2]]
        if len(viol) > len(what):
            what[-1] += cl._t(f" (+{len(viol) - len(what)} more)", f" (+{len(viol) - len(what)})",
                              lang)
        if others:
            what.append(cl._t("Also recorded on: ", "وانسجّلت كمان على: ", lang)
                        + cl._t("; ", "؛ ", lang).join(f"«{o}»" for o in others[:2]))
        out.append(cl.compose(cl.Layout(
            emoji="⛔", lang=lang, project=project, goal=goal, step=title, step_n=step_n,
            title=(cl._t("Edited a merged migration — needs a new one",
                         "عدّل migration موجود — لازم migration جديد", lang) if mig else
                   cl._t("Step did another step's work", "هالخطوة عملت شغل خطوة تانية", lang)
                   if foreign else cl._t("Step not done", "خطوة ما خلصت", lang)),
            what=what,
            rec=(cl._t("🔧 Fix it — I redo the step: the existing migration stays untouched and "
                       "the change goes into a NEW migration.",
                       "🔧 صلّحها — بعيد الخطوة: الـmigration الموجود ما بينلمس، والتغيير بيروح "
                       "لـmigration جديد.", lang) if mig else
                 cl._t("🔧 Fix it — I redo the step inside its bounds; extra work goes back to its "
                       "own step.",
                       "🔧 صلّحها — بعيد الخطوة بحدودها، والشغل الزايد بيرجع لخطوته.", lang)))))
    return out[0], out[1]


def cleared_card(title: str, files: list, *, project: str = "", goal: Optional[int] = None) -> tuple:
    """(en, ar) — Squad re-ran its own bounds check and the step passes now."""
    from chat import card_layout as cl  # noqa: PLC0415
    names = ", ".join(f.rsplit("/", 1)[-1] for f in files[:2])
    out = []
    for lang in ("en", "ar"):
        what = [cl._t("I re-checked the PR: it changes the existing endpoint, which is what this "
                      "step is for.",
                      "رجعت فحصت الـPR: بيعدّل الـendpoint الموجود، وهاد المطلوب من الخطوة.", lang)]
        if names:
            what.append(cl._t(f"Changed: {names}.", f"التعديل بـ: {names}.", lang))
        what.append(cl._t("My first warning was wrong — nothing is missing.",
                          "التنبيه الأول كان غلط مني — ما في شي ناقص.", lang))
        out.append(cl.compose(cl.Layout(
            emoji="✅", lang=lang, project=project, goal=goal, step=title,
            title=cl._t("Re-checked: step is fine", "إعادة الفحص: الخطوة سليمة", lang), what=what,
            rec=cl._t("Press ✅ OK, continue to close this card.",
                      "اكبس ✅ تمام، كمّل لنسكّر البطاقة.", lang))))
    return out[0], out[1]


def dependants_card(es: dict, deps: list, how: str, *, project: str = "",
                    goal: Optional[int] = None) -> tuple:
    """(en, ar) — ONE card when a step was skipped / failed: its dependants are held
    (shared card layout, chat/card_layout.py)."""
    from chat import card_layout as cl  # noqa: PLC0415
    why_en = {"explicit": "depends on it", "transitive": "depends on a step that depends on it",
              "consumer": "calls what it was to build", "capability": "same capability"}
    why_ar = {"explicit": "بتعتمد عليها", "transitive": "بتعتمد على خطوة بتعتمد عليها",
              "consumer": "بتستعمل الشي اللي كانت رح تبنيه", "capability": "نفس الشغلة"}
    st_en = {"skipped": "was skipped", "failed": "did not finish",
             "cancelled": "was cancelled"}.get(how, how)
    st_ar = {"skipped": "انتخطّت", "failed": "ما خلصت", "cancelled": "انلغت"}.get(how, how)
    out = []
    for lang, st, why in (("en", st_en, why_en), ("ar", st_ar, why_ar)):
        items = [f"• «{d['title']}» — {why.get(d['why'], d['why'])}" for d in deps[:10]]
        if len(deps) > 10:
            items.append(f"• … +{len(deps) - 10}")
        out.append(cl.compose(cl.Layout(
            emoji="⏸️", lang=lang, project=project, goal=goal, step=str(es.get("title") or ""),
            title=cl._t(f"{len(deps)} step(s) on hold", f"{len(deps)} خطوة واقفة", lang),
            what=[cl._t(f"This step {st}, so I stopped the steps that need it.",
                        f"هالخطوة {st}، فوقّفت الخطوات المحتاجينها.", lang),
                  cl._t("No other step will build it implicitly.",
                        "وما في خطوة تانية رح تبنيها من تحت لتحت.", lang)],
            sections=[(cl._t("On hold:", "الواقفين:", lang), items)],
            rec=cl._t("🔁 Retry the stopped step first.", "🔁 جرّب الخطوة اللي وقفت أول.", lang))))
    return out[0], out[1]
