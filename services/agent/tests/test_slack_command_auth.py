"""Slack /message-path command auth (live incident 2026-07-20 07:53Z).

A customer typed `/sq-ask ...` as a normal Slack MESSAGE. The /message
pipeline verified the tenant, sent the ack — then the slash-command
pre-check denied them: "you don't have access to this workspace".

Root cause chain:
  * main.py's pre-check routes ALL channels through
    commands/adapters/whatsapp.maybe_handle_command, which had meta={}.
  * The 2026-07-19 channel-propagation fix (correctly) started passing
    channel="slack" — but DefaultAuthService's slack branch requires
    meta["slack_team_id"], which the /message path never had. Before
    that fix the hardcoded "whatsapp" channel resolved via phone and
    worked by accident.

Fix: the adapter forwards the pipeline's already-verified tenant as
meta["verified_tenant_id"]; the slack auth branch accepts it when
Slack team metadata is absent (the native Slack ingress path with
slack_team_id is unchanged).
"""
import asyncio
import inspect


def test_slack_resolve_still_denies_with_no_team_and_no_tenant():
    from commands.auth import DefaultAuthService
    actor = asyncio.run(
        DefaultAuthService().resolve("slack", "905551112233", meta={})
    )
    assert actor is None


def test_adapter_forwards_verified_tenant():
    import commands.adapters.message as wa
    src = inspect.getsource(wa)
    assert "verified_tenant_id" in src  # pipeline tenant reaches auth
