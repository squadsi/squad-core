"""initiatives/raci.py — RACI for Projects (R8.1-R8.6, R8.9). Phase 1.

* DECISION_TYPES — the fixed list of project decision types (business vs
  technical; irreversible ones are human-A only, R7.3).
* TEMPLATES — the 4 FIXED templates (owner / lead / contributor / viewer),
  each a {decision_type: R|A|C|I} map (R8.5). Seeded into raci_templates by
  alembic 090; no free-form RACI editing in v1.
* effective_cells(template, global_role) — template ∩ global role (R8.9): a
  letter the role can't hold is DOWNGRADED along A → C → I (never upgraded).
* plan_assignment(...) — pure: the rows a template assignment produces while
  keeping EXACTLY ONE human A per (level, scope, decision type) (R8.2). The DB
  guarantees at most one A (ux_raci_single_a); "at least one, and human" is
  validated here (validate()).
* Squad is R on every decision type (R8.3) — an 'agent' principal, never A.

Everything is deterministic code — no Jev here (R7.2). DB helpers take an
open cursor so callers control the transaction.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Iterable, Optional

from observability.logging import get_logger

log = get_logger(__name__)

SQUAD_USER_ID = "squad"
LEVELS = ("initiative", "feature", "milestone")
PARENT_LEVEL = {"milestone": "feature", "feature": "initiative", "initiative": None}
LETTERS = ("R", "A", "C", "I")

# kind: business | technical. irreversible: Jev may only suggest (R7.3).
DECISION_TYPES: dict[str, dict] = {
    "charter_approval": {"kind": "business", "irreversible": False},
    "scope_change": {"kind": "business", "irreversible": False},
    "plan_approval": {"kind": "business", "irreversible": False},
    "milestone_checkin": {"kind": "business", "irreversible": False},
    "risk_acceptance": {"kind": "business", "irreversible": False},
    "open_question": {"kind": "business", "irreversible": False},
    "handoff": {"kind": "business", "irreversible": True},
    "technical_approach": {"kind": "technical", "irreversible": False},
    "inventory_correction": {"kind": "technical", "irreversible": False},
    "code_ownership": {"kind": "technical", "irreversible": False},
    "merge_policy": {"kind": "technical", "irreversible": True},
}
BUSINESS = tuple(t for t, c in DECISION_TYPES.items() if c["kind"] == "business")
TECHNICAL = tuple(t for t, c in DECISION_TYPES.items() if c["kind"] == "technical")


def _cells(business: str, technical: str) -> dict[str, str]:
    return {**{t: business for t in BUSINESS}, **{t: technical for t in TECHNICAL}}


# The 4 fixed templates (R8.5). owner is A everywhere (a project always has an
# accountable human from the moment it exists); an assigned lead takes the
# technical A over from the owner (precedence below).
TEMPLATES: dict[str, dict[str, str]] = {
    "owner": _cells("A", "A"),
    "lead": _cells("C", "A"),
    "contributor": _cells("I", "C"),
    "viewer": _cells("I", "I"),
}
TEMPLATE_NAMES = {
    "owner": "Owner", "lead": "Lead", "contributor": "Contributor", "viewer": "Viewer",
}
# Who wins an A cell when two templates both claim it: higher = more specific.
_A_PRECEDENCE = {"owner": 1, "lead": 2}

# ── R8.9: what a GLOBAL role (identity/permissions.ROLE_PERMISSIONS) allows ──
# A: the role must be able to approve or manage something.
_A_PERMS = frozenset({"manage_workspace", "approve_final", "approve_project"})


def _role_perms(role: str) -> frozenset:
    from identity.permissions import ROLE_PERMISSIONS  # noqa: PLC0415
    return frozenset(ROLE_PERMISSIONS.get(role or "", ()))


def role_allows(role: str, letter: str, decision_type: str) -> bool:
    """True when the global role may hold this letter for this decision type.
    Technical cells (other than I) also need view_code (tech_support reads
    plain language only and never sees code)."""
    perms = _role_perms(role)
    technical = DECISION_TYPES.get(decision_type, {}).get("kind") == "technical"
    if letter == "I":
        return bool(perms)
    if technical and "view_code" not in perms:
        return False
    if letter == "A":
        return bool(perms & _A_PERMS)
    return "request_task" in perms  # R / C


def downgrade(letter: str, role: str, decision_type: str) -> Optional[str]:
    """Highest letter <= the given one that the role allows (A → C → I)."""
    chain = {"A": ("A", "C", "I"), "R": ("R", "C", "I"), "C": ("C", "I"), "I": ("I",)}
    for cand in chain.get(letter, ()):
        if role_allows(role, cand, decision_type):
            return cand
    return None


def effective_cells(template: str, role: str) -> dict[str, str]:
    """template ∩ global role (R8.9). Types the role may not even be informed
    about are dropped. Unknown template → ValueError."""
    if template not in TEMPLATES:
        raise ValueError(f"unknown RACI template {template!r}")
    out: dict[str, str] = {}
    for dtype, letter in TEMPLATES[template].items():
        eff = downgrade(letter, role, dtype)
        if eff:
            out[dtype] = eff
    return out


def can_hold_accountability(role: str) -> bool:
    """May this role ever be A? Gates project creation (R1.3 + R8.9)."""
    return role_allows(role, "A", "charter_approval")


# ── assignment planning (pure) ──────────────────────────────────────────

class RaciError(ValueError):
    """A RACI change that would break an invariant (0 / 2+ A, non-human A)."""


@dataclass
class Row:
    level: str
    scope_id: str
    decision_type: str
    role: str
    user_id: str
    principal_kind: str = "human"
    template_key: Optional[str] = None

    def key(self) -> tuple:
        return (self.level, self.scope_id, self.decision_type, self.role, self.user_id)


@dataclass
class Plan:
    add: list = field(default_factory=list)      # Rows to insert
    remove: list = field(default_factory=list)   # Rows to delete
    notes: list = field(default_factory=list)    # human-readable reasons


def squad_rows(level: str, scope_id: str) -> list[Row]:
    """Squad is R on every decision type (R8.3)."""
    return [Row(level, scope_id, t, "R", SQUAD_USER_ID, "agent", None) for t in DECISION_TYPES]


def plan_assignment(existing: Iterable[Row], *, level: str, scope_id: str, user_id: str,
                    template: str, role: str, replace_a: bool = False) -> Plan:
    """Rows to add/remove when user_id (global role) gets a template.

    * cells = effective_cells(template, role) (R8.9);
    * the user's previous human rows at this scope are replaced;
    * an A cell already held by someone else: a MORE specific template (lead
      over owner) takes it and the previous A becomes C; the same template
      (two owners / two leads) does not, unless replace_a — the newcomer gets C.
    Exactly one A per cell is preserved; validate() checks the result."""
    if level not in LEVELS:
        raise RaciError(f"bad level {level!r}")
    if not user_id or user_id == SQUAD_USER_ID:
        raise RaciError("a RACI person must be a human user")
    cells = effective_cells(template, role)
    existing = [r for r in existing if r.level == level and r.scope_id == scope_id]
    plan = Plan()
    plan.remove = [r for r in existing if r.user_id == user_id and r.principal_kind == "human"]
    others = [r for r in existing if r.user_id != user_id]
    a_holder = {r.decision_type: r for r in others if r.role == "A"}
    for dtype, letter in cells.items():
        if letter == "A" and dtype in a_holder:
            cur = a_holder[dtype]
            cur_rank = _A_PRECEDENCE.get(cur.template_key or "", 0)
            new_rank = _A_PRECEDENCE.get(template, 0)
            if replace_a or new_rank > cur_rank:
                plan.remove.append(cur)
                plan.add.append(Row(level, scope_id, dtype, "C", cur.user_id, "human",
                                    cur.template_key))
                plan.notes.append(f"{dtype}: A moves {cur.user_id} -> {user_id}")
            else:
                letter = "C"
                plan.notes.append(f"{dtype}: A stays with {cur.user_id}; {user_id} is C")
        plan.add.append(Row(level, scope_id, dtype, letter, user_id, "human", template))
    # A cells the user held before but no longer gets would leave a hole —
    # validate() catches that (the caller must hand the A to someone first).
    return plan


def apply_plan(existing: Iterable[Row], plan: Plan) -> list[Row]:
    gone = {r.key() for r in plan.remove}
    out = [r for r in existing if r.key() not in gone]
    seen = {r.key() for r in out}
    for r in plan.add:
        if r.key() not in seen:
            out.append(r)
            seen.add(r.key())
    return out


def validate(rows: Iterable[Row], *, level: str, scope_id: str,
             decision_types: Iterable[str] = tuple(DECISION_TYPES)) -> None:
    """R8.2: every decision type has EXACTLY ONE A and it is a human."""
    rows = [r for r in rows if r.level == level and r.scope_id == scope_id]
    problems = []
    for dtype in decision_types:
        a = [r for r in rows if r.decision_type == dtype and r.role == "A"]
        if len(a) != 1:
            problems.append(f"{dtype}: {len(a)} A")
        elif a[0].principal_kind != "human" or a[0].user_id == SQUAD_USER_ID:
            problems.append(f"{dtype}: A is not a human")
    if problems:
        raise RaciError("RACI invalid — " + "; ".join(problems))


# ── DB helpers (cursor passed in; caller owns the transaction) ──────────

_FIELDS = ("level", "scope_id", "decision_type", "role", "user_id", "principal_kind",
           "template_key")
_COLS = ", ".join(_FIELDS)


def load_rows(cur, *, tenant_id: str, level: str, scope_id: str) -> list[Row]:
    cur.execute(
        f"SELECT {_COLS} FROM raci_assignments "
        "WHERE tenant_id = %s AND level = %s AND scope_id = %s",
        (tenant_id, level, scope_id))
    return [Row(**{k: r[k] for k in _FIELDS}) for r in (cur.fetchall() or [])]


def write_plan(cur, plan: Plan, *, tenant_id: str, created_by: str) -> None:
    """Deletes first (frees the single-A slot), then inserts."""
    for r in plan.remove:
        cur.execute(
            "DELETE FROM raci_assignments WHERE tenant_id = %s AND level = %s "
            "AND scope_id = %s AND decision_type = %s AND role = %s AND user_id = %s",
            (tenant_id, r.level, r.scope_id, r.decision_type, r.role, r.user_id))
    for r in plan.add:
        cur.execute(
            f"INSERT INTO raci_assignments (tenant_id, {_COLS}, created_by) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s) ON CONFLICT DO NOTHING",
            (tenant_id, r.level, r.scope_id, r.decision_type, r.role, r.user_id,
             r.principal_kind, r.template_key, created_by))


def assign(cur, *, tenant_id: str, level: str, scope_id: str, user_id: str,
           template: str, role: str, created_by: str, replace_a: bool = False) -> Plan:
    """Plan + validate + write one template assignment. Raises RaciError
    BEFORE writing when the result would break exactly-one-human-A."""
    existing = load_rows(cur, tenant_id=tenant_id, level=level, scope_id=scope_id)
    plan = plan_assignment(existing, level=level, scope_id=scope_id, user_id=user_id,
                           template=template, role=role, replace_a=replace_a)
    validate(apply_plan(existing, plan), level=level, scope_id=scope_id)
    write_plan(cur, plan, tenant_id=tenant_id, created_by=created_by)
    log.info("raci_assigned", tenant_id=tenant_id, level=level, scope_id=scope_id,
             user_id=user_id, template=template, notes=plan.notes[:12])
    return plan


def seed_scope(cur, *, tenant_id: str, level: str, scope_id: str, owner_user_id: str,
               owner_role: str, created_by: str) -> Plan:
    """A new scope: Squad = R everywhere + the owner template for the A."""
    if not can_hold_accountability(owner_role):
        raise RaciError("the accountable person's role cannot approve decisions")
    plan = Plan(add=squad_rows(level, scope_id))
    own = plan_assignment([], level=level, scope_id=scope_id, user_id=owner_user_id,
                          template="owner", role=owner_role)
    plan.add += own.add
    validate(plan.add, level=level, scope_id=scope_id)
    write_plan(cur, plan, tenant_id=tenant_id, created_by=created_by)
    return plan


# ── resolution (R8.1) ───────────────────────────────────────────────────

def cell_from_rows(rows: Iterable[Row], decision_type: str, roles: dict) -> dict:
    """{R:[...], A: user|None, C:[...], I:[...]} for one decision type. The A
    is re-checked against the user's CURRENT global role (R8.9): an A whose
    role no longer allows it counts as missing (the caller falls back to the
    parent level)."""
    out: dict = {"R": [], "A": None, "C": [], "I": []}
    for r in rows:
        if r.decision_type != decision_type:
            continue
        if r.role == "A":
            if r.principal_kind == "human" and role_allows(roles.get(r.user_id, ""), "A",
                                                           decision_type):
                out["A"] = r.user_id
        elif r.role in out:
            out[r.role].append(r.user_id)
    return out


def snapshot(cell: dict, *, level: str, scope_id: str, decision_type: str) -> dict:
    """The RACI snapshot stored on a decision_log row (R8.7)."""
    return {"level": level, "scope_id": scope_id, "decision_type": decision_type,
            "R": list(cell.get("R") or []), "A": cell.get("A"),
            "C": list(cell.get("C") or []), "I": list(cell.get("I") or [])}
