"""Consolidate-before-add plan gate.

Acme funnels RC2 (~/projects/acad-audit/rootcause.md): every request was planned as a new layer next to
the existing ones - FunnelGraphValidator + FunnelLoopValidator + FunnelStepGraphValidator + FunnelStepChain +
FunnelStepProgressionValidator + FunnelStepBranching + FunnelUpsellRouting + FunnelStageMap on one step graph,
a second AiFunnelGenerator in another repo, six "next step" fields on one entity.

With the feature's domain map (feature_domain_io.get_map, built from the code index) this gate rejects a plan
that adds, for a concept that already has an implementation:

  DOMAIN_PARALLEL_CLASS     a new class/file with the same responsibility (same concept + same role, or the
                            same class name) as an existing one;
  DOMAIN_PARALLEL_ENDPOINT  a new route (not resolvable to an existing one) with the same method and the same
                            resource words as an existing route of the feature;
  DOMAIN_PARALLEL_FIELD     a new field whose meaning (name minus id/order/json/yes/no ...) is already
                            encoded by a field of the feature's classes;

UNLESS the same plan extends the canonical one (modifies the canonical file AND names the canonical class) or
retires the duplicate (deletes its file / says it removes the old field). The violations use plan_gate's shape
and plan_gate.enforce turns them into ONE re-plan directive (the same seam as the contract gate). Pure apart
from the map load. Never raises.
"""
from __future__ import annotations

import re
from typing import Any, Optional

from observability.logging import get_logger
from v2.orchestration import feature_domain_map as fdm

_log = get_logger("squadcode.contracts.consolidate_gate")

CLASS, ENDPOINT, FIELD = "DOMAIN_PARALLEL_CLASS", "DOMAIN_PARALLEL_ENDPOINT", "DOMAIN_PARALLEL_FIELD"
# not "handler" / "component": one MediatR handler per command and one UI component per view is the design
GATED_ROLES = frozenset({"validator", "generator", "seeder", "service", "repository", "router",
                         "resolver", "mapper", "factory", "engine", "processor", "client", "store", "walker",
                         "calculator", "provider", "map", "chain", "branching", "routing", "controller",
                         "editor"})
_GENERIC_NAMES = frozenset({"program", "startup", "main", "app", "appmodule", "index", "constants", "utils",
                            "helpers", "module", "dependencyinjection", "servicecollectionextensions"})
_CODE_EXT = re.compile(r"\.(cs|ts|tsx|js|jsx|py|java|kt|go|rb|php|swift|dart|vue)$", re.I)
_ROUTE = re.compile(r"\b(GET|POST|PUT|PATCH|DELETE)\s+(/[^\s\x60'\")\],]+)")
_NEW_FIELD = re.compile(
    r"\b(?:add|adds|adding|added|introduce[sd]?|introducing|create[sd]?|new)\s+(?:an?\s+|the\s+)?(?:new\s+)?"
    r"(?:nullable\s+|optional\s+|required\s+)?(?:[\w<>?\[\]]+\s+)?(?:field|property|column|prop|attribute)s?"
    r"\s*(?:called\s+|named\s+)?[\x60'\"]?([A-Za-z_][A-Za-z0-9_]{2,})", re.I)
_RETIRE = re.compile(r"\b(remove[sd]?|delete[sd]?|drop(?:s|ped)?|retire[sd]?|replace[sd]?|supersede[sd]?|"
                     r"migrate[sd]?|consolidat\w*|merge[sd]? into|instead of)\b", re.I)


def enabled(tenant_id: str = "") -> bool:
    return True


def _paths(v: Any) -> list:
    out = []
    for x in v or []:
        p = x.get("path") or x.get("file") or x.get("file_path") if isinstance(x, dict) else x
        if p:
            out.append(str(p))
    return out


def _base(p: Any) -> str:
    return str(p or "").replace("\\", "/").rsplit("/", 1)[-1].lower()


def _stem(p: str) -> str:
    b = str(p).replace("\\", "/").rsplit("/", 1)[-1]
    return re.sub(r"(\.(component|service|module|controller|page|guard|store))?\.[A-Za-z]{1,5}$", "", b)


def _near(text: str, name: str, rx: re.Pattern, window: int = 160) -> bool:
    for mm in re.finditer(re.escape(name), text):
        if rx.search(text[max(0, mm.start() - window):mm.end() + window]):
            return True
    return False


def _canon(m: dict, cap: str) -> dict:
    c = next((c for c in m.get("concepts") or [] if c.get("key") == cap), {})
    return c.get("canonical") or {}


def _parallel(c: dict, stem: str, role: str, cap: str, ent: frozenset, term: str) -> bool:
    """Same responsibility: the same class name, or the same role on the same concept AND about the same thing
    (shared entity words, or both only concept words: FunnelLoopValidator / FunnelGraphValidator)."""
    if c.get("n") == stem:
        return True
    if role not in GATED_ROLES or not cap or c.get("role") != role or fdm.cap_of(c.get("n"), term) != cap:
        return False
    if role in ("generator", "engine"):
        return True                   # two generators of one feature's concept ARE two ways to do it
    other = fdm.entity_tokens(c.get("n"), term)
    words = fdm.CAPS[cap][1]
    return bool((ent - words) & (other - words)) or (ent <= words and other <= words)


def _class_hits(m: dict, create: list, touched: set, deleted: set, text: str, project_id: str = "") -> list:
    term = fdm.singular(str(m.get("term") or "").lower())
    out = []
    for path in create:
        stem = _stem(path)
        if not _CODE_EXT.search(path) or not fdm.is_logic_class(stem, path) or stem.lower() in _GENERIC_NAMES:
            continue
        toks = fdm.tokens(path)
        role = fdm.ROLES.get(toks[-1], "") if toks else ""
        if term not in toks and term not in path.lower():
            continue
        if project_id and any(_base(c.get("f")) == _base(path) and c.get("p") == project_id
                              for c in m.get("classes") or []):
            continue                                            # the file already exists here: not a new one
        cap, ent = fdm.cap_of(stem, term), fdm.entity_tokens(stem, term)
        # the file itself (same project + same file name) is not a duplicate of itself; the same name in
        # ANOTHER project is (a 2nd AiFunnelGenerator)
        same = [c for c in m.get("classes") or []
                if not (_base(c.get("f")) == _base(path) and (not project_id or c.get("p") == project_id))
                and _parallel(c, stem, role, cap, ent, term)]
        if not same:
            continue
        if any(_base(c.get("f")) in deleted for c in same):
            continue                                            # retires the duplicate
        if any(_base(c.get("f")) in touched and c["n"] in text for c in same):
            continue                                            # extends / wires into the existing one
        names = sorted({c["n"] for c in same})
        can = _canon(m, cap) if cap else {}
        keep = next((c for c in same if c["n"] == can.get("name")), None) or sorted(same, key=lambda c: c["n"])[0]
        out.append({"contract_id": f"domain:{m.get('term')}", "kind": CLASS,
                    "expected": (f"extend the existing {keep['n']} ({keep.get('f')}) instead, or delete the "
                                 f"duplicate this replaces in the same plan"),
                    "got": f"new {stem} ({path}) next to {len(names)} existing: {', '.join(names[:5])}"})
    return out


_GENERIC_ROUTE = frozenset({"ai", "api", "v", "public", "admin", "internal", "app", "web"})


def _route_words(path: Any, term: str) -> frozenset:
    """Resource words of a route (kebab segments split, the feature word and generic prefixes dropped)."""
    return frozenset(t for s in fdm.route_segments(path) if s != "*" for t in fdm.tokens(s)
                     if t != term and t not in _GENERIC_ROUTE and not t.isdigit())


def _route_hits(m: dict, text: str, touched: set) -> list:
    term = fdm.singular(str(m.get("term") or "").lower())
    routes = [r for r in m.get("routes") or [] if r.get("path")]
    out, seen = [], set()
    for meth, path in _ROUTE.findall(text):
        segs = fdm.route_segments(path)
        if not segs or (meth, path) in seen or term not in " ".join(segs):
            continue
        seen.add((meth, path))
        if any(fdm.routes_match(segs, fdm.route_segments(r["path"])) for r in routes):
            continue                                            # an existing route: fine
        words = _route_words(path, term)
        twins = [r for r in routes if words and str(r.get("m") or "").upper() in ("", meth.upper())
                 and _route_words(r["path"], term) == words]
        if not twins or any(_base(r.get("f")) in touched for r in twins):
            continue
        t = twins[0]
        out.append({"contract_id": f"domain:{m.get('term')}", "kind": ENDPOINT,
                    "expected": f"use / extend the existing {(t.get('m') or meth).upper()} {t['path']} ({t.get('f')})",
                    "got": f"new {meth.upper()} {path}"})
    return out


def _field_hits(m: dict, text: str) -> list:
    props = {(p, c["n"]) for c in m.get("classes") or [] for p in c.get("props") or []}
    known = {p.lower() for p, _c in props}
    out, seen = [], set()
    for ident in _NEW_FIELD.findall(text):
        if ident.lower() in known or ident in seen:
            continue
        seen.add(ident)
        stem = tuple(t for t in fdm.tokens(ident) if t not in fdm.REPR_TOKENS)
        if len(stem) < 2:
            continue
        twins = sorted({(p, c) for p, c in props if tuple(t for t in fdm.tokens(p) if t not in fdm.REPR_TOKENS) == stem})
        if not twins or any(_near(text, p, _RETIRE) for p, _c in twins):
            continue
        out.append({"contract_id": f"domain:{m.get('term')}", "kind": FIELD,
                    "expected": (f"reuse {twins[0][1]}.{twins[0][0]} (already encodes it), or remove the old "
                                 f"field(s) in the same plan"),
                    "got": f"new field {ident} next to " + ", ".join(f"{c}.{p}" for p, c in twins[:4])})
    return out


def check(m: Optional[dict], plan_obj: Any, project_id: str = "") -> list:
    """[{contract_id, kind, expected, got}] - pure given the map."""
    if not m or not isinstance(plan_obj, dict):
        return []
    from v2.contracts.plan_scope_gate import plan_text  # noqa: PLC0415
    mp = plan_obj.get("machine_plan") or {}
    create = _paths(mp.get("files_to_create"))
    modify, delete = _paths(mp.get("files_to_modify")), _paths(mp.get("files_to_delete"))
    deleted = {_base(p) for p in delete}
    touched = {_base(p) for p in modify} | deleted
    files = ("files_to_create", "files_to_modify", "files_to_delete")
    text = plan_text({**plan_obj, "machine_plan": {k: v for k, v in mp.items() if k not in files}})
    return (_class_hits(m, create, touched, deleted, text, project_id) + _route_hits(m, text, touched)
            + _field_hits(m, text))[:8]


def directive(violations: list) -> str:
    lines = ["## CRITICAL - consolidate-before-add repair pass",
             "Your plan adds a PARALLEL implementation of a concept that already exists in this codebase "
             "(see the FEATURE DOMAIN MAP). Re-plan: change the canonical owner instead. Add something new "
             "ONLY if the same plan also deletes the duplicate it replaces (files_to_delete) and moves its "
             "callers - never leave two of the same thing:"]
    lines += [f"- {v['kind']}: {v['got']}. Expected: {v['expected']}." for v in violations]
    return "\n".join(lines)


def _session_text(session: Any) -> str:
    from v2.orchestration import feature_domain_io as _io  # noqa: PLC0415
    return _io._session_text(session if isinstance(session, dict) else None)


def violations(*, session: dict, plan_obj: Any, project_id: str = "", tenant_id: str = "") -> list:
    """The plan_gate hook. [] when off / no qualifying feature map / on error."""
    try:
        tenant = tenant_id or str((session or {}).get("tenant_id") or "")
        if not tenant or not enabled(tenant) or not isinstance(plan_obj, dict):
            return []
        from v2.contracts.plan_scope_gate import plan_text  # noqa: PLC0415
        from v2.orchestration import feature_domain_io as _io  # noqa: PLC0415
        mp = plan_obj.get("machine_plan") or {}
        text = " ".join([_session_text(session), " ".join(_paths(mp.get("files_to_create"))),
                         plan_text(plan_obj)[:3000]])
        out = []
        for m in _io.maps_for(tenant, text, str((session or {}).get("workspace_id") or "")):
            out += check(m, plan_obj, project_id)
        if out:
            _log.info("plan_consolidate_reject", project_id=str(project_id)[:20], kinds=[v["kind"] for v in out],
                      got=[v["got"][:80] for v in out][:4])
        return out
    except Exception as e:  # noqa: BLE001
        _log.warning("consolidate_gate_failed", error=str(e)[:160])
        return []


__all__ = ["CLASS", "ENDPOINT", "FIELD", "check", "directive", "enabled", "violations"]
