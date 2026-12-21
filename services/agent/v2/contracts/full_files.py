"""Read each drifted party's CURRENT files from its workspace for the STEP-C
treaty verify (full-file fallback), plus — for Python — the unchanged local
modules those files import, keyed "@ctx/<path>" (py_ast.CTX_PREFIX) so a path
constant defined in endpoints.py resolves even when only client.py changed.

Moved out of the frozen spec_pipeline_v2._run_xspec_enforce_repair (ratchet).
Best-effort, never raises.
"""
from __future__ import annotations

import ast
import os
import re

from observability.logging import get_logger

_log = get_logger("squadcode.contracts.full_files")
_MAX_FILE = 500_000
_MAX_CTX = 20
# Repo context: unchanged files
# of the party's checkout, keyed "@repo/<rel>". They are EVIDENCE ONLY for the
# checks that ask for them (route index, base-URL config, reachable consumer
# calls) and never feed the diff extractors (strip_repo()).
REPO_PREFIX = "@repo/"
# Marker: the route index DID scan this party's checkout (even when no file quoted a
# contract token) — absence evidence for atlas_trust (spec_e9dbb034). Empty text: no extractor reads it.
SCANNED_KEY = "@repo-scanned"
_MAX_WALK = 6000            # files visited per checkout
_MAX_REPO_HITS = 16         # route/call files kept per checkout
_MAX_CONFIG = 12
_SCAN_EXT = (".py", ".cs", ".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".php", ".rb", ".go",
             ".java", ".kt")
_SKIP_DIRS = frozenset({"node_modules", ".git", "dist", "build", "bin", "obj", "vendor", ".next",
                        "coverage", "__pycache__", "wwwroot", ".venv", "venv", "env", "site-packages",
                        "migrations", "Migrations", "test", "tests", "__tests__", "e2e", ".angular",
                        ".nuxt", "out", "target", "packages"})
_CONFIG_RE = re.compile(
    r"^(?:\.env(?:\.[\w-]+)?|docker-compose[\w.-]*\.ya?ml|compose[\w.-]*\.ya?ml|appsettings[\w.-]*\.json|"
    r"environment[\w.-]*\.ts|next\.config\.(?:js|mjs|ts)|nuxt\.config\.(?:js|ts)|vite\.config\.(?:js|ts)|"
    r"settings\.py|config\.py|config\.(?:js|ts)|constants?\.(?:js|ts)|api[\w.-]*config\.(?:js|ts))$", re.I)
_SEG_SKIP = frozenset({"api", "apis", "v1", "v2", "v3", "v4", "rest", "public", "internal", "admin"})
# A file that REGISTERS a route quoting a contract token ([HttpPost("course")],
# @app.post("/course"), path("course/", …), router.post('/course')) outranks files
# that merely mention the word — in a big checkout dozens of services say
# "course" and the 16-file cap used to keep them instead of the controller
# (2026-10-22 replay: spec_984af46a / e9dbb034 read as "never built").
_ROUTE_QUOTE = re.compile(
    r"(?i)(?:\[\s*(?:Route|Http(?:Get|Post|Put|Patch|Delete))\s*\(\s*|@\w+\.(?:get|post|put|patch|delete|route|api_route)\s*\(\s*|"
    r"\b(?:re_)?path\s*\(\s*r?|\b(?:router|app)\.(?:get|post|put|patch|delete|all)\s*\(\s*|"
    r"@(?:Get|Post|Put|Patch|Delete|Request)Mapping\s*\(\s*(?:value\s*=\s*)?|\bMap(?:Get|Post|Put|Patch|Delete)\s*\(\s*)"
    r"[\"'`]([^\"'`\n]{1,200})")
_ROUTE_BONUS = 100
# The request type a route-registering file binds ([FromBody] T, or a multipart
# string deserialized with JsonConvert.DeserializeObject<T>(jsonData)) — read
# T.cs too so the request shape is judgeable (P5.5, spec_984af46a).
_DTO_REF = re.compile(r"\[FromBody\]\s*([A-Z]\w{2,})|Deserialize(?:Object)?\s*<\s*([A-Z]\w{2,})\s*>")
_MAX_DTO = 8


def _route_bonus(body: str, toks: list) -> int:
    for m in _ROUTE_QUOTE.finditer(body or ""):
        seg = m.group(1).lower()
        if any(t in seg for t in toks):
            return _ROUTE_BONUS
    return 0


def repo_context_on() -> bool:
    """default ON. Read unchanged checkout files that
    mention a contract's path (pre-existing routes / unchanged callers) and the
    party's base-URL config files. OFF = the P2 file set exactly."""
    return True


def contract_path_tokens(contracts) -> set:
    """Distinctive literal segments of every HTTP contract path (lower-case)."""
    out: set = set()
    for c in contracts or []:
        ep = (c or {}).get("endpoint") if isinstance(c, dict) else None
        path = str((ep or {}).get("path") or "") if isinstance(ep, dict) else ""
        for seg in path.split("?")[0].split("/"):
            s = seg.strip().lower()
            if len(s) >= 4 and s not in _SEG_SKIP and not s.startswith(("{", "<", ":", "*")):
                out.add(s)
    return out


def strip_repo(files: dict | None) -> dict:
    """The party files WITHOUT @repo/ evidence (what the diff extractors see)."""
    return {k: v for k, v in (files or {}).items() if not str(k).startswith(REPO_PREFIX)}


def repo_files(files: dict | None) -> dict:
    """{real_rel: text} of the @repo/ evidence only."""
    return {str(k)[len(REPO_PREFIX):]: v for k, v in (files or {}).items()
            if str(k).startswith(REPO_PREFIX) and isinstance(v, str)}


_TS_IMPORT_RE = re.compile(r"""(?:\bfrom\s+|\bimport\s*\(\s*|\brequire\s*\(\s*)['"](?P<spec>[.@~][^'"\s]{0,200})['"]""")
_MAX_IMPORTS = 12


def _ts_import_targets(rel: str, source: str, index: dict) -> list:
    """Checkout files a TS/JS file imports: relative specs resolved against its
    directory, alias specs (@app/x, ~/x) matched by path suffix."""
    here = os.path.dirname(rel)
    out: list = []
    for m in _TS_IMPORT_RE.finditer(source or ""):
        spec = m.group("spec")
        if spec.startswith("."):
            base = os.path.normpath(os.path.join(here, spec)).replace(os.sep, "/")
            cands = [base + e for e in ("", ".ts", ".tsx", ".js", ".jsx", "/index.ts", "/index.js")]
            out += [c for c in cands if c in index]
        else:
            tail = spec.split("/", 1)[1] if "/" in spec else ""
            if not tail:
                continue
            for e in (".ts", ".tsx", ".js", "/index.ts"):
                suf = "/" + tail + e
                hits = [p for p in index if p.endswith(suf)]
                if len(hits) == 1:
                    out.append(hits[0])
                    break
    return out


def scan_checkout(wsp: str, tokens: set, skip: set, changed: dict | None = None) -> dict:
    """{"@repo/<rel>": text} - (1) config / settings files, (2) the modules the
    changed files import (two hops: an unchanged service the diff calls, and the
    endpoints file that service reads), (3) code files whose text quotes a
    contract path token (most specific first). Bounded, deterministic, never raises."""
    import heapq  # noqa: PLC0415
    out: dict = {}
    if not wsp or not os.path.isdir(wsp):
        return out
    toks = sorted(t for t in (tokens or ()) if t)
    index: dict = {}
    try:
        for dp, dns, fns in os.walk(wsp):
            dns[:] = sorted(d for d in dns if d not in _SKIP_DIRS and not d.startswith("."))
            for fn in sorted(fns):
                if len(index) >= _MAX_WALK:
                    break
                rel = os.path.relpath(os.path.join(dp, fn), wsp).replace(os.sep, "/")
                index[rel] = fn
            if len(index) >= _MAX_WALK:
                break
    except OSError as e:
        _log.debug("repo_context_walk_failed", error=str(e)[:100])
    # (1) config files
    cfg = 0
    for rel, fn in index.items():
        if cfg >= _MAX_CONFIG:
            break
        if rel not in skip and _CONFIG_RE.match(fn):
            body = _read(os.path.join(wsp, rel))
            if body is not None and len(body) <= 200_000:
                out[REPO_PREFIX + rel] = body
                cfg += 1
    # (2) import closure of the changed files (TS/JS; Python has @ctx/ already)
    frontier = [(r, b) for r, b in (changed or {}).items()
                if isinstance(b, str) and str(r).endswith((".ts", ".tsx", ".js", ".jsx", ".mjs"))]
    n = 0
    for _hop in range(2):
        nxt = []
        for rel, body in frontier:
            for tgt in _ts_import_targets(str(rel), body, index):
                if n >= _MAX_IMPORTS or tgt in skip or (REPO_PREFIX + tgt) in out:
                    continue
                tb = _read(os.path.join(wsp, tgt))
                if tb is not None:
                    out[REPO_PREFIX + tgt] = tb
                    nxt.append((tgt, tb))
                    n += 1
        frontier = nxt
    # (3) token-scored code files
    best: list = []
    naming_left = _MAX_NAMING if _cs_dto_on() else 0
    if toks:
        for rel, fn in index.items():
            if rel in skip or (REPO_PREFIX + rel) in out or not fn.endswith(_SCAN_EXT) \
                    or fn.endswith((".d.ts", ".min.js", ".spec.ts", ".test.ts")):
                continue
            body = _read(os.path.join(wsp, rel))
            if body is None:
                continue
            if naming_left and fn.endswith(".cs") and _naming_file(body):
                naming_left -= 1
                out[REPO_PREFIX + rel] = body     # serializer naming policy
            low = body.lower()
            score = sum(len(t) for t in toks if t in low)
            if score:
                score += _route_bonus(body, toks)
                item = (score, rel, body)
                if len(best) < _MAX_REPO_HITS:
                    heapq.heappush(best, item)
                elif item[:2] > best[0][:2]:
                    heapq.heapreplace(best, item)
    for _sc, rel, body in sorted(best, key=lambda x: (-x[0], x[1])):
        out[REPO_PREFIX + rel] = body
    # (4) the request DTO files the route-registering files bind (by file name)
    want = {n + ".cs" for _sc, _r, b in best if _sc >= _ROUTE_BONUS
            for pair in _DTO_REF.findall(b) for n in pair if n} | _response_dto_files(changed, best)
    k = 0
    for rel, fn in index.items():
        if k >= _MAX_DTO or not want:
            break
        if fn in want and rel not in skip and (REPO_PREFIX + rel) not in out:
            body = _read(os.path.join(wsp, rel))
            if body is not None:
                out[REPO_PREFIX + rel] = body
                k += 1
    return out


_MAX_NAMING = 4      # serializer-setup files (Program.cs / Startup.cs / AddJsonOptions extensions)


def _cs_dto_on() -> bool:
    return True


def _naming_file(body: str) -> bool:
    from v2.contracts.cs_dto_fields import NAMING_HINT  # noqa: PLC0415
    return bool(NAMING_HINT.search(body or ""))


def _response_dto_files(changed: dict | None, best: list) -> set:
    """<Type>.cs of the RESPONSE DTOs the changed / route-registering C# files return
    (ActionResult<T>, [ProducesResponseType(typeof(T))], Ok(new T ..)) — contract-cs-dto-fields."""
    if not _cs_dto_on():
        return set()
    from v2.contracts.cs_dto_fields import RESP_DTO_REF  # noqa: PLC0415
    bodies = [b for r, b in (changed or {}).items() if str(r).endswith(".cs") and isinstance(b, str)]
    bodies += [b for sc, _r, b in best if sc >= _ROUTE_BONUS]
    return {n + ".cs" for b in bodies for g in RESP_DTO_REF.findall(b) for n in g if n}


def _read(path: str) -> str | None:
    try:
        if os.path.isfile(path) and os.path.getsize(path) <= _MAX_FILE:
            with open(path, encoding="utf-8", errors="replace") as fh:
                return fh.read()
    except OSError as e:
        _log.debug("full_file_read_skipped", path=path[-80:], error=str(e)[:100])
    return None


def python_import_candidates(rel: str, source: str) -> list[str]:
    """Repo-relative module files a Python file imports (local candidates only;
    the caller keeps the ones that exist)."""
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError, RecursionError) as e:
        _log.debug("full_file_import_parse_skipped", path=rel[-80:], error=str(e)[:100])
        return []
    here = os.path.dirname(rel)
    roots = [""]
    parts = here.split("/") if here else []
    for i in range(1, len(parts) + 1):          # src/app/x.py importing app.y
        roots.append("/".join(parts[:i]))
    out: list[str] = []

    def add(mod_path: str, base_dirs):
        for b in base_dirs:
            p = os.path.normpath(os.path.join(b, mod_path)).replace(os.sep, "/")
            for cand in (p + ".py", p + "/__init__.py"):
                if not cand.startswith("..") and cand not in out:
                    out.append(cand)

    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            mod = (node.module or "").replace(".", "/")
            if node.level:
                base = here
                for _ in range(node.level - 1):
                    base = os.path.dirname(base)
                dirs = [base]
            else:
                dirs = roots
            if mod:
                add(mod, dirs)
            for a in node.names:                  # from pkg import module
                add(os.path.join(mod, a.name) if mod else a.name, dirs)
        elif isinstance(node, ast.Import):
            for a in node.names:
                add(a.name.replace(".", "/"), roots)
    return out


def _scan_no_diff_parties(out: dict, todo_diffs: dict, party_index: dict, workspace_for,
                          tokens: set, scanned: dict) -> None:
    """A party whose todo delivered NO diff still has a checkout: its @repo/
    evidence (pre-existing routes) is what proves 'already served'."""
    for key, rec in (party_index or {}).items():
        pk = int(key[4:]) if isinstance(key, str) and key.startswith("idx:") and key[4:].isdigit() else key
        if pk in out or (todo_diffs or {}).get(pk):
            continue
        pid = (rec or {}).get("project_id") or ""
        wsp = workspace_for(pid) if pid else ""
        if not wsp:
            continue
        ck = (wsp, ())
        if ck not in scanned:
            scanned[ck] = scan_checkout(wsp, tokens, set(), {})
        out[pk] = {**scanned[ck], SCANNED_KEY: ""}


def read_party_full_files(todo_diffs: dict, party_index: dict, workspace_for,
                          contracts: list | None = None) -> dict:
    """{party_key: {rel_path: source, "@ctx/<rel>": source, "@repo/<rel>": source}}.
    workspace_for(project_id) -> checkout dir (or "" to skip). With
    `contracts` and contract-repo-context, unchanged checkout files that
    quote a contract path segment + base-URL config files are added as @repo/."""
    out: dict = {}
    try:
        follow = True
        tokens = contract_path_tokens(contracts) if contracts else set()
        scanned: dict = {}
        for pk, files in (todo_diffs or {}).items():
            if not isinstance(files, dict) or not files:
                continue
            rec = party_index.get(pk) or party_index.get(f"idx:{pk}") or {}
            pid = rec.get("project_id") or ""
            wsp = workspace_for(pid) if pid else ""
            if not wsp:
                continue
            fc: dict = {}
            for rel in list(files.keys())[:20]:
                body = _read(os.path.join(wsp, str(rel)))
                if body is not None:
                    fc[str(rel)] = body
            if follow:
                n = 0
                for rel, body in list(fc.items()):
                    if not rel.endswith(".py"):
                        continue
                    for cand in python_import_candidates(rel, body):
                        if n >= _MAX_CTX or cand in fc or ("@ctx/" + cand) in fc:
                            continue
                        b = _read(os.path.join(wsp, cand))
                        if b is not None:
                            fc["@ctx/" + cand] = b
                            n += 1
            if contracts:
                ck = (wsp, tuple(sorted(str(x) for x in files)))
                if ck not in scanned:
                    scanned[ck] = scan_checkout(wsp, tokens, set(files.keys()), fc)
                for k, v in scanned[ck].items():
                    fc.setdefault(k, v)
                fc[SCANNED_KEY] = ""
            if fc:
                out[pk] = fc
        if contracts:
            _scan_no_diff_parties(out, todo_diffs, party_index, workspace_for, tokens, scanned)
    except Exception as e:  # noqa: BLE001
        _log.warning("full_file_read_failed", error=str(e)[:200])
    return out


__all__ = ["REPO_PREFIX", "SCANNED_KEY", "contract_path_tokens", "python_import_candidates", "read_party_full_files",
           "repo_context_on", "repo_files", "scan_checkout", "strip_repo"]
