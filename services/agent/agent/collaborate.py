"""
collaborate.py — Interactive Collaborate mode
Two-stage agent run with developer in the loop.

Stage 1 — Analysis (read-only):
  Agent reads files, identifies root cause, reports findings.
  Ends with: "Should I continue execution?"

Stage 2 — Execute (write):
  Agent makes changes, shows diff summary.
  Ends with: "Done — should I open a PR?"
"""


def _mark_task(task_id: str, status: str, error: str = None):
    """Safe task status update — doesn't crash if task_queue unavailable."""
    try:
        from agent.task_queue import mark_done, mark_failed, mark_running
        if status == "running":   mark_running(task_id)
        elif status == "done":    mark_done(task_id)
        elif status == "failed":  mark_failed(task_id, error or "unknown")
    except Exception as _te:
        print(f"[collab] task mark error: {_te}")

import json
from typing import Awaitable, Callable

from i18n.strings import t


def build_analysis_prompt(
    repos: dict,
    lang: str = "en",
    task: str = "",
    forbidden_assumptions: list = None,
    tool_budget: int = 12,
) -> str:
    """Build a clean, focused analysis prompt."""
    # Use new simplified prompts module
    try:
        from agent.prompts import build_analysis_prompt as _build
        return _build(repos, lang, tool_budget)
    except ImportError:
        pass

    # Fallback to inline simple prompt
    repos_str = "\n".join(f"- {name}" for name in repos.keys()) if repos else "(none)"
    _lang_names = {"ar": "Arabic", "es": "Spanish", "fr": "French", "tr": "Turkish", "fa": "Persian", "pt": "Portuguese", "de": "German", "hi": "Hindi", "zh": "Chinese"}
    lang_note = f"Respond in {_lang_names.get(lang, lang)}." if lang and lang != "en" else ""

    return f"""You are a senior developer analyzing code to understand a task.

**Repos**: {repos_str}

**Rules**:
1. Search codebase to find relevant files
2. Read file previews (not full files)
3. Max {tool_budget} tool calls - be efficient
4. Report exact file paths and line numbers

**Output**: For each change needed:
- File: `path/file.ext` (line X)
- Current: [exact code]
- Change to: [new code]
- Why: [reason]

End with: "Ready to execute? ✅ / ❌"
{lang_note}""".strip()


# backward-compat constant (used as fallback)
ANALYSIS_SYSTEM_PROMPT = build_analysis_prompt({})

EXECUTE_SYSTEM_PROMPT = """You are a senior developer executing approved changes.

**Steps**:
1. Create branch `BRANCH_NAME` from main
2. Edit files as specified in the analysis
3. Report what was changed

**Rules**:
- ONLY make changes from the analysis - nothing extra
- Keep changes minimal and focused
- Don't open PR - just make changes

**Output**:
## Changes Made
- `file.ext`: [what changed]

## Summary
[One sentence]
""".strip()


async def run_collaborate_analysis(
    phone: str,
    text: str,
    project_id: str,
    project: dict,
    history: list,
    lang: str,
    wa_send: Callable[..., Awaitable],
    channel: str,
    chat_id: str,
    task_id: str,
):
    """Stage 1: analysis only"""
    import asyncio as _asyncio

    from agent import errors as _agent_errors
    from agent.core import build_agent, run_agent
    from shared import wa_typing as _wa_typing

    # ── Typing indicator for the analysis duration ──────────────────────────
    _typing_flag = [True]
    _progress_msgs = [
        "⚙️ Reading the code...",
        "🔍 Analyzing the problem...",
        "✏️ Preparing the changes...",
        "🔧 Final steps...",
    ]
    _progress_idx = [0]
    async def _keep_typing_collab():
        while _typing_flag[0]:
            await _asyncio.sleep(4)
            if _typing_flag[0]:
                try: await _wa_typing(phone, True, channel)
                except: pass
            # progress message every 30 seconds
            if _typing_flag[0] and _progress_idx[0] < len(_progress_msgs):
                await _asyncio.sleep(26)  # 26 + 4 = 30 seconds
                if _typing_flag[0]:
                    try:
                        await wa_send(phone, _progress_msgs[_progress_idx[0]], channel=channel, chat_id=chat_id or phone)
                        _progress_idx[0] += 1
                    except: pass
    _t_task = _asyncio.create_task(_keep_typing_collab())

    try:
        # ── State: TASK_REGISTERED → EVIDENCE_COLLECTION ─────────────
        from agent import session as _sess_collab
        _wf_task_id_collab = _sess_collab.get_meta(phone, "wf_task_id")
        if _wf_task_id_collab:
            try:
                from workflow.machine import get_machine as _get_wf_machine
                from workflow.states import State as _WFState
                _wf_collab = _get_wf_machine(phone)
                _wf_collab_task = _wf_collab.get_task(_wf_task_id_collab)
                if _wf_collab_task and _wf_collab_task.get("state") == _WFState.TASK_REGISTERED.value:
                    _wf_collab.advance(_wf_task_id_collab, _WFState.EVIDENCE_COLLECTION,
                                       reason="Collaborate analysis started — reading codebase")
            except Exception as _wf_ce:
                print(f"[collaborate] state advance error (non-blocking): {_wf_ce}")

        # Build prompt with the project's actual repos
        _repos = project.get("repos", {})
        _analysis_prompt = build_analysis_prompt(_repos, lang)

        # ── Load pre-loaded CLAUDE.md context for this project ──
        from agent.core import load_project_context
        _tenant_id = project.get("tenant_id")
        _preloaded_context = load_project_context(project_id, _repos, tenant_id=_tenant_id)
        if _preloaded_context:
            _analysis_prompt = f"{_analysis_prompt}\n\n## 📚 Project Context (from CLAUDE.md)\n{_preloaded_context}"
            print(f"[collaborate] Injected {len(_preloaded_context)} chars of CLAUDE.md context")
        else:
            print(f"[collaborate] No CLAUDE.md context found for {project_id}")

        agent, tools, _ = build_agent(
            project_id=project_id,
            project=project,
            system_prompt_override=_analysis_prompt,
            readonly=True,   # no write tools
        )

        # Self-evolving agent: auto-retry with improved prompts on failure
        try:
            from agent.self_evolve import SelfEvolvingAgent

            async def _inner_run(task, project, prompt, **kw):
                return await run_agent(
                    agent=agent, tools=tools, system_prompt=prompt,
                    session_history=history, user_message=task, recursion_limit=40,
                )

            async def _notify(msg):
                try: await wa_send(phone, msg, channel=channel, chat_id=chat_id or phone)
                except: pass

            _evolving = SelfEvolvingAgent(_inner_run, _notify)
            _ok, result, _meta = await _evolving.execute(task=text, project=project, prompt=_analysis_prompt)
            if _meta.get("iterations", 1) > 1:
                print(f"[collaborate] Self-evolution succeeded after {_meta['iterations']} attempts")
        except ImportError:
            result = await run_agent(
                agent=agent, tools=tools, system_prompt=_analysis_prompt,
                session_history=history, user_message=text, recursion_limit=40,
            )

        # Stop typing
        _typing_flag[0] = False
        _t_task.cancel()
        await _wa_typing(phone, False, channel)

        analysis_text = result if isinstance(result, str) else result.get("output", str(result))

        # Detect LangGraph recursion message — treat as real recursion error
        _BAD_MSGS = ("sorry, need more steps", "need more steps to process",
                     "agent stopped due to", "max iterations")
        if any(m in analysis_text.lower() for m in _BAD_MSGS):
            from agent.errors import RecursionLimitError
            raise RecursionLimitError()

        # Store analysis for stage 2
        from agent import session as sess
        sess.set_meta(phone, "collab_analysis",  analysis_text)
        sess.set_meta(phone, "collab_text",      text)
        sess.set_meta(phone, "collab_project",   project_id)
        sess.set_meta(phone, "collab_task_id",   task_id)

        # ── GATE 1: EVIDENCE_COLLECTION ───────────────────────────────
        # collect_evidence() is a decision gate — checks if agent collected
        # enough evidence before we can proceed to ANALYSIS.
        if _wf_task_id_collab:
            from workflow.evidence_collection import collect_evidence
            from workflow.evidence_collection_models import (
                EvidenceCollectionInput as _ECI,
            )
            from workflow.evidence_collection_models import (
                EvidenceItem as _EI,
            )
            from workflow.states import RiskLevel as _RLe
            from workflow.states import TaskType as _TTe
            from workflow.task_registration_models import RegisteredTask as _RTe

            _wf_gate_task = _wf_collab.get_task(_wf_task_id_collab)
            _task_type_val = (_wf_gate_task or {}).get("task_type", "unknown")
            _risk_val_g    = (_wf_gate_task or {}).get("risk_level", "low")
            try:
                _tt_for_gate = _TTe(_task_type_val)
            except Exception:
                _tt_for_gate = _TTe.UNKNOWN
            try:
                _rl_for_gate = _RLe(_risk_val_g)
            except Exception:
                _rl_for_gate = _RLe.LOW

            # Build a RegisteredTask proxy for the gate input.
            # collect_evidence() expects current_state=TASK_REGISTERED
            # (the state AT registration time, before evidence phase begins)
            _rt_proxy = _RTe(
                task_id=_wf_task_id_collab,
                company_id="", workspace_id="", project_id=project_id,
                created_by=phone,
                current_state=_WFState.TASK_REGISTERED,
                status="active",
                raw_request=text, normalized_request=text,
                task_type=_tt_for_gate, task_type_confidence=0.8,
                sensitive_areas=(), risk_level=_rl_for_gate,
                risk_score=0, risk_reasons=(),
                scope_confidence=0.9, repo_candidates=(),
                channel="web",
            )

            # Build evidence items from analysis text (heuristic: each line = 1 item)
            _ev_lines = [l.strip() for l in analysis_text.split("\n") if len(l.strip()) > 30]
            _ev_items = tuple(
                _EI(evidence_id=f"ev_{i}", kind="agent_output", source_type="analysis",
                    source_ref="collaborate_analysis", summary=l, confidence=0.75)
                for i, l in enumerate(_ev_lines[:20])
            )

            _ec_input = _ECI(
                task=_rt_proxy,
                evidence_items=_ev_items,
                files_read=(),
                searches=(),
            )
            _ec_result = collect_evidence(_ec_input)

            if not _ec_result.enough_evidence:
                # Gate blocked — tell user, stay in EVIDENCE_COLLECTION
                _br = _ec_result.block_reason.value if _ec_result.block_reason else "insufficient_evidence"
                _wf_collab.block_task(
                    _wf_task_id_collab,
                    reason=f"evidence_gate: {_br}",
                    resume_from=_WFState.EVIDENCE_COLLECTION,
                )
                await wa_send(phone,
                    f"⚠️ The agent didn't collect enough evidence to understand the problem.\n"
                    f"Reason: {_br}\n\n"
                    f"Please rephrase the request with more details.",
                    channel=channel, chat_id=chat_id or phone)
                return
            # Evidence sufficient → advance
            _wf_collab.advance(_wf_task_id_collab, _WFState.ANALYSIS,
                               reason="Evidence gate passed",
                               artifacts={"evidence_items": len(_ev_items)})

        # ── GATE 2: ANALYSIS ──────────────────────────────────────────
        if _wf_task_id_collab:
            from workflow.analysis import analyze_evidence
            from workflow.analysis_models import AnalysisFact as _AF
            from workflow.analysis_models import AnalysisHypothesis as _AH
            from workflow.analysis_models import AnalysisInput as _ANI
            from workflow.states import TaskType as _TTa

            try:
                _tt_for_anal = _TTa(_task_type_val)
            except Exception:
                _tt_for_anal = _TTa.UNKNOWN

            # analyze_evidence() expects current_state=EVIDENCE_COLLECTION
            _rt_proxy_a = _RTe(
                task_id=_wf_task_id_collab,
                company_id="", workspace_id="", project_id=project_id,
                created_by=phone,
                current_state=_WFState.EVIDENCE_COLLECTION,
                status="active",
                raw_request=text, normalized_request=text,
                task_type=_tt_for_anal, task_type_confidence=0.8,
                sensitive_areas=(), risk_level=_rl_for_gate,
                risk_score=0, risk_reasons=(),
                scope_confidence=0.9, repo_candidates=(),
                channel="web",
            )

            _fact_lines = [l.strip() for l in analysis_text.split("\n")
                           if len(l.strip()) > 20 and not l.strip().startswith("?")]
            _hyp_lines  = [l.strip() for l in analysis_text.split("\n")
                           if "?" in l or "likely" in l.lower() or "probably" in l.lower()]
            _facts = tuple(
                _AF(fact_id=f"f{_fi}", name=f"fact_{_fi}", value=_fl,
                    source_ref="collaborate_analysis", confidence=0.7)
                for _fi, _fl in enumerate(_fact_lines[:10])
            )
            _hyps = tuple(
                _AH(hypothesis_id=f"h{_hi}", statement=_hl, supported_by=())
                for _hi, _hl in enumerate(_hyp_lines[:5])
            )

            _an_input = _ANI(
                task=_rt_proxy_a,
                evidence_result=_ec_result,
                problem_summary=analysis_text[:500],
                facts=_facts,
                hypotheses=_hyps,
                unknowns=(),
            )
            _an_result = analyze_evidence(_an_input)

            if not _an_result.ready_for_planning:
                _br_a = _an_result.block_reason.value if _an_result.block_reason else "low_confidence"
                _wf_collab.block_task(
                    _wf_task_id_collab,
                    reason=f"analysis_gate: {_br_a}",
                    resume_from=_WFState.ANALYSIS,
                )
                await wa_send(phone,
                    f"⚠️ The analysis didn't reach a sufficient confidence level to build a plan.\n"
                    f"Reason: {_br_a}\n\n"
                    f"Add details or send the problem more clearly.",
                    channel=channel, chat_id=chat_id or phone)
                return
            # Analysis sufficient → advance to PLAN_BUILT
            _wf_collab.advance(_wf_task_id_collab, _WFState.PLAN_BUILT,
                               reason="Analysis gate passed — plan ready for review",
                               artifacts={"facts": len(_facts)})

        # ── States passed — check mode before showing plan ───────────
        from settings.user_settings import get_mode as _get_mode
        _mode = _get_mode(phone)

        if _mode != "collaborate":
            # 🚀 Autopilot: gates passed, skip plan confirmation, execute directly
            sess.set_meta(phone, "collab_stage", "awaiting_execute")
            # Advance state machine: PLAN_BUILT → PLAN_VALIDATED → EXECUTION
            if _wf_task_id_collab:
                try:
                    _wf_auto = _get_wf_machine(phone)
                    _wf_auto.advance(_wf_task_id_collab, _WFState.PLAN_VALIDATED,
                                     reason="Autopilot: plan auto-confirmed")
                    _wf_auto.advance(_wf_task_id_collab, _WFState.EXECUTION,
                                     reason="Autopilot: executing")
                except Exception as _e:
                    print(f"[collaborate] autopilot state error (non-blocking): {_e}")
            # Run execution directly (gates already passed)
            import asyncio as _aio

            from agent.collaborate import run_collaborate_execute as _rce
            _aio.create_task(_rce(
                phone=phone,
                project_id=project_id,
                project=project,
                history=history,
                lang=lang,
                wa_send=wa_send,
                channel=channel,
                chat_id=chat_id or phone,
                task_id=task_id,
                analysis_text=analysis_text,
                original_text=text,
            ))
            return

        # 🤝 Collaborate: show plan, wait for user ✅
        sess.set_meta(phone, "collab_stage", "awaiting_execute")
        await wa_send(
            phone,
            f"🔍 *{t('collab_analysis_title', lang)}:*\n\n{analysis_text}\n\n"
            f"━━━━━━━━━━━━━━━\n"
            f"{t('collab_continue', lang)}",
            channel=channel,
            chat_id=chat_id or phone,
        )

    except Exception as e:
        _typing_flag[0] = False
        _t_task.cancel()
        try: await _wa_typing(phone, False, channel)
        except: pass
        err_code = _agent_errors.classify(e).code if hasattr(_agent_errors.classify(e), 'code') else "unknown"
        err_msg  = _agent_errors.user_message(err_code, lang)
        print(f"[collaborate] analysis error: {e}")
        if task_id: _mark_task(task_id, "failed", str(e))
        await wa_send(phone, err_msg, channel=channel, chat_id=chat_id or phone)


async def run_collaborate_execute(
    phone: str,
    project_id: str,
    project: dict,
    history: list,
    lang: str,
    wa_send: Callable[..., Awaitable],
    channel: str,
    chat_id: str,
    task_id: str,
    analysis_text: str,
    original_text: str,
):
    """Stage 2: execute fixes based on analysis, no PR"""
    import datetime as _dt
    from datetime import timezone as _tz

    from agent import errors as _agent_errors
    from agent.core import build_agent, run_agent

    # ── Stage 1: Evidence gate (logic check — no GitHub API) ─────────
    _evidence = None
    try:
        from agent.evidence import ExecutionGate, parse_evidence_from_analysis
        _evidence = parse_evidence_from_analysis(analysis_text)
        _allowed, _gate_msg = ExecutionGate.check(_evidence)
        if not _allowed:
            await wa_send(phone, _gate_msg, channel=channel, chat_id=chat_id or phone)
            print("[collaborate] execution blocked by evidence gate (logic)")
            return
    except Exception as _gate_err:
        print(f"[collaborate] evidence gate check error (non-blocking): {_gate_err}")

    # ── Stage 2: Deterministic validator (GitHub API verification) ────
    if _evidence is not None:
        try:
            from agent.validator import DeterministicValidator
            _repos = project.get("repos", {})
            _approved, _issues = await DeterministicValidator.validate(
                _evidence, _repos, branch="main"
            )
            if not _approved:
                _issue_lines = "\n".join(f"• {i}" for i in _issues)
                _block_msg = (
                    f"⛔ *Execution blocked — evidence doesn't match the actual code:*\n\n"
                    f"{_issue_lines}\n\n"
                    f"Please resend the task with corrected information."
                )
                await wa_send(phone, _block_msg, channel=channel, chat_id=chat_id or phone)
                print(f"[collaborate] execution blocked by DeterministicValidator: {_issues}")
                return
            print("[collaborate] DeterministicValidator: all checks passed ✅")
        except Exception as _val_err:
            _val_err_str = str(_val_err).lower()
            # Block on validation failures; only skip on network/connectivity errors
            if any(kw in _val_err_str for kw in ("not found", "issues", "proposed_edit", "fact")):
                await wa_send(
                    phone,
                    f"⛔ Verification failed: {_val_err}",
                    channel=channel,
                    chat_id=chat_id or phone,
                )
                print(f"[collaborate] validator BLOCKING error: {_val_err}")
                return
            print(f"[collaborate] validator network error (non-blocking): {_val_err}")

    try:
        # Generate a fixed, predictable branch name and store it
        _ts = _dt.datetime.now(_tz.utc).strftime("%Y%m%d-%H%M%S")
        _short_task = (task_id or "collab")[:8]
        branch_name = __import__("branding").branch(f"{_ts}-{_short_task}")

        # Store branch name BEFORE running agent (so _open_pr_only can find it)
        from agent import session as sess
        sess.set_meta(phone, "collab_branch", branch_name)

        # ── DETERMINISTIC PATH: if evidence has proposed_edits → show diff preview first ──
        # Convert ProposedEdit dataclass instances → plain dicts for downstream use
        _proposed_edits_raw = _evidence.proposed_edits if _evidence else []
        _proposed_edits = [
            {
                "file":      e.file,
                "old_value": e.old_value,
                "new_value": e.new_value,
                "reason":    getattr(e, "reason", ""),
                "repo":      getattr(e, "repo", None),
            }
            for e in _proposed_edits_raw
        ] if _proposed_edits_raw else []

        # Only use deterministic path if every edit has old_value that was verified
        _det_eligible = bool(_proposed_edits) and all(
            e.get("old_value") and e.get("new_value") and e.get("file")
            for e in _proposed_edits
        )

        if _det_eligible:
            print(f"[collaborate] showing DIFF PREVIEW for {len(_proposed_edits)} edits")
            from agent.diff_preview import preview_diff

            # Add repo to each edit based on project repos
            _repos = project.get("repos", {})
            for _edit in _proposed_edits:
                if not _edit.get("repo"):
                    if len(_repos) == 1:
                        _edit["repo"] = list(_repos.keys())[0]

            # Show diff preview and wait for user confirmation (✅/❌)
            _preview = await preview_diff(_proposed_edits, _repos)
            await wa_send(phone, _preview, channel=channel, chat_id=chat_id or phone)

            sess.set_meta(phone, "collab_stage", "awaiting_diff_confirm")
            sess.set_meta(phone, "collab_diff_edits", json.dumps(_proposed_edits))
            print("[collaborate] diff preview sent — waiting for user ✅/❌")
            return

        # ── Load pre-loaded CLAUDE.md context for execution ──
        from agent.core import load_project_context
        _repos = project.get("repos", {})
        _tenant_id = project.get("tenant_id")
        _preloaded_context = load_project_context(project_id, _repos, tenant_id=_tenant_id)
        _context_section = ""
        if _preloaded_context:
            _context_section = f"\n\n## 📚 Project Context\n{_preloaded_context}\n"
            print(f"[collaborate] Execution: Injected {len(_preloaded_context)} chars of CLAUDE.md context")

        combined_prompt = (
            f"{EXECUTE_SYSTEM_PROMPT.replace('BRANCH_NAME', branch_name)}\n\n"
            f"{_context_section}"
            f"=== Stage 1 Analysis ===\n{analysis_text}\n"
            f"=== Original Request ===\n{original_text}"
        )

        agent, tools, _ = build_agent(
            project_id=project_id,
            project=project,
            system_prompt_override=combined_prompt,
            no_pr=True,   # don't open PR automatically
        )

        result = await run_agent(
            agent=agent,
            tools=tools,
            system_prompt=combined_prompt,
            session_history=history,
            user_message=f"Execute the proposed fix on branch {branch_name}: {original_text}",
        )

        output = result if isinstance(result, str) else result.get("output", str(result))
        files_changed = [] if isinstance(result, str) else result.get("files_changed", [])

        # Detect LangGraph recursion message in execute output too
        _BAD_MSGS = ("sorry, need more steps", "need more steps to process",
                     "agent stopped due to", "max iterations")
        if any(m in output.lower() for m in _BAD_MSGS):
            from agent.errors import RecursionLimitError
            raise RecursionLimitError()

        # Store for PR confirmation
        sess.set_meta(phone, "collab_stage",        "awaiting_pr")
        sess.set_meta(phone, "collab_files",        json.dumps(files_changed))
        sess.set_meta(phone, "collab_execute_out",  output)

        files_block = ""
        if files_changed:
            files_block = "\n📝 *Modified files:*\n" + "\n".join(
                f"  • `{f}`" for f in files_changed[:8]
            ) + "\n\n"

        await wa_send(
            phone,
            f"✅ *Changes ready*\n\n"
            f"{files_block}"
            f"{output}\n\n"
            f"━━━━━━━━━━━━━━━\n"
            f"{t('collab_open_pr', lang)}",
            channel=channel,
            chat_id=chat_id or phone,
        )

    except Exception as e:
        err_code = _agent_errors.classify(e).code if hasattr(_agent_errors.classify(e), 'code') else "unknown"
        err_msg  = _agent_errors.user_message(err_code, lang)
        print(f"[collaborate] execute error: {e}")
        if task_id: _mark_task(task_id, "failed", str(e))
        await wa_send(phone, err_msg, channel=channel, chat_id=chat_id or phone)
