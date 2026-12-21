"""sq-final-delivery (owner 2026-11-22): «the customer did not get a message that the task finished».

spec_6683ad14 (Example): finalize 10:07 held the final while the journey ran;
the journey never finished, the sweep forced the final only at 10:53 (45-minute cap). spec_5f5dc846 (Acme):
held 13:01:57 with the journey running → nothing in the thread. the hold is capped at 10 min,
a failed / interrupted send never burns the once-claim (the sweep retries from the spec row after a restart), and a
final is never dropped as a «repeat warning».
"""
import asyncio
import time
from datetime import datetime, timezone

import pytest

from v2 import owner_gate as og
from v2 import owner_minimal as om
from v2.orchestration import result_settle as rs
from v2.orchestration import success_gate as sg

NOW_ISO = datetime.now(timezone.utc).isoformat()
GATE = {"status": "unverified_no_ci", "positive": False, "reasons": ["no_build_evidence"], "lang": "ar",
        "phone": "user_5a", "channel": "slack", "chat_id": "D0B2", "failing": [],
        "prs": [{"url": "https://github.com/Acme/sso/pull/58", "project_id": "p1", "verdict": "none"}]}


@pytest.fixture(autouse=True)
def _flags(monkeypatch):
    monkeypatch.delenv("SQ_FINAL_HOLD_CAP_S", raising=False)
    monkeypatch.delenv("SQ_RESULT_CARD_MAX_WAIT_S", raising=False)


class Store:
    def __init__(self, an):
        self.spec = {"id": "spec_1", "tenant_id": "t1", "session_id": "s1", "analysis": an}

    def get(self, _sid):
        return self.spec

    def update(self, _sid, analysis=None, **_kw):
        self.spec["analysis"] = {**self.spec["analysis"], **(analysis or {})}


def _run(c):
    return asyncio.run(c)


def _held(age_s):
    return {"journey": {"status": "running", "at": NOW_ISO}, "success_gate": GATE,
            rs.KEY: {"msg": "*⚠️ x*", "lang": "ar", "at": time.time() - age_s, "prs": []}}


@pytest.mark.parametrize("age,forced", [(5 * 60, False), (11 * 60, True)])
def test_sweep_forces_the_final_after_the_cap_even_while_the_journey_runs(monkeypatch, age, forced):
    st = Store(_held(age))
    got = []

    async def ms(sid, force=False, **kw):
        got.append(force)
        return force
    monkeypatch.setattr(rs, "maybe_send", ms)
    out = _run(rs.sweep_once(fetch_rows=lambda: [{"id": "spec_1"}], get_spec=st.get))
    assert got == [forced] and out["sent"] == (1 if forced else 0)


def test_failed_send_releases_the_claim_so_the_sweep_retries(monkeypatch):
    st = Store(_held(11 * 60))
    released, claims = [], []

    def claim(k, ttl):
        claims.append(ttl)
        return True

    async def boom(*a, **k):
        raise RuntimeError("worker stopped mid-send")
    monkeypatch.setattr(rs, "_minimal", lambda tid="": False)
    monkeypatch.setattr(rs, "final_card", boom)
    import utils.once as once
    monkeypatch.setattr(once, "release", lambda k: released.append(k))
    assert not _run(rs.maybe_send("spec_1", force=True, get_spec=st.get, update_spec=st.update, claim=claim,
                                  session={}))
    assert released == ["result_settle:spec_1"] and claims == [900]
    assert not st.spec["analysis"][rs.KEY].get("sent_at")          # still held → the next sweep sends it


def test_forced_final_goes_out_once_and_is_stamped(monkeypatch):
    st = Store(_held(11 * 60))
    sent, taken = [], set()

    def claim(k, ttl):
        if k in taken:
            return False
        taken.add(k)
        return True

    async def _send(rec, msg, s, spec=None, where=""):
        sent.append(msg)
    monkeypatch.setattr(sg, "_send", _send)
    monkeypatch.setattr(rs, "_minimal", lambda tid="": False)

    async def card(*a, **k):
        return "⚠️ خلص"
    monkeypatch.setattr(rs, "final_card", card)
    assert _run(rs.maybe_send("spec_1", force=True, get_spec=st.get, update_spec=st.update, claim=claim, session={}))
    assert not _run(rs.maybe_send("spec_1", force=True, get_spec=st.get, update_spec=st.update, claim=claim,
                                  session={}))
    assert sent == ["⚠️ خلص"] and st.spec["analysis"][rs.KEY]["sent_at"] and st.spec["analysis"][rs.KEY]["forced"]
