"""
v2/orchestration/sprint_orchestrator.py — DEPRECATED 2026-04-28.

Founder mandate: only spec / todo / milestone are canonical units.
This module wrote to `v2_sprints` (a JSONB-buried "stories" array)
and the polymorphic features/user_stories tables. Both are FROZEN.

Reads still work so historical sprints can be audited in the admin
panel. Every create/update function below raises LegacyDisabledError
the moment app code calls it, so a forgotten code path fails loud
instead of silently writing to a deprecated table.

Replacement: v2/spec.py (specs + todos + milestones). All `/feature`
commands now route through spec_orchestrator → spec_generator, which
emits a spec with N todos (one per user story); each todo has its own
parallel analysis + plan + execution stages.
"""

import json
import uuid
from dataclasses import asdict, dataclass, field
from typing import Optional

from psycopg2.extras import Json

import db as _db
from v2.legacy_guard import block_legacy_write, emit_deprecation_banner

emit_deprecation_banner(__name__, replacement="v2/spec.py + spec_orchestrator.py")

# ── Data Model ───────────────────────────────────────────────────────────

@dataclass
class StoryEntry:
    """One user story within a sprint."""
    id: str = field(default_factory=lambda: str(uuid.uuid4())[:8])
    title: str = ""
    description: str = ""
    acceptance_criteria: str = ""
    depends_on: list[str] = field(default_factory=list)
    status: str = "pending"         # pending | approved | in_progress | done | failed | skipped | rejected
    session_id: str = ""            # child session (created at execution time)
    spec_id: str = ""               # child spec (created at execution time)
    pr_urls: list[str] = field(default_factory=list)
    error: str = ""
    order: int = 0


# ── CRUD ─────────────────────────────────────────────────────────────────

def create_sprint(
    session_id: str,
    workspace_id: str,
    tenant_id: str,
    feature_text: str,
    stories: list[dict],
) -> dict:
    """DEPRECATED — raises LegacyDisabledError. See module docstring."""
    block_legacy_write("v2_sprints", "sprint_orchestrator.create_sprint")
    sprint_id = str(uuid.uuid4())
    with _db.get_cursor() as cur:
        cur.execute("""
            INSERT INTO v2_sprints
            (id, session_id, workspace_id, tenant_id, feature_text, stories, state)
            VALUES (%s, %s, %s, %s, %s, %s, %s)
            RETURNING *
        """, (
            sprint_id, session_id, workspace_id, tenant_id,
            feature_text, Json(stories), "breaking_down",
        ))
        return dict(cur.fetchone())


def get_sprint(sprint_id: str) -> Optional[dict]:
    with _db.get_cursor() as cur:
        cur.execute("SELECT * FROM v2_sprints WHERE id = %s", (sprint_id,))
        row = cur.fetchone()
        return dict(row) if row else None


def get_sprint_by_session(session_id: str) -> Optional[dict]:
    with _db.get_cursor() as cur:
        cur.execute(
            "SELECT * FROM v2_sprints WHERE session_id = %s ORDER BY created_at DESC LIMIT 1",
            (session_id,),
        )
        row = cur.fetchone()
        return dict(row) if row else None


def update_sprint(sprint_id: str, **kwargs) -> Optional[dict]:
    """DEPRECATED — raises LegacyDisabledError. See module docstring."""
    block_legacy_write("v2_sprints", "sprint_orchestrator.update_sprint")
    if not kwargs:
        return get_sprint(sprint_id)
    processed = {}
    for k, v in kwargs.items():
        if isinstance(v, (dict, list)):
            processed[k] = Json(v)
        else:
            processed[k] = v
    set_parts = [f"{k} = %s" for k in processed]
    set_parts.append("updated_at = NOW()")
    values = list(processed.values()) + [sprint_id]
    with _db.get_cursor() as cur:
        cur.execute(
            f"UPDATE v2_sprints SET {', '.join(set_parts)} WHERE id = %s RETURNING *",
            values,
        )
        row = cur.fetchone()
        return dict(row) if row else None


def update_story(sprint_id: str, story_id: str, **fields) -> Optional[dict]:
    """Update a single story within the sprint."""
    sprint = get_sprint(sprint_id)
    if not sprint:
        return None
    stories = sprint.get("stories") or []
    for s in stories:
        if s["id"] == story_id:
            s.update(fields)
            break
    return update_sprint(sprint_id, stories=stories)


# ── Story Helpers ────────────────────────────────────────────────────────

def get_ordered_stories(sprint: dict) -> list[dict]:
    """Return stories sorted by order."""
    stories = sprint.get("stories") or []
    return sorted(stories, key=lambda s: s.get("order", 0))


def get_active_story(sprint: dict) -> Optional[dict]:
    """Get the currently in-progress story."""
    for s in (sprint.get("stories") or []):
        if s.get("status") == "in_progress":
            return s
    return None


def get_next_story(sprint: dict, completed: set, failed: set) -> Optional[dict]:
    """Get the next executable story (all deps met, not blocked)."""
    for s in get_ordered_stories(sprint):
        if s.get("status") not in ("pending", "approved"):
            continue
        deps = s.get("depends_on") or []
        if any(d in failed for d in deps):
            continue
        if all(d in completed for d in deps):
            return s
    return None


def skip_dependent_stories(sprint_id: str, failed_story_id: str):
    """Mark all stories that depend on the failed story as skipped."""
    sprint = get_sprint(sprint_id)
    if not sprint:
        return
    stories = sprint.get("stories") or []
    _to_skip = set()
    _to_skip.add(failed_story_id)

    changed = True
    while changed:
        changed = False
        for s in stories:
            if s["id"] in _to_skip:
                continue
            if s.get("status") not in ("pending", "approved"):
                continue
            deps = s.get("depends_on") or []
            if any(d in _to_skip for d in deps):
                _to_skip.add(s["id"])
                changed = True

    _to_skip.discard(failed_story_id)
    for sid in _to_skip:
        update_story(sprint_id, sid, status="skipped", error="Depends on failed story")


def all_stories_terminal(sprint: dict) -> bool:
    """Check if all stories are in a terminal state."""
    stories = sprint.get("stories") or []
    if not stories:
        return True
    return all(
        s.get("status") in ("done", "failed", "skipped", "rejected")
        for s in stories
    )


# ── LLM Breakdown ───────────────────────────────────────────────────────

def break_feature_into_stories(
    feature_text: str,
    projects: dict,
    tenant_id: str = "",
) -> list[dict]:
    """
    Use LLM to break a feature into user stories.
    Returns list of StoryEntry dicts.
    """
    from claude_runner import _get_litellm_model, model_out_limit, quick_llm

    # Build project list with roles
    _project_lines = []
    for pid, p in projects.items():
        name = p.get("name", pid)
        _role = ""
        try:
            from workspace.store import read_file as _sr
            _claude = _sr(tenant_id, "project", pid, "CLAUDE.md") or ""
            import re
            _m = re.search(r'\*\*Purpose:\*\*\s*(.+)', _claude)
            if _m:
                _role = f" — {_m.group(1).strip()}"
        except Exception:
            pass
        _project_lines.append(f"- {name}{_role}")
    _project_list = "\n".join(_project_lines)

    _prompt = (
        "You are a technical product manager breaking a feature into user stories.\n\n"
        f"## Feature\n{feature_text}\n\n"
        f"## Available Projects\n{_project_list}\n\n"
        "## Rules\n"
        "- Each story must be a SINGLE, independently deliverable piece of work\n"
        "- Order by dependency: backend/API stories before frontend stories\n"
        "- Each story should target 1-2 projects maximum\n"
        "- 3-8 stories typical. Never more than 10.\n"
        "- Mark dependencies: which stories must complete before others can start\n"
        "- Use story IDs (s1, s2, s3...) for dependencies\n\n"
        "## Output Format (JSON array)\n"
        "[\n"
        '  {"id": "s1", "title": "Short title", "description": "What to implement", '
        '"acceptance_criteria": "How to verify", "depends_on": [], "projects": ["project_name"]},\n'
        '  {"id": "s2", "title": "...", "description": "...", '
        '"acceptance_criteria": "...", "depends_on": ["s1"], "projects": ["project_name"]}\n'
        "]\n\n"
        "Output ONLY valid JSON. No markdown fences. No explanation."
    )

    _sprint_model, _ = _get_litellm_model("classification")
    raw = quick_llm(
        messages=[{"role": "user", "content": _prompt}],
        task_type="classification",
        max_tokens=model_out_limit(_sprint_model),
    )

    return _parse_stories(raw)


def _parse_stories(raw: str) -> list[dict]:
    """Parse LLM output into StoryEntry dicts."""
    raw = raw.strip()
    if raw.startswith("```"):
        raw = raw.split("```")[1]
        if raw.startswith("json"):
            raw = raw[4:]

    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        import re
        _match = re.search(r'\[[\s\S]*\]', raw)
        if _match:
            try:
                parsed = json.loads(_match.group())
            except json.JSONDecodeError:
                return []
        else:
            return []

    if not isinstance(parsed, list):
        return []

    stories = []
    for i, item in enumerate(parsed):
        if not isinstance(item, dict):
            continue
        stories.append(asdict(StoryEntry(
            id=item.get("id", f"s{i + 1}"),
            title=item.get("title", f"Story {i + 1}"),
            description=item.get("description", ""),
            acceptance_criteria=item.get("acceptance_criteria", ""),
            depends_on=item.get("depends_on", []),
            order=i,
        )))
    return stories


# ── Formatting ───────────────────────────────────────────────────────────

_STATUS_ICONS = {
    "pending": "\u2B1C",        # ⬜
    "approved": "\U0001f7e6",   # 🟦
    "in_progress": "\u23f3",    # ⏳
    "done": "\u2705",           # ✅
    "failed": "\u274c",         # ❌
    "skipped": "\u23ed\ufe0f",  # ⏭️
    "rejected": "\u26d4",       # ⛔
}


def format_story_breakdown(sprint: dict) -> str:
    """Format story breakdown for user approval. Includes each story's
    description and acceptance criteria so the user sees the full plan
    before approving execution."""
    stories = get_ordered_stories(sprint)
    lines = [f"*Feature:* {sprint.get('feature_text', '')[:400]}\n"]
    lines.append(f"Broken into {len(stories)} stor{'y' if len(stories) == 1 else 'ies'}:\n")

    for i, s in enumerate(stories, 1):
        deps = ""
        if s.get("depends_on"):
            dep_names = ", ".join(f"#{d}" for d in s["depends_on"])
            deps = f" _[depends on {dep_names}]_"
        lines.append(f"*{i}. {s['title']}*{deps}")
        if s.get("description"):
            lines.append(f"   {s['description'][:400]}")
        if s.get("acceptance_criteria"):
            lines.append(f"   _Done when:_ {s['acceptance_criteria'][:300]}")
        lines.append("")

    lines.append("\u2705 Approve  |  \u274c Cancel")
    return "\n".join(lines)


_CHILD_STATE_LABELS = {
    "analyzing": "analyzing code",
    "pending_analysis_approval": "waiting for analysis approval",
    "pending_spec_approval": "waiting for analysis approval",
    "planning": "generating plan",
    "pending_plan_approval": "waiting for plan approval",
    "pending_plan_spec_approval": "waiting for plan approval",
    "executing": "executing changes",
    "pending_review": "waiting for review",
}


def format_sprint_progress(sprint: dict) -> str:
    """Format sprint progress with child session state for in-progress stories."""
    stories = get_ordered_stories(sprint)
    if not stories:
        return "No stories."

    lines = ["*Sprint Progress*\n"]
    for i, s in enumerate(stories, 1):
        icon = _STATUS_ICONS.get(s.get("status", "pending"), "\u2B1C")
        title = s.get("title", f"Story {i}")
        line = f"{icon} {i}. {title}"

        if s.get("status") == "in_progress" and s.get("session_id"):
            # Read child session state for richer display
            try:
                from . import session_manager
                child = session_manager.get_session_by_id(s["session_id"])
                if child:
                    child_state = child.get("state", "")
                    label = _CHILD_STATE_LABELS.get(child_state, child_state.replace("_", " "))
                    line += f" \u2014 {label}"
            except Exception:
                pass
        elif s.get("status") == "done" and s.get("pr_urls"):
            line += f" \u2014 {', '.join(s['pr_urls'])}"
        elif s.get("status") == "failed" and s.get("error"):
            line += f" \u2014 {s['error'][:80]}"
        elif s.get("status") == "skipped":
            line += " \u2014 skipped (dependency failed)"

        lines.append(line)

    done = sum(1 for s in stories if s.get("status") == "done")
    failed = sum(1 for s in stories if s.get("status") == "failed")
    total = len(stories)
    lines.append(f"\n{done}/{total} completed")
    if failed:
        lines.append(f"{failed} failed")

    return "\n".join(lines)


def has_failed_stories(sprint: dict) -> bool:
    """Check if any stories failed, skipped, or rejected."""
    return any(
        s.get("status") in ("failed", "skipped", "rejected")
        for s in (sprint.get("stories") or [])
    )


def has_any_completed(sprint: dict) -> bool:
    """Check if at least one story was completed successfully."""
    return any(
        s.get("status") == "done"
        for s in (sprint.get("stories") or [])
    )


def reset_failed_stories(sprint_id: str):
    """Reset failed and skipped stories to 'approved' for retry."""
    sprint = get_sprint(sprint_id)
    if not sprint:
        return
    stories = sprint.get("stories") or []
    for s in stories:
        if s.get("status") in ("failed", "skipped"):
            s["status"] = "approved"
            s["error"] = ""
            s["session_id"] = ""
            s["spec_id"] = ""
    update_sprint(sprint_id, stories=stories, state="sprint_executing", completed_at=None)


def finalize_sprint(sprint_id: str):
    """DEPRECATED — raises LegacyDisabledError. See module docstring."""
    block_legacy_write("v2_sprints", "sprint_orchestrator.finalize_sprint")
    """Aggregate costs and set the sprint's terminal state honestly.

    Outcome-based state:
      * `sprint_completed`       — every story `done`
      * `sprint_partial_success` — at least one `done`, some `failed`/`skipped`
      * `sprint_failed`          — zero stories `done`

    Before 2026-04-18 this function set every sprint to `sprint_completed`
    regardless of outcome — including sprints where 0/6 stories ran and
    0 PRs were opened. That's the "silently complete" lie the user
    flagged. Downstream state-machine code reads this state; lying here
    propagates the lie all the way out to Slack.
    """
    sprint = get_sprint(sprint_id)
    if not sprint:
        return

    stories = sprint.get("stories") or []
    total_cost = 0.0
    all_prs = []
    for s in stories:
        cost = s.get("cost", {})
        total_cost += cost.get("cost_usd", 0)
        all_prs.extend(s.get("pr_urls", []))

    _done = sum(1 for s in stories if s.get("status") == "done")
    _failed = sum(1 for s in stories if s.get("status") == "failed")
    _skipped = sum(1 for s in stories if s.get("status") == "skipped")
    _approved_untouched = sum(
        1 for s in stories
        if s.get("status") == "approved" and not s.get("session_id")
    )

    if _done == len(stories):
        _terminal_state = "sprint_completed"
    elif _done > 0:
        _terminal_state = "sprint_partial_success"
    else:
        _terminal_state = "sprint_failed"

    update_sprint(sprint_id, cost_summary={
        "total_cost_usd": round(total_cost, 4),
        "total_stories": len(stories),
        "completed": _done,
        "failed": _failed,
        "skipped": _skipped,
        "approved_not_executed": _approved_untouched,
        "all_pr_urls": all_prs,
    })

    with _db.get_cursor() as cur:
        cur.execute(
            "UPDATE v2_sprints SET completed_at = NOW(), state = %s WHERE id = %s",
            (_terminal_state, sprint_id),
        )
