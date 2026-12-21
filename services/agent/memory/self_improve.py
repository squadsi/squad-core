"""
self_improve.py — Squad Self-Improvement System

Squad uses its own learning system to improve:
1. Its core codebase
2. Its CLAUDE.md prompts
3. Its agent skills
4. Its fix success rate

This creates a self-improving loop while building Squad.
"""

from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from memory.tenant_learner import TenantLearner

# SquadCode's own tenant - special system tenant
SQUADCODE_TENANT_ID = "__squadcode_core__"
SQUADCODE_PROJECT_ID = "squadcode"

# Path to SquadCode's own codebase
SQUADCODE_ROOT = Path(__file__).parent.parent.parent.parent  # services/agent -> Squadcode root


class SquadCodeSelfLearner(TenantLearner):
    """
    Special learner for Squad itself.
    Aggregates learnings and improves the core system.
    """

    def __init__(self):
        super().__init__(SQUADCODE_TENANT_ID)
        self.core_claude_md = SQUADCODE_ROOT / "CLAUDE.md"
        self.agent_claude_md = SQUADCODE_ROOT / "services" / "agent" / "CLAUDE.md"

    # ── Aggregate Cross-Tenant Learnings ─────────────────────────────────

    def aggregate_global_patterns(self, all_tenant_learners: list[TenantLearner]) -> list[dict]:
        """
        Aggregate patterns that work across multiple tenants.
        These become universal best practices.
        """
        pattern_counts = {}

        for learner in all_tenant_learners:
            for skill in learner.get_skills():
                if skill.type == "pattern" and skill.confidence >= 0.6:
                    key = skill.summary.lower().strip()
                    if key not in pattern_counts:
                        pattern_counts[key] = {
                            "summary": skill.summary,
                            "tenant_count": 0,
                            "total_occurrences": 0,
                            "avg_confidence": 0,
                        }
                    pattern_counts[key]["tenant_count"] += 1
                    pattern_counts[key]["total_occurrences"] += skill.occurrences
                    pattern_counts[key]["avg_confidence"] += skill.confidence

        # Calculate averages and filter to multi-tenant patterns
        global_patterns = []
        for key, data in pattern_counts.items():
            if data["tenant_count"] >= 2:  # Pattern works for multiple tenants
                data["avg_confidence"] /= data["tenant_count"]
                global_patterns.append(data)

        return sorted(global_patterns, key=lambda x: x["tenant_count"], reverse=True)

    # ── Self-Improvement Actions ─────────────────────────────────────────

    def improve_core_claude_md(self, new_learnings: list[str]):
        """
        Update Squad's own CLAUDE.md with learnings.
        """
        if not self.core_claude_md.exists():
            return

        content = self.core_claude_md.read_text()

        # Find or create learnings section
        learnings_header = "\n## Auto-Learned Patterns\n"
        if learnings_header not in content:
            content += f"\n{learnings_header}\n"
            content += "> These patterns were learned from successful fixes across all projects.\n\n"

        # Add new learnings
        for learning in new_learnings:
            if learning not in content:
                content += f"- {learning}\n"

        self.core_claude_md.write_text(content)

    def improve_agent_prompts(self, pattern_type: str, improvement: str):
        """
        Improve agent prompts based on what works.
        """
        prompts_file = SQUADCODE_ROOT / "services" / "agent" / "prompts" / "learned_context.md"
        prompts_file.parent.mkdir(parents=True, exist_ok=True)

        if prompts_file.exists():
            content = prompts_file.read_text()
        else:
            content = "# Learned Context Injections\n\n"
            content += "> Auto-generated from successful patterns. Injected into agent prompts.\n\n"

        # Add improvement
        section = f"## {pattern_type}\n"
        if section not in content:
            content += f"\n{section}\n"

        if improvement not in content:
            content += f"- {improvement}\n"

        prompts_file.write_text(content)

    def record_own_fix(self, fix_data: dict):
        """
        Record a fix made to Squad itself.
        """
        fix_data["project_id"] = SQUADCODE_PROJECT_ID
        fix_data["is_self_improvement"] = True
        self.learn_from_success(fix_data)

    # ── Improvement Suggestions ──────────────────────────────────────────

    def suggest_improvements(self) -> list[dict]:
        """
        Analyze patterns and suggest improvements to Squad.
        """
        suggestions = []
        skills = self.get_skills()
        history = self.get_fix_history()

        # Find repeated issues
        issue_types = {}
        for fix in history:
            error_type = fix.get("error_type", "unknown")
            issue_types[error_type] = issue_types.get(error_type, 0) + 1

        for error_type, count in issue_types.items():
            if count >= 3:
                suggestions.append({
                    "type": "recurring_issue",
                    "summary": f"'{error_type}' occurred {count} times - consider adding prevention",
                    "priority": "high" if count >= 5 else "medium",
                })

        # Find anti-patterns that keep happening
        anti_patterns = [s for s in skills if s.type == "anti-pattern" and s.occurrences >= 2]
        for ap in anti_patterns:
            suggestions.append({
                "type": "anti_pattern",
                "summary": f"Anti-pattern recurring: {ap.summary}",
                "priority": "high",
            })

        return suggestions

    # ── Generate Self-Improvement Report ─────────────────────────────────

    def generate_improvement_report(self) -> str:
        """
        Generate a report of what Squad learned about itself.
        """
        stats = self.get_learning_stats()
        suggestions = self.suggest_improvements()
        skills = self.get_skills()

        report = f"""# Squad Self-Improvement Report
Generated: {datetime.now(timezone.utc).isoformat()}

## Learning Statistics
- Total patterns learned: {stats['total_skills_learned']}
- High-confidence patterns: {stats['high_confidence_skills']}
- Fixes recorded: {stats['total_fixes_recorded']}
- Success rate: {stats['success_rate']:.1%}

## Top Patterns
"""
        for skill in sorted(skills, key=lambda s: s.confidence, reverse=True)[:10]:
            report += f"- [{skill.confidence:.0%}] {skill.summary}\n"

        report += "\n## Improvement Suggestions\n"
        for sug in suggestions:
            report += f"- [{sug['priority'].upper()}] {sug['summary']}\n"

        return report


# ── Singleton Instance ───────────────────────────────────────────────────

_self_learner: Optional[SquadCodeSelfLearner] = None


def get_self_learner() -> SquadCodeSelfLearner:
    """Get the Squad self-improvement learner."""
    global _self_learner
    if _self_learner is None:
        _self_learner = SquadCodeSelfLearner()
    return _self_learner


# ── Integration Hooks ────────────────────────────────────────────────────

def on_squadcode_fix(fix_summary: str, file_paths: list[str], error_type: str = None):
    """
    Called when a fix is made to Squad itself.
    """
    learner = get_self_learner()
    learner.record_own_fix({
        "pattern_summary": fix_summary,
        "file_paths": file_paths,
        "error_type": error_type,
        "framework": "fastapi",  # SquadCode uses FastAPI
    })


def improve_from_all_tenants(tenant_learners: list[TenantLearner]):
    """
    Aggregate learnings from all tenants to improve core Squad.
    Called periodically (e.g., daily).
    """
    learner = get_self_learner()
    global_patterns = learner.aggregate_global_patterns(tenant_learners)

    # Add top patterns to SquadCode's own knowledge
    top_patterns = [p["summary"] for p in global_patterns[:20]]
    learner.improve_core_claude_md(top_patterns)

    return {
        "patterns_aggregated": len(global_patterns),
        "patterns_added": len(top_patterns),
    }


def get_self_improvement_report() -> str:
    """Get the self-improvement report."""
    return get_self_learner().generate_improvement_report()
