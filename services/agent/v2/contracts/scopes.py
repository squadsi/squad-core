"""v2/contracts/scopes.py — per-PROJECT evaluation scopes for a multi-project todo.

2026-09-06 per-todo-gates audit: `feedforward._todo_identity` returned the
FIRST milestone's project_id and `_collect_diff` MERGED every milestone's diff
into one map. A todo spanning two projects (backend + frontend in ONE todo)
was therefore judged as "project A with A+B's files": the consumer-side
contract (party project B) never matched (`_party_matches` keys on the
project for idx-bound parties), the producer-side gate extracted routes from
B's TypeScript as if they were A's, and the consumer lock scanned A's C# for
B's calls. Every gate now walks `project_scopes(todo_result)` — one
(project_id, diff) per project — and matches parties PER SCOPE.

Party matching stays exactly the reviewed rule (`feedforward._party_matches`:
stable todo_id first, else (project_id, todo_idx)) for a single-project todo.
Only when the todo spans several projects is the party additionally required
to name THIS scope's project (a party without a project_id still matches).

Pure; never raises on the documented shapes.
"""
from __future__ import annotations

import re
from typing import Optional


def project_scopes(todo_result: dict, fallback_pid: str = "") -> list[tuple[str, dict[str, str]]]:
    """[(project_id, {file: difftext})] — one entry PER PROJECT the todo
    touched, in first-seen milestone order. A milestone without a
    project_id is attributed to `fallback_pid`. Milestones with an empty
    diff contribute no scope (so `not scopes` ⇔ the old `not diff`)."""
    order: list[str] = []
    diffs: dict[str, dict[str, str]] = {}
    for ms in ((todo_result or {}).get("milestones") or []):
        if not isinstance(ms, dict):
            continue
        dpf = ms.get("diff_per_file") or {}
        if not isinstance(dpf, dict) or not dpf:
            continue
        pid = str(ms.get("project_id") or fallback_pid or "")
        if pid not in diffs:
            diffs[pid] = {}
            order.append(pid)
        for k, v in dpf.items():
            diffs[pid][str(k)] = str(v)
    return [(pid, diffs[pid]) for pid in order if diffs[pid]]


def party_in_scope(party: dict, pid: str, tidx: Optional[int], tid: str,
                   multi_project: bool) -> bool:
    """`feedforward._party_matches` plus, for a MULTI-project todo only, the
    party must name this scope's project (or carry no project at all)."""
    from v2.contracts.feedforward import _party_matches  # noqa: PLC0415
    if not _party_matches(party, pid, tidx, tid):
        return False
    if not multi_project:
        return True
    p_pid = str((party or {}).get("project_id") or "")
    return (not p_pid) or p_pid == pid


def role_in_scope(contract: dict, pid: str, tidx: Optional[int], tid: str,
                  multi_project: bool) -> Optional[str]:
    """'producer' | 'consumer' | None for THIS project scope."""
    if not isinstance(contract, dict):
        return None
    if party_in_scope(contract.get("producer") or {}, pid, tidx, tid, multi_project):
        return "producer"
    if any(party_in_scope(x, pid, tidx, tid, multi_project)
           for x in (contract.get("consumers") or []) if isinstance(x, dict)):
        return "consumer"
    return None


def static_segment_count(path: str) -> int:
    """Number of STATIC (non-param, non-version-template) segments in a route
    path, on the shared comparison key. `/api/NationalDayOffer/current` → 3;
    `/current` → 1; `/{id}` → 0."""
    from v2.contracts.resolve import _cmp_key  # noqa: PLC0415
    n = 0
    for seg in _cmp_key(str(path or "")).strip("/").split("/"):
        if not seg or seg == "{p}" or re.fullmatch(r"v\{p\}", seg):
            continue
        n += 1
    return n


__all__ = ["project_scopes", "party_in_scope", "role_in_scope", "static_segment_count"]
