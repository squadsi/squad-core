"""The per-request cost cap counts sub-cent model calls (judges' page acceptance, 25 Dec 2026).

DeepSeek v4-flash through the `cheapest` preset: 66 calls, every one under half a cent. The running total
the cap read (`v2_sessions.cost_cents_running`) added each call rounded to whole cents, so it stayed at 0
while the precise ledger had 1.953 cents, and a 1-cent cap (`tenants.cost_cap_cents_per_spec`) never fired.
Now the running total is kept in micro-dollars (`cost_micros_running`, alembic 116) and the cap compares
micro-dollars.
"""
from __future__ import annotations

import pytest

from cost import meter

SPEC = "spec_cap_micros"


class _FakeDB:
    """v2_sessions (one live row) + tenants.cost_cap_cents_per_spec, enough SQL for charge() and cap_status()."""

    def __init__(self, cap_cents, cents=0, micros=None, micros_column=True):
        self.cap = cap_cents
        self.cents = cents
        self.micros = micros            # None = a row written before alembic 116
        self.micros_column = micros_column
        self.sql = []

    def get_cursor(self, *a, **k):
        return _FakeCur(self)


class _FakeCur:
    def __init__(self, fdb):
        self.d = fdb
        self.rowcount = 0
        self._row = None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, params=()):
        d = self.d
        d.sql.append((sql, params))
        if "cost_micros_running" in sql and not d.micros_column:
            raise Exception('column "cost_micros_running" does not exist')
        if sql.lstrip().startswith("UPDATE v2_sessions"):
            if "cost_micros_running" in sql:
                add_c, add_m, _spec = params
                base = d.micros if d.micros is not None else d.cents * 10_000
                d.micros = base + add_m
            else:
                add_c, _spec = params
            d.cents += add_c
            self.rowcount = 1
        elif "FROM v2_sessions" in sql:
            if "cost_micros_running" in sql:
                self._row = {"used": d.micros if d.micros is not None else d.cents * 10_000}
            else:
                self._row = {"used": d.cents}
        elif "cost_cap_cents_per_spec" in sql:
            self._row = {"cost_cap_cents_per_spec": d.cap}
        else:
            self._row = None
            self.rowcount = 1

    def fetchone(self):
        return self._row


@pytest.fixture
def fake(monkeypatch):
    def make(**kw):
        fdb = _FakeDB(**kw)
        monkeypatch.setattr(meter.db, "get_cursor", fdb.get_cursor)
        monkeypatch.setattr(meter, "_insert_cost_row", lambda cur, row, attr: None)
        monkeypatch.setattr(meter, "_attribute", lambda *a: (*a[:7], dict(a[7] or {})))
        monkeypatch.setitem(meter._MICROS_COL, "on", True)
        return fdb
    return make


def _deepseek_call(monkeypatch, micros):
    """One token row priced like a DeepSeek v4-flash call: `micros` micro-dollars (under half a cent)."""
    monkeypatch.setattr(meter, "_cents_from_tokens", lambda **k: 0)
    monkeypatch.setattr(meter, "_micros_for_charge", lambda *a, **k: micros)
    return meter.charge(spec_id=SPEC, tenant_id="t1", kind="tokens", model="deepseek/deepseek-v4-flash",
                        input_tokens=9000, output_tokens=300)


def test_sub_cent_calls_reach_a_one_cent_cap(fake, monkeypatch):
    fdb = fake(cap_cents=1)
    for _ in range(3):
        assert _deepseek_call(monkeypatch, 3_000) == 0          # 0.3 cents → 0 whole cents (the old blind spot)
    st = meter.cap_status(spec_id=SPEC, tenant_id="t1")
    assert fdb.cents == 0                                        # the cents total still says nothing was spent
    assert st["used_micros"] == 9_000 and st["within_cap"] is True
    _deepseek_call(monkeypatch, 3_000)                           # 1.2 cents in total
    st = meter.cap_status(spec_id=SPEC, tenant_id="t1")
    assert st["used_micros"] == 12_000
    assert st["within_cap"] is False                             # the cap fires
    assert st["used_cents"] == 1 and st["cap_cents"] == 1 and st["remaining_cents"] == 0
    assert st["ratio"] == pytest.approx(1.2)


def test_the_judges_run_66_calls_under_half_a_cent(fake, monkeypatch):
    """66 rows, 1.953 cents in the precise ledger: the cap must fire long before the end."""
    fake(cap_cents=1)
    fired_at = None
    for i in range(1, 67):
        _deepseek_call(monkeypatch, 296)                         # 66 × 296 ≈ 19,536 micro-dollars = 1.95 cents
        if fired_at is None and not meter.cap_status(spec_id=SPEC, tenant_id="t1")["within_cap"]:
            fired_at = i
    assert fired_at is not None and fired_at <= 34


def test_enforce_cap_compares_micro_dollars(fake, monkeypatch):
    fake(cap_cents=1, micros=8_000)
    monkeypatch.setattr(meter, "_cents_from_tokens", lambda **k: 0)
    monkeypatch.setattr(meter, "_micros_for_charge", lambda *a, **k: 3_000)
    with pytest.raises(meter.CapBlocked):
        meter.charge(spec_id=SPEC, tenant_id="t1", kind="tokens", model="deepseek/deepseek-v4-flash",
                     input_tokens=1, output_tokens=1, enforce_cap=True)


def test_exactly_at_the_cap_is_over(fake, monkeypatch):
    fake(cap_cents=1)
    _deepseek_call(monkeypatch, 5_000)
    assert meter.cap_status(spec_id=SPEC, tenant_id="t1")["within_cap"] is True
    _deepseek_call(monkeypatch, 5_000)                           # exactly 1 cent used: no new call may start
    assert meter.cap_status(spec_id=SPEC, tenant_id="t1")["within_cap"] is False


def test_row_from_before_the_migration_keeps_its_cents(fake, monkeypatch):
    fdb = fake(cap_cents=10, cents=5, micros=None)
    assert meter.cap_status(spec_id=SPEC, tenant_id="t1")["used_micros"] == 50_000
    _deepseek_call(monkeypatch, 3_000)
    assert fdb.micros == 53_000                                  # seeded from the 5 cents, then the precise call
    assert meter.cap_status(spec_id=SPEC, tenant_id="t1")["used_micros"] == 53_000


def test_whole_cent_charges_still_count(fake):
    fdb = fake(cap_cents=3)
    meter.charge(spec_id=SPEC, tenant_id="t1", kind="misc", amount_cents=2)
    assert fdb.cents == 2 and fdb.micros == 20_000
    assert meter.cap_status(spec_id=SPEC, tenant_id="t1")["within_cap"] is True
    meter.charge(spec_id=SPEC, tenant_id="t1", kind="misc", amount_cents=1)
    assert meter.cap_status(spec_id=SPEC, tenant_id="t1")["within_cap"] is False


def test_install_without_migration_116_falls_back_to_cents(fake, monkeypatch):
    fdb = fake(cap_cents=1, micros_column=False)
    meter.charge(spec_id=SPEC, tenant_id="t1", kind="misc", amount_cents=1)
    assert fdb.cents == 1                                        # the cents total and the cost row are not lost
    assert meter._MICROS_COL["on"] is False
    st = meter.cap_status(spec_id=SPEC, tenant_id="t1")
    assert st["used_micros"] == 10_000 and st["within_cap"] is False


def test_cap_status_retries_when_the_column_is_missing(fake):
    fdb = fake(cap_cents=2, cents=1, micros_column=False)
    st = meter.cap_status(spec_id=SPEC, tenant_id="t1")
    assert st["used_cents"] == 1 and st["within_cap"] is True
    assert meter._MICROS_COL["on"] is False
    assert any("SUM(cost_cents_running)" in s for s, _p in fdb.sql)


def test_zero_cost_telemetry_rows_do_not_touch_the_running_total(fake, monkeypatch):
    fdb = fake(cap_cents=1)
    _deepseek_call(monkeypatch, 0)
    assert not any(s.lstrip().startswith("UPDATE v2_sessions") for s, _p in fdb.sql)


def test_pre_call_hook_blocks_after_sub_cent_calls(fake, monkeypatch):
    """litellm_hook's pre-call check (SQ_ENFORCE_COST_CAP, default on) reads cap_status: with the precise total
    it now raises CapBlocked before the next DeepSeek call."""
    from cost import context as cctx
    from cost import litellm_hook as hook
    fake(cap_cents=1)
    for _ in range(4):
        _deepseek_call(monkeypatch, 3_000)
    marked = []
    monkeypatch.setattr(hook, "_mark_spec_cap_exceeded", lambda s, u, c: marked.append((s, u, c)))
    monkeypatch.setenv("SQ_ENFORCE_COST_CAP", "true")
    calls = []

    def completion(*a, **k):
        calls.append(k)
        return None

    wrapped = hook._wrap_completion(completion)
    with cctx.scope(tenant_id="t1", spec_id=SPEC):
        with pytest.raises(meter.CapBlocked):
            wrapped(model="deepseek/deepseek-v4-flash", messages=[])
    assert calls == [] and marked == [(SPEC, 1, 1)]
