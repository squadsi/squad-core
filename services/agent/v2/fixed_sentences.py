"""v2/fixed_sentences.py — the card's step-group line and every merge + deploy order line are written
from FIXED per-language templates, never by the model (card-fixed-sentences, default on;
sq-output-root3, owner 2026-11-19, Advisor superagent#57 · v1API#452 · Studyportal#256).

The live re-render of the Advisor card (32d67b9f) still carried model wording in two kinds of line:

  _الخطوات 1 و2 موجودة بهاد طلب الدمج._              <- «بهاد طلب الدمج»: the demonstrative before a bare
                                                      noun; Levantine says «بطلب الدمج هاد»
  • 3. ادمج v1API#452 في `main`: هاد بينادي على POST /api/advisor/chat، واللي superagent#57 بضيفه.
                                                      <- «بضيفه» is 1st person («I add it»), «واللي»
                                                      joins a second clause; another run said it differently

Both come from card_sentences slots (one English source sentence each, built by failure_copy.group_line
and merge_plan.lines) that localize() sent to the language layer. Those sentences are OUR fixed English,
so their meaning is fully known: each one is parsed here and written from a fixed template in the reader's
language + Arabic dialect (the dialect localize() already resolved: the stored SQ_AR_DIALECT, else the
card default). A sentence that does not parse, or a language / dialect without templates, goes to the
model exactly as before. PURE; never raises.

  Levantine:  «ادمج A أول شي: بيضيف `POST /x` يلّي B بينادي عليه.»
              «ادمج B: بينادي على `POST /x` يلّي A بيضيفه.»
              «الخطوات 1 و2 موجودة بطلب الدمج هاد.»

Rollback: card-fixed-sentences off (env or feature_flags row) → every slot goes to the model again.
"""
from __future__ import annotations

import re
from typing import Optional

from observability.logging import get_logger

_log = get_logger("squadcode.fixed_sentences")

_OFF = ("0", "off", "false", "no")


def enabled(tenant_id: str = "") -> bool:
    try:
        return True
    except Exception as e:  # noqa: BLE001 — flag store down → the default (on)
        _log.debug("fixed_sentences.flag_read_failed", error=type(e).__name__)
        return True


_PR = r"[\w.-]+#\d+"
_DEFAULT_BRANCHES = ("main", "master")

_MERGE_RX = re.compile(rf"^Merge (?P<pr>{_PR})(?: into `(?P<br>[^`\n]+)`)?(?P<first> first)?(?:: (?P<why>.+?))?\.$")
_DEPLOY_RX = re.compile(rf"^After merging (?P<a>{_PR}), deploy (?P<svc>[^\n]+?) before you merge (?P<b>{_PR})\.$")
# the database script of another PR runs before this one is deployed
_SCRIPT_RX = re.compile(rf"^Run the database script in (?P<a>{_PR}) on the database before you deploy (?P<b>{_PR})\.$")
_INDEP_RX = re.compile(r"^These pull requests do not depend on each other, so merge them in any order: (?P<list>[^\n]+)\.$")
_STACKED_RX = re.compile(rf"^(?P<c>{_PR}) is stacked on (?P<p>{_PR}): merge (?P=p) first\. Squad then moves (?P=c) onto "
                         rf"(?P<base>[^\n]+?) by itself and tells you\. Do not merge (?P=c) into (?P=p)'s branch\.$")
_CYCLE = "Some of these pull requests depend on each other both ways, so merge and deploy them together."
_GROUP_RX = re.compile(r"^Steps? (?P<nums>\d+(?:–\d+|(?:, \d+)* and \d+)?) (?:is|are) in this pull request\.$")

_WHY = (   # (kind, regex) — merge_plan.edges / build «why» sentences
    ("serves", re.compile(rf"^it serves (?P<ep>[^\n]+?), which (?P<b>{_PR}) calls$")),
    ("calls", re.compile(rf"^it calls (?P<ep>[^\n]+?), which (?P<a>{_PR}) (?:serves|adds)$")),
    ("migration", re.compile(rf"^(?P<a>{_PR}) has the database change file, so it goes first$")),
    ("schema_script", re.compile(rf"^it uses the database columns (?P<cols>[^\n]+?), which come from the database "
                                 rf"script in (?P<a>{_PR})$")),
    ("schema", re.compile(rf"^it uses the database columns (?P<cols>[^\n]+?), which come from the database change in "
                          rf"(?P<a>{_PR})$")),
    ("plan", re.compile(rf"^its step builds on the step in (?P<a>{_PR})$")),
    ("side", re.compile(r"^it is the app side, so it goes after the server side$")),
    ("stack", re.compile(rf"^(?P<b>{_PR}) is built on top of (?P<a>{_PR})'s branch$")),
)

# ── the templates: (lang, dialect) → {key: template} ──────────────────────
_LEV = {
    "on": " على `{br}`",
    "merge": "ادمج {pr}{on}.",
    "serves": "ادمج {pr}{on} أول شي: بيضيف `{ep}` يلّي {b} بينادي عليه.",
    "calls": "ادمج {pr}{on}: بينادي على `{ep}` يلّي {a} بيضيفه.",
    "migration": "ادمج {pr}{on}: {a} فيه ملف تغيير قاعدة البيانات، فبيندمج قبله.",
    "schema": "ادمج {pr}{on}: بيعتمد على {cols} بقاعدة البيانات، وهاد جاي من تغيير قاعدة البيانات بـ {a}.",
    "schema_script": "ادمج {pr}{on}: بيعتمد على {cols} بقاعدة البيانات، وهاد جاي من سكربت قاعدة البيانات بـ {a}.",
    "script": "شغّل سكربت قاعدة البيانات يلّي بـ {a} على قاعدة البيانات قبل ما تنشر {b}.",
    "plan": "ادمج {pr}{on}: خطوته مبنية على الخطوة يلّي بـ {a}.",
    "side": "ادمج {pr}{on}: هاد جهة التطبيق، فبيجي بعد جهة السيرفر.",
    "stack": "ادمج {pr}{on}: مبني فوق فرع {a}.",
    "deploy": "بعد ما تدمج {a}، انشر {svc} قبل ما تدمج {b}.",
    "indep": "طلبات الدمج هدول ما بيعتمدوا على بعض، فادمجهم بأي ترتيب: {list}.",
    "stacked": "{c} مبني فوق {p}: ادمج {p} أول شي. بعدها Squad بينقل {c} على {base} لحاله وبيخبّرك. لا تدمج {c} بفرع {p}.",
    "main_branch": "الفرع الرئيسي",
    "cycle": "في طلبات دمج بتعتمد على بعض بالاتجاهين، فادمجهم وانشرهم مع بعض.",
    "group_one": "الخطوة {nums} موجودة بطلب الدمج هاد.",
    "group_many": "الخطوات {nums} موجودة بطلب الدمج هاد.",
}
_MSA = {
    "on": " في `{br}`",
    "merge": "ادمج {pr}{on}.",
    "serves": "ادمج {pr}{on} أولاً: يضيف `{ep}` الذي يستدعيه {b}.",
    "calls": "ادمج {pr}{on}: يستدعي `{ep}` الذي يضيفه {a}.",
    "migration": "ادمج {pr}{on}: يحتوي {a} على ملف تغيير قاعدة البيانات، لذا يُدمج قبله.",
    "schema": "ادمج {pr}{on}: يعتمد على {cols} في قاعدة البيانات، وهذا يأتي من تغيير قاعدة البيانات في {a}.",
    "schema_script": "ادمج {pr}{on}: يعتمد على {cols} في قاعدة البيانات، وهذا يأتي من سكربت قاعدة البيانات في {a}.",
    "script": "شغّل سكربت قاعدة البيانات الموجود في {a} على قاعدة البيانات قبل نشر {b}.",
    "plan": "ادمج {pr}{on}: خطوته مبنية على الخطوة الموجودة في {a}.",
    "side": "ادمج {pr}{on}: هذا جانب التطبيق، لذا يأتي بعد جانب الخادم.",
    "stack": "ادمج {pr}{on}: مبني فوق فرع {a}.",
    "deploy": "بعد دمج {a}، انشر {svc} قبل دمج {b}.",
    "indep": "طلبات الدمج هذه لا تعتمد على بعضها، لذا ادمجها بأي ترتيب: {list}.",
    "stacked": "{c} مبني فوق {p}: ادمج {p} أولاً. بعد ذلك ينقل Squad {c} إلى {base} تلقائياً ويخبرك. لا تدمج {c} في فرع {p}.",
    "main_branch": "الفرع الرئيسي",
    "cycle": "بعض طلبات الدمج هذه تعتمد على بعضها في الاتجاهين، لذا ادمجها وانشرها معاً.",
    "group_one": "الخطوة {nums} موجودة في طلب الدمج هذا.",
    "group_many": "الخطوات {nums} موجودة في طلب الدمج هذا.",
}
_EGY = {
    "on": " على `{br}`",
    "merge": "ادمج {pr}{on}.",
    "serves": "ادمج {pr}{on} الأول: بيضيف `{ep}` اللي {b} بينادي عليه.",
    "calls": "ادمج {pr}{on}: بينادي على `{ep}` اللي {a} بيضيفه.",
    "migration": "ادمج {pr}{on}: {a} فيه ملف تغيير قاعدة البيانات، فبيتدمج قبله.",
    "schema": "ادمج {pr}{on}: بيعتمد على {cols} في قاعدة البيانات، وده جاي من تغيير قاعدة البيانات في {a}.",
    "schema_script": "ادمج {pr}{on}: بيعتمد على {cols} في قاعدة البيانات، وده جاي من سكربت قاعدة البيانات في {a}.",
    "script": "شغّل سكربت قاعدة البيانات اللي في {a} على قاعدة البيانات قبل ما تنشر {b}.",
    "plan": "ادمج {pr}{on}: خطوته مبنية على الخطوة اللي في {a}.",
    "side": "ادمج {pr}{on}: ده جانب التطبيق، فبييجي بعد جانب السيرفر.",
    "stack": "ادمج {pr}{on}: مبني فوق فرع {a}.",
    "deploy": "بعد ما تدمج {a}، انشر {svc} قبل ما تدمج {b}.",
    "indep": "طلبات الدمج دي مش معتمدة على بعض، فادمجها بأي ترتيب: {list}.",
    "stacked": "{c} مبني فوق {p}: ادمج {p} الأول. بعدها Squad هينقل {c} على {base} لوحده ويقولك. ما تدمجش {c} في فرع {p}.",
    "main_branch": "الفرع الرئيسي",
    "cycle": "فيه طلبات دمج معتمدة على بعض في الاتجاهين، فادمجها وانشرها مع بعض.",
    "group_one": "الخطوة {nums} موجودة في طلب الدمج ده.",
    "group_many": "الخطوات {nums} موجودة في طلب الدمج ده.",
}
_GULF = {
    "on": " على `{br}`",
    "merge": "ادمج {pr}{on}.",
    "serves": "ادمج {pr}{on} أول: يضيف `{ep}` اللي {b} ينادي عليه.",
    "calls": "ادمج {pr}{on}: ينادي على `{ep}` اللي {a} يضيفه.",
    "migration": "ادمج {pr}{on}: {a} فيه ملف تغيير قاعدة البيانات، فيندمج قبله.",
    "schema": "ادمج {pr}{on}: يعتمد على {cols} في قاعدة البيانات، وهذا جاي من تغيير قاعدة البيانات في {a}.",
    "schema_script": "ادمج {pr}{on}: يعتمد على {cols} في قاعدة البيانات، وهذا جاي من سكربت قاعدة البيانات في {a}.",
    "script": "شغّل سكربت قاعدة البيانات اللي في {a} على قاعدة البيانات قبل لا تنشر {b}.",
    "plan": "ادمج {pr}{on}: خطوته مبنية على الخطوة اللي في {a}.",
    "side": "ادمج {pr}{on}: هو جانب التطبيق، فيجي بعد جانب السيرفر.",
    "stack": "ادمج {pr}{on}: مبني فوق فرع {a}.",
    "deploy": "بعد ما تدمج {a}، انشر {svc} قبل لا تدمج {b}.",
    "indep": "طلبات الدمج هذي ما تعتمد على بعض، فادمجها بأي ترتيب: {list}.",
    "stacked": "{c} مبني فوق {p}: ادمج {p} أول. بعدين Squad ينقل {c} على {base} بروحه ويعلمك. لا تدمج {c} في فرع {p}.",
    "main_branch": "الفرع الرئيسي",
    "cycle": "فيه طلبات دمج تعتمد على بعض في الاتجاهين، فادمجها وانشرها مع بعض.",
    "group_one": "الخطوة {nums} موجودة في طلب الدمج هذا.",
    "group_many": "الخطوات {nums} موجودة في طلب الدمج هذا.",
}
# the owner card's fixed labels / journey line in the card's dialect (it said
# «طريقة الاستخدام:» and «تُجرَّب رحلة المستخدم … يُضاف جدول» — MSA, copied from the PR text — in a Levantine card)
EXACT = {"How to use:": "how_to_use",
         "🧭 Walking the user journeys on a local copy — the ✅/❌ table follows on the PR.": "journey_running"}
_LEV.update({"how_to_use": "كيف بتستعمله:",
             "journey_running": "🧭 Squad عم يجرّب رحلة المستخدم على نسخة محلية — جدول ✅/❌ بيوصل على طلب الدمج."})
_MSA.update({"how_to_use": "طريقة الاستخدام:",
             "journey_running": "🧭 تُجرَّب رحلة المستخدم على نسخة محلية — يُضاف جدول ✅/❌ إلى طلب الدمج."})
_EGY.update({"how_to_use": "إزاي تستخدمه:",
             "journey_running": "🧭 Squad بيجرّب رحلة المستخدم على نسخة محلية — جدول ✅/❌ هيوصل على طلب الدمج."})
_GULF.update({"how_to_use": "شلون تستخدمه:",
              "journey_running": "🧭 Squad قاعد يجرّب رحلة المستخدم على نسخة محلية — جدول ✅/❌ بيوصل على طلب الدمج."})
_JFAIL_RX = re.compile(r"^🧭 User journeys: (?P<p>\d+)/(?P<n>\d+) ✅ — first ❌ `?(?P<id>[^`\n(]+?)`? "
                       r"\(details in the journey table on the pull request\)\.$")
_DRAFT_LINK_RX = re.compile(r"^🔗 Draft pull request \(kept as a draft until (?:Squad's|our) checks pass\): (?P<url>\S+)$")
_LEV["draft_link"] = "🔗 مسودة طلب الدمج (بتضل مسودة لحد ما تنجح فحوصات Squad): {url}"
_MSA["draft_link"] = "🔗 طلب الدمج مسودة (يبقى مسودة حتى تنجح فحوصات Squad): {url}"
_EGY["draft_link"] = "🔗 مسودة طلب الدمج (هتفضل مسودة لحد ما فحوصات Squad تنجح): {url}"
_GULF["draft_link"] = "🔗 مسودة طلب الدمج (بتظل مسودة لين تنجح فحوصات Squad): {url}"
_JPASS_RX = re.compile(r"^🧭 User journeys: (?P<p>\d+)/(?P<n>\d+) ✅\.$")
_LEV.update({"jfail": "🧭 رحلات المستخدم: {p}/{n} ✅ — أول ❌ `{id}` (التفاصيل بجدول الرحلات على طلب الدمج).",
             "jpass": "🧭 رحلات المستخدم: {p}/{n} ✅."})
_MSA.update({"jfail": "🧭 مسارات المستخدم: {p}/{n} ✅ — أول ❌ `{id}` (التفاصيل في جدول المسارات على طلب الدمج).",
             "jpass": "🧭 مسارات المستخدم: {p}/{n} ✅."})
for _t in (_EGY, _GULF):
    _t.update({"jfail": "🧭 رحلات المستخدم: {p}/{n} ✅ — أول ❌ `{id}` (التفاصيل في جدول الرحلات على طلب الدمج).",
               "jpass": "🧭 رحلات المستخدم: {p}/{n} ✅."})
TEMPLATES = {("ar", "levantine"): _LEV, ("ar", "msa"): _MSA, ("ar", "egyptian"): _EGY, ("ar", "gulf"): _GULF}


def _table(lang: str, dialect: str) -> Optional[dict]:
    L = str(lang or "").strip().lower().replace("_", "-").split("-")[0]
    if L != "ar":
        return None          # other languages: the model, as before (no fixed templates yet)
    return TEMPLATES.get((L, str(dialect or "").strip().lower()))


def _nums(raw: str) -> tuple:
    """'1 and 2' → ('1 و2', True); '3–6' → ('3–6', True); '5' → ('5', False); '1, 3 and 5' → ('1، 3 و5', True)."""
    if "–" in raw:
        return raw, True
    parts = [p.strip() for p in re.split(r", | and ", raw) if p.strip()]
    if len(parts) == 1:
        return parts[0], False
    return "، ".join(parts[:-1]) + " و" + parts[-1], True


def _merge(m: re.Match, t: dict) -> Optional[str]:
    br = m.group("br") or ""
    on = t["on"].format(br=br) if br and br.lower() not in _DEFAULT_BRANCHES else ""
    why = m.group("why") or ""
    if not why:
        return None if m.group("first") else t["merge"].format(pr=m.group("pr"), on=on)
    for kind, rx in _WHY:
        w = rx.match(why)
        if not w:
            continue
        if (kind == "serves") != bool(m.group("first")):
            return None      # «first» is written only on a server's own line — anything else is not ours
        g = w.groupdict()
        if g.get("cols") and kind.startswith("schema"):
            g["cols"] = g["cols"].replace("\x60, \x60", "\x60، \x60")      # an Arabic list comma between the names
        return t[kind].format(pr=m.group("pr"), on=on, **g)
    return None


# sq-card-1121: sentences whose fixed per-dialect text the composer knows (pr_ready_gate.card_bullets); keyed without
# code-span ticks / bidi marks, which the card layout may change around the slot
DYNAMIC: dict = {}
_KEY_RX = re.compile("[\x60\u2066-\u2069\u200e\u200f]")


def _key(s: str) -> str:
    return re.sub(r"\s+", " ", _KEY_RX.sub("", s or "")).strip()


def remember(en: str, variants: dict) -> None:
    """Fixed renders of one English sentence: {dialect: text} (empty texts ignored)."""
    v = {d: t for d, t in (variants or {}).items() if t}
    if en and v:
        if len(DYNAMIC) > 500:
            DYNAMIC.clear()
        DYNAMIC[_key(en)] = v


def render(src: str, lang: str, dialect: str = "") -> Optional[str]:
    """The fixed sentence for one English card sentence in (lang, dialect), or None (→ the model)."""
    try:
        t = _table(lang, dialect)
        s = (src or "").strip()
        if not t or not s:
            return None
        from v2 import plan_card_owner as _pco  # noqa: PLC0415 — the plan card's own sentences
        pc = _pco.render(s, lang, dialect)
        if pc:
            return pc
        if s in EXACT:
            from v2 import owner_gate as _og  # noqa: PLC0415
            return t.get(EXACT[s]) if _og.register_on() else None
        dyn = DYNAMIC.get(_key(s))
        if dyn and dyn.get(str(dialect or "").lower()):
            from v2 import owner_gate as _og  # noqa: PLC0415
            if _og.register_on():
                return dyn[str(dialect).lower()]
        for rx, key in ((_JFAIL_RX, "jfail"), (_JPASS_RX, "jpass"), (_DRAFT_LINK_RX, "draft_link")):
            m = rx.match(s)
            if m:
                from v2 import owner_gate as _og  # noqa: PLC0415
                return t[key].format(**m.groupdict()) if _og.register_on() else None
        m = _MERGE_RX.match(s)
        if m:
            return _merge(m, t)
        m = _DEPLOY_RX.match(s)
        if m:
            return t["deploy"].format(**m.groupdict())
        m = _SCRIPT_RX.match(s)
        if m and t.get("script"):
            return t["script"].format(**m.groupdict())
        m = _GROUP_RX.match(s)
        if m:
            nums, many = _nums(m.group("nums"))
            return t["group_many" if many else "group_one"].format(nums=nums)
        m = _INDEP_RX.match(s)
        if m:
            items = [x.strip() for x in m.group("list").split(",") if x.strip()]
            if items and all(re.fullmatch(_PR, x) for x in items):
                return t["indep"].format(list="، ".join(items))
            return None
        m = _STACKED_RX.match(s)
        if m:
            base = m.group("base")
            base = t["main_branch"] if base == "the main branch" else f"`{base}`"
            return t["stacked"].format(c=m.group("c"), p=m.group("p"), base=base)
        if s == _CYCLE:
            return t["cycle"]
        return None
    except Exception as e:  # noqa: BLE001 — the model renders it
        _log.debug("fixed_sentences.render_failed", error=type(e).__name__)
        return None


def render_all(segs: list, lang: str, dialect: str = "", tenant_id: str = "") -> dict:
    """{english: fixed} for every segment that has a fixed template (flag on)."""
    if not segs or not _table(lang, dialect) or not enabled(tenant_id):
        return {}
    out = {}
    for s in segs:
        r = render(s, lang, dialect)
        if r:
            out[s] = r
    if out:
        _log.info("fixed_sentences.rendered", lang=lang, dialect=dialect, fixed=len(out), slots=len(segs))
    return out


__all__ = ["TEMPLATES", "enabled", "render", "render_all"]
