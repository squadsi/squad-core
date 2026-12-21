"""v2/review_rules_run.py — run the Advisor-case review rules on a spec's PR heads
(sq-advisor-root, owner 2026-11-19).

evaluate_spec(spec_id) reads the spec's steps, contracts and discovery, every PR head
and the project's sibling repos (GitHub tarballs, the same reader route_truth uses),
and returns findings from:
  * the auth contract rule auth_contract
  * v2.spec_review_rules.step_security        (per step, the step's own commit)
  * v2.spec_review_rules.data_grounding       (the plan's AI calls)
  * v2.spec_review_rules.duplicate_creators   (the PRs' added lines vs every repo)
  * v2.spec_review_rules.picker_source_mismatch (front picker vs back-end check)

READ-ONLY by default: nothing is sent, no status is posted; write=True stores the
result on spec.analysis["review_rules"]. Never raises.
"""
from __future__ import annotations

import asyncio
import io
import json
import re
import time
from typing import Optional

from observability.logging import get_logger

_log = get_logger("squadcode.review_rules_run")


def _j(v, default):
    if isinstance(v, str):
        try:
            return json.loads(v)
        except ValueError as e:
            _log.debug("review_rules.json_unparsable", error=type(e).__name__)
            return default
    return v if v is not None else default


def _repo_files(repo: str, ref: str, token: str, deadline_s: float = 150.0) -> dict:
    import httpx  # noqa: PLC0415

    from v2.contracts import route_truth as rt  # noqa: PLC0415
    hdr = {"Authorization": "token " + token, "Accept": "application/vnd.github+json"}
    with httpx.Client(timeout=120, follow_redirects=True) as c, \
            c.stream("GET", f"https://api.github.com/repos/{repo}/tarball/{ref}", headers=hdr) as r:
        if r.status_code != 200:
            return {}
        return rt.files_from_tarball(io.BufferedReader(
            rt._IterStream(r.iter_bytes(), rt._MAX_TARBALL, deadline_s), buffer_size=1 << 20),
            False)   # explicit review run: big service files (an existing create flow) count, unlike the hot path


def _gh_json(url: str, token: str, params: Optional[dict] = None):
    import httpx  # noqa: PLC0415
    r = httpx.get(url, headers={"Authorization": "token " + token, "Accept": "application/vnd.github+json"},
                  params=params or {}, timeout=60)
    return r.json() if r.status_code == 200 else None


def added_lines(patch: str) -> list:
    """PURE. [(new_line_no, text)] of the '+' lines of a unified diff hunk set."""
    out, ln = [], 0
    for row in (patch or "").splitlines():
        m = re.match(r"@@ -\d+(?:,\d+)? \+(\d+)", row)
        if m:
            ln = int(m.group(1))
            continue
        if row.startswith("+") and not row.startswith("+++"):
            out.append((ln, row[1:]))
            ln += 1
        elif not row.startswith("-"):
            ln += 1
    return out


def hot_path_files(files: dict) -> dict:
    """PURE. The files route extraction may read: the same size / generated-file budget as the
    finalize-time contract check (big files are read here only for the reuse rule)."""
    from v2.contracts import route_truth as rt  # noqa: PLC0415
    return {r: t for r, t in (files or {}).items()
            if isinstance(t, str) and len(t) <= rt._MAX_FILE_BUDGET and rt._wanted(r, True)}


_BACKEND_LANGS = {"Python", "C#", "TypeScript", "JavaScript", "Go", "Java", "PHP", "Ruby", "Kotlin", "Rust", "Elixir"}


def sibling_ok(meta) -> bool:
    """PURE. A sibling codebase worth reading for existing flows: a back-end language, under 300 MB."""
    if not isinstance(meta, dict):
        return False
    return int(meta.get("size") or 0) <= 300_000 and (meta.get("language") or "") in _BACKEND_LANGS


def tenant_rows(tenant: str, have: dict, cap: int = 4) -> dict:
    """{project_id: row} of the tenant's other codebases (not already loaded, one per repo, max cap)."""
    import db  # noqa: PLC0415
    from v2.contracts import route_truth as rt  # noqa: PLC0415
    try:
        rs = db.fetch_all("SELECT id, name, tenant_id, repos, default_branch FROM projects WHERE tenant_id = %s "
                          "ORDER BY id", (tenant,)) or []
    except Exception as e:  # noqa: BLE001
        _log.debug("review_rules.tenant_rows_failed", error=type(e).__name__)
        return {}
    seen = {rt._repo_of(r) for r in (have or {}).values()}
    out: dict = {}
    for r in rs:
        repo = rt._repo_of(dict(r))
        if r["id"] in (have or {}) or not repo or repo in seen:
            continue
        seen.add(repo)
        out[r["id"]] = dict(r)
        if len(out) >= cap:
            break
    return out


def step_texts(todo: dict, discovery: dict) -> list:
    """PURE. The step's own text + the discovery items it covers (inventory notes and
    the plan items that share their evidence files)."""
    d = _j(todo.get("data"), {}) or {}
    texts = [todo.get("description") or "", d.get("done_when") or "", d.get("acceptance_check") or "",
             d.get("title") or ""]
    disc = _j(discovery, {}) or {}
    blob = json.dumps(disc, ensure_ascii=False, default=str)
    covers = set(d.get("covers") or [])
    inv_files: set = set()

    def walk(x):
        if isinstance(x, dict):
            if x.get("id") in covers and ("notes" in x or "component" in x):
                texts.append(str(x.get("notes") or ""))
                inv_files.update(str(f) for f in x.get("evidence") or [])
            for v in x.values():
                walk(v)
        elif isinstance(x, list):
            for v in x:
                walk(v)
        elif isinstance(x, str) and x.strip().startswith(("{", "[")) and "acceptance_check" in x:
            walk(_j(x, None))
    walk(disc)

    def walk_plan(x):
        if isinstance(x, dict):
            if "acceptance_check" in x and "files_hint" in x:
                if inv_files & {str(f) for f in x.get("files_hint") or []}:
                    texts.extend([str(x.get("title") or ""), str(x.get("acceptance_check") or "")])
            for v in x.values():
                walk_plan(v)
        elif isinstance(x, list):
            for v in x:
                walk_plan(v)
        elif isinstance(x, str) and "files_hint" in x and x.strip().startswith(("{", "[")):
            walk_plan(_j(x, None))
    if inv_files and "files_hint" in blob:
        walk_plan(disc)
    return [t for t in texts if t and t.strip()]


async def evaluate_spec(spec_id: str, *, write: bool = False, token_for=None, heads: Optional[dict] = None) -> dict:
    """{"findings": [...], "by_project": {pid: [...]}, "heads": {pid: sha}}. Never raises."""
    t0 = time.time()
    out: dict = {"spec_id": spec_id, "findings": [], "by_project": {}, "heads": {}, "errors": []}
    try:
        import db  # noqa: PLC0415
        from v2 import spec_review_rules as rr  # noqa: PLC0415
        from v2.contracts import auth_scheme as _as  # noqa: PLC0415
        from v2.contracts import route_auth as _ra  # noqa: PLC0415
        from v2.contracts import route_truth as rt  # noqa: PLC0415
        if token_for is None:
            from v2.epics.merge_watch import _token_for as token_for  # noqa: PLC0415
        spec = db.fetch_one("SELECT id, tenant_id, analysis, contracts, discovery FROM specs WHERE id = %s",
                            (spec_id,)) or {}
        tenant = str(spec.get("tenant_id") or "")
        an = _j(spec.get("analysis"), {}) or {}
        contracts = _j(spec.get("contracts"), []) or []
        todos = db.fetch_all("SELECT id, order_idx, description, data, project_ids, commit_sha FROM todos "
                             "WHERE spec_id = %s ORDER BY order_idx", (spec_id,)) or []
        prs = {p.get("project_id"): p for p in ((an.get("success_gate") or {}).get("prs") or []) if p.get("project_id")}
        rows = await asyncio.to_thread(rt._project_rows, spec_id, list(prs))
        core = set(rows)          # the spec's codebases (+ initiative siblings): the only ones the auth check reads
        rows = {**rows, **await asyncio.to_thread(tenant_rows, tenant, rows)}
        repo_of = {pid: rt._repo_of(r) for pid, r in rows.items()}
        files: dict = {}
        pr_meta: dict = {}
        for pid, row in rows.items():
            repo = repo_of.get(pid)
            if not repo:
                continue
            tok = await asyncio.to_thread(token_for, repo) or ""
            pr = prs.get(pid) or {}
            num = re.search(r"/pull/(\d+)", str(pr.get("url") or ""))
            ref = (heads or {}).get(pid) or ""
            if num and not ref:
                pj = await asyncio.to_thread(_gh_json, f"https://api.github.com/repos/{repo}/pulls/{num.group(1)}", tok)
                ref = ((pj or {}).get("head") or {}).get("sha") or pr.get("head") or ""
            ref = ref or row.get("default_branch") or "main"
            if pid not in prs and not sibling_ok(await asyncio.to_thread(_gh_json, f"https://api.github.com/repos/{repo}",
                                                                         tok)):
                continue          # a huge or front-end-only sibling: not where a create flow lives, too slow to read
            try:
                fs = await asyncio.to_thread(_repo_files, repo, ref, tok, 150.0 if pid in prs else 60.0)
            except Exception as e:  # noqa: BLE001 — a sibling that cannot be read is skipped, never the run
                if pid in prs:
                    raise
                _log.info("review_rules.sibling_unreadable", repo=repo, error=type(e).__name__)
                continue
            files[pid] = fs
            if num:
                out["heads"][pid] = ref
                pf = await asyncio.to_thread(_gh_json, f"https://api.github.com/repos/{repo}/pulls/{num.group(1)}/files",
                                             tok, {"per_page": 100}) or []
                pr_meta[pid] = {"repo": repo, "token": tok, "num": num.group(1),
                                "changed": {f["filename"] for f in pf if isinstance(f, dict)},
                                "added": {f["filename"]: added_lines(f.get("patch") or "") for f in pf
                                          if isinstance(f, dict) and f.get("patch")}}
        findings: list = []
        # 1. auth contract — route_truth on the same files (no cache, nothing posted)
        if _as.enabled(tenant):
            facts = {repo_of[p]: await asyncio.to_thread(rt.extract_facts, hot_path_files(f))
                     for p, f in files.items() if f and p in core}
            focus = {repo_of[p] for p in pr_meta}
            changed = {repo_of[p]: m["changed"] for p, m in pr_meta.items()}
            res = rt.judge(facts, focus, {repo_of[p]: (rows[p].get("name") or "") for p in rows}, changed)
            pid_of = {v: k for k, v in repo_of.items()}
            for v in res.get("violations") or []:
                if not str(v.get("why") or "").startswith("auth doesn't match"):
                    continue
                f = {"rule": "auth_contract", "severity": "blocker", "file": v.get("file"), "line": v.get("line"),
                     "route": f"{v.get('method')} {v.get('path')}",
                     "consumer": pid_of.get(v.get("consumer")), "producer": pid_of.get(v.get("producer")),
                     "problem": (f"{rt._short(v.get('consumer'))} calls {v.get('method')} {v.get('path')} on "
                                 f"{rt._short(v.get('producer'))}: {v.get('why')}."),
                     "fix": "Make the route accept the credential the caller sends, or make the caller send the one "
                            "the route requires — follow what the spec step asked for."}
                findings.append(f)
        disc = spec.get("discovery")
        for t in todos:
            pids = _j(t.get("project_ids"), []) or []
            pid = pids[0] if pids else ""
            if pid not in files:
                continue
            texts = step_texts(t, disc)
            if not rr.security_requirements(texts):
                continue
            changed = None
            m = pr_meta.get(pid)
            if t.get("commit_sha") and m:
                cj = await asyncio.to_thread(_gh_json, f"https://api.github.com/repos/{m['repo']}/commits/"
                                             f"{t['commit_sha']}", m["token"])
                changed = {f["filename"] for f in (cj or {}).get("files") or []} or None
            if changed is None and m:
                jev = an.get(f"jev:exec:{t['id']}") or {}
                hs = ((jev.get("saw") or {}).get("files_head") or [])
                changed = set(hs) or m["changed"]
            for f in rr.step_security(int(t.get("order_idx") or 0) + 1, texts,
                                      _as.route_auth_of(files[pid]), changed):
                findings.append({**f, "project": pid})
        tl = [{"idx": int(t.get("order_idx") or 0), "title": (_j(t.get("data"), {}) or {}).get("title"),
               "description": t.get("description"), "done_when": (_j(t.get("data"), {}) or {}).get("done_when")}
              for t in todos]
        pidx = {int(t.get("order_idx") or 0): ((_j(t.get("project_ids"), []) or [""])[0]) for t in todos}
        for f in rr.data_grounding(tl, contracts):
            c = next((c for c in contracts if c.get("id") == f.get("contract")), {})
            f["producer"] = pidx.get((c.get("producer") or {}).get("todo_idx"))
            f["consumers"] = [pidx.get(x.get("todo_idx")) for x in c.get("consumers") or []]
            prod = f.get("producer")
            if prod in pr_meta and len(pr_meta) > 1:
                f["code_checked"] = True
                ev = rr.grounding_in_code(f, pr_meta[prod]["added"],
                                          {repo_of[p]: m["added"] for p, m in pr_meta.items() if p != prod})
                if ev:          # the PRs feed the records into the AI: the plan gap is closed in code
                    out.setdefault("resolved", []).append({"rule": f["rule"], "route": f.get("route"),
                                                           "evidence": ev})
                    continue
            findings.append(f)
        everything = {repo_of[p]: f for p, f in files.items() if f}
        chg = {repo_of[p]: m["added"] for p, m in pr_meta.items()}
        pid_of = {v: k for k, v in repo_of.items()}
        for f in rr.duplicate_creators(chg, everything, reasons=True):
            findings.append({**f, "project": pid_of.get(f.get("repo"))})
        fronts = [p for p in pr_meta if _ra.browser_repo(files.get(p) or {})]
        backs = [p for p in pr_meta if p not in fronts]
        back_files = {r: t for p in backs for r, t in (files.get(p) or {}).items()}
        back_changed = set().union(*[pr_meta[p]["changed"] for p in backs]) if backs else set()
        for p in fronts:
            for f in rr.picker_source_mismatch(files[p], pr_meta[p]["changed"], back_files, back_changed):
                cap = f["field"][:1].upper() + f["field"][1:]
                also = [b for b in backs if any(f["field"] in (files[b].get(r) or "") or cap in (files[b].get(r) or "")
                                                for r in pr_meta[b]["changed"])]
                findings.append({**f, "project": p, "also": also})
        out["findings"] = findings
        for f in findings:
            for p in {f.get("project"), f.get("producer"), f.get("consumer"), *(f.get("consumers") or []),
                      *(f.get("also") or [])} - {None, ""}:
                out["by_project"].setdefault(p, []).append(f)
        out["ms"] = int((time.time() - t0) * 1000)
        _log.info("review_rules.evaluated", spec_id=spec_id[:24], findings=len(findings),
                  rules=sorted({f["rule"] for f in findings}), ms=out["ms"])
        if write:
            from v2.spec import update_spec  # noqa: PLC0415
            update_spec(spec_id, analysis={"review_rules": {"at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                                                            "heads": out["heads"],
                                                            "findings": findings[:40]}})
        return out
    except Exception as e:  # noqa: BLE001
        _log.warning("review_rules.evaluate_failed", spec_id=(spec_id or "")[:24],
                     error=f"{type(e).__name__}: {str(e)[:200]}")
        out["errors"].append(f"{type(e).__name__}: {str(e)[:200]}")
        return out


__all__ = ["evaluate_spec", "added_lines", "step_texts", "tenant_rows", "sibling_ok", "hot_path_files"]
