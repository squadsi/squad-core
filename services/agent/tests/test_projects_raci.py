"""test_projects_raci — fixed templates, exactly one human A, Squad = R,
RACI never exceeds the global role (R8.1-R8.3, R8.5, R8.9)."""
from __future__ import annotations

import importlib.util
import pathlib
import sys
import types

import pytest

from identity.permissions import ROLE_PERMISSIONS
from initiatives import raci

ROLES = list(ROLE_PERMISSIONS)       # 6 global roles
TEMPLATES = list(raci.TEMPLATES)     # 4 templates
_RANK = {"I": 0, "C": 1, "R": 2, "A": 3}


def _load_090():
    path = (pathlib.Path(__file__).resolve().parents[1] / "alembic" / "versions"
            / "090_raci_templates_seed.py")
    stub = types.ModuleType("alembic")
    executed = []
    stub.op = types.SimpleNamespace(execute=executed.append)
    saved = sys.modules.get("alembic")
    sys.modules["alembic"] = stub
    try:
        spec = importlib.util.spec_from_file_location("mig090", path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
    finally:
        if saved is not None:
            sys.modules["alembic"] = saved
        else:
            sys.modules.pop("alembic", None)
    return mod, executed


def test_four_fixed_templates_cover_every_decision_type():
    assert TEMPLATES == ["owner", "lead", "contributor", "viewer"]
    for cells in raci.TEMPLATES.values():
        assert set(cells) == set(raci.DECISION_TYPES)
        assert set(cells.values()) <= set(raci.LETTERS)


def test_migration_090_seeds_exactly_the_code_templates():
    mod, executed = _load_090()
    assert mod.revision == "090" and mod.down_revision == "089"
    assert mod.DECISION_TYPES == raci.DECISION_TYPES
    assert {k: c for k, _n, c in mod.TEMPLATES} == raci.TEMPLATES
    mod.upgrade()
    assert len(executed) == 4 and all("WHERE NOT EXISTS" in s for s in executed)
    assert all("raci_templates" in s and "milestones" not in s for s in executed)


@pytest.mark.parametrize("role", ROLES)
@pytest.mark.parametrize("template", TEMPLATES)
def test_6x4_matrix_effective_never_exceeds_template_or_role(role, template):
    """R8.9: effective = template ∩ global role, 6 roles × 4 templates."""
    eff = raci.effective_cells(template, role)
    for dtype, letter in eff.items():
        assert _RANK[letter] <= _RANK[raci.TEMPLATES[template][dtype]]
        assert raci.role_allows(role, letter, dtype)
    perms = set(ROLE_PERMISSIONS[role])
    if not perms & {"manage_workspace", "approve_final", "approve_project"}:
        assert "A" not in eff.values()
    if "view_code" not in perms:
        assert all(eff.get(t) in (None, "I") for t in raci.TECHNICAL)


def test_matrix_spot_checks():
    assert set(raci.effective_cells("owner", "owner").values()) == {"A"}
    ts = raci.effective_cells("owner", "tech_support")
    assert all(ts[t] == "C" for t in raci.BUSINESS) and all(ts[t] == "I" for t in raci.TECHNICAL)
    fe = raci.effective_cells("lead", "feature_enabler")
    assert all(fe[t] == "C" for t in raci.TECHNICAL)
    assert raci.can_hold_accountability("owner") and raci.can_hold_accountability("reviewer")
    assert not raci.can_hold_accountability("tech_support")
    assert not raci.can_hold_accountability("feature_enabler")
    with pytest.raises(ValueError):
        raci.effective_cells("boss", "owner")


def _seed(owner="u_owner", role="owner", scope="ini_1"):
    plan = raci.Plan(add=raci.squad_rows("initiative", scope))
    plan.add += raci.plan_assignment([], level="initiative", scope_id=scope, user_id=owner,
                                     template="owner", role=role).add
    return plan.add


def test_seed_is_valid_squad_r_everywhere_and_one_human_a():
    rows = _seed()
    raci.validate(rows, level="initiative", scope_id="ini_1")
    for t in raci.DECISION_TYPES:
        cell = raci.cell_from_rows(rows, t, {"u_owner": "owner"})
        assert cell["A"] == "u_owner" and cell["R"] == [raci.SQUAD_USER_ID]


def test_lead_takes_technical_a_owner_becomes_c():
    rows = _seed()
    plan = raci.plan_assignment(rows, level="initiative", scope_id="ini_1", user_id="u_lead",
                                template="lead", role="super_admin")
    after = raci.apply_plan(rows, plan)
    raci.validate(after, level="initiative", scope_id="ini_1")
    roles = {"u_owner": "owner", "u_lead": "super_admin"}
    for t in raci.TECHNICAL:
        c = raci.cell_from_rows(after, t, roles)
        assert c["A"] == "u_lead" and "u_owner" in c["C"]
    for t in raci.BUSINESS:
        c = raci.cell_from_rows(after, t, roles)
        assert c["A"] == "u_owner" and "u_lead" in c["C"]


def test_second_owner_never_creates_a_second_a():
    rows = _seed()
    plan = raci.plan_assignment(rows, level="initiative", scope_id="ini_1", user_id="u_two",
                                template="owner", role="owner")
    after = raci.apply_plan(rows, plan)
    raci.validate(after, level="initiative", scope_id="ini_1")
    assert all(r.role != "A" for r in after if r.user_id == "u_two")
    plan2 = raci.plan_assignment(rows, level="initiative", scope_id="ini_1", user_id="u_two",
                                 template="owner", role="owner", replace_a=True)
    after2 = raci.apply_plan(rows, plan2)
    raci.validate(after2, level="initiative", scope_id="ini_1")
    assert all(r.user_id == "u_two" for r in after2 if r.role == "A")


def test_validate_rejects_zero_two_or_agent_a():
    rows = _seed()
    no_a = [r for r in rows if not (r.role == "A" and r.decision_type == "handoff")]
    with pytest.raises(raci.RaciError, match="handoff: 0 A"):
        raci.validate(no_a, level="initiative", scope_id="ini_1")
    two = rows + [raci.Row("initiative", "ini_1", "handoff", "A", "u_x")]
    with pytest.raises(raci.RaciError, match="handoff: 2 A"):
        raci.validate(two, level="initiative", scope_id="ini_1")
    agent = [r for r in rows if not (r.role == "A" and r.decision_type == "handoff")]
    agent.append(raci.Row("initiative", "ini_1", "handoff", "A", "bot", "agent"))
    with pytest.raises(raci.RaciError, match="not a human"):
        raci.validate(agent, level="initiative", scope_id="ini_1")


def test_owner_demoting_self_without_successor_is_rejected():
    rows = _seed()
    plan = raci.plan_assignment(rows, level="initiative", scope_id="ini_1", user_id="u_owner",
                                template="viewer", role="owner")
    with pytest.raises(raci.RaciError):
        raci.validate(raci.apply_plan(rows, plan), level="initiative", scope_id="ini_1")


def test_squad_can_never_be_assigned_as_person():
    with pytest.raises(raci.RaciError):
        raci.plan_assignment([], level="initiative", scope_id="s", user_id=raci.SQUAD_USER_ID,
                             template="owner", role="owner")
    with pytest.raises(raci.RaciError):
        raci.plan_assignment([], level="team", scope_id="s", user_id="u", template="owner",
                             role="owner")


def test_resolution_rechecks_current_global_role():
    """An A whose role was later reduced no longer counts (falls back)."""
    rows = _seed()
    cell = raci.cell_from_rows(rows, "charter_approval", {"u_owner": "tech_support"})
    assert cell["A"] is None


class _Cur:
    def __init__(self, rows=()):
        self.sql, self._rows = [], list(rows)

    def execute(self, sql, params=None):
        self.sql.append((sql, params))

    def fetchall(self):
        return self._rows


def test_seed_scope_writes_rows_and_refuses_unaccountable_role():
    cur = _Cur()
    raci.seed_scope(cur, tenant_id="t1", level="initiative", scope_id="ini_9",
                    owner_user_id="u1", owner_role="owner", created_by="u1")
    inserts = [p for s, p in cur.sql if s.startswith("INSERT INTO raci_assignments")]
    assert len(inserts) == 2 * len(raci.DECISION_TYPES)
    assert all(p[0] == "t1" for p in inserts)  # tenant always written
    with pytest.raises(raci.RaciError):
        raci.seed_scope(_Cur(), tenant_id="t1", level="initiative", scope_id="ini_9",
                        owner_user_id="u2", owner_role="tech_support", created_by="u2")


def test_assign_validates_before_writing():
    rows = [{"level": r.level, "scope_id": r.scope_id, "decision_type": r.decision_type,
             "role": r.role, "user_id": r.user_id, "principal_kind": r.principal_kind,
             "template_key": r.template_key} for r in _seed()]
    cur = _Cur(rows)
    with pytest.raises(raci.RaciError):
        raci.assign(cur, tenant_id="t1", level="initiative", scope_id="ini_1",
                    user_id="u_owner", template="viewer", role="owner", created_by="u_owner")
    assert not [s for s, _p in cur.sql if s.startswith(("INSERT", "DELETE"))]
