"""Every /project sub-command that has a handler must parse to itself.

2026-11-01: 'override' and 'deploy-override' were registered in _HANDLERS
(security/owner_override.py, reliability/deploy_guard.py) but missing from
_SUBS, so parse() turned the owner's '/project deploy-override 60 …' and
'/project override <id> approve' into the help text and a deploy waited on an
override that could never be given.
"""
import pytest

from commands.handlers import project as p


@pytest.mark.parametrize("sub", sorted(p._HANDLERS))
def test_every_handler_key_parses(sub):
    # a key may be an alias of another handled sub ('stop' → 'pause'); it must
    # never fall through to the help text
    got, rest = p.parse(f"{sub} x y")
    assert got != "help" or sub == "help"
    assert got in p._HANDLERS or got in p._SUBS
    assert got == p._SUB_ALIASES.get(sub, sub)
    assert rest == "x y"


def test_no_handler_key_missing_from_subs():
    assert sorted(set(p._HANDLERS) - set(p._SUBS)) == []


@pytest.mark.parametrize("text,expected", [
    ("deploy-override 60 Ship the stacked fixes (dec18662)",
     ("deploy-override", "60 Ship the stacked fixes (dec18662)")),
    ("override ovr_693f4e0c approve", ("override", "ovr_693f4e0c approve")),
    ("DEPLOY-OVERRIDE 30 x", ("deploy-override", "30 x")),
    ("no-such-sub x", ("help", "")),
])
def test_owner_override_commands_parse(text, expected):
    assert p.parse(text) == expected
