"""v2/graphify_discovery.py — WIRED graphify grounding for the discovery fallback.

When discovery can't localize a request it emits the canned "فينك تحددلي الصفحة؟"
clarification (spec_orchestrator.py:3306). This wires the proven graphify code-graph
(see v2/graphify_grounding) into that exact failure point: build/cache the repo's
graph, turn the (Arabic) request into English symbol terms, query the graph, and —
when it localizes — ground the request to file:line instead of asking "which page?".

Turned ON, bounded by construction: it only runs on the
ALREADY-ungrounded path, so it can only RESCUE a request that was about to get the
canned ask — it can never make a working localization worse. Best-effort end to end:
any failure (no graphify CLI, build timeout, bad graph, LLM miss) → not-grounded →
the existing fallback fires exactly as before. Never raises into discovery.

Build needs the `graphify` CLI in the agent image; query is the pure
graphify_grounding engine (no CLI). Graph is cached under the repo's .git/ with a TTL.
"""
from __future__ import annotations

import json
import os
import subprocess  # noqa: S404 — fixed argv, no shell, bounded timeout
import time

from observability.logging import get_logger
from v2.graphify_grounding import is_grounded, localize
from workspace.child_env import scrubbed_run as _scrubbed_run

_log = get_logger("squadcode.graphify_discovery")

_GRAPH_TTL_S = int(os.getenv("SQ_GRAPHIFY_GRAPH_TTL_S", "86400") or "86400")
_BUILD_TIMEOUT_S = int(os.getenv("SQ_GRAPHIFY_BUILD_TIMEOUT_S", "180") or "180")


def _graph_cache_path(repo_path: str) -> str:
    # under .git/ so it persists with the clone but is never committed/added
    return os.path.join(str(repo_path), ".git", "squadcode-graphify.json")


def _repo_head_sha(repo_path: str) -> str:
    """Current HEAD commit of the clone — the cache key. The graph rebuilds exactly
    when new code lands (which is the same trigger the atlas re-indexes on), so it's
    never staler than the code the atlas was last refreshed to. Empty on failure."""
    try:
        r = _scrubbed_run(  # noqa: S603
            ["git", "rev-parse", "HEAD"], cwd=str(repo_path),
            capture_output=True, text=True, timeout=30,
        )
        return (r.stdout or "").strip() if r.returncode == 0 else ""
    except Exception as e:  # noqa: BLE001
        _log.debug("graphify_discovery.head_sha_failed", error=type(e).__name__)
        return ""


def _read_sidecar(path: str) -> str:
    try:
        with open(path, encoding="utf-8") as fh:
            return fh.read().strip()
    except Exception as e:  # noqa: BLE001
        _log.debug("graphify_discovery.sidecar_read_failed", error=type(e).__name__)
        return ""


def _exclude_graphify_artifacts(repo_path: str) -> None:
    """Add graphify-out/ to .git/info/exclude so a later executor `git add -A` can
    NEVER ship a graphify artifact into a customer PR (fable R5). Best-effort."""
    try:
        excl = os.path.join(str(repo_path), ".git", "info", "exclude")
        line = "graphify-out/\n"
        existing = ""
        if os.path.exists(excl):
            with open(excl, encoding="utf-8") as fh:
                existing = fh.read()
        if "graphify-out/" not in existing:
            os.makedirs(os.path.dirname(excl), exist_ok=True)
            with open(excl, "a", encoding="utf-8") as fh:
                fh.write(("" if existing.endswith("\n") or not existing else "\n") + line)
    except Exception as e:  # noqa: BLE001
        _log.debug("graphify_discovery.exclude_failed", error=type(e).__name__)


def ensure_graph(repo_path: str) -> str | None:
    """Build (or reuse a cached) graphify graph.json for a repo. Returns the path or
    None. Code-only (deterministic AST, no API key). Cached under .git/ with a TTL.
    ALWAYS cleans the graphify-out/ dir out of the working tree (fable R5 — the clone
    is reused by the executor, so a stray dir would land in a customer PR). Blocking
    (subprocess) — callers run it via asyncio.to_thread. Never raises."""
    import shutil  # noqa: PLC0415
    outdir = os.path.join(str(repo_path or ""), "graphify-out")  # graphify writes here (cwd)
    try:
        if not repo_path or not os.path.isdir(repo_path):
            return None
        cache = _graph_cache_path(repo_path)
        sidecar = cache + ".sha"
        head = _repo_head_sha(repo_path)
        # Cache is valid IFF it was built for the CURRENT HEAD (tie refresh to new
        # code / re-indexing, not a clock), with a long TTL as a backstop for the
        # rare no-commit change. Rebuild on sha mismatch → always matches the code
        # the atlas was last refreshed to.
        if (os.path.exists(cache) and head and _read_sidecar(sidecar) == head
                and (time.time() - os.path.getmtime(cache)) < _GRAPH_TTL_S):
            return cache
        _exclude_graphify_artifacts(repo_path)
        r = _scrubbed_run(  # noqa: S603 — fixed argv, shell=False
            ["graphify", "extract", ".", "--code-only"],
            cwd=str(repo_path), capture_output=True, text=True,
            timeout=_BUILD_TIMEOUT_S,
        )
        src = os.path.join(outdir, "graph.json")
        if os.path.exists(src):
            os.replace(src, cache)
            if head:  # stamp the commit this graph was built for (cache key)
                try:
                    with open(sidecar, "w", encoding="utf-8") as fh:
                        fh.write(head)
                except Exception as _se:  # noqa: BLE001
                    _log.debug("graphify_discovery.sidecar_write_failed", error=type(_se).__name__)
            return cache
        _log.warning("graphify_discovery.build_no_graph",
                     rc=r.returncode, err=(r.stderr or "")[:200])
        return None
    except FileNotFoundError:
        _log.warning("graphify_discovery.cli_missing")  # graphify not installed in image
        return None
    except subprocess.TimeoutExpired:
        _log.warning("graphify_discovery.build_timeout", repo=os.path.basename(str(repo_path)))
        return None
    except Exception as e:  # noqa: BLE001
        _log.warning("graphify_discovery.build_failed", error=type(e).__name__)
        return None
    finally:
        shutil.rmtree(outdir, ignore_errors=True)  # never leave artifacts in the working tree


def _build_terms_prompt(request_text: str) -> tuple:
    system = (
        "You turn a software CHANGE REQUEST (often Arabic) into English CODE SEARCH "
        "TERMS for a symbol graph that has NO translation and NO fuzzy matching — it "
        "matches identifiers literally. Output the exact words you'd expect in the "
        "code: component/class/function/table names, UI concepts, domain nouns. "
        "English only. Include singular AND plural of each key noun (e.g. 'case','cases'). "
        "Return STRICT JSON: {\"terms\": [\"...\", ...]} with 3-12 lowercase terms, no prose."
    )
    user = f"REQUEST:\n{(request_text or '')[:1500]}\n\nTerms?"
    return system, user


def _fallback_terms(request_text: str) -> list:
    """No-LLM backstop: pull the latin/code-ish tokens already in the request."""
    import re  # noqa: PLC0415
    toks = re.findall(r"[A-Za-z][A-Za-z0-9_]{2,}", str(request_text or ""))
    seen, out = set(), []
    for t in toks:
        tl = t.lower()
        if tl not in seen:
            seen.add(tl)
            out.append(tl)
    return out[:12]


async def extract_terms(request_text: str, call_llm=None) -> list:
    """(Arabic) request → English concept/symbol terms. Uses call_llm(system,user)→text
    when given; always falls back to the request's own latin tokens. Never raises."""
    if callable(call_llm):
        try:
            system, user = _build_terms_prompt(request_text)
            raw = await call_llm(system, user)
            data = raw if isinstance(raw, dict) else json.loads(_strip_json(str(raw)))
            terms = [str(t).strip().lower() for t in (data.get("terms") or []) if str(t).strip()]
            if terms:
                return terms[:12]
        except Exception as e:  # noqa: BLE001
            _log.debug("graphify_discovery.terms_llm_failed", error=type(e).__name__)
    return _fallback_terms(request_text)


def _strip_json(s: str) -> str:
    i, j = s.find("{"), s.rfind("}")
    return s[i:j + 1] if (i != -1 and j != -1 and j > i) else s


async def ground_request(repo_paths, request_text: str, *, call_llm=None,
                         limit: int = 8) -> dict:
    """Localize an (Arabic) request to file:line across one or more repo clones using
    graphify. Returns {grounded, hits, terms, repos_built}. Best-effort; never raises.

    `grounded` is True only when a real symbol+file hit exists (not a folder/name
    collision). Caller uses the hits to SKIP the canned 'which page?' and proceed."""
    try:
        import asyncio  # noqa: PLC0415
        paths = [p for p in (repo_paths or []) if p]
        terms = await extract_terms(request_text, call_llm)
        if not terms or not paths:
            return {"grounded": False, "hits": [], "terms": terms, "repos_built": 0}
        hits, built, seen = [], 0, set()
        for rp in paths:
            # 2026-10-29: a STORED graph (v2/graph_store, built by the worker at
            # index time) is used as-is; a clone path still builds lazily — but
            # never twice for the same repo.
            stored = str(rp).endswith(".json") and os.path.isfile(str(rp))
            label = os.path.basename(os.path.dirname(str(rp)) if stored else str(rp))
            if label in seen:
                continue
            gp = rp if stored else await asyncio.to_thread(ensure_graph, rp)
            if not gp:
                continue
            seen.add(label)
            built += 1
            # json.load + scan of a potentially-huge graph also off the event loop
            _rp_hits = await asyncio.to_thread(lambda p=gp: localize(p, terms, limit=limit))
            for h in _rp_hits:
                if isinstance(h, dict):
                    h["repo"] = label
                    hits.append(h)
        hits.sort(key=lambda h: h.get("score", 0), reverse=True)
        hits = hits[:limit]
        grounded = is_grounded(hits)
        _log.info("graphify_discovery.result", grounded=grounded, repos_built=built,
                  n_hits=len(hits), terms=terms[:8])
        from observability import brain_metrics as _bm  # noqa: PLC0415
        _bm.hit("graph", "read", ok=bool(grounded), stage="discovery",
                detail={"graphs": built, "hits": len(hits)})
        return {"grounded": grounded, "hits": hits, "terms": terms, "repos_built": built}
    except Exception as e:  # noqa: BLE001
        _log.warning("graphify_discovery.ground_failed", error=type(e).__name__)
        return {"grounded": False, "hits": [], "terms": [], "repos_built": 0}


def format_grounded_reply(hits, language: str = "ar") -> str:
    """A grounded, honest reply that NAMES where the request maps in code — replaces
    the canned 'which page?'. Pure."""
    rows = []
    for h in (hits or [])[:5]:
        if not isinstance(h, dict):
            continue
        loc = h.get("file") or ""
        if h.get("line"):
            loc += f":{h['line']}"
        sym = h.get("symbol") or ""
        rows.append(f"• {sym} — {loc}" if sym else f"• {loc}")
    listing = "\n".join(rows)
    if language == "ar":
        return ("لقّمت طلبك في الكود هون:\n" + listing +
                "\n\nعم أكمّل على هالأساس — لو مش هاد المكان المقصود، قوللي.")
    return ("I located your request in the code here:\n" + listing +
            "\n\nProceeding on this — tell me if that's the wrong spot.")


__all__ = [
    "ensure_graph", "extract_terms", "ground_request", "format_grounded_reply",
]
