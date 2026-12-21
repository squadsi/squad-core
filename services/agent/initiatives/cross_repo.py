"""initiatives/cross_repo.py — a project step looks in the project's OTHER repos
before it asks a person about code.

Incident 2026-11-01 (Alex, ini_677e5dfb8a, step es94 «Wire every Magic Block
capability in the editor…», repo Acme Main App): the planner parked three
times on «what is the exact field name and approved value for capability type in
the new generate request in V1? I can't see V1 code from here». The answer lives
in the Backend V1 repo of the SAME project (default branch newversion), which the
step could not read: its file tools only reach its own repo. The owner was asked
a code fact Squad can read itself.

  siblings(tenant, project_id, question)   the other projects of the step's
        workspace (those the question names first), each repo pinned at its REAL
        default branch (workspace/branch_resolver), read through a private
        read-only mirror ('xrepo_<project>') — never the clone a running step
        of that project works in.
  lookup(...)   Squad's own analyzer (run_unified_analysis, read-only pass) on
        each sibling with the question; an answer counts only when every quoted
        line is really in the file (no invented evidence). Never raises.
  note(res)     the grounding note the parked planner resumes with.
  searched_line(res, lang)   what was searched — appended to a question that
        still has to go to a person.

. SQ_XREPO_MAX_REPOS (3) caps the repos read per
question, xrepo-rounds (12) the analyzer rounds per repo.
"""
from __future__ import annotations

import asyncio
import json
import os
import re
from typing import Any, Optional

from observability.logging import get_logger

log = get_logger(__name__)

MIRROR_PREFIX = "xrepo_"
_JSON_TAG = "XREPO_JSON:"


def enabled() -> bool:
    return True


def _int_env(name: str, default: int, lo: int, hi: int) -> int:
    try:
        return max(lo, min(int(os.getenv(name, str(default))), hi))
    except ValueError as e:
        log.debug("xrepo_bad_env", name=name, error=str(e)[:80])
        return default


def _load(v: Any) -> Any:
    if isinstance(v, str):
        try:
            return json.loads(v)
        except ValueError as e:
            log.debug("xrepo_bad_json", error=str(e)[:80])
            return {}
    return v or {}


def _slug(info: Any) -> str:
    if isinstance(info, dict):
        info = info.get("url") or info.get("full_repo") or ""
    s = str(info or "").strip()
    s = re.sub(r"^https?://github\.com/", "", s).removesuffix(".git").strip("/")
    return s


# ── which repos ─────────────────────────────────────────────────────────

def _words(name: str) -> set:
    return {w.lower() for w in re.findall(r"[A-Za-z0-9]{2,}", name or "")}


def rank(projects: list, current_id: str, question: str) -> list:
    """PURE: the other projects, those the question names first (a project-name
    word no other project of the workspace shares, or a repo alias)."""
    others = [p for p in projects if p.get("id") != current_id]
    count: dict = {}
    for p in projects:
        for w in _words(p.get("name") or ""):
            count[w] = count.get(w, 0) + 1
    q = (question or "").lower()

    def named(p: dict) -> bool:
        keys = {w for w in _words(p.get("name") or "") if count.get(w, 0) == 1}
        keys |= {str(a).lower() for a in (_load(p.get("repos")) or {}) if len(str(a)) >= 2}
        return any(re.search(r"(?<![a-z0-9])" + re.escape(k) + r"(?![a-z0-9])", q) for k in keys)

    return sorted(others, key=lambda p: (0 if named(p) else 1, str(p.get("name") or "")))


def _workspace_rows(tenant_id: str, project_id: str) -> tuple:
    import db  # noqa: PLC0415
    cur = db.fetch_one("SELECT workspace_id FROM projects WHERE id = %s AND tenant_id = %s",
                       (project_id, tenant_id)) or {}
    ws = cur.get("workspace_id")
    if not ws:
        return "", []
    rows = db.fetch_all("SELECT id, name, repos, default_branch, workspace_id FROM projects "
                        "WHERE tenant_id = %s AND workspace_id = %s ORDER BY name",
                        (tenant_id, ws)) or []
    return ws, [dict(r) for r in rows]


def resolve(p: dict, ws: str = "") -> Optional[dict]:
    """One project row → {id, name, workspace_id, repos: {alias: {url, branch}}}
    with each repo pinned at its REAL default branch; None without a repo."""
    from workspace import branch_resolver  # noqa: PLC0415
    repos = {}
    for alias, info in (_load(p.get("repos")) or {}).items():
        slug = _slug(info)
        if not slug:
            continue
        br = branch_resolver.resolve_clone_branch(slug, p.get("default_branch"),
                                                  project_id=p["id"], site="xrepo")
        repos[alias] = {"url": slug, "branch": br}
    if not repos:
        return None
    return {"id": p["id"], "name": p.get("name") or p["id"],
            "workspace_id": p.get("workspace_id") or ws, "repos": repos}


def siblings(tenant_id: str, project_id: str, question: str = "", cap: Optional[int] = None) -> list:
    """[{id, name, workspace_id, repos: {alias: {url, branch}}}] — the other
    projects of the step's workspace, ranked, capped (SQ_XREPO_MAX_REPOS unless
    `cap` is given). [] when unknown."""
    ws, rows = _workspace_rows(tenant_id, project_id)
    if not ws:
        return []
    cap = cap if cap is not None else _int_env("SQ_XREPO_MAX_REPOS", 3, 1, 8)
    out = []
    for p in rank(rows, project_id, question)[:cap]:
        s = resolve(p, ws)
        if s:
            out.append(s)
    return out


def catalog(tenant_id: str, project_id: str, question: str = "") -> list:
    """EVERY other project of the step's workspace — [{id, name, workspace_id,
    default_branch, repos: {alias: slug}}], ranked on `question` (order only,
    never a cap), branches NOT resolved (no GitHub call; resolve() on use).
    [] when unknown. xrepo-all-siblings (verifyfix 2026-11-12): the read tools
    reach any registered project, never «unknown project» for one of them."""
    ws, rows = _workspace_rows(tenant_id, project_id)
    if not ws:
        return []
    out = []
    for p in rank(rows, project_id, question):
        repos = {a: _slug(i) for a, i in (_load(p.get("repos")) or {}).items() if _slug(i)}
        if repos:
            out.append({"id": p["id"], "name": p.get("name") or p["id"], "workspace_id": p.get("workspace_id") or ws,
                        "default_branch": p.get("default_branch") or "", "repos": repos, "_row": p})
    return out


def mirror(tenant_id: str, sib: dict):
    """The read-only mirror manager of a sibling project (its own clone dir)."""
    from workspace.local_repo import get_manager  # noqa: PLC0415
    return get_manager(MIRROR_PREFIX + sib["id"], sib["repos"], "", tenant_id=tenant_id)


# ── the answer ──────────────────────────────────────────────────────────

def earlier_steps(tenant_id: str, initiative_id: str) -> dict:
    """{repo (project) name: [«title» (PR urls)]} — the project's merged steps."""
    import db  # noqa: PLC0415
    out: dict = {}
    if not initiative_id:
        return out
    for r in db.fetch_all(
            "SELECT es.repo, es.title, es.pr_urls FROM epic_specs es JOIN epics e ON e.id = es.epic_id "
            "WHERE e.tenant_id = %s AND e.initiative_id = %s AND es.status = 'merged' ORDER BY es.id",
            (tenant_id, initiative_id)) or []:
        prs = _load(r.get("pr_urls")) or []
        out.setdefault(str(r.get("repo") or ""), []).append(
            f"«{str(r.get('title') or '')[:160]}»" + (f" ({', '.join(map(str, prs[:3]))})" if prs else ""))
    return out


def task_text(question: str, *, sib: dict, asking_project: str, step_title: str,
              earlier: Optional[list] = None) -> str:
    where = ", ".join(f"{a} @ {r['branch']}" for a, r in sib["repos"].items())
    done = ("Earlier steps of this same project already changed THIS repo (merged): "
            + "; ".join(earlier[-6:]) + ". Start from what they added (get_recent_commits / "
            "get_diff / the files they touched).\n") if earlier else ""
    return (
        "READ-ONLY CODE LOOKUP — change nothing, plan nothing.\n"
        f"A teammate working on the step «{step_title}» in another repo of the same "
        f"project ({asking_project}) asked a question about code that may live in THIS "
        f"repo ({sib['name']}: {where}):\n«{question}»\n\n{done}"
        "Find the answer in this repo's code: search, then read the files. Answer with "
        "the exact identifiers / field names / values as written in the code. Never guess.\n"
        f"End your reply with ONE line:\n{_JSON_TAG} "
        '{"found": true|false, "answer": "<short exact answer>", "evidence": '
        '[{"repo": "<alias>", "file": "<path>", "line": <n>, "quote": "<the exact line '
        'from the file>"}]}\n'
        "found=false when this repo does not contain it."
    )


def parse(text: str) -> dict:
    """PURE: the XREPO_JSON trailer (the last one), {} when absent / malformed."""
    i = (text or "").rfind(_JSON_TAG)
    if i < 0:
        return {}
    raw = text[i + len(_JSON_TAG):].strip()
    j = raw.find("{")
    if j < 0:
        return {}
    try:
        obj, _ = json.JSONDecoder().raw_decode(raw[j:])
    except ValueError as e:
        log.debug("xrepo_parse_failed", error=str(e)[:120])
        return {}
    return obj if isinstance(obj, dict) else {}


def _norm(s: Any) -> str:
    return re.sub(r"\s+", " ", str(s or "")).strip()


def _line_no(v: Any) -> int:
    return int(v) if isinstance(v, int) or str(v or "").isdigit() else 0


def verify(evidence: list, read) -> list:
    """PURE-ish: only the evidence whose quote is really in the file.
    read(alias, path) -> file text (raises when missing)."""
    out = []
    for e in evidence or []:
        if not isinstance(e, dict) or not e.get("file") or len(_norm(e.get("quote"))) < 3:
            continue
        try:
            body = read(str(e.get("repo") or ""), str(e["file"]))
        except Exception as err:  # noqa: BLE001 — a missing / unreadable file is no evidence
            log.info("xrepo_evidence_unreadable", file=str(e.get("file"))[:160],
                     error=type(err).__name__)
            continue
        if _norm(e["quote"]) in _norm(body):
            out.append({"repo": str(e.get("repo") or ""), "file": str(e["file"])[:300],
                        "line": _line_no(e.get("line")), "quote": _norm(e["quote"])[:300]})
    return out


async def _one(tenant_id: str, sib: dict, question: str, *, asking_project: str,
               step_title: str, earlier: Optional[list] = None) -> dict:
    from v2.agents.unified import run_unified_analysis  # noqa: PLC0415
    res = await run_unified_analysis(
        task=task_text(question, sib=sib, asking_project=asking_project, step_title=step_title,
                       earlier=earlier),
        project_id=MIRROR_PREFIX + sib["id"],
        project={"repos": sib["repos"], "workspace_id": sib["workspace_id"], "xrepo_mirror": True},
        tenant_id=tenant_id, task_type="analysis",
        max_rounds=12,
        session_id=f"xrepo:{sib['id']}")
    got = parse(getattr(res, "analysis", "") or "")
    mgr = mirror(tenant_id, sib)
    first = next(iter(sib["repos"]))

    def read(alias: str, path: str) -> str:
        return mgr.read_file(alias if alias in sib["repos"] else first, path)

    ev = await asyncio.to_thread(verify, got.get("evidence") or [], read)
    for e in ev:
        e["repo"] = e["repo"] if e["repo"] in sib["repos"] else first
        e.update(project=sib["name"], branch=sib["repos"][e["repo"]]["branch"])
    return {"project": sib["name"],
            "found": bool(got.get("found") and ev and str(got.get("answer") or "").strip()),
            "answer": str(got.get("answer") or "").strip()[:1500], "evidence": ev[:6],
            "claimed": bool(got.get("found")), "ok": bool(getattr(res, "ok", False)),
            "error": str(getattr(res, "error", "") or "")[:200]}


async def lookup(tenant_id: str, *, project_id: str, question: str, asking_project: str = "",
                 step_title: str = "", sibs: Optional[list] = None,
                 initiative_id: str = "") -> dict:
    """{found, answer, evidence[], searched[], per[], findings[], project} — never
    raises. findings = what each searched repo verifiably showed (also 'not here,
    the request has only these fields' — the asking planner needs that too)."""
    out: dict = {"found": False, "answer": "", "evidence": [], "searched": [], "per": [],
                 "findings": []}
    if not question:
        return out
    try:
        if sibs is None:
            sibs = await asyncio.to_thread(siblings, tenant_id, project_id, question)
        earlier = await asyncio.to_thread(earlier_steps, tenant_id, initiative_id) \
            if initiative_id else {}
    except Exception as e:  # noqa: BLE001
        log.warning("xrepo_siblings_failed", error=f"{type(e).__name__}: {str(e)[:200]}")
        return out
    for sib in sibs:          # named repos first; stop at the first verified answer
        out["searched"] += [{"project": sib["name"], "repo": a, "branch": r["branch"]}
                            for a, r in sib["repos"].items()]
        try:
            one = await _one(tenant_id, sib, question, asking_project=asking_project,
                             step_title=step_title, earlier=earlier.get(sib["name"]))
        except Exception as e:  # noqa: BLE001 — one repo never blocks the others
            log.warning("xrepo_lookup_repo_failed", project=sib.get("id"),
                        error=f"{type(e).__name__}: {str(e)[:200]}")
            out["per"].append({"project": sib["name"], "found": False, "error": type(e).__name__})
            continue
        out["per"].append({k: one[k] for k in ("project", "found", "claimed", "ok", "error")})
        if one["evidence"] and one["answer"]:
            out["findings"].append({k: one[k] for k in ("project", "found", "answer", "evidence")})
        if one["found"]:
            out.update(found=True, answer=one["answer"], evidence=one["evidence"],
                       project=one["project"])
            break
    log.info("xrepo_lookup_done", project_id=project_id, found=out["found"],
             searched=len(out["searched"]), per=[(p["project"], p["found"]) for p in out["per"]])
    return out


def _ev_lines(evidence: list) -> str:
    return "\n".join(f"- {e['project']} ({e['repo']} @ {e['branch']}) {e['file']}"
                     + (f":{e['line']}" if e.get("line") else "") + f": «{e['quote']}»"
                     for e in evidence or [])


def note(res: dict) -> str:
    """The grounding note the parked planner resumes with."""
    also = "".join(f"\nAlso checked {f['project']}: {f['answer']}\n{_ev_lines(f['evidence'])}"
                   for f in res.get("findings") or [] if f.get("project") != res.get("project"))
    return (
        "[Squad note, not from the customer] Squad looked your question up in the OTHER "
        f"repos of this project and found the answer in {res.get('project') or 'a sibling repo'}"
        f" (read-only, its default branch):\n{res.get('answer')}\nEvidence (verified lines):\n"
        f"{_ev_lines(res.get('evidence'))}{also}\n"
        "Use exactly these names / values; do not invent new ones and do not ask the "
        "customer about it again. To read more of that repo use read_project_repo_file / "
        "search_project_repo. Change only THIS step's repo."
    )


def searched_line(res: dict, lang: str = "en") -> str:
    where = ", ".join(f"{s['project']} ({s['repo']} @ {s['branch']})"
                      for s in res.get("searched") or [])
    if not where:
        return ""
    if (lang or "en").startswith("ar"):
        return f"\n\n🔎 دوّرت قبل ما إسألك بكود: {where} — وما لقيت الجواب."
    return f"\n\n🔎 Before asking, Squad searched the code of: {where} — the answer is not there."
