#!/usr/bin/env python3
"""Dependency smoke test for the agent/worker image (offline, no secrets, ~10 s).

Run INSIDE the built image (CI job "Agent image smoke") and, after a deploy,
inside the running prod container:

    docker run --rm -e ADMIN_WEB_TOKEN=x -e INTERNAL_WA_SECRET=x \
        -e CORS_ORIGINS=http://localhost -e SQUADCODE_ENV=test \
        -e DATABASE_URL=postgresql://ci:ci@127.0.0.1:9/ci \
        squadcode-agent:ci python scripts/smoke_deps.py --lock requirements.lock

    docker exec current-agent-1 python scripts/smoke_deps.py --lock requirements.lock

Checks (each failure is reported; exit 1 if any failed):
  1. installed distributions == the lock file (name==version), when --lock is given
  2. key third-party modules import (litellm, langchain/langgraph, DB drivers, ...)
  3. litellm.acompletion WITH tools + mock_response — the exact call shape that
     broke prod on 2026-10-20 (litellm 1.106.0 imported the optional 'mcp'
     package on every tool-calling completion -> every agent LLM call failed)
  4. the app entrypoints import: main:app (uvicorn) and the arq WorkerSettings
  5. the 'graphify' CLI is on PATH (v2/graphify_discovery shells out to it)

Nothing here touches the network: mock_response short-circuits the provider call.
"""

from __future__ import annotations

import argparse
import asyncio
import importlib
import importlib.metadata as md
import os
import re
import shutil
import sys
import time
import traceback

KEY_MODULES = [
    "litellm",
    "anthropic",
    "openai",
    "google.generativeai",
    "langchain",
    "langchain_core",
    "langchain_anthropic",
    "langchain_openai",
    "langchain_google_genai",
    "langgraph",
    "langgraph.prebuilt",
    "fastapi",
    "starlette",
    "uvicorn",
    "pydantic",
    "httpx",
    "sqlalchemy",
    "alembic",
    "psycopg",
    "psycopg2",
    "redis",
    "arq",
    "boto3",
    "stripe",
    "sentry_sdk",
    "structlog",
    "prometheus_client",
    "slack_sdk",
    "aiohttp",
    "github",
    "numpy",
    "rank_bm25",
    "sqlglot",
    "pypdf",
    "pdfminer",
    "pypdfium2",
    "PIL",
    "tenacity",
    "pybreaker",
    "psutil",
    "tree_sitter",
    "tree_sitter_sql",
]

TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "get_weather",
            "description": "Get the weather for a city",
            "parameters": {
                "type": "object",
                "properties": {"city": {"type": "string"}},
                "required": ["city"],
            },
        },
    }
]

# Provider prefixes prod routes through. mock_response never reaches the
# provider, but litellm still runs its generic + per-provider pre-call path.
MODELS = [
    "anthropic/claude-sonnet-4-5",
    "openai/gpt-4o-mini",
    "bedrock/anthropic.claude-3-5-sonnet-20240620-v1:0",
]

failures: list[str] = []


def check(name: str):
    def deco(fn):
        t0 = time.monotonic()
        try:
            detail = fn()
            print(f"PASS {name}{(' - ' + detail) if detail else ''} ({time.monotonic() - t0:.1f}s)", flush=True)
        except BaseException as exc:  # noqa: BLE001 - report everything, incl. SystemExit from config
            failures.append(name)
            print(f"FAIL {name}: {type(exc).__name__}: {exc}", flush=True)
            traceback.print_exc(limit=8)
        return fn

    return deco


def _norm(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def lock_pins(path: str) -> dict[str, str]:
    pins: dict[str, str] = {}
    with open(path, encoding="utf-8") as fh:
        for raw in fh:
            m = re.match(r"^([A-Za-z0-9][A-Za-z0-9._-]*)(\[[^\]]*\])?==([^\s;\\]+)", raw.strip())
            if m:
                pins[_norm(m.group(1))] = m.group(3)
    return pins


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--lock", help="lock file the environment must match exactly (name==version)")
    ap.add_argument("--skip-app", action="store_true", help="skip importing main:app / the arq worker")
    args = ap.parse_args()

    here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))  # services/agent (or /app)
    if here not in sys.path:
        sys.path.insert(0, here)
    os.chdir(here)
    print(f"python {sys.version.split()[0]} at {sys.executable}; app dir {here}", flush=True)

    if args.lock:

        @check(f"installed == {args.lock}")
        def _lock():
            want = lock_pins(args.lock)
            have = {_norm(d.metadata["Name"]): d.version for d in md.distributions()}
            missing = {n: v for n, v in want.items() if n not in have}
            wrong = {n: (v, have[n]) for n, v in want.items() if n in have and have[n] != v}
            if missing or wrong:
                raise AssertionError(f"missing={missing} version_mismatch(lock,installed)={wrong}")
            extra = sorted(set(have) - set(want) - {"pip", "setuptools", "wheel"})
            return f"{len(want)} pins match" + (f"; not in lock: {extra}" if extra else "")

    for mod in KEY_MODULES:

        @check(f"import {mod}")
        def _imp(mod=mod):
            importlib.import_module(mod)

    @check("litellm (a)completion(tools=..., mock_response=...)")
    def _litellm_tools():
        import litellm

        async def run():
            for model in MODELS:
                resp = await litellm.acompletion(
                    model=model,
                    messages=[{"role": "user", "content": "weather in Paris?"}],
                    tools=TOOLS,
                    tool_choice="auto",
                    mock_response="smoke-ok",
                    api_key="sk-smoke-not-real",
                )
                content = resp.choices[0].message.content
                assert content == "smoke-ok", f"{model}: unexpected content {content!r}"

        asyncio.run(run())
        resp = litellm.completion(
            model=MODELS[0],
            messages=[{"role": "user", "content": "hi"}],
            tools=TOOLS,
            mock_response="smoke-ok",
            api_key="sk-smoke-not-real",
        )
        assert resp.choices[0].message.content == "smoke-ok"
        return f"litellm {md.version('litellm')}, {len(MODELS)} providers async + sync"

    if not args.skip_app:

        @check("import main:app")
        def _main():
            mod = importlib.import_module("main")
            assert getattr(mod, "app", None) is not None, "main.app missing"
            return f"{len(mod.app.routes)} routes"

        @check("import job_queue.worker.WorkerSettings")
        def _worker():
            mod = importlib.import_module("job_queue.worker")
            assert getattr(mod, "WorkerSettings", None) is not None

    @check("graphify CLI on PATH")
    def _graphify():
        path = shutil.which("graphify")
        assert path, "graphify not on PATH (v2/graphify_discovery would degrade to its canned fallback)"
        return path

    print("\n" + ("FAILED: " + ", ".join(failures) if failures else "ALL SMOKE CHECKS PASSED"), flush=True)
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
