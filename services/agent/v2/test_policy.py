"""v2/test_policy.py — Squad never writes tests unless the user EXPLICITLY asks (2026-11-03).

Owner order (Alex, 06:55): the funnels project got 5 test-only steps nobody asked
for (acmeAI#23, v1#65, v1#68, v1#73, acmeapp#61) — planned from Squad's
own acceptance «measure» lines. From now on, for ALL tenants and every path
(project planner / splitter / re-plan / repair, step briefs, the builder for
project steps AND normal requests, PR fix-ups): no test steps, no test files, no
acceptance-as-test work — UNLESS the user's OWN words ask for tests («اكتب
tests/اختبارات», "add tests", "with unit tests"). Squad-written briefs, risks,
acceptance checks never count. Existing tests may still be RUN by CI.

tests-only-on-request on (default) | off (= the previous behavior).
Pure helpers + one read-only spec lookup; never raises from the hooks.
"""
from __future__ import annotations

import re
from typing import Optional

from observability.logging import get_logger

log = get_logger(__name__)

_OFF = ("off", "false", "0", "no", "disabled")
# machine marks a project step's brief carries (the brief is Squad's text — the
# owner's request is decided from HIS words and stamped here)
MARK_OFF = "[squad:tests-not-requested]"
MARK_ON = "[squad:tests-requested]"
# 2026-11-03 (Alex 08:30 «ال pr 6 شيلهم»): the decision-maker explicitly asked to REMOVE
# tests Squad added — a removal step may delete test files / undo test edits, but never
# add a new test file. Only Squad's owner-request path (initiatives/owner_request) sets it.
MARK_REMOVE = "[squad:tests-removal-requested]"
VIOLATION = "tests_not_requested"


# ── did the USER explicitly ask for tests? (his own words only) ──────────

_TEST_EN = r"(?:tests?|test cases?|test coverage|test suites?|unit[- ]tests?)"
_QUAL_EN = (r"(?:some|the|a|an|more|proper|full|new|basic|good|real|automated|automatic|unit|"
            r"integration|e2e|end[- ]to[- ]end|regression|component|api|snapshot|ui|backend|"
            r"frontend|jest|pytest|xunit|nunit|vitest|playwright|cypress)")
_EN_VERB = re.compile(
    r"\b(?:add|adding|write|writing|wrote|create|creating|include|including|implement|need|"
    r"want|with|plus|cover(?:ed|ing)?(?: (?:it|this|that|them|everything))? with)\s+"
    r"(?:" + _QUAL_EN + r"\s+){0,3}" + _TEST_EN + r"\b", re.I)
_EN_NOUN = re.compile(r"\b(?:unit|integration|e2e|end[- ]to[- ]end|regression|automated|snapshot)"
                      r"[ -]tests?\b(?!\s+(?:still\s+)?(?:pass|passing|are green|stay green))", re.I)
_EN_FOR = re.compile(r"\btests for (?:it|this|that|them|the\b|each|every|all)", re.I)
# Arabic: «تستات / tests» are unambiguous; «اختبار(ات)» can mean an EXAM / quiz in an
# academy product → only with a writing verb, a code qualifier, or «unit»
_AR_WORD = r"(?:ال)?(?:تستات|تيستات|تست|تيست|tests?|unit tests?)"
_AR_AMBIG = r"(?:ال)?(?:اختبارات|اختبار)"
_AR_CODE_Q = (r"(?:وحدة|الوحدة|unit|آلية|الية|تلقائية|أوتوماتيكية|اوتوماتيكية|برمجية|للكود|تكامل|e2e|"
              r"شامل|شاملة)")
_AR_STUDENT = r"(?!\s+(?:لل?طلاب|للطالب|الطلاب|امتحان|كويز|quiz|للدورة|للكورس|نهائي))"
_AR_VERB = (r"(?:اكتب\S*|كتابة|ضيف\S*|أضف|اضف|إضافة|اضافة|زيد\S*|زود\S*|حط\S*|اعمل\S*|سوي\S*|"
            r"بدي|بدنا|أريد|اريد|نريد|مع)")
_AR_1 = re.compile(_AR_VERB + r"\s+(?:\S+\s+){0,2}?" + _AR_WORD + r"(?!\w)", re.I)
_AR_2 = re.compile(r"(?:اكتب\S*|كتابة)\s+(?:\S+\s+){0,1}?" + _AR_AMBIG + r"(?!\w)"
                   r"(?!\s+(?:لل?طلاب|للطالب|امتحان|كويز|quiz|للدورة|للكورس))", re.I)
_AR_3 = re.compile(_AR_AMBIG + r"\s+" + _AR_CODE_Q + r"(?!\w)" + _AR_STUDENT, re.I)
_NEG = re.compile(
    r"\b(?:no|without|don'?t|do not|never|skip|zero|not)\s+(?:\w+\s+){0,3}?(?:tests?|testing)\b|"
    r"(?:بدون|بلا|بلاش|ولا)\s+(?:\S+\s+){0,1}?(?:" + _AR_WORD + "|" + _AR_AMBIG + r")|"
    r"(?:^|\s)(?:لا|ما|مش)\s+(?:\S+\s+){0,2}?(?:" + _AR_WORD + "|" + _AR_AMBIG + r")", re.I)


# "Extend testing/typing_checks.py with …" / "update tests/test_api.py": the user names
# a test FILE to change — as explicit as "add tests" (live pytest #14853 run, 2026-12-22:
# the step was stripped three times, also after the user asked twice to put it back)
_EN_EDIT_PATH = re.compile(
    r"\b(?:extend|extending|update|updating|edit|editing|modify|modifying|change|changing|"
    r"add\s+to|adding\s+to|put\s+back)\s+(?:the\s+|a\s+)?[`'\"]?([\w./\\-]+\.\w+)", re.I)


def _names_test_file(t: str) -> bool:
    return any(is_test_path(m.group(1).strip("`'\".,;:")) for m in _EN_EDIT_PATH.finditer(t))


def explicit_request(text: str) -> bool:
    """PURE. True iff the USER's text explicitly and directly asks to write/add tests
    (or to change a test file it names). Negated mentions («بدون tests», "no tests")
    never count."""
    raw = str(text or "")
    if MARK_OFF in raw:
        return False
    t = _NEG.sub(" ", raw)
    return bool(_EN_VERB.search(t) or _EN_NOUN.search(t) or _EN_FOR.search(t)
                or _AR_1.search(t) or _AR_2.search(t) or _AR_3.search(t)
                or _names_test_file(t))


def any_request(texts) -> bool:
    return any(explicit_request(x) for x in texts or [] if x)


def removal_only(text: str) -> bool:
    """PURE. The brief is an owner-requested test REMOVAL (delete / undo, never add)."""
    return MARK_REMOVE in str(text or "")


def marked(text: str) -> Optional[bool]:
    """PURE. The decision stamped on a project brief: True / False / None (no mark).
    A removal brief counts as True (its test-file todos are kept; write_block still
    refuses a NEW test file)."""
    s = str(text or "")
    if MARK_REMOVE in s or MARK_ON in s:
        return True
    if MARK_OFF in s:
        return False
    return None


def asked(message: str) -> bool:
    """The single gate for the normal-request spec generator / builder: the mark of a
    project brief wins; else the user's message itself."""
    m = marked(message)
    return m if m is not None else explicit_request(message)


# ── what is test work ────────────────────────────────────────────────────

_TEST_PATH = re.compile(
    r"(^|/)(tests?|__tests__|__mocks__|e2e|cypress|playwright|testing|test-?utils)/|"
    r"\.(spec|test|e2e-spec|e2e|cy)\.[cm]?[jt]sx?$|"
    r"(^|/)test_[^/]*\.py$|_test\.(py|go|rb|exs?)$|_spec\.rb$|(^|/)conftest\.py$|"
    r"(^|/)spec/.*_spec\.rb$|"
    r"(^|/)(jest|vitest|karma|playwright|cypress|protractor)\.conf(ig)?\.[cm]?[jt]s$|"
    r"(^|/)(pytest\.ini|\.mocharc[.\w]*|test\.ts)$")
_TEST_PATH_CS = re.compile(r"(^|/)[^/]*[a-z0-9_]Tests?\.(cs|java|kt|swift|scala|php|vb|fs)$|"
                           r"(^|/)Tests?\.(cs|java|kt|swift)$|\.Tests?(\.|/)|"
                           r"(^|/)[^/]*[A-Za-z0-9_]Tests?/|(^|/)Tests?/")


def is_test_path(path: str) -> bool:
    """PURE. A test file / test-setup file (*.spec.ts, *Tests*, test_*.py, __tests__ …)."""
    p = str(path or "").replace("\\", "/").strip()
    if not p:
        return False
    return bool(_TEST_PATH.search(p.lower()) or _TEST_PATH_CS.search(p))


_STEP_TEST_RX = re.compile(
    r"\b(?:tests?|testing|test (?:suite|cases?|coverage|setup|project|script))\b|"
    r"\bacceptance checks?\b|تستات|اختبارات (?:آلية|الية|تلقائية|وحدة|تكامل)", re.I)
# «test» that is NOT test code: A/B tests, Stripe test mode, 20 test payments, a test server …
_NOT_TEST_CODE = re.compile(
    r"\b(?:a/?b|split|ab|load|usability|user|manual(?:ly)?)[ -]tests?(?:ing)?\b|"
    r"\btest[ -](?:mode|payments?|environment|env|data|accounts?|cards?|keys?|servers?|users?|"
    r"orders?|purchases?|tenants?|academ\w*|funnels?)\b|\bproduction-data copy\b", re.I)
_AR_TEST_TITLE = re.compile(r"^\s*(?:أضف\s+|اكتب\s+|إضافة\s+|اضافة\s+)?(?:ال)?(?:اختبارات|تستات)"
                            r"(?!\s+(?:ال)?(?:طلاب|للطلاب|الطالب|الدورة|الكورس|نهائية))")
_HUMAN_RUN = re.compile(r"\brunbook\b|rollback script|for the team to (?:run|execute)|the team "
                        r"(?:runs|executes)|on the real environment", re.I)
_SENT_SPLIT = re.compile(r"(?<=[.!?؟])\s+|\n+")
_WORK_VERB = re.compile(
    r"\b(add|adds|write|writes|create|creates|extend|cover|covering|include|implement|produce|"
    r"assert|simulate|mock)\b|\btests? (?:that|for|which|showing|use|must|should)\b|"
    r"backs the acceptance|أضف|اكتب|إضافة|اضافة|تولّد|تتحقق", re.I)
# «…, and add tests» / «… with unit tests»: the work part of the sentence stays
_WITH_TAIL = re.compile(r"[,;،]?\s*(?:and|plus|with)\s+(?:add|write|include|cover)?\s*"
                        r"(?:" + _QUAL_EN + r"\s+){0,3}(?:tests?|test coverage)\b[^.!?؟]*", re.I)


def test_sentence(s: str) -> bool:
    """PURE. A brief sentence that asks for test work (write/add/cover tests, a test script,
    acceptance checks as tests). Existing tests that are RUN / must still pass, and the
    customer's manual testing, do not count."""
    s = _NOT_TEST_CODE.sub(" ", str(s or ""))
    if not _STEP_TEST_RX.search(s):
        return False
    if re.search(r"الاختبار اليدوي|اختبار يدوي|لاختبار الترحيل", s) or _HUMAN_RUN.search(s):
        return False   # the customer's manual testing / a run the team does (env_run artifacts)
    if re.search(r"\b(existing|current)\b[^.]{0,60}\btests?\b[^.]{0,60}\b(pass|run|green|keep)",
                 s, re.I) and not re.search(r"\b(add|write|create|extend|cover)\b", s, re.I):
        return False
    return bool(_WORK_VERB.search(s))


def is_test_only_step(title: str, brief: str, files=None) -> bool:
    """PURE. The step's deliverable IS tests: its title asks for tests / acceptance checks,
    or its brief's first sentence does and every planned file is a test file."""
    title, brief = _NOT_TEST_CODE.sub(" ", str(title or "")), str(brief or "")
    first = next((x for x in _SENT_SPLIT.split(brief.strip()) if x.strip()), "")
    if (_STEP_TEST_RX.search(title) and not re.search(r"\b(and|then)\b.*\b(endpoint|page|ui|"
                                                       r"component|migration|service|"
                                                       r"controller)s?\b", title, re.I)
            and not re.search(r"manual|يدوي|runbook|kit\b", title, re.I)):
        return True
    if _AR_TEST_TITLE.search(title) and test_sentence(first):
        return True
    paths = [str((f.get("path") if isinstance(f, dict) else f) or "").strip() for f in files or []]
    real = [p.split()[0] for p in paths if p and re.search(r"\.\w{1,6}$", p.split()[0])]
    return bool(first and test_sentence(first) and real and all(is_test_path(p) for p in real))


def strip_tests(brief: str) -> tuple:
    """PURE. (brief without the test-work sentences, [removed]). A sentence that is both
    work and tests («… and add tests») keeps its work part."""
    out, removed = [], []
    for para in str(brief or "").split("\n"):
        kept = []
        for s in re.split(r"(?<=[.!?؟])\s+", para):
            tail = _WITH_TAIL.search(s) if s.strip() else None
            if tail and not _STEP_TEST_RX.search(s[:tail.start()]) and tail.start() > 10:
                removed.append(tail.group(0).strip(" ,;،"))
                kept.append((s[:tail.start()] + s[tail.end():]).rstrip())
            elif s.strip() and test_sentence(s):
                removed.append(s.strip())
            else:
                kept.append(s)
        out.append(" ".join(kept).rstrip())
    return re.sub(r"\n{3,}", "\n\n", "\n".join(out)).strip(), removed


# ── prompt rules ─────────────────────────────────────────────────────────

RULE = ("TESTS ONLY ON REQUEST: never plan a step / todo whose deliverable is tests, never "
        "write 'add tests' / 'cover with tests' into a brief, never turn acceptance checks or "
        "measures into test work, and never add or change test files or test setup (*.spec.ts, "
        "*Tests*, test_*.py, __tests__, jest/vitest/karma config) — unless the prompt says "
        "TESTS REQUESTED BY THE USER. Acceptance checks are met by the work itself and checked "
        "by the team; existing tests are only RUN by CI.")
BUILDER_RULE = ("TESTS: the user did NOT ask for tests — do not create, add or change any test "
                "file or test setup; existing tests are only run by CI. " + MARK_OFF)
BUILDER_RULE_ON = "TESTS REQUESTED BY THE USER: tests may be added for this change. " + MARK_ON
BUILDER_RULE_REMOVE = ("TESTS REMOVAL REQUESTED BY THE DECISION-MAKER: delete the listed test files "
                       "and undo the listed edits to test files / test setup; never create a new "
                       "test file or add a test; never touch production (non-test) code. "
                       + MARK_REMOVE)


def planner_system(system: str) -> str:
    """The planner / splitter / re-plan system prompt with the rule (flag on)."""
    if not system or RULE in system:
        return system
    return f"{system} {RULE}"


def prompt_line(requested: bool) -> str:
    return ("TESTS REQUESTED BY THE USER (his own words): test steps are allowed."
            if requested else "TESTS: NOT requested by the user — no test steps, no test files.")


def write_block(path: str, bctx: Optional[dict], exists: bool = False) -> str:
    """The builder's write_file guard: a refusal text, '' = allowed."""
    if not isinstance(bctx, dict):
        return ""
    if bctx.get("tests_remove_only"):
        # owner-requested removal: editing / emptying an EXISTING test file is allowed,
        # creating a new one is not
        if not is_test_path(path) or exists:
            return ""
        log.info("test_policy_new_test_blocked_in_removal", path=str(path)[:200])
        return (f"⛔ BLOCKED: this step only REMOVES tests the decision-maker asked to remove — "
                f"do not create a new test file ({path}).")
    if bctx.get("tests_ok", True):
        return ""
    if not is_test_path(path):
        return ""
    log.info("test_policy_write_blocked", path=str(path)[:200])
    return (f"⛔ BLOCKED: the user did not ask for tests — do not create or change test files "
            f"or test setup ({path}). Make the change in the production code only; existing "
            "tests are run by CI.")


# ── run-time decision for one build (spec → project owner words / user message) ──

def spec_allows_tests(analysis) -> bool:
    """PURE. The stored spec says tests are part of it (2026-12-22, v2/repo_test_conventions):
    the repo's own conventions require them, or the user asked in a plan tweak (the
    revision feedback is the user's own words). A refusal in the feedback wins."""
    a = analysis if isinstance(analysis, dict) else {}
    pol = a.get("tests_policy") if isinstance(a.get("tests_policy"), dict) else {}
    fb = str(a.get("revision_feedback") or "")
    if fb and _NEG.search(fb) and not explicit_request(fb):
        return False
    return bool(pol.get("required")) or explicit_request(fb)


def removal_for_spec(spec_id: str, task: str = "") -> bool:
    """Builder: is this run an owner-requested test REMOVAL? The task's own mark, else the
    spec's stored request (a todo-level task may not carry the project brief). Never raises."""
    if removal_only(task):
        return True
    try:
        if spec_id:
            import db  # noqa: PLC0415
            row = db.fetch_one("SELECT user_message FROM specs WHERE id = %s", (spec_id,)) or {}
            return removal_only(str(row.get("user_message") or ""))
    except Exception as e:  # noqa: BLE001 — a read never breaks a build
        log.warning("test_policy_removal_lookup_failed", spec_id=str(spec_id)[:40],
                    error=str(e)[:200])
    return False


def requested_for_spec(spec_id: str, task: str = "") -> bool:
    """Builder: may this run write tests? Never raises; unknown → the task's own mark,
    else not requested (the policy default)."""
    m = marked(task)
    if m is not None:
        return m
    try:
        if spec_id:
            import db  # noqa: PLC0415
            row = db.fetch_one("SELECT tenant_id, user_message, initiative_id, analysis FROM specs "
                               "WHERE id = %s", (spec_id,)) or {}
            msg = str(row.get("user_message") or "")
            m = marked(msg)
            if m is not None:
                return m
            if spec_allows_tests(row.get("analysis")):
                return True
            iid = row.get("initiative_id") or ""
            if iid:
                from initiatives import test_guard  # noqa: PLC0415
                return test_guard.requested(str(row.get("tenant_id") or ""), str(iid))
            return explicit_request(msg)
    except Exception as e:  # noqa: BLE001 — a read never breaks a build
        log.warning("test_policy_spec_lookup_failed", spec_id=str(spec_id)[:40],
                    error=str(e)[:200])
    return False
