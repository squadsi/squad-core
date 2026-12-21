"""
v2/agents/explorer.py — Read-Only Exploration Subagent

Runs in a SEPARATE context from the analyzer.
Searches and reads files, returns a condensed summary.
Never writes, edits, or modifies anything.

Used by the analyzer to gather evidence without filling its own context.
"""

import os

from identity.github_token import (
    NoGitHubTokenError,
    get_github_token,
    require_github_token,
)
from v2.api_client import get_anthropic_client

EXPLORE_PROMPT = """You are a code exploration agent. Your job is to search and read files to answer a specific question.

## Project Context
{context}

## Rules
- Use search_codebase and read_file to find answers
- Be THOROUGH — find ALL relevant files, not just the first match
- Return a CONDENSED summary — file paths, line numbers, key code snippets
- Do NOT return full file contents — only the relevant parts
- Max {budget} tool calls

## Output Format
Return a structured summary:
1. Files found and their relevance
2. Key code snippets (with file:line references)
3. Patterns observed
4. Answer to the question
"""


async def explore(
    question: str,
    project_id: str,
    project: dict,
    context: str = "",
    tool_budget: int = 15,
    tenant_id: str = "",
) -> str:
    """
    Run exploration in a separate context.
    Returns a condensed summary string.

    tenant_id is required for GitHub App token resolution on private
    repos. Falls back to project.tenant_id when empty.
    """
    # TODO:LAYERED_EXPLORER — Future improvement:
    # Layer 1: Deterministic search (code_index FTS, lifecycle graph query) — free
    # Layer 2: Haiku summarization of search results — cheap
    # Layer 3: Sonnet/Gemini only for semantic ambiguity — expensive, rare
    # Currently: single LLM pass via exploration tier (Gemini → Sonnet fallback)
    client, model, client_type = get_anthropic_client("exploration")
    if not client:
        return "[explorer] No API client available"

    # Build tools — V2 enriched docstrings (see v2/tools/local_tools.py header).
    from v2.tools.local_tools import build_local_tools
    repos = project.get("repos", {})
    _tid = tenant_id or project.get("tenant_id", "") or ""
    github_token = ""
    if repos and _tid:
        try:
            github_token = require_github_token(_tid)
        except NoGitHubTokenError as _err:
            return f"[explorer] GitHub token unavailable: {_err}"
    elif repos:
        github_token = get_github_token() or ""  # noqa: empty-tenant-token
    all_tools = build_local_tools(project_id, repos, github_token, _tid)

    # Filter to read-only
    READ_TOOLS = {
        "search_codebase", "read_file", "read_file_preview", "read_full_file",
        "list_directory", "find_files", "find_usages", "get_diff",
        "get_recent_commits", "run_command",
    }
    tools = [t for t in all_tools if getattr(t, 'name', '') in READ_TOOLS]

    # Convert langchain tools to anthropic tool format
    tool_defs = []
    tool_map = {}
    for t in tools:
        schema = t.args_schema.schema() if hasattr(t, 'args_schema') and t.args_schema else {}
        tool_def = {
            "name": t.name,
            "description": getattr(t, 'description', ''),
            "input_schema": {
                "type": "object",
                "properties": schema.get("properties", {}),
                "required": schema.get("required", []),
            }
        }
        tool_defs.append(tool_def)
        tool_map[t.name] = t

    prompt = EXPLORE_PROMPT.replace("{context}", context[:4000]).replace("{budget}", str(tool_budget))

    # Run agent loop (simple, no langgraph needed)
    messages = [{"role": "user", "content": question}]
    final_text = ""
    rounds = 0

    import asyncio

    while rounds < tool_budget:
        rounds += 1
        try:
            # Anthropic client is synchronous — run in thread pool to avoid blocking event loop.
            # asyncio.to_thread propagates contextvars; run_in_executor
            # with lambda does NOT, which drops tenant_id/spec_id on
            # the cost row.
            _msgs_snapshot = list(messages)
            # Output cap per-model. Hardcoded 4096 was the same anti-
            # pattern that bit discovery's submit_discovery_report
            # (2026-05-26 audit) — explorer's tool-call loop can emit
            # multi-thousand-token reasoning on large repos, which
            # max=4096 would truncate. model_out_limit picks the model-
            # appropriate ceiling (Sonnet 4.6 → 64K, etc.).
            from claude_runner import model_out_limit as _mol_xplr  # noqa: PLC0415
            resp = await asyncio.to_thread(
                client.messages.create,
                model=model,
                max_tokens=_mol_xplr(model),
                system=prompt,
                tools=tool_defs,
                messages=_msgs_snapshot,
            )
        except Exception as e:
            return f"[explorer] LLM error: {e}"

        texts = [b.text for b in resp.content if hasattr(b, "text") and b.text]
        tool_blocks = [b for b in resp.content if b.type == "tool_use"]

        if texts:
            final_text = "\n".join(texts)

        if resp.stop_reason == "end_turn" or not tool_blocks:
            break

        # Execute tools (in thread pool to avoid blocking event loop)
        messages.append({"role": "assistant", "content": resp.content})
        tool_results = []
        for tb in tool_blocks:
            try:
                # Langchain tools do blocking I/O — run in thread pool
                # Capture tb by value via default arg to avoid closure bug
                result = await asyncio.get_event_loop().run_in_executor(
                    None, lambda _tb=tb: tool_map[_tb.name].invoke(_tb.input)
                )
                result_str = str(result)[:3000]
            except Exception as te:
                result_str = f"Error: {te}"
            tool_results.append({
                "type": "tool_result",
                "tool_use_id": tb.id,
                "content": result_str,
            })
        messages.append({"role": "user", "content": tool_results})

    return final_text or "[explorer] No results"
