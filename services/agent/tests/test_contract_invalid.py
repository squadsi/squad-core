"""test_contract_invalid — the SAFE CONTRACT_INVALID escape hatch: strict detect
(no self-trigger from the instruction text), party-scoped non-corrupting relock.
"""
from v2.contracts import contract_invalid as ci


def test_detect_strict_real_marker():
    r = ci.detect({"error": "build failed\nCONTRACT_INVALID: complete-course — "
                            "POST is impossible here"})
    assert r == [{"contract_id": "complete-course",
                  "reason": "POST is impossible here"}]


def test_detect_ignores_instruction_placeholder():
    # the executor law block QUOTES the marker with <reason> — must NOT self-fire
    assert ci.detect({"error": "output exactly `CONTRACT_INVALID: complete-course "
                               "— <reason>` and make no other change"}) == []
    # case-sensitive + em-dash required → casual prose doesn't match
    assert ci.detect({"error": "contract_invalid: user-api - it was fine"}) == []


def _party_contract():
    return {"id": "c1", "version": 3, "status": "locked", "consumer_locked": True,
            "endpoint": {"method": "POST", "path": "/x"},
            "producer": {"project_id": "be", "todo_id": "t_be"},
            "consumers": [{"project_id": "fe", "todo_id": "t_fe"}]}


def test_handle_relocks_reraplans_and_unlocks(monkeypatch):
    from v2.contracts import feedforward as ff
    c = _party_contract()
    monkeypatch.setattr(ff, "load_contracts_durable",
                        lambda *a, **k: ([c], (None, "contracts")))
    persisted = {}
    monkeypatch.setattr(ff, "_persist",
                        lambda s, sp, loc, cs: persisted.update({"c": cs}))
    replanned = {}
    monkeypatch.setattr(ci, "_replan_affected",
                        lambda ids: replanned.setdefault("ids", ids) or list(ids))
    # this todo IS the producer party → relock + re-plan the OTHER party (fe)
    out = ci.handle(session={}, spec={"id": "s1"},
                    invalids=[{"contract_id": "c1", "reason": "impossible"}],
                    pid="be", tid="t_be")
    assert out["relocked"] == ["c1"]
    assert out["affected"] == ["t_fe"]              # consumer re-planned
    assert replanned["ids"] == ["t_fe"]             # current todo (t_be) excluded
    new_c = persisted["c"][0]
    assert new_c["version"] == 4                    # explicit bump
    assert "consumer_locked" not in new_c           # stale lock cleared (we re-plan)
    assert "CONTRACT_INVALID" in new_c["notes"]


def test_handle_skips_when_not_party(monkeypatch):
    from v2.contracts import feedforward as ff
    monkeypatch.setattr(ff, "load_contracts_durable",
                        lambda *a, **k: ([_party_contract()], None))
    monkeypatch.setattr(ci, "_replan_affected", lambda ids: list(ids))
    out = ci.handle(session={}, spec={}, invalids=[{"contract_id": "c1"}],
                    pid="stranger", tid="t_other")
    assert out["relocked"] == []


def test_handle_idempotent_per_version(monkeypatch):
    from v2.contracts import feedforward as ff
    c = _party_contract()
    c["notes"] = "CONTRACT_INVALID (v3): already escalated"
    monkeypatch.setattr(ff, "load_contracts_durable", lambda *a, **k: ([c], None))
    monkeypatch.setattr(ff, "_persist", lambda *a, **k: None)
    monkeypatch.setattr(ci, "_replan_affected", lambda ids: list(ids))
    out = ci.handle(session={}, spec={}, invalids=[{"contract_id": "c1"}],
                    pid="be", tid="t_be")
    assert out["relocked"] == []   # already escalated at v3 → no double bump


def test_redo_directive_is_honest():
    d = ci.redo_directive(["c1"])
    assert "CONTRACT_ESCALATED" in d and "c1" in d
