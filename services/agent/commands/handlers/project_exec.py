"""commands/handlers/project_exec.py — /project subcommands of Projects Phase 3.

  /project plan <id>               — the plan (waiting draft, or the approved goals)
  /project plan <id> draft [note]  — (re)draft the plan (status planning, A / owner / lead)
  /project go <id>                 — the A confirms the waiting check-in (= approve)
  /project status <id>             — the "next goal" card (R2.4) + progress
  /project attach <id> <spec ref> [goal #] — the A attaches a spec to the project

/project approve and /project change also act on whichever Phase 3 gate is
waiting (plan → check-in → milestone done) once no project sheet is pending.
Visibility/gating: the parent /project command (initiatives.flag.user_live).
"""
from __future__ import annotations

import uuid

from commands.result import CommandResult
from observability.logging import get_logger

log = get_logger(__name__)


def _t(en: str, ar: str, lang: str) -> str:
    return ar if (lang or "en").startswith("ar") else en


def _ini(ctx, ref: str) -> dict:
    from commands.handlers.project import _ini_or_404  # noqa: PLC0415
    return _ini_or_404(ctx, ref)


async def plan_cmd(ctx, user, rest, lang) -> CommandResult:
    from commands.handlers.project import _may_run_inventory  # noqa: PLC0415
    from initiatives import gates, plan_store  # noqa: PLC0415
    from initiatives import plan as pl  # noqa: PLC0415
    from initiatives.notify import is_plain_audience  # noqa: PLC0415
    ini = _ini(ctx, rest)
    parts = rest.split(" ", 2)
    technical = not is_plain_audience(user)
    if len(parts) > 1 and parts[1].lower() in ("draft", "redraft", "new", "جهز", "جهّز"):
        if ini.get("status") != "planning":
            return CommandResult.ok(_t(f"The plan is drafted when the project is in planning "
                                       f"(now: {ini.get('status')}).",
                                       f"الخطة بتنكتب لما المشروع بمرحلة التخطيط (هلّق: "
                                       f"{ini.get('status')}).", lang))
        if not _may_run_inventory(ctx, user, ini):
            from commands.handlers.project import _refusal  # noqa: PLC0415
            return CommandResult.ok(_refusal("not_accountable", lang))
        from initiatives import greenfield  # noqa: PLC0415 — Phase 5
        if greenfield.needs_repo(ctx.tenant_id, ini):
            from chat import ui  # noqa: PLC0415
            out = await greenfield.present_card(ui.origin_from_ctx(ctx, lang), ini, prefix=_t(
                "🗺️ The plan needs the project's repo first:",
                "🗺️ الخطة بدها ريبو المشروع أول:", lang))
            return CommandResult.ok(out, payload={"presented": True})
        job = gates.schedule_plan(ctx.tenant_id, ini["id"], requested_by=user["id"],
                                  note=parts[2] if len(parts) > 2 else "",
                                  key=uuid.uuid4().hex[:10], trigger="owner")
        if not job:
            return CommandResult.ok(_t("⚠️ I couldn't start the plan right now — try again in a "
                                       "minute.", "⚠️ ما قدرت بلّش الخطة هلّق — جرّب كمان دقيقة.",
                                       lang))
        return CommandResult.ok(_t("🗺️ Drafting the plan — I'll send it to the decision-maker "
                                   "for approval.", "🗺️ عم جهّز الخطة — رح بعتها لصاحب القرار "
                                   "ليوافق.", lang))
    gate = plan_store.pending(ctx.tenant_id, ini["id"], ("plan_approval",))
    if gate:
        body = gate.get("body_json") or {}
        plan = pl.normalize_plan(body.get("plan") or {})
        v = body.get("validation") or pl.validate_plan(plan)
        return CommandResult.ok(pl.render(plan, lang, technical=technical, validation=v) + "\n\n"
                                + _t(f"Waiting for approval: /project approve {ini['id']} · "
                                     f"/project change {ini['id']} <what to change>",
                                     f"مستنية موافقة: /project approve {ini['id']} · "
                                     f"/project change {ini['id']} <شو بدك تغيّر>", lang))
    ms = plan_store.tree(ctx.tenant_id, ini["id"])
    if not ms:
        return CommandResult.ok(_t(f"No plan yet. Draft it: /project plan {ini['id']} draft",
                                   f"ما في خطة لسا. جهّزها: /project plan {ini['id']} draft",
                                   lang))
    return CommandResult.ok(render_tree(ini, ms, lang, technical))


def render_tree(ini: dict, ms: list, lang: str, technical: bool) -> str:
    from initiatives import plan_store  # noqa: PLC0415
    ar = lang.startswith("ar")
    nxt = plan_store.next_milestone(ms)
    lines = [f"🗺️ {ini.get('name')}"]
    feat = None
    for m in ms:
        if m["feature_title"] != feat:
            feat = m["feature_title"]
            lines.append(f"▸ {feat}")
        mark = "✅" if m["status"] == "complete" else ("▶️" if nxt and m["id"] == nxt["id"] else "•")
        word = (f"M{m['n']}" if technical else ("هدف" if ar else "Goal") + f" {m['n']}")
        lines.append(f"  {mark} {word}: {m.get('outcome') or m.get('title')}")
        if technical and m.get("specs") and nxt and m["id"] == nxt["id"]:
            for s in m["specs"]:
                st = s["status"]
                if st == "skipped":  # dropped by the A — no PR (alembic 094)
                    st = "تم التخطي" if ar else "skipped"
                lines.append(f"     - [{st}] {s['title']}"
                             + (f" ({s['repo']})" if s.get("repo") else ""))
    return "\n".join(lines)


async def go_cmd(ctx, user, rest, lang) -> CommandResult:
    from initiatives import gates, plan_store  # noqa: PLC0415
    ini = _ini(ctx, rest)
    gate = plan_store.pending(ctx.tenant_id, ini["id"], ("milestone_checkin",))
    if not gate:
        return CommandResult.ok(_t("No check-in is waiting on this project.",
                                   "ما في جلسة قبل المرحلة مستنية بهالمشروع.", lang))
    msg = await gates.approve(ctx.tenant_id, ini, user, lang)
    return CommandResult.ok(msg or "—")


# decision_type → chat/ui gate label key (never the raw internal name)
_GATE_OF = {"charter_approval": "charter", "plan_approval": "plan",
            "milestone_checkin": "checkin", "milestone_done": "milestone_done"}


async def status_cmd(ctx, user, rest, lang) -> CommandResult:
    from initiatives import plan as pl  # noqa: PLC0415
    from initiatives import plan_store  # noqa: PLC0415
    ini = _ini(ctx, rest)
    if ini.get("status") == "executing":
        # never count a PR the owner already merged as still open (the merge
        # webhook may have been missed) — throttled GitHub check
        import asyncio  # noqa: PLC0415

        from initiatives import merge_sync  # noqa: PLC0415
        await asyncio.to_thread(merge_sync.reconcile_for_read, ctx.tenant_id, ini["id"])
    ms = plan_store.tree(ctx.tenant_id, ini["id"])
    from commands.handlers.project_control import with_controls as with_switch  # noqa: PLC0415
    from initiatives import costs  # noqa: PLC0415
    cost = costs.cost_line_for(ctx.tenant_id, ini["id"], user, lang)  # billing roles only
    cost = ("\n" + cost) if cost else ""
    from chat.ui import gate_label, status_label  # noqa: PLC0415
    st = status_label(ini.get("status") or "", lang)
    if not ms:
        return with_switch(ctx, user, ini, _t(f"📁 {ini['name']} — {st}. No plan yet.",
                                              f"📁 {ini['name']} — {st}. ما في خطة لسا.",
                                              lang) + cost, lang)
    nxt = plan_store.next_milestone(ms)
    done_specs = sum(1 for s in (nxt or {}).get("specs") or []
                     if s.get("status") in plan_store.DONE)
    skipped = sum(1 for s in (nxt or {}).get("specs") or [] if s.get("status") == "skipped")
    total_specs = len((nxt or {}).get("specs") or [])
    goals_done = sum(1 for m in ms if m["status"] == "complete")
    gate = plan_store.pending(ctx.tenant_id, ini["id"])
    waiting = ""
    if ini.get("status") in ("paused", "cancelled", "archived"):
        waiting = "\n" + (_t("⏸️ Paused — nothing runs.", "⏸️ موقّف — ما في شي ماشي.", lang)
                          if ini["status"] == "paused" else
                          _t("🛑 Terminated — nothing runs; it can't be resumed.",
                             "🛑 انتهى نهائياً — ما في شي ماشي وما بيرجع يكمّل.", lang))
    elif gate:
        g = gate_label(_GATE_OF.get(gate.get("decision_type") or "", ""), lang)
        waiting = "\n" + _t("⏳ Waiting for the decision-maker" + (f" ({g})." if g else "."),
                            "⏳ مستني صاحب القرار" + (f" ({g})." if g else "."), lang)
    return with_switch(
        ctx, user, ini,
        f"📁 {ini['name']}\n" + pl.next_goal_text(nxt, done_specs, total_specs, lang) + "\n"
        + _t(f"Goals done: {goals_done}/{len(ms)}", f"الأهداف المنجزة: {goals_done}/{len(ms)}",
             lang)
        + (("\n" + _t(f"⏭️ {skipped} step(s) of this goal skipped (no PR).",
                      f"⏭️ {skipped} خطوة من هالهدف تخطّيناها (بلا PR).", lang)) if skipped else "")
        + waiting + cost, lang)


async def attach_cmd(ctx, user, rest, lang) -> CommandResult:
    from initiatives import attach  # noqa: PLC0415
    ini = _ini(ctx, rest)
    parts = rest.split()
    if len(parts) < 2:
        return CommandResult.ok(f"/project attach {ini['id']} <spec ref> [goal #]")
    milestone_id = None
    if len(parts) > 2 and parts[2].lstrip("#").isdigit():
        milestone_id = int(parts[2].lstrip("#"))
    res = attach.attach(tenant_id=ctx.tenant_id, initiative_id=ini["id"], spec_ref=parts[1],
                        user_id=user["id"], milestone_id=milestone_id)
    return CommandResult.ok(_t(f"🔗 Attached {parts[1]} to {ini['name']}.",
                               f"🔗 ربطنا {parts[1]} بـ{ini['name']}.", lang)
                            + (f" (goal {res['milestone_id']})" if res.get("milestone_id") else ""))


HANDLERS = {"plan": plan_cmd, "go": go_cmd, "status": status_cmd, "attach": attach_cmd}
