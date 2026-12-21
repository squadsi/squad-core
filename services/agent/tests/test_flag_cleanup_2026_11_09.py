"""Flag cleanup 2026-11-09 (Alex-approved): default-ON pins + the no-restart rollback switch.

flags.env_or_flag: env (set, non-empty) > feature_flags row (key = env name) > default.
"""
import pytest


@pytest.fixture
def store(monkeypatch):
    import flags.service as fs
    rows: dict = {}
    monkeypatch.setattr(fs, "get", lambda key, tenant_id=None, user_id=None, default=None, **k:
                        rows.get((key, tenant_id), rows.get((key, None), default)))
    return rows


def test_env_or_flag_resolution_order(monkeypatch, store):
    from flags import env_or_flag
    monkeypatch.delenv("SQ_X_TEST", raising=False)
    assert env_or_flag("SQ_X_TEST", "on") == "on"                 # nothing set → default
    store[("SQ_X_TEST", None)] = "OFF"
    assert env_or_flag("SQ_X_TEST", "on") == "off"                # global store row (rollback, no restart)
    store[("SQ_X_TEST", "t1")] = "shadow"
    assert env_or_flag("SQ_X_TEST", "on", tenant_id="t1") == "shadow"
    monkeypatch.setenv("SQ_X_TEST", " Apply ")
    assert env_or_flag("SQ_X_TEST", "on", tenant_id="t1") == "apply"  # env wins
    monkeypatch.setenv("SQ_X_TEST", "")
    assert env_or_flag("SQ_X_TEST", "on") == "off"                # empty env → store


def test_env_or_flag_never_raises(monkeypatch):
    import flags.service as fs
    from flags import env_or_flag

    def boom(*a, **k):
        raise RuntimeError("store down")
    monkeypatch.setattr(fs, "get", boom)
    monkeypatch.delenv("SQ_X_TEST", raising=False)
    assert env_or_flag("SQ_X_TEST", "on") == "on"


def test_vibe_flags_default_on_tenant_off_wins(monkeypatch):
    import claude_runner as cr
    import flags.service as fs
    monkeypatch.setattr(fs, "_resolve", lambda key, tenant_id=None, user_id=None:
                        "false" if tenant_id == "t_off" else None)
    assert cr._exec_vibe_store_on("t1") is True
    assert cr._exec_vibe_store_on("t_off") is False


def test_no_progress_stop_stays_off():
    # NOT enabled on purpose: its idle counter resets only on write_file, but the executor edits through
    # bash (prod 7d: 340/393 runs had 0 write_file; 32/35 long ones shipped a PR) — it would cut real work.
    import claude_runner as cr
    from flags.registry import FLAGS
    assert FLAGS["SQ_NO_PROGRESS_STOP"]["default"] is None
    assert '(os.getenv("SQ_NO_PROGRESS_STOP", "") or "")' in open(cr.__file__, encoding="utf-8").read()
