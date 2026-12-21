"""Repo-context evidence for the contract engine (contract-engine P2b, "reduce GREY").

The P2 engine judged each party from its DIFF (+ the full text of the changed
files). Prod replay (26 finalize specs, 12 GREY) showed the GREY was mostly the
engine not seeing code that already exists in the party's checkout:

  * ROUTE INDEX - the producer route pre-exists in a
    controller the todo did not touch ([HttpPost("x")] in an unchanged
    controller while the diff only edited a service; the atlas missed it).
  * PRODUCER SEARCH - the contract names the wrong
    producer; another project of the SAME spec serves the route (built by its
    own todo) -> never "promised but never built".
  * REACHABLE CALLS - the consumer's HTTP call
    lives in an unchanged service file and the changed code calls that service
    method (this._reports.getGranted(id)).
  * CONFIG URL - the consumer todo configures the
    endpoint as a URL in config/settings (JWKS_URL=https://auth.x.com/.well-known/jwks.json,
    LOGIN_URL = ISSUER.rstrip("/") + "/login") whose host binds to the producer.

Every helper here only ever produces evidence that a contract endpoint IS
served / IS called as declared (GREEN). None of them can create a RED: absence
from a bounded checkout scan proves nothing. Pure, never raises.
"""
from __future__ import annotations

import re

from observability.logging import get_logger

from .full_files import REPO_PREFIX, repo_files

_log = get_logger("squadcode.contracts.repo_evidence")
_TRUTHY = {"1", "true", "on", "yes", "enabled"}
_CODE_EXT = (".py", ".cs", ".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".php", ".rb", ".go",
             ".java", ".kt")


def _flag(name: str) -> bool:
    import os  # noqa: PLC0415
    return os.getenv(name, "on").strip().lower() in _TRUTHY


def route_index_on() -> bool:
    """producer routes served by unchanged checkout files."""
    return True


def producer_search_on() -> bool:
    """search every spec project before 'never built'."""
    return True


def reachable_calls_on() -> bool:
    """consumer calls in unchanged files the diff calls into."""
    return True


def config_bind_on() -> bool:
    """endpoint URLs written into config/settings files."""
    return True



# -- route index -------------------------------------------------------------------

_MEMO: dict = {}


def repo_route_facts(full_files: dict | None, project: dict | None = None) -> list:
    """Producer routes the party's checkout serves: every route registered in
    the CURRENT text of its changed files and of the @repo/ files that quote a
    contract path. Weak routes (unresolved / param-only / leading param) dropped.
    Memoised per (project, file set) - finalize asks once per contract row."""
    key = ((project or {}).get("id"), tuple(sorted((str(k), hash(v)) for k, v in (full_files or {}).items()
                                                   if isinstance(v, str))))
    if key in _MEMO:
        return list(_MEMO[key])
    out = _repo_route_facts(full_files, project)
    if len(_MEMO) > 64:
        _MEMO.clear()
    _MEMO[key] = list(out)
    return out


def _repo_route_facts(full_files: dict | None, project: dict | None = None) -> list:
    try:
        from .registry import producer_facts_for_diff  # noqa: PLC0415
        from .treaty_support import weak_route  # noqa: PLC0415
        files: dict = {}
        for k, v in (full_files or {}).items():
            if not isinstance(v, str) or not v:
                continue
            k = str(k)
            if k.startswith(REPO_PREFIX):
                files[k[len(REPO_PREFIX):]] = v
            else:
                files.setdefault(k, v)          # changed files + @ctx/ modules (constants, mounts)
        if not any(not k.startswith("@") for k in files):
            return []
        return [f for f in producer_facts_for_diff(files, project)
                if not weak_route(getattr(f, "url", "") or "")]
    except Exception as e:  # noqa: BLE001
        _log.warning("repo_route_facts_failed", error=str(e)[:160])
        return []


def _segs(path: str) -> list:
    out = []
    for s in str(path or "").split("?")[0].split("#")[0].strip("/").split("/"):
        s = s.strip().lower()
        if s:
            out.append("{}" if s.startswith(("{", "<", ":")) or "*" in s else s)
    return out


def route_covers(contract_path: str, route_path: str) -> bool:
    """STRICT agreement for evidence of presence: every literal segment of the
    contract is the SAME literal in the route (a route param never stands in
    for a contract literal - /v1/payments/{id} does not serve
    /v1/payments/stripe-webhook) and params align with params. A missing global
    prefix on either side is tolerated only when >= 2 literal segments match."""
    a, b = _segs(contract_path), _segs(route_path)
    if not a or not b:
        return False

    def _eq(x, y):
        return len(x) == len(y) and all(p == q for p, q in zip(x, y))
    if _eq(a, b):
        return True
    short, long_ = (a, b) if len(a) < len(b) else (b, a)
    return _eq(short, long_[len(long_) - len(short):]) and sum(1 for s in short if s != "{}") >= 2


def served_in_repo(method: str, path: str, full_files: dict | None, project: dict | None = None,
                   require_repo: bool = True):
    """The fact proving (method, path) is served by this checkout, or None."""
    if require_repo and not repo_files(full_files):
        return None
    m = str(method or "").upper()
    for f in repo_route_facts(full_files, project):
        fm = (f.method or "").upper()
        if (fm == m or fm == "ANY") and route_covers(path, f.url or ""):
            return f
    return None


# -- reachable consumer calls ---------------------------------------------------------

_FN_DEF_RES = (
    re.compile(r"^\s*(?:async\s+)?def\s+(?P<n>[A-Za-z_]\w*)\s*\("),
    re.compile(r"^\s*(?:export\s+)?(?:async\s+)?function\s*\*?\s*(?P<n>[A-Za-z_$][\w$]*)\s*[<(]"),
    re.compile(r"^\s*(?:(?:public|private|protected|static|async|override|readonly)\s+)*"
               r"(?P<n>[A-Za-z_$][\w$]*)\s*(?:<[^<>()]{0,80}>)?\s*\([^()]{0,300}\)\s*(?::\s*[^{=;]{1,200})?\{"),
    re.compile(r"^\s*(?:(?:public|private|protected|static|readonly)\s+)*(?:const\s+|let\s+)?"
               r"(?P<n>[A-Za-z_$][\w$]*)\s*[:=]\s*(?:async\s*)?\([^()]{0,300}\)\s*(?::\s*[^=]{1,120})?=>"),
)
_NOT_FN = frozenset({"if", "for", "while", "switch", "catch", "return", "function", "constructor",
                     "else", "do", "try", "with", "elif", "super", "this"})
_GENERIC_NAMES = frozenset({"get", "post", "put", "patch", "delete", "list", "load", "init", "run",
                            "call", "send", "fetch", "request", "create", "update", "remove",
                            "main", "handle", "handler", "execute", "subscribe", "pipe", "map",
                            "next", "then", "ngOnInit", "render", "index", "show", "save"})


def enclosing_function(text: str, line_no: int) -> str:
    """Name of the function / method whose body holds 1-based line_no."""
    lines = (text or "").splitlines()
    for i in range(min(line_no, len(lines)) - 1, max(-1, line_no - 400), -1):
        ln = lines[i]
        if len(ln) > 600:
            continue
        for rx in _FN_DEF_RES:
            m = rx.match(ln)
            if m and m.group("n") not in _NOT_FN:
                return m.group("n")
    return ""


def _added_identifiers(diff_files: dict | None) -> set:
    from .diff_walk import added_lines_for  # noqa: PLC0415
    out: set = set()
    for p, d in (diff_files or {}).items():
        try:
            for _n, t in added_lines_for(str(p), d or ""):
                out.update(re.findall(r"[A-Za-z_$][\w$]{3,}", t or ""))
        except Exception as e:  # noqa: BLE001
            _log.debug("repo_evidence_added_ids_failed", error=str(e)[:100])
    return out


def reachable_consumer_facts(cons_diff: dict | None, full_files: dict | None,
                             project: dict | None = None) -> list:
    """Consumer calls in UNCHANGED checkout files (@repo/) whose enclosing
    function is called by the party's changed code (an added line names it)."""
    try:
        rf = {p: t for p, t in repo_files(full_files).items() if p.endswith(_CODE_EXT)}
        if not rf:
            return []
        from .registry import consumer_facts_for_diff  # noqa: PLC0415
        world: dict = dict(rf)
        for k, v in (full_files or {}).items():
            if isinstance(v, str) and not str(k).startswith(REPO_PREFIX):
                world.setdefault(str(k), v)      # changed files + @ctx/: constants only
        called = _added_identifiers(cons_diff) - _GENERIC_NAMES
        out = []
        for f in consumer_facts_for_diff(world, project):
            fp = str(getattr(f, "file_path", "") or "")
            if fp not in rf:
                continue
            fn = enclosing_function(rf[fp], int(getattr(f, "line_no", 0) or 0))
            if fn and fn in called:
                out.append(f)
        return out
    except Exception as e:  # noqa: BLE001
        _log.warning("reachable_consumer_facts_failed", error=str(e)[:160])
        return []


# -- config URL references --------------------------------------------------------------

_ABS_URL_RE = re.compile(r"https?://(?P<host>[A-Za-z0-9.-]{1,120})(?::\d{1,5})?(?P<path>/[^\s'\"\x60,;)}]{0,200})")
_CONCAT_RE = re.compile(
    r"(?P<label>\b[A-Za-z_][\w.]{1,80}?)(?:\.rstrip\(\s*['\"]/['\"]\s*\))?\s*\+\s*['\"](?P<path>/[^'\"\s]{1,200})['\"]")
_CONFIG_FILE_RE = re.compile(
    r"(?:^|/)(?:\.env(?:\.[\w-]+)?|[\w.-]*\.ya?ml|appsettings[\w.-]*\.json|environment[\w.-]*\.ts|"
    r"settings\.py|config\.py|next\.config\.(?:js|mjs|ts)|[\w.-]*config\.(?:js|ts)|constants?\.(?:js|ts|py))$", re.I)


def config_url_refs(cons_diff: dict | None, full_files: dict | None = None) -> list:
    """[(path, label, file, line)] - endpoint URLs in a config / settings file the
    consumer todo CHANGED (an absolute URL, or <SETTING> + "/path"), read from the
    file's current text when available (a todo that re-points the issuer host
    leaves the "/login" suffix line untouched), else from its added lines."""
    from .diff_walk import added_lines_for  # noqa: PLC0415
    out: list = []
    for p, d in (cons_diff or {}).items():
        if not _CONFIG_FILE_RE.search(str(p)):
            continue
        cur = (full_files or {}).get(p)
        lines = (list(enumerate(cur.splitlines(), 1)) if isinstance(cur, str) and len(cur) <= 400_000
                 else added_lines_for(str(p), d or ""))
        for n, t in lines:
            s = (t or "").strip()
            if not s or s.startswith(("#", "//")) or len(s) > 600:
                continue
            for m in _ABS_URL_RE.finditer(s):
                out.append((m.group("path"), "https://" + m.group("host"), str(p), n))
            for m in _CONCAT_RE.finditer(s):
                out.append((m.group("path"), m.group("label").split(".")[-1], str(p), n))
    return out


def config_url_match(method: str, path: str, cons_diff: dict | None, texts: dict | None,
                     catalog: list | None, producer: dict | None, consumer: dict | None):
    """(path, label, file, line) of a config URL that names the treaty endpoint
    (paths agree) on a base bound to the PRODUCER project, or None. GET only: a
    URL handed to a browser / client library is dereferenced with GET."""
    if str(method or "").upper() != "GET" or not producer:
        return None
    try:
        from .service_bind import bind  # noqa: PLC0415
        for ref in config_url_refs(cons_diff, texts):
            rpath, label = ref[0], ref[1]
            if not route_covers(path, rpath):
                continue
            proj, _why = bind(label, catalog or [], texts or {}, consumer,
                              {p.get("id") for p in (catalog or []) if isinstance(p, dict)})
            if proj is not None and proj.get("id") == producer.get("id"):
                return ref
    except Exception as e:  # noqa: BLE001
        _log.warning("config_url_match_failed", error=str(e)[:160])
    return None


def consumer_evidence(method: str, path: str, cons_diff: dict | None, full_files: dict | None,
                      project: dict | None, catalog: list | None = None,
                      producer: dict | None = None) -> str:
    """'' or a short evidence label proving the consumer calls (method, path):
    a reachable call in an unchanged file, or a config URL bound to the producer."""
    m = str(method or "").upper()
    for f in reachable_consumer_facts(cons_diff, full_files, project):
        if (f.method or "").upper() == m and route_covers(path, f.url or ""):
            return f"reachable call {f.method} {f.url} at {f.file_path}:{f.line_no}"
    texts = {str(k): v for k, v in (full_files or {}).items() if isinstance(v, str)}
    ref = config_url_match(m, path, cons_diff, texts, catalog, producer, project)
    if ref:
        return f"config URL {ref[1]}{ref[0]} at {ref[2]}:{ref[3]}"
    return ""


def _contract_party(c_raw: dict, side: str, party_key: str):
    from .schema import Contract, party_stable_key  # noqa: PLC0415
    try:
        c = Contract.from_dict(c_raw)
    except Exception as e:  # noqa: BLE001
        _log.debug("repo_evidence_contract_parse_failed", error=str(e)[:100])
        return None, None
    if side == "producer":
        return c, c.producer
    return c, next((x for x in (c.consumers or ()) if party_stable_key(x) == party_key), None)


def discharge_unknown_rows(out: dict, contracts: list | None, todo_diffs: dict | None,
                           todo_projects: dict | None, party_full_files: dict | None) -> dict:
    """STEP-C rows that only say "couldn't see" (unverifiable / no_facts /
    param-only) are dropped when the party's checkout PROVES the treaty side:
    the producer serves the route (route index) or the consumer calls it from a
    reachable unchanged file / a config URL bound to the producer. Proven rows
    are never touched. Records each discharge in out["discharged"]."""
    rows = list((out or {}).get("drift") or [])
    if not rows or not party_full_files:
        return out
    try:
        by_id = {str(c.get("id")): c for c in (contracts or []) if isinstance(c, dict)}
        catalog = list({p["id"]: p for p in (todo_projects or {}).values()
                        if isinstance(p, dict) and p.get("id")}.values())

        def _get(party, mapping):
            if party is None:
                return {}
            if party.todo_id and party.todo_id in (mapping or {}):
                return mapping.get(party.todo_id) or {}
            return (mapping or {}).get(party.todo_idx) or {}

        keep: list = []
        for row in rows:
            if not (isinstance(row, dict) and row.get("unverifiable")) or row.get("checker_error"):
                keep.append(row)
                continue
            side = str(row.get("side") or "")
            c_raw = by_id.get(str(row.get("contract_id")))
            contract, party = _contract_party(c_raw, side, str(row.get("party_key") or "")) \
                if c_raw else (None, None)
            tm, tp = (list(row.get("treaty_endpoint") or ("", "")) + ["", ""])[:2]
            ev = ""
            if party is not None and tm and tp:
                full = _get(party, party_full_files)
                proj = _get(party, todo_projects) or None
                if side == "producer":
                    f = served_in_repo(tm, tp, full, proj)
                    ev = f"route served by the checkout at {f.file_path}:{f.line_no}" if f else ""
                else:
                    ev = consumer_evidence(tm, tp, _get(party, todo_diffs), full, proj, catalog,
                                           _get(contract.producer, todo_projects) or None)
            if ev:
                out.setdefault("discharged", []).append(
                    {"contract_id": row.get("contract_id"), "side": side, "evidence": ev[:200]})
                _log.info("contract_unknown_discharged", contract=str(row.get("contract_id"))[:60],
                          side=side, evidence=ev[:160])
                continue
            keep.append(row)
        out["drift"] = keep
    except Exception as e:  # noqa: BLE001
        _log.warning("discharge_unknown_rows_failed", error=str(e)[:160])
    return out


__all__ = ["discharge_unknown_rows", "config_bind_on", "config_url_match", "config_url_refs", "consumer_evidence",
           "enclosing_function", "producer_search_on", "reachable_calls_on", "reachable_consumer_facts",
           "repo_route_facts", "route_index_on", "served_in_repo"]
