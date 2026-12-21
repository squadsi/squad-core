"""Feature domain map from CODE.

Acme funnels root cause RC1/RC2 (~/projects/acad-audit/rootcause.md): the planner's only system map
(workspace REASONING.md) was generated from repo descriptions and was wrong on exactly that feature. It said
funnel generation is "frontend -> AI Project" (the code: V1 AIFunnelController -> AiFunnelGenerator ->
FunnelStepPageSeeder) and that Stripe checkout in V1 is a mistake (the code: V1 FunnelPaymentsController runs
Stripe). With no canonical owner per concept, every request added one more layer: 6 "next step"
representations, 10+ step-graph classes, 2 AiFunnelGenerator.

This module is PURE: given the code-index rows of one feature (classes, endpoints, files with their http
calls), name references and the workspace REASONING.md it builds

    concept -> canonical owner (project, class/file, endpoints) -> other implementations (parallel / unused)
    fields with several representations on one entity
    front -> back calls (resolved to a route) and calls that resolve to no route (broken)
    external services per project (Stripe, OpenAI ...)
    REASONING.md lines the code contradicts (code wins)

and renders it as the binding "FEATURE DOMAIN MAP" planner section. IO, caching and the feature-term pick live
in feature_domain_io.py; the consolidate-before-add plan gate (fix #5b) reads the same map
(v2/contracts/consolidate_gate.py).

Compact node shape (also what the replay dump stores):
    {"k": "class"|"endpoint"|"file", "n": name, "p": project_id, "f": file_path,
     "m": method, "path": route, "hc": [{"m", "u"}], "props": [..], "ext": ["stripe", ..]}
"""
from __future__ import annotations

import re
from collections import Counter, defaultdict
from typing import Any, Iterable, Optional

VERSION = 1
MAX_RENDER = 5200

# Concept lexicon - generic product capabilities (order = tie priority).
CAPS: dict = {
    "step-graph": ("Step linking / next-step graph", frozenset({
        "step", "next", "graph", "chain", "routing", "branch", "branching", "link", "linking",
        "progression", "stage", "loop", "sequence", "navigation", "transition", "prev", "previous", "flow"})),
    "generation": ("Generation (AI / seeding)", frozenset({
        "generate", "generated", "generating", "generator", "generation", "compose", "composer", "ai", "llm",
        "prompt", "seed",
        "seeder", "suggest", "suggestion", "openai", "gpt", "claude"})),
    "payment": ("Payment / checkout", frozenset({
        "payment", "pay", "checkout", "stripe", "price", "pricing", "coupon", "upsell",
        "downsell", "bump", "invoice", "subscription", "cart", "refund", "paypal", "purchase"})),
    "template": ("Templates", frozenset({"template", "preset", "theme"})),
    "page-content": ("Pages / blocks / editor", frozenset({
        "page", "block", "editor", "element", "section", "layout", "widget", "canvas", "magic"})),
    "analytics": ("Analytics / tracking", frozenset({
        "analytic", "stat", "metric", "tracking", "track", "conversion", "visit"})),
    "publish": ("Publishing / domains", frozenset({"publish", "published", "domain", "slug"})),
    "notification": ("Notifications", frozenset({"email", "notification", "notify", "sms", "whatsapp"})),
}
_ROLE_CAP = {"generator": "generation", "seeder": "generation", "validator": "step-graph",
             "router": "step-graph", "walker": "step-graph", "editor": "page-content",
             "renderer": "page-content"}
ROLES = {"validator": "validator", "checker": "validator", "verifier": "validator", "guard": "validator",
         "generator": "generator", "composer": "generator", "seeder": "seeder", "controller": "controller",
         "service": "service", "manager": "service", "handler": "handler", "repository": "repository",
         "router": "router", "resolver": "resolver", "mapper": "mapper", "builder": "builder",
         "factory": "factory", "engine": "engine", "processor": "processor", "client": "client",
         "store": "store", "component": "component", "editor": "editor", "renderer": "renderer",
         "walker": "walker", "calculator": "calculator", "provider": "provider", "helper": "helper",
         "map": "map", "chain": "chain", "branching": "branching", "routing": "routing"}
_SKIP_SUFFIX = ("dto", "request", "response", "model", "entity", "vm", "viewmodel", "option", "setting",
                "exception", "enum", "attribute", "test", "mock", "fake", "spec", "migration", "snapshot",
                "extension", "constant", "configuration", "profile", "module", "arg", "result", "input",
                "output", "payload", "prop", "type", "state")
_SKIP_PATH = re.compile(r"(^|/)(tests?|__tests__|specs?|migrations?|node_modules|dist|bin|obj)(/|$)|"
                        r"\.(spec|test)\.[a-z]+$|Tests?\.cs$", re.I)
REPR_TOKENS = frozenset({"id", "order", "json", "list", "index", "ref", "key", "number", "no", "yes",
                         "on", "true", "false", "rule", "ordered", "value", "str", "string"})
EXT = {"stripe": "Stripe", "openai": "OpenAI", "anthropic": "Anthropic", "paypal": "PayPal",
       "twilio": "Twilio", "sendgrid": "SendGrid", "paymob": "Paymob"}
_NEG = re.compile(r"\b(never|not|mistake|don'?t|do not|shouldn'?t|should not|isn'?t|is not|avoid|"
                  r"must not|forbidden)\b", re.I)
_ROUTE_CUE = re.compile(r"→|->|=>|\b(handled by|lives in|lives on|is done (?:in|by)|goes (?:to|through)|"
                        r"owned by|owns|served by|belongs? (?:in|to|here)|happens in|via|through|runs in|calls|"
                        r"put it here)\b", re.I)
_OWN_CUE = re.compile(r"\b(owns|put it here|belongs? here)\b", re.I)
_NEG_SECTION = re.compile(r"mistake|avoid|don'?t|never|anti-?pattern", re.I)


# ── tokens ──────────────────────────────────────────────────────────────────

def singular(t: str) -> str:
    if len(t) > 4 and t.endswith("ies"):
        return t[:-3] + "y"
    if len(t) > 3 and t.endswith("s") and not t.endswith(("ss", "us", "is")):
        return t[:-1]
    return t


def tokens(name: Any) -> list:
    """Camel / Pascal / kebab / snake identifier -> lower-case singular tokens."""
    s = str(name or "").rsplit("/", 1)[-1]
    s = re.sub(r"(\.(component|service|module|controller|page|guard|store))?\.[A-Za-z]{1,5}$", "", s)
    raw = re.findall(r"[A-Z]+(?=[A-Z][a-z])|[A-Z]?[a-z]+|[A-Z]+|\d+", s)
    return [singular(t.lower()) for t in raw if t]


def role_of(name: Any) -> str:
    toks = tokens(name)
    return ROLES.get(toks[-1], "") if toks else ""


def is_logic_class(name: str, path: str = "") -> bool:
    """A class that implements behaviour (not a DTO / test / interface / migration)."""
    if not name or re.match(r"^I[A-Z][a-z]", name) or _SKIP_PATH.search(path or ""):
        return False
    toks = tokens(name)
    return bool(toks) and toks[-1] not in _SKIP_SUFFIX


def cap_of(name: str, term: str = "") -> str:
    """The concept a class / route name is about ('' = none)."""
    toks = [t for t in tokens(name) if t != singular(term.lower())]
    score: Counter = Counter()
    for t in toks:
        for key, (_label, words) in CAPS.items():
            if t in words:
                score[key] += 1
    role = ROLES.get(toks[-1], "") if toks else ""
    if not score:
        return ""                     # a role alone (CustomAmountValidator) says nothing about the concept
    if role in _ROLE_CAP:
        score[_ROLE_CAP[role]] += 1
    best = max(score.values())
    return next(k for k in CAPS if score.get(k) == best)


def entity_tokens(name: Any, term: str = "") -> frozenset:
    """What a class is about: its tokens minus the feature word, the role suffix and generic words."""
    toks = tokens(name)
    if toks and toks[-1] in ROLES:
        toks = toks[:-1]
    t = singular(str(term or "").lower())
    return frozenset(x for x in toks if x != t and x not in ("aca", "fun", "def", "base", "default", "impl", "v"))


def route_segments(path: Any) -> list:
    """'/v1/funnels/{id}/steps?x=1' -> ['funnels', '*', 'steps'] (params, $-expressions, numbers -> '*')."""
    p = re.sub(r"^[a-z]+://[^/]+", "", str(path or "").strip(), flags=re.I).split("?", 1)[0]
    p = re.sub(r"\$\{[^}]*\}", "*", p)
    out = []
    for s in p.split("/"):
        s = s.strip().strip("'\"\x60")
        if len(s) > 1 and "*" in s and not s.startswith("*"):
            s = s.split("*", 1)[0]                        # "analytics$-qs" -> "analytics"
        if not s or s in ("api", "~"):
            continue
        if re.fullmatch(r"v\d+(\.\d+)?", s, re.I):
            continue
        out.append("*" if (s.startswith(("{", ":", "*", "[")) or s.isdigit() or "+" in s) else s.lower())
    return out


def routes_match(call: list, route: list) -> bool:
    """A call matches a route when the shorter is a suffix of the longer (base-URL prefixes differ)."""
    if not call or not route:
        return False
    a, b = (call, route) if len(call) <= len(route) else (route, call)
    if len(a) < 2 and len(b) > 1:
        return False
    pairs = list(zip(reversed(a), reversed(b)))
    lits = sum(1 for x, y in pairs if x == y and x != "*")
    # at least two literal segments agree (or every literal of a short path): a run of wildcards
    # ("$-base/$-id/x") must not match any route
    need = max(1, min(2, sum(1 for x in a if x != "*")))
    return lits >= need and all(x == y or "*" in (x, y) for x, y in pairs)


# ── the map ─────────────────────────────────────────────────────────────────

def _pname(projects: dict, pid: Any) -> str:
    return str((projects.get(pid) or {}).get("name") or pid or "?")


_UI_TAIL = ("component", "pipe", "directive", "dialog")


def is_ui(name: str) -> bool:
    toks = tokens(name)
    return bool(toks) and toks[-1] in _UI_TAIL


def _feature_nodes(nodes: Iterable, term: str, pids: Optional[set] = None) -> tuple:
    t = term.lower()
    classes, endpoints, files = [], [], []
    for n in nodes or []:
        if not isinstance(n, dict) or (pids and n.get("p") not in pids):    # removed / foreign repos
            continue
        k, name, path = n.get("k"), str(n.get("n") or ""), str(n.get("f") or "")
        if k == "class" and is_logic_class(name, path) and (t in name.lower() or t in path.lower()):
            classes.append(n)
        elif k == "endpoint" and (t in str(n.get("path") or "").lower() or t in path.lower()):
            endpoints.append(n)
        elif k == "file" and n.get("hc"):
            files.append(n)
    return classes, endpoints, files


def front_calls(files: list, endpoints: list, all_endpoints: Optional[list], term: str) -> tuple:
    """([{from, to, method, url, route, file}], [broken {from, method, url, file}]) for calls naming the term."""
    idx = [(route_segments(e.get("path")), e) for e in (all_endpoints or endpoints) if e.get("path")]
    ok, broken = [], []
    for f in files:
        for h in f.get("hc") or []:
            url = str((h or {}).get("u") or "")
            if term.lower() not in url.lower():
                continue
            segs = route_segments(url)
            m = str((h or {}).get("m") or "").upper()
            mm = "" if m in ("ANY", "*") else m
            hit = next((e for s, e in idx if routes_match(segs, s)
                        and (not mm or not e.get("m") or str(e.get("m")).upper() in (mm, "ANY"))), None)
            row = {"from": f.get("p"), "method": m, "url": url[:120], "file": f.get("f")}
            if hit is not None:
                ok.append({**row, "to": hit.get("p"), "route": hit.get("path"), "to_file": hit.get("f")})
            elif len(segs) >= 2:
                broken.append(row)
    return ok, broken


def _owner(cap: str, cls: list, eps: list, calls: list) -> str:
    score: Counter = Counter()
    for c in cls:
        score[c.get("p")] += 1
    for e in eps:
        score[e.get("p")] += 2
    for c in calls:
        if c.get("cap") == cap:
            score[c.get("to")] += 5
    if not score:
        return ""
    return max(sorted(score, key=str), key=lambda p: score[p])


def refs_out(name: str, own_file: Any, refs: dict) -> int:
    return sum(1 for (_p, f) in (refs.get(name) or ()) if f != own_file)


def representations(classes: list, min_props: int = 3) -> list:
    """Fields of ONE class that encode the same thing several ways (nextStepOnYes / nextStepId / ...)."""
    out = []
    for c in classes:
        groups: dict = defaultdict(list)
        for p in c.get("props") or []:
            stem = tuple(t for t in tokens(p) if t not in REPR_TOKENS)
            if stem:
                groups[stem].append(p)
        for stem, props in groups.items():
            if len(set(props)) >= min_props:
                out.append({"class": c.get("n"), "project": c.get("p"), "file": c.get("f"),
                            "stem": " ".join(stem), "props": sorted(set(props))})
    return out


# Invoked by the framework, not by name (routing / mediator / DI): a zero name-reference count says nothing.
_FRAMEWORK_ROLES = frozenset({"controller", "handler", "component"})
_FRAMEWORK_TAIL = ("command", "query", "event", "consumer", "job", "hub", "middleware", "page")


def can_tell_unused(name: str) -> bool:
    toks = tokens(name)
    return bool(toks) and ROLES.get(toks[-1], "") not in _FRAMEWORK_ROLES and toks[-1] not in _FRAMEWORK_TAIL


def _concept(cap: str, label: str, cls: list, eps: list, calls: list, projects: dict, refs: dict) -> dict:
    owner = _owner(cap, cls, eps, calls)
    # canonical = the most referenced BEHAVIOUR class of the owner (a service / validator / generator ...),
    # entities and commands only when the owner has nothing else
    mine = sorted([c for c in cls if c.get("p") == owner],
                  key=lambda c: (role_of(c["n"]) in ("", "controller", "handler"), -refs_out(c["n"], c.get("f"), refs),
                                 c["n"]))
    can = mine[0] if mine else None
    others = [{"name": c["n"], "project": c.get("p"), "file": c.get("f"), "role": role_of(c["n"]),
               "unused": bool(refs) and can_tell_unused(c["n"]) and refs_out(c["n"], c.get("f"), refs) == 0,
               "same_name": bool(can and c["n"] == can["n"])}
              for c in cls if c is not can and not is_ui(c["n"])]          # UI views are a layer, not a duplicate
    beh = [c for c in cls if role_of(c["n"]) and not is_ui(c["n"])]     # services / controllers: real usage
    crole = role_of(can["n"]) if can else ""
    others.sort(key=lambda o: (not o["same_name"], o["project"] == owner, not (o["role"] and o["role"] == crole),
                               not o["unused"], o["name"]))
    return {
        "key": cap, "label": label, "owner": owner, "owner_name": _pname(projects, owner),
        "canonical": ({"name": can["n"], "file": can.get("f"), "role": role_of(can["n"])} if can else None),
        "endpoints": [{"m": e.get("m"), "path": e.get("path"), "project": e.get("p"), "file": e.get("f")}
                      for e in eps][:40],
        "others": others[:40], "n_classes": len(cls),
        "ext": sorted({x for n in beh + eps for x in (n.get("ext") or [])}),
        "ext_by_project": {str(p): sorted({x for n in beh + eps if n.get("p") == p for x in (n.get("ext") or [])})
                           for p in {n.get("p") for n in beh + eps}},
    }


def build(term: str, nodes: list, *, endpoints_all: Optional[list] = None, projects: Optional[dict] = None,
          refs: Optional[dict] = None, reasoning: str = "", shas: Optional[dict] = None) -> dict:
    """The feature domain map (pure). projects = {pid: {name, aliases?}}; refs = {name: [(pid, file)]}."""
    projects, refs = dict(projects or {}), dict(refs or {})
    classes, endpoints, files = _feature_nodes(nodes, term, set(projects) or None)
    calls, broken = front_calls(files, endpoints, endpoints_all or [], term)
    for c in calls:
        c["cap"] = cap_of(" ".join(route_segments(c.get("route"))), term)
    concepts = []
    for cap, (label, _w) in CAPS.items():
        cls = [c for c in classes if cap_of(c["n"], term) == cap]
        eps = [e for e in endpoints if cap_of(" ".join(route_segments(e.get("path"))), term) == cap]
        if cls or eps:
            concepts.append(_concept(cap, label, cls, eps, calls, projects, refs))
    names = Counter(c["n"] for c in classes)
    dup = sorted({c["n"] for c in classes if names[c["n"]] > 1
                  and len({x.get("p") for x in classes if x["n"] == c["n"]}) > 1})
    m = {"version": VERSION, "term": term, "shas": dict(shas or {}), "concepts": concepts,
         "duplicate_names": [{"name": n, "where": sorted({(str(x.get("p")), str(x.get("f"))) for x in classes
                                                          if x["n"] == n})} for n in dup][:20],
         "representations": representations(classes)[:20],
         "calls": _call_summary(calls), "broken_calls": broken[:25],
         "classes": [{"n": c["n"], "p": c.get("p"), "f": c.get("f"), "role": role_of(c["n"]),
                      "props": (c.get("props") or [])[:60]} for c in classes][:1500],
         "routes": [{"m": e.get("m"), "path": e.get("path"), "p": e.get("p"), "f": e.get("f")}
                    for e in endpoints][:1500],
         "projects": {str(p): {"name": _pname(projects, p)} for p in projects},
         "n_files": len({(n.get("p"), n.get("f")) for n in classes + endpoints}),
         "n_projects": len({n.get("p") for n in classes + endpoints})}
    m["doc_conflicts"] = doc_conflicts(reasoning, m, projects)
    return m


def _call_summary(calls: list) -> list:
    agg: dict = {}
    for c in calls:
        k = (c.get("from"), c.get("to"))
        a = agg.setdefault(k, {"from": k[0], "to": k[1], "n": 0, "examples": []})
        a["n"] += 1
        ex = f"{c.get('method') or ''} {c.get('route')}".strip()
        if len(a["examples"]) < 3 and ex not in a["examples"]:
            a["examples"].append(ex)
    return sorted(agg.values(), key=lambda a: -a["n"])[:12]


def qualifies(m: Optional[dict], min_files: int = 8) -> bool:
    """Only a feature that already exists in >= 2 projects or > min_files files gets a map."""
    return bool(m) and bool(m.get("concepts")) and (
        int(m.get("n_projects") or 0) >= 2 or int(m.get("n_files") or 0) > min_files)


# ── REASONING.md vs code ───────────────────────────────────────────────────

def _words(a: str) -> list:
    return [t.lower() for t in re.findall(r"[A-Za-z]+|\d+", re.sub(r"([a-z])([A-Z0-9])", r"\1 \2", a or ""))]


def alias_patterns(projects: dict) -> dict:
    """{pid: [word-boundary patterns]} - full name, aliases, and the name minus the tokens most projects
    share ('Acme V1' -> 'v1'); a 2-char alias only when it carries a digit."""
    toks = {pid: _words(str((p or {}).get("name") or "")) for pid, p in (projects or {}).items()}
    seen = Counter(t for v in toks.values() for t in set(v))
    common = {t for t, n in seen.items() if len(toks) > 1 and n >= max(2, (len(toks) + 1) // 2)}
    out: dict = {}
    for pid, p in (projects or {}).items():
        alias = [str((p or {}).get("name") or "")] + [str(a) for a in ((p or {}).get("aliases") or []) if a]
        rest = [t for t in toks[pid] if t not in common]
        if rest:
            alias.append(" ".join(rest))
        pats = []
        for a in alias:
            parts = _words(a)
            joined = "".join(parts)
            if not parts or joined in ("app", "api", "web") or (
                    len(joined) < 3 and not any(ch.isdigit() for ch in joined)):
                continue
            pats.append(re.compile(r"(?<![a-z0-9])" + r"[\s_\-.]*".join(map(re.escape, parts))
                                   + r"(?![a-z0-9])", re.I))
        out[pid] = pats
    return out


def _mentions(text: str, pats: dict) -> set:
    return {pid for pid, ps in pats.items() if any(p.search(text) for p in ps)}


def _toks(low: str) -> set:
    return {singular(t) for t in re.findall(r"[a-z]+", low)}


def _caps_in(low: str, term: str = "", window: int = 0) -> set:
    """Concepts a line talks about; with window, only concept words within 'window' words of the term."""
    seq = [singular(t) for t in re.findall(r"[a-z]+", low)]
    if not window:
        return {k for k, (_l, words) in CAPS.items() if set(seq) & words}
    at = [i for i, t in enumerate(seq) if t == term]
    return {k for k, (_l, words) in CAPS.items()
            if any(t in words and any(abs(i - j) <= window for j in at) for i, t in enumerate(seq))}


def _ext_words(low: str) -> set:
    return {k for k in EXT if re.search(rf"\b{k}\b", low)}


def doc_conflicts(reasoning: str, m: dict, projects: dict) -> list:
    """REASONING.md lines the code contradicts. A: the line routes a concept of this feature to project Q
    while the code's owner is P (and P is not named). B: the line says a concept must not / never live in P
    (or in the P section) while the code's owner of that concept IS P (and it is this feature, or the line
    names an external service P uses for it)."""
    if not reasoning or not m.get("concepts"):
        return []
    pats = alias_patterns(projects)
    owners = {c["key"]: c for c in m["concepts"] if c.get("owner")}
    term = singular(str(m.get("term") or "").lower())
    out, section, seen, neg_ctx = [], set(), set(), False
    for raw in str(reasoning).splitlines():
        line = raw.strip()
        if not line:
            continue
        if line.startswith("#"):
            if len(line) - len(line.lstrip("#")) <= 2:          # a top section: "Common mistakes to avoid" ...
                neg_ctx = bool(_NEG_SECTION.search(line))
            section = _mentions(line, pats)
            continue
        low = line.lower()
        named = _mentions(line, pats)
        neg = bool(_NEG.search(line)) or neg_ctx
        # "Owns: ..." under a project's heading routes the concept to that project
        doc_pids = named or (section if _OWN_CUE.search(line) else set())
        has_term = bool(term) and term in _toks(low)
        near = _caps_in(low, term, 2) if has_term else set()
        for cap in sorted(_caps_in(low) & set(owners)):
            c, hit = owners[cap], None
            p = c["owner"]
            ext = set(c.get("ext_by_project", {}).get(str(p)) or []) & _ext_words(low)
            if cap in near and doc_pids and p not in doc_pids and _ROUTE_CUE.search(line) and not neg:
                hit = _conflict(line, c, sorted(doc_pids), "routes it elsewhere")
            elif neg and (p in named or p in section) and (ext or (has_term and _NEG.search(line))):
                hit = _conflict(line, c, [p], "says it must not be there")
            if hit and (hit["doc"], cap) not in seen:
                seen.add((hit["doc"], cap))
                out.append(hit)
    return out[:12]


def _conflict(line: str, c: dict, named: list, why: str) -> dict:
    can = c.get("canonical") or {}
    ev = can.get("file") or ((c.get("endpoints") or [{}])[0].get("file")) or ""
    ext = c.get("ext_by_project", {}).get(str(c["owner"])) or []
    return {"doc": line[:240], "concept": c["key"], "label": c["label"], "doc_projects": named, "why": why,
            "code_owner": c["owner"], "code_owner_name": c["owner_name"], "evidence": ev,
            "ext": [EXT.get(x, x) for x in ext]}


# ── render ──────────────────────────────────────────────────────────────────

def _n(m: dict, pid: Any) -> str:
    return str(((m.get("projects") or {}).get(str(pid)) or {}).get("name") or pid or "?")


def _concept_line(m: dict, c: dict) -> str:
    can = c.get("canonical") or {}
    eps = [f"{(e.get('m') or '').upper()} {e.get('path')}".strip() for e in c.get("endpoints") or []
           if e.get("project") == c.get("owner")][:2]
    line = f"- {c['label']}: OWNER {c['owner_name']}"
    if can:
        line += f" - {can['name']} ({can.get('file')})"
    if eps:
        line += " - " + "; ".join(eps)
    if c.get("ext"):
        line += " - uses " + ", ".join(EXT.get(x, x) for x in c["ext"])
    oth = c.get("others") or []
    if oth:
        shown = [f"{o['name']} ({_n(m, o['project'])}{', unused' if o.get('unused') else ''}"
                 f"{', SAME NAME' if o.get('same_name') else ''})" for o in oth[:4]]
        line += f". Also implemented by {len(oth)} other class(es): " + ", ".join(shown)
        line += " ..." if len(oth) > 4 else ""
    return line


def render(m: Optional[dict], limit: int = MAX_RENDER) -> str:
    """The binding planner section (English; planner-facing)."""
    if not m or not m.get("concepts"):
        return ""
    shas = ", ".join(f"{k}@{v}" for k, v in sorted((m.get("shas") or {}).items()))[:200]
    out = [f"## FEATURE DOMAIN MAP - \"{m.get('term') or '?'}\" (built from the code index"
           f"{(' @ ' + shas) if shas else ''}; binding. Where REASONING.md or any other doc disagrees, "
           "THIS MAP WINS)"]
    if m.get("doc_conflicts"):
        out.append("CODE OVERRIDES DOC - REASONING.md is wrong here, follow the code:")
        said: set = set()
        for d in m["doc_conflicts"][:8]:
            if d["doc"] in said:
                continue                                  # one line per doc sentence
            said.add(d["doc"])
            out.append(f"- doc says: \"{d['doc'][:160]}\" -> code: {d['label']} of this feature is owned by "
                       f"{d['code_owner_name']}" + (f" ({d['evidence']})" if d.get("evidence") else "")
                       + (f", uses {', '.join(d['ext'])}" if d.get("ext") else "") + ".")
    if m.get("broken_calls"):
        out.append("Front calls that resolve to NO route (broken today - fix or remove, never add a parallel one): "
                   + "; ".join(f"{b['method']} {b['url']} ({_n(m, b['from'])} {str(b['file']).rsplit('/', 1)[-1]})"
                               for b in m["broken_calls"][:6]))
    out.append("Concept -> canonical owner -> other implementations:")
    out += [_concept_line(m, c) for c in m["concepts"]]
    for d in m.get("duplicate_names") or []:
        out.append(f"- DUPLICATE class name {d['name']} in: "
                   + "; ".join(f"{_n(m, p)} {f}" for p, f in d["where"][:3]))
    reps = m.get("representations") or []
    if reps:
        out.append("Fields that already encode the same thing several ways (do NOT add another one):")
        out += [f"- {r['class']}: {', '.join(r['props'][:8])}" for r in reps[:6]]
    if m.get("calls"):
        out.append("Front -> back calls (from code): " + "; ".join(
            f"{_n(m, a['from'])} -> {_n(m, a['to'])}: {a['n']} call(s) (e.g. {', '.join(a['examples'][:2])})"
            for a in m["calls"][:5]))
    out.append("RULES: change the CANONICAL owner of a concept. Do NOT add a new class, endpoint, service or "
               "field for a concept listed above next to the existing one(s). A new one is allowed only when "
               "the SAME plan modifies the canonical file to use it or deletes the duplicate it replaces. "
               "Plans that add a parallel implementation are rejected and re-planned.")
    text = "\n".join(out)
    return text if len(text) <= limit else text[:limit - 40].rsplit("\n", 1)[0] + "\n[domain map truncated]"


__all__ = ["CAPS", "EXT", "REPR_TOKENS", "ROLES", "alias_patterns", "build", "cap_of", "doc_conflicts", "entity_tokens",
           "front_calls", "is_logic_class", "qualifies", "refs_out", "render", "representations", "role_of",
           "route_segments", "routes_match", "singular", "tokens"]
