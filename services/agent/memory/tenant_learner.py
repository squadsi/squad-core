"""
tenant_learner.py — Tenant-scoped learning system for Squad SaaS

Each tenant's agent learns independently:
- Fix patterns that work for their codebase
- User preferences and coding style
- Domain-specific knowledge
- Cross-project patterns within their workspace
"""

import os
from dataclasses import asdict, dataclass, fields
from datetime import datetime, timezone
from pathlib import Path

from psycopg2.extras import Json

import db

SQUADCODE_BASE = Path(os.getenv("SQUADCODE_BASE", Path.home() / ".squadcode"))


@dataclass
class Learning:
    """A single learning extracted from an outcome."""
    id: str
    type: str  # "pattern", "preference", "convention", "anti-pattern"
    summary: str
    context: dict  # project_id, file_type, error_type, etc.
    confidence: float  # 0.0 - 1.0, increases with repetition
    occurrences: int
    created_at: str
    last_seen: str


class TenantLearner:
    """
    Manages learning for a single tenant.
    All data is isolated to their tenant directory.
    """

    def __init__(self, tenant_id: str):
        self.tenant_id = tenant_id
        self.base_path = SQUADCODE_BASE / "tenants" / tenant_id
        self._ensure_dirs()

    def _ensure_dirs(self):
        """Create tenant workspace/analytics directories if they don't exist."""
        (self.base_path / "workspaces").mkdir(parents=True, exist_ok=True)
        (self.base_path / "analytics").mkdir(exist_ok=True)

    def _load_json(self, filename: str) -> dict:
        with db.get_cursor() as cur:
            cur.execute(
                "SELECT data FROM tenant_skills WHERE tenant_id=%s AND filename=%s",
                (self.tenant_id, filename)
            )
            row = cur.fetchone()
            return dict(row["data"]) if row else {}

    def _save_json(self, filename: str, data: dict):
        with db.get_cursor() as cur:
            cur.execute("""
                INSERT INTO tenant_skills (tenant_id, filename, data, updated_at)
                VALUES (%s, %s, %s, NOW())
                ON CONFLICT (tenant_id, filename) DO UPDATE SET
                    data = EXCLUDED.data,
                    updated_at = NOW()
            """, (self.tenant_id, filename, Json(data)))

    # ── Skills (Learned Patterns) ────────────────────────────────────────

    def get_skills(self) -> list[Learning]:
        """Get all learned skills/patterns for this tenant."""
        data = self._load_json("skills.json")
        # add_skill's Bayesian update persists extra keys (successes/failures)
        # that aren't Learning fields — Learning(**s) raised TypeError on every
        # read once any skill repeated (prod 2026-10-20 tenant_learned_context_failed).
        _known = {f.name for f in fields(Learning)}
        return [Learning(**{k: v for k, v in s.items() if k in _known})
                for s in data.get("skills", []) if isinstance(s, dict)]

    def add_skill(self, skill: Learning):
        """Add or update a skill pattern."""
        data = self._load_json("skills.json")
        skills = data.get("skills", [])

        # Check if similar skill exists (Bayesian confidence update)
        for i, existing in enumerate(skills):
            if existing["summary"] == skill.summary:
                existing["occurrences"] += 1
                _s = existing.get("successes", existing["occurrences"])
                _f = existing.get("failures", 0)
                if skill.type == "anti-pattern":
                    _f += 1
                else:
                    _s += 1
                existing["successes"] = _s
                existing["failures"] = _f
                # Bayesian confidence with time decay
                existing["confidence"] = min(0.95, _s / (_s + _f + 1))
                # Apply weekly 3% decay based on last_seen
                _last = existing.get("last_seen", "")
                if _last:
                    try:
                        from datetime import datetime as _dt
                        from datetime import timezone as _tz
                        _days = (_dt.now(_tz.utc) - _dt.fromisoformat(_last)).days
                        existing["confidence"] *= 0.97 ** (_days / 7)
                    except Exception:
                        pass
                existing["last_seen"] = datetime.now(timezone.utc).isoformat()
                skills[i] = existing
                self._save_json("skills.json", {"skills": skills})
                return

        # New skill
        skills.append(asdict(skill))
        self._save_json("skills.json", {"skills": skills})

    def get_relevant_skills(self, context: dict) -> list[Learning]:
        """Get skills relevant to current context (file type, error type, etc.)."""
        all_skills = self.get_skills()
        relevant = []

        for skill in all_skills:
            # Match by file type, project, error type, etc.
            ctx = skill.context
            if (ctx.get("file_type") == context.get("file_type") or
                ctx.get("error_type") == context.get("error_type") or
                ctx.get("framework") == context.get("framework")):
                relevant.append(skill)

        # Sort by confidence
        return sorted(relevant, key=lambda s: s.confidence, reverse=True)

    # ── Preferences (User Style) ─────────────────────────────────────────

    def get_preferences(self) -> dict:
        """Get tenant's coding preferences."""
        return self._load_json("preferences.json")

    def set_preference(self, key: str, value: str, reason: str = ""):
        """Record a user preference."""
        prefs = self.get_preferences()
        prefs[key] = {
            "value": value,
            "reason": reason,
            "learned_at": datetime.now(timezone.utc).isoformat()
        }
        self._save_json("preferences.json", prefs)

    # ── Fix History (For Learning) ───────────────────────────────────────

    def record_fix(self, fix_data: dict):
        """Record a fix outcome for learning."""
        history = self._load_json("fix_history.json")
        fixes = history.get("fixes", [])

        fix_data["recorded_at"] = datetime.now(timezone.utc).isoformat()
        fixes.append(fix_data)

        # Keep last 1000 fixes per tenant
        if len(fixes) > 1000:
            fixes = fixes[-1000:]

        self._save_json("fix_history.json", {"fixes": fixes})

    def get_fix_history(self, limit: int = 100) -> list[dict]:
        """Get recent fix history."""
        history = self._load_json("fix_history.json")
        fixes = history.get("fixes", [])
        return fixes[-limit:]

    # ── Learning from Outcomes ───────────────────────────────────────────

    def learn_from_success(self, fix_data: dict):
        """Extract learnings from a successful fix."""
        # Record the fix
        fix_data["outcome"] = "success"
        self.record_fix(fix_data)

        # Extract pattern
        skill = Learning(
            id=f"skill_{datetime.now().strftime('%Y%m%d%H%M%S')}",
            type="pattern",
            summary=fix_data.get("pattern_summary", f"Fix for {fix_data.get('error_type', 'issue')}"),
            context={
                "project_id": fix_data.get("project_id"),
                "file_type": fix_data.get("file_type"),
                "error_type": fix_data.get("error_type"),
                "framework": fix_data.get("framework"),
            },
            confidence=0.3,  # Start low, increases with repetition
            occurrences=1,
            created_at=datetime.now(timezone.utc).isoformat(),
            last_seen=datetime.now(timezone.utc).isoformat()
        )
        self.add_skill(skill)

    def learn_from_rejection(self, fix_data: dict, reason: str):
        """Learn from a rejected fix - what NOT to do."""
        fix_data["outcome"] = "rejected"
        fix_data["rejection_reason"] = reason
        self.record_fix(fix_data)

        # Record as anti-pattern
        skill = Learning(
            id=f"anti_{datetime.now().strftime('%Y%m%d%H%M%S')}",
            type="anti-pattern",
            summary=f"Avoid: {reason}",
            context={
                "project_id": fix_data.get("project_id"),
                "file_type": fix_data.get("file_type"),
            },
            confidence=0.5,  # Higher confidence for explicit rejections
            occurrences=1,
            created_at=datetime.now(timezone.utc).isoformat(),
            last_seen=datetime.now(timezone.utc).isoformat()
        )
        self.add_skill(skill)

    def learn_preference_from_edit(self, original: str, user_edit: str, context: dict):
        """Learn from user's manual edits to AI output."""
        # Detect style differences
        prefs = self.get_preferences()

        # Example detections (expandable)
        if "snake_case" in user_edit and "camelCase" in original:
            self.set_preference("naming_style", "snake_case", "User edited camelCase to snake_case")

        if user_edit.count("\n") > original.count("\n") * 1.5:
            self.set_preference("code_verbosity", "verbose", "User expanded compact code")

    # ── Workspace CLAUDE.md Auto-Update ──────────────────────────────────

    def get_workspace_path(self, workspace_id: str) -> Path:
        return self.base_path / "workspaces" / workspace_id

    def update_workspace_claude_md(self, workspace_id: str):
        """Auto-update workspace CLAUDE.md with learned patterns."""
        ws_path = self.get_workspace_path(workspace_id)
        ws_path.mkdir(parents=True, exist_ok=True)

        claude_md = ws_path / "CLAUDE.md"
        skills_md = ws_path / "SKILLS.md"

        # Get high-confidence skills
        all_skills = self.get_skills()
        confident_skills = [s for s in all_skills if s.confidence >= 0.5]

        # Only write SKILLS.md if there are actual learned patterns
        # Don't overwrite codebase-generated SKILLS.md with empty template
        if confident_skills:
            skills_content = f"""# Learned Patterns — {workspace_id}

> Auto-generated from successful fixes. Confidence based on repetition.

## Patterns That Work

"""
            for skill in confident_skills:
                if skill.type == "pattern":
                    skills_content += f"- **{skill.summary}** (confidence: {skill.confidence:.0%}, seen {skill.occurrences}x)\n"

            skills_content += "\n## Anti-Patterns (Avoid)\n\n"
            for skill in confident_skills:
                if skill.type == "anti-pattern":
                    skills_content += f"- {skill.summary}\n"

            try:
                skills_md.write_text(skills_content)
            except Exception:
                pass
            from workspace.store import write_file as store_write
            store_write(self.tenant_id, "workspace", workspace_id, "SKILLS.md", skills_content)

        # Append to CLAUDE.md if exists
        if claude_md.exists():
            content = claude_md.read_text()
            if "## Learned Patterns" not in content:
                content += "\n\n## Learned Patterns\n\nSee `SKILLS.md` for patterns learned from successful fixes.\n"
                claude_md.write_text(content)
                from workspace.store import write_file as store_write
                store_write(self.tenant_id, "workspace", workspace_id, "CLAUDE.md", content)

    # ── Analytics ────────────────────────────────────────────────────────

    def get_learning_stats(self) -> dict:
        """Get learning statistics for this tenant."""
        skills = self.get_skills()
        history = self.get_fix_history(limit=1000)

        success_count = sum(1 for f in history if f.get("outcome") == "success")
        total_count = len(history)

        return {
            "tenant_id": self.tenant_id,
            "total_skills_learned": len(skills),
            "high_confidence_skills": sum(1 for s in skills if s.confidence >= 0.7),
            "total_fixes_recorded": total_count,
            "success_rate": success_count / total_count if total_count > 0 else 0,
            "preferences_learned": len(self.get_preferences()),
        }


# ── Factory ──────────────────────────────────────────────────────────────

_learners: dict[str, TenantLearner] = {}


def get_learner(tenant_id: str) -> TenantLearner:
    """Get or create a learner for a tenant."""
    if tenant_id not in _learners:
        _learners[tenant_id] = TenantLearner(tenant_id)
    return _learners[tenant_id]
