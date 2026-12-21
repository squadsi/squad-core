"""P3: acceptance-criterion verification primitives (pure).

Today "correct execution" = parses + compiles + planned files touched + the
executor LLM self-reports done. The design's measurable acceptance criteria are
never machine-checked against the delivered code.

This module is the GATE PRIMITIVE for closing that gap:
  * classify_criterion → which tier can verify it (test / code_shape / semantic)
  * check_code_shape    → a deterministic L1 check (does the changed code
                          actually contain the endpoint / symbol / path the
                          criterion names?)

It is intentionally pure + standalone so it can be unit-tested in isolation.
Wiring it into the per-todo execution loop (claude_runner / spec_pipeline) is a
separate, flag-gated step — that hot
path can only be trusted after a live pipeline run, so it is NOT flipped here.
"""
from __future__ import annotations

import re

# A criterion that names a concrete test / status code / assertion → an
# objective test can verify it (tier "test"). LEGACY — the live acceptance gate
# reads classify_criterion, so this
# regex must stay byte-identical; the 2026-10-07 hardening lives in the opt-in
# `_HARD_*` regexes below, read ONLY via classify_criterion(hardened=True).
_TEST_RE = re.compile(
    r"\b(unit test|tests?\b|passes?\b|assert\w*|coverage)\b|"
    r"\breturns?\s+\d{3}\b|\bstatus\s+\d{3}\b|\bhttp\s+\d{3}\b",
    re.IGNORECASE,
)
# A criterion that names a code artifact (endpoint/symbol/file/path) → a cheap
# grep/atlas presence check can verify it (tier "code_shape"). LEGACY — see above.
_SHAPE_RE = re.compile(
    r"\b(endpoint|route|file|function|method|class|field|column|table|"
    r"component|module|migration|handler|exists|registered|added|created|"
    r"wired|persisted)\b|/\S+",
    re.IGNORECASE,
)

# ══════════════════════════════════════════════════════════════════════
# HARDENED classifier (2026-10-07) — opt-in via classify_criterion(hardened=True).
# ONLY the DARK plan-verifiability gate (v2/plan_verifiability.classify) reads
# the hardened path. The legacy path above is left UNTOUCHED so the live, enabled
# acceptance gate (feature-acceptance-gate on) keeps its exact tiering — the
# hardening must NOT change prod behaviour on merge (esp. not re-route Arabic
# criteria into the Latin-only check_code_shape → false fails for the main,
# Arabic-heavy customer).
# ══════════════════════════════════════════════════════════════════════

# Max criterion length fed to the HARDENED regex engine — a pathological
# multi-KB criterion must not become a latency hazard. Cues appear early;
# truncation is safe.
_MAX_CRITERION_LEN = 2000

# ── Tier "test": a concrete, runnable check. The legacy regex matched BARE
# "passes"/"tests"/"coverage", so edu prose ("the student passes the quiz",
# "lists the tests available", "insurance coverage is displayed") false-reads as
# `test` → an apply-gate would false-ADMIT it. Hardened: those words only count
# WITH test-context (unit/integration/suite/CI/assertion), or an explicit code.
_TEST_CTX = (
    r"unit|integration|e2e|end[-\s]?to[-\s]?end|smoke|regression|"
    r"acceptance|functional|suite|ci\b|pipeline|pytest|jest|mocha|"
    r"assert\w*|spec\b|snapshot|coverage|build"
)
# A test that PASSES / runs green: a test-context / test-word bound TIGHTLY
# (≤24 chars, no cross-word backtracking blow-up) to a pass/green verb.
# Separates a real test from "the student passes" (no test-word near "passes")
# and "lists the tests available" (no pass-verb near "tests").
_PASS = r"pass(?:es|ed)?|green|succeed(?:s|ed)?"
_TEST_WORD = r"tests?|suites?|assert\w*|spec\b|ci\b"
_HARD_TEST_RE = re.compile(
    # explicit numeric proof: returns/status/http/code <NNN>, or "status code"
    r"\breturns?\s+\d{3}\b|\bstatus(?:\s+code)?\s+\d{3}\b|\bhttp\s+\d{3}\b|"
    r"\bstatus\s+code\b|"
    # a bare assertion ("assert X", "the assertion holds")
    r"\bassert\w*\b|"
    # an explicit test-context word that passes / runs green (either order)
    rf"\b(?:{_TEST_CTX})\b[\w\s]{{0,24}}?\b(?:{_PASS})\b|"
    rf"\b(?:{_PASS})\b[\w\s]{{0,24}}?\b(?:{_TEST_CTX})\b|"
    # the word "test"/"suite"/"assertion" bound to a pass/green verb (either
    # order, ≤24 chars apart) — "the test passes", "tests pass", "suite green".
    rf"\b(?:{_TEST_WORD})\b[\w\s]{{0,24}}?\b(?:{_PASS})\b|"
    rf"\b(?:{_PASS})\b[\w\s]{{0,24}}?\b(?:{_TEST_WORD})\b|"
    # test coverage / code coverage (NOT "insurance coverage")
    r"\b(?:test|code|line|branch)\s+coverage\b",
    re.IGNORECASE,
)
# Hardened shape tier is identical to the legacy shape regex (English artifacts).
_HARD_SHAPE_RE = _SHAPE_RE

# ── Arabic cues. The English-keyword regexes classify EVERY Arabic criterion as
# `semantic` (none) — so an apply-gate would reject every Arabic spec, and
# Example/Acme is Arabic-heavy (the main customer). These grade Arabic
# criteria like their English equivalents. HARDENED path only.
#
# Falsifiable (test tier): a status/HTTP code, or a TEST (اختبار/الفحص) that
# passes (يمرّ/ينجح/نجح). "ينجح"/"passes" alone is NOT enough — "الطالب ينجح
# بالامتحان" (the student passes the exam) stays prose, like the English fix.
# NOTE: every quantifier between an anchor and the pass/test word is BOUNDED
# ({0,N}) and the prefix `\w` runs are bounded ({0,16}) to keep matching linear
# (no `\w*` next to the Arabic-letter window class → no O(n²) backtracking).
_AR_TEST_RE = re.compile(
    r"رمز\s*الحالة|كود\s*الحالة|"                 # status code
    r"\b(?:HTTP|http)\s*\d{3}\b|"                  # HTTP 200
    r"(?:كود|رمز)\s*\d{3}|"                        # رمز ٢٠٠ / كود 200 (ASCII digits)
    r"(?:اختبار|الاختبار|الفحص|فحص)\w{0,16}[\s؀-ۿ]{0,30}?"
    r"(?:يمرّ?|يمر|ينجح|نجح|يجتاز|اجتاز|أخضر)|"    # test ... passes/green
    r"(?:يمرّ?|يمر|ينجح|نجح|يجتاز)\w{0,16}[\s؀-ۿ]{0,20}?"
    r"(?:اختبار|الاختبار|الفحص)|"                  # passes ... the test
    r"تأكيد\s*(?:برمجي|اختباري)|assert",           # assertion
    re.UNICODE,
)
# Shape (code_shape tier): names a code artifact — a path/route/endpoint, a
# function/field/column/table/component/module/file/handler.
_AR_SHAPE_RE = re.compile(
    r"مسار|راوت|نقطة\s*النهاية|endpoint|"
    r"دالة|الدالة|وظيفة|ميثود|method|"
    r"حقل|الحقل|عمود|العمود|جدول|الجدول|"
    r"مكوّن|مكون|المكوّن|وحدة|موديول|module|component|"
    r"ملف|الملف|معالج|هجرة|ترحيل|migration|صنف|كلاس|class|/\S+",
    re.UNICODE,
)

_PATH_RE = re.compile(r"/[\w/.\-{}]+")
_IDENT_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]{2,}")
# Words that describe the SHAPE rather than name the artifact — not worth
# grepping for.
_SHAPE_STOP = {
    "the", "a", "an", "exists", "should", "must", "shall", "endpoint", "route",
    "file", "function", "method", "class", "field", "column", "table",
    "component", "module", "migration", "handler", "registered", "added",
    "created", "wired", "persisted", "returns", "return", "api", "new", "and",
    "with", "for", "that", "this", "every", "each",
}


def classify_criterion(text: str, *, hardened: bool = False) -> str:
    """Pick the cheapest tier that can verify a criterion:
    'test' (run it) | 'code_shape' (grep/atlas presence) | 'semantic' (judge).

    DEFAULT (``hardened=False``) is the LEGACY classifier, byte-identical to its
    historical behaviour — the live acceptance gate (feature-acceptance-gate,
    default ON) depends on it, so it must not drift on merge.

    ``hardened=True`` (opt-in; read ONLY by the DARK plan-verifiability gate):
    the falsifiable (`test`) tier requires a concrete, runnable proof — a
    status/HTTP code, an assertion, or a test WITH test-context that passes; bare
    "passes"/"tests"/"coverage"/"ينجح" is education/business prose, NOT a test
    (so an apply-gate never false-admits "the student passes the quiz" /
    "insurance coverage is displayed" / "الطالب ينجح بالامتحان"). It also adds
    Arabic falsifiable + shape cues (English regexes alone read every Arabic
    criterion as `semantic`). The criterion is capped at _MAX_CRITERION_LEN
    before any regex (latency guard)."""
    if not hardened:
        t = text or ""
        if _TEST_RE.search(t):
            return "test"
        if _SHAPE_RE.search(t):
            return "code_shape"
        return "semantic"
    t = (text or "")[:_MAX_CRITERION_LEN]
    if _HARD_TEST_RE.search(t) or _AR_TEST_RE.search(t):
        return "test"
    if _HARD_SHAPE_RE.search(t) or _AR_SHAPE_RE.search(t):
        return "code_shape"
    return "semantic"


def _shape_tokens(text: str) -> list[str]:
    paths = _PATH_RE.findall(text or "")
    idents = [t for t in _IDENT_RE.findall(text or "")
              if t.lower() not in _SHAPE_STOP]
    # de-dupe, keep order, longest-first so the most specific tokens win.
    seen: set[str] = set()
    out: list[str] = []
    for tok in sorted(paths + idents, key=len, reverse=True):
        k = tok.lower()
        if k not in seen:
            seen.add(k)
            out.append(tok)
    return out


def check_code_shape(criterion: str, changed_files, symbols=()) -> bool | None:
    """Deterministic L1 check for a code-shape criterion: does the delivered
    code (changed file paths + touched symbols) actually contain the artifact
    the criterion names?

    Returns True/False for a code-shape criterion, or None when the criterion
    isn't shape-checkable (the caller should escalate to a test or an LLM judge).
    """
    if classify_criterion(criterion) != "code_shape":
        return None
    toks = _shape_tokens(criterion)
    if not toks:
        return None
    hay = " ".join(list(changed_files or []) + list(symbols or [])).lower()
    return any(tok.lower() in hay for tok in toks)


def evaluate_acceptance(criteria, changed_files, symbols=()) -> dict:
    """L1 verdict for a todo's acceptance criteria against the delivered code.

    Conservative on purpose: it only FAILS a code-shape criterion that is
    verifiably absent from the changed files / symbols. test + semantic tiers
    can't be machine-checked here, so they're recorded as `unverifiable` and
    do NOT fail the build (those belong to the L0 test runner / L2 judge).

    Returns {passed, failed[], verified[], unverifiable[]}.
    """
    failed, verified, unverifiable = [], [], []
    for c in (criteria or []):
        c = (c or "").strip()
        if not c:
            continue
        if classify_criterion(c) == "code_shape":
            ok = check_code_shape(c, changed_files, symbols)
            if ok is False:
                failed.append(c)
            elif ok is True:
                verified.append(c)
            else:
                unverifiable.append(c)
        else:
            unverifiable.append(c)
    return {
        "passed": len(failed) == 0,
        "failed": failed,
        "verified": verified,
        "unverifiable": unverifiable,
    }


def _graded_verdict(ok: bool, reason: str, detail: str, score: float,
                    verified_n: int, failed_n: int, unverifiable_n: int,
                    failed_criteria: list) -> dict:
    """The persisted per-todo acceptance verdict — GRADED so finalize can enforce
    by signal TIER instead of one boolean (LLM-as-a-Verifier granularity
    principle; deterministic, $0). `reason` names the tier; `score` =
    verified/(verified+failed) with `unverifiable` excluded (the un-checkable
    never moves the number). The extra keys are additive — old {ok,reason,detail}
    readers are unaffected."""
    return {"ok": ok, "reason": reason, "detail": detail,
            "score": score, "verified_n": verified_n, "failed_n": failed_n,
            "unverifiable_n": unverifiable_n, "failed_criteria": failed_criteria}


def acceptance_shadow(criteria, changed_files, symbols=()) -> dict:
    """Shadow verdict for the per-todo acceptance check (Q1, log-only first).

    Catches the 2026-06-20 Website-bundle failure class deterministically:
    a todo that carries acceptance criteria yet changed ZERO files is a false
    no-op skip — the planner rationalised "no changes needed" for work that was
    actually required. That alone is a hard signal, independent of criterion
    tier. Otherwise fall back to the L1 evaluate (code-shape absence).

    Returns {ok, reason, detail}. Pure — never raises on normal inputs."""
    crits = [c for c in (criteria or []) if (c or "").strip()]
    if not crits:
        return _graded_verdict(True, "no_criteria", "", 1.0, 0, 0, 0, [])
    if not (list(changed_files or []) or list(symbols or [])):
        # Tier-1: criteria present, ZERO files changed — a false no-op skip.
        # Near-zero FP by construction → finalize blocks on this tier first.
        return _graded_verdict(
            False, "no_files_changed",
            f"{len(crits)} acceptance criteria but 0 files changed "
            "(likely a false no-op skip)",
            0.0, 0, len(crits), 0, list(crits))
    v = evaluate_acceptance(crits, changed_files, symbols)
    _vn, _fn, _un = len(v["verified"]), len(v["failed"]), len(v["unverifiable"])
    _score = round(_vn / (_vn + _fn), 3) if (_vn + _fn) else 1.0
    if v["failed"]:
        # Tier-2: code-shape criteria verifiably absent. Higher FP (a rename /
        # paraphrase reads as absent) → finalize blocks only at ≥2 absent OR
        # score < 0.5, never on a single borderline miss.
        return _graded_verdict(
            False, "criteria_absent",
            f"{_fn}/{len(crits)} criteria absent from delivered code: "
            + " | ".join(c[:60] for c in v["failed"][:3]),
            _score, _vn, _fn, _un, list(v["failed"]))
    return _graded_verdict(
        True, "shadow_pass",
        f"{_vn} verified, {_un} unverifiable", _score, _vn, _fn, _un, [])


def _norm(s: str) -> str:
    return " ".join((s or "").lower().split())


def criteria_for_todo(acceptance_criteria, todo_title: str) -> list[str]:
    """Pure. The spec already binds criteria to todos via
    `acceptance_criteria[].covered_by_todo_titles` (spec_generator emits it; a
    validator rejects orphaned criteria). Given a todo's title, return the
    criterion strings bound to it — so the execution gate checks the DESIGN's
    criteria for THIS todo, not the planner's generic acceptance markdown.

    Title match is normalized + containment-tolerant (planner vs spec titles
    can differ slightly)."""
    title = _norm(todo_title)
    if not title:
        return []
    out: list[str] = []
    for ac in (acceptance_criteria or []):
        if not isinstance(ac, dict):
            continue
        crit = (ac.get("criterion") or "").strip()
        if not crit:
            continue
        for t in (ac.get("covered_by_todo_titles") or []):
            nt = _norm(t)
            if nt and (nt == title or nt in title or title in nt):
                out.append(crit)
                break
    return out


def acceptance_gate_enabled() -> bool:
    """Flag for the per-todo acceptance gate in the execution loop. Default OFF
    (matches SQ_PER_TODO_* convention) — flip only after a live pipeline run."""
    return False
