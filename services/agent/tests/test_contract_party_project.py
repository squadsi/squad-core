"""
test_contract_party_project.py — Edit B′ (TICKET-404 prevent-by-construction).

A contract's producer/consumer names a project; the referenced todo must
actually EDIT that project. Otherwise the contract claims project X serves the
route while the todo touches project Y → X never serves it → the consumer 404s
(the invention class that shipped spec_4b05946's ticket routes).
"""
from __future__ import annotations

from v2.agents.spec_generator import (
    _contract_party_project_check_on,
    _party_serves_project,
)


def test_matching_project_ok():
    assert _party_serves_project("v1API", ["v1API"]) is True
    assert _party_serves_project("v1API", ["newpanel", "v1API"]) is True


def test_mismatch_flagged():
    # producer says v1API but the todo edits only the frontend → 404 class
    assert _party_serves_project("v1API", ["newpanel"]) is False
    assert _party_serves_project("v1API", ["frontend", "otherapi"]) is False


def test_conservative_when_unverifiable():
    # no edit-ids or no project_id → can't verify → never a false reject
    assert _party_serves_project("v1API", []) is True
    assert _party_serves_project("v1API", None) is True
    assert _party_serves_project("", ["newpanel"]) is True


def test_string_edit_ids_normalised():
    assert _party_serves_project("v1API", "v1API") is True
    assert _party_serves_project("v1API", "newpanel") is False


def test_flag_default_on(monkeypatch):
    assert _contract_party_project_check_on() is True
