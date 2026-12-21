"""v2/orchestration/ci_red_autofix.py — ONE capped CI-red repair on the same PR (F3).

Forensic (Example v1API#416, 2026-11-08): the success gate flipped the request to ci_red
(CS0234 'Entity' does not exist in namespace 'System.Data', APIService.cs:25827, a file the
PR touched) and only sent the ⚠️ card — the v2 pipeline had no path that turns a red CI
into one bounded repair (the build preflight that would have self-healed it is off for
that tenant). Shadow shipped 2026-11-08 (335705bc); 'on' approved by Alex 2026-11-09 11:22.

ci-red-autofix off | shadow | on (default **on**, rollback = off / shadow):
  * decision (pure, ``decide``): fix only when the failing check-runs' annotations are
    compile errors (C# CSxxxx, TS, Rust, Java, Go, Python syntax/import, …) in files the PR
    changed, not only in test files,
    the PR is open and not from a fork, and the PR had no auto-repair yet (cap 1 per PR,
    so never more than 1 per PR head). Tenants whose build check (preflight) is OFF are
    INCLUDED — CI repair is not the sandbox build (Alex).
  * shadow → one ``ci_red_autofix_shadow`` line per PR, nothing else.
  * on     → one ``ci_red_autofix_decision`` line per PR; when it fixes: the attempt is
    recorded on the spec FIRST (analysis.ci_red_autofix — a crash never retries), the gate
    record goes to ``ci_autofix_running`` (not watched) and ONE job runs
    (``run_repair``): the request's own workspace is rebuilt at the PR branch, its HEAD
    must equal the red head, a single bounded LLM fix pass (ratchet._inline_fix) gets the
    CI annotations (file:line message + the code around each line) as the brief, and the
    result is accepted ONLY when every changed path is an existing PR file that is not a
    test file (no new / deleted / renamed files, nothing outside the PR) — else everything
    is reverted. Commit + push on the same branch (no force) → CI re-runs → the gate record
    goes back to ``awaiting_ci`` on the new head, so the normal sweep sends ✅ / ⚠️.
    Any failure → the gate goes back to ci_red and the normal ⚠️ card is sent (the honest
    outcome; the cap stops a second attempt).
  * Customer messaging: instead of the ⚠️ card, ONE line («CI failed on #416 — Squad is
    fixing the build on the same PR …», composed in English, rendered once in the request's
    stored language), then the gate's normal ✅ / ⚠️ result.
Never raises.
"""
from __future__ import annotations

import os
import re
from typing import Any, Callable, Optional

from observability.logging import get_logger

_log = get_logger("squadcode.ci_red_autofix")

MODES = ("off", "shadow", "on")
DEFAULT_MODE = "on"
AUTOFIX_RUNNING = "ci_autofix_running"   # gate status while the repair job runs (not watched)
CAP_PER_PR = 1
ATTEMPTS_KEY = "ci_red_autofix"
_MAX_RUNS = 6
_MAX_PRS = 3

_COMPILE = re.compile(
    r"(\berror\s+CS\d{4}\b|\bCS\d{4}\b|\bTS\d{4,5}\b|error\[E\d{4}\]|\bcannot find symbol\b|"
    r"\bundefined reference to\b|\bundefined: \w|\bcannot use .+ as .+ value|"
    r"\b(?:SyntaxError|IndentationError|ModuleNotFoundError|ImportError)\b|"
    r"\bcompil(?:e|ation|er) error\b|\bdoes not exist in the namespace\b|"
    r"\bdoes not exist in the current context\b|\berror: (?:expected|unknown type|use of undeclared)\b|"
    r"\bBC\d{5}\b|\bFS\d{4}\b)", re.I)
_TEST_PATH = re.compile(
    r"(^|/)(tests?|__tests__|spec|specs|e2e|testing)(/|$)|"
    r"(\.|_|-)(test|tests|spec)\.[a-z0-9]+$|(^|/)test_[^/]+\.py$|Tests?\.cs$|"
    r"(^|/)[^/]*\.Tests?(/|$)", re.I)


def mode(tenant_id: str = "") -> str:
    m = "on"
    if m in ("0", "false", "no"):
        return "off"
    return m if m in MODES else DEFAULT_MODE


def _norm(path: str) -> str:
    p = str(path or "").replace("\\", "/").strip()
    while p.startswith("./"):
        p = p[2:]
    return p.lstrip("/")


def _in_pr(path: str, pr_files: set) -> str:
    """The PR file this annotation path is, '' = not a PR file. Accepts a path
    that is a suffix of the other (CI runners often prefix a checkout dir)."""
    p = _norm(path)
    if not p:
        return ""
    if p in pr_files:
        return p
    for f in pr_files:
        if p.endswith("/" + f) or f.endswith("/" + p):
            return f
    return ""


def is_compile_error(annotation: dict) -> bool:
    """PURE. A failure-level annotation whose text looks like a compiler error."""
    if not isinstance(annotation, dict):
        return False
    if str(annotation.get("annotation_level") or "").lower() != "failure":
        return False
    txt = f"{annotation.get('title') or ''} {annotation.get('message') or ''}"
    return bool(_COMPILE.search(txt))


def decide(annotations: list, pr_files: list, *, attempts: int = 0) -> dict:
    """PURE. {would_fix, reason, error_count, files, errors}."""
    files = {_norm(f) for f in (pr_files or []) if _norm(f)}
    anns = [a for a in (annotations or []) if isinstance(a, dict)]
    out = {"would_fix": False, "reason": "", "error_count": 0, "files": [], "errors": []}
    if not anns:
        out["reason"] = "no_annotations"
        return out
    compile_errs = [a for a in anns if is_compile_error(a)]
    if not compile_errs:
        out["reason"] = "not_compile_error"
        return out
    in_pr = [(a, _in_pr(a.get("path") or "", files)) for a in compile_errs]
    in_pr = [(a, f) for a, f in in_pr if f]
    out["error_count"] = len(in_pr)
    out["files"] = sorted({f for _, f in in_pr})
    out["errors"] = [f"{f}:{a.get('start_line') or '?'} "
                     f"{(str(a.get('title') or '') + ': ') if a.get('title') else ''}"
                     f"{str(a.get('message') or '')[:160]}" for a, f in in_pr[:10]]
    if not in_pr:
        out["reason"] = "errors_outside_pr_files"
        return out
    if all(_TEST_PATH.search(f) for f in out["files"]):
        out["reason"] = "test_files_only"
        return out
    if attempts >= CAP_PER_PR:
        out["reason"] = "cap_reached"
        return out
    out["would_fix"] = True
    out["reason"] = "compile_errors_in_pr_files"
    return out


# ── I/O (GitHub, read-only) ──────────────────────────────────────────────
def gather(pr_url: str, *, token_for: Optional[Callable] = None,
           http_get: Optional[Callable] = None) -> dict:
    """{head, annotations, pr_files, failing_runs} for the PR's CURRENT head."""
    from v2.orchestration.success_gate import parse_pr  # noqa: PLC0415
    out = {"head": "", "annotations": [], "pr_files": [], "failing_runs": 0, "error": "",
           "branch": "", "pr_state": "", "fork": False}
    parsed = parse_pr(pr_url)
    if not parsed:
        out["error"] = "not_a_pr"
        return out
    repo, num = parsed
    if token_for is None:
        from v2.epics.merge_watch import _token_for as token_for  # noqa: PLC0415
    if http_get is None:
        from githost.rest_shim import http as _http  # noqa: PLC0415 — httpx, or the local git host's shim
        httpx = _http()

        def http_get(url, headers):
            return httpx.get(url, headers=headers, timeout=20).json()
    tok = token_for(repo) or ""
    if not tok:
        out["error"] = "no_token"
        return out
    hdr = {"Accept": "application/vnd.github+json", "Authorization": "token " + tok}
    api = "https://api.github.com/repos/" + repo
    pr = http_get(f"{api}/pulls/{num}", hdr) or {}
    head = (pr.get("head") or {}) if isinstance(pr, dict) else {}
    sha = head.get("sha") or ""
    out["head"] = sha
    out["branch"] = str(head.get("ref") or "")
    out["pr_state"] = "merged" if isinstance(pr, dict) and pr.get("merged_at") else str(
        (pr.get("state") if isinstance(pr, dict) else "") or "")
    hrepo = str(((head.get("repo") or {}) if isinstance(head.get("repo"), dict) else {}).get("full_name") or "")
    out["fork"] = bool(hrepo) and hrepo.lower() != repo.lower()
    if not sha:
        out["error"] = "no_head"
        return out
    runs = (http_get(f"{api}/commits/{sha}/check-runs?per_page=100", hdr) or {}).get("check_runs") or []
    failing = [r for r in runs if isinstance(r, dict)
               and str(r.get("conclusion") or "").lower() in ("failure", "timed_out")]
    out["failing_runs"] = len(failing)
    for r in failing[:_MAX_RUNS]:
        if not r.get("id"):
            continue
        anns = http_get(f"{api}/check-runs/{r['id']}/annotations?per_page=100", hdr)
        if isinstance(anns, list):
            out["annotations"].extend(a for a in anns if isinstance(a, dict))
    from v2.followup_pr_reads import _pr_files_api  # noqa: PLC0415
    files = _pr_files_api(pr_url, token_for=token_for, http_get=http_get) or []
    out["pr_files"] = [f[0] for f in files]
    return out


def attempts_of(analysis: dict, pr_url: str) -> int:
    rec = (analysis or {}).get(ATTEMPTS_KEY) or {}
    try:
        return int((rec.get("attempts") or {}).get(pr_url) or 0) if isinstance(rec, dict) else 0
    except (TypeError, ValueError) as e:
        _log.debug("ci_red_autofix_bad_attempts", error=str(e)[:80])
        return 0


def _eligible_extra(g: dict, d: dict) -> dict:
    """decide() + the PR-level conditions only the live PR knows (open, not a fork)."""
    if d.get("would_fix") and g.get("pr_state") and g.get("pr_state") != "open":
        d.update(would_fix=False, reason="pr_not_open")
    elif d.get("would_fix") and g.get("fork"):
        d.update(would_fix=False, reason="fork_pr")
    return d


def _record_attempt(spec_id: str, analysis: dict, pr_url: str, head: str, update_spec: Callable,
                    status: str = "started", **extra) -> None:
    """analysis.ci_red_autofix = {attempts: {pr: n}, heads: {pr: [sha]}, runs: [...]} (merged)."""
    rec = dict((analysis or {}).get(ATTEMPTS_KEY) or {})
    attempts = dict(rec.get("attempts") or {})
    heads = dict(rec.get("heads") or {})
    runs = list(rec.get("runs") or [])[-9:]
    if status == "started":
        attempts[pr_url] = int(attempts.get(pr_url) or 0) + 1
        heads[pr_url] = sorted(set(list(heads.get(pr_url) or []) + [head[:40]]))
    import time as _t  # noqa: PLC0415
    runs.append({"pr": pr_url, "head": head[:12], "status": status, "at": int(_t.time()), **extra})
    rec.update(attempts=attempts, heads=heads, runs=runs)
    analysis[ATTEMPTS_KEY] = rec
    update_spec(spec_id, analysis={ATTEMPTS_KEY: rec})


async def on_ci_red(spec: dict, rec: dict, analysis: Optional[dict] = None, *,
                    gather_fn: Optional[Callable] = None, timeout_s: float = 45.0,
                    start_fn: Optional[Callable] = None,
                    update_spec: Optional[Callable] = None) -> list:
    """success_gate.resolve_spec → ci_red / red_after_positive. One decision line per PR;
    'on' + would_fix → records the attempt and starts ONE repair job (d["started"]).
    At most one PR per call starts (the rest wait for the gate's next red). Never raises."""
    out: list = []
    try:
        tenant = str((spec or {}).get("tenant_id") or "")
        sid = str((spec or {}).get("id") or "")
        m = mode(tenant)
        if m == "off":
            return out
        import asyncio  # noqa: PLC0415
        an = analysis if isinstance(analysis, dict) else {}
        prs = [str(p.get("url") or "") for p in (rec or {}).get("prs") or [] if isinstance(p, dict)]
        started_one = False
        for url in [u for u in prs if u][:_MAX_PRS]:
            try:
                g = await asyncio.wait_for(asyncio.to_thread(gather_fn or gather, url), timeout_s)
            except Exception as e:  # noqa: BLE001
                _log.warning("ci_red_autofix_gather_failed", pr=url, error=f"{type(e).__name__}: {str(e)[:120]}")
                g = {"head": "", "annotations": [], "pr_files": [], "failing_runs": 0,
                     "error": f"gather_failed:{type(e).__name__}"}
            d = decide(g.get("annotations") or [], g.get("pr_files") or [], attempts=attempts_of(an, url))
            if g.get("error") and not g.get("annotations"):
                d["reason"] = d["reason"] if d["reason"] != "no_annotations" else f"unreadable:{g['error']}"
            d = _eligible_extra(g, d)
            d.update({"pr": url, "head": str(g.get("head") or "")[:12],
                      "failing_runs": int(g.get("failing_runs") or 0), "started": False})
            if m == "on" and d["would_fix"] and not started_one and sid and g.get("head"):
                try:
                    if update_spec is None:
                        from v2.spec import update_spec  # noqa: PLC0415
                    _record_attempt(sid, an, url, str(g["head"]), update_spec)   # FIRST: a crash never retries
                    await (start_fn or enqueue)(spec_id=sid, tenant_id=tenant, pr_url=url, head=str(g["head"]))
                    d["started"] = started_one = True
                except Exception as e:  # noqa: BLE001 — not started → the gate's ⚠️ card as today
                    _log.warning("ci_red_autofix_start_failed", pr=url, error=f"{type(e).__name__}: {str(e)[:160]}")
                    d["reason"] = "start_failed"
            _log.info("ci_red_autofix_decision" if m == "on" else "ci_red_autofix_shadow", tenant_id=tenant,
                      spec_id=sid[:24], pr=url, head=d["head"],
                      would_fix=d["would_fix"], reason=d["reason"], error_count=d["error_count"],
                      files=",".join(d["files"])[:400], failing_runs=d["failing_runs"],
                      errors=" | ".join(d["errors"][:3])[:500], mode=m, enforced=(m == "on"),
                      started=d["started"], cap_per_pr=CAP_PER_PR)
            out.append(d)
    except Exception as e:  # noqa: BLE001
        _log.warning("ci_red_autofix_shadow_failed", error=f"{type(e).__name__}: {str(e)[:160]}")
    return out


# ── the customer line (English once → the request's stored language) ─────
def _pr_num(url: str) -> str:
    m = re.search(r"/pull/(\d+)", url or "")
    return m.group(1) if m else ""


def fixing_text_en(started: list) -> str:
    nums = [f"#{_pr_num(d.get('pr') or '')}" for d in started if _pr_num(d.get("pr") or "")]
    which = (" on " + ", ".join(nums)) if nums else ""
    return (f"🔧 CI failed{which} — Squad is fixing the build on the same pull request (one automatic "
            f"attempt, only in the files this pull request changed). I'll post the CI result here.")


async def fixing_message(started: list, spec: dict, rec: dict, *, render: Optional[Callable] = None,
                         session_of: Optional[Callable] = None) -> str:
    """The ONE line, in the request's STORED language (any language; English on failure)."""
    en = fixing_text_en(started)
    try:
        sess = (session_of or _session_of)(spec) or {}
        from v2 import closed_note_i18n as _cni  # noqa: PLC0415
        lang = _cni.stored_lang(sess) if sess else str((rec or {}).get("lang") or "en")
        return await (render or _cni.render)(en, lang, tenant_id=str((spec or {}).get("tenant_id") or ""),
                                             user_id=str(sess.get("phone") or ""),
                                             session_id=str(sess.get("id") or ""))
    except Exception as e:  # noqa: BLE001
        _log.warning("ci_red_autofix_message_failed", error=type(e).__name__)
        return en


def _session_of(spec: dict) -> Optional[dict]:
    sid = str((spec or {}).get("session_id") or "")
    if not sid:
        try:
            from v2.spec import get_spec  # noqa: PLC0415
            sid = str((get_spec(str((spec or {}).get("id") or "")) or {}).get("session_id") or "")
        except Exception as e:  # noqa: BLE001
            _log.debug("ci_red_autofix_spec_read_failed", error=type(e).__name__)
    if not sid:
        return None
    try:
        import db  # noqa: PLC0415
        return db.get_v2_session_by_id(sid)
    except Exception as e:  # noqa: BLE001
        _log.debug("ci_red_autofix_session_read_failed", error=type(e).__name__)
        return None


# ── the job ───────────────────────────────────────────────────────────────
async def enqueue(*, spec_id: str, tenant_id: str, pr_url: str, head: str) -> None:
    """ARQ job run_ci_red_autofix (dedup per spec + head); in-process when ARQ is down."""
    from job_queue import enqueue as _eq  # noqa: PLC0415
    pool = await _eq._get_pool()
    if pool:
        await pool.enqueue_job("run_ci_red_autofix", spec_id=spec_id, tenant_id=tenant_id, pr_url=pr_url,
                               head=head, _job_id=f"cifix:{spec_id[:20]}:{head[:12]}")
        return
    import asyncio  # noqa: PLC0415
    _eq._retain_task(asyncio.create_task(run_repair(spec_id=spec_id, tenant_id=tenant_id, pr_url=pr_url, head=head)))


_PORCELAIN = re.compile(r"^(..) (.+)$")


def check_changes(porcelain: str, allowed: list) -> dict:
    """PURE. git status --porcelain → {ok, changed, violations}. Only MODIFIED existing PR files
    that are not test files are allowed (no new / deleted / renamed files, nothing else)."""
    from v2.test_policy import is_test_path  # noqa: PLC0415
    allow = {_norm(a) for a in allowed or [] if _norm(a)}
    changed, bad = [], []
    for ln in (porcelain or "").splitlines():
        m = _PORCELAIN.match(ln.rstrip("\n"))
        if not m:
            continue
        st, path = m.group(1), _norm(m.group(2).strip().strip('"'))
        if " -> " in path or "R" in st or "C" in st:
            bad.append(f"renamed:{path}")
        elif "?" in st or "A" in st:
            bad.append(f"new:{path}")
        elif "D" in st:
            bad.append(f"deleted:{path}")
        elif path not in allow:
            bad.append(f"outside_pr:{path}")
        elif is_test_path(path):
            bad.append(f"test_file:{path}")
        else:
            changed.append(path)
    return {"ok": bool(changed) and not bad, "changed": changed, "violations": bad}


def _snippet(ws: str, path: str, line: Any, around: int = 8) -> str:
    import os  # noqa: PLC0415
    try:
        n = int(line or 0)
    except (TypeError, ValueError) as e:
        _log.debug("ci_red_autofix_bad_line", error=str(e)[:60])
        n = 0
    if n <= 0:
        return ""
    try:
        with open(os.path.join(ws, path), encoding="utf-8", errors="replace") as fh:
            lines = fh.read().split("\n")
    except OSError as e:
        _log.debug("ci_red_autofix_snippet_unreadable", path=path[-80:], error=type(e).__name__)
        return ""
    lo, hi = max(1, n - around), min(len(lines), n + around)
    return "\n".join(f"{i:>6}| {lines[i - 1]}" for i in range(lo, hi + 1))


def fix_task(annotations: list, pr_files: list, ws: str = "") -> str:
    """The repair brief: every compile error in a PR file (file:line message) + the code around it."""
    files = {_norm(f) for f in pr_files or [] if _norm(f)}
    rows, seen = [], set()
    for a in annotations or []:
        if not is_compile_error(a):
            continue
        f = _in_pr(a.get("path") or "", files)
        if not f:
            continue
        key = (f, a.get("start_line"), str(a.get("message") or "")[:200])
        if key in seen:
            continue
        seen.add(key)
        rows.append((f, a.get("start_line"), str(a.get("title") or ""), str(a.get("message") or "")[:400]))
    from v2.test_policy import is_test_path  # noqa: PLC0415
    allowed = sorted(f for f in files if not is_test_path(f))
    out = ["The pull request's CI build FAILED with these compiler errors (from the CI annotations):", ""]
    for f, ln, title, msg in rows[:12]:
        out.append(f"- {f}:{ln or '?'} {title + ': ' if title else ''}{msg}")
        snip = _snippet(ws, f, ln) if ws else ""
        if snip:
            out += ["  code around that line:", snip]
    out += ["", "Fix ONLY these compile errors with the smallest correct change.",
            "Rules (hard): edit only these existing files of this pull request: " + ", ".join(allowed[:40]) + ".",
            "Do not create, delete or rename files. Do not add or change tests or test files. Do not run git.",
            "Do not change behaviour beyond what the errors require (e.g. remove a wrong using/import, use the "
            "right type/namespace that already exists in the code)."]
    return "\n".join(out)


def _git(ws: str, *args: str, timeout: int = 120):
    from workspace.safe_subprocess import safe_run  # noqa: PLC0415
    return safe_run(["git", *args], cwd=ws, deadline_seconds=timeout)


def _revert(ws: str, git: Callable) -> None:
    git(ws, "checkout", "--", ".")
    git(ws, "clean", "-fd")


async def run_repair(*, spec_id: str, tenant_id: str, pr_url: str, head: str,
                     get_spec: Optional[Callable] = None, update_spec: Optional[Callable] = None,
                     gather_fn: Optional[Callable] = None, get_project: Optional[Callable] = None,
                     ensure_ws: Optional[Callable] = None, ws_path: Optional[Callable] = None,
                     fixer: Optional[Callable] = None, git: Optional[Callable] = None,
                     push: Optional[Callable] = None, send: Optional[Callable] = None,
                     dry_run: bool = False) -> dict:
    """The ONE repair. Returns {ok, why, ...}; never raises. dry_run = no commit / push / gate
    write / message (offline proof)."""
    import asyncio  # noqa: PLC0415
    out: dict = {"ok": False, "why": "", "pr": pr_url, "head": head[:12], "changed": [], "violations": []}
    git = git or _git
    try:
        if get_spec is None:
            from v2.spec import get_spec  # noqa: PLC0415
        if update_spec is None:
            from v2.spec import update_spec  # noqa: PLC0415
        from v2.orchestration import success_gate as sg  # noqa: PLC0415
        spec = get_spec(spec_id) or {}
        an = sg._analysis(spec)
        rec = dict(an.get(sg.GATE_KEY) or {})
        if not spec or (not dry_run and rec.get("status") != AUTOFIX_RUNNING):
            out["why"] = "gate_not_waiting"
            return out
        g = await asyncio.to_thread(gather_fn or gather, pr_url)
        if str(g.get("head") or "") != head:
            out["why"] = "head_moved"
        else:
            d = _eligible_extra(g, decide(g.get("annotations") or [], g.get("pr_files") or [], attempts=0))
            if not d["would_fix"]:
                out["why"] = "not_eligible:" + d["reason"]
        pid = next((str(p.get("project_id") or "") for p in rec.get("prs") or []
                    if isinstance(p, dict) and p.get("url") == pr_url), "")
        branch = str(g.get("branch") or "")
        if not out["why"] and (not pid or not branch):
            out["why"] = "no_project" if not pid else "no_branch"
        ws = ""
        if not out["why"]:
            import db  # noqa: PLC0415
            project = (get_project or db.get_project)(pid) or {}
            project = {**project, "tenant_id": project.get("tenant_id") or tenant_id}
            if ws_path is None:
                from v2.workspace_pool import workspace_path as ws_path  # noqa: PLC0415
            if ensure_ws is None:
                from v2.orchestration.spec_pipeline_v2 import _lheavy_ensure_workspace as ensure_ws  # noqa: PLC0415
            ws = ws_path(spec_id, pid)
            ok_ws = await ensure_ws(
                spec_id=spec_id, project_id=pid, project=project, branch=branch, force=True)
            local = (git(ws, "rev-parse", "HEAD").stdout or "").strip() if ok_ws else ""
            if not ok_ws:
                out["why"] = "no_workspace"
            elif local != head:
                out["why"] = "workspace_not_at_head"
        if not out["why"]:
            from v2.test_policy import is_test_path  # noqa: PLC0415
            allowed = [f for f in (g.get("pr_files") or []) if not is_test_path(f)]
            task = fix_task(g.get("annotations") or [], g.get("pr_files") or [], ws)
            from cost import context as _cc  # noqa: PLC0415
            tok = _cc.update(spec_id=spec_id, tenant_id=tenant_id or None, project_id=pid)
            try:
                if fixer is None:
                    from agent.ci.ratchet import _inline_fix as fixer  # noqa: PLC0415
                await fixer(cwd=ws, fix_task=task, project_id=pid)
            finally:
                _cc.reset(tok)
            if (git(ws, "rev-parse", "HEAD").stdout or "").strip() != head:   # the fixer must never commit
                git(ws, "reset", "--hard", head)
                chk = {"ok": False, "changed": [], "violations": ["fixer_committed"]}
            else:
                chk = check_changes(git(ws, "status", "--porcelain").stdout or "", allowed)
            out.update(changed=chk["changed"], violations=chk["violations"])
            diff_stat = (git(ws, "diff", "--numstat").stdout or "")
            out["lines"] = sum(int(a) + int(b) for a, b, *_ in (ln.split("\t") for ln in diff_stat.splitlines())
                               if a.isdigit() and b.isdigit())
            if not chk["ok"]:
                out["why"] = "scope_violation" if chk["violations"] else "no_change"
                if not dry_run:
                    _revert(ws, git)
            elif dry_run:
                out.update(ok=True, why="dry_run")
                _revert(ws, git)
            else:
                git(ws, "add", "--", *chk["changed"])
                n = len([1 for a in g.get("annotations") or [] if is_compile_error(a)])
                c = git(ws, *__import__("branding").git_identity(), "commit",
                        "-m", __import__("branding").commit_subject(f"repair the CI compile error{'s' if n != 1 else ''} on this PR "
                                                                    "(CI auto-repair, 1 attempt)", "fix"), timeout=120)
                sha = (git(ws, "rev-parse", "HEAD").stdout or "").strip()
                if getattr(c, "returncode", 1) != 0 or not sha or sha == head:
                    out["why"] = "commit_failed"
                else:
                    if push is None:
                        from v2.orchestration.spec_pipeline_v2 import _lheavy_push_branch as push  # noqa: PLC0415
                    ok, err = await push(
                        spec_id=spec_id, project_id=pid, project=project, branch=branch, expected_commit_sha=sha)
                    if not ok:
                        out["why"] = "push_failed"
                        out["error"] = str(err)[:200]
                    else:
                        out.update(ok=True, why="pushed", sha=sha[:12])
        if dry_run:
            _log.info("ci_red_autofix_dry_run", spec_id=spec_id[:24], **{k: v for k, v in out.items()
                                                                          if k in ("ok", "why", "changed",
                                                                                   "violations", "lines")})
            return out
        await finish(spec_id, tenant_id, pr_url, head, out, get_spec=get_spec, update_spec=update_spec, send=send)
        return out
    except Exception as e:  # noqa: BLE001
        _log.warning("ci_red_autofix_repair_failed", error=f"{type(e).__name__}: {str(e)[:200]}")
        out["why"] = f"error:{type(e).__name__}"
        if not dry_run:
            await finish(spec_id, tenant_id, pr_url, head, out, get_spec=get_spec, update_spec=update_spec, send=send)
        return out


async def finish(spec_id: str, tenant_id: str, pr_url: str, head: str, out: dict, *,
                 get_spec: Optional[Callable] = None, update_spec: Optional[Callable] = None,
                 send: Optional[Callable] = None) -> None:
    """The gate after the attempt: pushed (or the head moved) → awaiting_ci on the new head (the
    sweep sends ✅ / ⚠️); anything else → back to ci_red + the normal ⚠️ card. Never raises."""
    import time  # noqa: PLC0415
    try:
        if get_spec is None:
            from v2.spec import get_spec  # noqa: PLC0415
        if update_spec is None:
            from v2.spec import update_spec  # noqa: PLC0415
        from v2.orchestration import success_gate as sg  # noqa: PLC0415
        now = time.time()
        fresh = sg._analysis(get_spec(spec_id) or {})
        rec = dict(fresh.get(sg.GATE_KEY) or {})
        if rec.get("status") != AUTOFIX_RUNNING:
            return   # already resolved (stale recovery / a newer gate run) → nothing to do twice
        rec["autofix"] = {k: out.get(k) for k in ("ok", "why", "sha", "changed") if out.get(k) is not None}
        if out.get("ok") or out.get("why") == "head_moved":
            rec.update(status=sg.AWAITING_CI, started_at=now, deadline=now + sg.ci_wait_s(), checked_at=now,
                       positive=False)
            update_spec(spec_id, analysis={sg.GATE_KEY: rec})
        else:
            await restore_red(spec_id, rec, update_spec=update_spec, send=send, now=now)
        try:
            _record_attempt(spec_id, fresh, pr_url, head, update_spec, status=out.get("why") or "failed",
                            changed=list(out.get("changed") or [])[:10], sha=out.get("sha") or "")
        except Exception as e:  # noqa: BLE001
            _log.debug("ci_red_autofix_record_failed", error=type(e).__name__)
        _log.warning("ci_red_autofix_result", tenant_id=tenant_id, spec_id=spec_id[:24], pr=pr_url,
                     head=head[:12], ok=bool(out.get("ok")), why=out.get("why") or "",
                     changed=",".join(out.get("changed") or [])[:300],
                     violations=",".join(out.get("violations") or [])[:300], sha=out.get("sha") or "",
                     lines=out.get("lines"))
    except Exception as e:  # noqa: BLE001
        _log.warning("ci_red_autofix_finish_failed", error=f"{type(e).__name__}: {str(e)[:160]}")


async def restore_red(spec_id: str, rec: dict, *, update_spec: Callable, send: Optional[Callable] = None,
                      now: Optional[float] = None) -> None:
    """The repair did not land → the gate is ci_red again and the normal ⚠️ card goes out."""
    import time  # noqa: PLC0415

    from v2.orchestration import success_gate as sg  # noqa: PLC0415
    rec = dict(rec)
    rec.update(status=sg.CI_RED, checked_at=time.time() if now is None else now)
    update_spec(spec_id, analysis={sg.GATE_KEY: rec})
    v = {"status": sg.CI_RED, "failing": rec.get("failing") or [], "prs": rec.get("prs") or [],
         "blockers": [], "reasons": rec.get("reasons") or []}
    await sg._send(rec, sg.customer_message(v, rec.get("lang") or "ar"), send, spec={"id": spec_id},
                   where="ci_red_autofix")   # the request's own thread


def running_ttl_s() -> int:
    try:
        return max(600, int(os.getenv("SQ_CI_RED_AUTOFIX_TTL_S", "3600") or 3600))
    except ValueError as e:
        _log.warning("ci_red_autofix_bad_ttl", error=str(e)[:60])
        return 3600


async def _run_job(ctx, spec_id: str, tenant_id: str, pr_url: str, head: str):
    """arq job run_ci_red_autofix (job_queue/worker.py WorkerSettings.functions)."""
    return await run_repair(spec_id=spec_id, tenant_id=tenant_id, pr_url=pr_url, head=head)


try:  # cost attribution for the job (tests/test_cost_attribution guard)
    from cost.context import job_attributed as _job_attributed

    run_ci_red_autofix = _job_attributed(_run_job, source="arq:run_ci_red_autofix")
except Exception as _ja_err:  # noqa: BLE001
    _log.warning("ci_red_autofix.job_attribution_unavailable", error=type(_ja_err).__name__)
    run_ci_red_autofix = _run_job


__all__ = ["AUTOFIX_RUNNING", "mode", "decide", "is_compile_error", "gather", "on_ci_red", "attempts_of",
           "check_changes", "fix_task", "fixing_message", "fixing_text_en", "enqueue", "run_repair"]
