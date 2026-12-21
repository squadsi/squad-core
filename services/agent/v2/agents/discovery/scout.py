"""scout.py — bounded read-only sub-LLM digest tool for Discovery (A+++ 3.2).

WHY THIS EXISTS
===============
The discovery loop's context bloats because raw tool results (whole file
bodies, long grep dumps) enter the conversation and are re-sent on every
subsequent round. Compaction (v2/loop_compaction) treats the symptom by
stubbing old tool bodies; the scout treats the CAUSE: the main model can
delegate a focused investigation ("map the auth flow across these files",
"find all callers of X") to a cheap sub-LLM that does its own reading in
its OWN context and returns ONLY a structured digest (≤ 2000 tokens) to
the main loop. The raw file bodies never enter the discovery context.

DESIGN — deterministic gather, then exactly ONE cheap LLM call
==============================================================
A scout invocation is NOT a nested agent loop. It is:

    1. Run the caller-named searches (≤ SCOUT_MAX_SEARCHES) through the
       SAME per-project read-only tool closures the gateway dispatches to.
    2. Read the caller-named files (≤ SCOUT_MAX_READS), same closures.
    3. Make ONE LLM call on the cheap `classification` stage chain with
       `max_tokens=2000` — the digest cap is enforced by the provider,
       not by post-hoc trimming (a char-level belt still applies).
    4. Return the digest string as the tool result.

Bounds (all per scout invocation):
    * ≤ SCOUT_MAX_READS file reads (default 15)
    * ≤ SCOUT_MAX_SEARCHES searches (default 5)
    * ≤ SCOUT_DEADLINE_SECONDS wall clock (default 60) — evidence
      gathering stops early and the LLM call is wait_for-bounded by the
      remaining budget.
    * exactly ONE LLM completion attempt — no fallback chain walk. A
      transient provider failure returns an error string; the main model
      may re-invoke scout (which costs it another main-loop tool call).

MODEL CHOICE — task_type="classification"
=========================================
The digest call resolves through the existing stage config
(`_get_litellm_model("classification")`), NOT a new stage. Rationale:
classification's P1 is haiku-4.5 — verified live to return clean bounded
output on summarize/extract prompts (see spec_pipeline.py:240 history).
The `routing` chain's P1 is deepseek-v4-flash (non-thinking), which
answers this prompt shape with chain-of-thought prose and blows small
output budgets mid-prose — exactly wrong for a hard-capped digest.

READ-ONLY GUARANTEE
===================
The scout resolves tools ONLY through `_resolve_read_only_tool`, which
enforces `SCOUT_ALLOWED_TOOLS` — a hard allowlist that is a subset of
the gateway's READ_ONLY_TOOLS (pinned by test). The per-project pools
(`gateway.project_tools`) contain V1's full tool set including write
tools; the allowlist means a write tool can never be resolved, no
matter what the pool holds or what args the model sends.

COST ATTRIBUTION
================
The one LLM call flows through the explicit-charge path
(mark_skip_hook_charge + charge_completion) inside
`cost.context.scope(stage="scout")` — the scope MERGES with the parent
discovery scope, so spec_id/tenant_id carry over and only the stage tag
changes. Admin views see scout spend per spec, per stage.

FLAG
====
Runtime DB flag `scout_tool` — values "off" | "discovery", default
"off". When off, `maybe_offer_scout_tool` is a no-op: the tool is not
offered, the gateway has no runner, behavior is byte-identical.

FAIL-OPEN CONTRACT
==================
Nothing in this module raises out to the discovery loop. Every failure
path returns an error STRING that becomes the tool result, so the main
model reads it and continues investigating directly.
"""
from __future__ import annotations

import asyncio
import os
import time
from typing import Any

from observability.log_privacy import text_meta
from observability.logging import get_logger

from .tool_gateway import READ_ONLY_TOOLS, SCOUT_TOOL_NAME

_log = get_logger("squadcode.discovery.scout")


# ── Bounds (env-tunable, registered in flags/registry.py) ─────────────
SCOUT_MAX_READS = 15
SCOUT_MAX_SEARCHES = 5
SCOUT_DEADLINE_SECONDS = float(os.getenv("SQ_SCOUT_DEADLINE_SECONDS", "60"))

# Digest hard cap — the context-isolation contract. Token cap goes on
# the LLM call's max_tokens; the char cap is a defensive belt applied
# to whatever text comes back (≈4 chars/token).
SCOUT_DIGEST_MAX_TOKENS = 2000
SCOUT_DIGEST_MAX_CHARS = SCOUT_DIGEST_MAX_TOKENS * 4

# Per-evidence-item truncation so the scout's own (single) prompt stays
# bounded: 15 reads × 12K chars + 5 searches × 4K chars ≈ 200K chars
# worst case ≈ 50K tokens — comfortably inside every chain model's
# context window, and paid ONCE (the scout context is discarded).
_PER_FILE_CHARS = 12_000
_PER_SEARCH_CHARS = 4_000

# Minimum seconds of deadline budget required to start another read /
# search, and the floor for the LLM-call timeout.
_MIN_STEP_BUDGET = 5.0
_MIN_LLM_TIMEOUT = 10.0

# Hard read-only allowlist — MUST stay a subset of the gateway's
# READ_ONLY_TOOLS (pinned by test_scout_tool.py). The per-project pools
# carry V1's full tool set (including write_file); this allowlist is
# what makes the scout read-only BY CONSTRUCTION.
SCOUT_ALLOWED_TOOLS = frozenset({
    "read_file",
    "read_full_file",
    "read_file_preview",
    "search_codebase",
})
assert SCOUT_ALLOWED_TOOLS <= READ_ONLY_TOOLS  # import-time invariant


# ── Tool schema (OpenAI function format, same as litellm_tools) ───────
# The description IS the model-facing documentation — same pattern as
# submit_discovery_report (no prompt_builder change; the flag-gated
# tool carries its own teaching text).
SCOUT_TOOL_SCHEMA: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": SCOUT_TOOL_NAME,
        "description": (
            "Delegate a focused read-only investigation to a scout "
            "sub-agent. The scout runs your searches, reads the files "
            "you name (up to 15), and returns ONLY a compact digest "
            "(≤2000 tokens) answering your question — the raw file "
            "bodies never enter your context. Use it for bulk work: "
            "'map the auth flow across these files', 'find all callers "
            "of X and summarize each call site', 'what do these 10 "
            "handlers have in common'. Prefer scout over reading many "
            "files yourself; read directly only when you need exact "
            "line-level detail. The digest cites <project_id>/<repo>/"
            "<path> paths you can then cite in findings."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "question": {
                    "type": "string",
                    "description": (
                        "The specific question the scout must answer "
                        "from the named files/searches."
                    ),
                },
                "project_id": {
                    "type": "string",
                    "description": (
                        "Default workspace project id for paths/queries "
                        "that don't carry their own project prefix."
                    ),
                },
                "paths": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": (
                        "Files the scout should read (max 15). Prefer "
                        "canonical <project_id>/<repo>/<path>; repo-"
                        "relative paths use project_id."
                    ),
                },
                "search_queries": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": (
                        "Code-search queries to run first (max 5), e.g. "
                        "a symbol name to find callers of."
                    ),
                },
            },
            "required": ["question"],
        },
    },
}


SCOUT_SYSTEM_PROMPT = """\
You are a code scout. You receive ONE question plus raw evidence
(search results and file contents) gathered from the customer's
connected repositories. Answer the question from the evidence ONLY.

Output a compact structured digest, nothing else:

ANSWER: 2-6 lines directly answering the question.
KEY FILES: one line per relevant file — `<path> — why it matters`.
  Use the exact paths shown in the evidence headers.
DETAILS: the load-bearing specifics (signatures, call sites, line
  numbers, config values) the caller needs. Bullet list.
GAPS: what the evidence could NOT establish (missing files, truncated
  content, searches with no hits). Say "none" if none.

Rules:
- Never invent paths, symbols, or behavior not present in the evidence.
- Stay under 2000 tokens. Terse beats complete.
- No preamble, no markdown fences, no restating the question.
"""


# ── Flag resolution ───────────────────────────────────────────────────

def scout_mode(tenant_id: str = "") -> str:
    """Resolve the `scout_tool` runtime flag: "off" | "discovery".

    String-valued DB flag read through the flags service (same registry
    `is_on` uses); anything unrecognized — including truthy booleans —
    maps to "off" so a misconfigured flag can only DISABLE the tool.
    Never raises.
    """
    try:
        import flags  # noqa: PLC0415
        raw = flags.get("scout_tool", tenant_id=tenant_id or None, default="off")
    except Exception as exc:  # noqa: BLE001
        _log.warning(
            "scout.flag_lookup_failed",
            error=f"{type(exc).__name__}: {str(exc)[:160]}",
        )
        return "off"
    mode = str(raw or "off").strip().lower()
    return mode if mode in ("off", "discovery") else "off"


def maybe_offer_scout_tool(
    *,
    gateway: Any,
    agent: Any,
    litellm_tools: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Flag-gated wiring, called once per discovery run from
    DiscoveryAgent._run_inner after the gateway + tool list exist.

    When `scout_tool` == "discovery" for this tenant: attach a runner to
    the gateway (`gateway.scout_runner`) and return the tool list with
    SCOUT_TOOL_SCHEMA appended. Otherwise return the list unchanged —
    zero behavior change. Never raises.
    """
    try:
        tenant_id, _wid = agent._tenant_workspace_ids()
        if scout_mode(tenant_id) != "discovery":
            return litellm_tools
        gateway.scout_runner = build_scout_runner(
            gateway=gateway,
            projects=agent.projects,
        )
        _log.info(
            "discovery.scout_tool_enabled",
            tenant_id=(tenant_id or "")[:24],
            max_reads=SCOUT_MAX_READS,
            max_searches=SCOUT_MAX_SEARCHES,
            deadline_s=SCOUT_DEADLINE_SECONDS,
            digest_max_tokens=SCOUT_DIGEST_MAX_TOKENS,
        )
        return list(litellm_tools) + [SCOUT_TOOL_SCHEMA]
    except Exception as exc:  # noqa: BLE001
        _log.warning(
            "discovery.scout_wiring_skipped",
            error=f"{type(exc).__name__}: {str(exc)[:160]}",
        )
        return litellm_tools


def build_scout_runner(*, gateway: Any, projects: list[Any]):
    """Return the async runner the gateway dispatches `scout` calls to.

    Signature contract (tool_gateway._run_one): `await runner(args)`
    → digest string. The runner itself never raises — run_scout owns
    the fail-open guarantee.
    """
    async def _runner(args: dict[str, Any]) -> str:
        return await run_scout(args=args, gateway=gateway, projects=projects)

    return _runner


# ── Core ──────────────────────────────────────────────────────────────

async def run_scout(
    *,
    args: dict[str, Any],
    gateway: Any,
    projects: list[Any],
) -> str:
    """One scout invocation. Always returns a string (digest or
    "scout error: ..."), never raises."""
    t0 = time.monotonic()
    try:
        return await _run_scout_inner(
            args=args, gateway=gateway, projects=projects, t0=t0,
        )
    except Exception as exc:  # noqa: BLE001
        _log.warning(
            "scout.failed",
            error=f"{type(exc).__name__}: {str(exc)[:200]}",
            duration_ms=int((time.monotonic() - t0) * 1000),
        )
        return (
            f"scout error: {type(exc).__name__}: {str(exc)[:200]} — "
            "investigate directly with read/search tools instead."
        )


async def _run_scout_inner(
    *,
    args: dict[str, Any],
    gateway: Any,
    projects: list[Any],
    t0: float,
) -> str:
    question = str(args.get("question") or "").strip()
    if not question:
        return "scout error: 'question' is required"

    default_pid = str(args.get("project_id") or "").strip()
    known_pids = set(getattr(gateway.state, "project_ids", set()) or set())
    if default_pid and known_pids and default_pid not in known_pids:
        return f"scout error: unknown project_id {default_pid}"
    if not default_pid and len(known_pids) == 1:
        default_pid = next(iter(known_pids))

    queries = [
        str(q).strip()
        for q in (args.get("search_queries") or [])
        if str(q).strip()
    ][:SCOUT_MAX_SEARCHES]
    paths = [
        str(p).strip()
        for p in (args.get("paths") or [])
        if str(p).strip()
    ][:SCOUT_MAX_READS]
    if not queries and not paths:
        return (
            "scout error: give the scout at least one entry in `paths` "
            "or `search_queries` — it only digests evidence it is "
            "pointed at."
        )

    def _remaining() -> float:
        return SCOUT_DEADLINE_SECONDS - (time.monotonic() - t0)

    evidence: list[str] = []
    reads_done = 0
    searches_done = 0
    deadline_hit = False

    # 1) Searches first — they're cheap and ground the file reads.
    for query in queries:
        if _remaining() < _MIN_STEP_BUDGET:
            deadline_hit = True
            break
        tool = _resolve_read_only_tool(gateway, "search_codebase", default_pid)
        if tool is None:
            evidence.append(
                f"### search: {query!r}\n(search tool unavailable)"
            )
            continue
        out = await _invoke(tool, {"query": query, "project_id": default_pid})
        searches_done += 1
        evidence.append(
            f"### search: {query!r} (project {default_pid or 'n/a'})\n"
            f"{out[:_PER_SEARCH_CHARS]}"
        )

    # 2) File reads — capped, deadline-checked, read-only by allowlist.
    for raw_path in paths:
        if reads_done >= SCOUT_MAX_READS:
            break
        if _remaining() < _MIN_STEP_BUDGET:
            deadline_hit = True
            break
        pid, repo, file_path = _split_path(raw_path, gateway, default_pid)
        tool = (
            _resolve_read_only_tool(gateway, "read_full_file", pid)
            or _resolve_read_only_tool(gateway, "read_file", pid)
        )
        if tool is None:
            evidence.append(f"### file: {raw_path}\n(read tool unavailable)")
            continue
        call_args: dict[str, Any] = {"file_path": file_path}
        if pid:
            call_args["project_id"] = pid
        if repo:
            call_args["repo"] = repo
        out = await _invoke(tool, call_args)
        reads_done += 1
        canonical = "/".join(x for x in (pid, repo, file_path) if x)
        evidence.append(
            f"### file: {canonical}\n{out[:_PER_FILE_CHARS]}"
        )

    # 3) ONE cheap LLM call to digest the evidence.
    proj_lines = "\n".join(
        f"  {getattr(p, 'id', '')} | {getattr(p, 'name', '') or getattr(p, 'id', '')}"
        for p in (projects or [])
    ) or "  (none)"
    user_prompt = (
        f"QUESTION:\n{question}\n\n"
        f"WORKSPACE PROJECTS:\n{proj_lines}\n\n"
        f"EVIDENCE ({searches_done} searches, {reads_done} file reads"
        f"{', deadline hit — evidence incomplete' if deadline_hit else ''}):\n\n"
        + "\n\n".join(evidence)
    )

    from claude_runner import _get_litellm_model, _safe_temperature  # noqa: PLC0415
    from cost import context as _cost_ctx  # noqa: PLC0415
    from cost.explicit_charge import (  # noqa: PLC0415
        charge_completion,
        mark_skip_hook_charge,
    )

    model, provider = _get_litellm_model("classification")
    kwargs: dict[str, Any] = dict(
        model=model,
        messages=[
            {"role": "system", "content": SCOUT_SYSTEM_PROMPT},
            {"role": "user", "content": user_prompt},
        ],
        temperature=_safe_temperature(model, 0.0),
        # Digest hard cap (== SCOUT_DIGEST_MAX_TOKENS) — the context-
        # isolation contract of this tool. Deliberately NOT
        # model_out_limit(model): the small cap IS the feature. Written
        # as a call keyword so test_no_hardcoded_max_tokens_regression
        # sees it; allowlisted there with this reason.
        max_tokens=2000,
    )
    mark_skip_hook_charge(kwargs)
    llm_timeout = max(_MIN_LLM_TIMEOUT, _remaining())
    _t_llm = time.perf_counter()
    with _cost_ctx.scope(stage="scout"):
        try:
            resp = await asyncio.wait_for(_acompletion(**kwargs), timeout=llm_timeout)
        except Exception as exc:  # noqa: BLE001
            # ONE attempt only — no chain walk (bounded-cost contract).
            _log.warning(
                "scout.llm_failed",
                model=model,
                provider=provider,
                error=f"{type(exc).__name__}: {str(exc)[:200]}",
                reads=reads_done,
                searches=searches_done,
            )
            return (
                f"scout error: digest model call failed "
                f"({type(exc).__name__}: {str(exc)[:160]}) — "
                "investigate directly with read/search tools instead."
            )
        charge_completion(
            kwargs=kwargs,
            resp=resp,
            latency_ms=int((time.perf_counter() - _t_llm) * 1000),
        )

    digest = ""
    try:
        digest = (resp.choices[0].message.content or "").strip()
    except Exception as exc:  # noqa: BLE001
        _log.warning(
            "scout.digest_extract_failed",
            error=f"{type(exc).__name__}: {str(exc)[:160]}",
        )
    if not digest:
        return (
            "scout error: digest model returned empty content — "
            "investigate directly with read/search tools instead."
        )

    header = (
        f"SCOUT DIGEST (model={model}, files_read={reads_done}, "
        f"searches={searches_done}"
        f"{', deadline_hit=true' if deadline_hit else ''})\n"
    )
    result = _truncate_digest(header + digest)
    _log.info(
        "scout.done",
        model=model,
        provider=provider,
        reads=reads_done,
        searches=searches_done,
        deadline_hit=deadline_hit,
        digest_chars=len(result),
        duration_ms=int((time.monotonic() - t0) * 1000),
        **text_meta(question, "question"),
    )
    return result


# ── Helpers ───────────────────────────────────────────────────────────

async def _acompletion(**kwargs: Any):
    """LLM-call seam — monkeypatchable in tests. Production path is
    litellm.acompletion (prompt caching + provider kwargs are applied
    globally by cost/litellm_hook's completion wrapper)."""
    import litellm  # noqa: PLC0415
    litellm.suppress_debug_info = True
    return await litellm.acompletion(**kwargs)


async def _invoke(tool: Any, args: dict[str, Any]) -> str:
    """Invoke one read-only tool closure off-thread (same as the
    gateway). Errors come back as text — evidence, not exceptions."""
    try:
        raw = await asyncio.to_thread(tool.invoke, args)
        return raw if isinstance(raw, str) else str(raw)
    except Exception as exc:  # noqa: BLE001
        _log.warning(
            "scout.tool_invoke_failed",
            tool=getattr(tool, "name", "?"),
            arg_keys=sorted(args) if isinstance(args, dict) else None,
            error=f"{type(exc).__name__}: {str(exc)[:160]}",
        )
        return f"tool error: {type(exc).__name__}: {exc}"


def _resolve_read_only_tool(gateway: Any, name: str, project_id: str) -> Any:
    """Resolve a tool closure the scout may invoke.

    THE read-only enforcement point: only names in SCOUT_ALLOWED_TOOLS
    (⊆ READ_ONLY_TOOLS) resolve — a write tool present in the raw
    per-project pool can never be reached through here. Dispatch
    mirrors DiscoveryToolGateway._resolve_tool (per-project closure
    first, workspace-flat by_name as fallback; by_name only ever holds
    READ_ONLY_TOOLS)."""
    if name not in SCOUT_ALLOWED_TOOLS:
        return None
    if project_id:
        pool = getattr(gateway, "project_tools", {}).get(project_id)
        if pool and name in pool:
            return pool[name]
    return getattr(gateway, "by_name", {}).get(name)


def _split_path(
    raw_path: str, gateway: Any, default_pid: str
) -> tuple[str, str, str]:
    """Split a model-supplied path into (project_id, repo, file_path).

    Accepts the canonical `<project_id>/<repo>/<path>` shape from the
    discovery prompt contract, `<project_id>/<path>` (single-repo
    projects), or a bare repo-relative path (project from the scout
    call's `project_id` arg). Repo is stripped only when it can be
    identified (leading known project_id, then the project's default
    repo or the explicit second segment for multi-repo projects) —
    otherwise the read tool's own error text guides the model.
    """
    p = raw_path.strip().strip("/")
    known_pids = set(getattr(gateway.state, "project_ids", set()) or set())
    default_repos = getattr(gateway, "project_default_repos", {}) or {}

    pid = default_pid
    if "/" in p:
        head, rest = p.split("/", 1)
        if head in known_pids:
            pid, p = head, rest
    repo = ""
    if pid and "/" in p:
        head, rest = p.split("/", 1)
        default_repo = default_repos.get(pid, "")
        if default_repo and head == default_repo:
            repo, p = head, rest
        elif not default_repo:
            # Multi-repo project — canonical form carries the repo as
            # the segment after the project id.
            repo, p = head, rest
    return pid, repo, p


def _truncate_digest(text: str) -> str:
    """Char-level belt on top of the max_tokens cap. Guarantees the
    tool result handed to the main loop never exceeds
    SCOUT_DIGEST_MAX_CHARS even if a provider ignores max_tokens."""
    if len(text) <= SCOUT_DIGEST_MAX_CHARS:
        return text
    marker = "\n[scout digest truncated at cap]"
    return text[: SCOUT_DIGEST_MAX_CHARS - len(marker)] + marker
