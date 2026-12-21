"""2026-11-01: a file re-sent with the same caption inside the 2-min dedupe
window (right after a Slack reinstall that added files:read) was dropped
silently because /message deduped on text only."""
from __future__ import annotations

import pathlib

from v2.attachments import dedup_suffix


def test_no_files_no_suffix():
    assert dedup_suffix(None, None, "123.4") == ""
    assert dedup_suffix([], "", None) == ""


def test_distinct_slack_messages_with_same_caption_not_dupes():
    f = [{"name": "a.docx", "size": 10, "data": "QUJD"}]
    assert dedup_suffix(f, None, "1730467281.1") != dedup_suffix(f, None, "1730467401.2")


def test_same_message_redelivered_is_dupe():
    f = [{"name": "a.docx", "size": 10, "data": "QUJD"}]
    assert dedup_suffix(f, None, "1.1") == dedup_suffix(list(f), None, "1.1")


def test_no_id_falls_back_to_content():
    a = [{"name": "a.docx", "size": 10, "data": "QUJD"}]
    b = [{"name": "a.docx", "size": 10, "error": "no_access"}]
    assert dedup_suffix(a, None, None) != dedup_suffix(b, None, None)
    assert dedup_suffix(a, None, None) == dedup_suffix(list(a), None, None)


def test_text_vs_file_message_never_collide():
    assert dedup_suffix([{"name": "x"}], None, "1.1") != ""


def test_main_wires_suffix_into_dedupe():
    src = (pathlib.Path(__file__).resolve().parents[1] / "main.py").read_text()
    assert "extra=_att_mod.dedup_suffix(msg.files, msg.image, msg.message_id)" in src
    assert "text + _card_sfx + extra" in src
