"""v2/repo_test_conventions.py — keep test work when the REPO's own conventions require it
(live pytest #14853 trial, owner decision 2026-12-22).

The tests-only-on-request policy (v2/test_policy, 2026-11-03) strips every test todo
unless the user's words ask for tests. On pytest #14853 that stripped the
testing/typing_checks.py step on every generation — also after the user asked twice
in a plan tweak to put it back — although the maintainers asked for it, the PR template
says "Include new tests or update existing tests when applicable", and the change was a
new public API type. A PR without it is not mergeable there.

Test work is kept (and the builder / commit guard allow test files) when:

* the user asked (test_policy.asked — unchanged), or
* the user asks for it in a plan tweak (revision feedback): an explicit ask, a plain
  mention of tests, or naming a dropped test step / test file ("put back the
  typing_checks step") — never stripped again, or
* the repo has a test suite AND its own conventions require tests: CONTRIBUTING* / PR
  template / contributing docs say so ("add tests", "must include tests", "Include new
  tests or update existing tests"), a typing-check suite exists (testing/typing_checks.py,
  *.test-d.ts …), a test file already covers a touched module, or the change adds /
  changes public API or types.

Still stripped: repos without a test suite, docs/config-only changes, and a user who
said "no tests" (a negation always wins). The decision is stamped on the spec
(analysis.tests_policy, via contracts.persist_ids.analysis_extras) so the builder's
write guard and the commit guard follow the same decision. repo-test-conventions on
(default) | off (SQ_REPO_TEST_CONVENTIONS=off = the previous behaviour). Never raises.
"""
from __future__ import annotations

import contextvars
import os
import re
import time
from pathlib import Path
from typing import Iterable, Optional

from observability.logging import get_logger
from v2 import test_policy as tp

log = get_logger(__name__)

_OFF = {"0", "false", "no", "off", "disabled"}
_FEEDBACK: contextvars.ContextVar = contextvars.ContextVar("sq_spec_revision_feedback", default="")
_CACHE: dict = {}
_CACHE_TTL_S = 600
_MAX_WALK = 25000
_SKIP_DIRS = {".git", "node_modules", ".venv", "venv", "env", "__pycache__", "dist", "build",
              ".tox", ".mypy_cache", ".pytest_cache", "vendor", "bower_components", ".next",
              "target", "bin", "obj", "site-packages"}

_DOC_GLOBS = ("CONTRIBUTING*", ".github/CONTRIBUTING*", "docs/CONTRIBUTING*", "doc/CONTRIBUTING*",
              "PULL_REQUEST_TEMPLATE*", ".github/PULL_REQUEST_TEMPLATE*",
              ".github/pull_request_template*", ".github/PULL_REQUEST_TEMPLATE/*",
              "docs/PULL_REQUEST_TEMPLATE*", "docs/contributing*", "doc/en/contributing*",
              "docs/development*", "DEVELOPMENT*", "HACKING*")
_DOC_RULE = re.compile(
    r"\b(?:add|adding|include|including|write|writing|provide|providing|supply|with|need|needs)\s+"
    r"(?:(?:new|unit|the|relevant|appropriate|corresponding|accompanying|proper|some|a|an|"
    r"regression|or update existing|or update|and update)\s+){0,4}tests?\b|"
    r"\btests?\s+(?:are|is)\s+(?:required|mandatory|expected|needed|a must)\b|"
    r"\bmust\s+(?:include|have|come with|be accompanied by|add|contain)\s+(?:\w+\s+){0,2}tests?\b|"
    r"\b(?:pull requests?|prs?|changes?|patches?|contributions?)\s+without\s+tests\b|"
    r"\b(?:covered|cover(?:ing)?)\s+(?:it\s+|them\s+|this\s+)?(?:by|with)\s+(?:\w+\s+){0,2}tests?\b|"
    r"\[\s?\]\s*(?:\w+\s+){0,3}tests?\b", re.I)
_TYPING_SUITE = re.compile(
    r"(^|/)typing_checks?\.py$|(^|/)test_typ(?:ing|es?)[^/]*\.py$|(^|/)typ(?:ing|e)_tests?/|"
    r"\.test-d\.tsx?$|(^|/)type-tests?/", re.I)
_PUBLIC_API = re.compile(
    r"\bpublic\s+(?:api|class|function|method|type|interface|surface|export)s?\b|__all__|"
    r"\bexport(?:s|ed|ing)?\s+(?:\w+\s+){0,3}(?:as\s+)?(?:part of\s+)?(?:the\s+)?public\b|"
    r"\b(?:expose|exposes|exposed|exposing)\b|\btype (?:hints?|annotations?|signatures?|stubs?)\b|"
    r"\b(?:typing|generics?|overloads?|TypeVar|Protocol)\b|\bnew\s+(?:public\s+)?(?:api|endpoint|"
    r"cli (?:flag|option)|config(?:uration)? option)\b", re.I)
_DOC_ONLY = re.compile(r"\.(?:md|rst|txt|adoc|png|jpe?g|svg|gif|ico|css|scss|lock|ya?ml|toml|ini|cfg|"
                       r"json|xml|html?)$|(^|/)(?:docs?|changelog|changes)/", re.I)
_PATH_RX = re.compile(r"[\w./\\-]+\.[A-Za-z]{1,6}\b")
_WORD_RX = re.compile(r"[A-Za-z_][A-Za-z0-9_]{3,}")


def enabled() -> bool:
    return (os.getenv("SQ_REPO_TEST_CONVENTIONS", "on") or "on").strip().lower() not in _OFF


# ── plan tweak — the user's revision words ──────────────────────────────

def set_feedback(text: str) -> None:
    """generate_spec: the plan-tweak feedback of THIS generation ('' = not a revision).
    Set on every call, so nothing leaks into the next generation."""
    _FEEDBACK.set(str(text or ""))


def feedback() -> str:
    return _FEEDBACK.get()


def _todo_text(t) -> str:
    if not isinstance(t, dict):
        return ""
    d = t.get("data") if isinstance(t.get("data"), dict) else {}
    parts = [t.get("title"), t.get("description"), d.get("title"), d.get("description")]
    for k in ("touches_files_glob", "files", "expected_files"):
        v = t.get(k) or d.get(k)
        if isinstance(v, list):
            parts += [str(x) for x in v]
    return " ".join(str(p) for p in parts if p)


def _todo_type(t) -> str:
    if not isinstance(t, dict):
        return ""
    d = t.get("data") if isinstance(t.get("data"), dict) else {}
    return str(t.get("todo_type") or d.get("todo_type") or "").strip().lower()


def tweak_asks_tests(text: str, todos: Iterable = ()) -> bool:
    """PURE. The user's plan-tweak words ask for test work: an explicit ask, a plain
    mention of tests / a test file, or naming a test step of this spec ("put back the
    typing_checks step"). A negation ("no tests") never counts."""
    t = str(text or "").strip()
    if not t:
        return False
    if tp.explicit_request(t):
        return True
    if tp._NEG.search(t):
        return False
    from v2 import no_tests_guard as ntg  # noqa: PLC0415
    if ntg.mentions_tests(t):
        return True
    if any(tp.is_test_path(p.strip("'\".,;:")) for p in _PATH_RX.findall(t)):
        return True
    said = {w.lower() for w in _WORD_RX.findall(t)}
    for td in todos or []:
        if _todo_type(td) not in ("test_update", "verification"):
            continue
        words = {w.lower() for w in _WORD_RX.findall(_todo_text(td))}
        if any("_" in w or len(w) >= 8 for w in words & said):   # typing_checks, assert_type
            return True
    return False


# ── the repo's own conventions ───────────────────────────────────────────

def _walk(root: Path) -> list:
    out: list = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames
                       if d not in _SKIP_DIRS and (not d.startswith(".") or d == ".github")]
        rel = os.path.relpath(dirpath, root)
        for f in filenames:
            out.append(f if rel == "." else f"{rel}/{f}".replace("\\", "/"))
            if len(out) >= _MAX_WALK:
                return out
    return out


def _doc_rule(root: Path) -> str:
    for pat in _DOC_GLOBS:
        for p in sorted(root.glob(pat))[:6]:
            try:
                if not p.is_file() or p.stat().st_size > 400_000:
                    continue
                m = _DOC_RULE.search(p.read_text(encoding="utf-8", errors="ignore"))
            except OSError as e:
                log.debug("repo_test_conventions_doc_unreadable", file=str(p)[-120:], error=type(e).__name__)
                continue
            if m:
                return f"{p.relative_to(root).as_posix()}: \"{m.group(0).strip()[:80]}\""
    return ""


def _stem(path: str) -> str:
    base = str(path).replace("\\", "/").rsplit("/", 1)[-1]
    base = re.sub(r"\.(?:spec|test|e2e|cy)(?=\.)", "", base)
    base = base.rsplit(".", 1)[0]
    base = re.sub(r"^test_|_test$|_spec$|Tests?$", "", base)
    return base.lower()


def scan_repo(root) -> dict:
    """{has_suite, test_files (count), test_stems, typing_suite, doc_rule}. Cached per
    repo dir for 10 min. Never raises."""
    r = Path(str(root or ""))
    key = str(r.resolve()) if str(root or "") else ""
    hit = _CACHE.get(key)
    if hit and time.time() - hit[0] < _CACHE_TTL_S:
        return hit[1]
    info = {"has_suite": False, "test_files": 0, "test_stems": set(), "typing_suite": "", "doc_rule": ""}
    try:
        if key and r.is_dir():
            files = _walk(r)
            tests = [f for f in files if tp.is_test_path(f) and re.search(r"\.\w{1,5}$", f)]
            info["test_files"] = len(tests)
            info["has_suite"] = len(tests) >= 2
            info["test_stems"] = {_stem(f) for f in tests}
            info["typing_suite"] = next((f for f in files if _TYPING_SUITE.search(f)), "")
            info["doc_rule"] = _doc_rule(r)
    except Exception as e:  # noqa: BLE001 — a scan never breaks spec generation
        log.warning("repo_test_conventions_scan_failed", error=f"{type(e).__name__}: {str(e)[:160]}")
    _CACHE[key] = (time.time(), info)
    return info


def touched_paths(todos: Iterable = (), text: str = "") -> list:
    """The file paths a spec's todos (and the request) name. PURE."""
    found: list = []
    for t in todos or []:
        found += _PATH_RX.findall(_todo_text(t))
    found += _PATH_RX.findall(str(text or ""))
    seen, out = set(), []
    for p in found:
        p = p.strip("'\".,;:").removeprefix("./")
        if p and p not in seen and not p.startswith("http"):
            seen.add(p)
            out.append(p)
    return out


def decide(info: dict, touched: Iterable = (), change_text: str = "") -> dict:
    """PURE. {required, reasons} from one repo scan + the change."""
    if not info.get("has_suite"):
        return {"required": False, "reasons": ["no test suite"]}
    paths = [p for p in touched or [] if p]
    code = [p for p in paths if not tp.is_test_path(p) and not _DOC_ONLY.search(p)]
    public = bool(_PUBLIC_API.search(str(change_text or "")))
    if paths and not code and not public:
        return {"required": False, "reasons": ["docs/config-only change"]}
    reasons = []
    if info.get("doc_rule"):
        reasons.append(f"contributing rule ({info['doc_rule']})")
    if info.get("typing_suite"):
        reasons.append(f"typing-check suite ({info['typing_suite']})")
    stems = info.get("test_stems") or set()
    covered = [p for p in code if len(_stem(p)) > 2 and _stem(p) in stems]
    if covered:
        reasons.append(f"existing tests cover {', '.join(covered[:3])}")
    if public:
        reasons.append("change adds/changes public API or types")
    return {"required": bool(reasons), "reasons": reasons}


def repo_dirs(projects: Optional[list]) -> list:
    """Local clone dirs of the spec's projects (WORKSPACES_PATH/<pid>/<alias>)."""
    root = Path(os.getenv("WORKSPACES_PATH", "./data/workspaces"))
    out = []
    for p in projects or []:
        if not isinstance(p, dict) or not p.get("id"):
            continue
        repos = p.get("repos") or {}
        for alias in (repos.keys() if isinstance(repos, dict) else []):
            d = root / str(p["id"]) / str(alias)
            if d.is_dir():
                out.append(d)
    return out


def for_projects(projects: Optional[list], todos: Iterable = (), user_message: str = "") -> dict:
    """{required, reasons, repo}: the first repo of the spec whose conventions require
    tests for this change. Never raises."""
    try:
        if not enabled():
            return {"required": False, "reasons": ["flag off"]}
        todos = list(todos or [])
        text = " ".join([str(user_message or "")] + [_todo_text(t) for t in todos])
        touched = touched_paths(todos, user_message)
        for d in repo_dirs(projects):
            dec = decide(scan_repo(d), touched, text)
            if dec["required"]:
                return {**dec, "repo": d.name}
        return {"required": False, "reasons": ["no repo convention requires tests"]}
    except Exception as e:  # noqa: BLE001
        log.warning("repo_test_conventions_failed", error=f"{type(e).__name__}: {str(e)[:160]}")
        return {"required": False, "reasons": ["error"]}


def said_no_tests(text: str) -> bool:
    """PURE. The user's words refuse tests ("no tests", «بدون تستات»)."""
    s = str(text or "")
    return bool(s) and bool(tp._NEG.search(s)) and not tp.explicit_request(s)


def keep_tests(parsed: dict, user_message: str, projects: Optional[list] = None) -> bool:
    """spec_generator._strip_unsolicited_test_todos: True = keep the test todos (a plan
    tweak asked, or the repo's conventions require tests). Stamps parsed['tests_policy']
    so the builder and the commit guard follow the same decision. Never raises."""
    try:
        if not isinstance(parsed, dict):
            return False
        todos = parsed.get("todos") if isinstance(parsed.get("todos"), list) else []
        fb = feedback()
        if fb and tweak_asks_tests(fb, todos):
            parsed["tests_policy"] = {"required": True, "source": "plan_tweak", "reasons": [fb[:200]]}
            log.info("spec_gen_tests_kept", source="plan_tweak")
            return True
        if said_no_tests(user_message) or said_no_tests(fb):
            return False
        dec = for_projects(projects, todos, user_message)
        if dec.get("required"):
            parsed["tests_policy"] = {"required": True, "source": "repo_conventions",
                                      "repo": dec.get("repo", ""), "reasons": dec["reasons"][:4]}
            log.info("spec_gen_tests_kept", source="repo_conventions", repo=dec.get("repo", ""),
                     reasons="; ".join(dec["reasons"][:3])[:300])
            return True
    except Exception as e:  # noqa: BLE001
        log.warning("repo_test_conventions_keep_failed", error=f"{type(e).__name__}: {str(e)[:160]}")
    return False


def prompt_hint(projects: Optional[list], user_message: str) -> str:
    """generate_spec: one directive when the repo's conventions require tests (so the model
    plans the test step, not only that we keep it) or a plan tweak asks. '' otherwise."""
    try:
        if tp.asked(user_message or ""):
            return ""
        fb = feedback()
        if fb and tweak_asks_tests(fb):
            return ("TESTS REQUESTED BY THE USER in this plan revision: keep / add the test step "
                    "they asked for — test steps are allowed.")
        if said_no_tests(user_message) or said_no_tests(fb):
            return ""
        dec = for_projects(projects, [], user_message)
        if not dec.get("required"):
            return ""
        return ("REPO TEST CONVENTION: this repository's own conventions require tests with "
                f"changes like this one ({'; '.join(dec['reasons'][:3])[:300]}). Plan the matching "
                "test work (a test_update todo naming the test file — the existing test module or "
                "typing-check file for the touched code). TESTS ARE ALLOWED for this request.")
    except Exception as e:  # noqa: BLE001
        log.warning("repo_test_conventions_hint_failed", error=f"{type(e).__name__}: {str(e)[:160]}")
        return ""


def spec_policy(analysis) -> dict:
    """The decision stamped on a stored spec's analysis ({} when none). PURE."""
    a = analysis if isinstance(analysis, dict) else {}
    pol = a.get("tests_policy")
    return pol if isinstance(pol, dict) else {}


__all__ = ["decide", "enabled", "feedback", "for_projects", "keep_tests", "prompt_hint",
           "repo_dirs", "said_no_tests", "scan_repo", "set_feedback", "spec_policy",
           "touched_paths", "tweak_asks_tests"]
