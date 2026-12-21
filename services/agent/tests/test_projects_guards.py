"""test_projects_guards — Phase 0 invariants that keep Projects dark.

R9.2: off nothing reads/writes the new tables — enforced
structurally: ONLY the allow-listed modules reference them (and those are
only reached behind initiatives.flag), and every production caller of
jev.decide() is inventoried here deliberately and must gate on
initiatives.flag (Phase 1: the two kickoff seams).
R2.5: Projects code never writes the legacy per-todo `milestones` table.
"""
from __future__ import annotations

import pathlib
import re

from initiatives import code_links

_AGENT = pathlib.Path(__file__).resolve().parents[1]
_NEW_TABLES = ("initiatives", "initiative_repos", "initiative_code_links",
               "decision_log", "raci_templates", "raci_assignments", "jev_calls",
               "initiative_inventory_runs", "initiative_touch_alerts")
_ALLOWED = {"alembic", "tests"}
_ALLOWED_FILES = {"v2/jev_decisions.py", "cost/attribution.py",
                  # 2026-11-03 one open step-check card per step (tenant + step scoped read
                  # of decision_log) — initiatives/bounds_modify.py
                  "initiatives/bounds_modify.py",
                  # 2026-11-03 re-plan after a contradicting answer (its own decision_log
                  # rows; tenant + project scoped) — initiatives/replan_answer.py
                  "initiatives/replan_answer.py",
                  # 2026-11-03 owner_clarity: settles a plan point (decision_log row + the goal's
                  # planned briefs, tenant + project scoped) — initiatives/owner_clarity.py
                  "initiatives/owner_clarity.py",
                  # 2026-11-02 Project page v2 — read-only decision_log (tenant +
                  # project scoped; + the portal gate)
                  "initiatives/portal_v2.py",
                  # 2026-11-01 stale-PR triage (initiatives read-only) + the goal-done
                  # card refresh (its own decision_log row: body / Jev verdict)
                  "initiatives/pr_triage.py", "initiatives/done_refresh.py",
                  # 2026-10-31 Discovery stage (decision_log / initiatives rows)
                  "initiatives/discovery_flow.py", "initiatives/discovery.py",
                  # 2026-10-31 never ask what the project already decided (decision_log reads +
                  # the auto-decided row of a just-created question; behind flag.is_active)
                  "initiatives/decided_facts.py",
                  "billing/entitlements.py", "api/billing_router.py",  # Option B: active-Projects cap + spend caps (read-only)
                  # 2026-10-29 Phase 6 — read-only: running steps (deploy safety),
                  # a repo's projects + step PR urls (ops PR check)
                  "reliability/deploy_guard.py", "initiatives/ops_pr.py",
                  # 2026-10-29 gate invariant — read-only; only project epics /
                  # project-step sessions can match (classic epics: no rows)
                  "initiatives/gate_guard.py",
                  # 2026-11-12 opscost — read-only: project NAMES for the Ops cost explorer labels
                  "api/ops_v2/cost_explorer.py",
                  # 2026-11-02 Squad closes its own false alarm: its OWN alert row's JSON
                  # (raci_snapshot.self_closed) — never decision_log.status
                  "initiatives/self_close.py",
                  # 2026-10-29 phase 1 honesty — read-only: a project step's project status
                  # (pause stops it) and a spec's sibling repos for the route check
                  "initiatives/halt.py", "v2/contracts/route_truth.py",
                  # 2026-10-29 phase 3 — plan drafts / diff / constraints of a project (plan
                  # jobs + the tick, behind flag.is_active)
                  "initiatives/plan_guard.py", "initiatives/plan_diff.py",
                  "initiatives/constraints.py",
                  # Phase 1 — reached only behind initiatives.flag
                  "initiatives/store.py", "initiatives/raci.py",
                  # Phase 2a — the inventory job runs only when flag.is_active
                  "initiatives/inventory_store.py",
                  # Phase 2b — review/corrections (commands/API/chat behind flag.user_live),
                  # code map (indexer hook behind flag.is_active), touch alerts (job +
                  # hook behind flag.is_active)
                  "initiatives/corrections.py", "initiatives/code_map.py",
                  "initiatives/touch_alerts.py",
                  # Phase 3 — plan/gates persistence, execution tick, attach seam, decision
                  # memory: durable jobs + commands, all behind flag.is_active / user_live
                  "initiatives/plan_store.py", "initiatives/execution.py",
                  "initiatives/attach.py", "initiatives/memory.py",
                  # 2026-10-26 — /project kind (command / card behind flag.user_live)
                  "initiatives/kind_switch.py",
                  # 2026-10-26 — /project rename + ✏️ Rename (A-only, decision log)
                  "initiatives/rename.py",
                  # Phase 4 — the timeline loader (commands / cards / portal API, all behind
                  # flag.timeline_live)
                  "initiatives/timeline.py",
                  # Phase 5 — new builds: the repo-wait job, the App webhook hook and
                  # the empty-repo guard, all behind greenfield.enabled
                  "initiatives/greenfield.py",
                  # project cost rollup (read-only) + its Ops endpoint and the
                  # one-off derivable backfill (alembic 100)
                  "initiatives/costs.py", "api/admin_costs.py",
                  "scripts/backfill_project_costs.py",
                  # 2026-10-26 — project pause/resume/cancel (commands / status card behind
                  # flag.user_live; ops path) and the never-silent architecture cards
                  # (plan draft job / answers / resume, behind flag.is_active)
                  "initiatives/control.py", "initiatives/architecture.py",
                  # 2026-10-27 — one question at a time (queue over the open questions,
                  # behind flag.is_active via its callers) + the one-off system re-present
                  "initiatives/question_queue.py", "scripts/projects_questions_represent.py",
                  # 2026-10-27 — change an approved decision mid-project (commands / cards
                  # behind flag.user_live, answers behind flag.is_active) + the inventory
                  # evidence reads for plan / steps (plan job + tick, behind flag.is_active)
                  "initiatives/decision_change.py", "initiatives/entities.py",
                  # 2026-10-29 — Phase 2 "start right": the start cards (kickoff / plan
                  # draft, behind flag.is_active via their callers) and the plan
                  # assumption checks (tick, behind flag.is_active)
                  "initiatives/start_check.py", "initiatives/assumption_check.py",
                  # 2026-10-26 — Ops v2 (super-admin only, READ-ONLY on the Projects
                  # tables): ⌘K search, Projects list/detail, Tenant 360, cost cube
                  "api/ops_v2/search.py", "api/ops_v2/projects.py",
                  "api/ops_v2/tenants.py", "api/ops_v2/costs.py",
                  # 2026-10-26 — Ops Quality & Jev page: counts/cost per decision type (read-only)
                  "api/ops_v2/jev.py",
                  # 2026-10-29 — Ops Attention lists an open 🔁 card of a project step
                  # whose infra retries are used up (read-only, ops admin only)
                  "api/ops_v2/attention.py",
                  # 2026-10-30 — one thread per project: the root's "❓ waiting for you"
                  # count (decision_log, read-only)
                  "initiatives/threads.py",
                  # 2026-11-03 — tests only on request: the decision-maker's own words
                  # (kickoff turns, his answers) + a step's project (read-only)
                  "initiatives/test_guard.py"}
# Phase 1 decide() seams: file -> seam names it must declare.
_DECIDE_CALLERS = {"initiatives/kickoff.py": ("kickoff.contradiction", "kickoff.planning_ready"),
                   # Phase 2a — a background job of an ACTIVE tenant (no user in the loop)
                   "initiatives/inventory.py": ("inventory.file", "inventory.symbol",
                                                "inventory.role"),
                   # Phase 2b — the owner's review reply → a PROPOSED correction
                   "initiatives/corrections.py": ("review.correction",),
                   # Phase 3 — all shadow-first; Jev never acts alone (the A decides)
                   "initiatives/attach.py": ("attach.spec",),
                   "initiatives/memory.py": ("execution.contradiction",),
                   "initiatives/gates.py": ("execution.milestone_done",),
                   # CHAT-UX P3 — the intent router's second opinion (shadow; only
                   #  and Projects visible to the user)
                   "chat/router.py": ("chat.intent",),
                   # 2026-10-26 — architecture recommendations: surface to the A or drop
                   # (a new build's stack is never dropped; the A decides every surfaced one)
                   "initiatives/architecture.py": ("plan.architecture_surface",
                                                   "resume.architecture_surface"),
                   # 2026-10-26 — what a reply to an open question is (answer | question |
                   # change | unrelated); the deterministic floor decides questions, Jev
                   # only adds a second opinion (acts only )
                   "initiatives/clarify.py": ("kickoff.reply_intent",)}
_DECIDE_GATE = {"initiatives/kickoff.py": "flag.user_live(",
                "initiatives/inventory.py": "flag.is_active(",
                "initiatives/corrections.py": "flag.is_active(",
                "initiatives/attach.py": "flag.is_active(",
                "initiatives/memory.py": "flag.is_active(",
                "initiatives/gates.py": "flag.is_active(",
                "chat/router.py": "flag.user_live(",
                "initiatives/architecture.py": "flag.is_active(",
                "initiatives/clarify.py": "flag.is_active("}


def _py_files():
    for p in _AGENT.rglob("*.py"):
        rel = p.relative_to(_AGENT)
        if rel.parts[0] in _ALLOWED or "site-packages" in p.parts or rel.parts[0].startswith("."):
            continue
        yield rel.as_posix(), p


def test_new_tables_only_touched_by_allowlisted_modules():
    # SQL keywords are upper-case in this codebase; lower-case "from x import"
    # is Python, not SQL.
    rx = re.compile(r"\b(FROM|INTO|UPDATE|JOIN)\s+(" + "|".join(_NEW_TABLES) + r")\b")
    offenders = []
    for rel, p in _py_files():
        if rel in _ALLOWED_FILES:
            continue
        txt = p.read_text(errors="ignore")
        if rx.search(txt):
            offenders.append(rel)
    assert not offenders, f"new Projects tables referenced outside the allow-list: {offenders}"


def _calls_decide(src: str) -> bool:
    import ast
    try:
        tree = ast.parse(src)
    except SyntaxError:
        return False
    for n in ast.walk(tree):
        if isinstance(n, ast.ImportFrom) and n.module == "v2.jev" and any(
                a.name == "decide" for a in n.names):
            return True
        if (isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
                and n.func.attr == "decide" and isinstance(n.func.value, ast.Name)
                and "jev" in n.func.value.id):
            return True
    return False


def test_jev_decide_callers_are_inventoried_and_flag_gated():
    callers = sorted(rel for rel, p in _py_files() if _calls_decide(p.read_text(errors="ignore")))
    assert callers == sorted(_DECIDE_CALLERS), (
        "a jev.decide() seam was added/removed — gate it on initiatives.flag "
        f"and update this inventory deliberately: {callers}")
    for rel, seams in _DECIDE_CALLERS.items():
        src = (_AGENT / rel).read_text()
        assert "from initiatives import" in src and "flag" in src
        gate = _DECIDE_GATE[rel]
        assert gate in src, f"{rel}: decide() path must be behind {gate}"
        for seam in seams:
            assert f'"{seam}"' in src, f"{rel}: seam {seam} not declared"


def test_kickoff_seams_only_act_when_projects_on():
    """Shadow = log only: a seam verdict may change the flow ONLY with
    projects on (flag.is_on) AND decide act=True."""
    src = (_AGENT / "initiatives/kickoff.py").read_text()
    branches = [ln.strip() for ln in src.splitlines()
                if 'res.get("act")' in ln and ln.strip().startswith(("if ", "elif "))]
    assert len(branches) == 2
    for line in branches:
        assert "flag.is_on(tenant_id)" in line, line


def test_r25_projects_code_never_writes_legacy_milestones():
    rx = re.compile(r"\b(INSERT\s+INTO|UPDATE|DELETE\s+FROM)\s+milestones\b", re.I)
    files = list((_AGENT / "initiatives").glob("*.py")) + [
        _AGENT / "api" / "initiatives.py", _AGENT / "commands" / "handlers" / "project.py"]
    for p in files:
        assert not rx.search(p.read_text()), f"{p.name} writes the legacy milestones table"


# ── stable atlas keys (R1.6) ──────────────────────────────────────────────

def test_atlas_key_stable_and_line_independent():
    k1 = code_links.atlas_key(project_id="p1", repo_name="v1API", kind="endpoint",
                              name="POST v1/tamararequest", file_path="./MAS/API.cs")
    k2 = code_links.atlas_key(project_id="p1", repo_name="v1API", kind="ENDPOINT",
                              name="POST v1/tamararequest", file_path="MAS/API.cs")
    assert k1 == k2 and k1.startswith("ak1_") and len(k1) == 44


def test_atlas_key_differs_per_repo_and_project():
    base = dict(repo_name="r", kind="file", name="Pay.cs", file_path="src/Pay.cs")
    assert code_links.atlas_key(project_id="p1", **base) != code_links.atlas_key(
        project_id="p2", **base)
    assert code_links.atlas_key(project_id="p1", **base) != code_links.atlas_key(
        project_id="p1", **{**base, "repo_name": "r2"})


def test_atlas_key_requires_identity():
    import pytest
    with pytest.raises(ValueError):
        code_links.atlas_key(project_id="", repo_name="r", kind="file", name="x")
    with pytest.raises(ValueError):
        code_links.atlas_key(project_id="p", repo_name="r", kind="file", name="", file_path="")


def test_key_for_node_dict_and_object():
    d = {"project_id": "p", "repo_name": "r", "kind": "class", "name": "C", "file_path": "a/C.cs"}

    class N:
        pass

    n = N()
    for k, v in d.items():
        setattr(n, k, v)
    assert code_links.key_for_node(d) == code_links.key_for_node(n)
