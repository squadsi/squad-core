"""commands/services.py — Protocol contracts.

Handlers depend on these. Concrete implementations live in
`bootstrap.py`, which wires the v2/orchestration code in at app boot.
This file MUST NOT import from v2/.

Why Protocols + dependency injection
------------------------------------
* `commands/` becomes testable with simple in-memory fakes.
* `v2/` can refactor the underlying CRUD without touching handlers.
* A future replacement of v2/spec.py (e.g. a Rust port) only needs
  to satisfy these Protocols; the entire `commands/` module follows.

Conventions
-----------
* Every method that mutates state takes an `actor: Actor` so the audit
  log captures *who* did it. The actor is built from `CommandContext`.
* Every method that touches an entity is *tenant-scoped* — caller
  passes tenant_id and the implementation must enforce it.
* Returns are always plain dataclasses or dicts. No raising on
  not-found — return None / OpResult(ok=False) and let the handler
  format a message.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Optional, Protocol, runtime_checkable

# ─────────────────────────────────────────────────────────────────────
# Domain shapes — kept local so handlers don't reach into v2/.
# ─────────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class Actor:
    """Who's doing the thing. Built by adapter from CommandContext."""
    tenant_id: str
    user_id: str         # internal user id (may be empty for guest channels)
    channel: str
    label: str           # short audit label, e.g. "whatsapp:+123…"


@dataclass(frozen=True)
class SpecSummary:
    """Compact spec view — what /list and /status spec-line render."""
    id: str
    ref_code: str
    state: str
    scope_hint: str
    user_message: str    # first ~80 chars
    created_at: str      # iso8601
    todo_count: int = 0
    milestone_count: int = 0
    failed_milestone_count: int = 0


@dataclass(frozen=True)
class MilestoneSummary:
    """One row in /status's milestone listing."""
    id: str
    ref_code: str
    spec_seq: Optional[int]
    project_name: str
    title: str
    status: str
    pr_url: str = ""
    error: str = ""


@dataclass(frozen=True)
class SpecDetail:
    """What /status returns: a spec + every milestone under it."""
    spec: SpecSummary
    milestones: list[MilestoneSummary] = field(default_factory=list)


@dataclass(frozen=True)
class OpResult:
    """Mutation outcome. `ok=False` is normal control flow, not an
    error — the handler renders the message verbatim."""
    ok: bool
    message: str = ""
    detail: dict[str, Any] = field(default_factory=dict)


# ─────────────────────────────────────────────────────────────────────
# Protocols — what bootstrap.py must satisfy
# ─────────────────────────────────────────────────────────────────────


@runtime_checkable
class SpecService(Protocol):
    async def get_active(self, tenant_id: str) -> Optional[SpecDetail]: ...
    async def get_by_ref(self, ref: str, tenant_id: str) -> Optional[SpecDetail]: ...
    async def list_recent(self, tenant_id: str, limit: int = 10) -> list[SpecSummary]: ...
    async def cancel(self, spec_id: str, actor: Actor) -> OpResult: ...


@runtime_checkable
class MilestoneService(Protocol):
    async def get_by_ref(self, ref: str, tenant_id: str) -> Optional[MilestoneSummary]: ...
    async def retry(self, milestone_id: str, actor: Actor) -> OpResult: ...
    async def skip(self, milestone_id: str, actor: Actor) -> OpResult: ...


@runtime_checkable
class AuthService(Protocol):
    async def resolve(
        self,
        channel: str,
        channel_user_id: str,
        meta: Optional[dict] = None,
    ) -> Optional[Actor]:
        """Resolve a channel identifier to an Actor.

        `meta` carries channel-specific context the user-id alone can't
        provide — e.g. `slack_team_id` for the Slack adapter, where the
        tenant is keyed off the team rather than the user.
        """
        ...

    async def has_scope(self, actor: Actor, scope: str) -> bool: ...
