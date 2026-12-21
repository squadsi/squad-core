"""test_find_command.py — pure helpers of the /find logs-search command."""
from __future__ import annotations

from commands.handlers.logs import humanize_window, parse_window


def test_parse_window_default_is_one_hour():
    assert parse_window("timeout error") == ("timeout error", 3_600_000)


def test_parse_window_pulls_trailing_window():
    assert parse_window("500 error last 2h") == ("500 error", 7_200_000)
    assert parse_window("crash last 30m") == ("crash", 1_800_000)
    assert parse_window("boot last 3d") == ("boot", 3 * 86_400_000)


def test_parse_window_caps_at_one_week():
    assert parse_window("x last 999d")[1] == 7 * 86_400_000


def test_parse_window_keeps_term_when_no_window():
    term, win = parse_window("  NullReferenceException  ")
    assert term == "NullReferenceException" and win == 3_600_000


def test_humanize_window():
    assert humanize_window(3_600_000) == "1h"
    assert humanize_window(1_800_000) == "30m"
    assert humanize_window(86_400_000) == "1d"


def test_find_command_is_registered():
    # importing the module ran @register_handler; the command must be dispatchable
    from commands.handlers import logs  # noqa: F401
    assert callable(logs.cmd_find)
