"""DiscoveryAgent — read-only multi-project explorer + planner.

The agent runs a LiteLLM tool-call loop against Bedrock. The tool
gateway is the bouncer (workspace/project boundaries enforced).
The report validator is the runtime law (citations must be backed
by actual reads).

Key seams (search for "TODO seam:" if you need to swap providers):
    * model selection — claude_runner._get_litellm_model("analysis")
    * read-only tool surface — agent.tools.local_tools.build_local_tools
    * structured logger — observability.logging.get_logger
"""
from __future__ import annotations

import json
import os
import re
from collections.abc import Awaitable, Callable
from typing import Any, Optional

from observability.log_privacy import text_meta
from observability.logging import get_logger

from .heartbeat import Heartbeat
from .models import DiscoveryReport, DiscoverySessionState, WorkspaceProject
from .prompt_builder import DISCOVERY_SYSTEM_PROMPT, build_user_prompt
from .report_parser import parse_discovery_report
from .report_validator import validate_report
from .tool_call_ids import ensure_tool_call_ids
from .tool_gateway import DiscoveryToolGateway

_log = get_logger("squadcode.discovery")


MAX_ROUNDS = 100


def _max_rounds() -> int:
    """Live per-stage round cap (ops-tunable via v2/stage_rounds); falls
    back to the module default so behaviour is identical when no ops flag
    is set. Read at call time, not import time."""
    try:
        from v2 import stage_rounds
        v = stage_rounds.get("discovery")
        return v if v is not None else MAX_ROUNDS
    except Exception:
        return MAX_ROUNDS


# Initial tool budget — keep small so cheap tasks finish cheap.
# When exhausted we ask the model for its confidence; if it's below
# CONFIDENCE_THRESHOLD we extend by BUDGET_INCREMENT and let it keep
# digging. Hard cap via MAX_BUDGET_EXTENSIONS prevents runaway.
INITIAL_BUDGET = int(os.getenv("SQ_DISCOVERY_TOOL_BUDGET", "20"))
BUDGET_INCREMENT = int(os.getenv("SQ_DISCOVERY_BUDGET_INCREMENT", "5"))
CONFIDENCE_THRESHOLD = int(os.getenv("SQ_DISCOVERY_CONFIDENCE_THRESHOLD", "72"))
MAX_BUDGET_EXTENSIONS = 16
# Wall-clock safety net (independent of round/budget counters).
# Bounds user-visible latency regardless of where the loop is
# spending time — LLM stalls, tool retry storms, confidence-check
# ping-pong, etc. When breached we stop granting NEW work and force
# emission from current evidence on the next iteration. The previous
# session that triggered this safeguard (aff62111-40c, 2026-05-05)
# burned ~5 minutes of magnifying-glass heartbeats before failing;
# with 180s + the per-project dispatch fix in dae2755, the upper
# bound on a stuck discovery is ~3 minutes of LLM activity instead
# of ~5 minutes of retry loop. Override via env when investigating.
DEADLINE_SECONDS = float(os.getenv("SQ_DISCOVERY_DEADLINE_SECONDS", "180"))


_CONFIDENCE_RE = re.compile(r"\{[^{}]*?\"confidence\"[^{}]*\}", re.DOTALL)


def _force_emit_tool_choice(model: str) -> str:
    """tool_choice for the force-emit round (the round AFTER "output the
    report now" is injected), per provider.

    `"none"` is the strong guarantee (a tool call becomes impossible) and is
    what we send on OpenAI-compatible providers. But Bedrock Converse supports
    only auto/any/tool — litellm raises UnsupportedParamsError on "none", the
    error is classified PERMANENT, and discovery dies with an empty report;
    downstream spec-gen then runs UNGROUNDED and the whole chain exhausts on
    low confidence → the customer sees "Could not generate the spec" (prod
    2026-07-11 /feature + 2026-07-13 16:34 trainee-ticket request, after the
    stage primary moved to bedrock Sonnet 5). Omitting the tools list instead
    ALSO fails on Bedrock ("doesn't support tool calling without tools=" —
    the history carries toolUse blocks; verified live 2026-07-13). So on
    Bedrock we keep the tools and send "auto": verified live that the force
    prose alone stops tool calls, and the loop's re-force + MAX_ROUNDS +
    deadline bound the rare defiant round."""
    from v2.agents.tool_choice_policy import enabled as _no_none  # noqa: PLC0415
    if _no_none():
        # qa-no-toolchoice-none (2026-11-09): never "none" on any provider of the chain.
        return "auto"
    lo = (model or "").lower()
    if lo.startswith(("bedrock/", "bedrock_mantle/")):
        return "auto"
    return "none"


def _parse_confidence_json(text: str) -> Optional[dict[str, Any]]:
    """Tolerant parser for the confidence-check response.

    The model is asked for a one-line JSON like
    `{"confidence": 65, "missing": [...], "can_emit_report": false}`.
    Real-world outputs sometimes wrap it in markdown fences or prose.
    Returns the first parseable object containing a `confidence` key,
    or None if nothing matches.
    """
    if not text:
        return None
    stripped = text.strip()
    # Strip markdown fences if present.
    if stripped.startswith("```"):
        body = stripped.split("```", 2)
        if len(body) >= 2:
            stripped = body[1]
            if stripped.lower().startswith("json"):
                stripped = stripped[4:]
            stripped = stripped.strip()
    # Try direct parse first (cheapest).
    try:
        d = json.loads(stripped)
        if isinstance(d, dict) and "confidence" in d:
            return d
    except Exception:
        pass
    # Fall back to regex over arbitrary text.
    for match in _CONFIDENCE_RE.finditer(text):
        try:
            d = json.loads(match.group(0))
            if isinstance(d, dict) and "confidence" in d:
                return d
        except Exception:
            continue
    return None


class DiscoveryAgent:
    def __init__(
        self,
        *,
        message: str,
        projects: list[dict[str, Any]],
        language: str = "en",
        send_heartbeat: Optional[Callable[[str], Awaitable[None]]] = None,
        tool_budget: Optional[int] = None,
        github_token: str = "",
        caller: str = "",
        scope_class: str = "",
    ) -> None:
        self.message = (message or "").strip()
        self.projects = [WorkspaceProject.from_raw(p) for p in (projects or [])]
        self.language = (language or "en").lower()
        self.github_token = github_token
        self.caller = caller
        # Brain's entity-scope axis (bug / task / feature / …), threaded
        # from the orchestrator. Drives the bug-localization bias in the
        # user prompt (see build_user_prompt / BUG_LOCALIZATION_GUIDANCE).
        # Empty = no scope signal = today's behavior. Confidence gating
        # happens upstream in the orchestrator, so any "bug" that reaches
        # here already cleared the floor.
        self.scope_class = (scope_class or "").strip().lower()
        if tool_budget is None:
            tool_budget = INITIAL_BUDGET
        self.state = DiscoverySessionState(
            workspace_projects=self.projects,
            language=self.language,
            tool_budget=max(1, tool_budget),
        )
        self.heartbeat = Heartbeat(send=send_heartbeat, language=self.language)

    async def run(self) -> DiscoveryReport:
        # Cost-stage attribution (2026-05-18). Scope merges with parent
        # context — tenant_id from spec_orchestrator stays, we add
        # stage="discovery" so admin views can break costs down per
        # stage. Without this, every discovery LLM call (including the
        # retry-fallback chain) lands in the `unknown` bucket.
        from cost import context as _cost_ctx_disc
        _tid, _wid = self._tenant_workspace_ids()
        with _cost_ctx_disc.scope(
            stage="discovery",
            tenant_id=_tid or None,
        ):
            self.heartbeat.start()
            try:
                return await self._run_inner()
            except Exception as exc:  # noqa: BLE001
                _log.exception("discovery.crashed", error=str(exc)[:200])
                return DiscoveryReport(error=f"discovery failed safely: {exc}")
            finally:
                await self.heartbeat.stop()

    async def _run_inner(self) -> DiscoveryReport:
        # Late imports — the parent module is loaded at app start;
        # these heavy ones load once on first agent run.
        import time as _t

        import litellm

        from agent.tools.local_tools import build_local_tools  # TODO seam
        from claude_runner import _get_litellm_model  # TODO seam
        litellm.suppress_debug_info = True

        tools = self._build_tools(build_local_tools)
        # Build project_id → default_repo map for canonical-path
        # resolution in the gateway. Single-repo projects → that
        # repo's alias; multi-repo projects → no default (the read
        # tool will force the LLM to specify `repo` explicitly, which
        # the canonicaliser then picks up from args). See
        # `DiscoveryToolGateway._canonical_path` for the full
        # three-segment path-shape contract.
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

        # ── 2026-05-25 Phase 1 (Discovery C): submit_discovery_report tool ──
        # When SQ_DISCOVERY_SUBMIT_TOOL is on, offer a strict-schema
        # tool the model calls when its investigation is complete.
        # The model's args go into _discovery_capture; the agent
        # loop's tool-call dispatch detects this name and terminates
        # the loop instead of routing through the DiscoveryToolGateway.
        # Fallback: model emits prose JSON → existing
        # `parse_discovery_report` path runs unchanged.
        _discovery_capture: dict = {}
        _DISCOVERY_SUBMIT_TOOL_NAME = "submit_discovery_report"
        try:
            from v2.tool_schemas import (  # noqa: PLC0415
                SUBMIT_DISCOVERY_REPORT_TOOL,
                submit_discovery_report_tool_enabled,
            )
            if submit_discovery_report_tool_enabled():
                litellm_tools = list(litellm_tools) + [SUBMIT_DISCOVERY_REPORT_TOOL]
                _log.info(
                    "discovery.submit_tool_enabled",
                    tool_count=len(litellm_tools),
                )
        except Exception as _dst_err:  # noqa: BLE001
            _log.warning(
                "discovery.submit_tool_wiring_skipped",
                error=f"{type(_dst_err).__name__}: {str(_dst_err)[:160]}",
            )

        # ── A+++ 3.2: scout tool (flag `scout_tool` off|discovery, default
        # off). All logic + fail-open guarantees live in scout.py — this
        # hook only offers the schema + attaches the gateway runner when
        # the flag is on. Never raises; off ⇒ tool list unchanged.
        from .scout import maybe_offer_scout_tool  # noqa: PLC0415
        litellm_tools = maybe_offer_scout_tool(
            gateway=gateway, agent=self, litellm_tools=litellm_tools,
        )

        # ── live_probe tool (flag `live_probe` off|discovery, default off).
        # Read-only, SSRF-guarded HTTP observe of the running system — offers
        # the schema + attaches the gateway runner only when on. Never raises.
        from .live_probe_tool import maybe_offer_live_probe_tool  # noqa: PLC0415
        litellm_tools = maybe_offer_live_probe_tool(
            gateway=gateway, agent=self, litellm_tools=litellm_tools,
        )

        model, _provider = _get_litellm_model("analysis")

        _log.info(
            "discovery.start",
            model=model, provider=_provider,
            projects=[p.id[:24] for p in self.projects],
            tool_names=sorted(gateway.by_name.keys()),
            tool_count=len(gateway.by_name),
            initial_budget=self.state.tool_budget,
            budget_increment=BUDGET_INCREMENT,
            confidence_threshold=CONFIDENCE_THRESHOLD,
            max_extensions=MAX_BUDGET_EXTENSIONS,
            max_rounds=_max_rounds(),
            language=self.language,
            scope_class=self.scope_class or "unknown",
            bug_localization_bias=(self.scope_class == "bug"),
            **text_meta(self.message, "message"),
        )

        # Seed the prompt with workspace-wide index evidence — where
        # the request's terms already appear across EVERY connected
        # project. Steers discovery to the project that owns the code
        # instead of letting it guess from project names. Best-effort:
        # a failure just yields an empty seed.
        try:
            from .retrieval import workspace_term_evidence
            _seed_tid, _seed_wid = self._tenant_workspace_ids()
            _index_evidence = workspace_term_evidence(
                tenant_id=_seed_tid, workspace_id=_seed_wid,
                message=self.message, projects=self.projects,
            )
        except Exception:
            _index_evidence = ""

        messages: list[dict[str, Any]] = [
            {"role": "system", "content": DISCOVERY_SYSTEM_PROMPT},
            {
                "role": "user",
                "content": build_user_prompt(
                    message=self.message,
                    projects=self.projects,
                    language=self.language,
                    caller=self.caller,
                    index_evidence=_index_evidence,
                    scope_class=self.scope_class,
                ),
            },
        ]

        empty_responses = 0
        last_final_text = ""
        # Confidence/budget state machine:
        #   - When budget hits 0 we ask the model "how confident are you?"
        #   - If it answers >= CONFIDENCE_THRESHOLD or can_emit_report=true,
        #     we redirect it to emit the DiscoveryReport.
        #   - If it answers below threshold, we grant +BUDGET_INCREMENT
        #     tool calls focused on its declared `missing` list.
        #   - MAX_BUDGET_EXTENSIONS is a hard cap; after that we force
        #     the model to emit whatever it has.
        awaiting_confidence_check = False
        deadline_forced = False
        extensions_granted = 0
        # Set to True the moment we inject a "Output the DiscoveryReport
        # JSON now" prose message (deadline-forced, confidence-met, or
        # extension-cap-reached). On the next round we pass
        # `tool_choice="none"` to make a tool call literally impossible —
        # otherwise the LLM ignores the prose and keeps calling tools
        # (observed 2026-05-26: rounds 4–7 wasted ~6 min after
        # deadline_forced and can_emit=true because tool_choice stayed
        # `"auto"`). Consumed (reset to False) on the next litellm call.
        force_emit_next = False

        # ── Eager pre-clone (Plan B, 2026-05-26) ────────────────────────
        # Warm every single-repo project's clone in parallel while the
        # first LLM round is thinking. Without this, the first
        # `read_file` per project blocks the loop for 30–80 s on a cold
        # workspace (observed on spec_0dc2c4cc8691423f: acmev1
        # cloned mid-round 1, acmeapp mid-round 3 — combined 80 s
        # of the 180 s deadline burned on git fetches inside the
        # discovery loop).
        self._spawn_eager_clones(project_default_repos)

        loop_start = _t.monotonic()
        _mr = _max_rounds()
        # In-loop compaction (2026-07-17): this loop re-sends a growing context
        # up to _mr (=100) rounds — the biggest remaining token/latency driver
        # in spec_gen. Flag-gated (`discovery_compaction`, default OFF ⇒ dark),
        # computed ONCE (the flag can't change mid-run). Never raises.
        try:
            from flags import is_on as _is_on_cmp  # noqa: PLC0415
            _cmp_tid, _ = self._tenant_workspace_ids()
            _discovery_compaction_on = _is_on_cmp(
                "discovery_compaction", tenant_id=_cmp_tid or None, default=False)
        except Exception:
            _discovery_compaction_on = False
        for round_idx in range(_mr):
            elapsed = _t.monotonic() - loop_start
            # Wall-clock safety net: if we've been at it for >
            # DEADLINE_SECONDS, stop granting new work. The "force
            # emit" message is injected once; on the next iteration
            # the LLM responds with the report (no tool_calls path),
            # the loop returns. We don't break early here — that
            # would skip the LLM call that produces the report.
            if elapsed > DEADLINE_SECONDS and not deadline_forced:
                deadline_forced = True
                force_emit_next = True
                _log.warning(
                    "discovery.deadline_forced",
                    round=round_idx,
                    elapsed_s=round(elapsed, 1),
                    deadline_s=DEADLINE_SECONDS,
                    tool_calls_made=self.state.tool_calls_made,
                    tool_budget=self.state.tool_budget,
                    extensions_granted=extensions_granted,
                )
                messages.append({
                    "role": "user",
                    "content": (
                        f"Wall-clock deadline reached ({int(elapsed)}s elapsed, "
                        f"cap {int(DEADLINE_SECONDS)}s). Output the "
                        "DiscoveryReport JSON now from current evidence — "
                        "even if confidence is low, set `confidence` to your "
                        "honest estimate and put the gaps in `questions` "
                        "instead of asking for more tool calls. "
                        "Start with `{` and end with `}`."
                    ),
                })
            self.heartbeat.set(
                "أصيغ وأتحقق"
                if self.language.startswith("ar")
                else "reasoning and validating"
            )
            # Compact the growing context BEFORE the model call — stub the oldest
            # tool-result bodies once it balloons (no-op under budget / when off).
            if _discovery_compaction_on:
                try:
                    from v2.loop_compaction import compact_tool_messages  # noqa: PLC0415
                    messages = compact_tool_messages(messages, enabled=True)
                except Exception:
                    pass
            t0 = _t.monotonic()
            _route = {"model": model, "provider": _provider}
            resp = await self._llm_call_walk(
                route=_route, messages=messages, litellm_tools=litellm_tools,
                force_emit_next=force_emit_next, round_idx=round_idx,
            )
            force_emit_next = False  # consumed
            if isinstance(resp, DiscoveryReport):
                return resp
            model, _provider = _route["model"], _route["provider"]

            choice = resp.choices[0]
            msg = choice.message
            messages.append(msg.model_dump())
            tool_calls = getattr(msg, "tool_calls", None) or []
            content_text = (msg.content or "").strip()
            llm_ms = int((_t.monotonic() - t0) * 1000)

            _log.info(
                "discovery.round",
                round=round_idx,
                llm_ms=llm_ms,
                finish_reason=getattr(choice, "finish_reason", None),
                content_len=len(content_text),
                tool_call_count=len(tool_calls),
                tool_names=[c.function.name for c in tool_calls][:10],
                affected_pids=list(self.state.affected_project_ids)[:8],
                budget_used=self.state.tool_calls_made,
                budget_total=self.state.tool_budget,
                awaiting_confidence=awaiting_confidence_check,
                extensions_granted=extensions_granted,
            )

            # ── Confidence-check response handler ───────────────────
            # We previously asked the model how confident it is. Three
            # ways the model can reply:
            #   1. Confidence JSON ({"confidence": N, "missing": [...]})
            #      → consume it, decide grant-extension vs emit-report.
            #   2. Tool calls (ignored our question, wants more tools)
            #      → treat as implicit "needs more", auto-grant +5 if
            #        cap allows, then proceed to run tools.
            #   3. Direct DiscoveryReport JSON
            #      → fall through; existing report-parse path handles it.
            if awaiting_confidence_check and not tool_calls and content_text:
                conf = _parse_confidence_json(content_text)
                if conf is not None:
                    awaiting_confidence_check = False
                    confidence = 0
                    try:
                        confidence = int(conf.get("confidence") or 0)
                    except Exception:
                        confidence = 0
                    can_emit = bool(conf.get("can_emit_report"))
                    # routefix: keep the model's own number — the validator
                    # takes min(self-check, empirical) when it emits below it.
                    self.state.self_check_confidence = confidence
                    self.state.self_check_threshold = CONFIDENCE_THRESHOLD
                    raw_missing = conf.get("missing") or []
                    missing_list = (
                        [str(x)[:120] for x in raw_missing][:5]
                        if isinstance(raw_missing, list)
                        else []
                    )
                    _log.info(
                        "discovery.confidence_check",
                        round=round_idx,
                        confidence=confidence,
                        threshold=CONFIDENCE_THRESHOLD,
                        can_emit=can_emit,
                        missing=missing_list,
                        extensions_granted=extensions_granted,
                        max_extensions=MAX_BUDGET_EXTENSIONS,
                    )
                    if confidence >= CONFIDENCE_THRESHOLD or can_emit:
                        force_emit_next = True
                        messages.append({
                            "role": "user",
                            "content": (
                                "Confidence threshold met. Output the "
                                "DiscoveryReport JSON now. Start with `{` "
                                "and end with `}`. Do not call any more tools."
                            ),
                        })
                        continue
                    if (
                        extensions_granted < MAX_BUDGET_EXTENSIONS
                        and not deadline_forced
                    ):
                        extensions_granted += 1
                        self.state.tool_budget += BUDGET_INCREMENT
                        focus = "; ".join(missing_list) or "remaining gaps"
                        messages.append({
                            "role": "user",
                            "content": (
                                f"Granted +{BUDGET_INCREMENT} tool calls "
                                f"(extension {extensions_granted}/"
                                f"{MAX_BUDGET_EXTENSIONS}, total budget now "
                                f"{self.state.tool_budget}). Spend them on: "
                                f"{focus}. Emit DiscoveryReport JSON the "
                                f"moment your confidence reaches "
                                f"{CONFIDENCE_THRESHOLD}."
                            ),
                        })
                        continue
                    force_emit_next = True
                    messages.append({
                        "role": "user",
                        "content": (
                            "Extension cap reached. Output DiscoveryReport "
                            "JSON now from current evidence. Start with `{`."
                        ),
                    })
                    continue
                # Couldn't parse — model probably emitted a report or other
                # content. Drop the wait flag and let the normal path run.
                awaiting_confidence_check = False
            elif awaiting_confidence_check and tool_calls:
                # Model ignored our confidence question and called tools
                # instead. Treat as implicit "needs more" — auto-grant
                # one extension if available, then let the tools run.
                # Skip the implicit grant once the wall-clock deadline
                # is forced; the next iteration's force-emit message
                # already nudges the model toward emission.
                awaiting_confidence_check = False
                if (
                    extensions_granted < MAX_BUDGET_EXTENSIONS
                    and not deadline_forced
                ):
                    extensions_granted += 1
                    self.state.tool_budget += BUDGET_INCREMENT
                    _log.info(
                        "discovery.budget_extended_implicit",
                        round=round_idx,
                        extensions_granted=extensions_granted,
                        tool_budget=self.state.tool_budget,
                    )

            if not tool_calls:
                final_text = content_text
                last_final_text = final_text
                # Empty-content defense — Bedrock occasionally returns
                # zero text + zero tool_calls (max_tokens cliff,
                # content filter, network blip). One nudge usually
                # gets the JSON out; abort only on the second empty.
                if not final_text:
                    empty_responses += 1
                    _log.warning(
                        "discovery.empty_response",
                        round=round_idx, attempt=empty_responses,
                        finish_reason=getattr(choice, "finish_reason", None),
                    )
                    if empty_responses >= 2:
                        return DiscoveryReport(
                            error="model returned empty content twice",
                        )
                    messages.append({
                        "role": "user",
                        "content": (
                            "Your previous response was empty. Output "
                            "the DiscoveryReport JSON now from what "
                            "you've already gathered. Do not call any "
                            "more tools. Start with `{` and end with `}`."
                        ),
                    })
                    continue

                report = parse_discovery_report(final_text)
                # Stash the report's affects=true set on state — the
                # confidence calc uses it as a soft signal. It is not
                # a gate; the gateway already let reads into every
                # connected project.
                self.state.affected_project_ids = report.affected_project_ids
                validation = validate_report(report, self.state)
                _log.info(
                    "discovery.report",
                    round=round_idx,
                    parsed_ok=bool(validation.report.ok),
                    parse_error=(validation.report.error or "")[:200],
                    plan_count=len(validation.report.plan or []),
                    questions_count=len(validation.report.questions or []),
                    affected_pids=list(report.affected_project_ids)[:8],
                    final_text_len=len(final_text),
                )
                return validation.report

            # ── 2026-05-25 Phase 2 (Discovery C): intercept submit ──
            # If the model called submit_discovery_report (the strict-
            # schema output tool offered when SQ_DISCOVERY_SUBMIT_TOOL
            # is on), pull its args into _discovery_capture and treat
            # this round as the report-emission terminator — bypass
            # the gateway (which doesn't know about submit_*) AND skip
            # the legacy text-parse path entirely.
            _submit_tc = None
            for _tc in tool_calls:
                _fn = getattr(_tc, "function", None)
                _name = getattr(_fn, "name", "") if _fn else ""
                if _name == _DISCOVERY_SUBMIT_TOOL_NAME:
                    _submit_tc = _tc
                    break
            if _submit_tc is not None:
                try:
                    import json as _sd_json  # noqa: PLC0415
                    _args_raw = getattr(_submit_tc.function, "arguments", "") or "{}"
                    _discovery_capture.clear()
                    _discovery_capture.update(_sd_json.loads(_args_raw))
                except Exception as _sd_err:  # noqa: BLE001
                    _log.warning(
                        "discovery.submit_parse_failed",
                        error=f"{type(_sd_err).__name__}: {str(_sd_err)[:160]}",
                    )
                if _discovery_capture:
                    try:
                        from v2.tool_schemas import (  # noqa: PLC0415
                            reconstruct_discovery_report,
                        )
                        report = reconstruct_discovery_report(_discovery_capture)
                    except Exception as _rec_err:  # noqa: BLE001
                        _log.warning(
                            "discovery.submit_reconstruct_failed",
                            error=f"{type(_rec_err).__name__}: {str(_rec_err)[:160]}",
                        )
                        # Fall through to gateway dispatch — degraded
                        # path. parse_discovery_report on whatever
                        # text was emitted will still try.
                    else:
                        self.state.affected_project_ids = report.affected_project_ids
                        validation = validate_report(report, self.state)
                        _log.info(
                            "discovery.report_via_submit_tool",
                            round=round_idx,
                            parsed_ok=bool(validation.report.ok),
                            parse_error=(validation.report.error or "")[:200],
                            plan_count=len(validation.report.plan or []),
                            questions_count=len(validation.report.questions or []),
                            affected_pids=list(report.affected_project_ids)[:8],
                            summary_chars=len(validation.report.summary or ""),
                        )
                        return validation.report

            tool_messages = await gateway.run_batch(tool_calls)
            messages.extend(tool_messages)
            if last_final_text == "" and content_text:
                last_final_text = content_text

            # Budget exhausted — ask the model how confident it is.
            # If it's >= CONFIDENCE_THRESHOLD we redirect to emit. If
            # it's below, we extend by BUDGET_INCREMENT (up to the cap)
            # focused on the missing list it returns. Only ask when not
            # already awaiting a reply.
            if (
                self.state.remaining_tool_calls <= 0
                and not awaiting_confidence_check
            ):
                if extensions_granted >= MAX_BUDGET_EXTENSIONS:
                    _log.info(
                        "discovery.budget_cap_reached",
                        round=round_idx,
                        extensions_granted=extensions_granted,
                        tool_budget=self.state.tool_budget,
                    )
                    messages.append({
                        "role": "user",
                        "content": (
                            f"Hard cap reached (initial budget "
                            f"+ {MAX_BUDGET_EXTENSIONS} extensions). "
                            "Output the DiscoveryReport JSON now from "
                            "current evidence. Start with `{` and end "
                            "with `}`. Do not call any more tools."
                        ),
                    })
                else:
                    awaiting_confidence_check = True
                    _log.info(
                        "discovery.confidence_check_request",
                        round=round_idx,
                        tool_calls_made=self.state.tool_calls_made,
                        tool_budget=self.state.tool_budget,
                        extensions_granted=extensions_granted,
                    )
                    messages.append({
                        "role": "user",
                        "content": (
                            f"Tool budget reached "
                            f"({self.state.tool_calls_made}/"
                            f"{self.state.tool_budget} calls used). "
                            "Reply with ONE line of JSON, no prose:\n"
                            '{"confidence": <0-100>, "missing": '
                            '[<3-5 short strings>], "can_emit_report": '
                            "<true|false>}\n"
                            f"If confidence >= {CONFIDENCE_THRESHOLD} "
                            "or can_emit_report=true, you'll be asked "
                            "to emit the DiscoveryReport next. "
                            f"Otherwise +{BUDGET_INCREMENT} more tool "
                            "calls will be granted "
                            f"(extension {extensions_granted + 1}/"
                            f"{MAX_BUDGET_EXTENSIONS}) focused on the "
                            "facts you list as missing."
                        ),
                    })

        # ── max-rounds exit: dump full state so the next attempt is debuggable ──
        _log.warning(
            "discovery.max_rounds_exit",
            max_rounds=_mr,
            tool_calls_made=self.state.tool_calls_made,
            tool_budget=self.state.tool_budget,
            extensions_granted=extensions_granted,
            max_extensions=MAX_BUDGET_EXTENSIONS,
            awaiting_confidence=awaiting_confidence_check,
            affected_pids=list(self.state.affected_project_ids),
            searched_projects=list(self.state.searched_projects),
            searched_terms_count=len(self.state.searched_terms),
            read_files=list(self.state.read_files)[-12:],
            previewed_files=list(self.state.previewed_files)[-12:],
            atlas_file_paths_count=len(self.state.atlas_file_paths),
            atlas_file_paths_sample=list(self.state.atlas_file_paths)[-8:],
            tool_errors=self.state.tool_errors[-8:],
            last_content_len=len(last_final_text or ""),
        )
        return DiscoveryReport(error="discovery exceeded max rounds")

    # ── helpers ─────────────────────────────────────────────────────

    def _spawn_eager_clones(self, project_default_repos: dict[str, str]) -> int:
        """Kick off parallel background clones for every single-repo
        project so the LLM's first `read_file` calls don't pay the
        clone cost inside the discovery loop.

        Multi-repo projects are intentionally skipped — we don't know
        which alias the model will pick first, and cloning all of them
        eagerly would be wasteful. Lazy clone in `read_file_impl`
        continues to cover that case.

        Failures (unreachable host, private repo without token, network
        flake) log a warning and are otherwise swallowed: the lazy
        clone path retries on first read and surfaces the same error
        to the model as before the eager-clone change.

        Returns the number of clone tasks spawned (handy for tests +
        the discovery.start log).
        """
        import asyncio as _aio_clone

        async def _eager_clone(
            _proj_id: str,
            _alias: str,
            _repos: dict[str, str],
            _tenant_id: str,
        ) -> None:
            try:
                from workspace.local_repo import get_manager as _gm_eager  # noqa: PLC0415
                _mgr_eager = _gm_eager(
                    _proj_id, _repos, self.github_token,
                    tenant_id=_tenant_id or "",
                )
                _loop = _aio_clone.get_running_loop()
                # `ensure_repo` is blocking subprocess work (git clone
                # / fetch); run it in the default thread executor so
                # the event loop stays free for the LLM call + Slack
                # socket keepalives during the warm-up window.
                await _loop.run_in_executor(None, _mgr_eager.ensure_repo, _alias)
            except Exception as _eager_err:  # noqa: BLE001
                _log.warning(
                    "discovery.eager_clone_failed",
                    project_id=_proj_id[:24],
                    repo=_alias[:48],
                    error=f"{type(_eager_err).__name__}: {str(_eager_err)[:160]}",
                )

        spawned = 0
        for _p in self.projects:
            _alias = project_default_repos.get(_p.id, "")
            if not _alias:
                continue  # multi-repo project — keep lazy clone behavior
            _aio_clone.create_task(
                _eager_clone(
                    _p.id, _alias, _p.repos,
                    getattr(_p, "tenant_id", "") or "",
                ),
                name=f"discovery_eager_clone_{_p.id[:16]}",
            )
            spawned += 1
        return spawned

    async def _llm_call_walk(
        self, *, route: dict, messages: list, litellm_tools: list,
        force_emit_next: bool, round_idx: int,
    ) -> Any:
        """One discovery round's LLM call, walking the 'analysis' model chain
        on transient AND provider (billing/quota/auth/rate) failures.

        Returns the litellm response, or a DiscoveryReport carrying the error
        when the walk ends without one (the caller returns it as-is).
        'route' ({"model", "provider"}) is updated in place when a
        provider-failure fallback should stick for the remaining rounds.
        Extracted from _run_inner (2026-10-20) to keep it under the
        god-function ratchet."""
        # Fallback chain on transient upstream failures (Bedrock 503,
        # ServiceUnavailable, network blips). 2026-05-07 customer
        # incident: Sonnet 4.6 returned 503 → discovery gave up →
        # spec gen blew up → customer saw "ما قدرنا نحلل طلبك".
        # Walk stage_model_config priorities so transient outages on
        # one model fall back to the next instead of dropping the
        # whole task. Permanent errors (auth/bad request) still bail
        # immediately — those aren't fixed by retrying on another model.
        import litellm  # noqa: PLC0415

        from claude_runner import _get_litellm_fallback  # noqa: PLC0415
        model, _provider = route["model"], route["provider"]
        _attempt_model = model
        _attempt_provider = _provider
        _retryable_fragments = (
            "serviceunavailable",
            "service unavailable",
            "503",
            "unable to process your request",
            "bedrockexception",
            "throttlingexception",
            "modelerrorexception",  # transient model-side errors
            "internalservererror",
            "internal server error",
            "502", "504",
            "gateway timeout",
            "connection reset",
            "connection refused",
            "name or service not known",
            # Provider rate-limit / overload (429) — transient; route to
            # the fallback chain rather than failing spec-gen's discovery.
            # (2026-06-15: same gap that killed a /analyze run on a Kimi
            # "engine_overloaded" 429; spec-gen shares this code path.)
            "ratelimiterror",
            "rate limit",
            "rate_limit",
            "429",
            "overloaded",
            "engine_overloaded",
            "too many requests",
            # Strict openai_compatible (DeepSeek/GLM/Qwen) serde rejects a
            # tool_call missing its `id` (Anthropic tolerates). ensure_tool_
            # call_ids below prevents it; if a malformed payload still slips
            # through, fall over to the next model rather than a hard bail —
            # the Acme multi-project discovery incident (2026-07-18).
            "failed to deserialize",
            "missing field `id`",
            "missing field id",
        )
        # Guarantee tool-call id integrity before EVERY call — a strict
        # provider 400s on a missing id and a 400 is treated as permanent
        # (no fallback), so prevention is the real fix. Pure + idempotent.
        ensure_tool_call_ids(messages)
        resp = None
        _max_attempts = 4  # primary + 3 fallbacks (matches DB chain depth)
        # 2026-10-20 (DeepSeek "Insufficient Balance" incident): provider
        # billing / quota / auth / rate errors are the PROVIDER's fault —
        # walk the chain (like the worker chain-walk) instead of bailing
        # as "permanent". A balance-dead provider trips chain_walker's
        # circuit-breaker so later rounds/walks skip it without a call.
        from v2.llm_provider_errors import (  # noqa: PLC0415
            classify_provider_error as _classify_prov,
        )
        from v2.llm_provider_errors import (
            next_model_after_failure as _next_after_fail,
        )
        from v2.llm_provider_errors import skip_dead_start as _skip_dead_start
        _pf_on = True
        _provider_hits = 0
        _tried: set = set()
        if _pf_on:
            _attempt_model, _attempt_provider = _skip_dead_start(
                _attempt_model, _attempt_provider, "analysis",
                get_fallback=_get_litellm_fallback,
            )
        for _attempt_idx in range(_max_attempts):
            _tried.add((_attempt_model, _attempt_provider))
            try:
                # ── 2026-05-25 explicit-charge (Option B) ──
                # Per-model output cap. Hardcoded `max_tokens=5000`
                # was truncating submit_discovery_report at ~13.7K
                # chars on 4-project workspaces (2026-05-26 incident:
                # spec_0dc2c4cc → empty_report → spec_gen ran blind).
                # `model_out_limit` matches the AWS Bedrock / DeepSeek
                # native API documented caps per model — Sonnet 4.6
                # gets 64K, DeepSeek-v4-pro gets 64K, etc. Same
                # helper spec_generator switched to in the 2026-05-05
                # multi-project Arabic truncation fix.
                from claude_runner import _safe_temperature as _safe_t_disc  # noqa: PLC0415
                from claude_runner import model_out_limit as _mol_disc  # noqa: PLC0415
                from cost.explicit_charge import (  # noqa: PLC0415
                    charge_completion,
                    mark_skip_hook_charge,
                )
                # Prompt caching is wired GLOBALLY in
                # cost/litellm_hook._wrap_completion — Anthropic
                # cache_control breakpoints applied on every
                # litellm-routed call (no-op for DeepSeek which
                # auto-caches server-side and for GLM/Qwen/Kimi
                # which have no caching). Don't duplicate here.
                # Force text-only response on the round AFTER a
                # force-emit injection. Without this, `tool_choice`
                # stays `"auto"` and the LLM ignores the "Output the
                # JSON now. Do not call any more tools." prose —
                # which it did, repeatedly, in the 2026-05-26
                # runaway. `"none"` makes a tool call impossible.
                _tc = (_force_emit_tool_choice(_attempt_model)
                       if force_emit_next else "auto")
                force_emit_next = False  # consumed
                _disc_kwargs = {
                    "model": _attempt_model,
                    "messages": messages,
                    "tools": litellm_tools,
                    "tool_choice": _tc,
                    # Kimi K2 thinking variants reject temperature != 1.0
                    # (Moonshot 400: "only 1 is allowed for this model").
                    # _safe_temperature pins any kimi-k2* model to 1.0;
                    # all other models keep 0.0. Discovery builds its own
                    # _disc_kwargs and calls litellm.acompletion directly,
                    # so it must apply the same guard api_client/unified
                    # already use — this call site was the lone gap
                    # (2026-06-13: discovery on kimi-k2.7-code 400'd here).
                    "temperature": _safe_t_disc(_attempt_model, 0.0),
                    "max_tokens": _mol_disc(_attempt_model),
                }
                mark_skip_hook_charge(_disc_kwargs)
                import time as _t_disc  # noqa: PLC0415
                _t0_disc = _t_disc.perf_counter()
                resp = await litellm.acompletion(**_disc_kwargs)
                charge_completion(
                    kwargs=_disc_kwargs,
                    resp=resp,
                    latency_ms=int(
                        (_t_disc.perf_counter() - _t0_disc) * 1000
                    ),
                )
                break  # success — proceed with this resp
            except Exception as exc:  # noqa: BLE001
                _err_str = str(exc)
                _err_lower = _err_str.lower()
                _prov_kind = _classify_prov(exc) if _pf_on else None
                _is_retryable = bool(_prov_kind) or any(
                    f in _err_lower for f in _retryable_fragments
                )
                if not _is_retryable:
                    # Permanent (auth, schema, bad-model) — don't fall
                    # back, the next model would fail the same way.
                    _log.exception(
                        "discovery.llm_failed_permanent",
                        round=round_idx, attempt=_attempt_idx + 1,
                        model=_attempt_model, error=_err_str[:200],
                    )
                    return DiscoveryReport(
                        error=f"LLM call failed: {_err_str[:160]}",
                    )
                if _prov_kind:
                    _provider_hits += 1
                    _log.warning(
                        "discovery.provider_error",
                        round=round_idx, attempt=_attempt_idx + 1,
                        model=_attempt_model, provider=_attempt_provider,
                        kind=_prov_kind, error=_err_str[:200],
                    )
                # Transient / provider failure — try next in the chain.
                if _pf_on:
                    _next_model, _next_provider = _next_after_fail(
                        _attempt_model, _attempt_provider, "analysis",
                        kind=_prov_kind, tried=_tried,
                        get_fallback=_get_litellm_fallback,
                    )
                else:
                    _next_model, _next_provider = _get_litellm_fallback(
                        _attempt_model, "analysis",
                    )
                if not _next_model:
                    _log.error(
                        "discovery.fallback_chain_exhausted",
                        round=round_idx, attempts=_attempt_idx + 1,
                        last_model=_attempt_model,
                        provider_errors=_provider_hits,
                        error=_err_str[:200],
                    )
                    if _pf_on and _provider_hits:
                        return DiscoveryReport(
                            error=(
                                f"LLM provider unavailable: every model in "
                                f"the analysis chain failed for provider "
                                f"reasons. Last: {_err_str[:140]}"
                            ),
                            provider_failure=True,
                        )
                    return DiscoveryReport(
                        error=(
                            f"All models in the analysis chain returned "
                            f"transient errors. Last: {_err_str[:140]}"
                        ),
                        provider_failure=_pf_on,
                    )
                _log.warning(
                    "discovery.llm_fallback",
                    round=round_idx, attempt=_attempt_idx + 1,
                    from_model=_attempt_model, to_model=_next_model,
                    error=_err_str[:160],
                )
                _attempt_model = _next_model
                _attempt_provider = _next_provider
        else:
            # Loop exhausted without break — all attempts failed but
            # never returned (shouldn't happen with the explicit
            # returns above, but defensive).
            return DiscoveryReport(
                error="discovery: max fallback attempts exhausted",
                provider_failure=_pf_on,
            )

        if resp is None:
            # Defensive — loop should always set resp or return.
            return DiscoveryReport(
                error="discovery: no response from LLM after fallback walk",
            )
        if _pf_on and _provider_hits and _attempt_model != model:
            # Sticky fallback: the primary's provider is down (billing /
            # auth / quota) — keep using the model that answered for the
            # remaining rounds instead of re-hitting the dead provider.
            _log.info(
                "discovery.provider_fallback_sticky",
                round=round_idx, from_model=model, to_model=_attempt_model,
            )
            route["model"], route["provider"] = _attempt_model, _attempt_provider
        return resp

    def _build_tools(self, build_local_tools) -> list[Any]:
        all_tools: list[Any] = []
        # project_id → {tool_name: tool} so the gateway can dispatch
        # each per-project read tool call to the closure that matches
        # `args["project_id"]` (each `build_local_tools(...)` returns
        # tools closed over ONE project's repos + RepoManager — see
        # gateway docstring on `project_tools` for the failure mode
        # that happens without per-project dispatch).
        self._project_tools: dict[str, dict[str, Any]] = {}
        for p in self.projects:
            # Pre-warm the LocalRepoManager cache with tenant_id BEFORE
            # calling V1's build_local_tools (which drops tenant_id at
            # `get_manager(project_id, repos, token)`). Without this,
            # the cached manager has tenant_id=None forever and
            # `_resolve_token` falls through to a stale `_explicit_token`
            # → "Invalid username or token" pull spam after 1h + every
            # subsequent V2 caller fails to upgrade because the manager
            # has a non-empty (stale) github_token. Fix is V2-only per
            # `feedback_never_touch_v1.md`. Observed 2026-05-16 on
            # session 267429c3 (50+ pull-failed lines in 30 min).
            try:
                from workspace.local_repo import get_manager as _gm  # noqa: PLC0415
                _gm(
                    p.id, p.repos, self.github_token,
                    tenant_id=p.tenant_id or "",
                )
            except Exception:
                pass
            try:
                pool = build_local_tools(p.id, p.repos, self.github_token)
            except Exception as exc:  # noqa: BLE001
                _log.warning(
                    "discovery.tools_build_failed",
                    project_id=p.id[:24], error=str(exc)[:120],
                )
                continue
            self._project_tools[p.id] = {
                getattr(t, "name", ""): t
                for t in pool
                if getattr(t, "name", "")
            }
            all_tools.extend(pool)

        # ── Phase 5: atlas tools ─────────────────────────────────────
        # Discovery is workspace-scoped — every project in self.projects
        # belongs to the same workspace + tenant. Build atlas tools
        # ONCE, closed over (tenant_id, workspace_id) so they answer
        # cross-project questions in a single call. The LLM gets these
        # tools alongside per-project read tools; the prompt steers
        # it to query atlas first (before read_file / grep) so reasoning
        # rides on the persisted graph instead of re-discovering files.
        try:
            tenant_id, workspace_id = self._tenant_workspace_ids()
            if tenant_id and workspace_id:
                from atlas import build_atlas_tools
                all_tools.extend(build_atlas_tools(tenant_id, workspace_id))
        except Exception as exc:  # noqa: BLE001
            _log.warning(
                "discovery.atlas_tools_failed",
                error=str(exc)[:160],
            )
        return all_tools

    def _tenant_workspace_ids(self) -> tuple[str, str]:
        """Pull (tenant_id, workspace_id) from the first project.
        Every project in a discovery run belongs to ONE workspace —
        the orchestrator scopes it that way. Empty strings if missing.
        """
        for p in self.projects:
            # WorkspaceProject.from_raw stashes the raw dict's tenant
            # info on the dataclass. If the projects came in as
            # WorkspaceProject already, fall back to a getattr probe.
            t = getattr(p, "tenant_id", "") or ""
            w = getattr(p, "workspace_id", "") or ""
            if t and w:
                return t, w
        return "", ""

    @staticmethod
    def _to_openai_tools(tools: list[Any]) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for tool in tools:
            name = getattr(tool, "name", "")
            if not name:
                continue
            params: dict[str, Any] = {"type": "object", "properties": {}}
            schema_cls = getattr(tool, "args_schema", None)
            if schema_cls is not None:
                try:
                    params = schema_cls.model_json_schema()
                except Exception:
                    try:
                        params = schema_cls.schema()
                    except Exception:
                        params = {"type": "object", "properties": {}}
            params.pop("title", None)
            # Every project-scoped tool MUST accept project_id. The
            # gateway uses this to enforce the workspace boundary;
            # the LLM uses it to scope reads to a known project.
            params.setdefault("type", "object")
            params.setdefault("properties", {})
            if name != "list_repos":
                params["properties"].setdefault(
                    "project_id",
                    {
                        "type": "string",
                        "description": "Workspace project id (required)",
                    },
                )
            out.append({
                "type": "function",
                "function": {
                    "name": name,
                    "description": (getattr(tool, "description", "") or "")[:1024],
                    "parameters": params,
                },
            })
        return out
