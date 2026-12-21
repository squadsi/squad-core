"""identity/no_projects.py — "No projects configured for your workspace" said
the WRONG thing (Phase 7 / 23).

The workspace usually HAS projects; the person just isn't a member of any. The
message now says which it is, in their language, names the admins to ask, and
each admin (owner / super_admin of the workspace) gets ONE card
«فلان طلب وما عنده مشاريع — ضيفه؟» with one-click buttons per project
(➕ <project> … ➕ All) — at most once per person per 24 h.

Adding is done by the admin's own press (chat/actions → click(); the admin's
role is re-checked at the press), recorded in audit_log
(membership.added_from_card), and the person is told they can send again.
"""
from __future__ import annotations

from typing import Optional

from observability.logging import get_logger

log = get_logger(__name__)

KIND = "member_add"
ADMIN_ROLES = ("owner", "super_admin")
REQUESTED = "membership.requested"
ADDED = "membership.added_from_card"
MAX_BUTTONS = 4


def _t(en: str, ar: str, lang: str) -> str:
    return ar if (lang or "en").startswith("ar") else en


def resolve_user(phone: str, tenant_id: str) -> Optional[dict]:
    """The person behind a session identity (WhatsApp / Telegram phone, Slack →
    the Squad user id)."""
    import db  # noqa: PLC0415
    from identity import resolver  # noqa: PLC0415
    u = None
    try:
        u = resolver.get_user(phone) or db.get_user(phone)
    except Exception as e:  # noqa: BLE001
        log.info("no_projects_user_lookup_failed", error=str(e)[:160])
    if u and tenant_id and (u.get("tenant_id") or tenant_id) != tenant_id:
        return None
    return u


def workspace_projects(tenant_id: str) -> list:
    from identity import resolver  # noqa: PLC0415
    allp = resolver.load_json("projects") or {}
    out = [{"id": pid, "name": (p or {}).get("name") or pid} for pid, p in allp.items()
           if (p or {}).get("tenant_id") == tenant_id and not (p or {}).get("archived")]
    return sorted(out, key=lambda p: p["name"].lower())


def admins(tenant_id: str) -> list:
    import db  # noqa: PLC0415
    try:
        return db.get_tenant_users_by_roles(tenant_id, list(ADMIN_ROLES))
    except Exception as e:  # noqa: BLE001
        log.warning("no_projects_admins_failed", tenant_id=tenant_id, error=str(e)[:160])
        return []


def diagnose(phone: str, tenant_id: str) -> dict:
    """{kind: no_projects_in_workspace | not_member | unknown_user, user, projects, admins}"""
    user = resolve_user(phone, tenant_id)
    projects = workspace_projects(tenant_id) if tenant_id else []
    adm = [a for a in admins(tenant_id) if not user or a.get("id") != user.get("id")]
    if not user:
        kind = "unknown_user"
    elif not projects:
        kind = "no_projects_in_workspace"
    else:
        kind = "not_member"
    return {"kind": kind, "user": user, "projects": projects, "admins": adm}


def _names(adm: list, lang: str) -> str:
    names = [a.get("name") or a.get("email") or "" for a in adm[:3]]
    names = [n for n in names if n]
    if not names:
        return _t("your workspace admin", "مسؤول مساحة العمل", lang)
    sep = " أو " if (lang or "en").startswith("ar") else " or "
    return sep.join(names)


def message(info: dict, lang: str) -> str:
    who = _names(info.get("admins") or [], lang)
    kind = info.get("kind")
    if kind == "not_member":
        return _t(f"You're not a member of any project in this workspace yet, so I can't start "
                  f"work for you. I've asked {who} to add you — or ask them directly. Once "
                  "you're added, just send your request again.",
                  f"لسّا ما إنت عضو بأي مشروع بهالمساحة، فما بقدر إبدأ شغل إلك. طلبت من {who} "
                  "يضيفوك — أو احكي معهم مباشرة. بس ينضافوك ابعت طلبك من جديد.", lang)
    if kind == "no_projects_in_workspace":
        return _t(f"This workspace has no projects set up yet. Ask {who} to connect a repository "
                  "as a project, then send your request again.",
                  f"هالمساحة ما فيها مشاريع لسّا. اطلب من {who} يربط ريبو كمشروع، وبعدين ابعت "
                  "طلبك من جديد.", lang)
    return _t(f"I couldn't match you to a member of this workspace. Ask {who} to invite you.",
              f"ما قدرت لاقيك كعضو بهالمساحة. اطلب من {who} يدعوك.", lang)


def reply(phone: str, tenant_id: str, lang: str = "en", *, request_text: str = "") -> str:
    """The message for the person + (not_member) the admins' card, in the
    background. Never raises — falls back to the old sentence."""
    try:
        info = diagnose(phone, tenant_id)
        if info["kind"] == "not_member" and info.get("admins"):
            _ask_admins_bg(tenant_id, info, request_text)
        log.info("no_projects_reply", tenant_id=tenant_id, kind=info["kind"],
                 admins=len(info.get("admins") or []), projects=len(info.get("projects") or []))
        return message(info, lang)
    except Exception as e:  # noqa: BLE001
        log.warning("no_projects_reply_failed", tenant_id=tenant_id, error=str(e)[:200])
        return _t("No projects configured for your workspace. Ask an admin to add one.",
                  "ما في مشاريع مضبوطة إلك بهالمساحة. اطلب من مسؤول يضيفك.", lang)


def _ask_admins_bg(tenant_id: str, info: dict, request_text: str) -> None:
    import asyncio  # noqa: PLC0415
    try:
        asyncio.get_running_loop().create_task(ask_admins(tenant_id, info, request_text))
    except RuntimeError as e:   # no loop (sync caller): skip the card, the message stands
        log.info("no_projects_no_loop", error=str(e)[:120])


def _recent_request(tenant_id: str, user_id: str) -> bool:
    from security import audit  # noqa: PLC0415
    return any((r.get("details") or {}).get("tenant_id") == tenant_id
               for r in audit.find(REQUESTED, target=user_id, since_hours=24, limit=5))


def card_body(user: dict, request_text: str, lang: str) -> str:
    name = user.get("name") or user.get("email") or user.get("id")
    req = (request_text or "").strip().replace("\n", " ")[:160]
    return _t(f"👤 {name} asked Squad for something but isn't a member of any project — add them?"
              + (f"\n“{req}”" if req else ""),
              f"👤 {name} طلب وما عنده مشاريع — ضيفه؟" + (f"\n«{req}»" if req else ""), lang)


async def ask_admins(tenant_id: str, info: dict, request_text: str = "") -> int:
    """One card per admin, once per person per 24 h. Returns how many were sent."""
    from chat import direct  # noqa: PLC0415
    from chat.cards import Button  # noqa: PLC0415
    from security import audit  # noqa: PLC0415
    user = info.get("user") or {}
    if not user.get("id") or _recent_request(tenant_id, user["id"]):
        return 0
    audit.record(REQUESTED, tenant_id=tenant_id, actor="system", target=user["id"],
                 channel="chat", details={"admins": [a.get("id") for a in info["admins"]]})
    projects = info.get("projects") or []
    sent = 0
    for adm in info["admins"]:
        lang = direct.lang_of(adm)
        buttons = [Button(f"p{i}", "➕ " + p["name"][:24], "primary" if i == 0 else "")
                   for i, p in enumerate(projects[:MAX_BUTTONS])]
        if len(projects) > 1:
            buttons.append(Button("all", _t("➕ All projects", "➕ كل المشاريع", lang)))
        buttons.append(Button("no", _t("Not now", "مش هلّق", lang)))
        r = await direct.send_card(tenant_id, adm, kind=KIND,
                                   body=card_body(user, request_text, lang), buttons=buttons,
                                   data={"user_id": user["id"],
                                         "projects": [p["id"] for p in projects[:MAX_BUTTONS]],
                                         "all": [p["id"] for p in projects]}, lang=lang)
        sent += 1 if r.get("sent") else 0
    log.info("no_projects_admins_asked", tenant_id=tenant_id, user_id=user["id"], sent=sent)
    return sent


async def click(*, tenant_id: str, user_id: str, a: dict, key: str, channel: str):
    """The admin's press on a member_add card (chat/actions._click routes it)."""
    import db  # noqa: PLC0415
    from chat import direct, repo  # noqa: PLC0415
    from chat.actions import ClickResult  # noqa: PLC0415
    from identity import resolver  # noqa: PLC0415
    from security import audit  # noqa: PLC0415
    subj = a.get("subject_json") or {}
    lang = subj.get("lang") or "en"
    data = subj.get("ui") or {}
    if a.get("tenant_id") != tenant_id or user_id != a.get("actor_user_id"):
        return ClickResult(False, _t("This card is for someone else.", "هالبطاقة لحدا تاني.", lang),
                           "refused", ephemeral=True)
    admin = db.get_user(user_id) or {}
    if (admin.get("role") or "").lower() not in ADMIN_ROLES or admin.get("tenant_id") != tenant_id:
        return ClickResult(False, _t("Only a workspace admin can add members.",
                                     "بس مسؤول المساحة بيقدر يضيف أعضاء.", lang),
                           "refused", ephemeral=True)
    if not repo.claim(a["id"], user_id=user_id, option=key, channel=channel):
        return ClickResult(False, _t("Already handled.", "انعملت من قبل.", lang), "already",
                           ephemeral=True)
    if key == "no":
        return ClickResult(True, _t("OK — not now.", "تمام — مش هلّق.", lang), "done")
    pids = list(data.get("all") or []) if key == "all" else \
        [p for i, p in enumerate(data.get("projects") or []) if key == f"p{i}"]
    target = db.get_user(data.get("user_id") or "") or {}
    if not pids or not target or target.get("tenant_id") != tenant_id:
        repo.release(a["id"], user_id=user_id)
        return ClickResult(False, _t("That person or project isn't here any more.",
                                     "هالشخص أو المشروع ما عاد موجود.", lang), "invalid",
                           ephemeral=True)
    have = {p.get("id") for p in db.get_user_projects(target["id"]) or []}
    added = []
    for pid in pids:
        if pid in have:
            continue
        db.add_membership(target["id"], pid, tenant_id)
        added.append(pid)
    resolver.invalidate_cache(f"user_projects:{target['id']}")
    names = {p["id"]: p["name"] for p in workspace_projects(tenant_id)}
    shown = ", ".join(names.get(p, p) for p in pids)
    audit.record(ADDED, tenant_id=tenant_id, actor=user_id, actor_name=admin.get("name") or "",
                 target=target["id"], channel=channel, details={"projects": pids, "added": added})
    await direct.send_text(
        tenant_id, target,
        f"✅ {admin.get('name') or 'An admin'} added you to: {shown}. Send your request again.",
        f"✅ {admin.get('name') or 'المسؤول'} ضافك على: {shown}. ابعت طلبك من جديد.",
        kind="member_added")
    log.info("no_projects_member_added", tenant_id=tenant_id, admin=user_id, user=target["id"],
             n=len(added))
    tname = target.get("name") or target.get("email") or target["id"]
    return ClickResult(True, _t(f"✅ Added {tname} to {shown} — they've been told.",
                                f"✅ ضفت {tname} على {shown} — وصلو خبر.", lang), "done")



def for_session(phone: str, tenant_id: str, request_text: str = "") -> str:
    """The spec pipeline's entry (v2/orchestration/spec_orchestrator.py): the
    person's reply language, then reply()."""
    lang = "en"
    try:
        from v2.orchestration import session_manager  # noqa: PLC0415
        lang = session_manager.reply_lang(phone, tenant_id) or "en"
    except Exception as e:  # noqa: BLE001
        log.info("no_projects_lang_failed", error=str(e)[:120])
    return reply(phone, tenant_id, lang, request_text=request_text)
