"""contract-card-v2 (S-AKXQ8J / spec_464cbc589aa74331, 2026-11-09): the contract
block of the final card in ONE post, proven first, the consumer blamed for
wrong_service, all N problems shown, one valid link per channel."""
import asyncio

import pytest

from tests import _card_s_akxq8j as F
from v2.contracts import card_replay as cr
from v2.contracts import card_v2 as cv2
from v2.contracts import drift_explain as dx
from v2.contracts import drift_i18n as di
from v2.message_split import split_for_channel, split_message


@pytest.fixture(autouse=True)
def _sq_output_root_legacy_sq_owner_card_short(monkeypatch):
    pass



@pytest.fixture(autouse=True)
def _flags(monkeypatch):
    pass


def _ctx(lang="en", level="technical"):
    return cr.ctx_for(F.items(), F.results(), F.TODO_IDS, lang, level=level)


def _block(lang="en"):
    return "\n".join(dx.card_block(_ctx(lang)))


# ── proven first / side / N items ─────────────────────────────────────────

def test_proven_item_first():
    items = F.items()
    assert [i["contract_id"] for i in items] == ["funnel_ai_guide_step", "funnel_structure_get"]
    assert items[0]["kind"] == "mismatch" and items[1]["kind"] == "unconfirmed"


def test_wrong_service_blames_the_consumer_step_and_pr():
    proven = F.items()[0]
    assert proven["issues"][0]["side"] == "consumer"
    assert proven["blamed_todo_ids"] == ["todo_9"]
    assert proven["hold_project_ids"] == ["p_app"]
    ctx = _ctx()
    assert ctx["attention_steps"] == [9]
    block = _block()
    dont = [ln for ln in block.split("\n") if "Don't merge" in ln]
    assert len(dont) == 1 and F.PR_APP in dont[0] and F.PR_AI not in dont[0]
    assert dx.review_line(F.PR_AI, [{"project_id": "p_ai"}], ctx) == ""
    assert "don't merge yet" in dx.review_line(F.PR_APP, [{"project_id": "p_app"}], ctx)
    note = di.todo_note(ctx["items"], "todo_9", idx=8, total=9, level="technical",
                        pr_by_project=ctx["pr_by_project"], lang="ar")
    assert "9" in note and F.PR_APP in note and F.PR_AI not in note
    assert di.todo_note(ctx["items"], "todo_2", idx=1, total=9, level="technical",
                        pr_by_project=ctx["pr_by_project"], lang="ar") == ""


def test_row_side_wins_and_request_body_is_consumer():
    assert dx._row_side({"reason": "wrong_service", "side": "producer"}) == "producer"
    assert dx._row_side({"reason": "request_body_mismatch"}) == "consumer"
    assert dx._row_side({"reason": "envelope_mismatch"}) == "producer"   # unchanged legacy rule


def test_card_header_counts_every_listed_problem():
    head = dx.adjust_header("*✅ Done — 3 pull requests are ready for review.*",
                            {"done": 8, "total": 9, "attention": [9]}, 3, _ctx())
    assert "1 contract mismatch, plus 1 more to check by hand" in head


# ── one post ──────────────────────────────────────────────────────────────

def _card_text() -> str:
    block = _block("ar")   # the incident card was Arabic
    prefix = 2780 - cv2.strip(block).index("*2. ") - 120   # legacy: cut right after item 1 (the incident)
    return ("Intro line.\n" * (prefix // 12)) + "\n" + block + "\n\n---\n_Send your next task._"


def test_no_block_is_split_exactly_as_before():
    text = "word " * 2000
    assert split_for_channel(text, "slack") == split_message(text, 2800)


# ── links ─────────────────────────────────────────────────────────────────

def test_link_valid_for_slack_and_markdown():
    posts = cr.outbound_posts(_block(), "slack")
    slack = "\n".join(posts)
    assert "](" not in slack
    assert f"<{F.PR_APP}|PR acmeapp#100>" in slack
    md = dx.render_pr_comment(F.items(), pr_by_project={"p_app": F.PR_APP})
    assert f"[acmeapp#100]({F.PR_APP})" in md and "<https" not in md and "]([" not in md
    wa = "\n".join(cr.outbound_posts(_block(), "whatsapp"))
    assert F.PR_APP in wa and "](" not in wa


def test_slack_double_wrap_is_unwrapped():
    from chat import links
    bad = f"see [acmeapp#100](<{F.PR_APP}|PR acmeapp#100>) now"
    assert links.angle_bare(bad) == f"see <{F.PR_APP}|PR acmeapp#100> now"
