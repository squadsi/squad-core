"""agent/ci/ci_presence.py — does the repo's CI actually run on THIS pull request's
base branch? (Squad fix #8a, 2026-11-16, Acme funnel forensics.)

Acme's workflows trigger on `pull_request: branches: [main, master, develop]`
while Squad's PRs target `newversion` (acmev1) / `review` (acmeapp): CI
NEVER runs on Squad's PRs. Before this module:
  * selftest.has_ci() saw a `pull_request` trigger and said "the repo has CI —
    tests are CI's job", so Squad's own test run was skipped (build verdict
    'green_build' = waits for a CI that never comes);
  * every card said "the build check is off and the repo has no CI" — false
    (the repo has CI, it just doesn't run on that branch).

Now (, default on; "off" = legacy any-trigger check):
  * presence(...) evaluates every GitHub Actions workflow's `on:` triggers
    against the PR's base branch (branches / branches-ignore globs, `!` negation,
    push triggers against the head branch);
  * selftest uses it, so a repo whose CI does not run on the base gets Squad's own
    build + test run instead (when the build check runs at all — the per-tenant
    build-check toggle is the owner's decision and is never changed here);
  * the success gate stores the presence per PR and every unverified sentence
    names the branch in plain words: "this repository has no automatic checks
    on branch `newversion` (its CI only runs for main, master, develop)".

PURE except fetch_for_pr (GitHub contents API, cached) and presence_of_dir (reads
the checkout). Never raises.
"""
from __future__ import annotations

import base64
import glob
import os
import re
import time
from typing import Any, Callable, Optional

from observability.logging import get_logger

_log = get_logger("squadcode.ci_presence")

RUNS, NOT_ON_BASE, NONE, OTHER = "runs", "not_on_base", "none", "other_ci"
_PR_EVENTS = ("pull_request", "pull_request_target")
_OTHER_CI = (".gitlab-ci.yml", "azure-pipelines.yml", "bitbucket-pipelines.yml",
             ".circleci/config.yml", "Jenkinsfile", ".travis.yml", "appveyor.yml")
_CACHE: dict = {}
_CACHE_TTL_S = 3600
_OFF = ("off", "0", "false", "no")


def enabled() -> bool:
    try:
        return True
    except Exception as e:  # noqa: BLE001 — flag store unreadable → env / default on
        _log.debug("ci_presence.flag_read_failed", error=type(e).__name__)
        return True


# ── PURE: GitHub filter globs ────────────────────────────────────────────
def _glob_re(pat: str) -> re.Pattern:
    out, i = "", 0
    while i < len(pat):
        ch = pat[i]
        if pat.startswith("**", i):
            out += ".*"
            i += 2
            continue
        if ch == "*":
            out += "[^/]*"
        elif ch == "?":
            out += "."
        elif ch == "[" and pat.find("]", i) > i:
            j = pat.find("]", i)
            out += pat[i:j + 1]
            i = j
        else:
            out += re.escape(ch)
        i += 1
    return re.compile("^" + out + "$")


def branch_match(patterns: Any, branch: str) -> bool:
    """PURE. GitHub `branches:` semantics: the last matching pattern wins, `!` negates."""
    pats = [patterns] if isinstance(patterns, str) else list(patterns or [])
    hit = False
    for p in pats:
        p = str(p or "").strip()
        if not p:
            continue
        neg = p.startswith("!")
        if _glob_re(p[1:] if neg else p).match(branch or ""):
            hit = not neg
    return hit


# ── PURE: workflow triggers ──────────────────────────────────────────────
def triggers(text: str) -> Optional[dict]:
    """PURE. event → config dict ({} = no filter) of one workflow; None = unparsable."""
    try:
        import yaml  # noqa: PLC0415
        doc = yaml.safe_load(text or "")
    except Exception as e:  # noqa: BLE001 — a broken workflow file
        _log.debug("ci_presence.yaml_unparsable", error=type(e).__name__)
        return None
    if not isinstance(doc, dict):
        return None
    on = doc.get("on", doc.get(True))      # YAML 1.1 reads the bare key `on` as True
    if isinstance(on, str):
        return {on: {}}
    if isinstance(on, list):
        return {str(e): {} for e in on}
    if isinstance(on, dict):
        return {str(k): (v if isinstance(v, dict) else {}) for k, v in on.items()}
    return None


def _filter_ok(cfg: dict, key: str, branch: str) -> bool:
    if key in cfg:
        return branch_match(cfg.get(key), branch)
    if key + "-ignore" in cfg:
        return not branch_match(cfg.get(key + "-ignore"), branch)
    return True


def runs_for_pr(text: str, base: str, head: str = "") -> Optional[bool]:
    """PURE. Does this workflow run on a PR into `base` (from `head`)? None = unparsable."""
    trg = triggers(text)
    if trg is None:
        return None
    for ev in _PR_EVENTS:
        if ev in trg and _filter_ok(trg[ev], "branches", base):
            return True
    if "push" in trg:
        cfg = trg["push"]
        if not any(k in cfg for k in ("branches", "branches-ignore", "tags", "tags-ignore")):
            return True                                  # an unfiltered push runs on the PR head
        if head and ("branches" in cfg or "branches-ignore" in cfg) and _filter_ok(cfg, "branches", head):
            return True
    return False


def pr_branches(text: str) -> list:
    """PURE. The base branches a workflow's PR trigger names (['*'] = any)."""
    trg = triggers(text) or {}
    out: list = []
    for ev in _PR_EVENTS:
        if ev not in trg:
            continue
        b = trg[ev].get("branches")
        vals = [b] if isinstance(b, str) else list(b or ["*"])
        out += [str(x) for x in vals if not str(x).startswith("!")]
    return out


def presence_from_texts(files: dict, base: str, *, head: str = "", other_ci: bool = False) -> dict:
    """PURE. files: workflow name → text. → {state, base, branches, workflows}."""
    runs, branches, n = False, [], 0
    for _name, txt in sorted((files or {}).items()):
        if not str(txt or "").strip():
            continue
        n += 1
        r = runs_for_pr(str(txt), base, head)
        if r is None:   # unparsable: the legacy reading (any PR trigger = runs)
            r = bool(re.search(r"\bpull_request(?:_target)?\b", str(txt)))
        runs = runs or r
        for b in pr_branches(str(txt)):
            if b not in branches:
                branches.append(b)
    if runs:
        state = RUNS
    elif other_ci:
        state = OTHER
    elif n:
        state = NOT_ON_BASE
    else:
        state = NONE
    return {"state": state, "base": base or "", "branches": branches[:8], "workflows": n}


def presence_of_dir(cwd: str, base: str, head: str = "") -> dict:
    """The checkout's own workflow files against `base`. Never raises."""
    files: dict = {}
    for p in glob.glob(os.path.join(cwd or ".", ".github", "workflows", "*.y*ml")):
        try:
            with open(p, encoding="utf-8", errors="replace") as f:
                files[os.path.basename(p)] = f.read()
        except OSError as e:
            _log.debug("ci_presence.workflow_read_failed", error=type(e).__name__)
    other = any(os.path.exists(os.path.join(cwd or ".", f)) for f in _OTHER_CI)
    return presence_from_texts(files, base, head=head, other_ci=other)


def fetch_for_pr(repo: str, base: str, hdr: dict, http_get: Callable, *, head: str = "") -> dict:
    """The workflows on the PR's BASE branch (GitHub contents API; ≤8 files, cached 1 h
    per repo@base). {} on any failure (the gate then keeps the legacy wording)."""
    if not (repo and base) or not enabled():
        return {}
    key = (repo, base)
    hit = _CACHE.get(key)
    if hit and time.time() - hit[0] < _CACHE_TTL_S:
        return dict(hit[1])
    try:
        listing = http_get(f"https://api.github.com/repos/{repo}/contents/.github/workflows?ref={base}", hdr)
        files: dict = {}
        for it in [x for x in (listing if isinstance(listing, list) else []) if isinstance(x, dict)][:8]:
            if not re.search(r"\.ya?ml$", str(it.get("name") or "")):
                continue
            body = http_get(str(it.get("url") or ""), hdr) or {}
            raw = str(body.get("content") or "") if isinstance(body, dict) else ""
            files[str(it.get("name"))] = base64.b64decode(raw).decode("utf-8", "replace") if raw else ""
        p = presence_from_texts(files, base, head=head)
        _CACHE[key] = (time.time(), p)
        _log.info("ci_presence.fetched", repo=repo, base=base, state=p["state"], workflows=p["workflows"])
        return dict(p)
    except Exception as e:  # noqa: BLE001
        _log.warning("ci_presence.fetch_failed", repo=repo, error=type(e).__name__)
        return {}


def not_on_base(p: Any) -> bool:
    """PURE. The repo HAS GitHub Actions CI and none of it runs on this PR's base."""
    return isinstance(p, dict) and p.get("state") == NOT_ON_BASE and bool(p.get("base"))


# ── PURE: plain words ────────────────────────────────────────────────────
def no_checks_en(p: Any) -> str:
    """'this repository has no automatic checks on branch `newversion` (its CI only runs
    for main, master, develop)' | legacy 'the repository has no CI'."""
    if not_on_base(p):
        br = ", ".join(str(b) for b in (p.get("branches") or []) if b != "*")
        tail = f" (its CI only runs for {br})" if br else ""
        return f"this repository has no automatic checks on branch `{p['base']}`{tail}"
    return "the repository has no CI"


def no_checks_ar(p: Any) -> str:
    if not_on_base(p):
        br = "، ".join(str(b) for b in (p.get("branches") or []) if b != "*")
        tail = f" (الفحوصات التلقائية فيه بتشتغل بس على {br})" if br else ""
        return f"الريبو ما فيه فحوصات تلقائية على الفرع `{p['base']}`{tail}"
    return "ما في CI على الريبو"


def build_part_en(build: str) -> str:
    b = str(build or "")
    if b in ("toggle_off", "skipped", ""):
        return "the build check is off for this workspace"
    if b == "oom":
        return "Squad's build could not run: memory (the build sandbox ran out of memory)"
    if b in ("setup_failure", "tests_unavailable"):
        return "Squad's build sandbox could not set the project up"
    if b == "green_build":
        return "Squad's build passed but its tests were left to CI"
    return f"build check: {b}"


def build_part_ar(build: str) -> str:
    b = str(build or "")
    if b in ("toggle_off", "skipped", ""):
        return "فحص البناء مطفي لهالمساحة"
    if b == "oom":
        return "بناء Squad ما قدر يشتغل: الذاكرة ما كفّت"
    if b in ("setup_failure", "tests_unavailable"):
        return "بيئة بناء Squad ما قدرت تجهّز المشروع"
    if b == "green_build":
        return "بناء Squad نجح بس الاختبارات انتركت للـ CI"
    return f"فحص البناء: {b}"


def unverified_en(p: Any, build: str) -> str:
    return f"it could not be verified: {build_part_en(build)} and {no_checks_en(p)}"


def next_en(p: Any) -> str:
    """PURE. What to do when the repo's CI never runs on this PR's base (sq-gate-recheck
    2026-11-18: the card said a bare "awaiting CI" / "no CI" with no way forward)."""
    if not_on_base(p):
        br = ", ".join(str(b) for b in (p.get("branches") or []) if b != "*")
        now = f" (today it only runs for {br})" if br else ""
        return (f"make the repository's CI workflow also run for pull requests into `{p['base']}`{now}, "
                "or turn on Squad's build check for this workspace; until one of them runs, build and "
                "test it yourself before merging")
    return ("add a CI workflow that builds and tests pull requests, or turn on Squad's build check for "
            "this workspace; until one of them runs, build and test it yourself before merging")


def unverified_ar(p: Any, build: str) -> str:
    return f"ما انتأكّد إنه بيبني — {build_part_ar(build)}، و{no_checks_ar(p)}"


def first_presence(prs: Any) -> dict:
    """PURE. The first stored presence with a base among the gate's per-PR rows."""
    for r in prs or []:
        p = r.get("ci_presence") if isinstance(r, dict) else None
        if isinstance(p, dict) and p.get("base"):
            return p
    return {}


def first_build(prs: Any) -> str:
    """PURE. The first PR row's sandbox build verdict ('' = none recorded)."""
    for r in prs or []:
        if isinstance(r, dict) and r.get("sandbox"):
            return str(r.get("sandbox"))
    return ""


__all__ = ["enabled", "branch_match", "triggers", "runs_for_pr", "pr_branches",
           "presence_from_texts", "presence_of_dir", "fetch_for_pr", "not_on_base",
           "no_checks_en", "no_checks_ar", "unverified_en", "next_en", "unverified_ar", "first_presence",
           "first_build", "RUNS", "NOT_ON_BASE", "NONE", "OTHER"]
