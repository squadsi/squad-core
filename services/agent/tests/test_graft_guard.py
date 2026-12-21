"""Executor-discipline graft guard (v2/contracts/graft_guard).

Structural detection of the wrong-method graft (prod spec_3eb1b632): the
executor implemented a DIFFERENT same-family endpoint than the contract asked
for (`register_via_mobile` instead of the contract's `account/register`). Pure,
never raises, silent when it cannot tell.
"""
from __future__ import annotations

import pytest

pytestmark = pytest.mark.unit

from v2.contracts.graft_guard import detect_graft  # noqa: E402


def test_flags_the_prod_wrong_method_graft():
    g = detect_graft(
        "account/register",
        ["/Account/register_via_mobile", "/Account/verify_register_otp"],
    )
    assert g["grafted"] is True
    assert g["sibling"] is True  # register_via_mobile is the same-name lure
    assert any("register_via_mobile" in r for r in g["hit_instead"])


def test_clean_when_contract_endpoint_is_implemented():
    g = detect_graft(
        "account/register",
        ["/Account/register", "/Account/verify_register_otp"],
    )
    assert g["grafted"] is False


def test_silent_when_diff_declares_no_routes():
    # A pure logic edit that touches no endpoint decorator → cannot tell.
    assert detect_graft("account/register", [])["grafted"] is False


def test_case_and_prefix_insensitive_match_is_clean():
    # `/api/account/register` vs declared `Account/register` normalize equal.
    assert detect_graft("account/register", ["ACCOUNT/register"])["grafted"] is False


def test_non_sibling_graft_still_flagged_without_sibling_bit():
    g = detect_graft("account/register", ["/Account/logout"])
    assert g["grafted"] is True and g["sibling"] is False


def test_never_raises_on_junk():
    assert detect_graft(None, None)["grafted"] is False


# ── graft_repair_directive: the corrective instruction for re-execution ──
from v2.contracts.graft_guard import graft_repair_directive  # noqa: E402


def test_repair_directive_names_the_contract_endpoint_and_the_wrong_one():
    d = graft_repair_directive("POST", "account/register", ["/Account/register_via_mobile"])
    assert "POST account/register" in d
    assert "register_via_mobile" in d              # names what was wrongly built
    assert "graft" in d.lower()
    assert "do NOT graft" in d or "do not graft" in d.lower()


def test_repair_directive_handles_empty_built_list():
    d = graft_repair_directive("POST", "account/register", [])
    assert "account/register" in d and isinstance(d, str)
