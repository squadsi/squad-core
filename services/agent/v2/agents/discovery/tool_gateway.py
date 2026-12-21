"""Controlled read-only tool gateway for Discovery.

The old single-file discovery handed the model a bag of tools and
hoped the prompt would keep it safe. This gateway is the bouncer
at the door:

    * Only the read-only tool subset is exposed.
    * Tool names are deduped — Bedrock rejects duplicate names. Each
      call is dispatched to the closure matching the LLM's explicit
      `project_id` arg (see `_resolve_tool`), so a read always lands
      in the project it named — never first-tool-wins. That explicit
      routing — not a relevance gate — is the real fix for the
      cross-project leak.
    * Every read/search names a connected workspace project. A
      connected project is ALWAYS readable: the customer connected
      that repo on purpose, so it is in scope by definition. There
      is NO relevance gate. (Pre-2026-05-21 the gateway blocked
      reads into projects an un-grounded classification had marked
      `affects=false`, and blocked all reads until that classification
      existed — a blind, pre-investigation guess that locked discovery
      out of the project holding the answer. Both removed: relevance
      is a conclusion drawn from evidence, never a precondition.)
    * Per-project tool budget capped via DiscoverySessionState.
      Excess tool_calls in a single LLM round get stub results so
      Bedrock's tool_use ↔ tool_result pairing rule is satisfied.
    * Successful reads are recorded on session state so the
      validator can verify the final report's citations.
"""
from __future__ import annotations

import asyncio
import json
import time
from dataclasses import dataclass
from typing import Any

from observability.log_privacy import sha8
from observability.logging import get_logger

from .models import DiscoverySessionState


def _arg_keys(args) -> "list | None":
    """Log-safe view of tool args: key names only (values can carry the
    customer's question or code; never logged, see observability/log_privacy)."""
    return sorted(args) if isinstance(args, dict) else None

_log = get_logger("squadcode.discovery.gateway")

ATLAS_TOOLS = frozenset({
    "atlas_lookup",
    "atlas_endpoint",
    "atlas_table",
    "atlas_links",
})

READ_ONLY_TOOLS = frozenset({
    "search_codebase",
    "read_file",
    "read_file_preview",
    "read_full_file",
    "list_directory",
    "find_files",
    "find_usages",
    "list_repos",
}) | ATLAS_TOOLS

READ_TOOLS = frozenset({"read_file", "read_file_preview", "read_full_file"})
SEARCH_TOOLS = frozenset({
    "search_codebase", "find_files", "find_usages", "list_directory",
})

# A+++ 3.2 — the scout sub-agent tool name. Deliberately NOT in
# READ_ONLY_TOOLS: `scout` is not a langchain closure in `by_name`, it
# dispatches to `self.scout_runner` (wired flag-gated by
# scout.maybe_offer_scout_tool). Defined here (not in scout.py) so the
# dispatch owner names the tool and scout.py imports one-way — no cycle.
SCOUT_TOOL_NAME = "scout"
# `live_probe` — read-only HTTP observe of the running system (2026-08-07).
# Same special-dispatch pattern as scout: not a langchain closure; dispatches to
# `self.live_probe_runner`, wired flag-gated by
# live_probe_tool.maybe_offer_live_probe_tool. Defined here so the dispatch owner
# names the tool and live_probe_tool.py imports one-way (no cycle).
LIVE_PROBE_TOOL_NAME = "live_probe"


@dataclass(slots=True)
class ToolExecutionResult:
    tool_call_id: str
    name: str
    content: str


class DiscoveryToolGateway:
    def __init__(
        self,
        *,
        tools: list[Any],
        state: DiscoverySessionState,
        project_default_repos: dict[str, str] | None = None,
        project_tools: dict[str, dict[str, Any]] | None = None,
        scout_runner: Any = None,
    ) -> None:
        self.state = state
        # A+++ 3.2 — optional scout sub-agent runner (async callable:
        # parsed args dict → digest string). None (the default) means
        # the `scout` tool name stays blocked by `_blocked_reason` —
        # byte-identical pre-scout behavior. Wired flag-gated by
        # scout.maybe_offer_scout_tool after gateway construction.
        self.scout_runner = scout_runner
        # `live_probe` runner (read-only HTTP observe) — wired flag-gated by
        # live_probe_tool.maybe_offer_live_probe_tool after construction. None
        # ⇒ the tool is not offered; dispatch below is a no-op.
        self.live_probe_runner: Any = None
        # project_id → default repo alias for that project. Used by
        # `_canonical_path` to reconstruct the three-segment canonical
        # form (`<project_id>/<repo>/<file_path>`) when the LLM omits
        # `repo` from its tool args.
        self.project_default_repos: dict[str, str] = dict(
            project_default_repos or {}
        )
        # project_id → {tool_name: tool} — per-project read tool
        # closures. Each `local_tools.build_local_tools(project_id, repos, ...)`
        # call returns tools that close over a SINGLE project's repo
        # set + RepoManager; the gateway must dispatch each tool call
        # to the closure that matches the LLM's `args["project_id"]`,
        # NOT to a workspace-flat first-tool-wins map.
        #
        # Pre-fix history (sessions on 2026-05-04 / 2026-05-05): the
        # gateway dedup'd by tool name — only the first project's
        # `read_file` survived. Every subsequent call routed to that
        # closure regardless of args["project_id"], because
        # `_read_file_impl(file_path, repo, ...)` doesn't take
        # `project_id` and dispatches off its captured `repos` dict +
        # `RepoManager`. Result: when the LLM correctly asked for
        # `project_id='proj_27940e9afbc2' repo='v1API'` it got
        # `Error: Unknown repo 'v1API'. Available: ['Panel']` because
        # the survived closure was a different project's. Confirmed in
        # CloudWatch /squadcode/agent at 2026-05-05 06:15 UTC.
        self.project_tools: dict[str, dict[str, Any]] = {
            pid: dict(pool) for pid, pool in (project_tools or {}).items()
        }
        # `by_name` stays as the schema source for the LLM (Bedrock
        # rejects duplicate tool names — one schema entry per tool).
        # Dispatch goes through `_resolve_tool` so per-project tools
        # land on the right closure.
        self.by_name: dict[str, Any] = {}
        for tool in tools:
            name = getattr(tool, "name", "")
            if not name or name not in READ_ONLY_TOOLS:
                continue
            if name in self.by_name:
                continue
            self.by_name[name] = tool

    async def run_batch(self, tool_calls: list[Any]) -> list[dict[str, str]]:
        # Honor the per-state budget. Any calls in this batch that
        # would push us past the budget get stubbed so Bedrock's
        # tool_use ↔ tool_result pairing rule stays satisfied.
        remaining = self.state.remaining_tool_calls
        allowed = tool_calls[:remaining]
        blocked = tool_calls[remaining:]

        results: list[dict[str, str]] = []
        if allowed:
            batch = await asyncio.gather(
                *(self._run_one(call) for call in allowed),
            )
            results.extend(self._to_tool_message(x) for x in batch)

        for call in blocked:
            results.append({
                "tool_call_id": call.id,
                "role": "tool",
                "name": call.function.name,
                "content": (
                    "tool budget exhausted — this tool call was not executed"
                ),
            })
        return results

    async def _run_one(self, call: Any) -> ToolExecutionResult:
        name = call.function.name
        args = self._parse_args(call.function.arguments)
        self.state.tool_calls_made += 1
        t0 = time.monotonic()

        # ── A+++ 3.2: scout sub-agent dispatch ──────────────────────
        # One main-loop tool call = one scout invocation, counted
        # against the same budget (increment above) and stubbed by the
        # same run_batch slicing when the budget is exhausted. The
        # runner owns the fail-open contract (digest or "scout error:"
        # string, never a raise); the extra try is belt-and-braces so
        # a broken runner can never kill the round. Digest paths are
        # harvested into searched_file_paths — the scout provably read
        # those files, so a finding citing one is grounded (same rule
        # as grep-surfaced paths, see _harvest_searched_paths).
        if name == SCOUT_TOOL_NAME and self.scout_runner is not None:
            try:
                digest = await self.scout_runner(args)
                digest = digest if isinstance(digest, str) else str(digest)
            except Exception as exc:  # noqa: BLE001
                digest = f"scout error: {type(exc).__name__}: {str(exc)[:200]}"
                _log.warning(
                    "discovery.scout_dispatch_failed",
                    error=f"{type(exc).__name__}: {str(exc)[:200]}",
                )
            scout_paths_added = self._harvest_searched_paths(digest)
            _log.info(
                "discovery.tool",
                name=name, arg_keys=_arg_keys(args), args_sha=sha8(str(args)),
                status="error" if digest.startswith("scout error:") else "ok",
                result_bytes=len(digest),
                duration_ms=int((time.monotonic() - t0) * 1000),
                budget_used=self.state.tool_calls_made,
                budget_total=self.state.tool_budget,
                searched_paths_added=scout_paths_added,
            )
            return ToolExecutionResult(call.id, name, digest)

        # `live_probe` — read-only HTTP observe (SSRF-guarded in v2.live_probe).
        if name == LIVE_PROBE_TOOL_NAME and self.live_probe_runner is not None:
            try:
                result = await self.live_probe_runner(args)
                result = result if isinstance(result, str) else str(result)
            except Exception as exc:  # noqa: BLE001
                result = f"live_probe error: {type(exc).__name__}: {str(exc)[:200]}"
                _log.warning("discovery.live_probe_dispatch_failed",
                             error=f"{type(exc).__name__}: {str(exc)[:200]}")
            _log.info(
                "discovery.tool", name=name, arg_keys=_arg_keys(args), args_sha=sha8(str(args)),
                status="error" if result.startswith("live_probe error:") else "ok",
                result_bytes=len(result),
                duration_ms=int((time.monotonic() - t0) * 1000),
                budget_used=self.state.tool_calls_made,
                budget_total=self.state.tool_budget,
            )
            return ToolExecutionResult(call.id, name, result)

        block_reason = self._blocked_reason(name, args)
        if block_reason:
            self.state.tool_errors.append(block_reason)
            _log.info(
                "discovery.tool",
                name=name, arg_keys=_arg_keys(args), args_sha=sha8(str(args)),
                status="blocked", reason=block_reason[:160],
                duration_ms=int((time.monotonic() - t0) * 1000),
                budget_used=self.state.tool_calls_made,
                budget_total=self.state.tool_budget,
            )
            return ToolExecutionResult(call.id, name, block_reason)

        tool = self._resolve_tool(name, args)
        if tool is None:
            _log.warning(
                "discovery.tool",
                name=name, arg_keys=_arg_keys(args), args_sha=sha8(str(args)),
                status="unavailable",
                duration_ms=int((time.monotonic() - t0) * 1000),
                budget_used=self.state.tool_calls_made,
                available_tools=sorted(self.by_name.keys()),
            )
            return ToolExecutionResult(
                call.id, name, f"tool unavailable: {name}",
            )

        try:
            raw = await asyncio.to_thread(tool.invoke, args)
            content = raw if isinstance(raw, str) else str(raw)
            status = "ok"
            err = ""
        except Exception as exc:  # noqa: BLE001
            content = f"tool error: {type(exc).__name__}: {exc}"
            status = "error"
            err = f"{type(exc).__name__}: {exc}"

        self._track_success(name, args)
        atlas_paths_added = 0
        searched_paths_added = 0
        if status == "ok" and name in ATLAS_TOOLS:
            atlas_paths_added = self._harvest_atlas_paths(content)
        elif status == "ok" and name in SEARCH_TOOLS:
            searched_paths_added = self._harvest_searched_paths(content)
        _log.info(
            "discovery.tool",
            name=name, arg_keys=_arg_keys(args), args_sha=sha8(str(args)),
            status=status, error=err[:160],
            result_bytes=len(content),
            duration_ms=int((time.monotonic() - t0) * 1000),
            budget_used=self.state.tool_calls_made,
            budget_total=self.state.tool_budget,
            atlas_paths_added=atlas_paths_added,
            searched_paths_added=searched_paths_added,
        )
        return ToolExecutionResult(call.id, name, content[:20000])

    def _resolve_tool(self, name: str, args: dict[str, Any]) -> Any:
        """Pick the right tool instance for this call.

        Atlas tools are workspace-scoped — they're closed over
        (tenant_id, workspace_id) at build time and answer
        cross-project questions. Use the single registered instance
        from `self.by_name`.

        Per-project read tools (search_codebase / read_file /
        list_directory / find_files / find_usages / list_repos /
        read_file_preview / read_full_file) are closed over a single
        project's repo set and RepoManager. Dispatch by
        `args["project_id"]` so the closure matches the project the
        LLM asked about. Falls back to `by_name` if the project_id
        isn't in our per-project map (e.g. the project was added
        after gateway construction) — the policy check in
        `_blocked_reason` catches unknown project_ids before this
        runs, so the fallback only fires on legitimate edge cases.
        """
        if name in ATLAS_TOOLS:
            return self.by_name.get(name)
        project_id = str(args.get("project_id") or "").strip()
        if project_id:
            pool = self.project_tools.get(project_id)
            if pool and name in pool:
                return pool[name]
        return self.by_name.get(name)

    def _harvest_atlas_paths(self, content: str) -> int:
        """Pull project-prefixed file paths out of atlas tool result JSON
        and stash them on `state.atlas_file_paths` so the report
        validator accepts citations of those files even when the agent
        couldn't `read_file` them.

        Atlas compact node uses keys `file` + `project` (see
        atlas.tools._node_to_compact). Result envelopes are
        `{"nodes": [...]}`, `{"endpoints": [...]}`, `{"tables": [...]}`,
        or `{"links": [...]}` depending on the tool. Returns the number
        of paths added (for the per-call log).
        """
        try:
            data = json.loads(content)
        except Exception:
            return 0
        if not isinstance(data, dict):
            return 0
        added = 0
        for key in ("nodes", "endpoints", "tables", "links"):
            items = data.get(key)
            if not isinstance(items, list):
                continue
            for item in items:
                if not isinstance(item, dict):
                    continue
                fp = str(item.get("file") or item.get("file_path") or "").strip()
                pid = str(item.get("project") or item.get("project_id") or "").strip()
                repo = str(item.get("repo") or item.get("repo_name") or "").strip()
                if not fp:
                    continue
                # Three-segment canonical: <project_id>/<repo>/<file_path>.
                # Matches the prompt contract (prompt_builder.py:57-69 +
                # 111) and `finding.file` shape the LLM emits. If the
                # atlas node is missing `project` or `repo` we fall back
                # to whatever shorter form we can build — the validator's
                # strict-equality check still works for any LLM citation
                # that uses the same shorter form.
                if pid and repo and not fp.startswith(pid + "/"):
                    canonical = f"{pid}/{repo}/{fp}"
                elif pid and not fp.startswith(pid + "/"):
                    canonical = f"{pid}/{fp}"
                else:
                    canonical = fp
                if canonical not in self.state.atlas_file_paths:
                    self.state.atlas_file_paths.add(canonical)
                    added += 1
        return added

    def _harvest_searched_paths(self, content: str) -> int:
        """Pull repo-relative file paths out of a search_codebase / find_files
        / list_directory result and stash them on `state.searched_file_paths`.

        These results are formatted text (e.g. "📄 ACA.API/Foo.cs:30"), not
        JSON, so harvest path-like tokens (a slash + a filename.ext), dropping
        any trailing ":line". The report validator then accepts a finding that
        cites a file whose path tail matches one of these — the model provably
        SAW the file in the result, so the citation is grounded, not a
        hallucination. Fixes the whole-report hard-fail over a grep-surfaced
        (but not full-read) file (2026-06-21 funnel feature)."""
        import re  # noqa: PLC0415
        added = 0
        for tok in re.findall(r"[A-Za-z0-9_.\-/]+/[A-Za-z0-9_.\-]+\.[A-Za-z][A-Za-z0-9]{0,6}", content or "")[:400]:
            p = tok.strip()
            if len(p) < 5 or "://" in p:
                continue
            if p not in self.state.searched_file_paths:
                self.state.searched_file_paths.add(p)
                added += 1
        return added

    # ── policy ──────────────────────────────────────────────────────

    def _blocked_reason(self, name: str, args: dict[str, Any]) -> str:
        if name not in READ_ONLY_TOOLS:
            return f"blocked non-read-only tool: {name}"

        # Atlas tools query the workspace knowledge graph — they're
        # cross-project by design and don't need a project_id.
        if name in ATLAS_TOOLS:
            return ""

        project_id = str(
            args.get("project_id")
            or self._project_from_path_arg(args)
            or ""
        ).strip()

        # Read/search tools must name a connected workspace project so
        # the call routes to the right per-project closure. That is the
        # ONLY requirement — there is no relevance gate. Every connected
        # project is readable from round 1; discovery decides relevance
        # by reading the code, not by guessing before it.
        if name in READ_TOOLS | SEARCH_TOOLS:
            if not project_id:
                return (
                    "blocked: tool call must include project_id (or a "
                    "canonical project-prefixed path)"
                )
            if project_id not in self.state.project_ids:
                return f"blocked: unknown project_id {project_id}"

        return ""

    def _track_success(self, name: str, args: dict[str, Any]) -> None:
        project_id = str(
            args.get("project_id")
            or self._project_from_path_arg(args)
            or ""
        ).strip()
        if name == "read_full_file":
            path = self._canonical_path(args)
            if path:
                self.state.read_files.add(path)
        elif name in {"read_file", "read_file_preview"}:
            path = self._canonical_path(args)
            if path:
                self.state.previewed_files.add(path)
        # Note: `_canonical_path` is now an instance method (was static).
        # The instance form lets it consult `self.project_default_repos`
        # to reconstruct the canonical three-segment path when the LLM
        # omits `repo` from its read_file args — see the docstring on
        # `_canonical_path` for the full path-shape contract.
        elif name in SEARCH_TOOLS:
            if project_id:
                self.state.searched_projects.add(project_id)
            query = str(
                args.get("query") or args.get("pattern")
                or args.get("name") or ""
            ).strip()
            if query:
                self.state.searched_terms.append(query)

    # ── helpers ─────────────────────────────────────────────────────

    @staticmethod
    def _parse_args(raw: str) -> dict[str, Any]:
        try:
            data = json.loads(raw or "{}")
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    @staticmethod
    def _to_tool_message(result: ToolExecutionResult) -> dict[str, str]:
        return {
            "tool_call_id": result.tool_call_id,
            "role": "tool",
            "name": result.name,
            "content": result.content,
        }

    @staticmethod
    def _project_from_path_arg(args: dict[str, Any]) -> str:
        path = str(args.get("file_path") or args.get("path") or "").strip()
        return path.split("/", 1)[0] if "/" in path else ""

    def _canonical_path(self, args: dict[str, Any]) -> str:
        """Build the `<project_id>/<repo>/<file_path>` canonical key the
        validator checks against.

        The path shape contract is documented in three places that ALL
        agree on three segments:
          1. The discovery prompt — prompt_builder.py:57-69, 111 — tells
             the LLM to cite paths as `<project_id>/<repo>/<path>`.
          2. The validator docstring — report_validator.py:322-329 —
             documents canonical as `<project_id>/<repo>/<path>`.
          3. The `finding.file` schema in the report — same shape.

        Before 2026-05-05 this canonicaliser stored only two segments
        (`<project_id>/<file_path>`), which made every multi-repo-aware
        citation miss the strict-equality check at
        report_validator.py:173 and hard-fail discovery with
        "finding cites unread file" — even when the file had been
        successfully read.

        Resolution rules (in order):
          a. If the LLM passed `repo` in args, use it.
          b. Otherwise consult `self.project_default_repos[project_id]`.
             The read_file tool itself default-resolves single-repo
             projects (local_tools._read_file_impl uses `default_repo`);
             we mirror that resolution here so the stored path matches
             what the LLM cites.
          c. If neither is available — multi-repo project where the LLM
             omitted `repo` — the read would have failed at the tool
             layer ("Multiple repos in project. Specify repo: ..."), so
             this code path runs in `_track_success` only when the read
             actually succeeded. Fall back to the two-segment form so
             any LLM citation that ALSO omits repo still validates.

        If the path already starts with the project_id (rare, model-
        composed full path), pass it through unchanged.
        """
        path = str(args.get("file_path") or args.get("path") or "").strip()
        project_id = str(args.get("project_id") or "").strip()
        if not path:
            return ""
        if project_id and path.startswith(project_id + "/"):
            return path
        if not project_id:
            return path
        repo = str(args.get("repo") or "").strip()
        if not repo:
            repo = self.project_default_repos.get(project_id, "")
        if repo:
            return f"{project_id}/{repo}/{path}"
        return f"{project_id}/{path}"
