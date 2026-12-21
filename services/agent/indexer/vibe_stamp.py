"""indexer/vibe_stamp.py — which commit a vibe file was built from (2026-10-29).

The vibe files (CLAUDE.md / AGENTS.md / SKILLS.md per project, generated from
the code index) were labelled for the LLM by the DB row's updated_at: "updated
0d ago — fresh". But the rows are rewritten by every index pass and the nightly
refresh even when the index itself is months old, and a user edit bumps it too
— the age said nothing about the CODE the file describes. Now every generated
file carries one line naming the indexed commit(s) it was built from:

    <!-- squad-vibe built_from=v1API@41994619 -->

and the prompt loader compares it with index_meta: same commit → "built from
the indexed commit — fresh"; different → "built from an OLDER commit than the
atlas — prefer Atlas facts". No stamp (hand-written / pre-stamp) → "unknown".
"""
from __future__ import annotations

import re
from typing import Optional

from observability.logging import get_logger

_log = get_logger("squadcode.vibe_stamp")
STAMP_RE = re.compile(r"^<!-- squad-vibe built_from=(?P<v>[^ ]*) -->\n?", re.M)


def current_shas(project_id: str) -> dict:
    """{repo_name: sha8} from index_meta. {} on any failure."""
    try:
        import db  # noqa: PLC0415
        with db.get_cursor() as cur:
            cur.execute("SELECT repo_name, last_indexed_sha FROM index_meta WHERE project_id = %s",
                        (project_id,))
            return {r["repo_name"]: (r["last_indexed_sha"] or "")[:8]
                    for r in (cur.fetchall() or []) if r.get("last_indexed_sha")}
    except Exception as e:  # noqa: BLE001
        _log.debug("vibe_stamp_shas_failed", error=type(e).__name__)
        return {}


def render(shas: dict) -> str:
    v = ",".join(f"{k}@{shas[k]}" for k in sorted(shas))
    return f"<!-- squad-vibe built_from={v} -->" if v else ""


def parse(content: str) -> Optional[dict]:
    m = STAMP_RE.search(content or "")
    if not m:
        return None
    out = {}
    for part in (m.group("v") or "").split(","):
        if "@" in part:
            k, v = part.rsplit("@", 1)
            out[k] = v
    return out


def apply(content: str, shas: dict) -> str:
    """Content with exactly one fresh stamp line on top (old stamps removed)."""
    if not content:
        return content
    body = STAMP_RE.sub("", content)
    line = render(shas)
    return f"{line}\n{body}" if line else body


def freshness(content: str, shas_now: dict) -> tuple[str, str]:
    """('fresh' | 'stale' | 'unknown', human note)."""
    built = parse(content)
    if built is None:
        return "unknown", "no build stamp"
    if not shas_now:
        return "unknown", "index state unknown"
    diff = [f"{k}@{built.get(k) or '?'}→{v}" for k, v in sorted(shas_now.items()) if built.get(k) != v]
    if not diff:
        return "fresh", "built from the indexed commit " + ",".join(f"{k}@{v}" for k, v in sorted(shas_now.items()))
    return "stale", "built from an OLDER commit than the atlas (" + "; ".join(diff[:3]) + ")"


__all__ = ["STAMP_RE", "apply", "current_shas", "freshness", "parse", "render"]
