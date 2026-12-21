"""v2/agents/diagnosis/agent.py — symptom-anchored static localization.

Step 2 of the bug-diagnosis pass. Given a FailureSignal (step 1), run a
SMALL, hypothesis-driven tool loop over the EXISTING read-only code tools
(atlas_lookup / search_codebase / read_file / find_usages) to find the
exact point where actual behaviour diverges from expected — then emit a
structured RootCause.

This is NOT breadth-first cataloguing (that's discovery's job, and it
over-scopes on bugs — the coupon incident). It is the trace a human runs:

    anchor on the symptom  →  find the code that produces it  →
    read that code  →  name the branch/field/return that yields the
    wrong result.

For the coupon incident: anchor on `"No Details"` + `POST /v1/coupon/…`
→ search for the coupon-apply handler → read `applyCoupon` → see it
checks `coupon.reason == BundleOffer` while the type is written to
`coupon.category` → RootCause at the READ site.

Design:
  * Tool loop is bounded by a SMALL budget (SQ_DIAGNOSIS_TOOL_BUDGET,
    default 10) and a hard round cap — a fraction of discovery's 20+.
    A confident localization needs a handful of targeted reads, not a
    catalogue.
  * Reuses DiscoveryToolGateway for safe per-project dispatch + budget
    accounting — no reimplementation of tool routing.
  * The model localizes by calling `submit_root_cause` (a strict-schema
    terminal tool). If it never does, or emits junk, we return None →
    no root_cause → the pipeline is unaffected.
  * Never raises into the caller.

v1 is STATIC only: it localizes from the provided signal + code reads,
never executes customer code. `reproduce()` is the single extension seam
for a later "actually run it" layer (see its docstring).
"""
from __future__ import annotations

import json
import os
import time
from typing import Any, Optional

from observability.logging import get_logger
from workspace.child_env import scrubbed_run as _scrubbed_run

from .models import FailureSignal, RootCause

_log = get_logger("squadcode.diagnosis.agent")

# Chain depth for provider-failure fallback (primary + 3, matches discovery).
_PROVIDER_MAX_ATTEMPTS = 4

# A SMALL budget on purpose — localization is targeted, not exhaustive.
# ~a quarter of discovery's, so a bug pass can never turn into a second
# breadth-first crawl.
TOOL_BUDGET = int(os.getenv("SQ_DIAGNOSIS_TOOL_BUDGET", "10") or "10")
MAX_ROUNDS = int(os.getenv("SQ_DIAGNOSIS_MAX_ROUNDS", "14") or "14")


def _max_rounds() -> int:
    """Live per-stage round cap (ops-tunable via v2/stage_rounds); falls
    back to the module default when no ops flag is set. Call-time read."""
    try:
        from v2 import stage_rounds
        v = stage_rounds.get("diagnosis")
        return v if v is not None else MAX_ROUNDS
    except Exception:
        return MAX_ROUNDS
DEADLINE_SECONDS = float(
    os.getenv("SQ_DIAGNOSIS_DEADLINE_SECONDS", "120") or "120"
)

_SUBMIT_TOOL_NAME = "submit_root_cause"

# Strict-schema terminal tool. The model calls this exactly once, when it
# has localized the divergence. Kept minimal so a reasoning model fills it
# reliably.
_SUBMIT_ROOT_CAUSE_TOOL: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": _SUBMIT_TOOL_NAME,
        "description": (
            "Call this ONCE when you have localized the defect to a "
            "specific code location. If you cannot localize it "
            "confidently, DO NOT call this — end without a report."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "file": {
                    "type": "string",
                    "description": "Repo-relative path of the divergence site.",
                },
                "line": {
                    "type": "integer",
                    "description": "1-indexed line of the divergence (0 if unknown).",
                },
                "symbol": {
                    "type": "string",
                    "description": "Enclosing function/method/class name.",
                },
                "project_id": {
                    "type": "string",
                    "description": "Workspace project id owning the file.",
                },
                "divergence": {
                    "type": "string",
                    "description": (
                        "ONE line: what is wrong here — the branch/condition/"
                        "field/return that yields the reported symptom "
                        "(e.g. 'reads coupon.reason but the type is stored in "
                        "coupon.category')."
                    ),
                },
                "minimal_fix_target": {
                    "type": "string",
                    "description": (
                        "The SMALLEST change that fixes it, at this location "
                        "(e.g. 'read coupon.category instead of coupon.reason')."
                    ),
                },
                "confidence": {
                    "type": "number",
                    "description": (
                        "0.0-1.0 — how sure you are THIS is the root cause, "
                        "grounded in code you actually read."
                    ),
                },
                "evidence": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "file:line references you read that prove it.",
                },
            },
            "required": ["file", "divergence", "confidence"],
        },
    },
}


def _build_system_prompt(signal: FailureSignal, discovery_summary: str) -> str:
    lines = [
        "You are a BUG LOCALIZER. Your ONLY job is to find the EXACT code "
        "location where actual behaviour diverges from expected — the "
        "root cause of one reported failure. You do NOT propose a broad "
        "plan, you do NOT catalogue components, you do NOT design a "
        "feature. Localize the defect and stop.",
        "",
        "METHOD (a focused trace, not a survey):",
        "  1. Anchor on the FAILURE SIGNAL below.",
        "  2. Find the code path that PRODUCES that signal (the handler for "
        "the endpoint, the code that emits the error string, the frame in "
        "the stack). Use atlas_lookup / search_codebase first to find it, "
        "then read_file to inspect it.",
        "  3. Follow the path to the exact branch/condition/field/return "
        "where the WRONG result is produced. Read the enclosing function.",
        "  4. Watch specifically for MISMATCHES: a value written to field A "
        "but read from field B; a check against the wrong enum/constant; an "
        "off-by-one; a swallowed exception; a wrong comparison operator.",
        "  5. When you have found the divergence and can point to it in code "
        "you actually read, call submit_root_cause EXACTLY ONCE.",
        "",
        "BUDGET: you have a SMALL number of tool calls. Spend them on the "
        "path to the symptom — do not wander. If you cannot localize the "
        "defect confidently within budget, DO NOT call submit_root_cause "
        "(a wrong guess is worse than none).",
    ]
    if discovery_summary:
        lines += [
            "",
            "DISCOVERY CONTEXT (already-gathered grounding — use it to skip "
            "re-finding files, but your job is to LOCALIZE, not re-survey):",
            discovery_summary[:1500],
        ]
    return "\n".join(lines)


def _build_user_prompt(signal: FailureSignal, message: str) -> str:
    return "\n".join([
        "FAILURE SIGNAL (the anchor — start here):",
        f"  {signal.anchor_summary() or '(sparse — see raw report)'}",
        "",
        "Structured signal:",
        json.dumps(signal.to_dict(), ensure_ascii=False, indent=2),
        "",
        "RAW BUG REPORT (customer's words):",
        (message or "").strip()[:2000],
        "",
        "Localize the divergence now. Query for the code that produces this "
        "signal, read it, and find the exact line where the wrong result is "
        "produced.",
    ])


class DiagnosisAgent:
    """Runs the bounded localization loop. `diagnose()` returns a
    RootCause or None. Never raises."""

    def __init__(
        self,
        *,
        signal: FailureSignal,
        message: str,
        projects: list[dict[str, Any]],
        github_token: str = "",
        discovery_summary: str = "",
        tool_budget: Optional[int] = None,
    ) -> None:
        self.signal = signal
        self.message = message or ""
        self.raw_projects = projects or []
        self.github_token = github_token or ""
        self.discovery_summary = discovery_summary or ""
        self.tool_budget = max(1, int(tool_budget or TOOL_BUDGET))
        self._t_start = 0.0
        # Closing prose when the model ends WITHOUT submit_root_cause (e.g.
        # "no code defect — deliberate fail-safe"); "" when it said UNLOCALIZED.
        self.conclusion_text = ""

    async def diagnose(self) -> Optional[RootCause]:
        try:
            return await self._run_inner()
        except Exception as e:  # noqa: BLE001
            _log.warning(
                "diagnosis.agent_failed",
                error=f"{type(e).__name__}: {str(e)[:200]}",
            )
            return None

    async def _run_inner(self) -> Optional[RootCause]:
        # Late, heavy imports — mirror discovery so app-start stays light.
        import litellm

        from agent.tools.local_tools import build_local_tools
        from claude_runner import _get_litellm_model, _safe_temperature
        from contracts.model_limits import model_out_limit
        from cost import context as _cost_ctx
        from cost.explicit_charge import charge_completion, mark_skip_hook_charge
        from v2.agents.discovery.agent import DiscoveryAgent
        from v2.agents.discovery.models import (
            DiscoverySessionState,
            WorkspaceProject,
        )
        from v2.agents.discovery.tool_gateway import DiscoveryToolGateway

        litellm.suppress_debug_info = True
        self._t_start = time.monotonic()

        projects = [WorkspaceProject.from_raw(p) for p in self.raw_projects]
        projects = [p for p in projects if p.id]
        if not projects:
            _log.info("diagnosis.no_projects")
            return None

        # Reuse discovery's tool-build path VERBATIM (per-project read
        # tools + workspace atlas tools) so the same closures + dispatch
        # rules apply. We borrow DiscoveryAgent._build_tools rather than
        # copy it — one source of truth for how tools are wired.
        tenant_id = ""
        for p in projects:
            if p.tenant_id:
                tenant_id = p.tenant_id
                break
        borrow = DiscoveryAgent(
            message=self.message,
            projects=self.raw_projects,
            language="en",
            github_token=self.github_token,
        )
        tools = borrow._build_tools(build_local_tools)
        project_tools = getattr(borrow, "_project_tools", {})
        litellm_tools = DiscoveryAgent._to_openai_tools(list({
            getattr(t, "name", ""): t for t in tools
            if getattr(t, "name", "")
        }.values()))
        litellm_tools = list(litellm_tools) + [_SUBMIT_ROOT_CAUSE_TOOL]

        project_default_repos: dict[str, str] = {}
        for p in projects:
            aliases = list(p.repos.keys()) if isinstance(p.repos, dict) else []
            if len(aliases) == 1:
                project_default_repos[p.id] = aliases[0]

        state = DiscoverySessionState(
            workspace_projects=projects,
            language="en",
            tool_budget=self.tool_budget,
        )
        gateway = DiscoveryToolGateway(
            tools=tools,
            state=state,
            project_default_repos=project_default_repos,
            project_tools=project_tools,
        )

        model, provider = _get_litellm_model("analysis")
        messages: list[dict[str, Any]] = [
            {
                "role": "system",
                "content": _build_system_prompt(self.signal, self.discovery_summary),
            },
            {
                "role": "user",
                "content": _build_user_prompt(self.signal, self.message),
            },
        ]

        _log.info(
            "diagnosis.start",
            model=model, provider=provider,
            anchor=self.signal.anchor_summary()[:200],
            tool_budget=self.tool_budget,
            projects=[p.id[:20] for p in projects],
        )

        captured: dict[str, Any] = {}

        for round_idx in range(_max_rounds()):
            if time.monotonic() - self._t_start > DEADLINE_SECONDS:
                _log.info("diagnosis.deadline", round=round_idx)
                break

            # Force the terminal tool once budget is spent — the model
            # either localizes now or we walk away empty.
            budget_spent = state.remaining_tool_calls <= 0
            kwargs: dict[str, Any] = {
                "model": model,
                "messages": messages,
                "tools": litellm_tools,
                "tool_choice": "auto",
                "temperature": _safe_temperature(model, 0.0),
                "max_tokens": model_out_limit(model),
                "timeout": 120,
            }
            if budget_spent:
                # No more exploration — steer to submit-or-quit. We keep
                # tool_choice=auto (the model may legitimately decide it
                # can't localize and emit nothing).
                messages.append({
                    "role": "user",
                    "content": (
                        "Tool budget is spent. If — and ONLY if — you have "
                        "localized the divergence in code you read, call "
                        "submit_root_cause now. Otherwise reply with the "
                        "single word: UNLOCALIZED."
                    ),
                })

            # 2026-10-20: provider billing/quota/auth/rate errors walk the
            # 'analysis' chain (sticky for later rounds) instead of killing
            # the pass.
            from v2.llm_provider_errors import (  # noqa: PLC0415
                classify_provider_error,
                next_model_after_failure,
            )
            resp = None
            _tried: set = set()
            for _attempt in range(_PROVIDER_MAX_ATTEMPTS):
                _tried.add((model, provider))
                try:
                    with _cost_ctx.scope(stage="diagnosis", tenant_id=tenant_id or None):
                        mark_skip_hook_charge(kwargs)
                        _t0 = time.perf_counter()
                        resp = await litellm.acompletion(**kwargs)
                        charge_completion(
                            kwargs=kwargs, resp=resp,
                            latency_ms=int((time.perf_counter() - _t0) * 1000),
                        )
                    break
                except Exception as e:  # noqa: BLE001
                    _kind = classify_provider_error(e)
                    _nxt = ("", "")
                    if _kind and _attempt + 1 < _PROVIDER_MAX_ATTEMPTS:
                        _nxt = next_model_after_failure(
                            model, provider, "analysis", kind=_kind,
                            tried=_tried,
                        )
                    if not _nxt[0]:
                        _log.warning(
                            "diagnosis.llm_call_failed",
                            round=round_idx, provider_kind=_kind or "",
                            error=f"{type(e).__name__}: {str(e)[:200]}",
                        )
                        return None
                    _log.warning(
                        "diagnosis.llm_fallback",
                        round=round_idx, kind=_kind,
                        from_model=model, to_model=_nxt[0],
                        error=str(e)[:160],
                    )
                    model, provider = _nxt
                    kwargs["model"] = model
                    kwargs["temperature"] = _safe_temperature(model, 0.0)
                    kwargs["max_tokens"] = model_out_limit(model)
            if resp is None:
                return None

            choice = resp.choices[0]
            msg = choice.message
            messages.append(msg.model_dump())
            tool_calls = list(getattr(msg, "tool_calls", None) or [])
            content_text = (msg.content or "").strip()

            _log.info(
                "diagnosis.round",
                round=round_idx,
                tool_calls=[c.function.name for c in tool_calls][:10],
                budget_used=state.tool_calls_made,
                budget_total=state.tool_budget,
                content_len=len(content_text),
            )

            if not tool_calls:
                # No tools and no submit → the model gave prose. If it
                # said UNLOCALIZED (or anything without a report), we walk.
                _log.info("diagnosis.no_localization", round=round_idx)
                if content_text and content_text.upper().strip(" .") != "UNLOCALIZED":
                    self.conclusion_text = content_text[:2000]
                return None

            # Intercept the terminal submit tool BEFORE routing to the
            # gateway (the gateway only knows read-only tools).
            submit_call = next(
                (c for c in tool_calls if c.function.name == _SUBMIT_TOOL_NAME),
                None,
            )
            if submit_call is not None:
                try:
                    captured = json.loads(submit_call.function.arguments or "{}")
                except (ValueError, TypeError) as e:
                    _log.warning(
                        "diagnosis.submit_args_unparseable",
                        round=round_idx, error=f"{type(e).__name__}",
                    )
                    captured = {}
                _log.info(
                    "diagnosis.submitted",
                    round=round_idx,
                    file=str(captured.get("file") or "")[:200],
                    confidence=captured.get("confidence"),
                )
                break

            # Route read-only tool calls through the gateway (budget +
            # per-project dispatch handled there). Feed results back.
            tool_messages = await gateway.run_batch(tool_calls)
            messages.extend(tool_messages)

        rc = RootCause.from_dict(captured)
        if rc is None:
            return None
        rc.evidence = rc.evidence or [
            f for f in self.signal.stack_frames[:3]
        ]
        _log.info(
            "diagnosis.root_cause",
            file=rc.file[:200], line=rc.line, symbol=rc.symbol[:80],
            confidence=rc.confidence,
            divergence=rc.divergence[:200],
        )
        return rc


def reproduce(
    signal: FailureSignal,
    root_cause: RootCause,
    *,
    projects: Optional[list] = None,
    github_token: str = "",
    tenant_id: str = "",
    clone: Optional[Any] = None,
    generate_test: Optional[Any] = None,
    run_probe: Optional[Any] = None,
) -> Optional[bool]:
    """"ACTUALLY RUN IT" (S1). Generate a focused CORRECT-behaviour test from the
    (signal, root_cause) and run it against the CURRENT code. A test that FAILS
    (red) means the reported symptom REPRODUCES → the static localization is
    CONFIRMED. Passing (green) → the symptom does NOT reproduce here → the
    localization is suspect.

    Returns True = reproduced (confirmed) · False = did not reproduce · None =
    not attempted (flag off) OR infra/gen unavailable. GATED (reproduce_enabled,
    default OFF) and NEVER raises — so the pipeline is byte-for-byte unchanged
    until we flip it on. The clone / generate / run steps are INJECTABLE so the
    core verdict logic is unit-tested without a repo; the defaults reuse the
    bug-hunter's proven redgreen machinery.

    Only the LOGIC/behavioural bug class is reproducible by a test; the runtime/
    deployment class (SCORM cross-origin) needs the S3 topology reproducer."""
    try:
        repo = (clone or _default_clone)(
            root_cause.project_id, projects or [], github_token)
        if not repo:
            _log.info("diagnosis.reproduce_no_checkout", project=root_cause.project_id[:20])
            return None
        gen = (generate_test or _default_generate)(signal, root_cause, repo)
        if not gen or not gen.get("content"):
            _log.info("diagnosis.reproduce_no_test")
            return None
        passed = (run_probe or _default_run_probe)(repo, gen)  # True|False|None
        if passed is None:
            return None
        # a CORRECT-behaviour test that FAILS reproduces the reported bug
        return bool(passed is False)
    except Exception as e:  # noqa: BLE001
        _log.warning("diagnosis.reproduce_failed", error=f"{type(e).__name__}: {str(e)[:160]}")
        return None


def _default_clone(project_id: str, projects: list, github_token: str) -> str:
    """Clone the root-cause project to a temp checkout (diagnosis runs BEFORE a
    spec exists, so there is no workspace_pool spec_id yet — mirror the hunter's
    clone-to-temp). Returns the repo path, or '' on any failure."""
    import tempfile  # noqa: PLC0415
    proj = next((p for p in projects if (p or {}).get("id") == project_id),
                (projects[0] if projects else {}))
    from v2.hunter.runner import _repo_full_from_project  # noqa: PLC0415
    repo_full = _repo_full_from_project(proj or {})
    if not repo_full or not github_token:
        return ""
    tmp = tempfile.mkdtemp(prefix="diag_repro_")
    repo = f"{tmp}/repo"
    authed = f"https://x-access-token:{github_token}@github.com/{repo_full}"
    r = _scrubbed_run(["git", "clone", "--depth", "1", "-q", authed, repo],
                       capture_output=True, timeout=300)
    return repo if r.returncode == 0 else ""


def _default_generate(signal: FailureSignal, root_cause: RootCause, repo: str) -> dict:
    """A focused CORRECT-behaviour test from the localized divergence + symptom."""
    from v2.redgreen_generator import generate_focused_test  # noqa: PLC0415
    sig = signal.to_dict() if hasattr(signal, "to_dict") else {}
    prompt = (
        "Write ONE focused test that asserts the CORRECT expected behaviour for "
        "this reported bug. It should FAIL on the current code (reproducing the "
        f"symptom).\nSymptom/signal: {sig}\n"
        f"Localized divergence: {root_cause.divergence}\n"
        f"Location: {root_cause.file}:{root_cause.line} ({root_cause.symbol})")
    return generate_focused_test(prompt) or {}


def _default_run_probe(repo: str, gen: dict) -> Optional[bool]:
    """Run the generated test at the checkout's HEAD; True=pass, False=fail,
    None=couldn't run. Reuses the bug-hunter's env-bootstrapping runner."""
    import os as _os  # noqa: PLC0415

    from v2.hunter.runner import _hunt_run_test  # noqa: PLC0415
    rel = str(gen.get("path") or "test_diag_repro.py").lstrip("/")
    abs_path = _os.path.join(repo, rel)
    _os.makedirs(_os.path.dirname(abs_path) or repo, exist_ok=True)
    with open(abs_path, "w", encoding="utf-8") as f:
        f.write(str(gen.get("content") or ""))
    res = _hunt_run_test(repo, "pytest", timeout=120)
    return getattr(res, "passed", None)
