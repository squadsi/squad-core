"""initiatives/greenfield.py — Projects Phase 5: brand-new ("new") projects
end to end (R1.5, R9.4).

Owner decision 2026-10-26: the CUSTOMER creates the empty repo. Squad
never creates repositories in a customer's account (the GitHub App has no
Administration permission, by design) and never touches a customer repo
outside the normal spec -> PR pipeline started by a real user's approved plan.

  * repo facts        repo_facts(full) — GitHub GET only: exists / empty (no
                      commit, or only README / LICENSE / .gitignore) / has a
                      base branch. classify_root() is pure.
  * waiting for repo  a NEW project whose sheet is approved but that has no
                      target repo does NOT draft a plan (the plan would land on
                      some unrelated repo). Instead: charter_json["greenfield"]
                      = {status: waiting, slug, since, ...} and the durable job
                      "initiative.repo_wait" (self-rescheduling, <= WAIT_MAX_H):
                        1st run -> the "Create an empty repo" card to the A
                        (deep link .../repositories/new?name=<slug>&visibility=
                        private, the App installation link when it does not
                        cover every repo, "I created it — check again");
                        every run -> look for the repo through the tenant's
                        own App installation(s).
                      The GitHub App webhook (installation_repositories added /
                      repository created) and the check-again button look at once.
  * connect           connect() — the SAME path as the dashboard's add-project
                      (admin.commands.add_project: projects row + memberships)
                      + atlas indexing (enqueue_indexing) + link as the
                      project's target repo + continue: planning -> the plan
                      draft is enqueued (kickoff still open -> it continues and
                      the plan follows the sheet approval as usual).
  * empty guard       an inventory over target repos that are all empty is
                      skipped: kind -> new (decision 'kind_change', source
                      auto_empty_repo), status -> planning (empty_guard).
  * foundation        plan_block() / clashes(): the first milestone of a new
                      build is the scaffold (initiatives/plan.FOUNDATION_RULES)
                      and the names already used by the context repos (routes,
                      endpoints, tables) are listed before planning.

(feature_flags user > tenant > global, then env):
on | off. Unset -> on exactly where projects is "on" (internal, Acme,
Example today); shadow tenants keep today's behaviour.
"""
from __future__ import annotations

import asyncio
import os
import re
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Optional
from urllib.parse import quote

from initiatives import flag, threads
from observability.logging import get_logger

log = get_logger(__name__)

JOB_WAIT = "initiative.repo_wait"
CARD_KIND = "repo_create"
STATE_KEY = "greenfield"
WAIT_MAX_H = 72
FAST_POLLS = 15            # every 2 min for the first ~30 min ...
FAST_S, SLOW_S = 120, 900  # ... then every 15 min
_TRIVIAL_ROOT = re.compile(r"^(readme(\.[a-z0-9]+)?|licen[cs]e(\.[a-z0-9]+)?|\.gitignore|"
                           r"\.gitattributes|\.editorconfig|code_of_conduct\.md|"
                           r"contributing\.md|security\.md)$", re.I)
_FACTS_TTL_S = 90
_facts_cache: dict = {}
_inst_cache: dict = {}
_GH = "https://api.github.com"


def _t(en: str, ar: str, lang: str) -> str:
    return ar if (lang or "en").startswith("ar") else en


# ── flag ─────────────────────────────────────────────────────────────────

def enabled(tenant_id: str, user_id: str = "") -> bool:
    """projects-greenfield resolved; unset -> projects == on. Never raises."""
    if not tenant_id:
        return False
    raw = ""
    try:
        raw = ""
    except Exception as e:  # flag store down -> env
        log.debug("greenfield_flag_read_failed", error=repr(e))
    raw = (raw or "" or "").strip().lower()
    if raw in ("on", "true", "1", "yes"):
        return flag.is_active(tenant_id)
    if raw in ("off", "false", "0", "no"):
        return False
    return flag.is_on(tenant_id)


def live(tenant_id: str, user_id: str) -> bool:
    return enabled(tenant_id, user_id) and flag.user_live(tenant_id, user_id)


# ── pure helpers ─────────────────────────────────────────────────────────

def slugify(name: str, fallback: str = "new-project") -> str:
    """'Notes Export (v2)!' -> 'notes-export-v2'. Non-latin names -> fallback. Pure."""
    s = re.sub(r"[^a-z0-9]+", "-", (name or "").lower()).strip("-")
    s = re.sub(r"-{2,}", "-", s)[:60].strip("-")
    return s or fallback


def new_repo_url(owner: str, account_type: str, slug: str) -> str:
    """GitHub's 'new repository' page, pre-filled. Pure."""
    q = f"name={quote(slug, safe='')}&visibility=private"
    if owner and (account_type or "").lower() != "user":
        return f"https://github.com/organizations/{quote(owner, safe='')}/repositories/new?{q}"
    if owner:
        return f"https://github.com/new?{q}&owner={quote(owner, safe='')}"
    return f"https://github.com/new?{q}"


def settings_url(owner: str, account_type: str, installation_id: Any) -> str:
    """Where the customer changes which repos the Squad App sees. Pure."""
    if not installation_id:
        return ""
    if owner and (account_type or "").lower() != "user":
        return (f"https://github.com/organizations/{quote(owner, safe='')}/settings/"
                f"installations/{int(installation_id)}")
    return f"https://github.com/settings/installations/{int(installation_id)}"


def classify_root(names: list) -> str:
    """Root entries of a repo -> 'empty' (nothing, or only README / LICENSE /
    .gitignore ...) or 'code'. Pure."""
    real = [n for n in (names or []) if n and not _TRIVIAL_ROOT.match(str(n).strip())]
    return "code" if real else "empty"


def portal_url() -> str:
    return __import__("branding").admin_url()


# ── GitHub reads (GET only) ──────────────────────────────────────────────

async def _get(url: str, token: str, params: Optional[dict] = None):
    import httpx  # noqa: PLC0415
    async with httpx.AsyncClient(timeout=8) as client:
        return await client.get(url, params=params, headers={
            "Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28"})


def installations(tenant_id: str) -> list[dict]:
    """The tenant's own GitHub App installations: [{installation_id, owner,
    owner_l, type}]. Never raises."""
    try:
        from api.github_app import _get_installations, _installation_account_login  # noqa: PLC0415
        out = []
        for inst in _get_installations(tenant_id) or []:
            if not isinstance(inst, dict) or not inst.get("installation_id"):
                continue
            acct = inst.get("account") if isinstance(inst.get("account"), dict) else {}
            owner = (acct.get("login") or inst.get("account_login") or "").strip()
            out.append({"installation_id": int(inst["installation_id"]),
                        "owner": owner, "owner_l": _installation_account_login(inst),
                        "type": (inst.get("account_type") or acct.get("type") or "").strip()})
        return out
    except Exception as e:
        log.warning("greenfield_installations_failed", tenant_id=tenant_id, error=str(e)[:200])
        return []


async def installation_info(inst: dict) -> dict:
    """+ repository_selection ('all' | 'selected' | '') and the settings link
    (GET /app/installations/{id}, cached 10 min). Never raises."""
    iid = int(inst.get("installation_id") or 0)
    hit = _inst_cache.get(iid)
    if hit and time.monotonic() - hit[0] < 600:
        return {**inst, **hit[1]}
    extra = {"selection": "", "settings_url": settings_url(inst.get("owner") or "",
                                                           inst.get("type") or "", iid)}
    try:
        from api.github_app import _fetch_installation  # noqa: PLC0415
        data = await asyncio.wait_for(_fetch_installation(iid), 10)
        extra["selection"] = str(data.get("repository_selection") or "")
        if data.get("html_url"):
            extra["settings_url"] = str(data["html_url"])
        acct = data.get("account") or {}
        if acct.get("type") and not inst.get("type"):
            extra["type"] = acct["type"]
        _inst_cache[iid] = (time.monotonic(), extra)
    except Exception as e:
        log.info("greenfield_installation_info_failed", installation_id=iid, error=str(e)[:160])
    return {**inst, **extra}


async def _token(tenant_id: str, owner: str) -> str:
    owner_l = (owner or "").lower()
    for inst in installations(tenant_id) if tenant_id else []:
        if inst["owner_l"] == owner_l:
            try:
                from api.github_app import get_installation_token  # noqa: PLC0415
                return await asyncio.wait_for(get_installation_token(inst["installation_id"]), 10)
            except Exception as e:
                log.info("greenfield_token_failed", error=str(e)[:160])
    if tenant_id:
        return ""   # never read through another tenant's installation
    try:
        from identity.github_token import get_github_token_for_repo  # noqa: PLC0415
        return await asyncio.wait_for(asyncio.to_thread(get_github_token_for_repo,
                                                        f"{owner}/x"), 10) or ""
    except Exception as e:
        log.info("greenfield_token_fallback_failed", error=str(e)[:160])
        return ""


async def repo_facts(full: str, *, tenant_id: str = "", fresh: bool = False) -> dict:
    """{known, exists, empty, has_base, size, default_branch, private, full}
    for 'Owner/name'. known=False when GitHub could not be asked. GET only;
    cached _FACTS_TTL_S. Never raises."""
    full = (full or "").strip().strip("/")
    out = {"known": False, "exists": False, "empty": False, "has_base": False, "size": None,
           "default_branch": "", "private": None, "full": full}
    if "/" not in full:
        return out
    hit = _facts_cache.get((tenant_id or "", full.lower()))  # per tenant: facts come from ITS token
    if hit and not fresh and time.monotonic() - hit[0] < _FACTS_TTL_S:
        return dict(hit[1])
    try:
        tok = await _token(tenant_id, full.split("/", 1)[0])
        if not tok:
            return out
        r = await _get(f"{_GH}/repos/{full}", tok)
        if r.status_code == 404:
            out.update(known=True)
            return out
        if r.status_code != 200:
            return out
        j = r.json() or {}
        out.update(exists=True, size=int(j.get("size") or 0),
                   default_branch=str(j.get("default_branch") or ""),
                   private=bool(j.get("private")), full=str(j.get("full_name") or full))
        c = await _get(f"{_GH}/repos/{full}/contents/", tok)
        if c.status_code in (404, 409):         # "This repository is empty."
            out.update(known=True, empty=True, has_base=False)
        elif c.status_code == 200:
            body = c.json() or []
            names = [str(x.get("name") or "") for x in body if isinstance(x, dict)]
            out.update(known=True, empty=classify_root(names) == "empty",
                       has_base=bool(out["default_branch"]))
        else:
            return out
        if len(_facts_cache) > 1024:
            _facts_cache.clear()
        _facts_cache[(tenant_id or "", full.lower())] = (time.monotonic(), dict(out))
        return out
    except Exception as e:
        log.info("greenfield_repo_facts_failed", repo=full, error=str(e)[:160])
        return out


async def targets_empty(tenant_id: str, initiative_id: str) -> Optional[bool]:
    """True = every target repo of the project is known to be empty; False =
    one has code; None = no target repos / unknown. Never raises."""
    try:
        from initiatives import store  # noqa: PLC0415
        rows = store.initiative_repos(tenant_id, initiative_id)
        if not rows:
            return None
        by_id = {r["project_id"]: r for r in store.tenant_repos(tenant_id)}
        seen = []
        for row in rows:
            for full in (by_id.get(row["project_id"]) or {}).get("github") or []:
                f = await repo_facts(full, tenant_id=tenant_id)
                if not f["known"] or not f["exists"]:
                    return None
                if not f["empty"]:
                    return False
                seen.append(full)
        return True if seen else None
    except Exception as e:
        log.info("greenfield_targets_empty_failed", initiative_id=initiative_id,
                 error=str(e)[:160])
        return None


# ── state ────────────────────────────────────────────────────────────────

def _cj(ini: dict) -> dict:
    from initiatives import store  # noqa: PLC0415
    cj = ini.get("charter_json")
    return cj if isinstance(cj, dict) else (store._load(cj) or {})


def wait_state(ini: dict) -> dict:
    return dict(_cj(ini or {}).get(STATE_KEY) or {})


def _save(tenant_id: str, iid: str, st: dict) -> None:
    from initiatives import store  # noqa: PLC0415
    store.save_charter_key(tenant_id, iid, STATE_KEY, st)


def waiting(ini: dict) -> bool:
    return (wait_state(ini).get("status") or "") == "waiting"


def needs_repo(tenant_id: str, ini: dict) -> bool:
    """A NEW project with no target repo, where Phase 5 is on."""
    try:
        from initiatives import store  # noqa: PLC0415
        return (ini.get("kind") == "new" and enabled(tenant_id)
                and not store.initiative_repos(tenant_id, ini["id"]))
    except Exception as e:
        log.warning("greenfield_needs_repo_failed", error=str(e)[:200])
        return False


def start_wait(tenant_id: str, ini: dict, *, user_id: str, lang: str = "en") -> dict:
    """Enter 'waiting for the repo' (decide_charter, /project repo). The poll
    job's first run sends the card (unless the caller presents it in chat).
    Idempotent. Never raises."""
    try:
        st = wait_state(ini)
        now = datetime.now(timezone.utc).isoformat()
        restart = st.get("status") != "waiting"
        if restart:
            st = {"status": "waiting", "slug": st.get("slug") or slugify(
                      ini.get("name") or "", f"project-{ini['id'][-6:]}"),
                  "since": now, "by": user_id, "lang": lang or "en", "polls": 0,
                  "card_sent": False, "gen": int(st.get("gen") or 0) + 1}
            _save(tenant_id, ini["id"], st)
            schedule_poll(tenant_id, ini["id"], st, delay_s=0)
        log.info("greenfield_wait_started", tenant_id=tenant_id, initiative_id=ini["id"],
                 slug=st.get("slug"), restart=restart)
        return st
    except Exception as e:
        log.warning("greenfield_wait_start_failed", tenant_id=tenant_id,
                    initiative_id=(ini or {}).get("id"), error=str(e)[:300])
        return {}


def schedule_poll(tenant_id: str, iid: str, st: dict, *, delay_s: float) -> Optional[dict]:
    try:
        from job_queue import durable as dq  # noqa: PLC0415
        n = int(st.get("polls") or 0)
        return dq.enqueue(JOB_WAIT, {"tenant_id": tenant_id, "initiative_id": iid},
                          idempotency_key=f"{JOB_WAIT}:{iid}:{st.get('gen') or 1}:{n}",
                          tenant_id=tenant_id, max_attempts=2, delay_s=delay_s)
    except Exception as e:
        log.warning("greenfield_poll_enqueue_failed", initiative_id=iid, error=str(e)[:200])
        return None


def next_delay(polls: int) -> int:
    return FAST_S if polls < FAST_POLLS else SLOW_S


def expired(st: dict, now: Optional[datetime] = None) -> bool:
    try:
        since = datetime.fromisoformat(str(st.get("since")))
    except (TypeError, ValueError) as e:
        log.debug("greenfield_since_unparsable", error=str(e)[:120])
        return False
    now = now or datetime.now(timezone.utc)
    return now - since > timedelta(hours=WAIT_MAX_H)


# ── finding the new repo ─────────────────────────────────────────────────

def _connected_fulls(tenant_id: str) -> set:
    from initiatives import store  # noqa: PLC0415
    return {g.lower() for r in store.tenant_repos(tenant_id) for g in r.get("github") or []}


def match_new(repos: list[dict], *, slug: str, since: str, connected: set) -> dict:
    """Pure: the installation's repos -> {'repo': full | '', 'by': 'name' |
    'new' | '', 'several': [...]}. The suggested name wins; else exactly ONE
    repo created after the wait started that is not connected to Squad."""
    slug_l = (slug or "").lower()
    for r in repos or []:
        if slug_l and (r.get("name") or "").lower() == slug_l:
            return {"repo": r.get("full_name") or "", "by": "name", "several": []}
    try:
        t0 = datetime.fromisoformat(str(since)) - timedelta(minutes=10)
    except (TypeError, ValueError) as e:
        log.debug("greenfield_since_unparsable", error=str(e)[:120])
        return {"repo": "", "by": "", "several": []}
    fresh = []
    for r in repos or []:
        full = (r.get("full_name") or "")
        if not full or full.lower() in connected:
            continue
        try:
            created = datetime.fromisoformat(str(r.get("created_at")).replace("Z", "+00:00"))
        except (TypeError, ValueError) as e:
            log.debug("greenfield_created_at_unparsable", repo=full, error=str(e)[:120])
            continue
        if created >= t0:
            fresh.append(full)
    if len(fresh) == 1:
        return {"repo": fresh[0], "by": "new", "several": []}
    return {"repo": "", "by": "", "several": fresh[:6]}


async def _installation_repos(inst: dict, cap_pages: int = 3) -> list[dict]:
    try:
        from api.github_app import get_installation_token  # noqa: PLC0415
        tok = await asyncio.wait_for(get_installation_token(inst["installation_id"]), 10)
    except Exception as e:
        log.info("greenfield_inst_token_failed", error=str(e)[:160])
        return []
    out: list[dict] = []
    for page in range(1, cap_pages + 1):
        r = await _get(f"{_GH}/installation/repositories", tok,
                       {"per_page": 100, "page": page})
        if r.status_code != 200:
            break
        batch = (r.json() or {}).get("repositories") or []
        out += [{"full_name": x.get("full_name"), "name": x.get("name"),
                 "created_at": x.get("created_at")} for x in batch if isinstance(x, dict)]
        if len(batch) < 100:
            break
    return out


async def find_repo(tenant_id: str, st: dict) -> dict:
    """Look for the customer's new repo through the tenant's OWN installations.
    {'repo': full|'', 'several': [...], 'no_install': bool}. Never raises."""
    insts = installations(tenant_id)
    if not insts:
        return {"repo": "", "several": [], "no_install": True}
    connected = _connected_fulls(tenant_id)
    slug = st.get("slug") or ""
    several: list = []
    for inst in insts:
        try:
            if slug and inst.get("owner"):
                f = await repo_facts(f"{inst['owner']}/{slug}", tenant_id=tenant_id, fresh=True)
                if f["exists"] and f["full"].lower() not in connected:
                    return {"repo": f["full"], "several": [], "no_install": False}
            m = match_new(await _installation_repos(inst), slug=slug, since=st.get("since") or "",
                          connected=connected)
            if m["repo"] and m["repo"].lower() not in connected:
                return {"repo": m["repo"], "several": [], "no_install": False}
            several += m["several"]
        except Exception as e:
            log.info("greenfield_find_failed", tenant_id=tenant_id, error=str(e)[:200])
    return {"repo": "", "several": several[:6], "no_install": False}


def owner_allowed(tenant_id: str, full: str) -> bool:
    """Only repos owned by an account THIS tenant installed the App on."""
    owner = (full or "").split("/", 1)[0].lower()
    return bool(owner) and "/" in (full or "") and any(
        i["owner_l"] == owner for i in installations(tenant_id))


# ── connecting (the dashboard add-project path) ──────────────────────────

def _workspace_for(tenant_id: str) -> str:
    from initiatives import store  # noqa: PLC0415
    for r in store.tenant_repos(tenant_id):
        if r.get("workspace_id"):
            return r["workspace_id"]
    row = store._db().fetch_one("SELECT id FROM workspaces WHERE tenant_id = %s "
                                "ORDER BY created_at LIMIT 1", (tenant_id,))
    return (row or {}).get("id") or "default"


def _add_project_sync(tenant_id: str, full: str) -> tuple:
    """(project_id, created, error). The dashboard's add-project steps
    (api/admin.api_add_project): duplicate check, plan cap, add_project."""
    import secrets  # noqa: PLC0415

    from identity.resolver import load_json  # noqa: PLC0415
    projects = load_json("projects") or {}
    full_l = full.lower()
    for pid, p in projects.items():
        if p.get("tenant_id") != tenant_id:
            continue
        repos = p.get("repos") if isinstance(p.get("repos"), dict) else {}
        if any(str(v).lower() == full_l for v in repos.values()):
            return pid, False, ""
    try:
        from entitlements import check as _ent_check  # noqa: PLC0415 — codebase cap
        d = _ent_check(tenant_id, "codebases", adding=1)
        if not d.allowed:
            return "", False, f"plan_limit: {d.message}"
    except Exception as e:
        log.info("greenfield_plan_cap_check_failed", error=str(e)[:160])
    from admin.commands import add_project  # noqa: PLC0415
    short = full.split("/", 1)[1]
    taken = {(p.get("name") or "").lower() for p in projects.values()
             if p.get("tenant_id") == tenant_id}
    name = short if short.lower() not in taken else full
    pid = f"proj_{secrets.token_hex(6)}"
    res = add_project(pid, name, {short: full}, [], [], _workspace_for(tenant_id), tenant_id)
    if str(res).startswith("❌"):
        return "", False, str(res)
    return pid, True, ""


async def _index(pid: str) -> bool:
    try:
        from identity.resolver import load_json  # noqa: PLC0415
        from job_queue.enqueue import enqueue_indexing  # noqa: PLC0415
        proj = (load_json("projects") or {}).get(pid) or {}
        await enqueue_indexing(pid, proj, list(proj.get("admins") or []) or
                               ["projects-greenfield"], force_full=False)
        return True
    except Exception as e:
        log.warning("greenfield_index_enqueue_failed", project_id=pid, error=str(e)[:200])
        return False


async def connect(tenant_id: str, ini: dict, full: str, *, by: str, source: str) -> dict:
    """Connect the customer's repo to the workspace, make it the project's
    target, index it, continue the project. {ok, repo, project_id, created,
    error, plan_job, facts, status}. Never raises."""
    from initiatives import store  # noqa: PLC0415
    full = re.sub(r"^(https?://)?(www\.)?github\.com/", "", (full or "").strip(), flags=re.I)
    full = re.sub(r"\.git$", "", full.strip("/"), flags=re.I)
    out: dict = {"ok": False, "repo": full, "project_id": "", "created": False, "error": "",
                 "plan_job": None, "facts": {}, "status": ""}
    if not owner_allowed(tenant_id, full):
        out["error"] = "not_installed"
        return out
    facts = await repo_facts(full, tenant_id=tenant_id, fresh=True)
    out["facts"] = facts
    if facts.get("known") and not facts.get("exists"):
        out["error"] = "not_found"
        return out
    try:
        pid, created, err = await asyncio.to_thread(_add_project_sync, tenant_id,
                                                    facts.get("full") or full)
    except Exception as e:
        log.warning("greenfield_add_project_failed", tenant_id=tenant_id, repo=full,
                    error=str(e)[:300])
        pid, created, err = "", False, "add_failed"
    if not pid:
        out["error"] = err or "add_failed"
        return out
    out.update(project_id=pid, created=created)
    try:
        repo_row = next((r for r in store.tenant_repos(tenant_id) if r["project_id"] == pid),
                        {"project_id": pid, "name": full.split("/", 1)[1]})
        with store._db().get_cursor() as cur:
            store._require(cur, tenant_id, ini["id"])
            store.link_repos(cur, tenant_id=tenant_id, initiative_id=ini["id"],
                             repos=[repo_row], added_by=by or "squad")
            store.insert_decision(
                cur, tenant_id=tenant_id, initiative_id=ini["id"],
                decision_type="repo_connected", title=f"Repo connected: {full}",
                body={"repo": full, "project_id": pid, "created": created, "source": source,
                      "empty": facts.get("empty"), "has_base": facts.get("has_base")},
                source=f"greenfield:{source}", snapshot={"A": by or ""}, status="active",
                decided_by=by or "squad", outcome="connected")
        st = wait_state(store.get(tenant_id, ini["id"]) or ini)
        st.update(status="connected", repo=full, project_id=pid, source=source,
                  connected_at=datetime.now(timezone.utc).isoformat())
        _save(tenant_id, ini["id"], st)
    except Exception as e:
        log.warning("greenfield_link_failed", tenant_id=tenant_id, initiative_id=ini.get("id"),
                    error=str(e)[:300])
        out["error"] = "link_failed"
        return out
    await _index(pid)
    fresh = store.get(tenant_id, ini["id"]) or ini
    out["status"] = fresh.get("status") or ""
    if out["status"] == "planning":
        from initiatives import gates  # noqa: PLC0415
        job = gates.schedule_plan(tenant_id, ini["id"], requested_by=by or "squad",
                                  key=f"repo:{pid}")
        out["plan_job"] = (job or {}).get("id") if isinstance(job, dict) else None
    out["ok"] = True
    log.info("greenfield_repo_connected", tenant_id=tenant_id, initiative_id=ini["id"],
             repo=full, project_id=pid, created=created, source=source,
             plan_job=out["plan_job"], empty=facts.get("empty"))
    return out


def connected_text(ini: dict, res: dict, lang: str) -> str:
    name = ini.get("name") or ini.get("id")
    full = res.get("repo")
    if not res.get("ok"):
        err = res.get("error") or ""
        if err == "not_installed":
            return _t(f"⚠️ Squad's GitHub App isn't installed on the account that owns "
                      f"{full}. Install it there first: {portal_url()}/integrations",
                      f"⚠️ تطبيق Squad على GitHub مش مثبّت على الحساب اللي بيملك {full}. "
                      f"ثبّته هناك أول: {portal_url()}/integrations", lang)
        if err == "not_found":
            return _t(f"⚠️ I can't see {full} yet. If you just created it, make sure the "
                      "Squad App has access to it, then check again.",
                      f"⚠️ لسا ما عم شوف {full}. إذا هلّق أنشأته، تأكد إنو تطبيق Squad "
                      "إله صلاحية عليه، وبعدين جرّب كمان مرة.", lang)
        if err.startswith("plan_limit"):
            return _t("⚠️ Your plan's project limit is reached — connect the repo from the "
                      f"dashboard after upgrading: {portal_url()}",
                      "⚠️ وصلت لحد المشاريع بخطتك — اربط الريبو من لوحة التحكم بعد الترقية: "
                      f"{portal_url()}", lang)
        return _t(f"⚠️ I couldn't connect {full} right now — try again in a minute.",
                  f"⚠️ ما قدرت اربط {full} هلّق — جرّب بعد دقيقة.", lang)
    lines = [_t(f"✅ Found {full} — connected it to your workspace and started indexing it "
                f"for '{name}'.",
                f"✅ لقيت {full} — ربطته بمساحتك وبلّشت فهرسته لمشروع «{name}».", lang)]
    if res.get("status") == "planning":
        lines.append(_t("Next: I'm drafting the plan — the first goal is the project's "
                        "foundation (structure, README, tests, CI).",
                        "الخطوة الجاية: عم جهّز الخطة — أول هدف هو أساس المشروع (الهيكل، "
                        "README، الاختبارات، CI).", lang))
    else:
        lines.append(_t("We'll keep going with the project sheet; the plan follows its "
                        "approval.", "منكمّل بورقة المشروع؛ الخطة بتجي بعد اعتمادها.", lang))
    f = res.get("facts") or {}
    if f.get("known") and not f.get("has_base"):
        lines.append(_t("Note: the repo has no first commit yet. Add a README on GitHub (Add "
                        "file → README) so I can open pull requests against main — I won't "
                        "commit to your repo directly.",
                        "ملاحظة: الريبو لسا ما فيه أول commit. ضيف README على GitHub (Add file "
                        "← README) لحتى قدر افتح pull requests على main — ما رح اكتب عالريبو "
                        "مباشرة.", lang))
    return "\n".join(lines)


# ── the card ─────────────────────────────────────────────────────────────

async def card_body(tenant_id: str, ini: dict, st: dict, lang: str) -> str:
    name = ini.get("name") or ini["id"]
    slug = st.get("slug") or slugify(name)
    insts = [await installation_info(i) for i in installations(tenant_id)]
    if not insts:
        return "\n".join([
            _t(f"📦 *{name}* needs its own repo on GitHub, but this workspace isn't connected "
               "to GitHub yet.", f"📦 مشروع *{name}* بدّه ريبو خاص فيه على GitHub، بس هالمساحة "
               "لسا مش مربوطة بـGitHub.", lang),
            _t(f"1. Connect GitHub (install the Squad App): {portal_url()}/integrations",
               f"1. اربط GitHub (ثبّت تطبيق Squad): {portal_url()}/integrations", lang),
            _t(f"2. Create an empty private repo named *{slug}* and tap 🔄 below.",
               f"2. أنشئ ريبو فاضي خاص باسم *{slug}* واكبس 🔄 تحت.", lang)])
    inst = insts[0]
    url = new_repo_url(inst["owner"], inst.get("type") or "", slug)
    lines = [_t(f"📦 *{name}* needs its own repo on GitHub. I can't create repos in your "
                "account, so please create an empty one:",
                f"📦 مشروع *{name}* بدّه ريبو خاص فيه على GitHub. ما فيني أنشئ ريبوهات "
                "بحسابك، فأنشئ واحد فاضي من فضلك:", lang),
             _t(f"1. Open {url}\n   Name: *{slug}* (or any name) · Private · tick \"Add a "
                "README file\" so I can open pull requests on it.",
                f"1. افتح {url}\n   الاسم: *{slug}* (أو أي اسم) · Private · علّم على \"Add a "
                "README file\" لحتى قدر افتح pull requests عليه.", lang)]
    if (inst.get("selection") or "") == "all":
        lines.append(_t(f"2. Nothing else to do — Squad already sees every repo of "
                        f"{inst['owner']}.",
                        f"2. ما في شي تاني — Squad شايف كل ريبوهات {inst['owner']}.", lang))
    else:
        lines.append(_t(f"2. Give Squad access to it: {inst.get('settings_url')} → "
                        f"Repository access → add *{slug}*.",
                        f"2. اعطي Squad صلاحية عليه: {inst.get('settings_url')} ← "
                        f"Repository access ← ضيف *{slug}*.", lang))
    lines.append(_t("3. Tap 🔄 below — I also check by myself every few minutes and continue "
                    "with the plan as soon as I see it.",
                    "3. اكبس 🔄 تحت — وأنا كمان بتأكد لحالي كل كم دقيقة، وبكمّل بالخطة أول "
                    "ما شوفه.", lang))
    others = [i["owner"] for i in insts[1:] if i.get("owner")]
    if others:
        lines.append(_t("(Other GitHub accounts connected: " + ", ".join(others) + ")",
                        "(حسابات GitHub تانية مربوطة: " + ", ".join(others) + ")", lang))
    lines.append(_t(f"Already have a repo for it? ✏️ below, or: /project repo {ini['id']} "
                    "owner/name",
                    f"عندك ريبو إله أصلاً؟ ✏️ تحت، أو: /project repo {ini['id']} owner/name",
                    lang))
    return "\n".join(lines)


def card_buttons() -> list:
    from chat.cards import Button  # noqa: PLC0415
    return [Button("check", "🔄 I created it — check again", "primary"),
            Button("other", "✏️ Use another repo", "", True)]


async def make_card(origin, ini: dict, st: dict) -> dict:
    from chat import ui  # noqa: PLC0415
    body = await card_body(origin.tenant_id, ini, st, origin.lang)
    return ui.make(origin, CARD_KIND, body, card_buttons(),
                   {"iid": ini["id"], "slug": st.get("slug") or ""})


def may_connect(tenant_id: str, ini: dict, user: dict) -> bool:
    """Who may connect a repo to the project from chat: a workspace owner /
    admin, or the project's A (sheet / plan). Never raises."""
    try:
        if not user or user.get("tenant_id") not in (None, "", tenant_id):
            return False
        if (user.get("role") or "") in ("owner", "super_admin", "admin"):
            return True
        from initiatives import store  # noqa: PLC0415
        for dtype in ("charter_approval", "plan_approval"):
            if store.resolve_cell(tenant_id, "initiative", ini["id"], dtype).get("A") == \
                    user.get("id"):
                return True
        return False
    except Exception as e:
        log.debug("greenfield_may_connect_failed", error=str(e)[:160])
        return False


async def present_card(origin, ini: dict, prefix: str = "") -> str:
    """In the user's chat (command / click): (re)start the wait, show the card."""
    from chat import ui  # noqa: PLC0415
    from initiatives import store  # noqa: PLC0415
    st = start_wait(origin.tenant_id, ini, user_id=origin.user_id, lang=origin.lang)
    ini = store.get(origin.tenant_id, ini["id"]) or ini
    st = {**wait_state(ini), "card_sent": True}
    _save(origin.tenant_id, ini["id"], st)
    return await ui.present(origin, await make_card(origin, ini, st), prefix=prefix)


@threads.scoped(iid_arg="ini", needs_owner=True)   # 2026-10-30: in the project's thread
async def deliver_card(tenant_id: str, ini: dict, user: dict, lang: str) -> dict:
    """Outside a chat (the poll job): the card to the user's last-used channel
    (a chat add-on's buttons, else the web outbox)."""
    import channels as _channels  # noqa: PLC0415
    from chat import actions, repo, ui  # noqa: PLC0415
    from initiatives import notify  # noqa: PLC0415
    st = wait_state(ini)
    out = {"sent": False, "channel": ""}
    if not user or not flag.user_live(tenant_id, user.get("id") or ""):
        log.info("greenfield_card_suppressed", tenant_id=tenant_id, initiative_id=ini["id"])
        return out
    from initiatives import lang as ilang  # noqa: PLC0415
    lang = ilang.resolve(tenant_id, user, ini, hint=lang)
    prefer = actions.last_channel(tenant_id, user["id"])
    origin = ui.Origin(tenant_id, user["id"], prefer or "web",
                       _channels.registry.session_key(prefer or "web", user["id"], user.get("phone") or user["id"]),
                       "", lang)
    p = await make_card(origin, ini, st)
    try:
        d = await actions.send_card_to_person(tenant_id, user, notify._approver(user, tenant_id), ui._card_obj(p),
                                              p["action_id"], ui.plain_text(p, numbered=False), prefer=prefer)
    except Exception as e:
        repo.supersede(p["action_id"], "expired")
        log.warning("greenfield_card_delivery_failed", tenant_id=tenant_id,
                    initiative_id=ini["id"], error=str(e)[:300])
        return out
    log.info("greenfield_card_sent", tenant_id=tenant_id, initiative_id=ini["id"],
             channel=d.channel, action_id=p["action_id"])
    return {"sent": True, "channel": d.channel, "action_id": p["action_id"]}


def _a_user(tenant_id: str, ini: dict) -> dict:
    from initiatives import store  # noqa: PLC0415
    st = wait_state(ini)
    cell = store.resolve_cell(tenant_id, "initiative", ini["id"], "plan_approval")
    return store.get_user(cell.get("A") or "", tenant_id) or \
        store.get_user(st.get("by") or "", tenant_id) or {}


async def check(tenant_id: str, ini: dict, *, by: str, source: str) -> dict:
    """Look once; connect when found. {found, result, several, no_install}."""
    st = wait_state(ini)
    found = await find_repo(tenant_id, st)
    if not found["repo"]:
        return {"found": False, "several": found["several"],
                "no_install": found.get("no_install", False)}
    res = await connect(tenant_id, ini, found["repo"], by=by, source=source)
    return {"found": True, "result": res, "several": [], "no_install": False}


def not_found_text(ini: dict, chk: dict, lang: str) -> str:
    slug = wait_state(ini).get("slug") or ""
    if chk.get("no_install"):
        return _t(f"I can't look yet — connect GitHub first: {portal_url()}/integrations",
                  f"ما فيني دوّر لسا — اربط GitHub أول: {portal_url()}/integrations", lang)
    if chk.get("several"):
        names = ", ".join(chk["several"])
        return _t(f"I see several new repos ({names}). Which one is it? Reply: /project repo "
                  f"{ini['id']} owner/name",
                  f"عم شوف كذا ريبو جديد ({names}). أيّا واحد؟ ردّ: /project repo {ini['id']} "
                  "owner/name", lang)
    return _t(f"🔎 I don't see the repo yet (looking for *{slug}* or any new repo Squad "
              "can access). I'll keep checking every few minutes.",
              f"🔎 لسا ما عم شوف الريبو (عم دوّر على *{slug}* أو أي ريبو جديد Squad إله "
              "صلاحية عليه). رح ضل اتأكد كل كم دقيقة.", lang)


# ── the poll job ─────────────────────────────────────────────────────────

async def run(job: dict, ctx) -> None:
    """durable_runner entry for initiative.repo_wait."""
    from job_queue.durable_runner import PermanentJobError  # noqa: PLC0415
    p = dict(getattr(ctx, "payload", None) or job.get("payload") or {})
    tenant_id, iid = (p.get("tenant_id") or "").strip(), (p.get("initiative_id") or "").strip()
    if not tenant_id or not iid:
        raise PermanentJobError("payload tenant_id/initiative_id missing")
    if not enabled(tenant_id):
        log.info("greenfield_poll_flag_off", tenant_id=tenant_id, initiative_id=iid)
        return
    from initiatives import notify, store  # noqa: PLC0415
    ini = store.get(tenant_id, iid)
    if not ini or not waiting(ini) or ini.get("archived_at") or             (ini.get("status") or "") in ("done", "cancelled", "archived"):
        return
    st = wait_state(ini)
    if store.initiative_repos(tenant_id, iid):   # linked meanwhile (/project repo, kickoff)
        st.update(status="connected", source="linked")
        _save(tenant_id, iid, st)
        if (ini.get("status") or "") == "planning":
            from initiatives import gates  # noqa: PLC0415
            gates.schedule_plan(tenant_id, iid, requested_by="squad", key="repo:linked")
        return
    a = _a_user(tenant_id, ini)
    lang = st.get("lang") or "en"
    if not st.get("card_sent"):
        d = await deliver_card(tenant_id, ini, a, lang)
        st["card_sent"] = True                    # one card per wait, never a resend loop
        st["card_channel"] = d.get("channel") or ""
        _save(tenant_id, iid, st)
    chk = await check(tenant_id, ini, by=a.get("id") or st.get("by") or "squad", source="poll")
    if chk["found"] and chk["result"].get("ok"):
        if a:
            await notify.send(tenant_id, a, connected_text(ini, chk["result"], "en"),
                              connected_text(ini, chk["result"], "ar"),
                              kind="greenfield_connected", initiative_id=iid, lang=lang)
        return
    st = wait_state(store.get(tenant_id, iid) or ini)
    if st.get("status") != "waiting":
        return
    st["polls"] = int(st.get("polls") or 0) + 1
    if expired(st):
        st["status"] = "expired"
        _save(tenant_id, iid, st)
        log.info("greenfield_wait_expired", tenant_id=tenant_id, initiative_id=iid)
        if a:
            await notify.send(
                tenant_id, a,
                f"Project '{ini.get('name')}': I stopped looking for the new repo. When it's "
                f"ready: /project repo {iid}",
                f"مشروع «{ini.get('name')}»: وقفت دوّر عالريبو الجديد. لما يجهز: "
                f"/project repo {iid}", kind="greenfield_expired", initiative_id=iid, lang=lang)
        return
    _save(tenant_id, iid, st)
    schedule_poll(tenant_id, iid, st, delay_s=next_delay(st["polls"]))


# ── webhook: installation_repositories added / repository created ────────

def pick_for(repos: list[dict], st: dict, *, connected: set, only_one_waiting: bool) -> str:
    """Pure: which added repo a waiting project takes. The suggested name
    always; a differently named NEW repo only when it is the tenant's single
    waiting project."""
    m = match_new(repos, slug=st.get("slug") or "", since=st.get("since") or "",
                  connected=connected)
    if m["repo"] and (m["by"] == "name" or only_one_waiting):
        return m["repo"]
    return ""


async def on_repos_added(installation_id: Any, repos: list[dict]) -> int:
    """Signed App webhook: repos became visible to an installation -> connect
    the ones a waiting NEW project of that tenant is looking for. Never raises."""
    n = 0
    try:
        from api.github_app import _find_tenant_by_installation  # noqa: PLC0415
        tenant_id = _find_tenant_by_installation(installation_id)
        if not tenant_id or not enabled(tenant_id):
            return 0
        from initiatives import notify, store  # noqa: PLC0415
        rows = store._db().fetch_all(
            "SELECT id FROM initiatives WHERE tenant_id = %s AND kind = 'new' AND "
            "charter_json->'greenfield'->>'status' = 'waiting' AND archived_at IS NULL", (tenant_id,))
        inis = [i for i in (store.get(tenant_id, r["id"]) for r in rows) if i]
        connected = _connected_fulls(tenant_id)
        for ini in inis:
            st = wait_state(ini)
            pick = pick_for(repos, st, connected=connected, only_one_waiting=len(inis) == 1)
            if not pick:
                continue
            a = _a_user(tenant_id, ini)
            res = await connect(tenant_id, ini, pick, by=a.get("id") or "squad",
                                source="webhook")
            if res.get("ok"):
                n += 1
                connected.add(pick.lower())
                await notify.send(tenant_id, a, connected_text(ini, res, "en"),
                                  connected_text(ini, res, "ar"), kind="greenfield_connected",
                                  initiative_id=ini["id"], lang=st.get("lang") or "")
    except Exception as e:
        log.warning("greenfield_webhook_failed", installation_id=installation_id,
                    error=str(e)[:300])
    return n


# ── empty-repo guard (inventory) ─────────────────────────────────────────

async def empty_guard(tenant_id: str, initiative_id: str) -> bool:
    """Before an inventory sweep: every target repo is empty -> nothing to take
    stock of. kind -> new, status -> planning, plan draft enqueued, the A told.
    True = handled (skip the sweep). Never raises."""
    try:
        if not enabled(tenant_id):
            return False
        if await targets_empty(tenant_id, initiative_id) is not True:
            return False
        from initiatives import gates, notify, store  # noqa: PLC0415
        with store._db().get_cursor() as cur:
            ini = store._require(cur, tenant_id, initiative_id)
            if ini.get("kind") != "continuation" or (ini.get("status") or "") not in (
                    "inventory", "inventory_review", "correction"):
                return False
            store.insert_decision(
                cur, tenant_id=tenant_id, initiative_id=initiative_id,
                decision_type="kind_change",
                title="Project kind: continuation → new (empty repo)",
                body={"from": "continuation", "to": "new", "status_before": ini.get("status"),
                      "status_after": "planning", "source": "auto_empty_repo"},
                source="kind_switch:auto_empty_repo", snapshot={"A": "squad"}, status="active",
                decided_by="squad", outcome="continuation → new")
            cur.execute("UPDATE initiatives SET kind = 'new', status = 'planning', "
                        "updated_at = now() WHERE id = %s AND tenant_id = %s",
                        (initiative_id, tenant_id))
        log.info("greenfield_empty_repo_auto_new", tenant_id=tenant_id,
                 initiative_id=initiative_id)
        gates.schedule_plan(tenant_id, initiative_id, requested_by="squad", key="empty_repo")
        cell = store.resolve_cell(tenant_id, "initiative", initiative_id, "charter_approval")
        a = store.get_user(cell.get("A") or "", tenant_id)
        name = ini.get("name") or initiative_id
        await notify.send(
            tenant_id, a,
            f"Project '{name}': the repo is empty, so there's nothing to take stock of — I'm "
            "treating it as a new build and drafting the plan (first goal: the project's "
            "foundation).",
            f"مشروع «{name}»: الريبو فاضي، فما في شي نجرده — رح اعتبره بناء جديد وعم جهّز "
            "الخطة (أول هدف: أساس المشروع).", kind="greenfield_empty_repo",
            initiative_id=initiative_id)
        return True
    except Exception as e:
        log.warning("greenfield_empty_guard_failed", initiative_id=initiative_id,
                    error=str(e)[:300])
        return False


# ── planning: conflict check vs context repos + the foundation block ─────

_CLASH_STOP = {"the", "and", "for", "with", "new", "app", "apps", "page", "pages", "api",
               "system", "project", "projects", "data", "user", "users", "admin", "main",
               "build", "feature", "service", "module", "list", "view", "home", "index",
               "auth", "login", "settings", "dashboard", "test", "tests", "from", "that",
               "this", "into", "only", "each", "them", "they", "their", "will", "should",
               "must", "have", "more", "other", "first", "version"}


def name_terms(ini: dict, charter: dict) -> list[str]:
    """Product nouns the new project is likely to create (routes / tables /
    module names): from its name and 'included' items. Pure."""
    text = " ".join([ini.get("name") or ""] + [
        str(x.get("text") if isinstance(x, dict) else x) for x in
        (charter.get("scope_in") or [])[:12]])
    out: list[str] = []
    for w in re.findall(r"[A-Za-z][A-Za-z0-9]{3,}", text):
        w = w.lower()
        stem = w[:-1] if w.endswith("s") and len(w) > 4 else w
        if stem in _CLASH_STOP or w in _CLASH_STOP:
            continue
        if stem not in out:
            out.append(stem)
    return out[:12]


def find_clashes(terms: list[str], nodes: list[dict]) -> list[dict]:
    """Pure: atlas nodes (kind, name, repo) whose route / endpoint / table /
    module name has one of the terms (singular or plural) as a segment.
    -> [{term, kind, name, repo}] (<= 12)."""
    out: list[dict] = []
    seen = set()
    for n in nodes or []:
        nm = str(n.get("name") or "")
        segs = {s for s in re.split(r"[^a-z0-9]+", re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", nm)
                                    .lower()) if s}
        segs |= {s[:-1] for s in segs if s.endswith("s") and len(s) > 4}
        for t in terms or []:
            if t in segs:
                key = (t, n.get("kind"), nm.lower(), n.get("repo"))
                if key not in seen:
                    seen.add(key)
                    out.append({"term": t, "kind": n.get("kind") or "", "name": nm[:120],
                                "repo": n.get("repo") or ""})
                break
        if len(out) >= 12:
            break
    return out


def _context_nodes(tenant_id: str, repos: list[dict], terms: list[str]) -> list[dict]:
    if not repos or not terms:
        return []
    out: list[dict] = []
    try:
        from atlas.db import tenant_cursor  # noqa: PLC0415
        pattern = "(" + "|".join(re.escape(t) for t in terms) + ")"
        with tenant_cursor(tenant_id) as cur:
            cur.execute("SET LOCAL statement_timeout = '3s'")
            for r in repos[:6]:
                cur.execute("SELECT kind, name FROM project_atlas WHERE tenant_id = %s AND "
                            "project_id = %s AND kind IN ('endpoint', 'route', 'db_table', "
                            "'module', 'component') AND name ~* %s LIMIT 80",
                            (tenant_id, r["project_id"], pattern))
                out += [{"kind": x["kind"], "name": x["name"],
                         "repo": r.get("repo_name") or r.get("name") or r["project_id"]}
                        for x in cur.fetchall() or []]
    except Exception as e:  # grounding is best effort
        log.warning("greenfield_context_nodes_failed", tenant_id=tenant_id, error=str(e)[:200])
    return out


def clashes(tenant_id: str, ini: dict, charter: dict) -> list[dict]:
    """Route / endpoint / table / module names of the CONTEXT repos that the
    new project would clash with. Read-only. Never raises."""
    try:
        from initiatives import store  # noqa: PLC0415
        ctx = store.context_repos(tenant_id, ini["id"])
        terms = name_terms(ini, charter)
        return find_clashes(terms, _context_nodes(tenant_id, ctx, terms))
    except Exception as e:
        log.warning("greenfield_clashes_failed", initiative_id=ini.get("id"), error=str(e)[:200])
        return []


def design_facts(tenant_id: str, ini: dict) -> list[str]:
    """Design-system / theme facts of the context repos (for the scaffold's
    design-system import). Read-only. Never raises."""
    try:
        from initiatives import kickoff_context as kc  # noqa: PLC0415
        from initiatives import store  # noqa: PLC0415
        out = []
        names = {r["project_id"]: r["name"] for r in store.tenant_repos(tenant_id)}
        for r in store.context_repos(tenant_id, ini["id"])[:4]:
            repo = {"project_id": r["project_id"],
                    "name": names.get(r["project_id"]) or r.get("repo_name") or r["project_id"]}
            out += [ln for ln in kc.code_facts(tenant_id, repo) if "design-system" in ln]
        return out[:4]
    except Exception as e:
        log.debug("greenfield_design_facts_failed", error=str(e)[:200])
        return []


_STACK_RX = re.compile(r"^\s*(tech\s+stack|stack|التقنيات|الستاك)\s*[:：]\s*(.+)$", re.I)


def stack_hint(charter: dict, kickoff: dict) -> str:
    """The stack the customer decided (the kickoff 'stack' slot, or a
    'Stack: ...' constraint / decision); '' when not decided. Pure."""
    slot = ((kickoff or {}).get("slots") or {}).get("stack")
    slot = slot.strip() if isinstance(slot, str) else ""  # a bool / dict is not a stack
    if slot:
        return slot[:300]
    for key in ("constraints", "decisions"):
        for x in charter.get(key) or []:
            m = _STACK_RX.match(str(x.get("text") if isinstance(x, dict) else x))
            if m:
                return m.group(2).strip()[:300]
    return ""


def clash_lines(found: list[dict]) -> list[str]:
    return [f"{c['repo']}: {c['kind']} '{c['name']}' (term '{c['term']}')" for c in found][:12]


def plan_block(tenant_id: str, ini: dict, charter: dict) -> dict:
    """{'block': prompt text, 'clashes': [...], 'stack': str} for a NEW
    project's plan draft (blocking DB reads — run in a thread)."""
    from initiatives import plan as pl  # noqa: PLC0415
    kick = _cj(ini).get("kickoff") or {}
    found = clashes(tenant_id, ini, charter)
    stack = stack_hint(charter, kick)
    design = design_facts(tenant_id, ini)
    from initiatives import test_guard  # noqa: PLC0415 — 2026-11-03: no test setup unless asked
    parts = [pl.foundation_rules(test_guard.requested(tenant_id, ini.get("id") or ""))]
    parts.append("Stack: " + (stack if stack else
                              "not decided — propose ONE stack that fits the project sheet and "
                              "the context repos, and make it assumption #1 (impacts: 1)."))
    if design:
        parts.append("Design system to import into the scaffold (a read-only copy from the "
                     "context repo):\n- " + "\n- ".join(design))
    if found:
        parts.append("CLASHES — names already used in the context repos. Do NOT reuse these "
                     "routes / tables / module names for something different; pick distinct "
                     "names (or say in an assumption that the new code mirrors them on "
                     "purpose):\n- " + "\n- ".join(clash_lines(found)))
    return {"block": "\n\n".join(parts), "clashes": found, "stack": stack}


def clash_text(found: list[dict], lang: str) -> str:
    if not found:
        return ""
    head = _t("⚠️ Names already used in your other repos (the plan keeps them apart):",
              "⚠️ أسماء مستعملة بريبوهاتك التانية (الخطة بتبعد عنها):", lang)
    return "\n".join([head] + [f" • {c['repo']}: {c['kind']} {c['name']}" for c in found[:6]])
