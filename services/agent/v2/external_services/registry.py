"""Per-workspace external-service registry (sq-external, 2026-11-22). See v2/external_services/__init__.py.

Storage: the workspace doc EXTERNAL_SERVICES.json (workspace.store, scope "workspace") - no migration:

    {"version": 1, "refreshed_at": ts, "services": [record, ...]}
    record = {"key", "name", "aliases", "status": "candidate" | "confirmed" | "dismissed",
              "discovered": <discover.merge candidate> | {},
              "owner": {"what", "notes", "aliases", "openapi_url", "base_url", "sandbox_url", "header", "secret_ref",
                        "by", "at"},
              "asked_at", "updated_at"}

The owner's words always win over what the code says; a re-discovery only replaces "discovered". Secret VALUES
are never stored (intake strips them) - only the NAME of the setting / secret that holds one.
"""
from __future__ import annotations

import contextvars
import json
import re
import threading
import time
from typing import Any, Optional

from observability.logging import get_logger
from v2.external_services import discover as _d
from v2.external_services import enabled
from v2.external_services import source_repo as _src

_log = get_logger("squadcode.external_services")

DOC = "EXTERNAL_SERVICES.json"
VERSION = 1
REFRESH_S = 24 * 3600
MAX_SECTION = 4200
NOTES_CAP = 600          # sq-extcheck: 300 cut the owner's deployment facts mid-sentence
_MEM: dict = {}
_MEM_S = 120
_REFRESHING: set = set()
_LOCK = threading.Lock()
_ARABIC = re.compile(r"[\u0600-\u06FF]")


# ── storage ───────────────────────────────────────────────────────────────────

def empty() -> dict:
    return {"version": VERSION, "refreshed_at": 0, "services": []}


def projects_of(tenant_id: str) -> list:
    import db  # noqa: PLC0415
    out = []
    for p in db.get_projects_by_tenant(tenant_id) or []:
        if isinstance(p, dict) and p.get("id"):
            st = p.get("settings") if isinstance(p.get("settings"), dict) else {}
            out.append({"id": str(p["id"]), "name": p.get("name") or "", "workspace_id": p.get("workspace_id") or "",
                        "repos": p.get("repos"), "default_branch": p.get("default_branch") or "",
                        "aliases": list(st.get("aliases") or []) if isinstance(st.get("aliases"), list) else []})
    return out


def workspace_of(tenant_id: str, workspace_id: str = "") -> str:
    if workspace_id:
        return str(workspace_id)
    try:
        return next((p["workspace_id"] for p in projects_of(tenant_id) if p.get("workspace_id")), "")
    except Exception as e:  # noqa: BLE001
        _log.debug("external_workspace_lookup_failed", error=str(e)[:120])
        return ""


def load(tenant_id: str, workspace_id: str = "", *, fresh: bool = False) -> dict:
    """The registry doc ({} services when none yet). Cached 2 min. Never raises."""
    ws = workspace_of(tenant_id, workspace_id)
    if not tenant_id or not ws:
        return empty()
    k = (tenant_id, ws)
    mem = _MEM.get(k)
    if mem and not fresh and time.time() - mem[0] < _MEM_S:
        return mem[1]
    try:
        from workspace.store import read_file  # noqa: PLC0415
        got = json.loads(read_file(tenant_id, "workspace", ws, DOC) or "{}")
        doc = got if isinstance(got, dict) and isinstance(got.get("services"), list) else empty()
    except Exception as e:  # noqa: BLE001
        _log.warning("external_registry_load_failed", error=str(e)[:160])
        doc = empty()
    _MEM[k] = (time.time(), doc)
    return doc


def save(tenant_id: str, workspace_id: str, doc: dict) -> bool:
    ws = workspace_of(tenant_id, workspace_id)
    if not tenant_id or not ws:
        return False
    try:
        from workspace.store import write_file  # noqa: PLC0415
        doc["version"] = VERSION
        write_file(tenant_id, "workspace", ws, DOC, json.dumps(doc, ensure_ascii=False, default=str))
        write_file(tenant_id, "workspace", ws, "EXTERNAL_SERVICES.md", render_all(doc) + "\n\n_Kept by Squad: found "
                   "in the code + what the owner said in chat («ضيف خدمة خارجية …» / \"add external service …\")._\n")
        _MEM[(tenant_id, ws)] = (time.time(), doc)
        return True
    except Exception as e:  # noqa: BLE001
        _log.warning("external_registry_save_failed", error=str(e)[:160])
        return False


# ── records ───────────────────────────────────────────────────────────────────

def key_of(name: str) -> str:
    return re.sub(r"[^a-z0-9\u0600-\u06ff]", "", str(name or "").lower())


def names_of(rec: dict) -> list:
    own = (rec.get("owner") or {}).get("aliases") or []
    found = (rec.get("discovered") or {}).get("aliases") or []
    out = []
    for n in [rec.get("name")] + list(rec.get("aliases") or []) + list(own) + list(found):
        n = str(n or "").strip()
        if n and n.lower() not in [x.lower() for x in out]:
            out.append(n)
    return out


def find(doc: dict, name: str) -> Optional[dict]:
    k = key_of(name)
    if not k:
        return None
    for r in doc.get("services") or []:
        if k == r.get("key") or k in [key_of(n) for n in names_of(r)]:
            return r
    return None


def merge_discovered(doc: dict, cands: list, now: Optional[float] = None) -> dict:
    """PURE. Discovered candidates into the doc: new ones become 'candidate'; known ones get the fresh code facts
    (owner fields / status untouched); a record only the code knew that the code no longer shows is dropped."""
    now = now or time.time()
    out = dict(doc or empty())
    recs = [dict(r) for r in (out.get("services") or [])]
    seen = set()
    for c in cands or []:
        r = find({"services": recs}, c.get("name") or "") or next(
            (x for x in recs if any(key_of(a) == x.get("key") for a in c.get("aliases") or [])), None)
        if r is None:
            r = {"key": key_of(c.get("name")), "name": c.get("name"), "aliases": [], "status": "candidate",
                 "owner": {}, "asked_at": 0}
            recs.append(r)
        r["discovered"] = c
        r["updated_at"] = now
        seen.add(r["key"])
    out["services"] = [r for r in recs if r["key"] in seen or r.get("owner") or r.get("status") != "candidate"]
    out["refreshed_at"] = now
    return out


def upsert_owner(doc: dict, name: str, fields: dict, *, by: str = "", now: Optional[float] = None) -> dict:
    """PURE. The owner registers / describes a service (merged into a discovered one of the same name/alias)."""
    now = now or time.time()
    out = dict(doc or empty())
    recs = [dict(r) for r in (out.get("services") or [])]
    r = find({"services": recs}, name)
    for a in fields.get("aliases") or []:
        r = r or find({"services": recs}, a)
    if r is None:
        r = {"key": key_of(name), "name": name, "aliases": [], "status": "confirmed", "discovered": {}, "owner": {},
             "asked_at": 0}
        recs.append(r)
    own = dict(r.get("owner") or {})
    for k, v in (fields or {}).items():
        if k == "aliases":
            own["aliases"] = sorted(set(own.get("aliases") or []) | {str(a) for a in v if a})
        elif v:
            own[k] = v
    own.update({"by": by or own.get("by") or "", "at": now})
    r["owner"] = own
    r["status"] = "confirmed"
    r["updated_at"] = now
    out["services"] = recs
    return out


def dismiss(doc: dict, name: str, now: Optional[float] = None) -> tuple:
    out = dict(doc or empty())
    recs = [dict(r) for r in (out.get("services") or [])]
    r = find({"services": recs}, name)
    if r is None:
        return out, None
    r["status"] = "dismissed"
    r["updated_at"] = now or time.time()
    out["services"] = recs
    return out, r


def live(doc: dict) -> list:
    return [r for r in (doc or {}).get("services") or [] if r.get("status") != "dismissed"]


def mentioned(doc: dict, text: str) -> list:
    """PURE. Records whose name / alias the text names (word match; Arabic names as substrings)."""
    s = str(text or "")
    low = s.lower()
    out = []
    for r in live(doc):
        for n in names_of(r):
            if len(n) < 3 and not _ARABIC.search(n):
                continue
            hit = (n in s) if _ARABIC.search(n) else bool(re.search(r"(?<![a-z0-9])" + re.escape(n.lower())
                                                                    + r"(?![a-z0-9])", low))
            if hit:
                out.append(r)
                break
    return out


# ── rendering ─────────────────────────────────────────────────────────────────

def _what(r: dict) -> str:
    return str((r.get("owner") or {}).get("what") or (r.get("discovered") or {}).get("what") or "").strip()


def _setting_line(d: dict) -> str:
    rows = d.get("settings") or []
    keys = []
    for s in rows:
        if s.get("key") and (s["repo"], s["key"]) not in keys:
            keys.append((s["repo"], s["key"]))
    return ", ".join(f"{k} ({repo})" for repo, k in keys[:4])


def detail(r: dict, full: bool = True, doc: Optional[dict] = None) -> str:
    d = r.get("discovered") or {}
    o = r.get("owner") or {}
    names = names_of(r)
    head = names[0] + (f" ({', '.join(names[1:])})" if len(names) > 1 else "")
    state = "confirmed by the owner" if r.get("status") == "confirmed" else "found in the code, not yet described " \
        "by the owner"
    if any(key_of(n) in RESERVED for n in names):
        head += f" [{RESERVED_NOTE}]"
    lines = [f"- {head} - {state}" + (f": {_what(r)}" if _what(r) else "")]
    if not full:
        return lines[0]
    users = sorted({u["repo"] for u in d.get("used_by") or []})
    if users:
        lines.append(f"  called from: {', '.join(users)}"
                     + (f" ({', '.join(u['file'] for u in (d.get('used_by') or [])[:2])})" if users else ""))
    prox = sorted({m["repo"] for m in d.get("mentions") or []} - set(users))
    if prox:
        lines.append(f"  also referenced in: {', '.join(prox)} ("
                     + ", ".join(m["file"].rsplit('/', 1)[-1] for m in (d.get("mentions") or [])
                                 if m["repo"] in prox)[:160] + ") - reached through the repo(s) above")
    base = o.get("base_url") or ""
    st = _setting_line(d)
    if base or st:
        lines.append("  base URL: " + (base + "; " if base else "") + (f"setting {st}" if st else ""))
    hdr = o.get("header") or (d.get("auth") or {}).get("header") or ""
    sec = o.get("secret_ref") or ", ".join(sorted({s["key"] for s in d.get("secrets") or []})[:3])
    if hdr or sec:
        lines.append(f"  auth: {('header ' + hdr) if hdr else 'credentials'}" + (f", secret held in setting {sec}"
                                                                                  if sec else "")
                     + " (never put the secret value in code)")
    if o.get("openapi_url"):
        lines.append(f"  API contract: {o['openapi_url']}")
    paths = d.get("paths") or []
    if paths:
        lines.append("  API paths the code already uses: " + ", ".join(
            (p.get("method") + " " if p.get("method") else "") + p["path"] for p in paths[:14]))
    if o.get("notes"):
        lines.append(f"  owner notes: {o['notes'][:NOTES_CAP]}")
    mb = [a for a in d.get("maybe_aliases") or [] if not find_other(r, a, doc)]
    if mb:
        lines.append(f"  the code also writes it as: {', '.join(mb)} (maybe another name)")
    lines += _src.detail_lines(r)
    return "\n".join(lines)


RESERVED = {"atlas"}     # names Squad itself uses internally (its own code-map index / atlas_* tools)
RESERVED_NOTE = "the tenant's external service - NOT Squad's own code-map 'atlas' index / tools"


def find_other(rec: dict, name: str, doc: Optional[dict] = None) -> bool:
    """A 'maybe another name' that is in fact ANOTHER registered service (Example: «Orbit/Atlas» in the code, but
    Atlas is its own service) is not offered as an alias."""
    o = find(doc, name) if doc else None
    return bool(o) and o.get("key") != rec.get("key")


_SRC_RULE = ("A 'source repo' above is READ-ONLY context Squad indexed so you know the service's real API and data: "
             "never plan a step, branch, commit or PR in it (it is not a workspace repo); call only the routes its code "
             "serves; anything new inside it is an owner action.")
SECTION_HDR = "## EXTERNAL SERVICES (outside this workspace - Squad cannot read or change their code)"
SECTION_HDR_SRC = ("## EXTERNAL SERVICES (outside this workspace - Squad cannot change their code; a 'source repo' line "
                   "below is read-only context)")
_RULES = ("Rules: call these services ONLY through the existing client / setting named above (add a method to that "
          "client, never a second client or a hard-coded URL); use only the API paths listed (or the API contract) - "
          "never invent an endpoint on them; a change that needs something NEW inside one of them is an owner action "
          "(say so in the plan), not a step; secrets stay in their settings. Calls to them are not checked against a "
          "repo contract and are not walked by the local journey check (no sandbox URL) - say that plainly.")


_CUT = "[external services list truncated]"


def rules_kept() -> bool:
    """external-rules-kept (default on; "off" = previous cut-from-the-end behaviour)."""
    return True


def section(doc: dict, text: str = "", limit: int = MAX_SECTION) -> str:
    """The planner / spec block ('' when the workspace has none). Services the text names get full detail."""
    recs = live(doc)
    if not recs:
        return ""
    hit = {r["key"] for r in mentioned(doc, text)}
    rank = sorted(recs, key=lambda r: (r["key"] not in hit, r.get("status") != "confirmed",
                                       -int((r.get("discovered") or {}).get("score") or 0)))
    body = [detail(r, full=(r["key"] in hit or r.get("status") == "confirmed"
                            or "client" in ((r.get("discovered") or {}).get("signals") or [])), doc=doc)
            for r in rank[:18]]
    hdr = SECTION_HDR_SRC if any(_src.repo_in(r) for r in recs) else SECTION_HDR
    rules = _RULES + ("\n" + _SRC_RULE if any(_src.repo_in(r) for r in recs) else "")
    out = hdr + "\n" + "\n".join(body) + "\n" + rules
    if len(out) <= limit or not rules_kept():
        return out if len(out) <= limit else out[:limit - 40] + "\n[external services list truncated]"
    # sq-extcheck (2026-11-22): a long list was cut from the END, so the rules (never plan in a source repo, new
    # things inside a service = owner action) were the first thing lost. Now the list is cut, the rules never are.
    room = max(0, limit - len(hdr) - len(rules) - len(_CUT) - 3)
    kept = "\n".join(body)[:room]
    return hdr + "\n" + kept + ("\n" + _CUT if len(kept) < len("\n".join(body)) else "") + "\n" + rules


def render_all(doc: dict) -> str:
    recs = live(doc)
    if not recs:
        return "# External services\n\nNone known yet."
    return "# External services\n\n" + "\n".join(detail(r, doc=doc) for r in recs)


# ── contract check ────────────────────────────────────────────────────────────

def matcher(doc: dict) -> list:
    """[{name, keys: {normalized setting keys}, hosts: {hosts}}] for route_truth._bind_base."""
    out = []
    for r in live(doc):
        d = r.get("discovered") or {}
        keys = {re.sub(r"[^a-z0-9]", "", str(s.get("key") or "").lower()) for s in d.get("settings") or []}
        hosts = set(d.get("hosts") or [])
        bu = (r.get("owner") or {}).get("base_url") or ""
        if bu:
            hosts.add(_d._host_of(bu))
        keys.discard("")
        hosts.discard("")
        if keys or hosts:
            m = {"name": r.get("name") or r["key"], "keys": keys, "hosts": hosts}
            rs = _src_routes(r)
            if rs:   # sq-external2: its own code's routes (read-only source repo) -> the contract check uses them
                m.update(routes=rs, source_repo=_src.repo_in(r))
            out.append(m)
    return out


def _src_routes(r: dict) -> list:
    try:
        return _src.routes_of(r) if _src.enabled() else []
    except Exception as e:  # noqa: BLE001
        _log.debug("external_source_routes_failed", error=str(e)[:120])
        return []


def match_base(ms: list, key: str = "", host: str = "") -> str:
    """PURE. The registered service a call's base names ('' = none)."""
    k = re.sub(r"[^a-z0-9]", "", str(key or "").lower())
    k2 = k[len("environment"):] if k.startswith("environment") else k
    h = str(host or "").lower()
    for m in ms or []:
        if (k and (k in m["keys"] or k2 in m["keys"] or any(x.endswith(k2) or k2.endswith(x) for x in m["keys"]
                                                             if len(x) >= 6 and len(k2) >= 6))) \
                or (h and h in m["hosts"]):
            return m["name"]
    return ""


def tenant_matcher(tenant_id: str) -> list:
    if not tenant_id or not enabled(tenant_id):
        return []
    try:
        return matcher(load(tenant_id))
    except Exception as e:  # noqa: BLE001
        _log.debug("external_matcher_failed", error=str(e)[:120])
        return []


# ── refresh from the code ─────────────────────────────────────────────────────

def _repo_full(p: dict) -> str:
    from v2.contracts import route_truth as _rt  # noqa: PLC0415
    return _rt._repo_of(p)


def discover_tenant(tenant_id: str, *, fetch=None, token_for=None, projects: Optional[list] = None) -> list:
    """Candidates from every project of the tenant (route_truth facts at the default branch, cached per SHA)."""
    from v2.contracts import route_truth as _rt  # noqa: PLC0415
    projects = projects if projects is not None else projects_of(tenant_id)
    fetch = fetch or _rt.fetch_repo_facts
    if token_for is None:
        from v2.epics.merge_watch import _token_for as token_for  # noqa: PLC0415
    scans: dict = {}
    plist = []
    for p in projects:
        repo = _repo_full(p) or p.get("name") or ""
        if not repo:
            continue
        plist.append({"name": p.get("name") or repo, "repo": repo, "aliases": p.get("aliases") or []})
        try:
            facts = fetch(repo, p.get("default_branch") or "main", token_for(repo) or "")
        except Exception as e:  # noqa: BLE001
            _log.warning("external_discover_fetch_failed", repo=repo, error=str(e)[:120])
            facts = None
        if facts and isinstance(facts.get("ext"), dict):
            scans[p.get("name") or repo] = facts["ext"]
    return _d.merge(scans, plist)


def refresh(tenant_id: str, workspace_id: str = "", **kw: Any) -> Optional[dict]:
    try:
        t0 = time.time()
        cands = discover_tenant(tenant_id, **kw)
        doc = merge_discovered(load(tenant_id, workspace_id, fresh=True), cands)
        _src.reindex(tenant_id, doc)   # sq-external2: read-only source repos (new / day-old index)
        save(tenant_id, workspace_id, doc)
        _log.info("external_registry_refreshed", tenant=tenant_id[:16], services=len(doc["services"]),
                  candidates=len(cands), secs=round(time.time() - t0, 1))
        return doc
    except Exception as e:  # noqa: BLE001
        _log.warning("external_registry_refresh_failed", error=str(e)[:200])
        return None
    finally:
        with _LOCK:
            _REFRESHING.discard(tenant_id)


def ensure_fresh(tenant_id: str, workspace_id: str = "") -> dict:
    """The doc now; a missing / day-old one is re-discovered in a thread (never blocks the planner)."""
    doc = load(tenant_id, workspace_id)
    if time.time() - float(doc.get("refreshed_at") or 0) >= REFRESH_S:
        with _LOCK:
            busy = tenant_id in _REFRESHING
            _REFRESHING.add(tenant_id)
        if not busy:
            ctx = contextvars.copy_context()
            threading.Thread(target=ctx.run, args=(refresh, tenant_id, workspace_id), daemon=True,
                             name="external-services-refresh").start()
    return doc


# ── planner / spec hooks ──────────────────────────────────────────────────────

def _session_text(session: Optional[dict]) -> str:
    d = (session or {}).get("data") if isinstance(session, dict) else None
    if isinstance(d, str):
        try:
            d = json.loads(d)
        except ValueError as e:
            _log.debug("external_session_data_unreadable", error=str(e)[:80])
            d = {}
    d = d if isinstance(d, dict) else {}
    spec = d.get("spec") if isinstance(d.get("spec"), dict) else {}
    return " ".join(str(x or "") for x in (spec.get("title"), spec.get("summary"), d.get("original_text")))


def for_planner(session: Optional[dict], user_message: str, project: Optional[dict] = None) -> str:
    """planner_protected.compose hook ('' = off / none)."""
    try:
        s = session if isinstance(session, dict) else {}
        tenant = str(s.get("tenant_id") or (project or {}).get("tenant_id") or "")
        if not tenant or not enabled(tenant):
            return ""
        doc = ensure_fresh(tenant, str(s.get("workspace_id") or ""))
        req_text = " ".join((str(user_message or ""), _session_text(s)))
        out = section(doc, req_text)
        if out:
            n_named = len(mentioned(doc, req_text))
            _log.info("external_services_injected", where="planner", tenant=tenant[:16], chars=len(out), named=n_named)
        return out
    except Exception as e:  # noqa: BLE001
        _log.warning("external_for_planner_failed", error=str(e)[:160])
        return ""


def for_spec(tenant_id: str, workspace_id: str, message: str) -> str:
    """spec_generator hook ('' = off / none)."""
    try:
        if not tenant_id or not enabled(tenant_id):
            return ""
        doc = ensure_fresh(tenant_id, workspace_id)
        out = section(doc, message, limit=3000)
        if out:
            _log.info("external_services_injected", where="spec", tenant=tenant_id[:16], chars=len(out))
        return out
    except Exception as e:  # noqa: BLE001
        _log.warning("external_for_spec_failed", error=str(e)[:160])
        return ""


__all__ = ["DOC", "detail", "dismiss", "discover_tenant", "ensure_fresh", "find", "for_planner", "for_spec", "live",
           "load", "match_base", "matcher", "mentioned", "merge_discovered", "names_of", "refresh", "render_all",
           "save", "section", "tenant_matcher", "upsert_owner", "workspace_of"]
