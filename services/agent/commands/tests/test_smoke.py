"""tests/test_smoke.py — end-to-end smoke tests for the commands module.

Runs without DB. Plugs fake services into the registry, exercises the
full pipeline parser → dispatcher → handler → CommandResult.

Run via:  python3 -m commands.tests.test_smoke
"""
from __future__ import annotations

import asyncio
import sys

# When this file is run directly we need agent's parent on the path
# so `import commands` resolves. The pytest variant loads via the
# package import path and skips this branch.
if __name__ == "__main__":
    import os
    import pathlib
    _agent_root = pathlib.Path(__file__).resolve().parents[2]
    sys.path.insert(0, str(_agent_root))

from commands import dispatch
from commands.context import CommandContext
from commands.parser import parse
from commands.registry import (
    _reset_registry_for_tests,
    _reset_services_for_tests,
    set_services,
)
from commands.services import (
    Actor,
    AuthService,
    MilestoneService,
    MilestoneSummary,
    OpResult,
    SpecDetail,
    SpecService,
    SpecSummary,
)

# ─────────────────────────────────────────────────────────────────────
# In-memory fakes
# ─────────────────────────────────────────────────────────────────────


class FakeAuth:
    def __init__(self, tenant: str = "t1"):
        self._tenant = tenant

    async def resolve(self, channel, channel_user_id, meta=None):
        if not channel_user_id:
            return None
        return Actor(
            tenant_id=self._tenant, user_id="u1",
            channel=channel, label=f"{channel}:{channel_user_id}",
        )

    async def has_scope(self, actor, scope):
        return scope == "tenant_member" and bool(actor.tenant_id)


class FakeSpecs:
    def __init__(self):
        self._db: dict[str, SpecDetail] = {}
        self._cancelled: set[str] = set()

    def add(self, *, ref="S-AAA000", state="executing", scope="targeted",
            user_message="do thing", todos=2, milestones=2, failed=0):
        sid = f"spec_{ref.replace('-', '').lower()}"
        s = SpecSummary(
            id=sid, ref_code=ref, state=state, scope_hint=scope,
            user_message=user_message, created_at="2026-05-01T00:00:00",
            todo_count=todos, milestone_count=milestones,
            failed_milestone_count=failed,
        )
        self._db[ref] = SpecDetail(spec=s, milestones=[])

    async def get_active(self, tenant_id):
        for d in self._db.values():
            if d.spec.state not in {"completed", "cancelled", "failed"}:
                return d
        return None

    async def get_by_ref(self, ref, tenant_id):
        return self._db.get(ref.upper())

    async def list_recent(self, tenant_id, limit=10):
        return [d.spec for d in list(self._db.values())[:limit]]

    async def cancel(self, spec_id, actor):
        for ref, d in self._db.items():
            if d.spec.id == spec_id:
                if d.spec.state in {"cancelled", "completed", "failed"}:
                    return OpResult(ok=False, message=f"already {d.spec.state}")
                self._cancelled.add(spec_id)
                # Replace the SpecDetail with a cancelled snapshot.
                self._db[ref] = SpecDetail(
                    spec=SpecSummary(**{**d.spec.__dict__, "state": "cancelled"}),
                    milestones=d.milestones,
                )
                return OpResult(ok=True)
        return OpResult(ok=False, message="not found")


class FakeMilestones:
    def __init__(self):
        self._db: dict[str, dict] = {}

    def add(self, *, ref="S-AAA000.M1", status="failed", project="Backend"):
        mid = f"ms_{ref.replace('-', '').replace('.', '').lower()}"
        self._db[ref] = {
            "id": mid, "ref": ref, "status": status, "project": project,
        }

    async def get_by_ref(self, ref, tenant_id):
        rec = self._db.get(ref.upper())
        if not rec:
            return None
        return MilestoneSummary(
            id=rec["id"], ref_code=rec["ref"], spec_seq=1,
            project_name=rec["project"], title="t",
            status=rec["status"], pr_url="", error="",
        )

    async def retry(self, milestone_id, actor):
        for rec in self._db.values():
            if rec["id"] == milestone_id:
                if rec["status"] not in {"failed", "cancelled"}:
                    return OpResult(
                        ok=False,
                        message=f"can only retry failed; this is {rec['status']}",
                    )
                rec["status"] = "pending"
                return OpResult(ok=True)
        return OpResult(ok=False, message="not found")

    async def skip(self, milestone_id, actor):
        for rec in self._db.values():
            if rec["id"] == milestone_id:
                if rec["status"] in {"completed", "cancelled", "skipped"}:
                    return OpResult(ok=False, message=f"already {rec['status']}")
                rec["status"] = "skipped"
                return OpResult(ok=True)
        return OpResult(ok=False, message="not found")


# ─────────────────────────────────────────────────────────────────────
# Fixtures
# ─────────────────────────────────────────────────────────────────────


def fresh_registry() -> tuple[FakeSpecs, FakeMilestones, FakeAuth]:
    """Reset registry + services, then ensure handler modules have run
    their @register_handler decorators against the empty registry.

    Mechanics: import-or-reload — on first call the module is imported
    fresh (the import side-effect registers the commands); on every
    subsequent call we reload (the registry was just cleared, so the
    decorators re-run cleanly).
    """
    import importlib
    import sys

    _reset_registry_for_tests()
    _reset_services_for_tests()
    s, m, a = FakeSpecs(), FakeMilestones(), FakeAuth()
    set_services(spec=s, milestone=m, auth=a)
    for mod_name in (
        "commands.handlers.help",
        "commands.handlers.status",
        "commands.handlers.lifecycle",
    ):
        if mod_name in sys.modules:
            importlib.reload(sys.modules[mod_name])
        else:
            importlib.import_module(mod_name)
    return s, m, a


def ctx_for(phone="+15551234"):
    return CommandContext(
        tenant_id="t1", user_id="u1", channel="whatsapp",
        channel_user_id=phone, channel_chat_id=phone, message_id="msg1",
    )


# ─────────────────────────────────────────────────────────────────────
# Parser
# ─────────────────────────────────────────────────────────────────────


def test_parser():
    cases = [
        ("/help", ("help", [])),
        ("/status S-A4F2H7", ("status", ["S-A4F2H7"])),
        ("/retry S-A4F2H7.M3", ("retry", ["S-A4F2H7.M3"])),
        ("  /status   S-A4F2H7  ", ("status", ["S-A4F2H7"])),
        ('/cancel "spec one"', ("cancel", ["spec one"])),
        ("/STATUS  s-aaa000", ("status", ["s-aaa000"])),  # name lowered, args raw
    ]
    for raw, expected in cases:
        p = parse(raw)
        assert p is not None, f"parse({raw!r}) returned None"
        assert (p.name, p.args) == expected, f"{raw!r} → ({p.name},{p.args})"

    rejects = ["", "no slash", "/", "/123bad", "/way-too-long-name-that-exceeds-thirty-two-chars",
               "  ", "hello /world"]
    for r in rejects:
        assert parse(r) is None, f"parse({r!r}) should be None"
    print("OK parser")


# ─────────────────────────────────────────────────────────────────────
# /list
# ─────────────────────────────────────────────────────────────────────


async def test_list_empty():
    fresh_registry()
    res = await dispatch("/list", ctx_for())
    assert res is not None and res.status == "ok"
    assert "No specs yet" in res.text
    print("OK /list (empty)")


async def test_list_populated():
    s, _, _ = fresh_registry()
    s.add(ref="S-AAA001", state="executing", user_message="fix login")
    s.add(ref="S-AAA002", state="completed", user_message="add export")
    res = await dispatch("/list", ctx_for())
    assert res is not None and res.status == "ok"
    assert "S-AAA001" in res.text and "S-AAA002" in res.text
    assert "fix login" in res.text and "add export" in res.text
    print("OK /list (populated)")


# ─────────────────────────────────────────────────────────────────────
# /status
# ─────────────────────────────────────────────────────────────────────


async def test_status_no_active():
    fresh_registry()
    res = await dispatch("/status", ctx_for())
    assert res is not None and res.status == "ok"
    assert "No active spec" in res.text
    print("OK /status (no active)")


async def test_status_active():
    s, _, _ = fresh_registry()
    s.add(ref="S-AAA001", state="executing", user_message="fix login")
    res = await dispatch("/status", ctx_for())
    assert res.status == "ok"
    assert "S-AAA001" in res.text
    assert "executing" in res.text
    print("OK /status (active)")


async def test_status_by_ref():
    s, _, _ = fresh_registry()
    s.add(ref="S-AAA001", state="completed", user_message="done thing")
    res = await dispatch("/status S-AAA001", ctx_for())
    assert res.status == "ok"
    assert "S-AAA001" in res.text
    print("OK /status by ref")


async def test_status_not_found():
    fresh_registry()
    res = await dispatch("/status S-MISSNG", ctx_for())
    assert res.status == "not_found"
    assert "couldn't find" in res.text.lower() or "S-MISSNG" in res.text
    print("OK /status not_found")


# ─────────────────────────────────────────────────────────────────────
# /retry
# ─────────────────────────────────────────────────────────────────────


async def test_retry_ok():
    _, m, _ = fresh_registry()
    m.add(ref="S-AAA001.M1", status="failed", project="Backend")
    res = await dispatch("/retry S-AAA001.M1", ctx_for())
    assert res.status == "ok", f"got {res.status}: {res.text!r}"
    assert "Re-dispatched" in res.text or "🔁" in res.text
    print("OK /retry (failed → pending)")


async def test_retry_wrong_state():
    _, m, _ = fresh_registry()
    m.add(ref="S-AAA001.M2", status="executing", project="API")
    res = await dispatch("/retry S-AAA001.M2", ctx_for())
    assert res.status == "error"
    assert "executing" in res.text
    print("OK /retry (wrong state → error)")


async def test_retry_no_args():
    fresh_registry()
    res = await dispatch("/retry", ctx_for())
    assert res.status == "error"
    assert "needs" in res.text.lower() or "ref" in res.text.lower()
    print("OK /retry (missing arg)")


async def test_retry_not_found():
    fresh_registry()
    res = await dispatch("/retry S-NONE99.M9", ctx_for())
    assert res.status == "not_found"
    print("OK /retry (not found)")


# ─────────────────────────────────────────────────────────────────────
# /cancel
# ─────────────────────────────────────────────────────────────────────


async def test_cancel_ok():
    s, _, _ = fresh_registry()
    s.add(ref="S-AAA001", state="executing")
    res = await dispatch("/cancel S-AAA001", ctx_for())
    assert res.status == "ok"
    assert "Cancelled" in res.text
    print("OK /cancel (executing → cancelled)")


async def test_cancel_already_terminal():
    s, _, _ = fresh_registry()
    s.add(ref="S-AAA001", state="completed")
    res = await dispatch("/cancel S-AAA001", ctx_for())
    assert res.status == "error"
    assert "already" in res.text.lower()
    print("OK /cancel (terminal → error)")


# ─────────────────────────────────────────────────────────────────────
# /skip
# ─────────────────────────────────────────────────────────────────────


async def test_skip_ok():
    _, m, _ = fresh_registry()
    m.add(ref="S-AAA001.M1", status="pending")
    res = await dispatch("/skip S-AAA001.M1", ctx_for())
    assert res.status == "ok"
    assert "Skipped" in res.text or "⏭" in res.text
    print("OK /skip")


# ─────────────────────────────────────────────────────────────────────
# /help (auto-generated from registry)
# ─────────────────────────────────────────────────────────────────────


async def test_help():
    fresh_registry()
    res = await dispatch("/help", ctx_for())
    assert res.status == "ok"
    for cmd in ("/help", "/list", "/status", "/retry", "/cancel", "/skip"):
        assert cmd in res.text, f"missing {cmd} in /help"
    print("OK /help (lists all 6 commands)")


# ─────────────────────────────────────────────────────────────────────
# Unknown / non-command fall-through
# ─────────────────────────────────────────────────────────────────────


async def test_unknown_command():
    fresh_registry()
    res = await dispatch("/nonexistent", ctx_for())
    assert res is not None and res.status == "error"
    assert "/nonexistent" in res.text or "/help" in res.text
    print("OK /unknown → error")


async def test_not_a_command_returns_none():
    fresh_registry()
    res = await dispatch("Hello agent, can you fix the login?", ctx_for())
    assert res is None
    print("OK plain text → None (fall through)")


# ─────────────────────────────────────────────────────────────────────
# Auth
# ─────────────────────────────────────────────────────────────────────


async def test_auth_no_user():
    fresh_registry()
    # Empty channel_user_id → AuthService returns None → denied
    res = await dispatch("/list", ctx_for(phone=""))
    assert res.status == "denied"
    print("OK no auth → denied")


# ─────────────────────────────────────────────────────────────────────
# Driver
# ─────────────────────────────────────────────────────────────────────


async def _run_async():
    await test_list_empty()
    await test_list_populated()
    await test_status_no_active()
    await test_status_active()
    await test_status_by_ref()
    await test_status_not_found()
    await test_retry_ok()
    await test_retry_wrong_state()
    await test_retry_no_args()
    await test_retry_not_found()
    await test_cancel_ok()
    await test_cancel_already_terminal()
    await test_skip_ok()
    await test_help()
    await test_unknown_command()
    await test_not_a_command_returns_none()
    await test_auth_no_user()


def main():
    test_parser()
    asyncio.run(_run_async())
    print("\nAll command-system smoke tests passed.")


if __name__ == "__main__":
    main()
