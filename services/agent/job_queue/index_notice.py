"""job_queue/index_notice.py — «✅ <project> indexing complete!» reaches the user once per index result, not after every
background re-index (pytest #14853 run 3: the same «312 files indexed» line arrived twice after the plan was approved —
an atlas refresh / drift re-index of an unchanged repo re-sent it).

claim(project_id, total_files, force=False) is True when the message should go out: the first completed index of the
project, a new file count, or an explicit full re-index (force). The claim is one atomic UPDATE on
projects.settings.index_notified, so two workers never both send. Fail-open (a DB blip sends the line). Never raises.
"""
from __future__ import annotations

import json
from datetime import datetime, timezone

from observability.logging import get_logger

_log = get_logger("squadcode.index_notice")

_SQL = ("UPDATE projects SET settings = COALESCE(settings, '{}'::jsonb) || jsonb_build_object('index_notified', "
        "%s::jsonb) WHERE id = %s AND (%s OR COALESCE(settings->'index_notified'->>'files', '') <> %s) RETURNING id")


def claim(project_id: str, total_files: int, force: bool = False) -> bool:
    try:
        import db  # noqa: PLC0415
        rec = json.dumps({"files": int(total_files or 0), "at": datetime.now(timezone.utc).isoformat()})
        with db.get_cursor() as cur:
            cur.execute(_SQL, (rec, project_id, bool(force), str(int(total_files or 0))))
            row = cur.fetchone()
        if not row:
            _log.info("index_notice.duplicate_skipped", project_id=str(project_id)[:16], files=int(total_files or 0))
        return bool(row)
    except Exception as e:  # noqa: BLE001
        _log.warning("index_notice.claim_failed", error=type(e).__name__)
        return True


__all__ = ["claim"]
