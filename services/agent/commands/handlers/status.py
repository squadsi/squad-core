"""commands/handlers/status.py — /status and /list.

These are the read commands. They never mutate state.
"""
from __future__ import annotations

from observability.logging import get_logger

from ..context import CommandContext
from ..errors import NotFound
from ..registry import get_services, register_handler
from ..result import CommandResult

log = get_logger(__name__)


@register_handler(
    name="list",
    description="Show your last 10 specs",
    scope="tenant_member",
)
async def cmd_list(ctx: CommandContext) -> CommandResult:
    services = get_services()
    specs = await services.spec.list_recent(ctx.tenant_id, limit=10)
    if not specs:
        return CommandResult.ok(
            "No specs yet. Send a task and I'll build something."
        )
    lines = ["*Your last specs*", ""]
    for s in specs:
        # Compact one-line: state-icon code state_name — first chars of message
        icon = _state_icon(s.state)
        msg = (s.user_message or "")[:60].replace("\n", " ").strip()
        lines.append(f"{icon} `{s.ref_code}` _{s.state}_ — {msg}")
    return CommandResult.ok("\n".join(lines))


def _projects_live(ctx: CommandContext) -> bool:
    """CHAT-UX P3: the combined view only where Projects is visible to this
    user — everyone else gets exactly the old /status."""
    try:
        from initiatives import flag  # noqa: PLC0415
        return bool(ctx.tenant_id and ctx.user_id) and flag.user_live(ctx.tenant_id, ctx.user_id)
    except Exception as e:  # noqa: BLE001 — flag store down → the old view
        log.debug("status_projects_flag_failed", error=str(e)[:160])
        return False


def _origin(ctx: CommandContext, lang: str = "en"):
    from chat import ui  # noqa: PLC0415
    return ui.origin_from_ctx(ctx, lang)


def _with_my_work(ctx: CommandContext, spec_text: str) -> str:
    """Combined /status: my specs (unchanged text) + my projects + what's
    waiting for me (owner decision 2026-10-25)."""
    if not _projects_live(ctx):
        return spec_text
    try:
        from chat import ui  # noqa: PLC0415
        return ui.my_work_text(_origin(ctx), spec_text=spec_text)
    except Exception as e:  # noqa: BLE001 — never lose the spec part
        log.warning("status_my_work_failed", error=str(e)[:200])
        return spec_text


async def _project_status(ctx: CommandContext, ref: str):
    """'/status <project name>' — None when no project matches."""
    if not _projects_live(ctx):
        return None
    from chat import resolver, ui  # noqa: PLC0415
    from initiatives import store  # noqa: PLC0415
    user = store.get_user(ctx.user_id, ctx.tenant_id)
    if not user:
        return None
    r = resolver.resolve(ctx.tenant_id, ctx.user_id, ref, intent="status")
    if r.status == "resolved":
        return CommandResult.ok(await ui.project_status_text(_origin(ctx), user, r.project))
    if r.status == "ambiguous" and r.candidates:
        from chat import cards  # noqa: PLC0415
        if cards.cards_enabled(ctx.tenant_id):
            card = ui.disambig_card(_origin(ctx), r.candidates, "status")
            return CommandResult.ok(ui.plain_text(card, numbered=False), payload={"ui": card})
        return CommandResult.ok("\n".join(f"• {p.get('name')} ({p['id']})" for p in r.candidates))
    return None


@register_handler(
    name="status",
    description="Your work: the current spec (or one by code / a project by name), "
                "your projects and what's waiting for you",
    scope="tenant_member",
    freetext=True,
)
async def cmd_status(ctx: CommandContext, ref: str = "") -> CommandResult:
    services = get_services()
    ref = (ref or "").strip()

    if ref:
        detail = await services.spec.get_by_ref(ref.split()[0], ctx.tenant_id) \
            if len(ref.split()) == 1 else None
        if detail is None:
            proj = await _project_status(ctx, ref)
            if proj is not None:
                return proj
            raise NotFound(ref)
    else:
        detail = await services.spec.get_active(ctx.tenant_id)
        if detail is None:
            return CommandResult.ok(_with_my_work(
                ctx, "No active spec. Use `/list` to see recent ones."))

    s = detail.spec
    lines = [
        f"*{_state_icon(s.state)} `{s.ref_code}` — {s.state}*",
        f"_{s.scope_hint}_  ·  {s.todo_count} todo(s)  ·  "
        f"{s.milestone_count} milestone(s)"
        + (f"  ·  {s.failed_milestone_count} failed" if s.failed_milestone_count else ""),
        "",
        (s.user_message or "")[:200],
    ]
    if detail.milestones:
        lines.append("")
        lines.append("*Milestones*")
        for m in detail.milestones:
            tag = f"M{m.spec_seq}" if m.spec_seq is not None else "M?"
            mname = m.project_name or "—"
            mtitle = (m.title or "")[:60]
            mline = f"{_status_icon(m.status)} _{tag}_ {mname} — {mtitle}"
            if m.pr_url:
                mline += f"\n     ↳ {m.pr_url}"
            elif m.error:
                mline += f"\n     ↳ {m.error[:120]}"
            lines.append(mline)
    if ref:
        return CommandResult.ok("\n".join(lines))
    return CommandResult.ok(_with_my_work(ctx, "\n".join(lines)))


# ─────────────────────────────────────────────────────────────────────
# Status / state icon helpers — centralized so /list and /status agree
# ─────────────────────────────────────────────────────────────────────

# Spec.state values from migration 026
_SPEC_ICON = {
    "generating": "⏳",
    "generation_failed": "❌",
    "pending_approval": "👀",
    "approved": "✅",
    "revising": "✏️",
    "rejected": "🚫",
    "executing": "🏃",
    "completed": "✅",
    "partial_success": "⚠️",
    "failed": "❌",
    "cancelled": "🚫",
    "expired": "⌛",
}

# Milestone.status — broader set, includes pre-execution + execution states
_MS_ICON = {
    "intake": "📥",
    "pending": "⏳",
    "planning": "📐",
    "executing": "🏃",
    "complete": "✅",
    "completed": "✅",
    "failed": "❌",
    "cancelled": "🚫",
    "skipped": "⏭️",
}


def _state_icon(state: str) -> str:
    return _SPEC_ICON.get(state, "•")


def _status_icon(status: str) -> str:
    return _MS_ICON.get(status, "•")
