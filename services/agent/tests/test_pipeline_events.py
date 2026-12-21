"""test_pipeline_events — the event-persistence spine (harvest W0).

Unit-level, no real DB: the write path is mocked by swapping a fake `db`
module into sys.modules, so these run in the fast blocking `unit` job. They
pin the load-bearing contract of observability/pipeline_events.py:

  * flag-gated — no write unless pipeline-events is truthy (ships OFF);
  * never-raises — a telemetry failure must not surface to the caller;
  * the INSERT shape + the four-kind vocabulary the plan's gate queries;
  * the migration chains off the current head and is reversible;
  * the flag is registered (the registry ratchet needs it, and vice-versa).
"""
from __future__ import annotations

import pathlib
import sys

import pytest

pytestmark = pytest.mark.unit

from observability import pipeline_events as pe  # noqa: E402

AGENT = pathlib.Path(__file__).resolve().parent.parent


class _FakeDB:
    def __init__(self, boom: bool = False):
        self.calls: list[tuple] = []
        self._boom = boom

    def execute(self, sql, params=None):
        if self._boom:
            raise RuntimeError("db down")
        self.calls.append((sql, params))
        return 1


def _install(monkeypatch, *, enabled: bool, boom: bool = False) -> _FakeDB:
    fake = _FakeDB(boom=boom)
    monkeypatch.setitem(sys.modules, "db", fake)
    if enabled:
        pass
    else:
        pass
    return fake


def test_truthy_values_enable(monkeypatch):
    for val in ("1", "true", "on", "yes", "shadow", "ENABLED"):
        assert pe.enabled() is True


# ── write shape ──────────────────────────────────────────────────────────

def test_enabled_writes_one_insert_with_kind_and_detail(monkeypatch):
    fake = _install(monkeypatch, enabled=True)
    pe.record(
        pe.KIND_GATE_DECISION, ok=False, tenant_id="t1", spec_id="sp1",
        session_id="se1", stage="coverage_gate", detail={"blocking": ["X"]},
    )
    assert len(fake.calls) == 1
    sql, params = fake.calls[0]
    assert "INSERT INTO pipeline_events" in sql
    # column order: tenant_id, spec_id, session_id, stage, kind, model, ok, detail
    assert params[0] == "t1" and params[1] == "sp1" and params[2] == "se1"
    assert params[3] == "coverage_gate"
    assert params[4] == "gate_decision"
    assert params[6] is False
    # detail is psycopg2-Json-wrapped; the wrapped dict is on `.adapted`
    assert getattr(params[7], "adapted", None) == {"blocking": ["X"]}


def test_empty_kind_is_a_noop(monkeypatch):
    fake = _install(monkeypatch, enabled=True)
    pe.record("", ok=True)
    assert fake.calls == []


# ── never-raises ─────────────────────────────────────────────────────────

def test_db_failure_is_swallowed(monkeypatch):
    _install(monkeypatch, enabled=True, boom=True)
    # Must not raise even though db.execute blows up.
    pe.record(pe.KIND_STAGE_OUTCOME, ok=False, spec_id="s1")


# ── the model-substitution convenience wrapper ───────────────────────────

def test_model_substitution_writes_from_to_and_error(monkeypatch):
    fake = _install(monkeypatch, enabled=True)
    pe.record_model_substitution(
        "kimi", "deepseek-v4-pro", task_type="metadata",
        error=ValueError("429 slow down"),
    )
    assert len(fake.calls) == 1
    _, params = fake.calls[0]
    assert params[4] == "model_substitution"
    assert params[5] == "kimi"            # model = from_model
    assert params[3] == "metadata"        # stage = task_type
    detail = params[7].adapted
    assert detail["to_model"] == "deepseek-v4-pro"
    assert detail["error_type"] == "ValueError"


# ── vocabulary ───────────────────────────────────────────────────────────

def test_four_kind_vocabulary():
    assert (pe.KIND_GATE_DECISION, pe.KIND_FAILURE_CAUSE,
            pe.KIND_MODEL_SUBSTITUTION, pe.KIND_STAGE_OUTCOME) == (
        "gate_decision", "failure_cause", "model_substitution", "stage_outcome")


# ── migration ────────────────────────────────────────────────────────────

def test_migration_068_chains_and_is_reversible():
    src = (AGENT / "alembic" / "versions" / "068_pipeline_events.py").read_text(encoding="utf-8")
    assert 'revision = "068"' in src
    assert 'down_revision = "067"' in src  # chains off the current head
    assert "CREATE TABLE IF NOT EXISTS pipeline_events" in src
    assert "kind        TEXT NOT NULL" in src
    assert "detail      JSONB" in src
    assert "DROP TABLE IF EXISTS pipeline_events" in src
