"""v2/agents/verify_fold.py — a «verify X» todo the customer didn't ask for never ships
as its own code step on the wrong project (verifyfix 2026-11-12, owner; forensic
~/projects/sq-tools/out/forensic-verify-step-2026-11-12.md §3).

S-BXS7JH: spec-gen emitted «التحقق من ظهور الدورات القصيرة في صفحة دوراتي بالواجهة»
(todo_type verification, primary artifact «the /dashboard/mycourses page in Student
Portal») scoped to Backend v1. The unsolicited-test strip ran BEFORE the confidence
retry, the retry's output replaced the spec and was never re-stripped, so the step
shipped — on the backend project, unable to see the page it was about.

specgen-verify-fold (default on, rollback =off in the flag store):
  * restrip(parsed, message, projects) — the strip runs again after EVERY
    replacement of the parsed spec (force-work retry, clarification retry,
    contract retries, confidence retry / bug bypass);
  * on_strip(todo, kept, projects) — when an unrequested verification todo is
    stripped, its check is FOLDED into the acceptance (done_when) of the earlier
    step that works on the project owning the checked artifact; when no step
    works on that project, it becomes ONE «check and adapt only if needed» step
    on the OWNING project (code_change, conditional_check) — it can only end
    «checked, no change needed» (with evidence) or fix the gap it finds.
Pure apart from logging; never raises (any error → the legacy strip).
"""
from __future__ import annotations

import re
from typing import Any, Optional

from observability.logging import get_logger

log = get_logger("squadcode.verify_fold")

def enabled() -> bool:
    try:
        return True
    except Exception as e:  # noqa: BLE001
        log.debug("verify_fold.flag_failed", error=type(e).__name__)
        return True


def _get(t: Any, key: str, default: Any = "") -> Any:
    if not isinstance(t, dict):
        return default
    if t.get(key) not in (None, ""):
        return t.get(key)
    d = t.get("data") if isinstance(t.get("data"), dict) else {}
    v = d.get(key)
    return default if v in (None, "") else v


def _set(t: dict, key: str, value: Any) -> None:
    d = t.get("data") if isinstance(t.get("data"), dict) else None
    if d is not None and key in d and key not in t:
        d[key] = value
    else:
        t[key] = value


def _edit_ids(t: Any) -> list:
    v = _get(t, "edit_project_ids", []) or []
    ids = [str(x) for x in v if x] if isinstance(v, list) else []
    pid = _get(t, "project_id", "")
    return ids or ([str(pid)] if pid else [])


def owner_project(todo: dict, projects: Optional[list]) -> Optional[dict]:
    """PURE. The project whose name the todo's artifact / title / text names
    (longest name wins); else the todo's first edit project; else None."""
    text = " ".join(str(_get(todo, k, "") or "") for k in ("primary_artifact", "title", "description",
                                                              "done_when")).lower()
    best = None
    for p in projects or []:
        name = str((p or {}).get("name") or "").strip().lower()
        if len(name) >= 3 and re.search(r"(?<![a-z0-9])" + re.escape(name) + r"(?![a-z0-9])", text):
            if best is None or len(name) > len(str(best.get("name") or "")):
                best = p
    if best:
        return {"id": str(best.get("id") or ""), "name": str(best.get("name") or "")}
    ids = _edit_ids(todo)
    if ids:
        name = next((str(p.get("name") or "") for p in projects or [] if str(p.get("id")) == ids[0]), "")
        return {"id": ids[0], "name": name}
    return None


def _check_text(todo: dict) -> str:
    title = str(_get(todo, "title", "") or "").strip()
    dw = str(_get(todo, "done_when", "") or "").strip()
    return (title + (f" — {dw}" if dw and dw not in title else "")).strip()[:600]


def on_strip(todo: dict, kept: list, projects: Optional[list]) -> Optional[dict]:
    """A verification todo is being stripped. Fold it into an earlier kept step
    (returns None — strip it) or convert it into ONE «check and adapt only if
    needed» step on the owning project (returns the converted todo — keep it)."""
    try:
        if not enabled() or not isinstance(todo, dict):
            return None
        owner = owner_project(todo, projects)
        code = [k for k in kept if isinstance(k, dict)
                and str(_get(k, "todo_type", "") or "code_change").lower() not in ("verification", "test_update")]
        target = None
        if owner:
            same = [k for k in code if owner["id"] in _edit_ids(k)]
            target = same[-1] if same else None
        known = {str(p.get("id")) for p in projects or [] if isinstance(p, dict)}
        if target is None and owner and owner["id"] in known and owner["id"] not in {
                i for k in code for i in _edit_ids(k)}:
            return _convert(todo, owner)
        target = target or (code[-1] if code else None)
        if target is None:
            return None
        dw = str(_get(target, "done_when", "") or "").rstrip()
        add = f"Also check, as part of this step: {_check_text(todo)}"
        if add not in dw:
            _set(target, "done_when", (dw + ("\n" if dw else "") + add)[:2000])
        log.info("specgen_verify_folded", into=str(_get(target, "title", ""))[:80],
                 check=str(_get(todo, "title", ""))[:80])
        return None
    except Exception as e:  # noqa: BLE001
        log.warning("verify_fold.on_strip_failed", error=f"{type(e).__name__}: {str(e)[:160]}")
        return None


def _convert(todo: dict, owner: dict) -> dict:
    title = str(_get(todo, "title", "") or "").strip()
    art = str(_get(todo, "primary_artifact", "") or title).strip()
    meets = str(_get(todo, "done_when", "") or _get(todo, "description", "") or title).strip()
    _set(todo, "todo_type", "code_change")
    _set(todo, "conditional_check", True)
    _set(todo, "edit_project_ids", [owner["id"]])
    if _get(todo, "project_id", ""):
        _set(todo, "project_id", owner["id"])
    _set(todo, "title", f"Check and adapt only if needed: {title}"[:300])
    _set(todo, "description", (
        f"Check {art} in {owner.get('name') or 'the project that owns it'} and change it ONLY if it does not "
        f"already meet: {meets}. If it already works, change nothing and report what you checked "
        f"(NO_CHANGES_NEEDED with file:line evidence).\n\n" + str(_get(todo, "description", "") or ""))[:4000])
    if not _get(todo, "touches_files_glob", []):
        _set(todo, "touches_files_glob", ["**/*"])
    log.info("specgen_verify_converted", project=str(owner.get("name") or owner["id"])[:60], check=title[:80])
    return todo


def restrip(parsed: Any, message: str, projects: Optional[list] = None) -> Any:
    """The unsolicited verification/test strip, re-applied to a REPLACED spec
    (retry output). Returns `parsed` (mutated in place)."""
    try:
        if enabled() and isinstance(parsed, dict):
            from v2.agents.spec_generator import _strip_unsolicited_test_todos  # noqa: PLC0415
            n = _strip_unsolicited_test_todos(parsed, message, projects)
            if n:
                log.info("specgen_restripped", stripped=n)
    except Exception as e:  # noqa: BLE001
        log.warning("verify_fold.restrip_failed", error=f"{type(e).__name__}: {str(e)[:160]}")
    return parsed


__all__ = ["enabled", "on_strip", "owner_project", "restrip"]
