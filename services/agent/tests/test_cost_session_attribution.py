"""Cost attribution by session (2026-07-14 bill audit — the ~49% output hole).

spec-gen + discovery run BEFORE a spec row exists, so their charges landed
with spec_id=NULL and never appeared in any per-spec rollup — the biggest
driver of the meter's ~35% undercount vs the AWS bill. costs now carries
session_id (migration 075); every charge is tagged with it, and spec-gen
back-fills spec_id onto the session's NULL-spec rows the moment the spec is
created.
"""
from __future__ import annotations

import cost.context as ctx


# ── the billing context carries session_id ─────────────────────────────
def test_context_threads_session_id():
    tok = ctx.set_context(spec_id="s1", session_id="sess_abc", tenant_id="t")
    try:
        c = ctx.get()
        assert c.session_id == "sess_abc"
        assert c.spec_id == "s1"
    finally:
        ctx.reset(tok)


def test_update_merges_session_id_without_dropping_spec():
    tok = ctx.set_context(spec_id="s1", tenant_id="t")
    try:
        tok2 = ctx.update(session_id="sess_xyz")
        try:
            c = ctx.get()
            assert c.session_id == "sess_xyz"
            assert c.spec_id == "s1"          # preserved
            assert c.tenant_id == "t"         # preserved
        finally:
            ctx.reset(tok2)
    finally:
        ctx.reset(tok)


# ── charge() writes session_id into the costs row ───────────────────────
def test_charge_inserts_session_id(monkeypatch):
    from cost import meter

    captured = {}

    class _Cur:
        def execute(self, sql, params=None):
            if params and "INSERT INTO costs" in sql:
                captured["sql"] = sql
                captured["params"] = params

        def fetchone(self):
            return None

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    class _DB:
        def get_cursor(self):
            return _Cur()

    monkeypatch.setattr(meter, "db", _DB())
    meter.charge(spec_id=None, session_id="sess_pre", tenant_id="t",
                 kind="tokens", model="bedrock/us.anthropic.claude-sonnet-5",
                 input_tokens=100, output_tokens=2000)
    assert "session_id" in captured["sql"]
    assert "sess_pre" in captured["params"]
    assert None in captured["params"]  # spec_id NULL (pre-spec), as expected


# ── back-fill helper attributes a session's NULL-spec rows ──────────────
def test_backfill_updates_null_spec_rows(monkeypatch):
    from cost import meter

    calls = []

    class _Cur:
        def execute(self, sql, params=None):
            calls.append((sql, params))

        def fetchone(self):
            # (SUM(amount_cents), COUNT(*)) for the moved rows
            return {"coalesce": 1234, "count": 7}

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    class _DB:
        def get_cursor(self):
            return _Cur()

    monkeypatch.setattr(meter, "db", _DB())
    n = meter.attribute_session_costs_to_spec("sess_pre", "spec_new")
    assert n == 7
    # First statement moves the rows (spec_id NULL/empty only), second bumps
    # the spec's running total by the moved cents.
    move_sql, move_params = calls[0]
    assert "UPDATE costs" in move_sql and "spec_id IS NULL" in move_sql
    assert move_params == ("spec_new", "sess_pre")
    bump_sql, bump_params = calls[1]
    assert "cost_cents_running" in bump_sql
    assert bump_params == (1234, "spec_new")


def test_backfill_noops_on_missing_args(monkeypatch):
    from cost import meter
    monkeypatch.setattr(meter, "db", None)  # must not even touch db
    assert meter.attribute_session_costs_to_spec("", "spec") == 0
    assert meter.attribute_session_costs_to_spec("sess", "") == 0


def test_migration_075_adds_session_id():
    import pathlib
    p = pathlib.Path(__file__).parent.parent / "alembic/versions/075_costs_session_id.py"
    src = p.read_text()
    assert 'ADD COLUMN IF NOT EXISTS session_id' in src
    assert 'ix_costs_session_ts' in src
    assert 'down_revision = "074"' in src
