"""v2/contracts/route_truth.py — the contract check reads the REAL routes on BOTH
sides from the code at the PR head (2026-10-29, Acme Funnels forensics).

The incident: `squadcode/contract-compliance` posted "Cross-project contract holds
on all sides" (GREEN) on funnelsfront#12 / funnelsback#24 although the front calls
`POST /funnels/{id}/steps/{sid}/compose-step` and the back serves `/compose`, and
FunnelsBack's V1 client posts to `v1/funnels/{id}/save-page`, a route V1 does not
have. The legacy verdict only knew "no negative signal" — when the spec carried no
treaty (or the extractor saw nothing) it said `holds`.

This module is the independent, deterministic second opinion:

  1. For every repo the spec touched (at its PR head) and every sibling repo of the
     project (at its default branch), read the source (GitHub tarball, filtered to
     .cs/.ts/.js; facts cached per commit sha) and extract
       * the routes it SERVES   (ASP.NET controllers incl. [Route] prefixes, minimal
                                 APIs incl. MapGroup; Express/Nest/Next)
       * the HTTP calls it MAKES (Angular/fetch/axios; C# HttpClient incl. wrapper
                                 helpers taking `HttpMethod.X, "path"`).
  2. Bind each consumer FILE to the one producer repo that serves most of its calls
     (>= half of them, unique best). Unbound = we can't tell which service it calls.
  3. Every call of a bound file must be served by that producer: same path (after
     base-prefix fold) AND same verb. Anything else is a PROVEN mismatch.

Verdict (only edges that touch a repo this spec changed count):
  violated  any proven mismatch                              -> RED
  verified  every relevant call matched, nothing unresolved  -> may be GREEN
  unknown   no calls found / dynamic URLs / unknown framework /
            sources unavailable / unbound calls              -> NEUTRAL "not verified"
            (never success)

Mode SQ_ROUTE_TRUTH = on (default) | shadow (log only) | off. Never raises.
"""
from __future__ import annotations

import copy
import gzip
import io
import json
import os
import re
import tarfile
import time
from typing import Callable, Optional

from observability.logging import get_logger
from v2.contracts import clear_verdict as _cv
from v2.contracts import route_targets as _tg

_log = get_logger("squadcode.route_truth")

VERIFIED, VIOLATED, UNKNOWN = "verified", "violated", "unknown"

SRC_EXTS = (".cs", ".ts", ".tsx", ".js", ".jsx", ".mjs", ".py", ".dart")
_SKIP_DIRS = frozenset({"node_modules", "dist", "build", "bin", "obj", ".git", ".angular",
                        "coverage", ".next", "out", "vendor", "packages", "wwwroot",
                        "migrations", "Migrations", "venv", ".venv", "site-packages",
                        "__pycache__", "alembic"})
# Not running code: specs/archives/docs/samples never make a production call.
_NOT_CODE = re.compile(r"^(specs|docs?|examples?|samples?)(/|$)|(^|/)(archive|archived)(/|$)", re.I)
_MAX_FILE = 400_000               # route-truth-budgets off (legacy)
_MAX_FILE_BUDGET = 150_000        # route-truth-budgets on (freezefix 2026-11-09)
_MAX_FILES = 8000
_MAX_TOTAL = 60_000_000
_MIN_BIND_RATIO = 0.5
_MAX_TARBALL = 1_500_000_000      # streamed, never buffered (big front-end repos were unreadable)
_FACTS_VERSION = "t4"             # bump when extract_facts changes shape (cache key); t4 = + "ext" (sq-external)


def _fetch_s() -> float:
    """SQ_ROUTE_TRUTH_FETCH_S — wall-clock cap for reading one repo tarball (default 240)."""
    try:
        return max(30.0, float(os.getenv("SQ_ROUTE_TRUTH_FETCH_S", "240") or 240))
    except ValueError as e:
        _log.debug("route_truth.fetch_s_invalid", error=type(e).__name__)
        return 240.0


def budgets_on() -> bool:
    """route-truth-budgets on (default) | off — input budgets (freezefix 2026-11-09):
    files > 150 KB and generated / bundled / minified / vendored assets are not read,
    and a repo that ran over budget is not re-read for SQ_ROUTE_TRUTH_NEG_TTL_H."""
    try:
        return True
    except Exception as e:  # noqa: BLE001 — a flag read never breaks the check
        _log.debug("route_truth.budget_flag_failed", error=type(e).__name__)
        return True


def _max_file(budgets: bool) -> int:
    return _MAX_FILE_BUDGET if budgets else _MAX_FILE


def _extract_s() -> float:
    """SQ_ROUTE_TRUTH_EXTRACT_S — hard wall-clock kill of the isolated fetch+extract (180)."""
    try:
        return max(30.0, float(os.getenv("SQ_ROUTE_TRUTH_EXTRACT_S", "180") or 180))
    except ValueError as e:
        _log.debug("route_truth.extract_s_invalid", error=type(e).__name__)
        return 180.0


# Generated / bundled / minified / vendored sources: never a hand-written route or call,
# and the big ones are what made the regexes crawl (Studyportal, 2026-11-09).
_GEN_DIRS = frozenset({"assets", "static", "public", "third_party", "third-party", "thirdparty",
                       "generated", "__generated__", "bower_components", "jspm_packages", "lib-cov",
                       ".nuxt", ".output", ".svelte-kit", ".turbo", ".cache", "tmp"})
_GEN_NAME = re.compile(r"(\.min\.m?js|[.-]bundle\.m?js|\.chunk\.m?js|\.(?:g|g\.i|generated|designer)\.cs"
                       r"|\.generated\.[jt]sx?|\.pb\.[jt]s|_pb\.[jt]s|\.umd\.js"
                       r"|(?:^|/)(?:polyfills|runtime|vendors?|main|scripts|styles|common)"
                       r"(?:[.-][0-9a-f]{6,})+\.m?js)$", re.I)


def _generated(rel: str, text: str = "") -> bool:
    """Path or content says generated/bundled/minified (budgets on only). Pure."""
    from v2.contracts import route_auth as _ra  # noqa: PLC0415 — public/*.ts is source
    gen_dir = _ra.generated_dir(rel, _GEN_DIRS) if _ra.enabled() else any(p in _GEN_DIRS for p in rel.split("/")[:-1])
    if gen_dir or _GEN_NAME.search(rel):
        return True
    if not text:
        return False
    head = text[:4000]
    if "<auto-generated" in head or "@generated" in head or "DO NOT EDIT" in head:
        return True
    n = text.count("\n") + 1                    # minified: a few enormous lines
    return len(text) > 20_000 and (len(text) / n > 400 or max(map(len, text.split("\n", 50)[:50])) > 20_000)


def _neg_ttl_s() -> float:
    try:
        return max(0.0, float(os.getenv("SQ_ROUTE_TRUTH_NEG_TTL_H", "24") or 24)) * 3600.0
    except ValueError as e:
        _log.debug("route_truth.neg_ttl_invalid", error=type(e).__name__)
        return 86400.0


def _neg_path(repo: str) -> str:
    return os.path.join(_cache_dir(), "neg@" + re.sub(r"[^A-Za-z0-9_.-]", "_", repo) + ".json")


def neg_get(repo: str) -> Optional[dict]:
    """The repo ran over budget recently -> {"reason", "at"}; None otherwise."""
    try:
        with open(_neg_path(repo)) as f:
            d = json.load(f)
    except (OSError, ValueError) as e:
        _log.debug("route_truth.neg_miss", error=type(e).__name__)
        return None
    return d if time.time() - float(d.get("at") or 0) < _neg_ttl_s() else None


def neg_put(repo: str, reason: str) -> None:
    try:
        os.makedirs(_cache_dir(), exist_ok=True)
        with open(_neg_path(repo) + ".tmp", "w") as f:
            json.dump({"reason": reason[:200], "at": time.time()}, f)
        os.replace(_neg_path(repo) + ".tmp", _neg_path(repo))
    except OSError as e:
        _log.debug("route_truth.neg_put_failed", error=type(e).__name__)


def mode() -> str:
    m = (os.getenv("SQ_ROUTE_TRUTH", "on") or "on").strip().lower()
    return m if m in ("on", "shadow", "off") else "on"


# ── source loading ───────────────────────────────────────────────────────

def _wanted(rel: str, budgets: bool = False) -> bool:
    parts = rel.split("/")
    if any(p in _SKIP_DIRS for p in parts[:-1]):
        return False
    if _tg.is_config_file(rel):        # appsettings*.json / .env / compose: service base URLs
        return True
    if parts[-1] in ("angular.json", "package.json"):   # is it a browser app?
        from v2.contracts import route_auth as _ra  # noqa: PLC0415
        return _ra.enabled()
    if not rel.endswith(SRC_EXTS) or rel.endswith((".d.ts", ".min.js")):
        return False
    return not (budgets and _generated(rel))


class _TooBig(Exception):
    pass


class _IterStream(io.RawIOBase):
    """File-like view over an httpx byte iterator so tarfile streams the archive
    (mode r|gz) without holding it in memory. Raises _TooBig past the cap."""

    def __init__(self, it, cap: int, deadline_s: float = 0.0):
        self._it, self._buf, self._n, self._cap = it, b"", 0, cap
        self._deadline = (time.time() + deadline_s) if deadline_s else 0.0

    def readable(self) -> bool:
        return True

    def readinto(self, b) -> int:
        while not self._buf:
            nxt = next(self._it, None)
            if nxt is None:
                return 0
            self._buf = nxt
            self._n += len(self._buf)
            if self._n > self._cap:
                raise _TooBig(f"tarball > {self._cap // 1_000_000} MB")
            if self._deadline and time.time() > self._deadline:
                raise _TooBig(f"tarball read > {int(self._deadline and _fetch_s())} s")
        k = min(len(b), len(self._buf))
        b[:k] = self._buf[:k]
        self._buf = self._buf[k:]
        return k


def files_from_dir(root: str, budgets: bool = False) -> dict:
    """{relpath: text} of the source files under a local checkout."""
    out: dict = {}
    total = 0
    for dp, dns, fns in os.walk(root):
        dns[:] = [d for d in dns if d not in _SKIP_DIRS]
        for fn in fns:
            p = os.path.join(dp, fn)
            rel = os.path.relpath(p, root).replace(os.sep, "/")
            if not _wanted(rel, budgets):
                continue
            try:
                if os.path.getsize(p) > _max_file(budgets):
                    continue
                with open(p, encoding="utf-8", errors="replace") as f:
                    t = f.read()
            except OSError as e:
                _log.debug("route_truth.read_failed", error=type(e).__name__)
                continue
            if budgets and _generated(rel, t):
                continue
            total += len(t)
            out[rel] = t
            if len(out) >= _MAX_FILES or total >= _MAX_TOTAL:
                return out
    return out


def files_from_tarball(stream, budgets: bool = False) -> dict:
    """{relpath: text} from a GitHub tarball stream (top dir stripped)."""
    out: dict = {}
    total = 0
    with tarfile.open(fileobj=stream, mode="r|gz") as tf:
        for m in tf:
            if not m.isfile() or m.size > _max_file(budgets):
                continue
            rel = m.name.split("/", 1)[1] if "/" in m.name else m.name
            if not _wanted(rel, budgets):
                continue
            f = tf.extractfile(m)
            if f is None:
                continue
            t = f.read().decode("utf-8", errors="replace")
            if budgets and _generated(rel, t):
                continue
            total += len(t)
            out[rel] = t
            if len(out) >= _MAX_FILES or total >= _MAX_TOTAL:
                break
    return out


def _cache_dir() -> str:
    return os.getenv("SQ_ROUTE_TRUTH_CACHE", "/workspaces/.sq-route-truth")


def _facts_version() -> str:
    from v2.contracts import call_fields as _cfj  # noqa: PLC0415
    from v2.contracts import route_auth as _ra  # noqa: PLC0415
    return (_FACTS_VERSION + ("a" if _ra.enabled() else "")   # pr-contract-gate facts differ
            + ("j" if _cfj.base_join_on() else "")            # joined member bases
            + ("s" if _as_on() else "")                        # route/call auth facts
            + ("p" if __import__("v2.contracts.py_calls", fromlist=["_"]).enabled() else "")   # contract-py-calls
            + ("d" if __import__("v2.contracts.dart_calls", fromlist=["_"]).enabled() else "")   # contract-dart-calls
            + ("n2" if __import__("v2.contracts.pr_scope", fromlist=["_"]).enabled() else ""))   # contract-pr-scoped


def _as_on() -> bool:
    from v2.contracts import auth_scheme as _as  # noqa: PLC0415
    return _as.enabled()


def _cache_path(repo: str, sha: str) -> str:
    return os.path.join(_cache_dir(), re.sub(r"[^A-Za-z0-9_.-]", "_", f"{repo}@{sha}@{_facts_version()}")
                        + ".json.gz")


def _cache_get(repo: str, sha: str) -> Optional[dict]:
    try:
        with gzip.open(_cache_path(repo, sha), "rt") as f:
            return json.load(f)
    except (OSError, ValueError) as e:
        _log.debug("route_truth.cache_miss", error=type(e).__name__)
        return None


def _cache_put(repo: str, sha: str, facts: dict) -> None:
    try:
        os.makedirs(_cache_dir(), exist_ok=True)
        p = _cache_path(repo, sha)
        with gzip.open(p + ".tmp", "wt") as f:
            json.dump(facts, f)
        os.replace(p + ".tmp", p)
    except OSError as e:
        _log.debug("route_truth.cache_put_failed", error=str(e)[:120])


def fetch_repo_facts(repo_full: str, ref: str, token: str, *, http=None, allow_anon: bool = False) -> Optional[dict]:
    """Facts of one repo at `ref` (sha or branch): {sha, routes, calls, unresolved}.
    None when the sources can't be read (the verdict then stays UNKNOWN).

    freezefix 2026-11-09: the read + extraction runs in a child process
 killed after SQ_ROUTE_TRUTH_EXTRACT_S (180 s) ->
    route_truth.extract_timeout + UNKNOWN; the worker loop never starves. A repo over
    budget is negative-cached so later PR heads skip it."""
    if not (repo_full and ref and (token or allow_anon)):   # allow_anon: a PUBLIC external source repo (sq-external2)
        return None
    budgets = budgets_on()
    if budgets and (neg := neg_get(repo_full)):
        _log.info("route_truth.neg_cache_hit", repo=repo_full, reason=neg.get("reason", "")[:80])
        return None
    if http is not None:            # injected client (tests / callers that own it): in-process
        return _fetch_repo_facts_local(repo_full, ref, token, http=http, budgets=budgets)
    from job_queue import heavy_parse as _hp  # noqa: PLC0415
    t = _extract_s()
    try:
        return _hp.call(_fetch_repo_facts_local, repo_full, ref, token, budgets=budgets,
                        read_s=min(_fetch_s(), max(20.0, t - 20.0)), timeout_s=t,
                        label=f"route_truth:{repo_full}")
    except _hp.Timeout:
        _log.warning("route_truth.extract_timeout", repo=repo_full, timeout_s=int(t))
        if budgets:
            neg_put(repo_full, f"extract > {int(t)} s")
        return None
    except _hp.ChildFailed as e:
        _log.warning("route_truth.extract_failed", repo=repo_full, error=str(e)[:160])
        return None


def _fetch_repo_facts_local(repo_full: str, ref: str, token: str, *, http=None,
                            budgets: bool = False, read_s: float = 0.0) -> Optional[dict]:
    import httpx  # noqa: PLC0415
    hdr = {**({"Authorization": "token " + token} if token else {}), "Accept": "application/vnd.github+json"}
    client = http or httpx.Client(timeout=60, follow_redirects=True)
    try:
        sha = ref
        if not re.fullmatch(r"[0-9a-f]{40}", ref or ""):
            r = client.get(f"https://api.github.com/repos/{repo_full}/commits/{ref}",
                           headers={**hdr, "Accept": "application/vnd.github.sha"})
            if r.status_code != 200:
                # The project's configured branch may not exist (Acme V1: 'main' in
                # Squad, 'newversion' on GitHub) -> read the repo's real default branch.
                from workspace.branch_resolver import github_default_branch  # noqa: PLC0415
                real = github_default_branch(repo_full, token, http=client)
                if not real or real == ref:
                    _log.warning("route_truth.ref_missing", repo=repo_full, ref=ref)
                    return None
                _log.info("route_truth.ref_fallback", repo=repo_full, ref=ref, default=real)
                r = client.get(f"https://api.github.com/repos/{repo_full}/commits/{real}",
                               headers={**hdr, "Accept": "application/vnd.github.sha"})
                if r.status_code != 200:
                    return None
            sha = r.text.strip()
        cached = _cache_get(repo_full, sha)
        if cached:
            return cached
        with client.stream("GET", f"https://api.github.com/repos/{repo_full}/tarball/{sha}",
                           headers=hdr) as r:
            if r.status_code != 200:
                _log.warning("route_truth.tarball_http", repo=repo_full, status=r.status_code)
                return None
            files = files_from_tarball(io.BufferedReader(
                _IterStream(r.iter_bytes(), _MAX_TARBALL, read_s or _fetch_s()), buffer_size=1 << 20),
                budgets)
        facts = extract_facts(files)
        if facts.get("unavailable"):
            return None                  # the capped extraction failed: unknown this time, never cached
        facts["sha"] = sha
        _cache_put(repo_full, sha, facts)
        return facts
    except Exception as e:  # noqa: BLE001
        _log.warning("route_truth.fetch_failed", repo=repo_full,
                     error=f"{type(e).__name__}: {str(e)[:80]}")
        if budgets and isinstance(e, _TooBig):
            neg_put(repo_full, str(e))
        return None
    finally:
        if http is None:
            client.close()


# ── extraction ───────────────────────────────────────────────────────────

def _pseudo_diff(files: dict, exts: tuple) -> dict:
    out = {}
    for rel, text in files.items():
        if not rel.endswith(exts):
            continue
        lines = (text or "").splitlines()
        out[rel] = (f"--- /dev/null\n+++ b/{rel}\n@@ -0,0 +1,{len(lines)} @@\n"
                    + "\n".join("+" + ln for ln in lines) + "\n")
    return out


_CS_CONST = re.compile(r"\b(?:const|static\s+readonly)\s+string\s+(\w+)\s*=\s*(@?\"[^\"]*\")\s*;")
_CS_STR = r"(\$?@?\"(?:[^\"\\]|\\.)*\"|[A-Za-z_][\w.]*)"
_CS_HTTPMETHOD = re.compile(r"HttpMethod\.(Get|Post|Put|Patch|Delete)\s*,\s*" + _CS_STR)
_CS_VERB_CALL = re.compile(
    r"\.(Get|Post|Put|Patch|Delete)(?:FromJson|AsJson|String|Stream|ByteArray)?Async"
    r"(?:<[^>()]*>)?\s*\(\s*" + _CS_STR)
_CS_RAW_SITE = re.compile(r"HttpMethod\.(?:Get|Post|Put|Patch|Delete)\b|"
                          r"\.(?:Get|Post|Put|Patch|Delete)(?:FromJson|AsJson)?Async(?:<[^>()]*>)?\s*\(")
_TS_PRODUCER_HINT = re.compile(
    r"\b(?:app|router|server|fastify|api|routes?)\s*\.\s*(?:get|post|put|patch|delete|all|use|route)\s*\(|"
    r"@(?:Get|Post|Put|Patch|Delete|All|Controller)\s*\(|"
    r"export\s+(?:async\s+)?(?:function|const)\s+(?:GET|POST|PUT|PATCH|DELETE)\b")
_TS_PRODUCER_PATH = re.compile(r"(^|/)(pages/api|app/api|api)/|(^|/)route\.[jt]sx?$")
_TS_CONSUMER_HINT = re.compile(
    r"HttpClient|\bhttp\w*\s*\.\s*(?:get|post|put|patch|delete|request)\b|\bfetch\s*\(|axios|"
    r"\$http|superagent|\bky\b|ofetch|useFetch|\$fetch|XMLHttpRequest")
_TS_RAW_SITE = re.compile(r"\b(?:http|httpClient|axios)\s*\.\s*"
                          r"(?:get|post|put|patch|delete|request)\s*(?:<[^>()]*>)?\s*\(|\bfetch\s*\(")


def _cs_url(tok: str, consts: dict) -> str:
    tok = tok.strip()
    if not tok.startswith(("\"", "$", "@")):
        tok = consts.get(tok, "")
        if not tok:
            return ""
    s = tok.lstrip("$@").strip("\"")
    s = re.sub(r"\{[^{}]*\}", "{p}", s)
    if s.startswith("{p}/"):          # interpolated base: $"{_base}/v1/x"
        s = s[3:]
    if "://" in s:
        s = s.split("://", 1)[1]
        s = s[s.find("/"):] if "/" in s else "/"
    s = s.split("?", 1)[0]
    if not re.search(r"[A-Za-z]", s.replace("{p}", "")):
        return ""
    return "/" + s.lstrip("/")


def _is_test(rel: str) -> bool:
    low = (rel or "").lower()
    if _NOT_CODE.search(low.rsplit("/", 1)[0] if "/" in low else ""):
        return True
    return bool(re.search(r"(^|/)(tests?|__tests__|spec|e2e)(/|$)|\.(spec|test)\.[jt]sx?$|"
                          r"tests?\.cs$|\.tests?/", low))


def _cs_literal(tok: str, consts: dict, text: str, pos: int) -> str:
    """The C# URL token as a quoted literal ('$"..."' / '"..."'), following a const
    (also Class.Const) or a local 'var url = "...";' assigned up to 15 lines above."""
    tok = (tok or "").strip()
    if tok.startswith(("\"", "$", "@")):
        return tok
    v = consts.get(tok) or consts.get(".".join(tok.split(".")[-2:]))
    if v:
        return "\"" + v + "\""
    if re.fullmatch(r"[A-Za-z_]\w*", tok):
        window = text[max(0, text.rfind("\n", 0, max(0, pos - 1500))):pos]
        am = None
        for am in re.finditer(r"(?:\bvar|\bstring\??)\s+" + re.escape(tok)
                              + r"\s*=\s*(\$?@?\"(?:[^\"\\]|\\.)*\")\s*;", window):
            pass
        if am is not None:
            return am.group(1)
    return ""


def _cs_base_of(lit: str, rel: str, text: str, world: dict, fb: list):
    """(base dict | None, path is rooted) of one C# call literal."""
    s = lit.lstrip("$@").strip("\"")
    if re.match(r"^[a-z][a-z0-9+.-]*://", s, re.I):
        return {"url": s, "how": "literal URL"}, True
    hm = re.match(r"^\{([^{}]+)\}", s)
    if hm:
        b = _tg.cs_head_base(hm.group(1), text, world)
        return (b or {"head": hm.group(1), "how": "URL head {" + hm.group(1)[:40] + "}"}), True
    if not fb:
        fb.append(_tg.cs_file_base(rel, text, world))
    b = fb[0]
    return b, s.startswith("/")


def _cs_consumer_calls(files: dict, world: Optional[dict] = None) -> list:
    out: list = []
    world = world or {"consts": {}, "sections": {}, "regs": []}
    for rel, text in files.items():
        if not rel.endswith(".cs") or _is_test(rel):
            continue
        consts = {**(world.get("consts") or {}),
                  **{m.group(1): m.group(2) for m in _CS_CONST.finditer(text)}}
        sites = []
        for rx in (_CS_HTTPMETHOD, _CS_VERB_CALL):
            for m in rx.finditer(text):
                sites.append((m.group(1).upper(), m.group(2), m.start()))
        try:
            helpers = _tg.wrapper_helpers(text)
        except Exception as e:  # noqa: BLE001
            _log.debug("route_truth.helpers_failed", error=type(e).__name__)
            helpers = {}
        for name, (verb, idx) in helpers.items():
            for m in re.finditer(r"(?<![\w.])" + re.escape(name)
                                 + r"\s*(?:<[^<>()]*(?:<[^<>()]*>[^<>()]*)*>)?\s*\(", text):
                args = _tg.split_args(_tg._balanced(text, m.end() - 1, 1500))
                if len(args) <= idx or re.match(r"^(?:string|Uri)\??\s+\w+", args[idx]):
                    continue                       # the helper's own signature
                sites.append((verb, args[idx], m.start()))
        fb: list = []
        for verb, tok, pos in sites:
            lit = _cs_literal(tok, consts, text, pos)
            url = _cs_url(lit, consts) if lit else ""
            if not url:
                continue
            call = {"method": verb, "path": url, "file": rel, "line": text.count("\n", 0, pos) + 1}
            try:
                base, rooted = _cs_base_of(lit, rel, text, world, fb)
            except Exception as e:  # noqa: BLE001
                _log.debug("route_truth.base_failed", error=type(e).__name__)
                base, rooted = None, True
            if base:
                if base.get("url") and not lit.lstrip("$@").strip("\"").startswith(("{", "http")):
                    call["path"] = _tg.join_base(base["url"], url, rooted)
                call["base"] = base
            out.append(call)
    return out


CAPPED_MIN_CHARS = 1_500_000


def extract_facts(files: dict) -> dict:
    """routes = what the repo SERVES, calls = HTTP calls it MAKES, unresolved =
    {file: raw call sites the extractors could not turn into a path}.

    heavy-subprocess (audit 2026-11-22 12:30 / 2026-11-23): a big repo's extraction (TypeScript fronts with
    thousands of components) runs in a memory / CPU capped child process — the regex passes hold the GIL and
    starved the worker's loop, heartbeat and deadman as a thread. When the child fails: empty facts marked
    "unavailable" (no routes / calls = an "unknown" check, never cached)."""
    total = 0
    for t in (files or {}).values():
        total += len(t or "")
        if total >= CAPPED_MIN_CHARS:
            break
    if total >= CAPPED_MIN_CHARS:
        from utils import capped_proc as cp  # noqa: PLC0415
        if cp.enabled():
            try:
                return cp.run_capped("v2.contracts.route_truth:_extract_facts_inproc", files,
                                     mem_mb=2048, cpu_s=600,
                                     timeout_s=900, label=f"route_truth.extract files={len(files)}")
            except cp.ChildImportError as e:
                _log.warning("route_truth.capped_child_unavailable", error=str(e)[:160])
            except cp.CappedError as e:
                _log.warning("route_truth.capped_failed", error=str(e)[:200], files=len(files))
                return {"routes": [], "calls": [], "unresolved": {}, "file_bases": {}, "key_gate": {},
                        "config_urls": [], "n_files": len(files), "unavailable": str(e)[:200]}
    return _extract_facts_inproc(files)


def _extract_facts_inproc(files: dict) -> dict:
    """extract_facts in this process (the capped child's target)."""
    from v2.contracts import csharp as _cs  # noqa: PLC0415
    from v2.contracts import typescript as _ts  # noqa: PLC0415
    routes: list = []
    calls: list = []
    cfg = _tg.config_urls(files)
    envm = _tg.env_members(files)
    world = _tg.cs_world(files) if any(r.endswith(".cs") for r in files) else {}
    from v2.contracts import route_auth as _ra  # noqa: PLC0415
    auth = _ra.enabled()
    gate = _ra.key_gate(files) if auth else {}
    browser = auth and _ra.browser_repo(files)
    all_files = files        # settings defaults may live in appsettings.json
    ext = _ext_scan(files)   # sq-external: external-service signals (config files included)
    files = {r: t for r, t in files.items() if not _tg.is_config_file(r)}
    if auth:   # `${this.baseUrl}/x` → the member's env base (same line)
        files = {r: (_ra.inline_member_bases(t) if r.endswith((".ts", ".tsx", ".js", ".jsx", ".mjs")) else t)
                 for r, t in files.items()}
    cs_diff = _pseudo_diff(files, (".cs",))
    # Big front-ends (thousands of components) made the diff-oriented TS extractors
    # crawl: feed each side only the files that can hold what it looks for.
    ts_all = {r: t for r, t in files.items() if r.endswith((".ts", ".tsx", ".js", ".jsx", ".mjs"))}
    ts_diff = _pseudo_diff({r: t for r, t in ts_all.items()
                            if _TS_PRODUCER_HINT.search(t or "") or _TS_PRODUCER_PATH.search(r)},
                           (".ts", ".tsx", ".js", ".jsx", ".mjs"))
    ts_cdiff = _pseudo_diff({r: t for r, t in ts_all.items() if _TS_CONSUMER_HINT.search(t or "")},
                            (".ts", ".tsx", ".js", ".jsx", ".mjs"))
    try:
        for f in _cs.extract_producer_facts(cs_diff):
            routes.append({"method": (f.method or "ANY").upper(), "path": f.url, "file": f.file_path})
    except Exception as e:  # noqa: BLE001
        _log.warning("route_truth.cs_producer_failed", error=type(e).__name__)
    try:
        for f in _ts.extract_producer_facts(ts_diff):
            routes.append({"method": (f.method or "ANY").upper(), "path": f.url, "file": f.file_path})
    except Exception as e:  # noqa: BLE001
        _log.warning("route_truth.ts_producer_failed", error=type(e).__name__)
    try:                                  # FastAPI / Flask / Django producers
        py_diff = _pseudo_diff(files, (".py",))
        if py_diff:
            from v2.contracts import python as _py  # noqa: PLC0415
            for f in _py.extract_producer_facts(py_diff):
                if not _is_test(f.file_path or ""):
                    routes.append({"method": (f.method or "ANY").upper(), "path": f.url,
                                   "file": f.file_path})
    except Exception as e:  # noqa: BLE001
        _log.warning("route_truth.py_producer_failed", error=type(e).__name__)
    try:
        for f in _ts.extract_consumer_facts(ts_cdiff):
            if not _is_test(f.file_path or ""):
                c = {"method": (f.method or "GET").upper(), "path": f.url,
                     "file": f.file_path, "line": f.line_no}
                lines = (files.get(f.file_path) or "").splitlines()
                ln = int(f.line_no or 0)
                if 0 < ln <= len(lines):
                    b = _tg.ts_line_base(" ".join(lines[ln - 1:ln + 2]), files.get(f.file_path) or "", envm)
                    if b:
                        c["base"] = b
                    if not (c.get("base") or {}).get("url"):   # ${this.base}/x
                        from v2.contracts import call_fields as _cfj  # noqa: PLC0415
                        bp = _cfj.member_base_path(" ".join(lines[ln - 1:ln + 2]), files.get(f.file_path) or "")
                        if bp and not c["path"].startswith(bp.rstrip("/") + "/"):
                            c["path"] = bp.rstrip("/") + "/" + c["path"].lstrip("/")
                calls.append(c)
    except Exception as e:  # noqa: BLE001
        _log.warning("route_truth.ts_consumer_failed", error=type(e).__name__)
    calls += _cs_consumer_calls(files, world)
    from v2.contracts import py_calls as _pyc  # noqa: PLC0415 — Python calls are read too
    py_calls, py_unres = _pyc.consumer_calls(all_files, is_test=_is_test)
    from v2.contracts import dart_calls as _dc  # noqa: PLC0415 — Flutter http / dio calls
    dart_calls, dart_unres = _dc.consumer_calls(files, is_test=_is_test)
    calls += py_calls + dart_calls
    py_unres = {**py_unres, **dart_unres}
    for c in calls:                     # a config KEY base -> its configured URL
        b = c.get("base") or {}
        if b.get("key") and not b.get("url"):
            v = _tg.config_lookup(cfg, b["key"]) or b.get("default_url") or ""
            if v:
                c["base"] = {**b, "url": v, "how": f"{b.get('how')} = {_tg.host_of(v)}"}
    seen: set = set()
    uniq = []
    for c in calls:
        k = (c["method"], c["path"], c["file"])
        if k not in seen:
            seen.add(k)
            uniq.append(c)
    per_file: dict = {}
    for c in uniq:
        per_file[c["file"]] = per_file.get(c["file"], 0) + 1
    from v2.contracts import pr_scope as _ps  # noqa: PLC0415 — contract-pr-scoped
    scoped_sites = _ps.enabled()
    got_lines: dict = {}
    if scoped_sites:   # every extracted call line, BEFORE the (method, path, file) de-dup: two identical
        for c in calls:   # calls on two lines are two sites (acmeapp funnel.service.ts:604/608)
            if c.get("line"):
                got_lines.setdefault(c["file"], set()).add(int(c["line"]))
    unresolved: dict = {}
    unresolved_lines: dict = {}
    file_bases: dict = {}
    for rel, text in files.items():
        if _is_test(rel) or rel.endswith((".py", ".dart")):   # py / dart unresolved come from their modules
            continue
        rx = _CS_RAW_SITE if rel.endswith(".cs") else _TS_RAW_SITE
        if scoped_sites:
            raw = [(text or "").count("\n", 0, m.start()) + 1 for m in rx.finditer(text or "")]
            left = _unmatched_sites(raw, got_lines.get(rel) or set())
            # a wrapper helper (one raw site, its calls extracted on the helper's call lines) is not a runtime
            # URL: never more than "raw sites - extracted call lines"
            n_left = min(len(left), max(0, len(raw) - len(got_lines.get(rel) or ())))
            if n_left:
                unresolved_lines[rel] = left
        else:
            n = len(rx.findall(text or ""))
            n_left = n - per_file.get(rel, 0)
        if n_left > 0:
            unresolved[rel] = n_left
            if rel.endswith(".cs") and world:
                b = _tg.cs_file_base(rel, text, world)
                if b and b.get("key") and not b.get("url"):
                    v = _tg.config_lookup(cfg, b["key"]) or b.get("default_url") or ""
                    b = {**b, "url": v} if v else b
                if b and (b.get("url") or b.get("key")):
                    file_bases[rel] = b
    for rel, n in py_unres.items():     # Python calls whose URL is built at runtime (py_calls)
        unresolved[rel] = unresolved.get(rel, 0) + n
    if auth:
        routes = _ra.type_routes(routes, files)   # {id:int} never serves a literal (ASP.NET 404)
        icpt = _ra.interceptor_headers(files)
        for c in uniq:   # a trailing query-string interpolation glued to a segment (/analytics${qs})
            c["path"] = re.sub(r"(?<=[^/{}])\{[^}/]*\}$", "", c["path"]) or c["path"]
            c["hdrs"] = sorted(set(_ra.call_headers(files.get(c["file"]) or "", c.get("line") or 0)) | set(icpt))
            c["browser"] = bool(browser and _ra.browser_file(c["file"]))
    from v2.contracts import auth_scheme as _as  # noqa: PLC0415
    if _as.enabled():   # which credential each route needs / each call sends
        routes = _as.annotate_routes(routes, files)
        for c in uniq:
            ca = _as.call_auth(all_files, c)
            if ca:
                c["auth"] = ca
    return {"routes": routes, "calls": uniq, "unresolved": unresolved, "file_bases": file_bases,
            **({"unresolved_lines": unresolved_lines} if scoped_sites else {}),
            "key_gate": gate,
            "config_urls": sorted(set(cfg.values()) | set(envm.values()))[:200], "n_files": len(files),
            **({"ext": ext} if ext else {})}


def _unmatched_sites(raw: list, got: set) -> list:
    """PURE. Raw HTTP call-site lines no extracted call accounts for: each extracted line covers ONE site
    at most, the nearest within a few lines (a wrapped call's fact sits on a later line)."""
    free = sorted(got)
    left = []
    for ln in sorted(raw):
        best = None
        for g in free:
            if -2 <= g - ln <= 4 and (best is None or abs(g - ln) < abs(best - ln)):
                best = g
        if best is None:
            left.append(ln)
        else:
            free.remove(best)
    return left


def _ext_scan(files: dict) -> dict:
    """sq-external: the repo's external-service signals, stored with the facts (cached per
    SHA) so the registry refresh never re-reads a repo. {} when off / failed."""
    try:
        from v2.external_services import discover as _xd  # noqa: PLC0415
        from v2.external_services import enabled as _xon  # noqa: PLC0415
        return _xd.compact_scan(_xd.scan(files)) if _xon() else {}
    except Exception as e:  # noqa: BLE001
        _log.warning("route_truth.ext_scan_failed", error=type(e).__name__)
        return {}


def _ext_bind(externals: Optional[list], base: dict, kind: str, tgt: str) -> str:
    """sq-external: the registered external service a call's base names ('' = none) - a call to it is an
    external call (listed, never 'unknown')."""
    if not externals or kind not in ("none", "host"):
        return ""
    from v2.external_services import registry as _xr  # noqa: PLC0415
    b = base or {}
    host = tgt if kind == "host" else (_tg.host_of(b.get("url") or "") if b.get("url") else "")
    return _xr.match_base(externals, b.get("key") or "", host)


# ── judgment ─────────────────────────────────────────────────────────────

def _served_methods(path: str, routes: list) -> Optional[set]:
    """Verbs the producer serves at `path` (None = path not served).
    a runtime segment of the call (`/v2/api/${type}/pricing` -> {p}) matches any
    served segment at that depth (Django serves course|curriculum|consultancy there)."""
    from v2.contracts import pr_scope as _ps  # noqa: PLC0415
    from v2.contracts.route_existence import route_existence_verdict  # noqa: PLC0415
    wild = _ps.enabled() and _ps.has_dynamic(path)
    ms: set = set()
    for r in routes:
        if route_existence_verdict(path, [r.get("path") or ""]) == "match" or (
                wild and _ps.wild_match(path, r.get("path") or "")):
            ms.add((r.get("method") or "ANY").upper())
    return ms or None


def _call_ok(call: dict, routes: list) -> tuple:
    ms = _served_methods(call["path"], routes)
    if ms is None:
        return False, "route not served"
    if "ANY" in ms or call["method"] in ms:
        return True, ""
    return False, f"served only as {'/'.join(sorted(ms))}"


def _auth_ok(call: dict, gate: dict) -> tuple:
    """A browser call to a service that answers 401 without its server key header."""
    from v2.contracts import route_auth as _ra  # noqa: PLC0415
    hdr = str(gate.get("header") or "")
    if not (call.get("browser") and _ra.gate_applies(gate, call.get("path") or "")):
        return True, ""
    if hdr.lower() in (call.get("hdrs") or []):
        return True, ""
    return False, (f"needs the server key header {hdr} ({gate.get('file')}); a browser call without it "
                   "gets 401 Unauthorized — call it through a back-end that holds the key")


_UNTYPE = re.compile(r"\{(\w+):[^{}]*\}")


def _bind(calls: list, producers: dict, me: str) -> Optional[str]:
    scores = {}
    for pname, routes in producers.items():
        if pname == me or not routes:
            continue
        # WHICH service is it: a typed param ({id:int}) still names that service's path
        routes = [{**r, "path": _UNTYPE.sub(r"{\1}", r.get("path") or "")} if ":" in (r.get("path") or "") else r
                  for r in routes]
        scores[pname] = sum(1 for c in calls if _served_methods(c["path"], routes))
    best = sorted(scores.items(), key=lambda kv: -kv[1])
    if not best or best[0][1] == 0:
        return None
    if len(best) > 1 and best[1][1] == best[0][1]:
        return None
    if best[0][1] < _MIN_BIND_RATIO * len(calls):
        return None
    return best[0][0]


def _catalog(repos: dict, names: Optional[dict]) -> list:
    return [{"id": n, "name": (names or {}).get(n) or "", "repo_full": n} for n in repos]


def _bind_base(base: dict, catalog: list, me: str) -> tuple:
    """('project', key, how) | ('self', key, how) | ('host', host, why) |
    ('external', host, why) | ('none', '', why) for one call's base."""
    from v2.contracts import service_bind as _sb  # noqa: PLC0415
    b = base or {}
    how = b.get("how") or ""
    url = b.get("url") or ""
    if url:
        host = _tg.host_of(url)
        if _tg.is_link_local(host):
            return "external", host, "cloud metadata endpoint"
        proj, ev = _sb.bind(url, catalog, {}, None, None)
        if proj is not None:
            return ("self" if proj["id"] == me else "project"), proj["id"], f"{how} ({ev})"
        if b.get("key") and _cv.enabled():   # V1_BASE_URL = https://api.brand.com -> the v1API project by name
            proj, ev = _sb.bind(str(b["key"]).split(".")[-1], catalog, {}, None, None)
            if proj is not None and proj["id"] != me:
                return "project", proj["id"], f"{how} -> name ({ev})"
        return "host", host, how
    key = b.get("key") or ""
    if key:
        label = key.split(".", 1)[1] if key.startswith("environment.") else key
        proj, ev = _sb.bind(label, catalog, {}, None, None)
        if proj is not None:
            return ("self" if proj["id"] == me else "project"), proj["id"], f"{how} -> name ({ev})"
        return "none", "", f"{how}: no URL configured for it and its name matches no project"
    if b.get("head"):
        return "none", "", f"{how}: couldn't resolve that base"
    if b.get("none"):
        return "none", "", how
    return "none", "", ""


def judge(repos: dict, focus: set, names: Optional[dict] = None, *args, **kw) -> dict:
    """PURE. See _judge; adds own_checked = {repo: calls the PR added/changed that were verified}."""
    own: dict = {}
    res = _judge(repos, focus, names, *args, _own_checked=own, **kw)
    res["own_checked"] = own
    return res


def _judge(repos: dict, focus: set, names: Optional[dict] = None,
          changed: Optional[dict] = None, base_routes: Optional[dict] = None,
          base_calls: Optional[dict] = None, externals: Optional[list] = None,
          added: Optional[dict] = None, base_unresolved: Optional[dict] = None,
          _own_checked: Optional[dict] = None) -> dict:
    """PURE. repos = {name: facts|None}; focus = the repos this spec changed;
    names = {repo: project name} (optional, for base -> project binding).
    Returns {verdict, checked, violations, unknown, external, bound, summary}.

    Each call is tied to ONE service by its BASE first (route_targets: typed /
    named HttpClient BaseAddress, IOptions/config keys -> appsettings URL, Angular
    environment members, literal URLs); a base that is a third-party host is
    'external' (not a contract). Calls with no usable base fall back to the old
    file-level path overlap. Whatever is still untied is UNKNOWN, per call, with
    the exact reason.

    changed = {repo: {files the PR changed}} (None = treat every file as changed).
    A call in a file the PR did NOT change is not this PR's: its mismatch / unknown
    is listed as PRE-EXISTING (information), unless the PR changed the producer and
    the call WAS served at the PR's base (base_routes) — then the PR broke it: RED.
    base_calls = {repo: [calls at the PR's base]}: a call the PR
    did not add or change (same method + path + file at its base) is not this PR's
    either, even in a file the PR touched.
    externals = the workspace's registered external services (v2/external_services/registry.matcher): a call
    whose base setting / host is one of them is EXTERNAL (named), not unknown (sq-external).
    added = {repo: {file: {head line numbers the PR added}}} and base_unresolved = {repo: {file: n}}
: a call whose URL is built at runtime is this PR's only when the PR added that
    line (or, without line info, when the file has more such calls than at the base)."""
    from v2.contracts import pr_scope as _ps  # noqa: PLC0415
    scoped = _ps.enabled()
    own_checked: dict = _own_checked if _own_checked is not None else {}
    _old = {n: {(c.get("method"), c.get("path"), c.get("file")) for c in cs or []}
            for n, cs in (base_calls or {}).items()}
    violations: list = []
    unknown: list = []
    preexisting: list = []
    external: dict = {}
    bound: dict = {}
    checked = 0
    clear = _cv.enabled()   # contract-clear-verdict
    own_names = _cv.own_names(repos, names) if clear else set()
    if not focus:
        if clear:   # the PR's repo is not a project of this workspace: nothing cross-repo to judge
            res = _out(VERIFIED, 0, [], [])
            res.update(no_cross=True, summary="No cross-repo calls changed (this repository is not a workspace project).")
            return res
        return _out(UNKNOWN, 0, [], [{"why": "no changed repo"}])
    for fname in sorted(focus):
        if repos.get(fname) is None:
            unknown.append({"repo": fname, "why": "source not readable"})
    producers = {n: (f or {}).get("routes") or [] for n, f in repos.items() if f}
    catalog = _catalog(repos, names)
    plan: list = []               # (cname, file, call, kind, target, why)
    own: set = set()
    for cname, facts in sorted(repos.items()):
        if not facts:
            continue
        for c in facts.get("calls") or []:
            kind, tgt, why = _bind_base(c.get("base") or {}, catalog, cname)
            xname = _ext_bind(externals, c.get("base") or {}, kind, tgt)
            if not xname and kind == "project" and " -> name (" in why and clear:
                xname = _ext_bind(externals, c.get("base") or {}, "none", "")   # a registered setting wins a name guess
            if xname:
                kind, tgt, why = "external", xname, f"registered external service {xname}"
            if kind in ("project", "self") and (c.get("base") or {}).get("url"):
                own.add(_tg.reg_domain(_tg.host_of(c["base"]["url"])))
            plan.append((cname, c["file"], c, kind, tgt, why))
        for u in facts.get("config_urls") or []:
            k, _t, _w = _bind_base({"url": u}, catalog, cname)
            if k in ("project", "self"):
                own.add(_tg.reg_domain(_tg.host_of(u)))

    def _own(cname: str, file: str) -> bool:
        if changed is None or cname not in changed:
            return True
        return file in (changed.get(cname) or set())

    def _mine(cname: str, file: str, c: dict) -> bool:
        return _own(cname, file) and (c.get("method"), c.get("path"), file) not in _old.get(cname, ())

    def _unknown(cname: str, file: str, row: dict) -> None:
        if cname in focus and _mine(cname, file, row):
            unknown.append(row)
        else:
            preexisting.append({**row, "kind": "unknown"})

    def _check(cname: str, file: str, c: dict, target: str) -> None:
        nonlocal checked
        if scoped and _ps.all_dynamic(c.get("path") or ""):   # /v2/{p}: nothing static to judge
            _unknown(cname, file, {"repo": cname, "file": file, "line": c.get("line"), "method": c["method"],
                                   "path": c["path"], "why": "call URL built dynamically (path built at runtime)"})
            return
        if not producers.get(target):
            _unknown(cname, file, {"repo": cname, "file": file, "line": c.get("line"),
                                   "method": c["method"], "path": c["path"],
                                   "why": f"{_short(target)}'s routes couldn't be read"})
            return
        ok, why = _call_ok(c, producers[target])
        if ok:   # served, but behind a server key a browser can't send → 401
            ok, why = _auth_ok(c, (repos.get(target) or {}).get("key_gate") or {})
        if ok and c.get("auth"):   # the call's credential vs the route's auth
            from v2.contracts import auth_scheme as _as  # noqa: PLC0415
            if _as.enabled():
                ok, why = _as.scheme_check(c, producers[target])
        checked += 1
        bound[target] = bound.get(target, 0) + 1
        if ok and cname in focus and _mine(cname, file, c):
            own_checked[cname] = own_checked.get(cname, 0) + 1
        if ok:
            return
        row = {"consumer": cname, "producer": target, "file": file, "line": c.get("line"),
               "method": c["method"], "path": c["path"], "why": why}
        if cname in focus and _mine(cname, file, c):
            violations.append(row)
            return
        before = (base_routes or {}).get(target)
        if target in focus and changed is None:
            violations.append(row)                          # no PR context: legacy rule
        elif target in focus and before is None:
            unknown.append({"repo": cname, "file": file, "line": c.get("line"), "method": c["method"],
                            "path": c["path"], "why": f"{_short(target)} doesn't serve it ({why}); "
                            "its routes before this PR couldn't be read to tell who broke it"})
        elif target in focus and _call_ok(c, before)[0]:
            violations.append({**row, "why": why + " (served before this PR)"})
        else:
            preexisting.append({**row, "kind": "mismatch"})

    xroutes = {m.get("name"): (m.get("routes") or [], m.get("source_repo") or "") for m in externals or []
               if m.get("routes")}

    def _ext_check(cname: str, file: str, c: dict, xname: str) -> None:
        """sq-external2: a registered external service whose SOURCE REPO Squad indexed - the call must be one of the
        routes its own code serves (a base path prefix on the call is folded). No index -> listed external only."""
        nonlocal checked
        rs, src = xroutes.get(xname) or ([], "")
        if not rs:
            return
        ok, why = _call_ok(c, rs)
        if not ok and str(c.get("path") or "").count("/") > 1:
            alt = {**c, "path": "/" + str(c["path"]).lstrip("/").split("/", 1)[1]}
            ok2, _w = _call_ok(alt, rs)
            ok, why = (True, "") if ok2 else (ok, why)
        checked += 1
        bound[xname] = bound.get(xname, 0) + 1
        if ok:
            return
        row = {"consumer": cname, "producer": f"{xname} (external; code {src})", "file": file, "line": c.get("line"),
               "method": c["method"], "path": c["path"], "why": why + f" by {xname}'s own code ({src})"}
        if _mine(cname, file, c):
            violations.append(row)
        else:
            preexisting.append({**row, "kind": "mismatch"})

    leftovers: dict = {}
    tied = {(cn, f) for (cn, f, _c, k, _t, _w) in plan if k == "project"}
    for cname, file, c, kind, tgt, why in plan:
        if kind == "project":
            if cname in focus or tgt in focus:
                _check(cname, file, c, tgt)
            continue
        if kind == "self":
            continue
        if kind == "external":
            if cname in focus:
                external.setdefault(tgt, set()).add(f"{cname}:{file}")
                _ext_check(cname, file, c, tgt)
            continue
        ext_host = ""
        if kind == "host":
            if tgt and (_tg.reg_domain(tgt) in own or _tg.is_private_host(tgt) or _cv.own_host(tgt, own_names)):
                why = f"host {tgt} matches no project"
            else:
                ext_host = tgt             # third-party unless its path proves otherwise
        leftovers.setdefault((cname, file), []).append((c, why, ext_host))
    for (cname, file), items in sorted(leftovers.items()):
        calls = [c for c, _w, _x in items]
        tgt = _bind(calls, producers, cname)       # path overlap fallback
        if tgt is not None and (cname in focus or tgt in focus):
            tied.add((cname, file))
            for c in calls:
                _check(cname, file, c, tgt)
            continue
        for c, why, ext_host in items:
            if ext_host:
                if cname in focus:
                    external.setdefault(ext_host, set()).add(f"{cname}:{file}")
                continue
            if cname not in focus:
                continue
            _unknown(cname, file, {"repo": cname, "file": file, "line": c.get("line"),
                                   "method": c["method"], "path": c["path"],
                                   "why": (why + "; " if why else "no base address found; ")
                                   + "its path is served by no sibling service"})
    for cname, facts in sorted(repos.items()):
        if not facts or cname not in focus:
            continue
        fbases = facts.get("file_bases") or {}
        for file, n in sorted((facts.get("unresolved") or {}).items()):
            fb_kind = _bind_base(fbases.get(file) or {}, catalog, cname)[0] if file in fbases else ""
            if file in fbases and _ext_bind(externals, fbases.get(file) or {}, fb_kind or "none", ""):
                continue                    # sq-external: the file's client base is a registered external service
            if (cname, file) in tied or fb_kind == "project":
                row = {"repo": cname, "file": file, "calls": n,
                       "why": f"{n} call(s) to a project service build their URL "
                              "at runtime (call URL built dynamically)"}
                if scoped and changed is not None and cname in (changed or {}):
                    lines = (facts.get("unresolved_lines") or {}).get(file)
                    add = ((added or {}).get(cname) or {}).get(file)
                    if lines is not None and add is not None:     # line-exact: only sites the PR added
                        mine = [ln for ln in lines if ln in add][:n]
                        if mine:
                            unknown.append({**row, "calls": len(mine), "line": mine[0],
                                            "why": f"{len(mine)} call(s) to a project service build their URL "
                                                   "at runtime (call URL built dynamically)"})
                        else:
                            preexisting.append({**row, "kind": "unknown"})
                        continue
                    before = ((base_unresolved or {}).get(cname) or {})
                    if base_unresolved is not None and cname in base_unresolved:
                        extra = n - int(before.get(file) or 0)       # more runtime calls than at the base
                        if extra > 0 and _own(cname, file):
                            unknown.append({**row, "calls": extra})
                        else:
                            preexisting.append({**row, "kind": "unknown"})
                        continue
                _unknown(cname, file, row)
    ext = [{"host": h, "where": sorted(w)[:5]} for h, w in sorted(external.items())]
    if violations:
        return _out(VIOLATED, checked, violations, unknown, ext, bound, preexisting)
    if clear and changed is not None:
        unknown += _cv.unsupported_rows(focus, changed)   # a .go / .vue change is named, never a silent pass
    if checked and not unknown:
        return _out(VERIFIED, checked, [], [], ext, bound, preexisting)
    if not checked and not unknown and clear and (changed is not None or all(
            (repos.get(f) or {}).get("n_files") for f in focus)):   # no cross-repo call changed (or none at all)
        res = _out(VERIFIED, 0, [], [], ext, bound, preexisting)
        res.update(no_cross=True, summary=_cv.no_cross_summary(ext))
        return res
    if not checked and not unknown:
        unknown.append({"why": "no calls to the project's other services found"
                               + (f" ({sum(len(w) for w in external.values())} file(s) call only "
                                  f"external APIs)" if external else "")})
    return _out(UNKNOWN, checked, [], unknown, ext, bound, preexisting)


def _out(verdict, checked, violations, unknown, external=None, bound=None, preexisting=None) -> dict:
    return {"verdict": verdict, "checked": checked, "violations": violations,
            "unknown": unknown, "external": external or [], "bound": bound or {},
            "preexisting": preexisting or [],
            "summary": summary(verdict, checked, violations, unknown)}


def _short(repo: str) -> str:
    return (repo or "").rsplit("/", 1)[-1]


def summary(verdict: str, checked: int, violations: list, unknown: list) -> str:
    """<=140-char commit-status text."""
    if verdict == VIOLATED:
        v = violations[0]
        more = f" (+{len(violations) - 1} more)" if len(violations) > 1 else ""
        if str(v.get("why") or "").startswith("auth doesn't match"):   # contract-auth-scheme
            return (f"Auth doesn't match: {_short(v['consumer'])} calls {v['method']} {v['path']} with a "
                    f"credential {_short(v['producer'])} refuses (401 every time){more}")[:140]
        return (f"Routes don't match: {_short(v['consumer'])} calls {v['method']} {v['path']}; "
                f"{_short(v['producer'])}: {v['why']}{more}")[:140]
    if verdict == VERIFIED:
        return f"Routes verified on both sides: {checked} call(s) served (path+verb)."[:140]
    calls = [u for u in unknown or [] if u.get("path")]
    if calls:
        u = calls[0]
        n = len(calls)
        head = f"Not verified: {n} call(s) not tied to a service" if n > 1 else \
            "Not verified: 1 call not tied to a service"
        where = f"{_short(u.get('file', ''))}:{u.get('line')} {u['method']} {u['path']}"
        tail = "." if _cv.enabled() else ". Not a pass; check manually."   # no chore for the reader
        s = f"{head}, e.g. {where}{tail}"
        return s if len(s) <= 140 else (f"{head}, e.g. {where}"[:137] + "...")
    why = (unknown[0].get("why") if unknown else "") or "no evidence"
    return (f"Not verified: {why}." if _cv.enabled() else f"Not verified: {why}. Not a pass; check manually.")[:140]


def detail_markdown(res: dict) -> str:
    """The full report (check-run summary): every violation, every unknown call
    with file:line and WHY, what was tied to which service, external APIs."""
    lines = [f"**Route check: {res.get('verdict')}** ({res.get('checked', 0)} call(s) checked)"]
    for v in (res.get("violations") or [])[:40]:
        lines.append(f"- ❌ `{v['method']} {v['path']}` in {v['consumer']} `{v['file']}:{v.get('line')}`"
                     f" -> {v['producer']}: {v['why']}")
    unk = res.get("unknown") or []
    if unk:
        lines.append("")
        lines.append(f"**Not verified ({len(unk)}):**")
    for u in unk[:60]:
        if u.get("path"):
            lines.append(f"- ❔ {_short(u.get('repo', ''))} `{u.get('file')}:{u.get('line')}` "
                         f"`{u['method']} {u['path']}` — {u.get('why')}")
        else:
            lines.append(f"- ❔ {_short(u.get('repo', ''))} {u.get('file', '')}: {u.get('why')}")
    if len(unk) > 60:
        lines.append(f"- … +{len(unk) - 60} more")
    pre = res.get("preexisting") or []
    if pre:
        lines.append("")
        lines.append(f"**Already in the code before this PR (not counted, {len(pre)}):**")
        for p in pre[:25]:
            who = _short(p.get("consumer") or p.get("repo") or "")
            mark = "⚠️ mismatch" if p.get("kind") == "mismatch" else "❔"
            lines.append(f"- {mark} {who} `{p.get('file')}:{p.get('line')}` "
                         f"`{p.get('method')} {p.get('path')}` — {p.get('why')}")
        if len(pre) > 25:
            lines.append(f"- … +{len(pre) - 25} more")
    if res.get("unreadable"):
        lines.append("")
        lines.append("**Sibling sources not readable:** " + ", ".join(res["unreadable"]))
    if res.get("bound"):
        lines.append("")
        lines.append("**Checked against:** " + ", ".join(
            f"{_short(k)} ({n} call(s))" for k, n in sorted(res["bound"].items())))
    if res.get("external"):
        lines.append("")
        lines.append("**External APIs (not a project contract, skipped):** " + ", ".join(
            e["host"] for e in res["external"][:30]))
    return "\n".join(lines)


# ── finalize wiring ──────────────────────────────────────────────────────

def _project_rows(spec_id: str, focus_pids: list) -> dict:
    """{project_id: row} for the spec's projects + its project's sibling repos."""
    import db  # noqa: PLC0415
    pids = list(dict.fromkeys(p for p in focus_pids if p))
    with db.get_cursor() as cur:
        if spec_id:
            cur.execute("SELECT initiative_id, tenant_id FROM specs WHERE id = %s", (spec_id,))
            s = cur.fetchone() or {}
            if s.get("initiative_id"):
                cur.execute("SELECT project_id FROM initiative_repos WHERE initiative_id = %s "
                            "AND tenant_id = %s ORDER BY id", (s["initiative_id"], s["tenant_id"]))
                pids += [r["project_id"] for r in cur.fetchall() or [] if r["project_id"] not in pids]
        if not pids:
            return {}
        cur.execute("SELECT id, name, tenant_id, repos, default_branch FROM projects "
                    "WHERE id = ANY(%s)", (pids[:10],))
        return {r["id"]: dict(r) for r in cur.fetchall() or []}


def _repo_of(row: dict) -> str:
    repos = row.get("repos") or {}
    if isinstance(repos, str):
        try:
            repos = json.loads(repos)
        except ValueError as e:
            _log.debug("route_truth.repos_unparsable", error=type(e).__name__)
            repos = {}
    v = next(iter(repos.values()), "") if isinstance(repos, dict) and repos else ""
    v = (v.get("url", "") if isinstance(v, dict) else str(v or "")).strip()
    v = re.sub(r"^(git@github\.com:|https?://github\.com/)", "", v)
    return re.sub(r"\.git$", "", v).strip("/")


# ── once per head ─────────────────────
# Finalize ran this check twice per step (86-160 s each): at capture, BEFORE
# the PR existed, pr_context() found no PR for the head → no changed-file /
# base-route scope → every pre-existing mismatch in the repo counted
# (V1: always "violated 118"); after the push the same head with its PR said
# "verified". The pre-PR run is now skipped (contract_status, pre_pr=True) and
# a result computed WITH the PR scope is cached per (spec, heads) so the same
# head never re-scans.
_ONCE: dict = {}
_ONCE_TTL_S = 1800.0


def _once_key(spec_id: str, focus_sha: dict) -> tuple:
    return (spec_id or "", tuple(sorted((str(k), str(v)) for k, v in focus_sha.items())))


def _once_get(key: tuple) -> Optional[dict]:
    hit = _ONCE.get(key)
    if not hit or time.time() - hit[0] > _ONCE_TTL_S:
        return None
    return copy.deepcopy(hit[1])


def _once_put(key: tuple, res: dict) -> None:
    if len(_ONCE) > 256:
        for k in sorted(_ONCE, key=lambda k: _ONCE[k][0])[:128]:
            _ONCE.pop(k, None)
    _ONCE[key] = (time.time(), copy.deepcopy(res))


async def evaluate_for_targets(*, spec_id: str, pr_targets: list,
                               token_for: Optional[Callable] = None,
                               fetch: Optional[Callable] = None,
                               rows: Optional[dict] = None,
                               use_cache: bool = True) -> dict:
    """The verdict for a spec's PR heads. Never raises (-> UNKNOWN)."""
    import asyncio  # noqa: PLC0415
    t0 = time.time()
    try:
        focus_sha: dict = {}
        for t in pr_targets or []:
            if t.get("project_id") and t.get("sha"):
                focus_sha.setdefault(t["project_id"], t["sha"])
        if not focus_sha:
            return _out(UNKNOWN, 0, [], [{"why": "no PR head to check"}])
        once_key = _once_key(spec_id, focus_sha) if use_cache else None
        cached = _once_get(once_key) if once_key else None
        if cached is not None:
            _log.info("route_truth.cache_hit", spec_id=(spec_id or "")[:24],
                      verdict=cached.get("verdict"), heads=len(focus_sha))
            return cached
        if rows is None:
            rows = await asyncio.to_thread(_project_rows, spec_id, list(focus_sha))
        fetch = fetch or fetch_repo_facts
        if token_for is None:
            from v2.epics.merge_watch import _token_for as token_for  # noqa: PLC0415
        pr_ctx = pr_context if fetch is fetch_repo_facts else _no_ctx
        repos: dict = {}
        focus: set = set()
        changed: dict = {}
        base_routes: dict = {}
        base_calls: dict = {}
        added: dict = {}
        base_unres: dict = {}
        plan: list = []
        for pid, row in (rows or {}).items():
            key = _repo_of(row) or pid
            try:
                token = await asyncio.to_thread(token_for, key) or ""
            except Exception as e:  # noqa: BLE001
                _log.debug("route_truth.token_failed", project=pid, error=type(e).__name__)
                token = ""
            ref = focus_sha.get(pid)
            if not ref:
                from workspace.branch_resolver import aresolve_clone_branch  # noqa: PLC0415
                ref = await aresolve_clone_branch(key, row.get("default_branch"),
                                                  token=token or None, project_id=pid,
                                                  site="route_truth") \
                    if fetch is fetch_repo_facts and "/" in str(key) \
                    else (row.get("default_branch") or "main")
            plan.append((pid, key, ref, token))
            if pid in focus_sha:
                focus.add(key)

        async def _one(pid, key, ref, token):
            facts = await asyncio.to_thread(fetch, key, ref, token)
            ctx = await asyncio.to_thread(pr_ctx, key, focus_sha[pid], token) if pid in focus_sha else None
            before = None
            if ctx and ctx.get("base_sha"):
                before = await asyncio.to_thread(fetch, key, ctx["base_sha"], token)
            return key, facts, ctx, before

        # siblings in parallel: one slow (huge) repo no longer serializes the rest
        for key, facts, ctx, before in await asyncio.gather(*[_one(*p) for p in plan]):
            repos[key] = facts
            if ctx:
                changed[key] = ctx["files"]
                if ctx.get("added") is not None:      # {file: head lines the PR added}
                    added[key] = ctx["added"]
                if before and "unresolved" in before:
                    base_unres[key] = before.get("unresolved") or {}
                if before:
                    base_routes[key] = before.get("routes") or []
                    if __import__("v2.contracts.route_auth", fromlist=["_"]).enabled():   # call-level scope
                        base_calls[key] = before.get("calls") or []
        names = {(_repo_of(row) or pid): row.get("name") or "" for pid, row in (rows or {}).items()}
        scoped = bool(focus) and len(changed) == len(focus)   # every head's PR known
        tenant = next((str(r.get("tenant_id")) for r in (rows or {}).values() if r.get("tenant_id")), "")
        from v2.external_services import registry as _xr  # noqa: PLC0415
        externals = await asyncio.to_thread(_xr.tenant_matcher, tenant) if tenant else []
        res = judge(repos, focus, names, changed if scoped else None, base_routes, base_calls or None,
                    externals=externals or None, added=added or None,
                    base_unresolved=base_unres if (scoped and base_unres) else None)
        unreadable = sorted(k for k, f in repos.items() if f is None and k not in focus)
        if unreadable:
            res["unreadable"] = unreadable
            u0 = (res.get("unknown") or [{}])[0]
            if res["verdict"] == UNKNOWN and str(u0.get("why", "")).startswith("no calls"):
                u0["why"] += "; couldn't read " + ", ".join(_short(k) for k in unreadable)
                res["summary"] = summary(res["verdict"], res["checked"], res["violations"], res["unknown"])
        _log.info("route_truth.verdict", spec_id=(spec_id or "")[:24], verdict=res["verdict"],
                  checked=res["checked"], violations=len(res["violations"]),
                  unknown=len(res["unknown"]), repos=len(repos), pr_scoped=scoped,
                  ms=int((time.time() - t0) * 1000))
        if once_key and scoped:
            _once_put(once_key, res)
        return res
    except Exception as e:  # noqa: BLE001
        _log.warning("route_truth.evaluate_failed", spec_id=(spec_id or "")[:24],
                     error=f"{type(e).__name__}: {str(e)[:160]}")
        return _out(UNKNOWN, 0, [], [{"why": "route check failed to run"}])


def _no_ctx(*_a, **_k) -> None:
    return None


def pr_context(repo_full: str, sha: str, token: str, *, http=None) -> Optional[dict]:
    """{files: {paths the PR changed}, base_sha, number} of the PR whose head is
    'sha' (None when unknown -> every file counts, the pre-2026-11-01 rule)."""
    if not (repo_full and sha and token):
        return None
    import httpx  # noqa: PLC0415
    hdr = {"Authorization": "token " + token, "Accept": "application/vnd.github+json"}
    client = http or httpx.Client(timeout=30)
    try:
        r = client.get(f"https://api.github.com/repos/{repo_full}/commits/{sha}/pulls", headers=hdr)
        prs = r.json() if r.status_code == 200 else []
        pr = next((p for p in prs if ((p.get("head") or {}).get("sha") or "") == sha), None)
        pr = pr or (prs[0] if prs else None)
        if not pr:
            return None
        files: set = set()
        from v2.contracts import pr_scope as _ps  # noqa: PLC0415
        added: Optional[dict] = {} if _ps.enabled() else None
        for page in range(1, 11):
            fr = client.get(f"https://api.github.com/repos/{repo_full}/pulls/{pr['number']}/files",
                            headers=hdr, params={"per_page": 100, "page": page})
            if fr.status_code != 200:
                return None
            batch = fr.json() or []
            files |= {f.get("filename") for f in batch if f.get("filename")}
            if added is not None:   # the head lines each file's patch adds (no patch = unknown)
                for f in batch:
                    if f.get("filename") and f.get("patch") is not None:
                        added[f["filename"]] = _ps.added_lines(f.get("patch") or "")
            if len(batch) < 100:
                break
        return {"files": files, "base_sha": ((pr.get("base") or {}).get("sha") or ""),
                "number": pr.get("number"), **({"added": added} if added is not None else {})}
    except Exception as e:  # noqa: BLE001
        _log.warning("route_truth.pr_context_failed", repo=repo_full, error=type(e).__name__)
        return None
    finally:
        if http is None:
            client.close()


def combine(legacy: str, rt: Optional[dict]) -> str:
    """PURE. legacy 'holds'|'violated'|'unverified' + route truth -> final 3-state.
    GREEN ('holds') needs BOTH: no legacy negative AND the real routes verified."""
    if legacy == "violated" or (rt or {}).get("verdict") == VIOLATED:
        return "violated"
    if legacy == "holds" and (rt or {}).get("verdict") == VERIFIED:
        return "holds"
    return "unverified"


__all__ = ["VERIFIED", "VIOLATED", "UNKNOWN", "mode", "extract_facts", "files_from_dir",
           "files_from_tarball", "fetch_repo_facts", "judge", "summary", "combine",
           "evaluate_for_targets", "detail_markdown"]
