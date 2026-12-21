"""v2/text_sim.py — ONE Unicode/Arabic-aware text normaliser + similarity core.

Why (Phase 8, 2026-10-29 Example course-report series): every cross-spec memory
mechanism tokenised with ASCII-only regexes ([a-z0-9]{4,}, [A-Za-z]...), so an
Arabic request fingerprinted as {word, excel} — two byte-identical Arabic messages
were "not a recurrence", and the repeat detector matched unrelated specs through
Arabic filler (إلى، حسب، فيه). This module is the shared, PURE, dependency-free
core used by the repeat detector (v2/prior_attempts.py, repeat_area), the
auto-review recurrence check and the lessons tokenizer:

  normalize(text)      html-unescape, Slack markup, Arabic letter folding
                       (أإآٱ→ا, ى→ي, ة→ه, ؤ→و, ئ→ي), diacritics/tatweel removed,
                       Arabic-Indic digits → ASCII, lowercase, punctuation → space
  tokens(text)         significant word tokens (Latin ≥3, Arabic ≥3 after a light
                       prefix strip وال/بال/لل/ال…), Arabic + English stopwords and
                       dialect filler dropped
  char_ngrams(text)    word-bounded character 3-grams of the significant tokens —
                       robust to Arabic morphology (الدورة / دورة / للدورة share grams)
  similarity(a, b)     0..1 blend of char-gram cosine and token Jaccard
  path_segments(text)  URL path / file path segments (the route/file overlap signal)
  symptom_hits(text)   "doesn't show / stuck loading / didn't work" symptom phrases
                       in Arabic (MSA + Levantine/Gulf/Egyptian) and English
"""
from __future__ import annotations

import html
import math
import re
from collections import Counter

_AR_DIACRITICS = re.compile(r"[\u0610-\u061A\u064B-\u065F\u0670\u06D6-\u06ED\u0640]")
_AR_FOLD = str.maketrans({
    "أ": "ا", "إ": "ا", "آ": "ا", "ٱ": "ا", "ى": "ي", "ة": "ه", "ؤ": "و", "ئ": "ي",
    "٠": "0", "١": "1", "٢": "2", "٣": "3", "٤": "4", "٥": "5", "٦": "6", "٧": "7",
    "٨": "8", "٩": "9", "،": " ", "؛": " ", "؟": " ", "«": " ", "»": " ",
})
_ANGLE_TAG = re.compile(r"<(?:[^>|]+\|)?([^>]+)>")          # <url|label> → label / <@U..> → @U..
_URL = re.compile(r"https?://\S+")
_NON_WORD = re.compile(r"[^\w]+", re.UNICODE)
_ARABIC = re.compile(r"[\u0600-\u06FF]")

# Arabic (MSA + dialect filler) and English stopwords — words that carry no
# "area" meaning. Stored NORMALISED (folded) so lookups match normalize() output.
_STOP_RAW = """
a an the this that these those of to in on at for and or but if is are be been was were it its with as by from
into out we i you he she they my your our their me us not no yes get got make made add fix build create update
change set use need want please can could would should will just now new also only more most any all some when
where what why how which who about over under after before does did done being there here than then very much
still again same issue problem error working work page show shows shown data one two
في من الى على عن مع هذا هذه هاد هادا هاي ذلك تلك التي الذي الذين اللي يلي او ام ثم لكن بس كمان ايضا حتى اذا
لو ان انه انها كان كانت يكون تكون هو هي هم انا احنا نحن انت انتم كل بعض اي اية شي شو ايش ماذا ليش لماذا كيف
وين اين متى لما عند عندي عندنا لدي لدينا فيه فيها فيهم بدي بدنا نريد اريد يريد ممكن لازم يجب رجاء الرجاء فضلك
سمحت يعني طيب تمام اوك حسب مثل زي بين قبل بعد فوق تحت هنا هناك هيك هكذا جدا كثير شوي فقط بعدين لسا لسه
ما لا لم لن ليس مش مو مب قد تم يتم صار صارت جديد جديده
"""


def _fold(s: str) -> str:
    return _AR_DIACRITICS.sub("", (s or "").translate(_AR_FOLD))


STOPWORDS = frozenset(_fold(w).lower() for w in _STOP_RAW.split())
_AR_PREFIXES = ("وبال", "وال", "بال", "كال", "فال", "لل", "ال", "و")


def normalize(text: str) -> str:
    """Lowercased, folded, de-marked text with punctuation collapsed to spaces.
    URLs are kept as their path words (the route IS the area)."""
    if not text:
        return ""
    s = html.unescape(str(text))
    s = _ANGLE_TAG.sub(r" \1 ", s)
    s = _URL.sub(lambda m: " " + re.sub(r"[/?#=&.:_-]+", " ", m.group(0)) + " ", s)
    s = _fold(s).lower()
    s = _NON_WORD.sub(" ", s).replace("_", " ")
    return re.sub(r"\s+", " ", s).strip()


def _stem(w: str) -> str:
    """Light Arabic prefix strip (keeps ≥3 letters): الدورة/للدورة/والدورة → دوره."""
    if _ARABIC.search(w):
        for p in _AR_PREFIXES:
            if w.startswith(p) and len(w) - len(p) >= 3:
                return w[len(p):]
    return w


def tokens(text: str, *, min_len: int = 3) -> set:
    """Significant tokens (stopwords, pure numbers and short words dropped)."""
    out = set()
    for w in normalize(text).split():
        if w in STOPWORDS or w.isdigit():
            continue
        w = _stem(w)
        if len(w) < min_len or w in STOPWORDS:
            continue
        out.add(w)
    return out


def char_ngrams(text: str, n: int = 3) -> Counter:
    """Word-bounded char n-grams over the significant tokens (bag, with counts)."""
    grams: Counter = Counter()
    for w in tokens(text):
        p = "#" + w + "#"
        if len(p) <= n:
            grams[p] += 1
            continue
        for i in range(len(p) - n + 1):
            grams[p[i:i + n]] += 1
    return grams


def _cosine(a: Counter, b: Counter) -> float:
    if not a or not b:
        return 0.0
    dot = sum(v * b.get(k, 0) for k, v in a.items())
    na = math.sqrt(sum(v * v for v in a.values()))
    nb = math.sqrt(sum(v * v for v in b.values()))
    return dot / (na * nb) if na and nb else 0.0


def jaccard(a: set, b: set) -> float:
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)


def similarity(a: str, b: str) -> float:
    """0..1 = 0.6 x char-3gram cosine + 0.4 x token Jaccard. Identical requests
    score 1.0; Arabic morphology variants keep a high gram overlap; filler-only
    overlap scores near 0 because stopwords never reach either term."""
    ta, tb = tokens(a), tokens(b)
    if not ta or not tb:
        return 0.0
    return round(0.6 * _cosine(char_ngrams(a), char_ngrams(b)) + 0.4 * jaccard(ta, tb), 4)


# ── routes / files ───────────────────────────────────────────────────────
_PATHISH = re.compile(r"(?:https?://[^\s<>|]+|(?:[\w.-]+/)+[\w.-]+)")
_GENERIC_SEGS = frozenset("""
src app apps lib libs api v1 v2 www com net org http https index main views view pages page components component
shared common core services service controllers controller models model module modules tests test spec specs html
ts js tsx jsx cs css scss json md py dto dtos utils util helpers helper assets public admin panel dist build github
pull pulls blob tree master
""".split())


_HOSTLIKE = re.compile(r"^[\w-]+(?:\.[\w-]+)*\.(?:com|net|org|io|ai|co|app|dev|edu|info|biz|me|sa|ae|tr|eg|jo|uk|de)(?=/|$|#)", re.I)


def path_segments(text: str) -> set:
    """Lower-cased URL/file path segments (≥3 chars, no ids/extensions/generic
    dirs): '/courses/course/399/reports' and 'views/courses/course/reports/
    reports.component.ts' both yield {courses, course, reports}."""
    segs = set()
    for m in _PATHISH.findall(html.unescape(str(text or ""))):
        m = re.sub(r"^https?://[^/]+", "", m)
        # a scheme-less host (Slack link labels: 'panel.example.com/courses/..')
        # is not a route; the tenant's own domain would otherwise link
        # every request that pastes a URL.
        m = _HOSTLIKE.sub("", m)
        for part in re.split(r"[/\\?#=&]+", m):
            for p in re.split(r"[.\-_]+", part.lower()):
                if len(p) >= 3 and not p.isdigit() and p not in _GENERIC_SEGS \
                        and not _ARABIC.search(p):
                    segs.add(p)
    return segs


def path_overlap(cur: set, prior: set) -> float:
    """Share of the CURRENT request's path segments that a prior attempt touched."""
    if not cur or not prior:
        return 0.0
    return len(cur & prior) / len(cur)


# ── symptom phrases (repro-first trigger) ─────────────────────────────────
_SYMPTOMS_RAW = (
    # Arabic — "doesn't show / appear / work / load", "stuck loading", "didn't work"
    "لا يعرض", "لا تعرض", "ما بيعرض", "ما يعرض", "مش عم يعرض", "ما عم يعرض", "لا يظهر", "لا تظهر",
    "ما بيظهر", "ما يظهر", "مش ظاهر", "مو ظاهر", "ما ظهر", "لم يظهر", "لم تظهر", "جاري التحميل",
    "عم يحمل", "بيضل يحمل", "ضل يحمل", "يبقى يحمل", "عالق", "معلق", "ما زبط", "مازبط", "ما ضبط",
    "ما اشتغل", "مش شغال", "مو شغال", "ما بيشتغل", "لا يعمل", "لا تعمل", "لم يعمل", "لم تعمل",
    "ما في بيانات", "لا توجد بيانات", "لا يوجد بيانات", "فاضي", "فارغ", "لسا نفس", "لسه نفس",
    "نفس المشكلة", "ما تغير", "ما انحل", "لم يتم حل", "لا يفتح", "ما بيفتح", "ما يفتح",
    "ما عم يطلع", "ما بيطلع", "لا يطلع",
    # English
    "doesn't show", "does not show", "not showing", "doesn't display", "not displaying",
    "doesn't load", "not loading", "stuck loading", "keeps loading", "infinite loading",
    "doesn't work", "does not work", "not working", "still broken", "no data",
    "empty table", "blank page", "spinner", "didn't work", "did not work", "same problem",
)
SYMPTOM_PHRASES = tuple(sorted({normalize(p) for p in _SYMPTOMS_RAW if normalize(p)},
                               key=len, reverse=True))


def symptom_hits(text: str) -> list:
    """The symptom phrases present in text (normalised match on word bounds)."""
    n = " " + normalize(text) + " "
    hits: list = []
    for p in SYMPTOM_PHRASES:
        if (" " + p + " ") in n and not any(p in h for h in hits):
            hits.append(p)
    return hits[:6]
