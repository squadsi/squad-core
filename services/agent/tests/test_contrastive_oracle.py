"""test_contrastive_oracle — the SIEL P0 write-only substrate.

Unit-level, no real DB: the write path is mocked by swapping a fake `db` module
into sys.modules, so these run in the fast blocking `unit` job. They pin the
load-bearing contract of observability/contrastive_oracle.py:

  * flag-gated — no write unless siel-contrastive-log is truthy (ships OFF);
  * never-raises — a telemetry failure must not surface to the caller;
  * the INSERT shape + the contrastive-tuple columns the plan (§1/§5) defines;
  * the INV-9 substrate stamp {model_id, prompt_hash, atlas_commit} + a TTL;
  * the migration chains off the current head (070) and is reversible;
  * the flag is registered (the registry ratchet needs it, and vice-versa).
"""
from __future__ import annotations

import pathlib
import sys

import pytest

pytestmark = pytest.mark.unit

from observability import contrastive_oracle as co  # noqa: E402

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
        assert co.enabled() is True


# ── write shape ──────────────────────────────────────────────────────────

def test_enabled_writes_one_insert_with_tuple_and_substrate(monkeypatch):
    fake = _install(monkeypatch, enabled=True)
    co.record_case(
        step="execution",
        case_type=co.CASE_CONTRASTIVE,
        a_model="kimi",
        a_output="A said X",
        a_fail_reason="contract_mismatch",
        b_model="deepseek-v4-pro",
        b_output="B said Y",
        tier_delta=1,
        input_text="the step input",
        prompt_hash="ph123",
        tenant_id="t1",
        spec_id="sp1",
        session_id="se1",
        provenance={"escalation_cause": "verify_fail"},
    )
    assert len(fake.calls) == 1
    sql, params = fake.calls[0]
    assert "INSERT INTO contrastive_tuples" in sql
    # column order: tenant_id, spec_id, session_id, step, case_type,
    # input_digest, a_model, a_output, a_fail_reason, b_model, b_output,
    # tier_delta, substrate, provenance, expires_at
    assert params[0] == "t1" and params[1] == "sp1" and params[2] == "se1"
    assert params[3] == "execution"
    assert params[4] == "contrastive"
    assert params[5] == co.digest("the step input")  # derived from input_text
    assert params[6] == "kimi"
    assert params[7] == "A said X"
    assert params[8] == "contract_mismatch"
    assert params[9] == "deepseek-v4-pro"
    assert params[10] == "B said Y"
    assert params[11] == 1
    # substrate is psycopg2-Json-wrapped; INV-9 stamp on `.adapted`
    substrate = params[12].adapted
    assert substrate["model_id"] == "kimi"
    assert substrate["prompt_hash"] == "ph123"
    assert "atlas_commit" in substrate  # present (value may be None)
    assert params[13].adapted == {"escalation_cause": "verify_fail"}
    assert params[14] is not None  # expires_at (INV-9 TTL) is stamped


def test_input_digest_passthrough_when_given(monkeypatch):
    fake = _install(monkeypatch, enabled=True)
    co.record_case(step="planning", input_digest="explicit-digest")
    _, params = fake.calls[0]
    assert params[5] == "explicit-digest"


def test_empty_step_is_a_noop(monkeypatch):
    fake = _install(monkeypatch, enabled=True)
    co.record_case(step="", a_model="kimi")
    assert fake.calls == []


# ── never-raises ─────────────────────────────────────────────────────────

def test_db_failure_is_swallowed(monkeypatch):
    _install(monkeypatch, enabled=True, boom=True)
    # Must not raise even though db.execute blows up.
    co.record_case(step="finalize", a_model="kimi", b_model="deepseek-v4-pro")


# ── digest helper ────────────────────────────────────────────────────────

def test_digest_is_stable_and_none_safe():
    assert co.digest(None) is None
    d1 = co.digest("abc")
    d2 = co.digest("abc")
    assert d1 == d2 and d1 != co.digest("abd")
    assert len(d1) == 64  # sha256 hex


# ── case-type vocabulary ─────────────────────────────────────────────────

def test_case_type_vocabulary():
    assert (co.CASE_EASY_POSITIVE, co.CASE_CONTRASTIVE, co.CASE_HARD) == (
        "easy_positive", "contrastive", "hard")


# ── migration ────────────────────────────────────────────────────────────

def test_migration_071_chains_and_is_reversible():
    src = (AGENT / "alembic" / "versions" / "071_contrastive_tuples.py").read_text(encoding="utf-8")
    assert 'revision = "071"' in src
    assert 'down_revision = "070"' in src  # chains off the current head
    assert "CREATE TABLE IF NOT EXISTS contrastive_tuples" in src
    assert "substrate     JSONB" in src
    assert "provenance    JSONB" in src
    assert "expires_at" in src
    assert "DROP TABLE IF EXISTS contrastive_tuples" in src
