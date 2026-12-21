"""v2/contracts/py_calls.py — the contract check reads Python HTTP calls (sq-contracts-verify, 2026-11-24).

Owner report (Alex, 2026-11-24 08:51): Squad PRs showed a grey «Squad contracts — Couldn't
verify». One cause: route_truth read only TypeScript and C# calls, so a Python service (superagent:
httpx / requests / aiohttp clients, f-strings on settings.V1_BASE_URL) never had a single call
read and its check could never say anything real.

This module turns the Python AST extractor (py_ast.extract_consumer — constants, f-strings,
wrappers, base + CONST) into route_truth call rows:

  {"method", "path", "file", "line", "base": {"key"|"url", "how"}}

The base is the setting the URL starts at (settings.V1_BASE_URL, os.getenv("X", default),
httpx.AsyncClient(base_url=...)) with its configured URL when the repo has one (pydantic
settings default, os.getenv default, .env / docker-compose) — route_truth then ties the call to
the sibling project / registered external service / third-party host it names. Calls the
extractor could not resolve are returned per file (unresolved), so a call to a project
service built at runtime is reported by name instead of silently skipped.

(default on; off = Python calls are not read, the previous behaviour).
Never raises.
"""
from __future__ import annotations

import re
from typing import Callable, Optional

from observability.logging import get_logger

_log = get_logger("squadcode.contracts.py_calls")

_PY_TEST = re.compile(r"(^|/)(tests?\.py|test_[^/]*\.py|[^/]*_tests?\.py|conftest\.py)$")


def enabled() -> bool:
    try:
        return True
    except Exception as e:  # noqa: BLE001 — a flag read never breaks the check
        _log.debug("py_calls.flag_failed", error=type(e).__name__)
        return True


def _pseudo(files: dict) -> dict:
    out = {}
    for rel, text in files.items():
        lines = (text or "").splitlines()
        out[rel] = (f"--- /dev/null\n+++ b/{rel}\n@@ -0,0 +1,{len(lines)} @@\n"
                    + "\n".join("+" + ln for ln in lines) + "\n")
    return out


def _resolve(b: dict, texts: dict) -> dict:
    """{key, default} / {url} from py_ast.base_of -> a route_truth base dict."""
    if b.get("url"):
        return {"url": b["url"], "how": "literal URL"}
    key = str(b.get("key") or "")
    if not key:
        return {}
    from v2.contracts import service_bind as _sb  # noqa: PLC0415
    url = b.get("default") or ""
    if not url:
        try:
            url = _sb.default_url(key, texts)
        except Exception as e:  # noqa: BLE001
            _log.debug("py_calls.default_url_failed", error=type(e).__name__)
            url = ""
    out = {"key": key, "how": f"setting {key}"}
    if url:
        out["url"] = url
        out["how"] = f"setting {key} = {url.split('://', 1)[-1].split('/', 1)[0]}"
    return out


def consumer_calls(files: dict, *, is_test: Optional[Callable] = None) -> tuple:
    """(calls, unresolved {file: n}) of every Python HTTP call in files (whole files, not a diff).
    files may include config files (.env / compose) — read only for base URLs."""
    if not enabled():
        return [], {}
    try:
        from v2.contracts import py_ast  # noqa: PLC0415
        from v2.contracts import route_targets as _tg  # noqa: PLC0415
        py = {r: t for r, t in (files or {}).items()
              if r.endswith(".py") and not _PY_TEST.search(r) and not (is_test and is_test(r))}
        if not py:
            return [], {}
        texts = {r: t for r, t in files.items() if r.endswith(".py") or _tg.is_config_file(r)}
        ex = py_ast.extract_consumer(_pseudo(py))
        calls = []
        for f in ex.facts:
            c = {"method": (f.method or "GET").upper(), "path": f.url, "file": f.file_path,
                 "line": f.line_no}
            b = _resolve(ex.bases.get((f.method, f.url, f.file_path, f.line_no)) or {}, texts)
            if b:
                c["base"] = b
            calls.append(c)
        unresolved: dict = {}
        for snip in ex.unresolved_snippets:
            rel = str(snip).rsplit(":", 1)[0]
            unresolved[rel] = unresolved.get(rel, 0) + 1
        return calls, unresolved
    except Exception as e:  # noqa: BLE001
        _log.warning("py_calls.failed", error=f"{type(e).__name__}: {str(e)[:120]}")
        return [], {}


__all__ = ["enabled", "consumer_calls"]
