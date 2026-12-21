"""v2/hunter/runner.py — M0 wiring: build the real scan/triage/prove stages from
Squad's own components and drive the engine.

This is the ONE place that touches heavy infra (atlas, the LLM, the redgreen
worktree). The engine (engine.py) stays pure + injectable so it is unit-tested
without any of this. Everything here is best-effort and never raises into the
command — a broken stage returns an empty/safe result so a hunt degrades to
"0 proven" instead of crashing.

Status: M0 scaffold. The stage SHAPES are real (they call the exact Squad
helpers), but recall/FP tuning + PR-diff mode land in M0/M1 behind
hunter-cmd-enabled (default OFF). Wired but dark.
"""
from __future__ import annotations

from typing import Any

from cost.context import platform_attributed
from observability.logging import get_logger
from v2.hunter.engine import Candidate, run_hunt, summarize
from workspace.child_env import scrubbed_run as _scrubbed_run

_log = get_logger("squadcode.hunter.runner")

# Per-hunt wall-clock cost cap. Prove (model test-gen + 2 worktree runs, with a
# gen retry) is the expensive stage; this bounds a hunt's blast radius even if a
# candidate's model calls run long. Generous by default (≈5 candidates); tune via
# hunter-budget-s when the command goes live.
_HUNT_BUDGET_S = 600.0

_SCAN_SYS = (
    "You are a bug-hunting code SCANNER. RANK the TOP 5 functions in this code "
    "MOST LIKELY to contain a real logic or security bug (access-control, "
    "injection, IDOR, auth, falsy/None/zero, off-by-one, wrong operator, missing "
    "or inverted check, resource that a paired layer ignores). ALWAYS return "
    "EXACTLY the 5 most suspicious — ranked, most-suspicious first — even if you "
    "are not certain; this is localization, not a verdict. Put the function or "
    "method name in `symbol`. Return JSON "
    "{candidates:[{file,symbol,hypothesis,severity}]}."
)
_TRIAGE_SYS = (
    "You triage a suspected bug before an expensive PROOF stage that will "
    "red↔green-verify it. Decide only: is this PLAUSIBLY a real bug worth proving? "
    "Set plausible=false ONLY when you are CONFIDENT it is not a bug (safe by "
    "construction, or a pure style nit). When in ANY doubt, plausible=true — the "
    "proof stage is the real filter, so a false keep is cheap but a false refute "
    "permanently drops a real bug. Return JSON "
    "{plausible:bool, refute_votes:int, total_votes:int, reason:str}."
)


async def _llm_json(system: str, user: str, model: str = "") -> dict:
    """One structured JSON call; {} on any failure (never raises). `model` empty →
    the cheap validation tier via the routed chain; explicit `model` (e.g.
    'bedrock/us.anthropic.claude-sonnet-5', 'openai/grok-4.5') → a DIRECT litellm
    call, so the M0 benchmark can measure scan recall per model."""
    try:
        if model:
            import json  # noqa: PLC0415
            import re  # noqa: PLC0415

            import litellm  # noqa: PLC0415

            from claude_runner import _safe_temperature, model_out_limit  # noqa: PLC0415
            kwargs = {
                "model": model,
                "messages": [{"role": "system", "content": system},
                             {"role": "user", "content": user}],
                "temperature": _safe_temperature(model, 0.0),
                "max_tokens": model_out_limit(model),
            }
            try:
                from claude_runner import _glm_kwargs  # noqa: PLC0415
                kwargs.update(_glm_kwargs(model, model.split("/")[0], "classification"))
            except Exception as _ge:  # noqa: BLE001
                _log.debug("hunter_glm_kwargs_skip", error=str(_ge)[:80])
            resp = await litellm.acompletion(**kwargs)
            txt = (resp.choices[0].message.content or "")
            m = re.search(r"\{.*\}", txt, re.S)
            return json.loads(m.group(0)) if m else {}
        from claude_runner import _get_litellm_model, model_out_limit
        from v2.brain import _llm_structured_call
        _m, _ = _get_litellm_model("validation")
        r = _llm_structured_call(system_prompt=system, user_prompt=user,
                                 task_type="validation", max_tokens=model_out_limit(_m))
        return (r.get("parsed") or {}) if r.get("ok") else {}
    except Exception as e:  # noqa: BLE001
        _log.warning("hunter_llm_call_failed", model=model[:32], error=str(e)[:160])
        return {}


def _build_stages(*, repo_path: str, head_sha: str, parent_sha: str, diff: str):
    """Return (scan, triage, prove) async stages bound to this checkout."""

    async def scan():
        out = await _llm_json(_SCAN_SYS, f"DIFF/CODE:\n{diff[:24000]}")
        cands = []
        for c in (out.get("candidates") or [])[:25]:
            if isinstance(c, dict) and c.get("hypothesis"):
                cands.append(Candidate(
                    file=str(c.get("file") or ""), symbol=str(c.get("symbol") or ""),
                    hypothesis=str(c.get("hypothesis")),
                    severity=str(c.get("severity") or "medium")))
        return cands

    async def triage(cand: Candidate) -> dict:
        return await _llm_json(
            _TRIAGE_SYS,
            f"Candidate: {cand.symbol} in {cand.file}\nHypothesis: {cand.hypothesis}")

    async def prove(cand: Candidate) -> dict:
        # The PROOF stage IS behavioral_redgreen: generate a focused reproduction
        # and require red@parent → green@head. Only red→green is 'proven'.
        try:
            from v2.behavioral_redgreen import CONFIRMED, prove_red_green
            from v2.redgreen_generator import generate_focused_test
            proof = prove_red_green(
                repo_path=repo_path, head_sha=head_sha, parent_sha=parent_sha,
                todo=f"Reproduce the bug: {cand.hypothesis}",
                acceptance_criteria=[cand.hypothesis], diff=diff,
                generate_test=generate_focused_test,
                make_worktree=None, remove_worktree=None,
                worktree_branch="hunt", timeout_s=120)
            return {"proven": proof.verdict == CONFIRMED,
                    "verdict": "red_green" if proof.verdict == CONFIRMED else proof.verdict,
                    "detail": proof.test_path or proof.detail}
        except Exception as e:  # noqa: BLE001
            _log.warning("hunter_prove_stage_failed", error=str(e)[:160])
            return {"proven": False}

    return scan, triage, prove


async def run_pr_hunt(*, repo_full: str, token: str, pr_number: int,
                      scan_model: str = ""):
    """`/hunter pr <#>` — the validated diff-oriented mode (focused scan on the
    PR's changed functions = 87.5% recall in M0). Clone → scan changed functions
    → skeptical triage → PROVE: a focused correct-behavior test that is green@base
    but red@head means the PR introduced a real regression (green→red delta).
    Only proven regressions surface. Returns a HuntReport. Never raises."""
    import asyncio  # noqa: PLC0415
    import subprocess  # noqa: PLC0415
    import tempfile  # noqa: PLC0415

    import httpx  # noqa: PLC0415

    from v2.hunter.benchmark import pr_changed_functions
    from v2.hunter.engine import Candidate, HuntReport
    try:
        headers = {"Authorization": f"token {token}",
                   "Accept": "application/vnd.github+json"}
        async with httpx.AsyncClient(timeout=30) as c:
            pr = (await c.get(
                f"https://api.github.com/repos/{repo_full}/pulls/{pr_number}",
                headers=headers)).json()
        base_sha = (pr.get("base") or {}).get("sha") or ""
        head_sha = (pr.get("head") or {}).get("sha") or ""
        if not base_sha or not head_sha:
            _log.warning("hunter_pr_no_shas", repo=repo_full, pr=pr_number)
            return HuntReport()
        tmp = tempfile.mkdtemp(prefix="hunt_pr_")
        repo = f"{tmp}/repo"
        authed = f"https://x-access-token:{token}@github.com/{repo_full}"

        def _clone() -> None:
            _scrubbed_run(["git", "clone", "-q", authed, repo],
                           capture_output=True, timeout=300)
            _scrubbed_run(["git", "fetch", "-q", "origin", base_sha, head_sha],
                           cwd=repo, capture_output=True, timeout=120)
        await asyncio.to_thread(_clone)
        scan, triage, prove = _pr_stages(repo, base_sha, head_sha, scan_model,
                                         f"pr-{pr_number}", repo_full)
        return await run_hunt(scan=scan, triage=triage, prove=prove,
                              time_budget_s=_HUNT_BUDGET_S)
    except Exception as e:  # noqa: BLE001
        _log.warning("hunter_pr_failed", repo=repo_full, pr=pr_number, error=str(e)[:160])
        from v2.hunter.engine import HuntReport
        return HuntReport()


def _pr_stages(repo: str, base_sha: str, head_sha: str, scan_model: str,
               tag: str, label: str = ""):
    """The diff-oriented scan → triage → PROVE stages for a base..head range.
    Shared by run_pr_hunt (live PR) and run_pr_validate (reversed bugfix commit)."""
    import asyncio  # noqa: PLC0415

    from v2.hunter.benchmark import pr_changed_functions
    from v2.hunter.engine import Candidate

    _cnt = [0]  # unique worktree branch per candidate (avoid cross-prove collision)

    async def scan():
        code = await asyncio.to_thread(pr_changed_functions, repo, base_sha, head_sha)
        out = await _llm_json(_SCAN_SYS, code[:24000], model=scan_model)
        cands = [Candidate(file=str(c.get("file") or label),
                           symbol=str(c.get("symbol") or ""),
                           hypothesis=str(c.get("hypothesis") or ""),
                           severity=str(c.get("severity") or "medium"))
                 for c in (out.get("candidates") or [])
                 if isinstance(c, dict) and c.get("hypothesis")]
        _log.info("hunter_scan", tag=tag, n=len(cands),
                  symbols=[c.symbol for c in cands])
        return cands

    async def triage(cand: Candidate) -> dict:
        v = await _llm_json(
            _TRIAGE_SYS, f"{cand.symbol}: {cand.hypothesis}", model=scan_model)
        _log.info("hunter_triage", tag=tag, symbol=cand.symbol,
                  plausible=v.get("plausible"), refute=v.get("refute_votes"),
                  total=v.get("total_votes"))
        return v

    async def prove(cand: Candidate) -> dict:
        import subprocess  # noqa: PLC0415

        from v2.behavioral_redgreen import CONTRADICTORY, prove_red_green
        from v2.redgreen_generator import generate_focused_test
        _cnt[0] += 1
        branch = f"hunt-{tag}-{_cnt[0]}"

        def _logged_gen(prompt):
            # Test-gen MUST be a strong, code-grounded model. Measured 2026-07-30:
            # the fast "analysis" tier (deepseek-v4-pro) HALLUCINATES the target —
            # it wrote `from yourproject.terminal import ansi_style`, and for one
            # candidate tested `plotly` instead of the click repo under test →
            # import error → red@BOTH shas → never proves → recall ≈ 0. The proof
            # stage correctly refused (no false positive), but a weak gen kills the
            # whole point. So we keep the strong "execution" tier (sonnet-5), which
            # writes correct grounded tests (proven twice on click), and just retry
            # once on a transient litellm.Timeout. The per-hunt budget bounds cost.
            g = generate_focused_test(prompt, task_type="execution", timeout_s=120)
            if not (g and g.get("content")):
                g = generate_focused_test(prompt, task_type="execution", timeout_s=120)
                _log.info("hunter_gen_retry", tag=tag, symbol=cand.symbol,
                          ok=bool(g and g.get("content")))
            _log.info("hunter_gen_test", tag=tag, symbol=cand.symbol,
                      path=(g or {}).get("path"),
                      content_len=len((g or {}).get("content") or ""))
            return g

        def _run():
            # prove_red_green builds its worktree from repo HEAD and calls that
            # the "new" (head) side, then checks out parent_sha for the "old"
            # side. So repo HEAD MUST be head_sha first, or the new side runs the
            # wrong code. (scan/pr_changed_functions may have left repo elsewhere.)
            _scrubbed_run(["git", "checkout", "--quiet", head_sha], cwd=repo,
                           capture_output=True, timeout=60)
            return prove_red_green(
                repo_path=repo, head_sha=head_sha, parent_sha=base_sha,
                todo=("Write a focused test asserting the CORRECT behavior for "
                      f"this change; the suspected bug: {cand.hypothesis}"),
                acceptance_criteria=[cand.hypothesis], diff="",
                generate_test=_logged_gen,
                detect=_hunt_detect, run_test=_hunt_run_test,
                make_worktree=_rg_make_worktree, remove_worktree=_rg_remove_worktree,
                worktree_branch=branch, timeout_s=120)

        p = await asyncio.to_thread(_run)
        _log.info("hunter_prove", tag=tag, symbol=cand.symbol, verdict=p.verdict,
                  old_passed=p.old_passed, new_passed=p.new_passed,
                  test=(p.test_path or "")[-48:], detail=(p.detail or "")[:60])
        # green@base → red@head = the change introduced a proven regression.
        return {"proven": p.verdict == CONTRADICTORY,
                "verdict": "green_red" if p.verdict == CONTRADICTORY else p.verdict,
                "detail": p.test_path or p.detail}

    return scan, triage, prove


@platform_attributed("hunter_benchmark")
async def run_pr_validate(scan_model: str = "bedrock/us.anthropic.claude-sonnet-5",
                          base: str = "07c909f", head: str = "07c909f^") -> dict:
    """VALIDATION of the full /hunter pr pipeline on a REVERSED click bugfix
    commit: base = the FIX (good), head = its parent (buggy) → a regression PR.
    The prove must fire green@base → red@head. Logs `hunter_pr_validate_done`."""
    import asyncio  # noqa: PLC0415
    import subprocess  # noqa: PLC0415
    import tempfile  # noqa: PLC0415

    from v2.hunter.engine import run_hunt
    try:
        tmp = tempfile.mkdtemp(prefix="hunt_prv_")
        repo = f"{tmp}/click"
        await asyncio.to_thread(lambda: _scrubbed_run(
            ["git", "clone", "--depth", "300", "-q",
             "https://github.com/pallets/click", repo], capture_output=True, timeout=300))
        base_sha = _scrubbed_run(["git", "rev-parse", base], cwd=repo,
                                  capture_output=True, text=True).stdout.strip()
        head_sha = _scrubbed_run(["git", "rev-parse", head], cwd=repo,
                                  capture_output=True, text=True).stdout.strip()
        scan, triage, prove = _pr_stages(repo, base_sha, head_sha, scan_model,
                                         "validate", "pallets/click")
        rep = await run_hunt(scan=scan, triage=triage, prove=prove,
                             time_budget_s=_HUNT_BUDGET_S)
        _log.info("hunter_pr_validate_done", base=base, head=head,
                  scan_model=scan_model, proven=len(rep.findings),
                  scanned=rep.scanned, triaged_out=rep.triaged_out,
                  unproven=rep.unproven, errors=rep.errors,
                  findings=[{"symbol": f.candidate.symbol, "proof": f.proof[:80]}
                            for f in rep.findings])
        return {"proven": len(rep.findings), "summary": summarize(rep)}
    except Exception as e:  # noqa: BLE001
        _log.warning("hunter_pr_validate_crashed", error=str(e)[:200])
        return {"error": str(e)[:200]}


def _rg_make_worktree(repo_path: str, branch: str):
    """prove_red_green's make_worktree CONTRACT: (repo_path, branch) → (ok, wt).
    Builds the worktree at the repo's current HEAD (the caller pins HEAD to
    head_sha first). Pre-cleans any stale worktree/branch so a re-run — or a
    prior candidate that reused the tag — never collides. (The earlier 3-arg
    string-returning version silently TypeError'd on every prove → None/None
    inconclusive; that was the whole '0 proven' wall, not an env problem.)"""
    import subprocess  # noqa: PLC0415
    wt = f"{repo_path}_wt_{branch}"
    _scrubbed_run(["git", "worktree", "remove", "--force", wt],
                   cwd=repo_path, capture_output=True, timeout=60)
    _scrubbed_run(["git", "branch", "-D", branch],
                   cwd=repo_path, capture_output=True, timeout=30)
    r = _scrubbed_run(["git", "worktree", "add", "--force", "-b", branch, wt, "HEAD"],
                       cwd=repo_path, capture_output=True, text=True, timeout=60)
    if r.returncode != 0:
        _log.warning("hunter_wt_add_failed", branch=branch, err=(r.stderr or "")[:120])
        return (False, (r.stderr or "")[:120])
    return (True, wt)


def _rg_remove_worktree(repo_path: str, wt: str) -> bool:
    import subprocess  # noqa: PLC0415
    try:
        _scrubbed_run(["git", "worktree", "remove", "--force", wt],
                       cwd=repo_path, capture_output=True, timeout=60)
        return True
    except Exception as _e:  # noqa: BLE001
        _log.debug("hunter_wt_remove_failed", error=str(_e)[:80])
        return False


def _hunt_detect(repo_path: str, project: dict | None = None) -> dict:
    """Framework detection for the proof. Reuse the real detector for the
    framework NAME (it steers the generated test's shape), but ALWAYS hand back
    a non-empty test_cmd so prove_red_green proceeds — `_hunt_run_test` overrides
    the actual execution to run only the generated test with src on PYTHONPATH."""
    fw = "pytest"
    try:
        from agent.ci.ratchet import detect_test_command  # noqa: PLC0415
        d = detect_test_command(repo_path, project) or {}
        fw = (d.get("framework") or "pytest")
    except Exception as e:  # noqa: BLE001
        _log.debug("hunter_detect_fallback", error=str(e)[:80])
    return {"framework": fw, "test_cmd": "pytest"}


def _hunt_run_test(cwd: str, command: str, timeout: int = 120):
    """Run ONLY the generated (untracked) test file(s), with the checkout's own
    `src` on PYTHONPATH so `import <pkg>` resolves to THIS sha's code (never an
    installed copy — that would erase the red↔green delta). Delegates execution
    to the shared `run_local_test` (builder sandbox on /workspaces, else local).
    A whole-suite run is deliberately avoided: an unrelated env-flaky test at the
    base sha would make old_passed=False and silently kill a real proof."""
    import subprocess  # noqa: PLC0415

    from agent.ci.ratchet import run_local_test  # noqa: PLC0415

    class _NoTest:  # nothing generated → passed=None → INCONCLUSIVE-safe
        passed = None
    try:
        q = _scrubbed_run(["git", "ls-files", "--others", "--exclude-standard"],
                           cwd=cwd, capture_output=True, text=True, timeout=30)
    except Exception as e:  # noqa: BLE001
        _log.debug("hunter_lsfiles_failed", error=str(e)[:80])
        return _NoTest()
    tests = [f for f in q.stdout.split() if f.endswith(".py")]
    if not tests:
        return _NoTest()
    # The production runtime image ships prod deps only — `pytest` is NOT
    # importable there (`python -m pytest` → "No module named pytest"), which
    # made a PERFECT generated test go red at BOTH shas (no delta). Bootstrap it
    # once (cheap no-op import check after the first install), then run only the
    # generated test with the checkout's own src on PYTHONPATH.
    cmd = ('python -c "import pytest" 2>/dev/null || pip install -q pytest >/dev/null 2>&1; '
           'PYTHONPATH="src:.:${PYTHONPATH}" python -m pytest -q '
           + " ".join(tests))
    res = run_local_test(cwd, cmd, timeout=timeout)
    if not getattr(res, "passed", None):
        # WHY a side went red — the single most useful hunt diagnostic. A red
        # BASE side means the generated test is wrong/over-broad (kills the delta).
        _log.info("hunter_test_run", files=tests, passed=getattr(res, "passed", None),
                  err=(getattr(res, "error_output", "") or "")[-700:])
    return res


async def run_hunt_for_target(*, target, ctx, projects: list, channel: str,
                              chat_id: str, phone: str, wa_send, **_: Any) -> None:
    """Entry from the `/hunter` command. PR mode is the validated path (diff-
    oriented). Repo/whole-tree hunt still awaits atlas localization. Best-effort;
    reports back via wa_send. Never raises."""
    try:
        if getattr(target, "mode", "") == "pr" and target.pr_number:
            from api.github_app import get_token_for_tenant
            project = projects[0] if projects else {}
            repo_full = _repo_full_from_project(project)
            token = await get_token_for_tenant(ctx.tenant_id, repo_full) or ""
            if not repo_full or not token:
                await wa_send(phone or chat_id,
                              "⚠️ ما قدرت أوصل للريبو — تأكد إنو GitHub موصول. "
                              "— Couldn't reach the repo (check the GitHub connection).",
                              channel, chat_id)
                return
            await wa_send(phone or chat_id,
                          f"🎯 Hunting PR #{target.pr_number} — proven regressions only…",
                          channel, chat_id)
            rep = await run_pr_hunt(repo_full=repo_full, token=token,
                                    pr_number=target.pr_number)
            from v2.hunter.engine import summarize
            await wa_send(phone or chat_id, summarize(rep), channel, chat_id)
            return
        # whole-repo static hunt: awaits atlas localization (M0 showed cold scan
        # tops out ~25%; the diff-oriented path above is the shippable one).
        await wa_send(
            phone or chat_id,
            "🎯 Whole-repo hunt needs atlas localization (coming). For now use "
            "`/hunter pr <#>` — that's the proven path. — استخدم /hunter pr <رقم>.",
            channel, chat_id)
        _log.info("hunter_target_pending", mode=getattr(target, "mode", "?"))
    except Exception as e:  # noqa: BLE001
        _log.warning("hunter_runner_failed", error=str(e)[:160])


def _repo_full_from_project(project: dict) -> str:
    repos = (project or {}).get("repos") or {}
    raw = next(iter(repos.values()), "") if repos else ""
    if isinstance(raw, dict):
        raw = raw.get("url", "") or ""
    rf = str(raw or "").strip()
    if rf.startswith("git@github.com:"):
        rf = rf[len("git@github.com:"):]
    elif "github.com/" in rf:
        rf = rf.split("github.com/", 1)[1]
    return (rf[:-4] if rf.endswith(".git") else rf).strip("/")


# ── M0 measurement (runs on Squad infra, Squad models) ───────────────────────

def _bench_scan_case(model: str = "", focused: bool = False):
    """Return an async scan_case(repo, sha) bound to `model`. `focused=True` scans
    ONLY the ground-truth functions (detection-ceiling: given perfect
    localization, can the scan spot the bug?); else scans the whole changed
    file(s) cold (the real-hunt setting). Isolates localization vs detection."""
    async def _case(repo: str, sha: str) -> list:
        import asyncio  # noqa: PLC0415
        import subprocess  # noqa: PLC0415

        from v2.hunter.benchmark import focused_source, ground_truth_symbols

        def _read_code() -> str:
            _scrubbed_run(["git", "checkout", "-q", f"{sha}^"], cwd=repo,
                           capture_output=True, timeout=60)
            if focused:
                return focused_source(repo, sha, ground_truth_symbols(repo, sha))
            names = _scrubbed_run(
                ["git", "show", sha, "--name-only", "--pretty=format:", "--", "src"],
                cwd=repo, capture_output=True, text=True, timeout=60).stdout
            code = ""
            for f in [x for x in names.splitlines() if x.endswith(".py")][:3]:
                try:
                    with open(f"{repo}/{f}", encoding="utf-8") as fh:
                        code += f"\n# FILE: {f}\n" + fh.read()[:8000]
                except Exception as _e:  # noqa: BLE001
                    _log.debug("bench_read_skip", file=f, error=str(_e)[:80])
            return code

        code = await asyncio.to_thread(_read_code)
        out = await _llm_json(_SCAN_SYS, code[:24000], model=model)
        return [str(c.get("symbol") or "") for c in (out.get("candidates") or [])
                if isinstance(c, dict) and c.get("symbol")]
    return _case


@platform_attributed("hunter_benchmark")
async def run_click_benchmark(scan_model: str = "", focused: bool = False) -> dict:
    """M0: clone pallets/click, scan the curated bugfix commits with `scan_model`
    (empty → validation tier), score recall/FP. `focused=True` → detection-ceiling
    (scan only the ground-truth functions). Logs `hunter_benchmark_done` (read via
    CloudWatch). Never raises."""
    import asyncio  # noqa: PLC0415
    import subprocess  # noqa: PLC0415
    import tempfile  # noqa: PLC0415

    from v2.hunter.benchmark import CLICK_SEED_COMMITS, run_benchmark
    try:
        tmp = tempfile.mkdtemp(prefix="hunt_bench_")
        repo = f"{tmp}/click"
        await asyncio.to_thread(lambda: _scrubbed_run(
            ["git", "clone", "--depth", "300", "-q",
             "https://github.com/pallets/click", repo],
            capture_output=True, timeout=300))
        res = await run_benchmark(repo, CLICK_SEED_COMMITS,
                                  _bench_scan_case(scan_model, focused))
        _log.info("hunter_benchmark_done", scan_model=scan_model or "validation",
                  focused=focused,
                  n=res.n, recall=round(res.recall, 3),
                  fp_symbols=res.fp_symbols, skipped=res.skipped,
                  cases=[{"sha": c["sha"], "hit": c["hit"], "truth": c["truth"],
                          "scanned": c["scanned"][:6]} for c in res.cases])
        return {"scan_model": scan_model or "validation", "n": res.n,
                "recall": res.recall, "fp_symbols": res.fp_symbols,
                "skipped": res.skipped, "cases": res.cases}
    except Exception as e:  # noqa: BLE001
        _log.warning("hunter_benchmark_crashed", error=str(e)[:200])
        return {"error": str(e)[:200]}
