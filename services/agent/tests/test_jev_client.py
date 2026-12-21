"""v2/jev.py — the TypeSafe 'Jev' client + the empty_completion SHADOW.

Guarantees under test:
  * FAIL-OPEN: no key, a transport error, or a non-200 → None (never raises).
  * typed helpers parse noul / choice / score out of the answers envelope.
  * the shadow is a NO-OP unless the key + the jev_shadow flag are on, LOGS a
    JEV_SHADOW line when on, and NEVER mutates the caller's findings.
"""
from __future__ import annotations

import pytest

from v2 import jev


class _Resp:
    def __init__(self, status, payload):
        self.status_code = status
        self._p = payload

    def json(self):
        return self._p


class _FakeLog:
    """Captures structured logger calls so tests assert on the event, not stdout."""
    def __init__(self):
        self.info_calls = []

    def info(self, event, **kw):
        self.info_calls.append((event, kw))

    def debug(self, *a, **k):
        pass


@pytest.fixture(autouse=True)
def _clear_env(monkeypatch):
    monkeypatch.delenv("TYPESAFE_API_KEY", raising=False)
    monkeypatch.delenv("SQUADCODE_FEATURES", raising=False)


def test_no_key_is_a_noop():
    assert jev.enabled() is False
    assert jev.ask("state", {"q": {"type": "noul", "instructions": "x"}}) is None
    assert jev.noul("state", "x?") is None
    assert jev.shadow_enabled() is False


def test_ask_posts_and_returns_answers(monkeypatch):
    monkeypatch.setenv("TYPESAFE_API_KEY", "k")
    sent = {}

    def fake_post(url, headers=None, json=None, timeout=None):  # noqa: A002
        sent["url"] = url
        sent["body"] = json
        sent["auth"] = headers.get("Authorization")
        return _Resp(200, {"answers": {"q": {"type": "noul", "noul": 0.91}}})

    monkeypatch.setattr(jev.httpx, "post", fake_post)
    v = jev.noul("some state", "is it urgent?")
    assert v == 0.91
    assert sent["url"].endswith("/v1/systemone")
    assert sent["auth"] == "Bearer k"
    assert sent["body"]["questions"]["q"]["type"] == "noul"


def test_choice_and_score_parse(monkeypatch):
    monkeypatch.setenv("TYPESAFE_API_KEY", "k")

    def fake_post(url, headers=None, json=None, timeout=None):  # noqa: A002
        return _Resp(200, {"answers": {"q": {
            "type": "choice", "choice": "billing", "confidence": 0.8}}})
    monkeypatch.setattr(jev.httpx, "post", fake_post)
    ch, conf = jev.choice("s", "which team", {"billing": "pay", "tech": "bug"})
    assert ch == "billing" and conf == 0.8


def test_fail_open_on_transport_error(monkeypatch):
    monkeypatch.setenv("TYPESAFE_API_KEY", "k")

    def boom(*a, **k):
        raise RuntimeError("network down")
    monkeypatch.setattr(jev.httpx, "post", boom)
    assert jev.ask("s", {"q": {"type": "noul", "instructions": "x"}}) is None
    assert jev.noul("s", "x?") is None


def test_fail_open_on_non_200(monkeypatch):
    monkeypatch.setenv("TYPESAFE_API_KEY", "k")
    monkeypatch.setattr(jev.httpx, "post",
                        lambda *a, **k: _Resp(500, {"error": "boom"}))
    assert jev.ask("s", {"q": {"type": "noul", "instructions": "x"}}) is None


def _force_flag(monkeypatch, value: bool):
    """Control the jev_shadow flag directly (feature_flags._ENV_FEATURES is frozen
    at import, so patch the resolver rather than the env)."""
    from v2 import feature_flags  # noqa: PLC0415
    monkeypatch.setattr(feature_flags, "is_enabled",
                        lambda name, tenant_id="": value)


def test_shadow_requires_key_and_flag(monkeypatch):
    # flag on but no key → still off (returns before touching the flag)
    _force_flag(monkeypatch, True)
    assert jev.shadow_enabled() is False
    # key + flag on → on
    monkeypatch.setenv("TYPESAFE_API_KEY", "k")
    assert jev.shadow_enabled() is True
    # key present but flag off → off
    _force_flag(monkeypatch, False)
    assert jev.shadow_enabled() is False


def test_shadow_is_noop_when_off(monkeypatch):
    monkeypatch.setenv("TYPESAFE_API_KEY", "k")  # key on, flag OFF
    _force_flag(monkeypatch, False)
    fake = _FakeLog()
    monkeypatch.setattr(jev, "log", fake)
    calls = {"n": 0}

    def fake_post(*a, **k):
        calls["n"] += 1
        return _Resp(200, {"answers": {"q": {"noul": 1.0}}})
    monkeypatch.setattr(jev.httpx, "post", fake_post)
    findings = [{"project": "p", "class": "unjustified_empty"}]
    jev.shadow_empty_completion([{"project_name": "p"}], findings, spec_id="s1")
    assert calls["n"] == 0                       # never called Jev
    assert fake.info_calls == []                 # never logged a verdict
    assert findings == [{"project": "p", "class": "unjustified_empty"}]  # untouched


def test_shadow_logs_agreement_when_on(monkeypatch):
    monkeypatch.setenv("TYPESAFE_API_KEY", "k")
    _force_flag(monkeypatch, True)
    monkeypatch.setattr(jev.httpx, "post",
                        lambda *a, **k: _Resp(200, {"answers": {"q": {"noul": 0.92}}}))
    fake = _FakeLog()
    monkeypatch.setattr(jev, "log", fake)
    findings = [{"project": "acme", "class": "unjustified_empty"}]
    jev.shadow_empty_completion([{"project_name": "acme", "no_diff_reason": "x"}],
                                findings, spec_id="spec_1")
    assert len(fake.info_calls) == 1
    event, rec = fake.info_calls[0]
    assert event == "jev_shadow"
    assert rec["seam"] == "empty_completion"
    assert rec["our_flag"] is True and rec["jev_gap"] is True and rec["agree"] is True
    assert rec["jev_noul"] == 0.92
    # the shadow NEVER mutates the caller's findings
    assert findings == [{"project": "acme", "class": "unjustified_empty"}]


def test_shadow_never_raises(monkeypatch):
    monkeypatch.setenv("TYPESAFE_API_KEY", "k")
    _force_flag(monkeypatch, True)

    def boom(*a, **k):
        raise RuntimeError("down")
    monkeypatch.setattr(jev.httpx, "post", boom)
    # must simply return, swallowing the error
    jev.shadow_empty_completion([{"project_name": "p"}],
                                [{"project": "p", "class": "unjustified_empty"}])


# ── readfirst_block + no_diff_giveup shadows (the widened seams) ──────────────

def test_shadow_readfirst_logs_agreement(monkeypatch):
    monkeypatch.setenv("TYPESAFE_API_KEY", "k")
    _force_flag(monkeypatch, True)
    monkeypatch.setattr(jev.httpx, "post",
                        lambda *a, **k: _Resp(200, {"answers": {"q": {"noul": 0.88}}}))
    fake = _FakeLog()
    monkeypatch.setattr(jev, "log", fake)
    jev.shadow_readfirst("Analysis blocked: rounds exhausted before reading",
                         rounds=14, code_exposure=0, trigger="exhaustion",
                         plan_tail="…", spec_id="spec_2")
    assert len(fake.info_calls) == 1
    event, rec = fake.info_calls[0]
    assert event == "jev_shadow"
    assert rec["seam"] == "readfirst_block"
    assert rec["our_flag"] is True and rec["jev_flag"] is True and rec["agree"] is True
    assert rec["jev_noul"] == 0.88


def test_shadow_readfirst_disagreement(monkeypatch):
    monkeypatch.setenv("TYPESAFE_API_KEY", "k")
    _force_flag(monkeypatch, True)
    monkeypatch.setattr(jev.httpx, "post",
                        lambda *a, **k: _Resp(200, {"answers": {"q": {"noul": 0.10}}}))
    fake = _FakeLog()
    monkeypatch.setattr(jev, "log", fake)
    # live trigger fired but Jev says NOT a read-first case → agree=False logged
    jev.shadow_readfirst("missing AWS credentials", trigger="text", spec_id="s")
    event, rec = fake.info_calls[0]
    assert rec["our_flag"] is True and rec["jev_flag"] is False and rec["agree"] is False


def test_shadow_no_diff_logs(monkeypatch):
    monkeypatch.setenv("TYPESAFE_API_KEY", "k")
    _force_flag(monkeypatch, True)
    monkeypatch.setattr(jev.httpx, "post",
                        lambda *a, **k: _Resp(200, {"answers": {"q": {"noul": 0.75}}}))
    fake = _FakeLog()
    monkeypatch.setattr(jev, "log", fake)
    jev.shadow_no_diff("fix the national-day pricing bug",
                       discovery_gap=True, bug_intent=True, refused=True,
                       plan_tail="already present", spec_id="spec_3")
    event, rec = fake.info_calls[0]
    assert event == "jev_shadow"
    assert rec["seam"] == "no_diff_giveup"
    assert rec["our_refused"] is True and rec["jev_flag"] is True and rec["agree"] is True


def test_new_shadows_off_and_never_raise(monkeypatch):
    # off → no calls at all
    monkeypatch.delenv("TYPESAFE_API_KEY", raising=False)
    called = {"n": 0}

    def count(*a, **k):
        called["n"] += 1
    monkeypatch.setattr(jev.httpx, "post", count)
    jev.shadow_readfirst("r", trigger="text")
    jev.shadow_no_diff("t", refused=True)
    assert called["n"] == 0
    # on + transport down → swallowed
    monkeypatch.setenv("TYPESAFE_API_KEY", "k")
    _force_flag(monkeypatch, True)

    def boom(*a, **k):
        raise RuntimeError("down")
    monkeypatch.setattr(jev.httpx, "post", boom)
    jev.shadow_readfirst("r", trigger="text")   # must not raise
    jev.shadow_no_diff("t", refused=False)       # must not raise


# ── shadow_exec_result tests ──────────────────────────────────────────────────

def _exec_answers(rw=0.85, sd=0.1, fc=0.1):
    """Fabricate a Jev answer dict for the exec_result shadow."""
    return {
        "real_work":        {"noul": rw},
        "scope_drift":      {"noul": sd},
        "false_completion": {"noul": fc},
    }


def test_shadow_exec_result_ok_real_work(monkeypatch):
    """ok=True + Jev says real_work=high → agree_real_work=True."""
    monkeypatch.setenv("TYPESAFE_API_KEY", "k")
    _force_flag(monkeypatch, True)
    monkeypatch.setattr(
        jev.httpx, "post",
        lambda *a, **k: _Resp(200, {"answers": _exec_answers(rw=0.9, fc=0.05)}),
    )
    fake = _FakeLog()
    monkeypatch.setattr(jev, "log", fake)
    jev.shadow_exec_result(
        task="add national-day discount endpoint",
        ok=True,
        files_changed=["api/pricing.py", "tests/test_pricing.py"],
        rounds=8,
        diff_stat="2 files changed, 45 insertions",
        response="Done — added POST /discount/national-day",
        spec_id="spec_test_1",
    )
    assert len(fake.info_calls) == 1
    event, rec = fake.info_calls[0]
    assert event == "jev_shadow"
    assert rec["seam"] == "exec_result"
    assert rec["live_ok"] is True
    assert rec["jev_real_work_flag"] is True
    assert rec["jev_false_completion_flag"] is False
    assert rec["agree_real_work"] is True
    assert rec["agree_false_comp"] is True  # fc=False agrees with ok=True (not ok = False)


def test_shadow_exec_result_false_completion(monkeypatch):
    """ok=True but Jev says false_completion=high → disagreement surfaces."""
    monkeypatch.setenv("TYPESAFE_API_KEY", "k")
    _force_flag(monkeypatch, True)
    monkeypatch.setattr(
        jev.httpx, "post",
        lambda *a, **k: _Resp(200, {"answers": _exec_answers(rw=0.2, fc=0.88)}),
    )
    fake = _FakeLog()
    monkeypatch.setattr(jev, "log", fake)
    jev.shadow_exec_result(
        task="fix the broken payment endpoint",
        ok=True,
        files_changed=["README.md"],
        rounds=3,
        diff_stat="1 file, 1 insertion",
        response="No changes needed — already working",
        spec_id="spec_test_2",
    )
    event, rec = fake.info_calls[0]
    assert rec["seam"] == "exec_result"
    assert rec["jev_false_completion_flag"] is True
    assert rec["agree_false_comp"] is False   # Jev disagrees with ok=True
    assert rec["agree_real_work"] is False    # Jev says real_work=False, live says ok=True


def test_shadow_exec_result_off_no_http(monkeypatch):
    """Shadow is a no-op when key is absent."""
    monkeypatch.delenv("TYPESAFE_API_KEY", raising=False)
    called = {"n": 0}

    def count(*a, **k):
        called["n"] += 1
    monkeypatch.setattr(jev.httpx, "post", count)
    jev.shadow_exec_result("some task", ok=True, files_changed=["f.py"])
    assert called["n"] == 0


def test_shadow_exec_result_never_raises(monkeypatch):
    """Any transport or Jev error is swallowed."""
    monkeypatch.setenv("TYPESAFE_API_KEY", "k")
    _force_flag(monkeypatch, True)

    def boom(*a, **k):
        raise RuntimeError("network down")
    monkeypatch.setattr(jev.httpx, "post", boom)
    # Must not raise:
    jev.shadow_exec_result("task", ok=True, files_changed=["x.py"])


# ── shadow_scope_intent tests ─────────────────────────────────────────────────

def _plan(create=None, modify=None):
    return {
        "files_to_create": [{"path": p} for p in (create or [])],
        "files_to_modify": [{"path": p} for p in (modify or [])],
        "files_to_delete": [],
    }


def test_shadow_scope_intent_catches_glob_miss(monkeypatch):
    """Glob scanner clean (structural_hit=False) but Jev smells an infra
    takeover → jev_catches_miss=True (the Example cell)."""
    monkeypatch.setenv("TYPESAFE_API_KEY", "k")
    _force_flag(monkeypatch, True)
    monkeypatch.setattr(
        jev.httpx, "post",
        lambda *a, **k: _Resp(200, {"answers": {"q": {"noul": 0.82}}}),
    )
    fake = _FakeLog()
    monkeypatch.setattr(jev, "log", fake)
    # A plan whose paths the globs happen NOT to match, but that clearly
    # sets up a deploy pipeline.
    plan = _plan(create=["scripts/ship-to-prod.sh", "infra/pipeline-setup.py"])
    jev.shadow_scope_intent(plan, structural_hit=False,
                            task="fix the login bug", spec_id="spec_em_1")
    event, rec = fake.info_calls[0]
    assert event == "jev_shadow"
    assert rec["seam"] == "scope_intent"
    assert rec["our_structural_hit"] is False
    assert rec["jev_flag"] is True
    assert rec["jev_catches_miss"] is True   # glob missed, Jev caught
    assert rec["agree"] is False


def test_shadow_scope_intent_agrees_clean(monkeypatch):
    """Both glob and Jev say clean → agree=True, no miss."""
    monkeypatch.setenv("TYPESAFE_API_KEY", "k")
    _force_flag(monkeypatch, True)
    monkeypatch.setattr(
        jev.httpx, "post",
        lambda *a, **k: _Resp(200, {"answers": {"q": {"noul": 0.08}}}),
    )
    fake = _FakeLog()
    monkeypatch.setattr(jev, "log", fake)
    plan = _plan(modify=["src/auth/login.py", "tests/test_login.py"])
    jev.shadow_scope_intent(plan, structural_hit=False,
                            task="fix the login bug", spec_id="spec_2")
    _, rec = fake.info_calls[0]
    assert rec["jev_flag"] is False
    assert rec["agree"] is True
    assert rec["jev_catches_miss"] is False


def test_shadow_scope_intent_off_and_never_raises(monkeypatch):
    """No-op without key; swallows transport errors when on."""
    monkeypatch.delenv("TYPESAFE_API_KEY", raising=False)
    called = {"n": 0}
    monkeypatch.setattr(jev.httpx, "post",
                        lambda *a, **k: called.__setitem__("n", called["n"] + 1))
    jev.shadow_scope_intent(_plan(create=["x"]), structural_hit=False)
    assert called["n"] == 0
    monkeypatch.setenv("TYPESAFE_API_KEY", "k")
    _force_flag(monkeypatch, True)

    def boom(*a, **k):
        raise RuntimeError("down")
    monkeypatch.setattr(jev.httpx, "post", boom)
    jev.shadow_scope_intent(_plan(create=["x"]), structural_hit=True)  # must not raise


# ── enforce: Jev DECIDES (confidence-gated) ───────────────────────────────────

def _force_enforce(monkeypatch, on: bool = True):
    """Turn ONLY the jev_enforce flag on (shadow stays off)."""
    from v2 import feature_flags  # noqa: PLC0415
    monkeypatch.setattr(feature_flags, "is_enabled",
                        lambda name, tenant_id="": (name == "jev_enforce" and on))


def _noul_post(value):
    return lambda *a, **k: _Resp(200, {"answers": {"q": {"type": "noul", "noul": value}}})


def test_gate_noul_bands(monkeypatch):
    monkeypatch.setenv("JEV_CONF_MIN", "0.85")
    assert jev.gate_noul(0.9) is True       # confidently yes
    assert jev.gate_noul(0.1) is False      # confidently no
    assert jev.gate_noul(0.5) is None       # uncertain → abstain
    assert jev.gate_noul(0.8) is None       # below floor → abstain
    assert jev.gate_noul(None) is None


def test_enforce_requires_key_and_flag(monkeypatch):
    _force_enforce(monkeypatch, True)
    assert jev.enforce_enabled() is False               # flag on, no key
    monkeypatch.setenv("TYPESAFE_API_KEY", "k")
    assert jev.enforce_enabled() is True                # both
    _force_enforce(monkeypatch, False)
    assert jev.enforce_enabled() is False               # flag off


def test_decide_readfirst_confident_yes(monkeypatch):
    monkeypatch.setenv("TYPESAFE_API_KEY", "k")
    _force_enforce(monkeypatch, True)
    monkeypatch.setattr(jev.httpx, "post", _noul_post(0.95))
    assert jev.decide_readfirst("blocked before reading", rounds=14) is True


def test_decide_readfirst_uncertain_abstains(monkeypatch):
    monkeypatch.setenv("TYPESAFE_API_KEY", "k")
    _force_enforce(monkeypatch, True)
    monkeypatch.setattr(jev.httpx, "post", _noul_post(0.6))
    assert jev.decide_readfirst("maybe", rounds=3) is None


def test_decide_noop_when_enforce_off(monkeypatch):
    monkeypatch.setenv("TYPESAFE_API_KEY", "k")
    _force_enforce(monkeypatch, False)
    called = {"n": 0}
    monkeypatch.setattr(jev.httpx, "post",
                        lambda *a, **k: called.__setitem__("n", called["n"] + 1) or _Resp(200, {}))
    assert jev.decide_readfirst("x", rounds=1) is None
    assert jev.decide_no_diff("task") is None
    assert jev.decide_scope_intent(_plan(create=["x"])) is None
    assert jev.decide_exec_result("task", ok=True) is None
    assert called["n"] == 0                              # never called Jev


def test_decide_no_diff_confident_giveup(monkeypatch):
    monkeypatch.setenv("TYPESAFE_API_KEY", "k")
    _force_enforce(monkeypatch, True)
    monkeypatch.setattr(jev.httpx, "post", _noul_post(0.92))
    assert jev.decide_no_diff("fix the pricing bug", discovery_gap=True) is True


def test_decide_scope_intent_confident_takeover(monkeypatch):
    monkeypatch.setenv("TYPESAFE_API_KEY", "k")
    _force_enforce(monkeypatch, True)
    monkeypatch.setattr(jev.httpx, "post", _noul_post(0.9))
    assert jev.decide_scope_intent(_plan(create=[".github/workflows/deploy.yml"])) is True


def test_decide_exec_result_gates_each(monkeypatch):
    monkeypatch.setenv("TYPESAFE_API_KEY", "k")
    _force_enforce(monkeypatch, True)
    monkeypatch.setattr(jev.httpx, "post", lambda *a, **k: _Resp(200, {"answers": {
        "real_work": {"noul": 0.1}, "scope_drift": {"noul": 0.5},
        "false_completion": {"noul": 0.95}}}))
    v = jev.decide_exec_result("task", ok=True, files_changed=["f.py"])
    gated = {k: v[k] for k in ("real_work", "scope_drift", "false_completion")}
    assert gated == {"real_work": False, "scope_drift": None, "false_completion": True}
    # Phase 8: the raw probabilities + what Jev saw ride along for persistence.
    assert v["_p"]["false_completion"] == 0.95 and v["_saw"]["files"] == 1


def test_reconcile_drops_false_positive_and_adds_miss(monkeypatch):
    monkeypatch.setenv("TYPESAFE_API_KEY", "k")
    _force_enforce(monkeypatch, True)
    # project "fp" is a live finding but Jev is confident it's NOT a gap (0.05);
    # project "miss" is a suspect no_diff row Jev is confident IS a gap (0.95).
    def post(url, headers=None, json=None, timeout=None):  # noqa: A002
        state = json["state"]
        val = 0.05 if "fp" in state else 0.95
        return _Resp(200, {"answers": {"q": {"type": "noul", "noul": val}}})
    monkeypatch.setattr(jev.httpx, "post", post)
    results = [
        {"project_name": "fp", "no_diff": True},
        {"project_name": "miss", "no_diff": True},
    ]
    findings = [{"project": "fp", "class": "unjustified_empty"}]
    out = jev.reconcile_empty_completion(results, findings)
    projs = {f["project"] for f in out}
    assert "fp" not in projs                 # dropped false positive
    assert "miss" in projs                   # added missed gap


def test_reconcile_abstains_when_enforce_off(monkeypatch):
    monkeypatch.setenv("TYPESAFE_API_KEY", "k")
    _force_enforce(monkeypatch, False)
    findings = [{"project": "p", "class": "unjustified_empty"}]
    assert jev.reconcile_empty_completion([{"project_name": "p"}], findings) is findings


def test_decide_never_raises(monkeypatch):
    monkeypatch.setenv("TYPESAFE_API_KEY", "k")
    _force_enforce(monkeypatch, True)

    def boom(*a, **k):
        raise RuntimeError("down")
    monkeypatch.setattr(jev.httpx, "post", boom)
    assert jev.decide_readfirst("x", rounds=1) is None
    assert jev.decide_no_diff("t") is None
    assert jev.decide_scope_intent(_plan(create=["x"])) is None
    assert jev.decide_exec_result("t", ok=True) is None
    fx = [{"project": "p", "class": "unjustified_empty"}]
    assert jev.reconcile_empty_completion([{"project_name": "p"}], fx) == fx
