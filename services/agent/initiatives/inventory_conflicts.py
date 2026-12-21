"""initiatives/inventory_conflicts.py — decision-worthy conflicts (R4.4). Pure.

Rules (each conflict cites the places it found, file:line, so the owner can
decide in the second discussion — Phase 2b turns each answer into a decision):

  multiple_webhook_receivers  >= 2 endpoints in different files receive webhooks /
                              callbacks for the SAME provider
  duplicate_implementation    the same provider is integrated server-side in
                              >= 2 backend repos (repos that expose endpoints)
  cloned_code                 the same file (path tail + symbol set) exists in
                              >= 2 repos
  settings_two_backends       payment/provider settings or gateway config is
                              managed by >= 2 backend repos
  multiple_versions           FooV2 / FooV3 (and Foo) coexist in one repo; the
                              lower versions are marked superseded (a hint for
                              the health classifier, never a dead verdict)
"""
from __future__ import annotations

import re
from collections import defaultdict
from typing import Iterable

_WEBHOOK_RX = re.compile(r"webhook|callback|\bipn\b|notify|notification-url", re.I)
_VERSION_RX = re.compile(
    r"^(?P<base>[A-Za-z_][A-Za-z0-9_]*?)(?:V(?P<v>\d{1,2}))?"
    r"(?P<suffix>Command|Handler|Query|Service|Controller|Component|Dto|Request|Response)?$")


def _place(it: dict, sym: dict | None = None) -> str:
    line = (sym or {}).get("line") or it.get("line")
    loc = f"{it.get('repo')}/{it.get('file')}" + (f":{line}" if line else "")
    return loc + (f" ({sym.get('name')})" if sym else "")


def _endpoints(it: dict) -> list[dict]:
    return [s for s in it.get("symbols") or [] if s.get("kind") == "endpoint"]


_SERVER_EXT = re.compile(r"\.(?:cs|py|java|kt|go|rb|php|scala|rs)$", re.I)
_SETTINGS_EP_RX = re.compile(
    r"(?:gateway|payment|stripe|tamara|paypal|paymob|credimax|paytabs|tap|tabby|checkout)"
    r"[^ ]*(?:settings?|config|api|credentials?|keys?)", re.I)
_SETTINGS_FILE_RX = re.compile(r"(?:gateway|payment)[^/]*(?:settings?|config|serializer|view)",
                               re.I)


def is_server_file(fp: str) -> bool:
    fp = fp or ""
    if _SERVER_EXT.search(fp):
        return True
    return bool(re.search(r"\.(?:js|ts)$", fp)) and not re.search(
        r"(?:^|/)src/app/|\.component\.|\.spec\.|/views?/|/pages?/", fp)


def find(items: Iterable[dict], backend_repos: Iterable[str],
         strong: float = 0.85) -> tuple[list[dict], set]:
    """items = RELEVANT inventory items (file level + endpoint-level second-pass
    items). Returns (conflicts, superseded_item_keys)."""
    items = list(items)
    symbol_eps = [i for i in items if i.get("level") == "symbol"
                  and i.get("item_kind") == "endpoint"]
    items = [i for i in items if i.get("level", "file") == "file"]
    backends = set(backend_repos or ())
    conflicts: list[dict] = []

    # 1. multiple webhook receivers per provider (file endpoints + second-pass
    #    endpoint items of big route files such as urls.py / API.cs)
    hooks: dict = defaultdict(dict)
    eps = [(it, ep) for it in items for ep in _endpoints(it)]
    eps += [(it, (it.get("symbols") or [{}])[0] or {"name": it.get("item_name"),
                                                     "line": it.get("line")})
            for it in symbol_eps]
    n_eps = defaultdict(int)
    for it, _ep in eps:
        n_eps[(it["repo"], it["file"])] += 1
    for it, ep in eps:
        if not _WEBHOOK_RX.search(ep.get("name") or ""):
            continue
        provs = set(ep.get("providers") or [])
        if not provs and n_eps[(it["repo"], it["file"])] <= 2 and it.get("level") == "file":
            provs = set(it.get("providers") or [])  # a dedicated webhook controller
        for p in provs or {"unknown"}:
            hooks[p].setdefault((it["repo"], it["file"]), _place(it, ep))
    for p, places in sorted(hooks.items()):
        if p != "unknown" and len(places) >= 2:
            conflicts.append({"rule": "multiple_webhook_receivers", "provider": p,
                              "repos": sorted({r for r, _ in places}),
                              "places": sorted(places.values())[:12]})

    # 2. duplicate server-side implementations of a provider
    impl: dict = defaultdict(lambda: defaultdict(list))
    for it in items:
        if (it.get("role") not in ("integration", "webhook") or it["repo"] not in backends
                or not is_server_file(it.get("file") or "")
                or float(it.get("relevance") or 0) < strong):
            continue
        for p in it.get("providers") or []:
            impl[p][it["repo"]].append(_place(it))
    for p, by_repo in sorted(impl.items()):
        if len(by_repo) >= 2:
            conflicts.append({"rule": "duplicate_implementation", "provider": p,
                              "repos": sorted(by_repo),
                              "places": [pl for r in sorted(by_repo) for pl in by_repo[r][:3]]})

    # 3. cloned code across repos
    clones: dict = defaultdict(list)
    for it in items:
        names = frozenset(s.get("name") for s in it.get("symbols") or []
                          if s.get("kind") in ("class", "function", "endpoint"))
        if len(names) < 2:
            continue
        tail = "/".join((it.get("file") or "").split("/")[-3:])
        clones[(tail, names)].append(it)
    by_repos: dict = defaultdict(list)   # one conflict per set of repos sharing copies
    for (tail, _n), its in sorted(clones.items(), key=lambda kv: kv[0][0]):
        repos = tuple(sorted({i["repo"] for i in its}))
        if len(repos) >= 2:
            by_repos[repos].append((tail, its))
    for repos, groups in sorted(by_repos.items()):
        conflicts.append({"rule": "cloned_code", "provider": "", "repos": list(repos),
                          "files": len(groups), "file_tails": [t for t, _ in groups][:20],
                          "places": [_place(i) for _t, its in groups for i in its][:12]})

    # 4. settings managed in two backends
    sett: dict = defaultdict(list)
    for it in items:
        if it["repo"] not in backends or not is_server_file(it.get("file") or ""):
            continue
        hit = bool(_SETTINGS_FILE_RX.search(it.get("file") or "")) or any(
            _SETTINGS_EP_RX.search(ep.get("name") or "") for ep in _endpoints(it))
        if hit:
            sett[it["repo"]].append(_place(it))
    if len(sett) >= 2:
        conflicts.append({"rule": "settings_two_backends", "provider": "",
                          "repos": sorted(sett),
                          "places": [p for r in sorted(sett) for p in sett[r][:3]]})

    # 5. multiple versions in one repo
    fam: dict = defaultdict(list)
    for it in items:
        for s in it.get("symbols") or []:
            if s.get("kind") not in ("class", "function"):
                continue
            m = _VERSION_RX.match(s.get("name") or "")
            if not m or not m.group("suffix"):
                continue
            v = int(m.group("v") or 1)
            fam[(it["repo"], m.group("base"), m.group("suffix"))].append((v, it, s))
    superseded: set = set()
    for (repo, base, suffix), members in sorted(fam.items(), key=lambda kv: kv[0]):
        versions = sorted({v for v, _i, _s in members})
        if len(versions) < 2:
            continue
        top = versions[-1]
        for v, it, _s in members:
            if v < top:
                superseded.add(it["key"])
        seen_pl: dict = {}
        for _v, it, s in members:  # duplicate index rows of one symbol → one place
            seen_pl.setdefault((it["file"], s.get("name")), _place(it, s))
        conflicts.append({"rule": "multiple_versions", "provider": "", "repos": [repo],
                          "family": f"{base}V*{suffix}", "versions": versions,
                          "places": sorted(seen_pl.values())[:8]})
    return conflicts, superseded
