"""v2/base_break.py — when the base branch itself does not build, Squad's fix never hides inside an unrelated PR and the
request's PR still goes green.

sq-why-draft (owner 2026-11-24): acmeapp#150 (funnel banner) stayed a draft because Squad's build of it was
red on «TS2339: Property 'bannerConfig' does not exist on type 'PublicFunnelResolveResult'» in
public-funnel-runner.component.ts — a line the earlier Squad PR #149 had left on 'review' (the base). Nothing in #150
was wrong; the BASE did not build. The build self-heal edits whatever file the compiler names, so its fix of a broken
base landed inside whichever request happened to build next — or, before that, nowhere.

commit_routed(ws, …) runs after a GREEN preflight in place of self_heal_commit.commit (flag on; "off" = commit as
before):
  * the self-heal edited only files this request changes → one commit on the PR (as before);
  * it edited files the request does NOT change → Squad builds the BASE once (same build command, cached per base
    commit) to tell «the base is broken» from «this change needs those files adjusted»:
      - base builds → the edits belong to this change → same PR (as before);
      - base broken + the fix is small (≤ TRIVIAL_LINES changed lines) and every such file was last changed on the
        base by an earlier Squad PR → same PR (recorded as a base fix);
      - base broken otherwise → a tiny base-fix PR (branch squadcode/base-fix-<base sha>, ONLY those edits, opened
        against the base, reused when it already exists or another open PR already changes the same files); this
        request's PR keeps only its own edits, stays green (it builds on top of the fix) and gets one comment naming
        the base-fix PR to merge first.
  * Squad NEVER pushes to the base branch (the push refuses any branch that is not squadcode/base-fix-*).
Never raises (any failure → the edits are committed on the PR as before).
"""
from __future__ import annotations

import os
import re
import subprocess
import tempfile
from typing import Any, Callable, Optional

from observability.logging import get_logger

_log = get_logger("squadcode.base_break")

_OFF = ("0", "off", "false", "no")
TRIVIAL_LINES = 10
BRANCH_PREFIX = __import__("branding").branch("base-fix-")
_BT = "\x60"
_base_cache: dict = {}


def on(tenant_id: str = "") -> bool:
    return True


def _git(ws: str, *args: str, timeout: int = 120, env: Optional[dict] = None) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], cwd=ws, capture_output=True, text=True, timeout=timeout, check=False,
                          env=env)


# ── PURE ────────────────────────────────────────────────────────────────
def outside_files(edited: list, pr_files: list) -> list:
    """PURE. The self-heal's edited files this request does not change."""
    own = {str(p or "").strip() for p in pr_files or []}
    return sorted({str(f or "").strip() for f in edited or [] if str(f or "").strip() and str(f).strip() not in own})


def is_squad_change(author: str, email: str, subject: str, head_ref: str = "") -> bool:
    """PURE. Did an earlier Squad PR leave this file the way it is on the base?"""
    a = f"{author} {email} {subject}".lower()
    return __import__("branding").is_own_branch(head_ref) or "squadcode" in a or "squad code" in a


def route(outside: list, base_red: Optional[bool], changed_lines: int, all_by_squad: bool) -> str:
    """PURE. 'same_pr' | 'same_pr_base' | 'base_fix_pr'."""
    if not outside or base_red is not True:
        return "same_pr"
    if changed_lines <= TRIVIAL_LINES and all_by_squad:
        return "same_pr_base"
    return "base_fix_pr"


def fix_branch(base_sha: str) -> str:
    """PURE. The base-fix branch for a base commit."""
    return BRANCH_PREFIX + re.sub(r"[^0-9a-f]", "", str(base_sha or "").lower())[:10]


def safe_push_target(branch: str, base: str) -> bool:
    """PURE. Squad never pushes onto the base branch: only its own base-fix branch."""
    b = str(branch or "")
    return b.startswith(BRANCH_PREFIX) and len(b) > len(BRANCH_PREFIX) and b != str(base or "")


def note_text(fix_pr: str, base: str, lang: str = "en") -> str:
    """PURE. The one PR comment on a request PR that builds on a base-fix PR (Arabic PR text is MSA)."""
    if str(lang or "").lower().startswith("ar"):
        return (f"ℹ️ الفرع الأساسي {_BT}{base}{_BT} لا يُبنى وحده؛ فتح Squad طلب دمج صغيرًا يصلحه: {fix_pr}. "
                "يُبنى هذا التعديل بنجاح فوقه — يُدمج ذلك الطلب أولًا.")
    return (f"ℹ️ The base branch {_BT}{base}{_BT} does not build on its own; Squad opened a small pull request that "
            f"fixes it: {fix_pr}. This change builds on top of it — that pull request merges first.")


# ── I/O ─────────────────────────────────────────────────────────────────
def _edited(ws: str) -> tuple:
    from v2 import self_heal_commit as shc  # noqa: PLC0415
    changed = [ln[3:].split(" -> ")[-1] for ln in (_git(ws, "status", "--porcelain").stdout or "").splitlines()
               if len(ln) > 3 and ln[:2].strip() and not ln.startswith("??")]
    new = shc.new_sources(ws, (_git(ws, "ls-files", "--others", "--exclude-standard").stdout or "").splitlines())
    return sorted({*changed, *new}), list(new)


def _changed_lines(ws: str, files: list, new: list) -> int:
    n = 0
    for ln in (_git(ws, "diff", "--numstat", "--", *files).stdout or "").splitlines():
        parts = ln.split("\t")
        if len(parts) >= 2 and parts[0].isdigit() and parts[1].isdigit():
            n += int(parts[0]) + int(parts[1])
    for f in new:
        if f in files:
            try:
                with open(os.path.join(ws, f), encoding="utf-8", errors="ignore") as fh:
                    n += sum(1 for _ in fh)
            except OSError as e:
                _log.debug("base_break.count_failed", error=type(e).__name__)
                n += TRIVIAL_LINES + 1
    return n


def _by_squad(ws: str, base: str, files: list, repo: str, hdr: Optional[dict], http: Any = None) -> bool:
    for f in files:
        out = (_git(ws, "log", "-1", "--format=%H%x1f%an%x1f%ae%x1f%s", f"origin/{base}", "--", f).stdout or "")
        parts = out.strip().split("\x1f")
        if len(parts) < 4:
            return False
        ref = ""
        try:
            if hdr:
                if http is None:
                    import httpx as http  # noqa: PLC0415
                pulls = http.get(f"https://api.github.com/repos/{repo}/commits/{parts[0]}/pulls", headers=hdr,
                                 timeout=20).json()
                ref = str(((pulls or [{}])[0].get("head") or {}).get("ref") or "") if isinstance(pulls, list) else ""
        except Exception as e:  # noqa: BLE001
            _log.debug("base_break.pulls_lookup_failed", error=type(e).__name__)
        if not is_squad_change(parts[1], parts[2], parts[3], ref):
            return False
    return True


async def base_red(ws: str, project: dict, project_id: str, spec_id: str, base: str,
                   build: Optional[Callable] = None) -> Optional[bool]:
    """Build the base branch ONCE (cached per base commit). True = the base does not build, False = it builds,
    None = could not tell."""
    sha = (_git(ws, "rev-parse", f"origin/{base}").stdout or "").strip()
    if not sha:
        return None
    if sha in _base_cache:
        return _base_cache[sha]
    tmp = tempfile.mkdtemp(prefix="sqbase_")
    wt = os.path.join(tmp, "base")
    try:
        if _git(ws, "worktree", "add", "--detach", wt, sha, timeout=300).returncode != 0:
            return None
        from agent.ci.ratchet import detect_test_command  # noqa: PLC0415
        cmd = (detect_test_command(wt, project or {}) or {}).get("build_cmd") or ""
        if not cmd:
            return None
        if build is None:
            from integrations.build_runner import run_build as build  # noqa: PLC0415
        settings = (project or {}).get("settings") if isinstance((project or {}).get("settings"), dict) else {}
        res = await build(wt, cmd, spec_id=spec_id, tenant_id=str((project or {}).get("tenant_id") or ""),
                          build_label="base_check", on_phase=None, compute_type=settings.get("codebuild_compute"))
        red = not bool(getattr(res, "passed", False))
        _base_cache[sha] = red
        _log.info("base_break.base_built", spec_id=spec_id[:16], project_id=project_id[:16], base=base,
                  sha=sha[:10], red=red)
        return red
    except Exception as e:  # noqa: BLE001
        _log.warning("base_break.base_build_failed", error=type(e).__name__)
        return None
    finally:
        _git(ws, "worktree", "remove", "--force", wt)
        try:
            os.rmdir(tmp)
        except OSError as e:
            _log.debug("base_break.tmp_left", error=type(e).__name__)


def _existing_fix_pr(repo: str, base: str, branch: str, files: list, hdr: dict, http: Any) -> str:
    """An open PR into base that is our base-fix branch or already changes the same files (e.g. an operator's fix)."""
    pulls = http.get(f"https://api.github.com/repos/{repo}/pulls?state=open&base={base}&per_page=50", headers=hdr,
                     timeout=20).json()
    pulls = pulls if isinstance(pulls, list) else []
    for p in pulls:
        if str((p.get("head") or {}).get("ref") or "") == branch:
            return str(p.get("html_url") or "")
    want = set(files)
    for p in pulls[:20]:
        fs = http.get(f"{p.get('url')}/files?per_page=100", headers=hdr, timeout=20).json()
        if isinstance(fs, list) and len(fs) <= 5 and want & {str(f.get("filename") or "") for f in fs}:
            return str(p.get("html_url") or "")
    return ""


async def open_base_fix(ws: str, project: dict, project_id: str, base: str, files: list, new: list,
                        http: Any = None) -> str:
    """The base-fix PR (existing or new) carrying ONLY the edits to files outside the request. → its URL or ''."""
    from v2.orchestration import pr_ready_gate as _prg  # noqa: PLC0415
    from v2.orchestration import spec_pipeline_v2 as sp  # noqa: PLC0415
    from workspace.child_env import git_auth_env  # noqa: PLC0415
    repo, token = await sp._resolve_repo_full_and_token(project, project_id)
    hdr = _prg._gh(repo)
    if http is None:
        import httpx as http  # noqa: PLC0415
    sha = (_git(ws, "rev-parse", f"origin/{base}").stdout or "").strip()
    branch = fix_branch(sha)
    if not hdr or not sha or not safe_push_target(branch, base):
        return ""
    found = _existing_fix_pr(repo, base, branch, files, hdr, http)
    if found:
        return found
    patch = _git(ws, "diff", "--binary", "--", *[f for f in files if f not in new]).stdout or ""
    tmp = tempfile.mkdtemp(prefix="sqbfix_")
    wt = os.path.join(tmp, "fix")
    try:
        if _git(ws, "worktree", "add", "--detach", wt, sha, timeout=300).returncode != 0:
            return ""
        if patch:
            ap = subprocess.run(["git", "apply", "--whitespace=nowarn", "-"], cwd=wt, input=patch, text=True,
                                capture_output=True, timeout=60, check=False)
            if ap.returncode != 0:
                return ""
        for f in new:
            if f in files:
                dst = os.path.join(wt, f)
                os.makedirs(os.path.dirname(dst) or wt, exist_ok=True)
                with open(os.path.join(ws, f), "rb") as src, open(dst, "wb") as out:
                    out.write(src.read())
        _git(wt, "add", "-A", "--", *files)
        msg = __import__("branding").commit_subject(f"base branch {base} does not build — {', '.join(files[:3])}", "fix")
        if _git(wt, *__import__("branding").git_identity(),
                "commit", "-m", msg).returncode != 0:
            return ""
        head = (_git(wt, "rev-parse", "HEAD").stdout or "").strip()
        env = {**os.environ, **git_auth_env(token)}
        if not safe_push_target(branch, base) or _git(wt, "push", f"https://github.com/{repo}.git",
                                                      f"{head}:refs/heads/{branch}", env=env,
                                                      timeout=180).returncode != 0:
            return ""
        body = (f"The base branch {_BT}{base}{_BT} does not build on its own (commit {_BT}{sha[:10]}{_BT}). This is the "
                "smallest change that makes it build again — found by Squad's build of a pull request based on it.\n\n"
                + "\n".join(f"- {_BT}{f}{_BT}" for f in files[:20]))
        r = http.post(f"https://api.github.com/repos/{repo}/pulls", headers=hdr, timeout=30,
                      json={"title": f"Fix: {base} does not build", "head": branch, "base": base, "body": body})
        url = str((r.json() or {}).get("html_url") or "") if getattr(r, "status_code", 0) in (200, 201) else ""
        _log.info("base_break.fix_pr_opened", repo=repo, base=base, url=url, files=len(files))
        return url
    finally:
        _git(ws, "worktree", "remove", "--force", wt)
        try:
            os.rmdir(tmp)
        except OSError as e:
            _log.debug("base_break.tmp_left", error=type(e).__name__)


def _drop_outside(ws: str, files: list, new: list) -> None:
    tracked = [f for f in files if f not in new]
    if tracked:
        _git(ws, "checkout", "--", *tracked)
    for f in new:
        if f in files:
            try:
                os.remove(os.path.join(ws, f))
            except OSError as e:
                _log.debug("base_break.remove_failed", error=type(e).__name__)


def _record(spec_id: str, project_id: str, rec: dict, update_spec: Optional[Callable] = None) -> None:
    try:
        if update_spec is None:
            from v2.spec import update_spec  # noqa: PLC0415
        update_spec(spec_id, analysis={f"base_break:{project_id}": rec})
    except Exception as e:  # noqa: BLE001
        _log.warning("base_break.record_failed", error=type(e).__name__)


async def commit_routed(ws: str, project: dict, project_id: str, spec_id: str, base: str, *,
                        build: Optional[Callable] = None, opener: Optional[Callable] = None,
                        update_spec: Optional[Callable] = None, squad_check: Optional[Callable] = None) -> str:
    """After a GREEN preflight: commit the self-heal's edits where they belong (see module doc). → sha or ''."""
    from v2 import self_heal_commit as shc  # noqa: PLC0415
    tid = str((project or {}).get("tenant_id") or "")
    try:
        if not on(tid) or not ws or not base or not os.path.isdir(os.path.join(ws, ".git")):
            return shc.commit(ws, tid)
        edited, new = _edited(ws)
        if not edited:
            return ""
        pr_files = (_git(ws, "diff", "--name-only", f"origin/{base}...HEAD").stdout or "").splitlines()
        outside = outside_files(edited, pr_files)
        if not outside:
            return shc.commit(ws, tid)
        red = await base_red(ws, project, project_id, spec_id, base, build=build)
        squad = False
        if red is True:
            if squad_check is not None:
                squad = bool(squad_check(outside))
            else:
                from v2.orchestration import pr_ready_gate as _prg  # noqa: PLC0415
                from v2.orchestration import spec_pipeline_v2 as sp  # noqa: PLC0415
                repo = (await sp._resolve_repo_full_and_token(project, project_id))[0]
                squad = _by_squad(ws, base, outside, repo, _prg._gh(repo))
        how = route(outside, red, _changed_lines(ws, outside, new), squad)
        _log.info("base_break.routed", spec_id=spec_id[:16], project_id=project_id[:16], how=how, base_red=red,
                  outside=len(outside))
        if how == "same_pr":
            return shc.commit(ws, tid)
        if how == "same_pr_base":
            _record(spec_id, project_id, {"mode": how, "base": base, "files": outside[:10]}, update_spec)
            return shc.commit(ws, tid)
        url = await (opener or open_base_fix)(ws, project, project_id, base, outside, new)
        if not url:
            return shc.commit(ws, tid)      # could not open the base fix → keep the PR buildable as before
        _drop_outside(ws, outside, new)
        _record(spec_id, project_id, {"mode": how, "base": base, "files": outside[:10], "fix_pr": url}, update_spec)
        return shc.commit(ws, tid)
    except Exception as e:  # noqa: BLE001
        _log.warning("base_break.commit_routed_failed", error=type(e).__name__)
        return shc.commit(ws, tid)


async def routed(ws: str, project: dict, project_id: str, spec_id: str) -> str:
    """spec_pipeline_v2._lheavy_run_preflight after a green build: commit_routed on the project's PR base."""
    try:
        from v2.orchestration.spec_pipeline_v2 import _base_branch_of  # noqa: PLC0415
        base = _base_branch_of(project, project_id)
    except Exception as e:  # noqa: BLE001
        _log.warning("base_break.base_unknown", error=type(e).__name__)
        base = ""
    return await commit_routed(ws, project, project_id, spec_id, base)


def fix_pr_of(analysis: Any, project_id: str) -> str:
    """PURE. The base-fix PR this project's PR builds on ('' = none)."""
    rec = (analysis or {}).get(f"base_break:{project_id}") if isinstance(analysis, dict) else None
    return str((rec or {}).get("fix_pr") or "") if isinstance(rec, dict) else ""


__all__ = ["BRANCH_PREFIX", "TRIVIAL_LINES", "base_red", "commit_routed", "fix_branch", "fix_pr_of",
           "is_squad_change", "note_text", "on", "routed", "open_base_fix", "outside_files", "route", "safe_push_target"]
