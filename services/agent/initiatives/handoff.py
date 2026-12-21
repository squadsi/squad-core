"""initiatives/handoff.py — R8.8 handoff: swap the name in RACI + a generated
brief for the person joining / taking over a project (Projects Phase 4).

  /project assign <project> <role> <person>    (also the old order
  /project assign <project> <person> <role>)   role: owner | lead |
      contributor | viewer, or A / accountable / decision-maker (= owner and
      the A moves to them — the takeover), C (= contributor), I (= viewer).
  /project handoff <project>                   the brief for yourself.

The swap reuses store.assign_template (exactly-one-human-A, template ∩ global
role, R8.2 / R8.9). Every swap is a decision_log row (decision_type
'handoff', active, decided_by = who assigned) and — where the Phase 4 flag
is on (flag.timeline_live for the new person) — the brief is sent to the new
person through the normal Projects delivery (notify.send: their language;
tech_support gets plain language only, no code map).

The brief is deterministic (no LLM): goal, scope, key decisions, current
milestone + progress, open questions, blockers, code map, next 3 actions.
"""
from __future__ import annotations

from typing import Optional

from initiatives import store
from observability.logging import get_logger

log = get_logger(__name__)

# role word → (template, the A moves to them)
ROLE_WORDS = {
    "owner": ("owner", False), "lead": ("lead", False), "contributor": ("contributor", False),
    "viewer": ("viewer", False),
    "a": ("owner", True), "accountable": ("owner", True), "decision-maker": ("owner", True),
    "decider": ("owner", True), "takeover": ("owner", True), "take-over": ("owner", True),
    "c": ("contributor", False), "consulted": ("contributor", False),
    "i": ("viewer", False), "informed": ("viewer", False),
    "مالك": ("owner", False), "صاحب": ("owner", True), "صاحب-القرار": ("owner", True),
    "قائد": ("lead", False), "ليد": ("lead", False), "مساهم": ("contributor", False),
    "مشاهد": ("viewer", False),
}
MAX_DECISIONS = 6


def parse_role(word: str) -> Optional[tuple]:
    return ROLE_WORDS.get((word or "").strip().strip(".,:;").lower())


def parse_assign(rest_after_id: str) -> Optional[dict]:
    """'<role> <person>' or '<person> <role>' → {template, replace_a, who}.
    The role word may come first (new) or last (Phase 1 order)."""
    parts = (rest_after_id or "").split()
    if len(parts) < 2:
        return None
    first, last = parse_role(parts[0]), parse_role(parts[-1])
    if first and not (last and "@" in parts[0]):
        return {"template": first[0], "replace_a": first[1], "who": " ".join(parts[1:])}
    if last:
        return {"template": last[0], "replace_a": last[1], "who": " ".join(parts[:-1])}
    return None


def _t(en: str, ar: str, lang: str) -> str:
    return ar if (lang or "en").startswith("ar") else en


def _charter(ini: dict) -> dict:
    cj = ini.get("charter_json") or {}
    versions = cj.get("versions") or []
    return versions[-1] if versions else {}


def _items(v) -> list:
    if isinstance(v, (list, tuple)):
        return [str(x.get("text") if isinstance(x, dict) else x) for x in v if x][:8]
    return [str(v)] if v and str(v).strip().lower() != "none" else []


def brief_data(tenant_id: str, ini: dict, user: Optional[dict] = None) -> dict:
    """Everything the brief says, as data (portal + chat)."""
    from initiatives import code_map, timeline  # noqa: PLC0415
    ch = _charter(ini)
    decs = [d for d in store.list_decisions(tenant_id, ini["id"], limit=200)
            if d.get("status") == "active" and d.get("source") != "review:done"
            and d.get("decision_type") not in ("charter_approval", "plan_approval")]
    tl = timeline.build(tenant_id, ini["id"]) or {}
    open_q = [b for b in tl.get("blockers") or [] if b["kind"] in ("question", "stale_decision")]
    try:
        code = code_map.code_summary(code_map.code_list(tenant_id, ini["id"]))
    except Exception as e:  # the code map is optional in a brief
        log.debug("handoff_code_map_failed", error=str(e)[:160])
        code = {"total": 0, "by_repo": {}}
    roles = sorted(store.user_templates(tenant_id, ini["id"], user["id"])) if user else []
    return {"initiative_id": ini["id"], "name": ini.get("name"), "kind": ini.get("kind"),
            "status": ini.get("status"), "goal": ini.get("goal") or ch.get("goal") or "",
            "scope_in": _items(ch.get("scope_in")), "scope_out": _items(ch.get("scope_out")),
            "decisions": [{"id": d["id"], "type": d.get("decision_type"), "title": d.get("title"),
                           "at": str(d.get("decided_at") or d.get("created_at") or "")[:10]}
                          for d in decs[:MAX_DECISIONS]],
            "decisions_total": len(decs),
            "progress": tl.get("progress") or {}, "blockers": tl.get("blockers") or [],
            "open_questions": open_q, "forecast": tl.get("forecast") or {},
            "repos": [r.get("repo_name") or r.get("project_id")
                      for r in store.initiative_repos(tenant_id, ini["id"])],
            "code": {"total": code.get("total", 0), "by_repo": code.get("by_repo") or {}},
            "roles": roles, "next_actions": next_actions(tl, user)}


def next_actions(tl: dict, user: Optional[dict]) -> list[dict]:
    """Up to 3: what waits for THIS person first, then other human blockers,
    then the next goal's check-in / the plan."""
    uid = (user or {}).get("id")
    out: list[dict] = []
    bl = tl.get("blockers") or []
    for b in [b for b in bl if b["waiting_on"] == "human" and b.get("who") == uid] + \
            [b for b in bl if b["waiting_on"] == "human" and b.get("who") != uid]:
        out.append({"kind": b["kind"], "text": b.get("what"), "who": b.get("who_name"),
                    "mine": b.get("who") == uid})
        if len(out) >= 3:
            return out
    cur = (tl.get("progress") or {}).get("current")
    if cur and len(out) < 3:
        out.append({"kind": "goal", "text": cur.get("outcome"), "who": "Squad", "mine": False})
    return out[:3]


def render_brief(d: dict, lang: str = "en", technical: bool = True) -> str:
    from initiatives import timeline  # noqa: PLC0415
    ar = (lang or "en").startswith("ar")
    lines = [_t(f"🤝 Handoff brief — {d.get('name')}", f"🤝 ملخّص الاستلام — {d.get('name')}", lang)]
    if d.get("roles"):
        lines.append(_t(f"Your role: {', '.join(d['roles'])}", f"دورك: {', '.join(d['roles'])}",
                        lang))
    lines.append(_t(f"🎯 Goal: {d.get('goal') or '—'}", f"🎯 الهدف: {d.get('goal') or '—'}", lang))
    if d.get("scope_in"):
        lines.append(_t("In scope: ", "ضمن النطاق: ", lang) + "; ".join(d["scope_in"][:5]))
    if d.get("scope_out"):
        lines.append(_t("Out of scope: ", "خارج النطاق: ", lang) + "; ".join(d["scope_out"][:5]))
    p = d.get("progress") or {}
    if p.get("milestones_total"):
        cur = p.get("current") or {}
        lines.append(_t(f"📍 Goals done {p['milestones_done']}/{p['milestones_total']}",
                        f"📍 الأهداف المنجزة {p['milestones_done']}/{p['milestones_total']}", lang)
                     + (_t(f" · now: goal {cur.get('n')} — {cur.get('outcome')} "
                           f"({cur.get('specs_done')}/{cur.get('specs_total')})",
                           f" · هلّق: الهدف {cur.get('n')} — {cur.get('outcome')} "
                           f"({cur.get('specs_done')}/{cur.get('specs_total')})", lang)
                        if cur else ""))
    else:
        lines.append(_t(f"📍 Stage: {d.get('status')} (no plan yet)",
                        f"📍 المرحلة: {d.get('status')} (ما في خطة لسا)", lang))
    if d.get("decisions"):
        lines.append(_t(f"🧭 Key decisions ({d.get('decisions_total')}):",
                        f"🧭 أهم القرارات ({d.get('decisions_total')}):", lang))
        lines += [f"  • #{x['id']} {str(x['title'])[:110]}" for x in d["decisions"]]
    oq = d.get("open_questions") or []
    if oq:
        lines.append(_t(f"❓ Open questions ({len(oq)}):", f"❓ أسئلة مفتوحة ({len(oq)}):", lang))
        lines += ["  " + timeline.blocker_line(b, lang, technical) for b in oq[:3]]
    other = [b for b in d.get("blockers") or [] if b["kind"] not in ("question", "stale_decision")]
    if other:
        lines.append(_t(f"🚧 Blockers ({len(other)}):", f"🚧 العوائق ({len(other)}):", lang))
        lines += ["  " + timeline.blocker_line(b, lang, technical) for b in other[:4]]
    if technical and (d.get("repos") or (d.get("code") or {}).get("total")):
        by = (d.get("code") or {}).get("by_repo") or {}
        parts = [f"{k} ({v})" for k, v in sorted(by.items(), key=lambda kv: -kv[1])[:5]]
        lines.append(_t("🗂️ Code map: ", "🗂️ خريطة الكود: ", lang)
                     + (", ".join(parts) if parts else ", ".join(str(r) for r in d["repos"][:5]))
                     + f" — /project code {d['initiative_id']}")
    na = d.get("next_actions") or []
    if na:
        lines.append(_t("👉 Next 3 actions:", "👉 أهم 3 خطوات جاية:", lang))
        for i, a in enumerate(na, 1):
            mine = _t(" (you)", " (إنت)", lang) if a.get("mine") else (
                f" ({a.get('who')})" if a.get("who") else "")
            lines.append(f"  {i}. {str(a.get('text') or '')[:120]}{mine}")
    lines.append(_t(f"Timeline: /project timeline {d['initiative_id']}",
                    f"الجدول الزمني: /project timeline {d['initiative_id']}", lang)
                 if technical or not ar else "")
    return "\n".join(x for x in lines if x)


def brief_text(tenant_id: str, ini: dict, user: dict, lang: str = "en") -> str:
    from initiatives.notify import is_plain_audience, pick_lang  # noqa: PLC0415
    return render_brief(brief_data(tenant_id, ini, user), pick_lang(user, lang),
                        technical=not is_plain_audience(user))


async def assign(*, tenant_id: str, ini: dict, actor: dict, target: dict, template: str,
                 replace_a: bool = False, lang: str = "en", source: str = "command") -> dict:
    """RACI swap + 'handoff' decision row + the brief to the new person.
    Raises raci.RaciError / store.StoreError (the caller maps them)."""
    from initiatives import flag, notify  # noqa: PLC0415
    plan = store.assign_template(tenant_id=tenant_id, initiative_id=ini["id"],
                                 user_id=target["id"], template=template, actor_id=actor["id"],
                                 replace_a=replace_a)
    moved = [n for n in plan.notes if "A moves" in n]
    did = None
    try:
        with store._db().get_cursor() as cur:
            did = store.insert_decision(
                cur, tenant_id=tenant_id, initiative_id=ini["id"], decision_type="handoff",
                title=f"{target.get('name') or target['id']} is now {template} on "
                      f"{ini.get('name')}"[:300],
                body={"user_id": target["id"], "template": template, "replace_a": replace_a,
                      "a_moved": moved[:20], "notes": plan.notes[:30], "source": source},
                source=f"handoff:{source}", snapshot={"A": actor["id"], "to": target["id"]},
                status="active", decided_by=actor["id"], outcome=f"assigned {template}")
    except Exception as e:  # the swap is done; a missing log row must not undo it
        log.warning("handoff_decision_log_failed", initiative_id=ini["id"], error=str(e)[:200])
    sent: dict = {}
    if flag.timeline_live(tenant_id, target["id"]) and target["id"] != actor["id"]:
        try:
            en = brief_text(tenant_id, ini, {**target, "lang": "en"}, "en")
            ar = brief_text(tenant_id, ini, {**target, "lang": "ar"}, "ar")
            intro_en = (f"👋 {actor.get('name') or 'Your teammate'} added you to the project "
                        f"'{ini.get('name')}' as {template}. Here is where it stands:\n\n")
            intro_ar = (f"👋 {actor.get('name') or 'زميلك'} ضافك عمشروع «{ini.get('name')}» "
                        f"كـ {template}. هيدا وين صار:\n\n")
            sent = await notify.send(tenant_id, target, intro_en + en, intro_ar + ar,
                                     kind="handoff_brief", initiative_id=ini["id"], lang=lang)
        except Exception as e:  # never fail the swap on the brief
            log.warning("handoff_brief_failed", initiative_id=ini["id"], error=str(e)[:200])
            sent = {"sent": False, "error": str(e)[:200]}
        if did:
            try:
                store.update_snapshot(tenant_id, did, {"brief": notify.record(sent)})
            except Exception as e:
                log.debug("handoff_snapshot_failed", error=str(e)[:160])
    log.info("project_handoff", tenant_id=tenant_id, initiative_id=ini["id"],
             user_id=target["id"], template=template, replace_a=replace_a, moved=len(moved),
             decision_id=did, brief_sent=bool(sent.get("sent")))
    return {"plan": plan, "moved": moved, "decision_id": did, "brief": sent}
