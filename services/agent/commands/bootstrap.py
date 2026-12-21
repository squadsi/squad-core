"""commands/bootstrap.py — wires v2/ implementations into the Protocols.

This is the ONE file in `commands/` that's allowed to import from v2/.
It builds the concrete services and hands them to the registry.

Call `install()` once at app startup, after the DB is up. After this:

    from agent.commands import dispatch
    result = await dispatch("/status", ctx)

works.

Why a separate bootstrap rather than wiring at module-import time?
-----------------------------------------------------------------
Some imports under v2/ kick off heavy initialization (LLM clients,
psycopg2 pools, …). Doing that at `commands/__init__.py` import time
would slow every test that touches commands. `install()` is explicit
and runs once.
"""
from __future__ import annotations

import json
import logging
from typing import Optional

# v2/ imports are allowed HERE only — bootstrap is the bridge.
import db
from v2 import spec as _v2_spec
from v2.orchestration import transitions as _tr

from .auth import DefaultAuthService
from .registry import set_services
from .services import (
    Actor,
    MilestoneService,
    MilestoneSummary,
    OpResult,
    SpecDetail,
    SpecService,
    SpecSummary,
)

_log = logging.getLogger("squadcode.commands.bootstrap")


# ─────────────────────────────────────────────────────────────────────
# SpecService implementation
# ─────────────────────────────────────────────────────────────────────


# Spec terminal states — anything not in here is "active" for /status.
from v2.states import SPEC_TERMINAL as _SPEC_TERMINAL  # single state source (P0.2)


class V2SpecService:
    """Implements SpecService against v2/spec.py + the specs table."""

    async def get_active(self, tenant_id: str) -> Optional[SpecDetail]:
        if not tenant_id:
            return None
        # Most recent non-terminal spec for the tenant. Ties broken by
        # created_at — there should normally be at most one active.
        row = db.fetch_one(
            """
            SELECT id FROM specs
             WHERE tenant_id = %s
               AND state NOT IN %s
             ORDER BY created_at DESC
             LIMIT 1
            """,
            (tenant_id, tuple(_SPEC_TERMINAL)),
        )
        if not row:
            return None
        return await self._build_detail(row["id"], tenant_id)

    async def get_by_ref(self, ref: str, tenant_id: str) -> Optional[SpecDetail]:
        lookup = _tr.lookup_ref(ref, tenant_id)
        if lookup is None:
            return None
        # The ref might point at a milestone — in that case we still
        # render the parent spec (handler decides whether to highlight
        # the milestone). Both share spec_id.
        return await self._build_detail(lookup.spec_id, tenant_id)

    async def list_recent(self, tenant_id: str, limit: int = 10) -> list[SpecSummary]:
        if not tenant_id:
            return []
        rows = db.fetch_all(
            """
            SELECT id, ref_code, state, scope_hint, user_message, created_at
              FROM specs
             WHERE tenant_id = %s
             ORDER BY created_at DESC
             LIMIT %s
            """,
            (tenant_id, max(1, min(limit, 50))),
        )
        # One additional roundtrip for counts — small N makes this fine.
        out: list[SpecSummary] = []
        for r in rows:
            counts = db.fetch_one(
                """
                SELECT
                    COUNT(DISTINCT t.id) AS todos,
                    COUNT(DISTINCT m.id) AS milestones,
                    COUNT(DISTINCT m.id) FILTER (WHERE m.status = 'failed') AS failed
                  FROM todos t
                  LEFT JOIN milestones m ON m.todo_id = t.id
                 WHERE t.spec_id = %s
                """,
                (r["id"],),
            ) or {}
            out.append(_summary_from_row(r, counts))
        return out

    async def cancel(self, spec_id: str, actor: Actor) -> OpResult:
        existing = _v2_spec.get_spec(spec_id)
        if not existing:
            return OpResult(ok=False, message="spec not found")
        if existing.get("tenant_id") and existing["tenant_id"] != actor.tenant_id:
            return OpResult(ok=False, message="spec not found")
        if existing.get("state") in _SPEC_TERMINAL:
            return OpResult(
                ok=False,
                message=f"already {existing['state']}; nothing to cancel",
            )
        updated = _v2_spec.update_spec(spec_id, state="cancelled")
        if not updated:
            return OpResult(ok=False, message="cancel failed; please retry")
        # Also flip every non-terminal child milestone to cancelled so
        # the resumer doesn't pick them up.
        try:
            db.execute(
                """
                UPDATE milestones
                   SET status = 'cancelled', updated_at = NOW()
                 WHERE todo_id IN (SELECT id FROM todos WHERE spec_id = %s)
                   AND status NOT IN ('completed','complete','failed','cancelled','skipped')
                """,
                (spec_id,),
            )
        except Exception as e:  # noqa: BLE001
            _log.warning("cancel.children_sweep_failed",
                         spec_id=spec_id[:24], error=str(e)[:200])
        # Audit the user-driven action distinctly from the auto-emitted
        # spec.transition row that update_spec already wrote.
        try:
            _tr.record_event(
                entity_type="spec", entity_id=spec_id,
                event_type="spec.cancelled_by_user",
                actor="user", actor_id=actor.label,
                payload={"channel": actor.channel},
            )
        except Exception:
            pass
        return OpResult(ok=True, message="cancelled")

    # ── private helpers ─────────────────────────────────────────────

    async def _build_detail(self, spec_id: str, tenant_id: str) -> Optional[SpecDetail]:
        spec_row = _v2_spec.get_spec(spec_id)
        if not spec_row or spec_row.get("tenant_id") != tenant_id:
            # Tenant-scope: never surface a spec that isn't theirs.
            return None
        ms_rows = _v2_spec.list_milestones_for_spec(spec_id)
        # Render in spec_seq order so /status reads M1, M2, M3, …
        ms_rows = sorted(ms_rows, key=lambda r: (r.get("spec_seq") or 9999))

        all_projects = _load_projects()
        ms_summaries = [
            _milestone_summary_from_row(r, all_projects) for r in ms_rows
        ]

        counts_row = db.fetch_one(
            """
            SELECT
                (SELECT COUNT(*) FROM todos WHERE spec_id = %s)             AS todos,
                (SELECT COUNT(*) FROM milestones m
                  JOIN todos t ON t.id = m.todo_id
                 WHERE t.spec_id = %s)                                       AS milestones,
                (SELECT COUNT(*) FROM milestones m
                  JOIN todos t ON t.id = m.todo_id
                 WHERE t.spec_id = %s AND m.status = 'failed')               AS failed
            """,
            (spec_id, spec_id, spec_id),
        ) or {}
        return SpecDetail(
            spec=_summary_from_row(spec_row, counts_row),
            milestones=ms_summaries,
        )


# ─────────────────────────────────────────────────────────────────────
# MilestoneService implementation
# ─────────────────────────────────────────────────────────────────────


_MS_TERMINAL = frozenset({"completed", "complete", "failed", "cancelled", "skipped"})
_MS_RETRY_FROM = frozenset({"failed", "cancelled"})


class V2MilestoneService:
    """Implements MilestoneService against v2/spec.py + transitions."""

    async def get_by_ref(self, ref: str, tenant_id: str) -> Optional[MilestoneSummary]:
        lookup = _tr.lookup_ref(ref, tenant_id)
        if lookup is None or lookup.entity_type != "milestone":
            return None
        row = _v2_spec.get_milestone(lookup.entity_id)
        if not row:
            return None
        return _milestone_summary_from_row(row, _load_projects())

    async def retry(self, milestone_id: str, actor: Actor) -> OpResult:
        existing = _v2_spec.get_milestone(milestone_id)
        if not existing:
            return OpResult(ok=False, message="milestone not found")
        if existing.get("tenant_id") and existing["tenant_id"] != actor.tenant_id:
            return OpResult(ok=False, message="milestone not found")
        cur_status = existing.get("status") or ""
        if cur_status not in _MS_RETRY_FROM:
            return OpResult(
                ok=False,
                message=(
                    f"can only retry failed/cancelled milestones; "
                    f"this one is {cur_status}"
                ),
            )
        # Re-dispatch requires a plan. The current pipeline's
        # _execute_milestone reads `milestone.plan`; if there's no
        # plan (failure happened in planning, not execution) /retry
        # alone won't make progress. Tell the user instead of leaving
        # a milestone perpetually flagged.
        if not (existing.get("plan") or "").strip():
            return OpResult(
                ok=False,
                message=(
                    "this milestone has no plan to re-execute. "
                    "Send the original task again to re-plan it."
                ),
            )
        # Marker the resumer scans for. Two signals together:
        #   status='pending'                  the natural "ready to run" state
        #   data.retry_requested='true'        distinguishes user-driven retry
        #                                       from the natural flow that also
        #                                       passes through 'pending'
        # Flipping status alone would risk the resumer picking up a
        # mid-flight pipeline transition. The marker prevents that.
        updated = _v2_spec.update_milestone_status(
            milestone_id, status="pending", error="",
        )
        if not updated:
            return OpResult(ok=False, message="retry failed; please retry")
        # Tag the data JSONB. We do this as a separate UPDATE rather
        # than threading a `data` arg through update_milestone_status
        # because that signature owns its own merge semantics for
        # last_error and we don't want to overload it.
        try:
            _marker = json.dumps({
                "retry_requested": True,
                "retry_actor": actor.label,
            })
            db.execute(
                """
                UPDATE milestones
                   SET data = COALESCE(data, '{}'::jsonb) || %s::jsonb,
                       updated_at = NOW()
                 WHERE id = %s
                """,
                (_marker, milestone_id),
            )
        except Exception as e:  # noqa: BLE001
            _log.warning("retry.marker_write_failed",
                         ms=milestone_id[:24], error=str(e)[:200])
            # Non-fatal: status='pending' is set; resumer scans every 60s
            # but won't pick this up without the marker. The user will
            # see no progress and can retry again. Don't lie about success.
            return OpResult(
                ok=False,
                message="retry queue write failed — please try again",
            )
        try:
            _tr.record_event(
                entity_type="milestone", entity_id=milestone_id,
                event_type="milestone.retry_by_user",
                actor="user", actor_id=actor.label,
                payload={"from_status": cur_status, "channel": actor.channel},
            )
        except Exception:
            pass
        return OpResult(ok=True, message="re-dispatched")

    async def skip(self, milestone_id: str, actor: Actor) -> OpResult:
        existing = _v2_spec.get_milestone(milestone_id)
        if not existing:
            return OpResult(ok=False, message="milestone not found")
        if existing.get("tenant_id") and existing["tenant_id"] != actor.tenant_id:
            return OpResult(ok=False, message="milestone not found")
        cur_status = existing.get("status") or ""
        if cur_status in _MS_TERMINAL and cur_status != "failed":
            return OpResult(
                ok=False,
                message=f"already {cur_status}; nothing to skip",
            )
        updated = _v2_spec.update_milestone_status(
            milestone_id, status="skipped", error="",
        )
        if not updated:
            return OpResult(ok=False, message="skip failed; please retry")
        try:
            _tr.record_event(
                entity_type="milestone", entity_id=milestone_id,
                event_type="milestone.skipped_by_user",
                actor="user", actor_id=actor.label,
                payload={"from_status": cur_status, "channel": actor.channel},
            )
        except Exception:
            pass
        return OpResult(ok=True, message="skipped")


# ─────────────────────────────────────────────────────────────────────
# Row → dataclass converters
# ─────────────────────────────────────────────────────────────────────


def _summary_from_row(spec_row: dict, counts_row: dict) -> SpecSummary:
    return SpecSummary(
        id=spec_row.get("id") or "",
        ref_code=spec_row.get("ref_code") or "",
        state=spec_row.get("state") or "",
        scope_hint=spec_row.get("scope_hint") or "unknown",
        user_message=(spec_row.get("user_message") or "")[:200],
        created_at=str(spec_row.get("created_at") or ""),
        todo_count=int(counts_row.get("todos") or 0),
        milestone_count=int(counts_row.get("milestones") or 0),
        failed_milestone_count=int(counts_row.get("failed") or 0),
    )


def _milestone_summary_from_row(row: dict, all_projects: dict) -> MilestoneSummary:
    pid = row.get("project_id") or ""
    proj = all_projects.get(pid) or {}
    pname = proj.get("name") or pid or "—"
    err = ""
    data = row.get("data") or {}
    if isinstance(data, str):
        try:
            data = json.loads(data)
        except Exception:
            data = {}
    if isinstance(data, dict):
        err = (
            data.get("last_error")
            or data.get("plan_error")
            or data.get("error")
            or ""
        )
    return MilestoneSummary(
        id=row.get("id") or "",
        ref_code=row.get("ref_code") or "",
        spec_seq=row.get("spec_seq"),
        project_name=pname,
        title=row.get("title") or "",
        status=row.get("status") or "",
        pr_url=row.get("pr_url") or "",
        error=err[:200],
    )


def _load_projects() -> dict:
    """Load the projects table once. Small dataset, lookup-friendly.
    Skipping cache for simplicity — handlers run at human typing speed."""
    try:
        rows = db.fetch_all("SELECT id, name FROM projects")
        return {r["id"]: dict(r) for r in rows}
    except Exception:
        return {}


# ─────────────────────────────────────────────────────────────────────
# install()
# ─────────────────────────────────────────────────────────────────────


def install() -> None:
    """Wire concrete services into the registry, then import handlers
    so their @register_handler decorators run."""
    set_services(
        spec=V2SpecService(),
        milestone=V2MilestoneService(),
        auth=DefaultAuthService(),
    )
    # Explicit handler imports — each module's @register_handler
    # decorators run on import. Auto-discovery via handlers/__init__.py
    # is intentionally avoided: it triggers double-registration when
    # tests reset the registry and re-load the modules. Add new
    # handler modules to this list when you create them.
    from .handlers import analysis as _analysis  # noqa: F401
    from .handlers import epic as _epic  # noqa: F401
    from .handlers import feature as _feature  # noqa: F401
    from .handlers import help as _help  # noqa: F401
    from .handlers import lifecycle as _lifecycle  # noqa: F401
    from .handlers import logs as _logs  # noqa: F401
    from .handlers import project as _project  # noqa: F401
    from .handlers import prs as _prs  # noqa: F401  stale-PR triage (2026-11-01)
    from .handlers import status as _status  # noqa: F401
