"""QAAgent — read-only Q&A engine behind /ask.

A CLONE of v2/agents/deep_analysis/agent.py, MODIFIED to answer a member's
QUESTION (with a guardrail), not to produce an engineering report. The
discovery agent AND the deep-analysis agent are NOT touched.

QAAgent subclasses DeepAnalysisAgent (→ DiscoveryAgent) to INHERIT every
proven helper (_build_tools, _to_openai_tools, _tenant_workspace_ids,
_spawn_eager_clones, _lift_technical) unchanged, and overrides only:
  * run        — same safety wrapper, returns a QAReport
  * _run_inner_qa — copy of the deep loop with THREE seams swapped:
      (1) QA_SYSTEM_PROMPT + this module's build_qa_user_prompt,
      (2) its OWN budget constants (lighter — Q&A is usually shallower
          than a full deep analysis; never touches discovery/deep vars),
      (3) wraps the validated DiscoveryReport core into a QAReport,
          lifting BOTH the `technical` block (reused) AND the `qa` block.
Fallback chain, confidence/budget machine, deadline forcing, tool gateway,
reused parser+validator are preserved verbatim.
"""
from __future__ import annotations

import os
from typing import Any, Optional

from observability.log_privacy import text_meta
from observability.logging import get_logger
from v2.agents.deep_analysis.agent import DeepAnalysisAgent
from v2.agents.discovery.agent import _parse_confidence_json
from v2.agents.discovery.models import DiscoveryReport
from v2.agents.discovery.report_parser import parse_discovery_report
from v2.agents.discovery.report_validator import validate_report
from v2.agents.discovery.tool_gateway import DiscoveryToolGateway
from v2.agents.tool_choice_policy import reforce as _reforce

from .models import QAReport, qa_from_json
from .prompt_builder import QA_SYSTEM_PROMPT, build_qa_user_prompt

_log = get_logger("squadcode.qa")

# Own budget knobs — independent of discovery + deep_analysis. A "how does
# X work" answer is usually shallower than a full deep analysis, so the
# defaults are lighter; still env-tunable.
MAX_ROUNDS = 120


def _max_rounds() -> int:
    """Live per-stage round cap (ops-tunable via v2/stage_rounds, stage
    'ask'); falls back to the module default when no ops flag is set."""
    try:
        from v2 import stage_rounds
        v = stage_rounds.get("ask")
        return v if v is not None else MAX_ROUNDS
    except Exception:
        return MAX_ROUNDS


INITIAL_BUDGET = int(os.getenv("SQ_ASK_TOOL_BUDGET", "30"))
BUDGET_INCREMENT = int(os.getenv("SQ_ASK_BUDGET_INCREMENT", "6"))
CONFIDENCE_THRESHOLD = 75
MAX_BUDGET_EXTENSIONS = 12
DEADLINE_SECONDS = float(os.getenv("SQ_ASK_DEADLINE_SECONDS", "240"))


def _ask_stage() -> str:
    """Stage key /ask resolves its model from.

    Prefers a dedicated 'ask' stage in stage_model_config (lets /ask be
    tuned independently of /analyze — recommended primary: deepseek-v4-pro),
    but falls back to 'analysis' when the 'ask' stage has NO rows yet. This
    makes deploy order-independent: if the code ships before the DB rows are
    seeded, /ask keeps riding the proven analysis chain instead of silently
    dropping to the emergency Sonnet last-resort (an unseeded stage resolves
    to []→Sonnet in claude_runner._get_litellm_model). Once 'ask' rows exist,
    they take over with zero code change. Override the stage name with
    SQ_ASK_STAGE for testing.
    """
    stage = os.getenv("SQ_ASK_STAGE", "ask").strip() or "ask"
    try:
        from v2.stage_models import get_stage_models as _gsm
        if _gsm(stage):
            return stage
    except Exception:
        pass
    return "analysis"


class QAAgent(DeepAnalysisAgent):
    def __init__(
        self,
        *,
        message: str,
        projects: list[dict[str, Any]],
        language: str = "en",
        send_heartbeat=None,
        tool_budget: Optional[int] = None,
        github_token: str = "",
        caller: str = "",
    ) -> None:
        if tool_budget is None:
            tool_budget = INITIAL_BUDGET
        # DeepAnalysisAgent.__init__ takes caller_role; Q&A has no role
        # variance (the answer adapts to the question, not the asker), so
        # pass empty.
        super().__init__(
            message=message, projects=projects, language=language,
            caller_role="", send_heartbeat=send_heartbeat,
            tool_budget=tool_budget, github_token=github_token, caller=caller,
        )

    async def run(self) -> QAReport:
        from cost import context as _cost_ctx_qa
        _tid, _wid = self._tenant_workspace_ids()
        with _cost_ctx_qa.scope(stage="ask", tenant_id=_tid or None):
            self.heartbeat.start()
            try:
                return await self._run_inner_qa()
            except Exception as exc:  # noqa: BLE001
                _log.exception("qa.crashed", error=str(exc)[:200])
                return QAReport(
                    core=DiscoveryReport(error=f"ask failed safely: {exc}"),
                )
            finally:
                await self.heartbeat.stop()

    async def _run_inner_qa(self) -> QAReport:
        """Copy of DeepAnalysisAgent._run_inner_deep with the QA prompt, QA
        budget constants, and QAReport wrapping. Faithful to the proven
        loop; only the marked seams differ."""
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

        _stage = _ask_stage()
        model, _provider = _get_litellm_model(_stage)
        _log.info(
            "qa.start", model=model, provider=_provider, stage=_stage,
            projects=[p.id[:24] for p in self.projects],
            tool_count=len(gateway.by_name),
            initial_budget=self.state.tool_budget,
            **text_meta(self.message, "message"),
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

        # ── SEAM 1: QA prompt ──
        messages: list[dict[str, Any]] = [
            {"role": "system", "content": QA_SYSTEM_PROMPT},
            {"role": "user", "content": build_qa_user_prompt(
                message=self.message, projects=self.projects,
                language=self.language, caller=self.caller,
                index_evidence=_index_evidence,
            )},
        ]

        empty_responses = 0
        last_final_text = ""
        awaiting_confidence_check = False
        deadline_forced = False
        extensions_granted = 0
        force_emit_next = False
        qa_block_repairs = 0

        self._spawn_eager_clones(project_default_repos)

        loop_start = _t.monotonic()
        _mr = _max_rounds()
        for round_idx in range(_mr):
            elapsed = _t.monotonic() - loop_start
            if elapsed > DEADLINE_SECONDS and not deadline_forced:
                deadline_forced = True
                force_emit_next = True
                _log.warning("qa.deadline_forced", round=round_idx,
                             elapsed_s=round(elapsed, 1))
                messages.append({
                    "role": "user",
                    "content": (
                        f"Wall-clock deadline reached ({int(elapsed)}s, cap "
                        f"{int(DEADLINE_SECONDS)}s). Output the answer JSON now "
                        "from current evidence. Start with `{` and end `}`."
                    ),
                })
            self.heartbeat.set(
                "أبحث في الكود لأجيبك" if self.language.startswith("ar")
                else "looking into your question"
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
                    # api_base + api_key for direct providers (deepseek/moonshot/zhipu) — else
                    # litellm defaults to platform.openai.com (claude_runner.py:816 seam).
                    _kw.update(_glm_kwargs(_attempt_model, _attempt_provider, _stage))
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
                        _log.exception("qa.llm_failed_permanent",
                                       round=round_idx, model=_attempt_model,
                                       error=_err[:200])
                        return QAReport(
                            core=DiscoveryReport(error=f"LLM call failed: {_err[:160]}"),
                        )
                    _next_model, _next_provider = _get_litellm_fallback(
                        _attempt_model, _stage)
                    if not _next_model:
                        _log.error("qa.fallback_chain_exhausted",
                                   round=round_idx, error=_err[:200])
                        return QAReport(core=DiscoveryReport(
                            error=f"All {_stage}-chain models returned transient errors. Last: {_err[:140]}",
                        ))
                    _log.warning("qa.llm_fallback", round=round_idx,
                                 from_model=_attempt_model, to_model=_next_model,
                                 error=_err[:160])
                    _attempt_model = _next_model
                    _attempt_provider = _next_provider
            else:
                return QAReport(core=DiscoveryReport(
                    error="ask: max fallback attempts exhausted"))

            if resp is None:
                return QAReport(core=DiscoveryReport(
                    error="ask: no response after fallback walk"))

            choice = resp.choices[0]
            msg = choice.message
            messages.append(msg.model_dump())
            tool_calls = getattr(msg, "tool_calls", None) or []
            content_text = (msg.content or "").strip()
            _log.info("qa.round", round=round_idx,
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
                            "Confidence threshold met. Output the answer JSON "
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
                            f"the answer the moment confidence reaches "
                            f"{CONFIDENCE_THRESHOLD}.")})
                        continue
                    force_emit_next = True
                    messages.append({"role": "user", "content": (
                        "Extension cap reached. Output the answer JSON now from "
                        "current evidence. Start with `{`.")})
                    continue
                awaiting_confidence_check = False
            elif awaiting_confidence_check and tool_calls:
                if extensions_granted < MAX_BUDGET_EXTENSIONS and not deadline_forced:
                    extensions_granted += 1
                    self.state.tool_budget += BUDGET_INCREMENT
                awaiting_confidence_check = False

            # ── answer emission (no tool calls) ──
            if not tool_calls:
                final_text = content_text or last_final_text
                if not final_text:
                    empty_responses += 1
                    if empty_responses >= 2:
                        return QAReport(core=DiscoveryReport(
                            error="model returned empty content twice"))
                    messages.append({"role": "user", "content": (
                        "Your previous response was empty. Output the answer "
                        "JSON now from what you gathered. No more tools. Start "
                        "with `{` and end with `}`.")})
                    continue
                # ── SEAM 3: parse core via reused parser+validator, then
                #    wrap with the lifted `technical` + `qa` blocks ──
                core = parse_discovery_report(final_text)
                self.state.affected_project_ids = core.affected_project_ids
                validation = validate_report(core, self.state)
                # ── QA-ONLY softening: see _soften_unread_file_errors ──
                self._soften_unread_file_errors(core, validation)
                technical = self._lift_technical(final_text)   # inherited
                qa = self._lift_qa(final_text)
                if (not qa.answerable
                        and qa.refusal_reason == "missing_qa_block"
                        and qa_block_repairs < 1):
                    # The model DID the work and wrote an answer — it just
                    # skipped the required `qa` JSON block, and fail-closed
                    # parsing turns that into a customer-facing "No Comment"
                    # (live incident 2026-07-19: legit enum question, 7 tool
                    # rounds, refused on format). Founder rule 2026-07-05:
                    # internal failure → internal re-do. One bounded repair
                    # round; a second miss falls through and renders as an
                    # engine failure (renderer), never a refusal.
                    qa_block_repairs += 1
                    _log.warning("qa.block_repair", round=round_idx)
                    messages.append({"role": "user", "content": (
                        "Your reply was missing the required `qa` JSON "
                        "block — without it the system renders a refusal, "
                        "but you did not refuse. Re-emit your FULL answer "
                        "now as the required JSON (start with `{`, end with "
                        '`}`), including "qa": {"answerable": true, '
                        '"answer": "<your complete answer>", '
                        '"refusal_reason": ""}. If you genuinely refuse, '
                        'set "answerable": false with a "refusal_reason". '
                        "No tools.")})
                    continue
                _log.info("qa.report", round=round_idx,
                          parsed_ok=bool(validation.report.ok),
                          answerable=qa.answerable,
                          refusal=qa.refusal_reason[:40],
                          parse_error=(validation.report.error or "")[:200])
                return QAReport(core=validation.report, technical=technical, qa=qa)

            tool_messages = await gateway.run_batch(tool_calls)
            messages.extend(tool_messages)
            if last_final_text == "" and content_text:
                last_final_text = content_text
            if _forced_round and _reforce(messages, "qa", round_idx, len(tool_calls)):
                force_emit_next = True
                continue

            # ── budget-exhausted → confidence check (verbatim logic) ──
            if self.state.remaining_tool_calls <= 0 and not awaiting_confidence_check:
                if extensions_granted >= MAX_BUDGET_EXTENSIONS:
                    messages.append({"role": "user", "content": (
                        "Hard cap reached. Output the answer JSON now from "
                        "current evidence. Start with `{`. No more tools.")})
                else:
                    awaiting_confidence_check = True
                    messages.append({"role": "user", "content": (
                        f"Tool budget reached ({self.state.tool_calls_made}/"
                        f"{self.state.tool_budget}). Reply ONE line of JSON: "
                        '{"confidence": <0-100>, "missing": [<3-5 strings>], '
                        '"can_emit_report": <true|false>}. '
                        f"If confidence >= {CONFIDENCE_THRESHOLD} or can_emit, "
                        f"you'll emit the answer next; else +{BUDGET_INCREMENT} "
                        "tool calls on the missing facts.")})

        _log.warning("qa.max_rounds_exit", max_rounds=_mr,
                     tool_calls_made=self.state.tool_calls_made)
        return QAReport(core=DiscoveryReport(
            error="ask exceeded max rounds"))

    # Prefix of the shared discovery validator's unread-file hard error
    # (report_validator._validate_findings). Kept as a constant so the
    # softener and its test pin the exact same string the validator emits.
    _UNREAD_FILE_ERR = "finding cites unread file:"

    @classmethod
    def _soften_unread_file_errors(cls, core, validation) -> None:
        """QA-ONLY: demote the validator's "cites unread file" HARD error to
        a warning, in place, on `core` + `validation` (2026-06-16).

        /ask's deliverable is the prose `answer`, NOT a grounded file-change
        plan. The shared discovery validator hard-fails any finding citing a
        file the model didn't read / preview / atlas-index — correct for
        discovery (a plan must be grounded), but fatal-by-design for a broad
        Q&A: with N projects in scope and a finite tool budget the model can
        legitimately reference a repo it ran out of budget to open. Live
        failure 2026-06-16: a 6-project SEO question spent 30/30 tool calls,
        cited 2 unread repos, validator set parsed_ok=false → renderer showed
        "try again".

        Fix: strip the offending findings (so the sanitized prose can't lean
        on unverified files) and demote ONLY those errors. Any OTHER hard
        error still fails the report. DiscoveryReport.ok is derived
        (`not error and bool(summary)`), so we rebuild report.error from the
        hard errors that REMAIN: none → cleared (ok flips True); some → re-
        summarized so the genuine failure still surfaces. Discovery +
        deep_analysis never call this — they keep the strict gate.
        """
        unread = [e for e in validation.hard_errors
                  if e.startswith(cls._UNREAD_FILE_ERR)]
        if not unread:
            return
        bad_paths = {e[len(cls._UNREAD_FILE_ERR):].strip() for e in unread}
        core.findings = [
            f for f in core.findings if (f.file or "") not in bad_paths
        ]
        validation.hard_errors = [
            e for e in validation.hard_errors
            if not e.startswith(cls._UNREAD_FILE_ERR)
        ]
        validation.warnings.extend(unread)
        core.error = (
            "; ".join(validation.hard_errors[:5])
            if validation.hard_errors else ""
        )

    @staticmethod
    def _lift_qa(final_text: str):
        """Pull the top-level `qa` object out of the emitted JSON. Tolerant
        + fails CLOSED (missing/garbage → answerable=False), per
        qa_from_json. Strips a ```json fence if present."""
        try:
            import json as _json
            s = (final_text or "").strip()
            if s.startswith("```"):
                parts = s.split("```")
                s = parts[1] if len(parts) >= 2 else s
                if s.lower().startswith("json"):
                    s = s[4:]
                s = s.strip()
            obj = _json.loads(s)
            return qa_from_json((obj or {}).get("qa"))
        except Exception:
            return qa_from_json(None)
