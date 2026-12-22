"""branding.py — the names squad-core writes into a customer's repository (first live PR, 2026-12-21).

The hosted product's names leaked into a self-hoster's repo: branch `squadcode/…`, commits
`fix(squadcode-ai): …`, check run "SquadCode contracts", status context `squadcode/contract-compliance`.
Everything customer-visible reads these helpers; internal identifiers (logger names, cache keys, KDF labels)
keep their old spelling and are never shown.

  * SQ_BRANCH_PREFIX (default "squad/") — the prefix of every branch Squad pushes; a trailing "/" is added.
  * is_own_branch() — also recognises the legacy "squadcode/" prefix, so branches opened before the rename
    are still Squad's own (webhooks, dup-close, base guards).
  * marker(name) — the hidden HTML comment that keys a Squad PR comment ("<!-- squad:owner-updates -->");
    has_marker() also finds the legacy "<!-- squadcode:… -->" spelling on comments written before the rename.
"""
from __future__ import annotations

import os
import re

LEGACY_BRANCH_PREFIXES = ("squadcode/",)
MARKER_PREFIX = "squad:"
LEGACY_MARKER_PREFIXES = ("squadcode:",)
COMMIT_SCOPE = "squad"
CHECK_RUN_NAME = "squad-core contracts"
STATUS_CONTEXT = "squad-core/contract-compliance"
GIT_AUTHOR_NAME = "Squad"
GIT_AUTHOR_EMAIL = "squad-core@noreply.invalid"   # RFC 2606 reserved: never a real mailbox / GitHub account
_TYPES = ("feat", "fix", "chore", "refactor", "docs", "test", "perf", "style", "ci", "build")
_FIX_RX = re.compile(r"\b(fix(es|ed)?|bug|broken|crash(es)?|repair|regression|error|fail(s|ing|ure)?|wrong)\b", re.I)
_DOCS_RX = re.compile(r"\b(readme|docs?|documentation|documenting|changelog|guide|autoclass|sphinx|api reference|"
                      r"reference docs?)\b", re.I)
_TEST_RX = re.compile(r"\b(unit[- ]?tests?|tests?|spec(s)?|coverage)\b", re.I)
_CI_RX = re.compile(r"\b(ci|workflow|pipeline|github actions)\b", re.I)
_CODE_RX = re.compile(r"\b(script|feature|endpoint|page|function|api|module|class|component|command|cli|screen|"
                      r"service|route|model|[\w-]+\.(?:py|js|ts|tsx|jsx|go|rs|java|cs|rb|php))\b", re.I)
_PREFIX_RX = re.compile(r"^(feat|fix|chore|refactor|docs|test|perf|style|ci|build)(?:\([^)]*\))?!?:\s*", re.I)
_CHORE_RX = re.compile(r"\b(setup|set up|dependenc(?:y|ies)|requirements|manifest|tooling|config(?:uration)?|"
                       r"pytest\.ini|gitignore)\b", re.I)
_REFACTOR_RX = re.compile(r"\b(refactor|rename|restructure|clean ?up|simplify)\b", re.I)
_LEGACY_CONTEXT = re.compile(r"^squadcode(?:[/:]|\s+contracts\b)", re.I)


def commit_type(title: str, explicit: str = "") -> str:
    """The conventional-commit type of one change by its intent: an explicit known type wins; else fix for a bug,
    docs for README / documentation, test for test-only work, ci, refactor; feat for new functionality."""
    e = str(explicit or "").strip().lower()
    if e in _TYPES and e != "feat":       # "feat" is every pipeline's default — the title decides then
        return e
    t = str(title or "")
    m = _PREFIX_RX.match(t)
    if m:                                 # the title already carries a conventional prefix ("docs: …")
        return m.group(1).lower()
    if _FIX_RX.search(t):
        return "fix"
    code = _CODE_RX.search(t)
    if _CHORE_RX.search(t) and code is None:
        return "chore"
    for rx, kind in ((_DOCS_RX, "docs"), (_TEST_RX, "test")):
        m = rx.search(t)
        if m and (code is None or m.start() < code.start()):   # the change's object is the docs / the tests
            return kind
    if _CI_RX.search(t):
        return "ci"
    if _REFACTOR_RX.search(t):
        return "refactor"
    return "feat"


# todo_type → the commit type its intent implies ('' = let the title decide)
_TODO_TYPE_COMMIT = {"test_update": "test", "verification": "test", "test": "test", "docs": "docs",
                     "documentation": "docs", "config": "chore", "setup": "chore", "dependency": "chore",
                     "dependencies": "chore", "refactor": "refactor", "ci": "ci", "bug_fix": "fix", "bugfix": "fix"}


def todo_commit_type(todo) -> str:
    """The explicit commit type for one todo's commits by its INTENT (2026-12-22, pytest #14853 trial: every
    commit of a new public API came out 'fix(squad): …' because the pipeline matched the substring 'fix' in
    'FixtureFunctionDefinition'). todo_type decides (test_update → test, docs → docs, setup / config → chore …),
    then a bug todo → fix; '' = commit_type() reads the title (feat for new capability / public API)."""
    t = todo if isinstance(todo, dict) else {}
    d = t.get("data") if isinstance(t.get("data"), dict) else {}
    tt = str(t.get("todo_type") or d.get("todo_type") or "").strip().lower()
    if tt in _TODO_TYPE_COMMIT:
        return _TODO_TYPE_COMMIT[tt]
    if str(t.get("kind") or d.get("kind") or "").strip().lower() == "bug":
        return "fix"
    if tt in ("", "code_change"):        # pytest #14853 run 2: the typing-checks and docs todos were code_change
        return _type_by_files(t, d)
    return ""


_EXT = r"(?:py|pyi|ts|tsx|js|jsx|mjs|cjs|vue|cs|go|java|kt|rb|php|rs|rst|md|mdx|txt|adoc|json|ya?ml|toml|cfg|ini|html|css|scss)"
_PATH_RX = re.compile(r"(?<![\w/.-])((?:[\w.-]+/)*[\w-]+(?:\.[\w-]+)*\." + _EXT + r")(?![\w/])", re.I)
_TEST_PATH = re.compile(r"(?:^|/)(?:tests?|testing|__tests__|spec)/|(?:^|/)test_[^/]*$|_test\.[a-z]+$|"
                        r"\.(?:test|spec)\.[a-z]+$|(?:^|/)conftest\.py$|typing_checks?\.pyi?$", re.I)
_DOCS_PATH = re.compile(r"(?:^|/)(?:docs?|changelog|changes)/|\.(?:rst|md|mdx|txt|adoc)$|(?:^|/)(?:README|CHANGELOG|"
                        r"CHANGES|AUTHORS|CONTRIBUTING)[^/]*$", re.I)


def _type_by_files(t: dict, d: dict) -> str:
    """PURE. test / docs when EVERY file the todo names (touches_files_glob / files, else the paths written in
    its description) is a test / documentation file; '' = mixed, code, or nothing named."""
    paths: list = []
    for src in (t, d):
        for k in ("touches_files_glob", "files", "target_files", "file_paths", "edit_files"):
            v = src.get(k)
            paths += [str(x) for x in v] if isinstance(v, list) else ([v] if isinstance(v, str) and v else [])
    if not paths:
        text = " ".join(str(src.get(k) or "") for src in (t, d) for k in ("description", "original_text", "title"))
        paths = [m.group(1) for m in _PATH_RX.finditer(text)]
    paths = [p.strip().strip("/") for p in paths if p.strip().strip("/")]
    if not paths:
        return ""
    if all(_TEST_PATH.search(p) for p in paths):
        return "test"
    if all(_DOCS_PATH.search(p) or re.search(r"(?:^|/)docs?/.*\.py$", p) for p in paths):
        return "docs"
    return ""


def commit_subject(title: str, explicit_type: str = "") -> str:
    """'<type>(squad): <title>' — neutral scope, type by intent (a conventional prefix in the title is used, not
    repeated)."""
    t = str(title or "").strip()
    kind = commit_type(t, explicit_type)
    t = _PREFIX_RX.sub("", t, count=1).strip() or "update"
    return f"{kind}({COMMIT_SCOPE}): {t}"


def git_identity() -> list:
    """git -c args for a commit Squad makes: author / committer "Squad" <squad-core@noreply.invalid>."""
    return ["-c", f"user.name={GIT_AUTHOR_NAME}", "-c", f"user.email={GIT_AUTHOR_EMAIL}"]


def admin_url() -> str:
    """The Admin UI base URL for links / redirects shown to people: SQ_PROJECTS_PORTAL_URL, else the local Admin UI
    (http://127.0.0.1:ADMIN_PORT, default 3002 — docker-compose.yml). Never the hosted product's domain."""
    u = (os.getenv("SQ_PROJECTS_PORTAL_URL") or "").strip().rstrip("/")
    return u or f"http://127.0.0.1:{(os.getenv('ADMIN_PORT') or '3002').strip() or '3002'}"


def branch_prefix() -> str:
    """The branch prefix (SQ_BRANCH_PREFIX, default 'squad/'), always ending in '/'."""
    p = (os.getenv("SQ_BRANCH_PREFIX") or "squad/").strip().strip("/")
    p = re.sub(r"[^A-Za-z0-9._/-]", "-", p) or "squad"
    return p + "/"


def branch(rest: str) -> str:
    """branch_prefix() + rest."""
    return branch_prefix() + str(rest or "").lstrip("/")


def own_branch_prefixes() -> tuple:
    return (branch_prefix(), *[p for p in LEGACY_BRANCH_PREFIXES if p != branch_prefix()])


def is_own_branch(name: str) -> bool:
    """A branch Squad pushed (the current prefix or a legacy one)."""
    return str(name or "").startswith(own_branch_prefixes())


def strip_own_prefix(name: str) -> str:
    n = str(name or "")
    for p in own_branch_prefixes():
        if n.startswith(p):
            return n[len(p):]
    return n


def marker(name: str) -> str:
    """The hidden HTML comment keying one Squad PR comment: '<!-- squad:<name> -->'."""
    return f"<!-- {MARKER_PREFIX}{str(name or '').strip()} -->"


def marker_variants(mark: str) -> tuple:
    """mark and its legacy spellings ('<!-- squadcode:<name> -->') — for READING existing comments only."""
    m = str(mark or "")
    head = "<!-- " + MARKER_PREFIX
    if not m.startswith(head):
        return (m,)
    return (m, *["<!-- " + p + m[len(head):] for p in LEGACY_MARKER_PREFIXES])


def has_marker(body: str, mark: str) -> bool:
    """body carries mark (current or legacy spelling)."""
    b = str(body or "")
    return any(v and v in b for v in marker_variants(mark))


def is_own_context(name: str) -> bool:
    """A check run / commit status Squad posted itself (never CI evidence)."""
    n = str(name or "").strip()
    low = n.lower()
    return (low.startswith(CHECK_RUN_NAME) or low.startswith(STATUS_CONTEXT.split("/")[0] + "/")
            or bool(_LEGACY_CONTEXT.match(n)))


__all__ = ["admin_url", "CHECK_RUN_NAME", "COMMIT_SCOPE", "GIT_AUTHOR_EMAIL", "GIT_AUTHOR_NAME", "commit_subject", "commit_type", "todo_commit_type", "LEGACY_BRANCH_PREFIXES", "STATUS_CONTEXT",
           "LEGACY_MARKER_PREFIXES", "MARKER_PREFIX", "git_identity", "has_marker", "marker", "marker_variants",
           "branch", "branch_prefix", "is_own_branch", "is_own_context", "own_branch_prefixes", "strip_own_prefix"]
