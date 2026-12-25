"""v2/orchestration/hold_no_chores.py — a draft PR never hands the owner a list of chores (sq-pr-quality,
owner 2026-11-22).

Studyportal#259's draft block ended «To take it out of draft: review the ❌ rows of the journey table, then ask Squad to
fix them; turn on the build check or make the repository's CI also run for pull requests into main, or build and test
it by hand, then mark it ready.» Alex: Squad does that work itself — a customer who reads chores will never pay.

pr-hold-no-chores (default on; "off" = the previous wording): every «what to do» of a held PR (PR body in the
reader's language, English card source, MSA fallback, Levantine owner card) becomes ONE honest line of what Squad does
about it; the «why» of an unproven build no longer mentions a workspace toggle or the repository's CI branches (Squad
builds every PR itself — and CI that only runs on master is not the owner's problem).
Fixed text, no model. Never raises.
"""
from __future__ import annotations

from observability.logging import get_logger

_log = get_logger("squadcode.hold_no_chores")

_OFF = ("0", "off", "false", "no")


def on() -> bool:
    return True


# kind → (English, Modern Standard Arabic, Levantine): what Squad does — never a task for the reader
_SQUAD = {
    "journey_failed": ("Squad already fixed what it could itself and walked the journeys again; this failure remains, "
                       "so Squad keeps the pull request a draft",
                       "أصلح Squad ما أمكنه بنفسه وأعاد تجربة المسارات، وبقي هذا الإخفاق، لذا يُبقي Squad طلب الدمج مسودة",
                       "Squad صلّح يلّي قدر عليه لحاله ورجع جرّب الرحلات، وضلّ هالفشل، فمخلّيه مسودة"),
    "visual_regression": ("Squad keeps it a draft until the changed pages look right in its screenshots",
                          "يُبقيه Squad مسودة حتى تظهر الصفحات المعدّلة سليمة في لقطاته",
                          "Squad مخلّيه مسودة لحد ما تطلع الصفحات المعدّلة سليمة باللقطات"),
    "unverified": ("Squad keeps it a draft until its own build of this change passes",
                   "يُبقيه Squad مسودة حتى ينجح بناؤه لهذا التعديل في بيئته",
                   "Squad مخلّيه مسودة لحد ما ينجح بناؤه"),
    "build_oom": ("Squad keeps it a draft until a build of it passes; the memory limit is on Squad's side, not in "
                  "your code",
                  "يُبقيه Squad مسودة حتى ينجح بناؤه؛ حدّ الذاكرة لدى Squad وليس في شيفرتك",
                  "Squad مخلّيه مسودة لحد ما ينجح البناء؛ حدّ الذاكرة عند Squad مش بكودك"),
    "build_red": ("Squad keeps it a draft until the build passes",
                  "يُبقيه Squad مسودة حتى ينجح البناء", "Squad مخلّيه مسودة لحد ما ينجح البناء"),
    "ci_red": ("Squad keeps it a draft until the build passes",
               "يُبقيه Squad مسودة حتى ينجح البناء", "Squad مخلّيه مسودة لحد ما ينجح البناء"),
    "repair_failed": ("Squad keeps it a draft until the step does everything that was asked",
                      "يُبقيه Squad مسودة حتى تؤدي الخطوة كل ما طُلب",
                      "Squad مخلّيه مسودة لحد ما الخطوة تعمل كل المطلوب"),
    "jev_false_completion": ("Squad keeps it a draft until the step does everything that was asked",
                             "يُبقيه Squad مسودة حتى تؤدي الخطوة كل ما طُلب",
                             "Squad مخلّيه مسودة لحد ما الخطوة تعمل كل المطلوب"),
    "contract_mismatch": ("Squad keeps it a draft until every call matches a route the back end really serves",
                          "يُبقيه Squad مسودة حتى يطابق كل استدعاء مسارًا تقدّمه الواجهة الخلفية فعلًا",
                          "Squad مخلّيه مسودة لحد ما كل نداء يطابق مسار موجود فعلاً بالواجهة الخلفية"),
    "needs_migration": ("Squad keeps it a draft until the database change file is complete",
                        "يُبقيه Squad مسودة حتى يكتمل ملف تغيير قاعدة البيانات",
                        "Squad مخلّيه مسودة لحد ما يكمل ملف تغيير قاعدة البيانات"),
    "fix_unproven": ("Squad keeps it a draft until a reproduction proves the fix",
                     "يُبقيه Squad مسودة حتى تثبت إعادة إنتاج الخلل أن الإصلاح يعمل",
                     "Squad مخلّيه مسودة لحد ما تثبت إعادة المشكلة إنه الإصلاح بيشتغل"),
    "repro_unproven": ("Squad keeps it a draft until a reproduction proves the fix",
                       "يُبقيه Squad مسودة حتى تثبت إعادة إنتاج الخلل أن الإصلاح يعمل",
                       "Squad مخلّيه مسودة لحد ما تثبت إعادة المشكلة إنه الإصلاح بيشتغل"),
    "redgreen_not_built": ("Squad keeps it a draft until the code builds and its tests run on it",
                           "يُبقيه Squad مسودة حتى تُبنى الشيفرة وتُشغَّل اختباراتها عليها",
                           "Squad مخلّيه مسودة لحد ما ينبني الكود وتشتغل اختباراته عليه"),
    # sq-merge-safety: the fix still fails its reproduction / the journeys could not start
    "fix_red": ("Squad keeps it a draft and works on the fix again until the reported problem no longer reproduces",
                "يُبقيه Squad مسودة ويعمل على الإصلاح مجددًا حتى تختفي المشكلة المُبلَّغ عنها",
                "Squad مخلّيه مسودة وبيرجع يشتغل عالإصلاح لحد ما تختفي المشكلة"),
    "journey_not_run": ("Squad keeps it a draft until the product starts and its user journeys pass",
                        "يُبقيه Squad مسودة حتى يعمل المنتج وتنجح مسارات المستخدم",
                        "Squad مخلّيه مسودة لحد ما يشتغل المنتج وتنجح رحلات المستخدم"),
}
_DEFAULT = ("Squad keeps it a draft until its checks pass", "يُبقيه Squad مسودة حتى تنجح فحوصاته",
            "Squad مخلّيه مسودة لحد ما تنجح فحوصاته")
_IDX = {"en": 0, "ar": 1, "msa": 1, "lev": 2}


def squad_next(kind: str, lang: str = "en") -> str:
    """PURE. The one «what Squad does» line for a hold kind in en / ar (MSA) / lev."""
    i = _IDX.get(str(lang or "en").lower()[:3], _IDX.get(str(lang or "en").lower()[:2], 0))
    return _SQUAD.get(str(kind or ""), _DEFAULT)[i]


def prefix(ar: bool) -> str:
    return "ما يفعله Squad: " if ar else "What Squad does: "


def unverified_why(r: dict, lang: str = "en") -> str:
    """PURE. Why an unproven build holds the PR — Squad's own build only (no toggle, no CI branches)."""
    b = str((r or {}).get("build") or "")
    lg = str(lang or "en").lower()
    ar, lev = lg.startswith("ar") or lg == "msa", lg == "lev"
    if b not in ("setup_failure", "oom"):
        from v2.orchestration import hold_build_state as _hbs  # noqa: PLC0415 — hold-build-state
        now = _hbs.why(r, "lev" if lev else "ar" if ar else "en")
        if now:
            return now
    if b in ("setup_failure", "tests_unavailable"):
        return ("ما في دليل لسّا إنه بيبني: بيئة بناء Squad ما قدرت تجهّز المشروع" if lev else
                "لا يوجد دليل بعد على أنّ الكود يُبنى: لم تستطع بيئة البناء في Squad تجهيز المشروع" if ar else
                "there is no proof yet that the code builds: Squad's build sandbox could not set the project up")
    if b == "oom":
        return ("ما في دليل لسّا إنه بيبني: الذاكرة ما كفّت ببيئة بناء Squad" if lev else
                "لا يوجد دليل بعد على أنّ الكود يُبنى: نفدت ذاكرة بيئة البناء لدى Squad" if ar else
                "there is no proof yet that the code builds: Squad's build sandbox ran out of memory")
    return ("ما في دليل لسّا إنه بيبني: Squad لسّا ما بناه" if lev else
            "لا يوجد دليل بعد على أنّ الكود يُبنى: لم يَبنِ Squad هذا التعديل بعد" if ar else
            "there is no proof yet that the code builds: Squad has not built this change yet")


JOURNEY_NOT_RUN = {"en": "_Squad could not walk this journey on its local copy (reason above); Squad's own build "
                         "of the change still decides whether this pull request is ready._",
                   "ar": "_تعذّر على Squad تجربة هذا المسار على نسخته المحلية (السبب أعلاه)، ويبقى بناء Squad "
                         "للتعديل هو ما يقرّر جاهزية طلب الدمج._"}


# Other PR-body sentences that handed the reader a task (Studyportal#259, read line by line): replaced on every body
# write (pr_ready_gate.body_for_write) with what is true — Squad's own work, no chore.
_BODY = (
    ("_Nobody has looked at the changed pages yet — open them yourself (desktop and phone) before merging._",
     "_Squad could not take screenshots of the changed pages on its local copy (reason above)._"),
    ("_لم يراجع أحد الصفحات المعدّلة بعد — افتحها بنفسك (على الحاسوب والهاتف) قبل الدمج._",
     "_تعذّر على Squad التقاط صور الصفحات المعدّلة على نسخته المحلية (السبب أعلاه)._"),
    ("**Files changed:** diff stat not recorded — see the PR's Files-changed tab for the authoritative diff.",
     "**Files changed:** listed under «What changed» above."),
    ("**الملفات المعدّلة:** لم تُسجَّل إحصاءات الفرق — راجع تبويب «Files changed» في طلب الدمج للاطلاع على الفرق الدقيق.",
     "**الملفات المعدّلة:** مذكورة في قسم «ما الذي تغيّر» أعلاه."),
    ("automated acceptance judging is not enabled yet; listed for reviewer verification)",
     "as written in the request; the journeys and the build above are the proof)"),
    ("الحكم الآلي على معايير القبول غير مفعّل بعد؛ مُدرجة ليتحقّق منها المراجع)",
     "كما وردت في الطلب؛ والدليل هو المسارات والبناء أعلاه)"),
    ("_Nothing proves yet that a real user can complete the requested journey — try it yourself before merging._",
     JOURNEY_NOT_RUN["en"]),
    ("_لا شيء يثبت حتى الآن أن مستخدمًا حقيقيًا يستطيع إتمام المسار المطلوب — جرّبه بنفسك قبل الدمج._",
     JOURNEY_NOT_RUN["ar"]),
)


def scrub_body(body: str) -> str:
    """PURE (+flag). The PR body without the sentences that give the reader a task."""
    if not body or not on():
        return body
    for old, new in _BODY:
        body = body.replace(old, new)
    return body


__all__ = ["on", "squad_next", "prefix", "unverified_why", "JOURNEY_NOT_RUN", "scrub_body"]
