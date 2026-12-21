"""initiatives/rename.py — rename a project (owner 2026-10-26: a name-parse bug
created «في اكاديميات Acme Funnels يقدر» instead of "Acme Funnels").

Who: ONLY the project's A for the project sheet (charter_approval cell; the A's
current global role must still allow A — R8.9). Every rename is a decision_log
row (decision_type 'project_rename', status active, decided_by = the A) with
the old and new names. Entry points: /project rename <project> <new name> and
the ✏️ Rename button on the project card (chat/guide_cards.next_card).
"""
from __future__ import annotations

import re

from initiatives import store
from observability.logging import get_logger

log = get_logger(__name__)

MAX_NAME = 120
DECISION_TYPE = "project_rename"
_ENDED = ("cancelled", "done")


def clean(text: str) -> str:
    """One line, no surrounding quotes, collapsed spaces, ≤ MAX_NAME. PURE."""
    s = (text or "").strip().splitlines()[0] if (text or "").strip() else ""
    s = re.sub(r"\s+", " ", s).strip(" \"'«»“”‘’.,;:")
    return s[:MAX_NAME].rstrip()


def may_rename(tenant_id: str, ini: dict, user: dict) -> bool:
    """A-only (never raises; False on any doubt)."""
    try:
        if not user or not ini or user.get("tenant_id") != tenant_id:
            return False
        from initiatives import raci  # noqa: PLC0415
        cell = store.resolve_cell(tenant_id, "initiative", ini["id"], "charter_approval")
        return cell.get("A") == user.get("id") and \
            raci.role_allows((user.get("role") or "").strip(), "A", "charter_approval")
    except Exception as e:
        log.debug("project_rename_check_failed", error=str(e)[:160])
        return False


def can_offer(tenant_id: str, ini: dict, user: dict) -> bool:
    """Show ✏️ Rename on the project card?"""
    return not ini.get("archived_at") and (ini.get("status") or "") not in _ENDED \
        and may_rename(tenant_id, ini, user)


def rename(*, tenant_id: str, initiative_id: str, new_name: str, user: dict,
           source: str = "command") -> dict:
    """Raises store.StoreError: empty_name / name_unchanged / not_accountable /
    name_taken / project not found."""
    name = clean(new_name)
    if not name:
        raise store.StoreError("empty_name")
    with store._db().get_cursor() as cur:
        ini = store._require(cur, tenant_id, initiative_id)
        old = ini.get("name") or ""
        if name == old:
            raise store.StoreError("name_unchanged")
        if not may_rename(tenant_id, ini, user):
            raise store.StoreError("not_accountable")
        cur.execute("SELECT id FROM initiatives WHERE tenant_id = %s AND id <> %s AND "
                    "lower(name) = lower(%s) AND archived_at IS NULL LIMIT 1",
                    (tenant_id, initiative_id, name))
        if cur.fetchone():
            raise store.StoreError("name_taken")
        did = store.insert_decision(
            cur, tenant_id=tenant_id, initiative_id=initiative_id, decision_type=DECISION_TYPE,
            title=f"Project renamed: {old} → {name}"[:300],
            body={"from": old, "to": name, "source": source}, source=f"rename:{source}",
            snapshot={"A": user["id"], "role": user.get("role") or ""}, status="active",
            decided_by=user["id"], outcome=f"{old} → {name}"[:300])
        cur.execute("UPDATE initiatives SET name = %s, updated_at = now() "
                    "WHERE id = %s AND tenant_id = %s", (name, initiative_id, tenant_id))
    log.info("initiative_renamed", tenant_id=tenant_id, initiative_id=initiative_id,
             decision_id=did, user_id=user["id"], source=source)
    return {"from": old, "to": name, "decision_id": did}


def refusal(code: str, lang: str) -> str:
    from initiatives.kickoff_state import t  # noqa: PLC0415
    msgs = {
        "empty_name": ("Send the new name, e.g. /project rename <project> Acme Funnels.",
                       "ابعت الاسم الجديد، مثلاً ‎/project rename <المشروع> Acme Funnels."),
        "name_unchanged": ("That's already its name.", "هاد اسمه أصلاً."),
        "not_accountable": ("Only the project's decision-maker (A) can rename it.",
                            "بس صاحب القرار (A) بالمشروع بقدر يغيّر اسمه."),
        "name_taken": ("Another project already has that name — pick a different one.",
                       "في مشروع تاني بنفس الاسم — اختار اسم غيره."),
    }
    en, ar = msgs.get(code, ("That project isn't there any more.", "هالمشروع ما عاد موجود."))
    return t(en, ar, lang)


def done_text(res: dict, lang: str) -> str:
    from initiatives.kickoff_state import t  # noqa: PLC0415
    return t(f"✏️ Renamed: “{res['from']}” → “{res['to']}” (saved in the decision log).",
             f"✏️ تغيّر الاسم: «{res['from']}» ← «{res['to']}» (انحفظ بسجل القرارات).", lang)
