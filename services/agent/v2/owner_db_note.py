"""v2/owner_db_note.py — the ONE plain «the database needs a step on the server» line appended to the owner's final
✅ / held line of a request (sq-merge-safety, lane B side of the cross-lane interface).

Owner 2026-11-25 (acmev1#156): the entity gained three columns, the PR was merged at 04:04, and the back end
does not apply database changes by itself — nothing in her chat said the database needed a step. Lane A owns
v2/migration_deploy.owner_db_line(an, prs, lang, dialect) (one fixed-template line, '' when no PR carries a migration
into a repo that does not auto-migrate); this module only calls it safely and appends its line ONCE per request
(analysis[KEY].told keeps the hashes of the lines already told), on its own line. Never raises.
"""
from __future__ import annotations

import hashlib
import time
from typing import Any, Callable, Optional

from observability.logging import get_logger

_log = get_logger("squadcode.owner_db_note")

KEY = "owner_db_line"


def db_line(an: Optional[dict], prs: Any, lang: str = "en", dialect: str = "") -> str:
    """The lane-A owner line for these PRs ('' when not applicable / the module is absent). Never raises."""
    try:
        from v2 import migration_deploy as _md  # noqa: PLC0415 — lane A (sq-merge-safety)
    except ImportError as e:
        _log.debug("owner_db_note.module_missing", error=type(e).__name__)
        return ""
    try:
        return str(_md.owner_db_line(an or {}, [u for u in prs or [] if u], lang=lang or "en",
                                     dialect=dialect or "") or "").strip()
    except Exception as e:  # noqa: BLE001 — the owner line goes out without it
        _log.warning("owner_db_note.db_line_failed", error=type(e).__name__)
        return ""


def _h(line: str) -> str:
    return hashlib.sha1(line.encode("utf-8", "ignore")).hexdigest()[:12]


def append(text: str, *, spec_id: str, an: Optional[dict], prs: Any, lang: str = "en", dialect: str = "",
           update_spec: Optional[Callable] = None) -> str:
    """text + a new line + the db line, the first time this line is told for the request; text unchanged otherwise.
    Never raises."""
    try:
        if not text:
            return text
        from v2 import todo_delivery as _td  # noqa: PLC0415 — every final here: no done claim over a not-done step
        text = _td.apply(text, an, lang, dialect)
        line = db_line(an, prs, lang, dialect)
        if not line or line in text:
            return text
        cur = (an or {}).get(KEY)
        st = dict(cur) if isinstance(cur, dict) else {}
        told = [str(x) for x in st.get("told") or []]
        h = _h(line)
        if h in told:
            return text
        st.update(told=(told + [h])[-10:], at=time.time())
        if spec_id:
            if update_spec is None:
                from v2.spec import update_spec  # noqa: PLC0415
            update_spec(spec_id, analysis={KEY: st})
        if isinstance(an, dict):
            an[KEY] = st
        return f"{text}\n{line}"
    except Exception as e:  # noqa: BLE001
        _log.warning("owner_db_note.append_failed", spec_id=str(spec_id)[:16], error=type(e).__name__)
        return text


__all__ = ["KEY", "append", "db_line"]
