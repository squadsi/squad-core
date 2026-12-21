"""test_checkin_deps_resolve — 2026-10-28 (Alex, «يلا» did nothing).

The goal-2 check-in split named a dependency without its repo label
('V1 API client that forwards academyId' vs the step
'FunnelsBack: V1 API client that forwards academyId'). confirm_checkin
refused every ✅ Go with an English error and the card came back unchanged.
Now: such names resolve to the real step; a split that still can't start is
repaired before it is shown; and ✅ Go on one re-splits instead of a dead end.
"""
from __future__ import annotations

import asyncio
import json

import pytest

from initiatives import gates, plan_store
from initiatives import plan as pl

T = "tenant_aca"


def _sp(title, deps=(), repo="FunnelsBack"):
    return {"title": title, "brief": title, "repo": repo, "depends_on": list(deps), "files": []}


# The real goal-2 split (titles / deps only — no customer code).
EARLIER = {"GET قائمة القمعات في FunnelsBack", "صفحة قائمة القمعات في Funnels Front"}
ALEX = [
    _sp("V1: additive academy-scoped create-funnel endpoint", repo="Acme Backend V1"),
    _sp("V1: additive endpoint to save a generated page into a funnel step",
        repo="Acme Backend V1"),
    _sp("FunnelsBack: V1 API client that forwards academyId", ["GET قائمة القمعات في FunnelsBack"]),
    _sp("FunnelsBack: AI Project client for generate-page using AI-caller claim",
        ["V1 API client that forwards academyId"]),
    _sp("FunnelsBack: POST create funnel endpoint",
        ["V1: additive academy-scoped create-funnel endpoint",
         "V1 API client that forwards academyId"]),
    _sp("FunnelsBack: POST generate first page orchestration",
        ["V1: additive endpoint to save a generated page into a funnel step",
         "FunnelsBack: AI Project client for generate-page using AI-caller claim",
         "FunnelsBack: POST create funnel endpoint"]),
    _sp("FunnelsBack: academyId isolation tests for create and generate",
        ["FunnelsBack: POST generate first page orchestration"]),
    _sp("Funnels Front: create-funnel button and list refresh",
        ["FunnelsBack: POST create funnel endpoint", "صفحة قائمة القمعات في Funnels Front"],
        repo="Funnels Front"),
    _sp("Funnels Front: generate first page dialog with description",
        ["FunnelsBack: POST generate first page orchestration",
         "Funnels Front: create-funnel button and list refresh"], repo="Funnels Front"),
]


# ── resolve_deps (PURE) ──────────────────────────────────────────────────

def test_alex_split_was_invalid_and_resolves():
    v = pl.validate_specs(ALEX, earlier_titles=EARLIER, label="this goal")
    assert len(v["errors"]) == 2 and all("depends on unknown" in e for e in v["errors"])
    specs, fixes = pl.resolve_deps(ALEX, EARLIER)
    assert len(fixes) == 2
    assert {f["to"] for f in fixes} == {"FunnelsBack: V1 API client that forwards academyId"}
    assert pl.validate_specs(specs, earlier_titles=EARLIER, label="this goal")["errors"] == []
    assert ALEX[3]["depends_on"] == ["V1 API client that forwards academyId"]   # input untouched


def test_prefix_added_by_the_model_also_resolves():
    specs = [_sp("Login page", repo="web"), _sp("Logout", ["web: Login page"], repo="web")]
    out, fixes = pl.resolve_deps(specs)
    assert out[1]["depends_on"] == ["Login page"] and len(fixes) == 1


def test_earlier_goal_title_resolves_and_spacing_case_ignored():
    out, fixes = pl.resolve_deps([_sp("B", ["  LIST   funnels "])], {"API: List funnels"})
    assert out[0]["depends_on"] == ["API: List funnels"] and fixes


def test_ambiguous_or_unknown_stays_and_is_still_reported():
    specs = [_sp("api: Client"), _sp("web: Client", repo="web"),
             _sp("Use it", ["Client", "Nothing like this"])]
    out, fixes = pl.resolve_deps(specs)
    assert not fixes and out[2]["depends_on"] == ["Client", "Nothing like this"]
    assert len(pl.validate_specs(out)["errors"]) == 2


def test_never_resolves_to_itself_and_known_deps_untouched():
    specs = [_sp("api: Client", ["Client"]), _sp("Other", ["api: Client"])]
    out, fixes = pl.resolve_deps(specs)
    assert out[0]["depends_on"] == ["Client"] and out[1]["depends_on"] == ["api: Client"]
    assert not fixes


def test_duplicate_after_resolution_is_collapsed():
    specs = [_sp("api: Client"), _sp("Use", ["Client", "api: Client"])]
    out, _ = pl.resolve_deps(specs)
    assert out[1]["depends_on"] == ["api: Client"]


# ── confirm_checkin: the stored split of an OPEN card now starts ────────

class FakeDB:
    def __init__(self, handler):
        self.sql, self.handler = [], handler

    class _Cur:
        def __init__(self, db):
            self.db, self._rows, self.rowcount = db, [], 0

        def execute(self, sql, params=None):
            self.db.sql.append((" ".join(sql.split()), params))
            self._rows = list(self.db.handler(sql, params) or [])
            self.rowcount = len(self._rows) if self._rows else 1

        def fetchone(self):
            return self._rows[0] if self._rows else None

        def fetchall(self):
            return self._rows

    def get_cursor(self):
        import contextlib

        @contextlib.contextmanager
        def cm():
            yield FakeDB._Cur(self)
        return cm()

    def execute(self, sql, params=None):
        self.sql.append((" ".join(sql.split()), params))
        return 1

    def fetch_all(self, sql, params=None):
        self.sql.append((" ".join(sql.split()), params))
        return list(self.handler(sql, params) or [])

    def fetch_one(self, sql, params=None):
        r = self.fetch_all(sql, params)
        return r[0] if r else None


def _decision_db(specs):
    def h(sql, p):
        if sql.startswith("SELECT * FROM decision_log"):
            return [{"id": 213, "decision_type": "milestone_checkin", "status": "proposed",
                     "raci_snapshot": {"A": "u_a"}, "milestone_id": 48, "feature_id": 27,
                     "body": json.dumps({"specs": specs})}]
        if sql.startswith("SELECT 1 FROM epics"):
            return [{"x": 1}]
        return []
    return FakeDB(h)


def _tree(monkeypatch):
    monkeypatch.setattr(plan_store, "tree", lambda t, i: [
        {"id": 47, "specs": [{"title": x} for x in EARLIER]}, {"id": 48, "specs": []}])


def test_confirm_checkin_starts_the_stored_alex_split(monkeypatch):
    db = _decision_db(ALEX)
    monkeypatch.setattr(plan_store, "_db", lambda: db)
    _tree(monkeypatch)
    res = gates.confirm_checkin(T, "ini_1", 213, "u_a")
    assert res == {"milestone_id": 48, "epic_id": 27, "specs": 9}
    ins = [p for s, p in db.sql if s.startswith("INSERT INTO epic_specs")]
    assert len(ins) == 9
    blob = [str([getattr(x, "adapted", x) for x in p]) for p in ins]
    assert any("AI Project client" in b and
               "FunnelsBack: V1 API client that forwards academyId" in b for b in blob)
    assert not any("'V1 API client that forwards academyId'" in b for b in blob)


def test_confirm_checkin_unfixable_split_carries_errors(monkeypatch):
    bad = [_sp(f"S{i}") for i in range(4)] + [_sp("S4", ["Ghost step"])]
    monkeypatch.setattr(plan_store, "_db", lambda: _decision_db(bad))
    _tree(monkeypatch)
    import initiatives.store as st
    with pytest.raises(st.StoreError) as ei:
        gates.confirm_checkin(T, "ini_1", 213, "u_a")
    assert "split has problems" in str(ei.value)
    assert ei.value.split_errors and "Ghost step" in ei.value.split_errors[0]


# ── ✅ Go on an unfixable split: re-split + a visible line, never a dead end ─

@pytest.mark.parametrize("lang", ["ar", "en"])
def test_go_on_invalid_split_resplits_with_feedback(monkeypatch, lang):
    import initiatives.store as st
    gate = {"id": 213, "decision_type": "milestone_checkin", "milestone_id": 48,
            "feature_id": 27}
    monkeypatch.setattr(gates, "pending_gate", lambda t, i: gate)

    def boom(*a):
        e = st.StoreError("the split has problems: x")
        e.split_errors = ["this goal: 'S4' depends on unknown 'Ghost step'"]
        raise e
    monkeypatch.setattr(gates, "confirm_checkin", boom)
    rejected, asked = [], []
    monkeypatch.setattr(plan_store, "reject", lambda *a: rejected.append(a))
    monkeypatch.setattr(plan_store, "tree", lambda t, i: [{"id": 48, "n": 2, "specs": []}])
    monkeypatch.setattr(st, "get", lambda t, i: {"id": i, "name": "P"})

    async def ens(t, ini, m, ms, note="", send=True):
        asked.append((m["id"], note))
        return {}
    monkeypatch.setattr(gates, "ensure_checkin", ens)

    async def run():
        msg = await gates.approve(T, {"id": "ini_1", "name": "P"}, {"id": "u_a"}, lang)
        await asyncio.sleep(0)
        return msg
    msg = asyncio.run(run())
    assert msg and ("re-split" in msg if lang == "en" else "من جديد" in msg)
    assert "/project" not in msg and "depends on" not in msg       # plain words, no command
    assert rejected and rejected[0][2] == 213 and rejected[0][4] == "milestone_checkin"
    assert "Ghost step" in rejected[0][5]
    assert asked == [(48, rejected[0][5])]


def test_go_other_store_errors_still_refuse(monkeypatch):
    import initiatives.store as st
    monkeypatch.setattr(gates, "pending_gate", lambda t, i: {
        "id": 1, "decision_type": "milestone_checkin", "milestone_id": 48})

    def boom(*a):
        raise st.StoreError("not_accountable")
    monkeypatch.setattr(gates, "confirm_checkin", boom)
    with pytest.raises(st.StoreError):
        asyncio.run(gates.approve(T, {"id": "ini_1"}, {"id": "u_a"}, "ar"))


# ── detail_milestone: dependency names resolved + one repair round ──────

def _detail_env(monkeypatch, replies):
    from initiatives import architecture, code_map, design_inherit, entities, memory
    monkeypatch.setattr(code_map, "code_list", lambda *a, **k: [])
    monkeypatch.setattr(entities, "inventory_summary", lambda *a: {})
    monkeypatch.setattr(entities, "read_only_for", lambda *a: [])
    monkeypatch.setattr(entities, "reuse_for", lambda *a: [])
    monkeypatch.setattr(entities, "decision_violations", lambda *a: [])
    monkeypatch.setattr(memory, "select", lambda *a, **k: {"block": "", "ids": [], "tokens": 0})
    monkeypatch.setattr(architecture, "context_block", lambda *a, **k: "")
    monkeypatch.setattr(design_inherit, "block", lambda *a: {})
    monkeypatch.setattr(gates, "_repo_names", lambda t: {})
    monkeypatch.setattr(gates, "_repos", lambda t, i: [])
    monkeypatch.setattr(pl, "detail_prompt", lambda **k: "PROMPT")
    monkeypatch.setattr(pl, "code_block", lambda *a, **k: "")
    prompts = []

    def llm(system, prompt):
        prompts.append(prompt)
        return replies[min(len(prompts), len(replies)) - 1]
    monkeypatch.setattr(pl, "llm_json", llm)
    return prompts


_MS = [{"id": 47, "n": 1, "specs": [{"title": x, "status": "merged"} for x in EARLIER]}]
_M = {"id": 48, "epic_id": 27, "n": 2, "title": "t", "outcome": "o", "acceptance": []}


def _detail(ms=_MS):
    fn = getattr(gates.detail_milestone, "__wrapped__", gates.detail_milestone)
    return asyncio.run(fn(T, {"id": "ini_1", "name": "P"}, _M, ms + [_M]))


def test_detail_resolves_names_without_a_repair_call(monkeypatch):
    prompts = _detail_env(monkeypatch, [{"specs": ALEX}])
    out = _detail()
    assert len(prompts) == 1 and out["validation"]["errors"] == []
    assert out["specs"][3]["depends_on"] == ["FunnelsBack: V1 API client that forwards academyId"]


def test_detail_repairs_a_split_that_cannot_start(monkeypatch):
    bad = [_sp(f"S{i}") for i in range(4)] + [_sp("S4", ["Ghost step"])]
    good = [_sp(f"S{i}") for i in range(4)] + [_sp("S4", ["S3"])]
    prompts = _detail_env(monkeypatch, [{"specs": bad}, {"specs": good}])
    out = _detail()
    assert len(prompts) == 2 and "Ghost step" in prompts[1] and "EXACT title" in prompts[1]
    assert out["validation"]["errors"] == [] and out["specs"][4]["depends_on"] == ["S3"]


def test_detail_keeps_errors_when_repair_fails(monkeypatch):
    bad = [_sp(f"S{i}") for i in range(4)] + [_sp("S4", ["Ghost step"])]
    _detail_env(monkeypatch, [{"specs": bad}, {"specs": []}])
    out = _detail()
    assert out["validation"]["errors"] and out["specs"][4]["depends_on"] == ["Ghost step"]


# ── the migration pre-check: negated / EXISTING storage is not creation ──
# (same day: after ✅ Go three goal-2 steps were held as "would create a new
# funnel table" although their briefs said the opposite)

@pytest.mark.parametrize("text", [
    "Add one new endpoint that creates a funnel row in the existing Funnels table for the "
    "academy. Reuse the existing funnel model and controller; do not create a new table, "
    "migration, or model, and do not change existing endpoints.",
    "Add an endpoint that saves a generated page using the existing funnel step and page "
    "structures (FUN_* tables). Do not change the existing seeder.",
    "Add a typed client in the new service. It has no direct database access and no tables "
    "of its own; it calls the existing API.",
    "منضيف endpoint جديد بدون جداول أو مايغريشن جديدة",
    "منضيف endpoint جديد بيكتب بالجدول الموجود",
])
def test_not_creating_storage(text):
    from initiatives import entities as ent
    assert not ent.creates_storage(text)


@pytest.mark.parametrize("text", [
    "Create the Orders table and its migration",
    "Add a new funnel table with an EF migration",
    "Add a migration that creates the payments table; do not touch the existing users table",
    "Do not touch the users table and add a new orders table",
    "Add OrdersDbContext and the first migration",
    "إنشاء جدول جديد للطلبات",
])
def test_still_creating_storage(text):
    from initiatives import entities as ent
    assert ent.creates_storage(text)


def test_migration_check_no_hold_for_negated_brief():
    from initiatives import entities as ent
    es = {"id": 61, "repo": "Backend V1", "title": "V1: additive create-funnel endpoint",
          "brief": "Add one new endpoint that creates a funnel row in the existing Funnels "
                   "table. Do not create a new table, migration, or model."}
    ents = [{"kind": "table", "repo": "Main App", "name": "Funnels", "words": ["funnel"],
             "status": "live", "confirmed": True}]
    assert ent.migration_check(es, ents, {"funnel": {"choice": "reuse"}}) == {}
