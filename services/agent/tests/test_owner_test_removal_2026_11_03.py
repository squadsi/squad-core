"""2026-11-03 — the owner's explicit order to REMOVE tests Squad added (Alex 08:30 «ال pr 6 شيلهم»)
and to drop a planned step (08:34 «2 شيلها»). tests-only-on-request must not block an
owner-requested deletion, and must still refuse new tests / non-test code in it.
Synthetic fixtures modelled on the product's own records — no customer code.
"""
from __future__ import annotations

from initiatives import owner_request as orq
from initiatives import step_bounds as sb
from initiatives import test_guard as tg
from v2 import test_policy as tp

QUOTE = "ال pr 6 شيلهم"
BRIEF = orq.removal_brief(
    "Remove the tests Squad added without being asked in Backend V1 PRs #65, #68 and #73: delete "
    "ACA.Services.Tests/Funnel/GetFunnelHandlerTests.cs and undo the TestData item #65 added to "
    "ACA.Services.Tests/ACA.Services.Tests.csproj.", QUOTE)
STEP = {"id": 900, "epic_id": 1, "title": "Remove the tests Squad added in Backend V1 PRs #65, #68, #73",
        "brief": BRIEF, "repo": "Acme Backend V1"}


def _f(name, status="modified"):
    return {"filename": name, "status": status, "additions": 0, "deletions": 5, "patch": ""}


def test_brief_carries_mark_and_quote_once():
    assert tp.MARK_REMOVE in BRIEF and QUOTE in BRIEF
    assert orq.removal_brief(BRIEF, QUOTE) == BRIEF
    assert tp.removal_only(BRIEF) and not tp.removal_only("Add a page")


def test_owner_quote_is_not_a_request_for_tests():
    assert not tp.explicit_request(QUOTE)
    assert not tp.explicit_request("2 شيلها")


def test_marked_removal_counts_as_allowed_for_todos():
    assert tp.marked(BRIEF + "\n" + tp.BUILDER_RULE) is True
    assert tp.asked(BRIEF) is True


def test_dispatch_never_skips_or_strips_a_removal_step(monkeypatch):
    monkeypatch.setattr(tg, "requested", lambda *_a, **_k: False)
    assert tp.is_test_only_step(STEP["title"], STEP["brief"])      # it IS about tests …
    out = tg.on_dispatch("t", {"id": "ini"}, dict(STEP))
    assert out["action"] == "none" and out["brief"] == BRIEF        # … but never skipped


def test_brief_mark_is_the_removal_rule():
    assert tg.brief_mark(False, BRIEF) == tp.BUILDER_RULE_REMOVE
    assert tg.brief_mark(False, "Add a page") == tp.BUILDER_RULE


def test_write_block_removal_mode_existing_ok_new_blocked():
    ctx = {"tests_ok": True, "tests_remove_only": True}
    assert tp.write_block("ACA.Services.Tests/ACA.Services.Tests.csproj", ctx, exists=True) == ""
    assert "BLOCKED" in tp.write_block("ACA.Services.Tests/NewTests.cs", ctx, exists=False)
    assert tp.write_block("ACA.Services/Services/X.cs", ctx, exists=False) == ""


def test_write_block_unchanged_without_removal():
    assert "BLOCKED" in tp.write_block("a/b.spec.ts", {"tests_ok": False}, exists=True)
    assert tp.write_block("a/b.spec.ts", {"tests_ok": True}, exists=False) == ""


def test_requested_for_step_is_remove():
    assert tg.requested_for_step("t", STEP) == tg.REMOVE


def test_bounds_deletions_pass():
    ch = [_f("ACA.Services.Tests/Funnel/GetFunnelHandlerTests.cs", "removed"),
          _f("ACA.Services.Tests/ACA.Services.Tests.csproj")]
    assert tg.bounds_violations(ch, "pr", tg.REMOVE) == []


def test_bounds_new_test_or_prod_code_is_a_breach():
    v = tg.bounds_violations([_f("ACA.Services.Tests/NewTests.cs", "added")], "pr", tg.REMOVE)
    assert v and v[0]["check"] == tp.VIOLATION
    v = tg.bounds_violations([_f("ACA.API/Features/X.cs")], "pr", tg.REMOVE)
    assert v and "non-test" in v[0]["en"]


def test_bounds_policy_unchanged_for_normal_steps():
    ch = [_f("ACA.Services.Tests/NewTests.cs", "added")]
    assert tg.bounds_violations(ch, "pr", False)
    assert tg.bounds_violations(ch, "pr", True) == []
    assert tg.bounds_violations(ch, "pr", None) == []


def test_step_bounds_check_changes_accepts_removal_pr():
    b = {**sb.bounds_for(STEP), "tests_ok": tg.REMOVE}
    ch = [_f("ACA.Services.Tests/Funnel/GetFunnelHandlerTests.cs", "removed"),
          _f("ACA.Services.Tests/FunnelLoopValidatorTests.cs", "removed")]
    v = sb.check_changes(STEP, b, "Acme Backend V1", "pr", ch, [STEP], bounds={900: b})
    assert [x for x in v if x.get("check") == tp.VIOLATION] == []


def test_deps_without():
    assert orq.deps_without(["A", "Deliver the kit"], "deliver the kit ") == ["A"]
    assert orq.deps_without([], "x") == []


def test_actor_is_system_on_behalf():
    a = orq.actor("user_x", QUOTE, "2026-11-03T08:30Z")
    assert a["system"] and a["id"] == "system:ops" and a["on_behalf_of"] == "user_x"
    assert a["quote"] == QUOTE
