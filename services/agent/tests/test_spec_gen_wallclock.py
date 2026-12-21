"""R2 (2026-07-16) — spec_gen wall-clock ceiling. Tests the ops-tunable knob:
flag > env > default, floored. The timeout itself is a stdlib asyncio.wait_for
wrap around handle_spec_gen_job in run_spec_gen.
"""
from job_queue import worker


def test_default_is_900(monkeypatch):
    monkeypatch.delenv("SQ_SPEC_GEN_WALLCLOCK_SEC", raising=False)
    import flags
    # flag store returns the passed default when unset
    monkeypatch.setattr(flags, "get", lambda k, default=None: default)
    assert worker._spec_gen_wallclock_sec() == 900


def test_env_override(monkeypatch):
    monkeypatch.setenv("SQ_SPEC_GEN_WALLCLOCK_SEC", "600")
    import flags
    monkeypatch.setattr(flags, "get", lambda k, default=None: default)
    assert worker._spec_gen_wallclock_sec() == 600


def test_flag_beats_env(monkeypatch):
    monkeypatch.setenv("SQ_SPEC_GEN_WALLCLOCK_SEC", "600")
    import flags
    monkeypatch.setattr(flags, "get", lambda k, default=None: "300")
    assert worker._spec_gen_wallclock_sec() == 300     # live flag wins


def test_floored_at_120(monkeypatch):
    import flags
    monkeypatch.setattr(flags, "get", lambda k, default=None: "5")
    assert worker._spec_gen_wallclock_sec() == 120     # never bind a real run too tight


def test_never_raises_on_bad_value(monkeypatch):
    import flags
    monkeypatch.setattr(flags, "get", lambda k, default=None: "not-an-int")
    assert worker._spec_gen_wallclock_sec() == 900     # falls back to default
