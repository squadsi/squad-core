"""Feature domain map - IO, cache and feature pick.

  pick_terms(tenant, text)   the feature(s) a request / plan is about: words of the text (English, plus a small
                             Arabic loan-word table) that name >= MIN_NODES classes/endpoints in the tenant's
                             code index; product-concept words (payment, step ...) rank after feature nouns.
  get_map(tenant, term)      the map (feature_domain_map.build) - cached in-process (SHA check every
                             CHECK_S) and as workspace docs FEATURE-<term>.json / FEATURE-<term>.md keyed by
                             the indexed SHA of every project + the REASONING.md hash: a merge / re-index /
                             doc change rebuilds it, nothing else does.
  section(...)               the rendered planner section ('' when off, no feature, or the feature is small:
                             < 2 projects and <= 8 files).
  for_planner(...)           planner_protected.compose hook (the section goes into the protected, never
                             clipped part of the planner context).

Read-only on the code index; writes only the two FEATURE-* workspace docs. Never raises.
"""
from __future__ import annotations

import contextvars
import hashlib
import json
import re
import threading
import time
from typing import Any, Optional

from observability.logging import get_logger
from v2.orchestration import feature_domain_map as fdm

_log = get_logger("squadcode.feature_domain")

MIN_NODES = 8
CHECK_S = 300
SWEEP_LIMIT = 12000
_MEM: dict = {}
_BUILDING: set = set()
_LOCK = threading.Lock()
_AR = {"فانل": "funnel", "فانلز": "funnel", "فنل": "funnel", "فنلز": "funnel", "قمع": "funnel",
       "كورس": "course", "كورسات": "course", "دورة": "course", "دورات": "course", "اشتراك": "subscription",
       "اشتراكات": "subscription", "حجز": "booking", "حجوزات": "booking", "مدونة": "blog", "قالب": "template",
       "قوالب": "template", "دفع": "payment", "سلة": "cart", "كوبون": "coupon", "شهادة": "certificate",
       "شهادات": "certificate", "اختبار": "quiz", "امتحان": "exam", "درس": "lesson", "دروس": "lesson",
       "مدرب": "trainer", "فاتورة": "invoice", "فواتير": "invoice", "محرر": "editor", "تقرير": "report"}
_STOP = frozenset((
    "about also after again all already and any are back been before being both build built but button can "
    "cannot change changes check code could create created data does doing done each edit else even every "
    "existing feature features file files find first fix fixed fixes from full have here into issue just keep "
    "like list look make more most must need needs new not now only open other over page please same should "
    "show some step steps such system take than that their them then there these they thing this those through "
    "total brand time today under user users using very want wants were what when where which while will with "
    "without work works would your error errors test tests support project projects repo repos backend "
    "frontend front back main api app apps value values item items field fields name names type types status "
    "number text form forms view views table tables model models service services class classes method "
    "endpoint endpoint route routes request requests response really completely entire whole flow journey "
    "working broken wrong right correct correctly properly better improve improvement scratch rebuild").split())


def enabled(tenant_id: str = "") -> bool:
    return True


def candidate_terms(text: Any, limit: int = 12) -> list:
    """Feature-noun candidates of a text (pure): English words >= 4 letters (singular, no stop words) and the
    Arabic loan words of _AR (with the article / conjunction prefixes stripped)."""
    s = str(text or "")
    out: list = []
    for w in re.findall(r"[\u0600-\u06FF]+", s):
        for cand in (w, re.sub(r"^(?:و|ف|ب|ل)?(?:ال)", "", w)):
            if cand in _AR and _AR[cand] not in out:
                out.append(_AR[cand])
    for w in re.findall(r"[A-Za-z][A-Za-z]+", re.sub(r"([a-z])([A-Z])", r"\1 \2", s)):
        t = fdm.singular(w.lower())
        if len(t) >= 4 and t not in _STOP and t not in out:
            out.append(t)
    return out[:limit]


def _concept_word(t: str) -> bool:
    return any(t in words for _l, words in fdm.CAPS.values())


def rank_terms(counts: dict, order: list) -> list:
    """Pure: qualifying candidates, feature nouns first, then by how much code names them."""
    ok = [t for t in order if int((counts.get(t) or {}).get("n") or 0) >= MIN_NODES]
    return sorted(ok, key=lambda t: (_concept_word(t), -int(counts[t]["n"]), order.index(t)))


def _counts(tenant_id: str, terms: list) -> dict:
    from atlas.db import tenant_cursor  # noqa: PLC0415
    with tenant_cursor(tenant_id) as cur:
        cur.execute(
            "SELECT t AS term, count(*) AS n, count(DISTINCT a.project_id) AS np "
            "FROM unnest(%s::text[]) t JOIN project_atlas a ON a.tenant_id = %s "
            "AND a.kind IN ('class', 'endpoint') AND a.name ILIKE '%%' || t || '%%' GROUP BY t",
            (list(terms), tenant_id))
        return {r["term"]: {"n": int(r["n"]), "np": int(r["np"])} for r in (cur.fetchall() or [])}


def pick_terms(tenant_id: str, text: Any, limit: int = 1) -> list:
    try:
        cands = candidate_terms(text)
        if not tenant_id or not cands:
            return []
        return rank_terms(_counts(tenant_id, cands), cands)[:limit]
    except Exception as e:  # noqa: BLE001
        _log.warning("feature_domain_pick_failed", error=str(e)[:160])
        return []


_PROP = re.compile(r"public\s+[\w<>\[\],?. ]+?\s+(\w+)\s*\{\s*get|^\s*(?:readonly\s+)?(\w+)\s*[?!]?\s*:\s*[\w<>\[\]|' ]+;",
                   re.M)


def compact(n: Any) -> dict:
    """AtlasNode -> the compact node shape feature_domain_map reads."""
    a = getattr(n, "attrs", None) or {}
    body = " ".join(str(x or "") for x in (getattr(n, "body_snippet", ""), getattr(n, "signature", "")))
    d = {"k": n.kind, "n": n.name, "p": n.project_id, "f": n.file_path}
    if n.kind == "endpoint":
        d["m"], d["path"] = a.get("method"), a.get("path")
    if n.kind == "file":
        d["hc"] = [{"m": h.get("method"), "u": h.get("url") or h.get("path")}
                   for h in (a.get("http_calls") or []) if isinstance(h, dict)][:60]
        body += " " + json.dumps(a.get("imports") or [])[:4000]
    if n.kind == "class":
        d["props"] = sorted({x for g in _PROP.findall(body) for x in g if x})[:60]
    low = body.lower()
    d["ext"] = sorted(k for k in fdm.EXT if re.search(rf"\b{k}\b", low))
    return d


def _projects(tenant_id: str) -> dict:
    import db  # noqa: PLC0415
    out = {}
    for p in db.get_projects_by_tenant(tenant_id) or []:
        if isinstance(p, dict) and p.get("id"):
            st = p.get("settings") if isinstance(p.get("settings"), dict) else {}
            out[str(p["id"])] = {"name": p.get("name") or p["id"], "workspace_id": p.get("workspace_id"),
                                 "aliases": list(st.get("aliases") or []) if isinstance(st.get("aliases"), list) else []}
    return out


def _shas(projects: dict) -> dict:
    from indexer import vibe_stamp as _vs  # noqa: PLC0415
    return {pid: _vs.current_shas(pid) for pid in sorted(projects)}


def _reasoning(tenant_id: str, workspace_id: str) -> str:
    from workspace.store import read_file  # noqa: PLC0415
    return read_file(tenant_id, "workspace", workspace_id, "REASONING.md") or "" if workspace_id else ""


def cache_key(term: str, shas: dict, reasoning: str) -> str:
    raw = json.dumps({"v": fdm.VERSION, "t": term, "s": shas,
                      "r": hashlib.sha256(str(reasoning or "").encode()).hexdigest()}, sort_keys=True)
    return hashlib.sha256(raw.encode()).hexdigest()[:24]


def build_now(tenant_id: str, term: str, projects: dict, shas: dict, reasoning: str) -> dict:
    from atlas import tenant_reads as tr  # noqa: PLC0415
    nodes = [compact(n) for n in tr.tenant_sweep(tenant_id, terms=[term], kinds=["class", "endpoint", "file"],
                                                 limit=SWEEP_LIMIT)]
    eps = [{"k": "endpoint", "n": e.get("name"), "p": e.get("project_id"), "f": e.get("file_path"),
            "m": e.get("method"), "path": e.get("path")} for e in tr.tenant_endpoint_index(tenant_id)]
    names = sorted({n["n"] for n in nodes if n["k"] == "class" and fdm.is_logic_class(n["n"], n["f"])
                    and term in (n["n"] + n["f"]).lower()})[:250]
    refs = {k: sorted(v) for k, v in (tr.tenant_name_references(tenant_id, names) or {}).items()} if names else {}
    flat = {pid: {**p, "name": p.get("name")} for pid, p in projects.items()}
    short = {pid: ",".join(f"{r}@{s}" for r, s in sorted(v.items()))[:60] for pid, v in shas.items() if v}
    return fdm.build(term, nodes, endpoints_all=eps, projects=flat, refs=refs, reasoning=reasoning,
                     shas={projects[p]["name"]: v for p, v in short.items() if p in projects})


def _build_store(tenant_id: str, term: str, projects: dict, shas: dict, reasoning: str, ws: str,
                 key: str) -> Optional[dict]:
    try:
        t0 = time.time()
        m = build_now(tenant_id, term, projects, shas, reasoning)
        m["key"] = key
        _doc_save(tenant_id, ws, term, m)
        _MEM[(tenant_id, term)] = (key, time.time(), m)
        _log.info("feature_domain_map_built", tenant=tenant_id[:16], term=term, concepts=len(m["concepts"]),
                  files=m.get("n_files"), projects=m.get("n_projects"), conflicts=len(m["doc_conflicts"]),
                  secs=round(time.time() - t0, 1))
        return m
    except Exception as e:  # noqa: BLE001
        _log.warning("feature_domain_map_build_failed", term=term, error=str(e)[:200])
        return None
    finally:
        with _LOCK:
            _BUILDING.discard((tenant_id, term))


def _spawn(tenant_id: str, term: str, *args: Any) -> Optional[threading.Thread]:
    """Build off the event loop (a cold build reads the whole feature from the index: ~20 s on a big tenant).
    One build per (tenant, feature) at a time; the request context (tenant RLS) is carried into the thread."""
    with _LOCK:
        if (tenant_id, term) in _BUILDING:
            return None
        _BUILDING.add((tenant_id, term))
    ctx = contextvars.copy_context()
    th = threading.Thread(target=ctx.run, args=(_build_store, tenant_id, term, *args), daemon=True,
                          name=f"feature-domain-{term}")
    th.start()
    return th


def get_map(tenant_id: str, term: str, workspace_id: str = "", *, force: bool = False,
            background: bool = False) -> Optional[dict]:
    """The cached map of one feature, rebuilt when an indexed SHA or REASONING.md changed. background=True (the
    planner / gate path, which runs on the event loop): a missing or stale map is rebuilt in a thread and the
    previous map (or None) is returned meanwhile. None on error."""
    try:
        now, k = time.time(), (tenant_id, term)
        mem = _MEM.get(k)
        if mem and not force and now - mem[1] < CHECK_S:
            return mem[2]
        projects = _projects(tenant_id)
        ws = workspace_id or next((p.get("workspace_id") for p in projects.values() if p.get("workspace_id")), "")
        reasoning, shas = _reasoning(tenant_id, ws), _shas(projects)
        key = cache_key(term, shas, reasoning)
        if mem and mem[0] == key and not force:
            _MEM[k] = (key, now, mem[2])
            return mem[2]
        m = None if force else _doc_load(tenant_id, ws, term, key)
        if m is not None:
            _MEM[k] = (key, now, m)
            return m
        if not background:
            return _build_store(tenant_id, term, projects, shas, reasoning, ws, key)
        _spawn(tenant_id, term, projects, shas, reasoning, ws, key)
        stale = mem[2] if mem else _doc_load(tenant_id, ws, term, None)
        if stale is not None:
            _MEM[k] = (mem[0] if mem else "", now, stale)        # serve the previous map until the rebuild lands
        return stale
    except Exception as e:  # noqa: BLE001
        _log.warning("feature_domain_map_failed", term=term, error=str(e)[:200])
        return None


def _doc_load(tenant_id: str, ws: str, term: str, key: Optional[str]) -> Optional[dict]:
    if not ws:
        return None
    from workspace.store import read_file  # noqa: PLC0415
    try:
        got = json.loads(read_file(tenant_id, "workspace", ws, f"FEATURE-{term}.json") or "{}")
    except ValueError as e:
        _log.debug("feature_domain_doc_unreadable", term=term, error=str(e)[:80])
        return None
    ok = isinstance(got, dict) and got.get("version") == fdm.VERSION and (key is None or got.get("key") == key)
    return got if ok else None


def _doc_save(tenant_id: str, ws: str, term: str, m: dict) -> None:
    if not ws:
        return
    from workspace.store import write_file  # noqa: PLC0415
    write_file(tenant_id, "workspace", ws, f"FEATURE-{term}.json", json.dumps(m, ensure_ascii=False, default=str))
    write_file(tenant_id, "workspace", ws, f"FEATURE-{term}.md",
               fdm.render(m, limit=20000) + "\n\n_Generated by Squad from the code index; rebuilt when any "
               "project's indexed commit or REASONING.md changes._\n")


def maps_for(tenant_id: str, text: Any, workspace_id: str = "", limit: int = 1) -> list:
    """The qualifying maps of the feature(s) a text is about. [] when off / none."""
    if not tenant_id or not enabled(tenant_id):
        return []
    out = []
    for t in pick_terms(tenant_id, text, limit=limit):
        m = get_map(tenant_id, t, workspace_id, background=True)
        if fdm.qualifies(m):
            out.append(m)
    return out


def section(tenant_id: str, text: Any, workspace_id: str = "") -> str:
    try:
        return "\n\n".join(fdm.render(m) for m in maps_for(tenant_id, text, workspace_id))
    except Exception as e:  # noqa: BLE001
        _log.warning("feature_domain_section_failed", error=str(e)[:160])
        return ""


def _session_text(session: Optional[dict]) -> str:
    d = (session or {}).get("data") if isinstance(session, dict) else None
    if isinstance(d, str):
        try:
            d = json.loads(d)
        except ValueError as e:
            _log.debug("feature_domain_session_data_unreadable", error=str(e)[:80])
            d = {}
    d = d if isinstance(d, dict) else {}
    spec = d.get("spec") if isinstance(d.get("spec"), dict) else {}
    return " ".join(str(x or "") for x in (spec.get("title"), spec.get("summary"), d.get("original_text")))


def for_planner(session: Optional[dict], user_message: str, project: Optional[dict] = None) -> str:
    """planner_protected.compose hook: the FEATURE DOMAIN MAP section for this planning run ('' = none)."""
    s = session if isinstance(session, dict) else {}
    tenant = str(s.get("tenant_id") or (project or {}).get("tenant_id") or "")
    text = f"{user_message or ''} {_session_text(s)}"
    out = section(tenant, text, str(s.get("workspace_id") or ""))
    if out:
        _log.info("feature_domain_map_injected", tenant=tenant[:16], chars=len(out))
    return out


__all__ = ["build_now", "cache_key", "candidate_terms", "compact", "enabled", "for_planner", "get_map",
           "maps_for", "pick_terms", "rank_terms", "section"]
