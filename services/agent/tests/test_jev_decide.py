"""test_jev_decide — v2.jev.decide(): the one wrapper for Projects judgements.

R7.4 mandatory evidence + per-type threshold + abstain band → ask a human
R7.3 irreversible types never act on Jev alone
R7.5 mode off | shadow | enforce, per decision type and per tenant
R7.6 every call → one durable jev_calls row, enqueued without blocking
R7.7 never raises; Jev outage → ask_human
"""
from __future__ import annotations

import pytest

from v2 import jev
from v2 import jev_decisions as jd


class _Resp:
    def __init__(self, status, payload):
        self.status_code = status
        self._p = payload

    def json(self):
        return self._p


@pytest.fixture(autouse=True)
def _iso(monkeypatch):
    for k in ("TYPESAFE_API_KEY", "JEV_CONF_MIN"):
        monkeypatch.delenv(k, raising=False)
    rows = []
    monkeypatch.setattr(jd, "enqueue", lambda row: rows.append(row) or True)
    import flags.service as fs
    flagvals = {}

    def fake_get(key, tenant_id=None, user_id=None, default=None, **kw):
        return flagvals.get((key, tenant_id), flagvals.get((key, None), default))

    monkeypatch.setattr(fs, "get", fake_get)
    return {"rows": rows, "flags": flagvals}


def _jev(monkeypatch, answer, usage=None, calls=None):
    monkeypatch.setenv("TYPESAFE_API_KEY", "k")

    def fake_post(url, headers=None, json=None, timeout=None):  # noqa: A002
        if calls is not None:
            calls.append(json)
        return _Resp(200, {"answers": {"q": answer}, "usage": usage or
                           {"input_tokens": 120, "output_tokens": 7}, "model": "jev-x"})

    monkeypatch.setattr(jev.httpx, "post", fake_post)


EV = ["file:src/Pay.cs:12 TamaraGatewayService", {"kind": "endpoint", "name": "POST /pay"}]


def _d(**kw):
    base = dict(decision_type="inventory_relevance", state="item: Pay.cs", evidence=EV,
                question="Is this item part of the Payments capability?",
                tenant_id="tenant_a")
    base.update(kw)
    return jev.decide(**base)


def test_no_key_is_unavailable_and_asks_human(_iso):
    r = _d()
    assert r["outcome"] == "unavailable" and r["ask_human"] and not r["act"]
    assert r["mode"] == "shadow"  # default mode
    assert len(_iso["rows"]) == 1 and _iso["rows"][0]["outcome"] == "unavailable"


def test_missing_evidence_short_circuits_without_calling_jev(monkeypatch, _iso):
    calls = []
    _jev(monkeypatch, {"noul": 0.99}, calls=calls)
    for ev in (None, [], "", [None, "", {}]):
        r = _d(evidence=ev)
        assert r["outcome"] == "no_evidence" and r["ask_human"] and not r["act"]
    assert calls == []
    assert all(row["outcome"] == "no_evidence" for row in _iso["rows"])


def test_mode_off_never_calls(monkeypatch, _iso):
    calls = []
    _jev(monkeypatch, {"noul": 0.99}, calls=calls)
    _iso["flags"][("jev_mode:inventory_relevance", "tenant_a")] = "off"
    r = _d()
    assert r["outcome"] == "off" and r["mode"] == "off" and r["ask_human"]
    assert calls == [] and _iso["rows"][0]["mode"] == "off"


def test_shadow_confident_never_acts(monkeypatch, _iso):
    _jev(monkeypatch, {"noul": 0.95})
    r = _d()
    assert r["outcome"] == "confident" and r["verdict"] == "yes"
    assert r["act"] is False and r["ask_human"] is False
    row = _iso["rows"][0]
    assert row["tokens_in"] == 120 and row["tokens_out"] == 7 and row["model"] == "jev-x"
    assert row["verdict"] == "yes" and row["confidence"] == pytest.approx(0.95)
    assert row["evidence_json"] and row["state_digest"] and len(row["state_digest"]) == 64
    assert "Pay.cs" not in str(row["state_digest"])  # raw state is never persisted


def test_enforce_confident_acts_and_confident_no(monkeypatch, _iso):
    _iso["flags"][("jev_mode", "tenant_a")] = "enforce"
    _jev(monkeypatch, {"noul": 0.97})
    r = _d()
    assert r["mode"] == "enforce" and r["act"] is True and r["verdict"] == "yes"
    _jev(monkeypatch, {"noul": 0.03})
    r = _d()
    assert r["act"] is True and r["verdict"] == "no"
    assert r["confidence"] == pytest.approx(0.97)


def test_enforce_middle_band_abstains_to_human(monkeypatch, _iso):
    _iso["flags"][("jev_mode", None)] = "enforce"
    _jev(monkeypatch, {"noul": 0.6})
    r = _d()
    assert r["outcome"] == "abstain" and r["verdict"] is None
    assert r["act"] is False and r["ask_human"] is True


def test_per_tenant_mode(monkeypatch, _iso):
    _iso["flags"][("jev_mode:inventory_relevance", "tenant_a")] = "enforce"
    _jev(monkeypatch, {"noul": 0.99})
    assert _d(tenant_id="tenant_a")["act"] is True
    assert _d(tenant_id="tenant_b")["act"] is False  # b stays on default shadow


def test_per_type_threshold(monkeypatch, _iso):
    _iso["flags"][("jev_mode", None)] = "enforce"
    _jev(monkeypatch, {"noul": 0.88})
    assert _d()["act"] is True                      # default 0.85
    assert _d(decision_type="reply_is_approval")["outcome"] == "abstain"  # registry 0.9
    _iso["flags"][("jev_threshold:inventory_relevance", "tenant_a")] = "0.95"
    r = _d()
    assert r["threshold"] == pytest.approx(0.95) and r["outcome"] == "abstain"
    assert _d(threshold=0.5)["act"] is True        # explicit override, clamped ≥0.5


def test_irreversible_types_never_act(monkeypatch, _iso):
    _iso["flags"][("jev_mode", None)] = "enforce"
    _jev(monkeypatch, {"noul": 0.99})
    for t in ("code_dead", "scope_cut", "totally_unknown_type"):
        r = _d(decision_type=t)
        assert r["irreversible"] is True and r["outcome"] == "confident"
        assert r["act"] is False and r["ask_human"] is True


def test_choice_kind(monkeypatch, _iso):
    _iso["flags"][("jev_mode", None)] = "enforce"
    calls = []
    _jev(monkeypatch, {"choice": "feature_2", "confidence": 0.91}, calls=calls)
    r = _d(decision_type="spec_assignment", question="Which feature?",
           criteria={"feature_1": "checkout", "feature_2": "refunds"})
    assert r["verdict"] == "feature_2" and r["act"] is True
    q = calls[0]["questions"]["q"]
    assert q["type"] == "choice" and "feature_2" in q["criteria"]
    assert "EVIDENCE:" in calls[0]["state"]


def test_transport_error_and_non_200_fall_back(monkeypatch, _iso):
    monkeypatch.setenv("TYPESAFE_API_KEY", "k")

    def boom(*a, **k):
        raise RuntimeError("network down")

    monkeypatch.setattr(jev.httpx, "post", boom)
    assert _d()["outcome"] == "unavailable"
    monkeypatch.setattr(jev.httpx, "post", lambda *a, **k: _Resp(500, {}))
    assert _d()["ask_human"] is True


def test_internal_error_never_raises(monkeypatch, _iso):
    def bad(*a, **k):
        raise RuntimeError("resolver exploded")

    monkeypatch.setattr(jd, "resolve_mode", bad)
    r = _d()
    assert r["outcome"] == "error" and r["ask_human"] and not r["act"]
    assert "resolver exploded" in r["error"]
    assert _iso["rows"][-1]["outcome"] == "error"


def test_bad_question_is_error(_iso):
    assert _d(question="  ")["outcome"] == "error"
    assert _d(kind="essay")["outcome"] == "error"


def test_logging_failure_never_breaks_decide(monkeypatch, _iso):
    def bad_enqueue(row):
        raise RuntimeError("queue gone")

    monkeypatch.setattr(jd, "enqueue", bad_enqueue)
    assert _d()["outcome"] == "unavailable"


def test_existing_seams_untouched_by_decide(monkeypatch, _iso):
    # the legacy shadow helpers still no-op without the key/flag
    assert jev.shadow_enabled() is False
    assert jev.decide_readfirst("r") is None


# ── the durable, non-blocking writer ───────────────────────────────────────

@pytest.fixture
def writer(monkeypatch):
    import importlib
    mod = importlib.reload(jd)  # fresh queue/stats; restores real enqueue
    yield mod
    importlib.reload(jd)


def test_enqueue_and_flush_writes_batches(monkeypatch, writer):
    written = []
    monkeypatch.setattr(writer, "_write_batch", lambda rows: written.extend(rows))
    for i in range(5):
        assert writer.enqueue({"decision_type": "x", "mode": "shadow", "outcome": "off", "i": i})
    writer.flush(5)
    assert len(written) == 5 and writer.stats["enqueued"] == 5


def test_full_queue_drops_instead_of_blocking(monkeypatch, writer):
    import queue as _queue
    monkeypatch.setattr(writer, "_q", _queue.Queue(maxsize=1))
    monkeypatch.setattr(writer, "_ensure_writer", lambda: None)
    assert writer.enqueue({"a": 1}) is True
    assert writer.enqueue({"a": 2}) is False
    assert writer.stats["dropped"] == 1


def test_write_batch_db_error_is_swallowed(monkeypatch, writer):
    import db as _db

    def boom():
        raise RuntimeError("db down")

    monkeypatch.setattr(_db, "get_cursor", boom)
    writer._write_batch([{"decision_type": "x", "mode": "off", "outcome": "off"}])
    assert writer.stats["failed"] == 1


def test_write_batch_sql_shape(monkeypatch, writer):
    import contextlib

    import db as _db
    seen = {}

    class C:
        def executemany(self, sql, rows):
            seen["sql"], seen["rows"] = sql, rows

    @contextlib.contextmanager
    def cm():
        yield C()

    monkeypatch.setattr(_db, "get_cursor", cm)
    writer._write_batch([{"decision_type": "x", "mode": "shadow", "outcome": "abstain",
                          "evidence_json": ["e1"], "tokens_in": 3}])
    assert seen["sql"].startswith("INSERT INTO jev_calls (")
    row = seen["rows"][0]
    assert len(row) == len(writer._COLS)
    assert row[writer._COLS.index("evidence_json")] == '["e1"]'
    assert writer.stats["written"] == 1


def test_normalize_evidence_and_digest():
    assert jd.normalize_evidence(None) == []
    assert jd.normalize_evidence("x") == ["x"]
    assert jd.normalize_evidence([{"a": object()}])[0]["a"].startswith("<object")
    assert jd.state_digest({"b": 1, "a": 2}) == jd.state_digest({"a": 2, "b": 1})
