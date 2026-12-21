"""DeepAnalysisAgent — engineering-grade read-only analyzer.

A CLONE of v2/agents/discovery/agent.py's DiscoveryAgent, MODIFIED for
deep technical analysis. The discovery agent is NOT touched — it still
powers spec generation. This subclasses DiscoveryAgent to INHERIT the
stable, battle-tested helpers (_build_tools, _to_openai_tools,
_tenant_workspace_ids, _spawn_eager_clones) unchanged, and overrides only:
  * __init__  — adds caller_role
  * run       — same safety wrapper, returns a DeepAnalysisReport
  * _run_inner — copy of discovery's loop with THREE seams swapped:
      (1) DEEP_ANALYSIS_SYSTEM_PROMPT + this module's build_user_prompt,
      (2) its OWN budget constants (deeper; never touches discovery's),
      (3) wraps the validated DiscoveryReport core into a
          DeepAnalysisReport, lifting the `technical` block from the
          emitted JSON.
Everything else (fallback chain, confidence/budget machine, deadline
forcing, tool gateway, reused parser+validator) is preserved verbatim so
behaviour matches the proven path.
"""
from __future__ import annotations

import os
from typing import Any, Optional

from observability.log_privacy import text_meta
from observability.logging import get_logger
from v2.agents.discovery.agent import (
    DiscoveryAgent,
    _parse_confidence_json,
)
from v2.agents.discovery.models import DiscoveryReport
from v2.agents.discovery.report_parser import parse_discovery_report
from v2.agents.discovery.report_validator import validate_report
from v2.agents.discovery.tool_gateway import DiscoveryToolGateway

from .models import DeepAnalysisReport, technical_from_json
from .prompt_builder import DEEP_ANALYSIS_SYSTEM_PROMPT, build_user_prompt

_log = get_logger("squadcode.deep_analysis")

# Own budget knobs — DEEPER than discovery, and independent (never read or
# mutate discovery's SQ_DISCOVERY_* vars).
MAX_ROUNDS = 150


def _max_rounds() -> int:
    """Live per-stage round cap (ops-tunable via v2/stage_rounds); falls
    back to the module default when no ops flag is set. Call-time read."""
    try:
        from v2 import stage_rounds
        v = stage_rounds.get("deep_analysis")
        return v if v is not None else MAX_ROUNDS
    except Exception:
        return MAX_ROUNDS


INITIAL_BUDGET = int(os.getenv("SQ_DEEP_ANALYSIS_TOOL_BUDGET", "40"))
BUDGET_INCREMENT = int(os.getenv("SQ_DEEP_ANALYSIS_BUDGET_INCREMENT", "8"))
CONFIDENCE_THRESHOLD = 80
MAX_BUDGET_EXTENSIONS = 20
DEADLINE_SECONDS = float(os.getenv("SQ_DEEP_ANALYSIS_DEADLINE_SECONDS", "300"))


class DeepAnalysisAgent(DiscoveryAgent):
    def __init__(
        self,
        *,
        message: str,
        projects: list[dict[str, Any]],
        language: str = "en",
        caller_role: str = "",
        send_heartbeat=None,
        tool_budget: Optional[int] = None,
        github_token: str = "",
        caller: str = "",
    ) -> None:
        # Reuse DiscoveryAgent.__init__ for project parsing / state /
        # heartbeat, but seed OUR deeper default budget.
        if tool_budget is None:
            tool_budget = INITIAL_BUDGET
        super().__init__(
            message=message, projects=projects, language=language,
            send_heartbeat=send_heartbeat, tool_budget=tool_budget,
            github_token=github_token, caller=caller,
        )
        self.caller_role = (caller_role or "").strip()

    async def run(self) -> DeepAnalysisReport:
        from cost import context as _cost_ctx_da
        _tid, _wid = self._tenant_workspace_ids()
        with _cost_ctx_da.scope(stage="deep_analysis", tenant_id=_tid or None):
            self.heartbeat.start()
            try:
                return await self._run_inner_deep()
            except Exception as exc:  # noqa: BLE001
                _log.exception("deep_analysis.crashed", error=str(exc)[:200])
                return DeepAnalysisReport(
                    core=DiscoveryReport(error=f"deep analysis failed safely: {exc}"),
                )
            finally:
                await self.heartbeat.stop()

    async def _run_inner_deep(self) -> DeepAnalysisReport:
        """Copy of DiscoveryAgent._run_inner with the deep prompt, deep
        budget constants, and DeepAnalysisReport wrapping. Kept faithful
        to the proven loop; only the marked seams differ."""
        import time as _t

        import litellm

        from agent.tools.local_tools import build_local_tools
        from claude_runner import _get_litellm_model
        litellm.suppress_debug_info = True

        tools = self._build_tools(build_local_tools)
        project_default_repos: dict[str, str] = {}
        for p in self.projects:
            aliases = list(p.repos.keys()) if isinstance(p.repos, dict) else []
            if len(aliases) == 1:
                project_default_repos[p.id] = aliases[0]
        gateway = DiscoveryToolGateway(
            tools=tools,
            state=self.state,
            project_default_repos=project_default_repos,
            project_tools=getattr(self, "_project_tools", {}),
        )
        litellm_tools = self._to_openai_tools(list(gateway.by_name.values()))

        model, _provider = _get_litellm_model("analysis")
        _log.info(
            "deep_analysis.start", model=model, provider=_provider,
            projects=[p.id[:24] for p in self.projects],
            tool_count=len(gateway.by_name),
            initial_budget=self.state.tool_budget,
            role=self.caller_role, **text_meta(self.message, "message"),
        )

        try:
            from v2.agents.discovery.retrieval import workspace_term_evidence
            _seed_tid, _seed_wid = self._tenant_workspace_ids()
            _index_evidence = workspace_term_evidence(
                tenant_id=_seed_tid, workspace_id=_seed_wid,
                message=self.message, projects=self.projects,
            )
        except Exception:
            _index_evidence = ""

        # ── SEAM 1: deep prompt + role context ──
        messages: list[dict[str, Any]] = [
            {"role": "system", "content": DEEP_ANALYSIS_SYSTEM_PROMPT},
            {"role": "user", "content": build_user_prompt(
                message=self.message, projects=self.projects,
                language=self.language, caller=self.caller,
                caller_role=self.caller_role, index_evidence=_index_evidence,
            )},
        ]

        empty_responses = 0
        last_final_text = ""
        awaiting_confidence_check = False
        deadline_forced = False
        extensions_granted = 0
        force_emit_next = False

        self._spawn_eager_clones(project_default_repos)

        loop_start = _t.monotonic()
        _mr = _max_rounds()
        for round_idx in range(_mr):
            elapsed = _t.monotonic() - loop_start
            if elapsed > DEADLINE_SECONDS and not deadline_forced:
                deadline_forced = True
                force_emit_next = True
                _log.warning("deep_analysis.deadline_forced", round=round_idx,
                             elapsed_s=round(elapsed, 1))
                messages.append({
                    "role": "user",
                    "content": (
                        f"Wall-clock deadline reached ({int(elapsed)}s, cap "
                        f"{int(DEADLINE_SECONDS)}s). Output the report JSON now "
                        "from current evidence; put gaps in `questions`. Start "
                        "with `{` and end with `}`."
                    ),
                })
            self.heartbeat.set(
                "أحلّل بعمق" if self.language.startswith("ar")
                else "analyzing deeply"
            )
            t0 = _t.monotonic()

            from claude_runner import _get_litellm_fallback
            _attempt_model = model
            _attempt_provider = _provider
            _retryable = (
                "serviceunavailable", "service unavailable", "503",
                "unable to process your request", "bedrockexception",
                "throttlingexception", "modelerrorexception",
                "internalservererror", "internal server error",
                "502", "504", "gateway timeout", "connection reset",
                "connection refused", "name or service not known",
                # Provider rate-limit / overload (429). Transient — back off
                # to the fallback chain instead of failing the whole run.
                # (2026-06-15: Kimi "engine_overloaded" 429 at round 12 was
                # mis-handled as permanent → "Couldn't complete the analysis".)
                "ratelimiterror", "rate limit", "rate_limit", "429",
                "overloaded", "engine_overloaded", "too many requests",
            )
            resp = None
            _forced_round, force_emit_next = force_emit_next, False   # consumed this round
            for _attempt_idx in range(4):
                try:
                    from claude_runner import _glm_kwargs
                    from claude_runner import _safe_temperature as _safe_t
                    from claude_runner import model_out_limit as _mol
                    from cost.explicit_charge import (
                        charge_completion,
                        mark_skip_hook_charge,
                    )
                    from v2.agents.tool_choice_policy import round_tool_choice
                    _tc = round_tool_choice(_attempt_model, _forced_round)  # never "none"
                    _kw = {
                        "model": _attempt_model,
                        "messages": messages,
                        "tools": litellm_tools,
                        "tool_choice": _tc,
                        "temperature": _safe_t(_attempt_model, 0.0),
                        "max_tokens": _mol(_attempt_model),
                    }
                    # Inject api_base + api_key for direct providers
                    # (deepseek/moonshot/zhipu). Without this, litellm sees a
                    # bare `openai/<model>` and defaults to platform.openai.com
                    # with OPENAI_API_KEY → AuthenticationError (non-retryable)
                    # → ok=False → "Couldn't complete the analysis". Same seam
                    # the execution path uses (claude_runner.py:816).
                    _kw.update(_glm_kwargs(_attempt_model, _attempt_provider, "analysis"))
                    mark_skip_hook_charge(_kw)
                    _td0 = _t.perf_counter()
                    resp = await litellm.acompletion(**_kw)
                    charge_completion(
                        kwargs=_kw, resp=resp,
                        latency_ms=int((_t.perf_counter() - _td0) * 1000),
                    )
                    break
                except Exception as exc:  # noqa: BLE001
                    _err = str(exc)
                    if not any(f in _err.lower() for f in _retryable):
                        _log.exception("deep_analysis.llm_failed_permanent",
                                       round=round_idx, model=_attempt_model,
                                       error=_err[:200])
                        return DeepAnalysisReport(
                            core=DiscoveryReport(error=f"LLM call failed: {_err[:160]}"),
                        )
                    _next_model, _next_provider = _get_litellm_fallback(
                        _attempt_model, "analysis")
                    if not _next_model:
                        _log.error("deep_analysis.fallback_chain_exhausted",
                                   round=round_idx, error=_err[:200])
                        return DeepAnalysisReport(core=DiscoveryReport(
                            error=f"All analysis-chain models returned transient errors. Last: {_err[:140]}",
                        ))
                    _log.warning("deep_analysis.llm_fallback", round=round_idx,
                                 from_model=_attempt_model, to_model=_next_model,
                                 error=_err[:160])
                    _attempt_model = _next_model
                    _attempt_provider = _next_provider
            else:
                return DeepAnalysisReport(core=DiscoveryReport(
                    error="deep analysis: max fallback attempts exhausted"))

            if resp is None:
                return DeepAnalysisReport(core=DiscoveryReport(
                    error="deep analysis: no response after fallback walk"))

            choice = resp.choices[0]
            msg = choice.message
            messages.append(msg.model_dump())
            tool_calls = getattr(msg, "tool_calls", None) or []
            content_text = (msg.content or "").strip()
            _log.info("deep_analysis.round", round=round_idx,
                      llm_ms=int((_t.monotonic() - t0) * 1000),
                      tool_call_count=len(tool_calls),
                      budget_used=self.state.tool_calls_made,
                      budget_total=self.state.tool_budget)

            # ── confidence-check response handler (verbatim logic) ──
            if awaiting_confidence_check and not tool_calls and content_text:
                conf = _parse_confidence_json(content_text)
                if conf is not None:
                    awaiting_confidence_check = False
                    try:
                        confidence = int(conf.get("confidence") or 0)
                    except Exception:
                        confidence = 0
                    can_emit = bool(conf.get("can_emit_report"))
                    raw_missing = conf.get("missing") or []
                    missing_list = ([str(x)[:120] for x in raw_missing][:5]
                                    if isinstance(raw_missing, list) else [])
                    if confidence >= CONFIDENCE_THRESHOLD or can_emit:
                        force_emit_next = True
                        messages.append({"role": "user", "content": (
                            "Confidence threshold met. Output the report JSON "
                            "now. Start with `{` and end with `}`. No more tools.")})
                        continue
                    if extensions_granted < MAX_BUDGET_EXTENSIONS and not deadline_forced:
                        extensions_granted += 1
                        self.state.tool_budget += BUDGET_INCREMENT
                        focus = "; ".join(missing_list) or "remaining gaps"
                        messages.append({"role": "user", "content": (
                            f"Granted +{BUDGET_INCREMENT} tool calls (extension "
                            f"{extensions_granted}/{MAX_BUDGET_EXTENSIONS}, total "
                            f"{self.state.tool_budget}). Spend on: {focus}. Emit "
                            f"the report the moment confidence reaches "
                            f"{CONFIDENCE_THRESHOLD}.")})
                        continue
                    force_emit_next = True
                    messages.append({"role": "user", "content": (
                        "Extension cap reached. Output the report JSON now from "
                        "current evidence. Start with `{`.")})
                    continue
                awaiting_confidence_check = False
            elif awaiting_confidence_check and tool_calls:
                if extensions_granted < MAX_BUDGET_EXTENSIONS and not deadline_forced:
                    extensions_granted += 1
                    self.state.tool_budget += BUDGET_INCREMENT
                awaiting_confidence_check = False

            # ── report emission (no tool calls) ──
            if not tool_calls:
                final_text = content_text or last_final_text
                if not final_text:
                    empty_responses += 1
                    if empty_responses >= 2:
                        return DeepAnalysisReport(core=DiscoveryReport(
                            error="model returned empty content twice"))
                    messages.append({"role": "user", "content": (
                        "Your previous response was empty. Output the report "
                        "JSON now from what you gathered. No more tools. Start "
                        "with `{` and end with `}`.")})
                    continue
                # ── SEAM 3: parse core via reused parser+validator, then
                #    wrap with the lifted `technical` block ──
                core = parse_discovery_report(final_text)
                self.state.affected_project_ids = core.affected_project_ids
                validation = validate_report(core, self.state)
                technical = self._lift_technical(final_text)
                _log.info("deep_analysis.report", round=round_idx,
                          parsed_ok=bool(validation.report.ok),
                          parse_error=(validation.report.error or "")[:200])
                return DeepAnalysisReport(core=validation.report, technical=technical)

            tool_messages = await gateway.run_batch(tool_calls)
            messages.extend(tool_messages)
            if last_final_text == "" and content_text:
                last_final_text = content_text
            if _forced_round:
                from v2.agents.tool_choice_policy import reforce
                if reforce(messages, "deep_analysis", round_idx, len(tool_calls)):
                    force_emit_next = True
                    continue

            # ── budget-exhausted → confidence check (verbatim logic) ──
            if self.state.remaining_tool_calls <= 0 and not awaiting_confidence_check:
                if extensions_granted >= MAX_BUDGET_EXTENSIONS:
                    messages.append({"role": "user", "content": (
                        "Hard cap reached. Output the report JSON now from "
                        "current evidence. Start with `{`. No more tools.")})
                else:
                    awaiting_confidence_check = True
                    messages.append({"role": "user", "content": (
                        f"Tool budget reached ({self.state.tool_calls_made}/"
                        f"{self.state.tool_budget}). Reply ONE line of JSON: "
                        '{"confidence": <0-100>, "missing": [<3-5 strings>], '
                        '"can_emit_report": <true|false>}. '
                        f"If confidence >= {CONFIDENCE_THRESHOLD} or can_emit, "
                        f"you'll emit the report next; else +{BUDGET_INCREMENT} "
                        "tool calls on the missing facts.")})

        _log.warning("deep_analysis.max_rounds_exit", max_rounds=_mr,
                     tool_calls_made=self.state.tool_calls_made)
        return DeepAnalysisReport(core=DiscoveryReport(
            error="deep analysis exceeded max rounds"))

    @staticmethod
    def _lift_technical(final_text: str):
        """Pull the top-level `technical` object out of the emitted JSON
        (the reused discovery parser ignores it). Tolerant: any failure →
        empty TechnicalDetail."""
        try:
            import json as _json
            s = (final_text or "").strip()
            if s.startswith("```"):
                # strip a ```json fence if present
                parts = s.split("```")
                s = parts[1] if len(parts) >= 2 else s
                if s.lower().startswith("json"):
                    s = s[4:]
                s = s.strip()
            obj = _json.loads(s)
            return technical_from_json((obj or {}).get("technical"))
        except Exception:
            return technical_from_json(None)
