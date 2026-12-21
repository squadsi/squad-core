"""v2/build_proof.py — Squad builds every PR itself, whatever a workspace's build-check toggle or the repo's CI says
(sq-pr-quality, owner 2026-11-22).

Studyportal#259 went to the owner as a draft with «there is no proof the code builds: Squad's build check is off for
this project, and the repository's CI does not run for pull requests into main». Both facts are Squad's problem, not
the owner's: the per-workspace toggle (projects/tenants settings.preflight_enabled = false for Example + Acme)
only ever meant «don't block my PRs on your build»; it never meant «hand me unbuilt code».

build-proof-always (default on, all tenants; "off" = the toggle decides as before):
  * finalize (spec_pipeline_v2._finalize_one_project): a project whose build check is off is still built in Squad's
    sandbox (the same preflight: install + build + self-heal up to 3 rounds, OOM retry / offload). The verdict goes
    to the success gate as build evidence (green → the PR may leave draft without CI). PROOF MODE never stops the
    push / PR (that is what the toggle promised): a red or un-settable build keeps the PR a draft with an honest line.
  * prove_pr(): the same build for an ALREADY OPEN PR at its current head (the operator re-verify / reverify()).
  * reverify(): build proof for every open PR of a request + quiet re-gate + the journey check with self-repair
    (v2/journey/self_repair.py), quietly (no message to the requester), PRs follow pr_ready_gate (ready or draft+why).
Never raises.
"""
from __future__ import annotations

from typing import Any, Callable, Optional

from observability.logging import get_logger

log = get_logger("squadcode.build_proof")

_OFF = ("0", "off", "false", "no")


def always(tenant_id: str = "") -> bool:
    return True


def _record(spec_id: str, project_id: str, verdict: str) -> None:
    from v2.orchestration import success_gate as sg  # noqa: PLC0415
    sg.record_build(spec_id, project_id, verdict)


async def prove_at_finalize(spec_id: str, project_id: str, project: dict, branch: str, run_preflight: Callable,
                            tenant_id: str = "") -> bool:
    """The build check is OFF for this project. True = Squad built it anyway (verdict recorded by run_preflight; the
    PR opens either way and the gate judges it); False = build-proof-always is off → the caller records
    'toggle_off' as before. Never raises."""
    if not always(tenant_id or str((project or {}).get("tenant_id") or "")):
        return False
    try:
        ok, err = await run_preflight(spec_id=spec_id, project_id=project_id, project=project, branch=branch)
        log.info("build_proof.finalize", spec_id=spec_id[:16], project_id=project_id[:16], ok=bool(ok),
                 error=str(err or "")[:200])
    except Exception as e:  # noqa: BLE001
        log.warning("build_proof.finalize_failed", spec_id=spec_id[:16], error=f"{type(e).__name__}: {str(e)[:160]}")
        _record(spec_id, project_id, "setup_failure")
    return True


async def prove_pr(spec_id: str, pr_url: str, project_id: str, *, tenant_id: str = "",
                   gather_fn: Optional[Callable] = None, git: Optional[Callable] = None) -> dict:
    """Build an OPEN PR at its current head in Squad's sandbox (self-heal commits are pushed on the same branch).
    → {verdict, head, pushed, why}. Never raises."""
    import asyncio  # noqa: PLC0415

    from v2.orchestration import ci_red_autofix as cra  # noqa: PLC0415
    from v2.orchestration import success_gate as sg  # noqa: PLC0415
    out: dict = {"verdict": "", "head": "", "pushed": False, "why": ""}
    git = git or cra._git
    try:
        g = await asyncio.to_thread(gather_fn or cra.gather, pr_url)
        head, branch = str(g.get("head") or ""), str(g.get("branch") or "")
        out["head"] = head[:12]
        if g.get("pr_state") != "open" or not head or not branch:
            out["why"] = f"pr_{g.get('pr_state') or 'unreadable'}"
            return out
        import db  # noqa: PLC0415
        from v2.orchestration import spec_pipeline_v2 as sp  # noqa: PLC0415
        project = db.get_project(project_id) or {}
        project = {**project, "tenant_id": project.get("tenant_id") or tenant_id}
        if not await sp._lheavy_ensure_workspace(spec_id=spec_id, project_id=project_id, project=project,
                                                 branch=branch, force=True):
            out["why"] = "no_workspace"
            return out
        ok, err = await sp._lheavy_run_preflight(spec_id=spec_id, project_id=project_id, project=project, branch=branch)
        from v2.spec import get_spec  # noqa: PLC0415
        out["verdict"] = str((sg.builds_of(sg._analysis(get_spec(spec_id) or {})).get(project_id) or {})
                             .get("verdict") or "")
        if out["verdict"] in ("red", "setup_failure") and project_id in adopt_stack_build(spec_id):
            out["verdict"], ok, err = "green", True, ""    # the full stack built it next to its sibling
        out["why"] = "" if ok else str(err or "")[:300]
        from v2.workspace_pool import workspace_path  # noqa: PLC0415
        local = (git(workspace_path(spec_id, project_id), "rev-parse", "HEAD").stdout or "").strip()
        if ok and local and local != head:      # the build's self-heal committed a fix → it ships on the same PR
            pushed, perr = await sp._lheavy_push_branch(spec_id=spec_id, project_id=project_id, project=project,
                                                        branch=branch, expected_commit_sha=local)
            out.update(pushed=bool(pushed), head=local[:12], why=out["why"] or ("" if pushed else str(perr)[:200]))
        out["migration"] = await migration_sandbox(spec_id, project_id, workspace_path(spec_id, project_id),
                                                   built=bool(ok), tenant_id=str(project.get("tenant_id") or ""))
        return out
    except Exception as e:  # noqa: BLE001
        log.warning("build_proof.prove_pr_failed", pr=pr_url, error=f"{type(e).__name__}: {str(e)[:160]}")
        out["why"] = f"error:{type(e).__name__}"
        return out
    finally:
        log.info("build_proof.prove_pr", spec_id=spec_id[:16], pr=pr_url, **{k: v for k, v in out.items() if v})


async def migration_sandbox(spec_id: str, project_id: str, workspace: str, *, built: bool, tenant_id: str = "",
                            check: Optional[Callable] = None, apply: Optional[Callable] = None,
                            script: Optional[Callable] = None) -> str:
    """sq-merge-safety A: in the same sandbox, right after Squad's build of the PR head —
    the exact EF model/migration check ('has-pending-model-changes'; older EF → a throw-away
    probe) replaces the static whole-diff verdict (pending → needs_migration + Squad's own repair);
    the idempotent 'migrations script' for a repo that does not auto-migrate goes on the PR.
    Returns a short summary for the log ('' when nothing ran). Never raises."""
    import asyncio  # noqa: PLC0415
    done = []
    try:
        from v2 import migration_deploy as mdp  # noqa: PLC0415
        from v2 import migration_whole_diff as mwd  # noqa: PLC0415
        if built and mwd.on(tenant_id):
            res = await asyncio.wait_for(asyncio.to_thread(check or mwd.sandbox_ef_check, workspace), timeout=900)
            if res.get("ran"):
                done.append("model=" + str((apply or mwd.apply_sandbox)(spec_id, project_id, res) or res.get("verdict")))
        if built and mdp.on(tenant_id):
            how = await asyncio.wait_for(asyncio.to_thread(script or mdp.after_sandbox, spec_id, project_id, workspace),
                                         timeout=900)
            if how:
                done.append("script=" + how)
    except Exception as e:  # noqa: BLE001 — the build verdict never depends on this
        log.warning("build_proof.migration_sandbox_failed", spec_id=spec_id[:16], error=type(e).__name__)
    return ",".join(done)


# ── sq-journey-truth: a repo that only builds next to its sibling repo ──────────
def stack_on(tenant_id: str = "") -> bool:
    return True


def stack_built(an: Any, pr_url: str, head: str) -> bool:
    """PURE. Acme sso (sso#56…#61, every one 'red' in Squad's sandbox: «CS0246 IClaimsHelper», 11-21…11-23):
    SSO.csproj references ../AcmeAPI/ACA.Data — the sandbox builds sso ALONE, so it can never compile, while the
    journey's full local stack lays the sibling where the project expects it, BUILDS sso from the PR head and runs
    it. True = that full-stack build exists for this PR's repo at this head (the stack came up: passed / failed walk)
    AND the repo's own build files reference a sibling repo (layout.matched) → it is Squad's build evidence."""
    a = an if isinstance(an, dict) else {}
    jr = a.get("journey") if isinstance(a.get("journey"), dict) else {}
    if jr.get("status") not in ("passed", "failed"):
        return False
    import re  # noqa: PLC0415
    m = re.search(r"github\.com/([^/\s]+/[^/\s]+)/pull/\d+", str(pr_url or ""))
    if not m:
        return False
    full, short = m.group(1).lower(), m.group(1).split("/")[-1].lower()
    sib = {str(x.get("repo") or "").lower() for x in (jr.get("layout") or {}).get("matched") or [] if isinstance(x, dict)}
    if short not in sib:
        return False
    h = str(head or "").lower()
    return any(isinstance(b, dict) and str(b.get("repo") or "").lower() == full and b.get("parts")
               and h and str(b.get("sha") or "").lower()[:12] == h[:12] for b in jr.get("built") or [])


def adopt_stack_build(spec_id: str, *, get_spec: Optional[Callable] = None,
                      update_spec: Optional[Callable] = None) -> list:
    """Every PR of the request whose sandbox build is red / un-settable only because the repo needs its sibling,
    and that the journey's full stack built at the PR head → build verdict 'green' (source: full_stack).
    → [project ids adopted]. Never raises."""
    out: list = []
    try:
        if get_spec is None:
            from v2.spec import get_spec  # noqa: PLC0415
        if update_spec is None:
            from v2.spec import update_spec  # noqa: PLC0415
        from v2.orchestration import success_gate as sg  # noqa: PLC0415
        spec = get_spec(spec_id) or {}
        if not stack_on(str(spec.get("tenant_id") or "")):
            return out
        an = sg._analysis(spec)
        builds = sg.builds_of(an)
        for p in (an.get(sg.GATE_KEY) or {}).get("prs") or []:
            pid, url = str((p or {}).get("project_id") or ""), str((p or {}).get("url") or "")
            cur = str((builds.get(pid) or {}).get("verdict") or "")
            if not pid or cur not in ("red", "setup_failure", "") or not stack_built(an, url, str(p.get("head") or "")):
                continue
            from datetime import datetime, timezone  # noqa: PLC0415
            update_spec(spec_id, analysis={f"{sg.BUILD_PREFIX}{pid}": {
                "verdict": "green", "src": "full_stack", "was": cur or "none",
                "at": datetime.now(timezone.utc).isoformat()}})
            out.append(pid)
        if out:
            log.info("build_proof.stack_adopted", spec_id=spec_id[:16], projects=",".join(x[:16] for x in out))
    except Exception as e:  # noqa: BLE001
        log.warning("build_proof.adopt_failed", error=f"{type(e).__name__}: {str(e)[:160]}")
    return out


async def after_journey(spec_id: str) -> list:
    """journey.run.finish: adopt the full stack's build for sibling-dependent repos, then a QUIET re-gate. Never raises."""
    try:
        import asyncio  # noqa: PLC0415
        out = await asyncio.to_thread(adopt_stack_build, spec_id)
        if out:
            from v2.orchestration import success_gate as sg  # noqa: PLC0415
            await sg.regate_spec_by_id(spec_id, quiet=True)
        return out
    except Exception as e:  # noqa: BLE001
        log.warning("build_proof.after_journey_failed", error=f"{type(e).__name__}: {str(e)[:160]}")
        return []


def _session_of(spec_id: str) -> dict:
    """The spec's session ({} when unreadable). Never raises."""
    try:
        from v2.orchestration.session_manager import get_session_by_id  # noqa: PLC0415
        from v2.spec import get_spec  # noqa: PLC0415
        return get_session_by_id(str((get_spec(spec_id) or {}).get("session_id") or "")) or {}
    except Exception as e:  # noqa: BLE001
        log.debug("build_proof.session_unreadable", error=type(e).__name__)
        return {}


async def reverify(spec_id: str, *, notify: bool = False, journeys: bool = True) -> dict:
    """Quiet re-verification of a finished request: Squad's own build of every open PR, the gate again, then the
    journey check with self-repair; the PRs follow pr_ready_gate. → summary dict. Never raises."""
    import asyncio  # noqa: PLC0415

    out: dict = {"spec_id": spec_id, "builds": {}, "gate": "", "journey": ""}
    try:
        from v2.journey import run as jr  # noqa: PLC0415
        from v2.journey import self_repair as _sr  # noqa: PLC0415
        from v2.orchestration import success_gate as sg  # noqa: PLC0415
        from v2.spec import get_spec  # noqa: PLC0415
        spec = get_spec(spec_id) or {}
        tenant_id = str(spec.get("tenant_id") or "")
        if not notify:
            await asyncio.to_thread(sg.mark_quiet, spec_id)
        gate = dict(sg._analysis(spec).get(sg.GATE_KEY) or {})
        for p in gate.get("prs") or []:
            if isinstance(p, dict) and p.get("url"):
                out["builds"][p["url"]] = await prove_pr(spec_id, p["url"], str(p.get("project_id") or ""),
                                                         tenant_id=tenant_id)
        from v2 import (
            repro_reprove as _rr,  # noqa: PLC0415 — sq-repro-gate: a missed reproduction is re-proved by Squad
        )
        # a red receipt proven on an older head / another PR is proven again on the green heads
        heads = {u: str(b.get("head") or "") for u, b in out["builds"].items()
                 if isinstance(b, dict) and str(b.get("verdict") or "").startswith("green") and b.get("head")}
        an_now = sg._analysis(get_spec(spec_id) or {})
        if _rr.needs(an_now) or (_rr.stale_on(tenant_id) and _rr.stale_red(an_now, heads, str(
                _rr.target_pr((an_now.get(sg.GATE_KEY) or {}).get("prs") or [], _rr.root_project(
                    await asyncio.to_thread(_session_of, spec_id))).get("url") or ""))):
            out["repro"] = await _rr.reprove(spec_id, notify=notify, heads=heads)
        out["gate"] = await sg.regate_spec_by_id(spec_id, quiet=not notify)
        if journeys:
            spec = get_spec(spec_id) or {}
            gate = dict(sg._analysis(spec).get(sg.GATE_KEY) or {})
            verdict: dict[str, Any] = {k: gate.get(k) for k in ("status", "positive", "prs", "failing", "reasons")}
            rec = {"status": "running", "reason": "", "rows": []}
            await asyncio.to_thread(jr._record, spec_id, rec)
            rec = await _sr.run_with_repair(jr._run_for_spec, spec_id, verdict, gate, tenant_id=tenant_id)
            await jr.finish(spec_id, rec, verdict, gate, notify=notify)
            out["journey"] = f"{rec.get('status')} {rec.get('passed')}/{rec.get('items')}"
            out["self_repair"] = rec.get("self_repair")
        return out
    except Exception as e:  # noqa: BLE001
        log.warning("build_proof.reverify_failed", spec_id=spec_id[:16], error=f"{type(e).__name__}: {str(e)[:160]}")
        out["error"] = f"{type(e).__name__}: {str(e)[:160]}"
        return out


__all__ = ["adopt_stack_build", "after_journey", "always", "prove_at_finalize", "prove_pr", "reverify",
           "stack_built", "stack_on"]
