"""
learn_hooks.py — Integration hooks for the tenant learning system

Call these hooks at key points in the fix workflow to enable learning.
"""

from typing import Optional

from memory.tenant_learner import get_learner


def on_fix_merged(
    tenant_id: str,
    project_id: str,
    workspace_id: str,
    fix_summary: str,
    file_paths: list[str],
    error_type: Optional[str] = None,
    framework: Optional[str] = None,
):
    """
    Called when a fix is merged successfully.
    Extracts patterns and updates workspace knowledge.
    """
    learner = get_learner(tenant_id)

    # Determine file types
    file_types = set()
    for fp in file_paths:
        if fp.endswith(".py"):
            file_types.add("python")
        elif fp.endswith((".ts", ".tsx")):
            file_types.add("typescript")
        elif fp.endswith((".js", ".jsx")):
            file_types.add("javascript")
        elif fp.endswith(".go"):
            file_types.add("go")
        # Add more as needed

    fix_data = {
        "project_id": project_id,
        "workspace_id": workspace_id,
        "pattern_summary": fix_summary,
        "file_paths": file_paths,
        "file_type": list(file_types)[0] if file_types else "unknown",
        "error_type": error_type,
        "framework": framework,
    }

    learner.learn_from_success(fix_data)

    # Update workspace CLAUDE.md with new learnings
    learner.update_workspace_claude_md(workspace_id)


def on_fix_rejected(
    tenant_id: str,
    project_id: str,
    reason: str,
    file_paths: list[str] = None,
):
    """
    Called when user rejects a fix.
    Learns what NOT to do.
    """
    learner = get_learner(tenant_id)

    fix_data = {
        "project_id": project_id,
        "file_paths": file_paths or [],
    }

    learner.learn_from_rejection(fix_data, reason)


def on_user_edit(
    tenant_id: str,
    original_code: str,
    user_edited_code: str,
    file_path: str,
):
    """
    Called when user manually edits AI-generated code.
    Learns style preferences.
    """
    learner = get_learner(tenant_id)

    context = {
        "file_path": file_path,
    }

    learner.learn_preference_from_edit(original_code, user_edited_code, context)


def on_pr_approved(
    tenant_id: str,
    project_id: str,
    workspace_id: str,
    pr_title: str,
    changed_files: list[str],
    reviewer_comments: Optional[str] = None,
):
    """
    Called when a PR is approved.
    High-confidence learning opportunity.
    """
    learner = get_learner(tenant_id)

    fix_data = {
        "project_id": project_id,
        "workspace_id": workspace_id,
        "pattern_summary": pr_title,
        "file_paths": changed_files,
        "file_type": "mixed",
        "confidence_boost": True,  # PR approval = high confidence
    }

    learner.learn_from_success(fix_data)
    learner.update_workspace_claude_md(workspace_id)


def on_project_misroute(
    tenant_id: str,
    wrong_project_id: str,
    correct_project_id: str,
    task_text: str,
    reason: str,
):
    """
    Called when user feedback indicates a task was routed to the wrong project.
    Records a classification correction so the classifier avoids repeating the mistake.
    """
    try:
        import db as _mr_db
        _mr_db.record_classification_correction(
            tenant_id=tenant_id,
            task_text=task_text[:500],
            wrong_project=wrong_project_id,
            correct_project=correct_project_id,
            reason=reason[:300],
        )
        print(f"[learning] Recorded misroute: {wrong_project_id} → {correct_project_id}", flush=True)
    except Exception as _mr_err:
        print(f"[learning] Misroute recording failed: {_mr_err}", flush=True)


def get_context_for_task(tenant_id: str, context: dict) -> str:
    """
    Get relevant learned context to inject into agent prompt.
    Called before starting a new task.
    """
    learner = get_learner(tenant_id)

    # Get relevant skills
    skills = learner.get_relevant_skills(context)
    prefs = learner.get_preferences()

    # ── Quarantine tenant_learner prompt noise (2026-08-11 line audit) ──────
    # get_relevant_skills returns EVERY matching learning — including
    # `anti-pattern` failure records ("Avoid: Session failed", confidence 0.5)
    # that were rendered verbatim under "Patterns that work," i.e. a generic
    # execution failure injected into every executor prompt AS a pattern to
    # follow. Split by type + a confidence floor, drop generic-failure noise,
    # and surface only real anti-patterns under a correct "Avoid" heading.
    _NOISE = {"", "session failed", "failed", "error", "timeout", "timed out",
              "exception", "traceback", "unknown", "none", "session"}

    def _is_noise(summary: str) -> bool:
        s = (summary or "").strip().lower()
        if s.startswith("avoid:"):
            s = s[len("avoid:"):].strip()
        return s in _NOISE

    patterns = [s for s in skills
                if getattr(s, "type", "pattern") in ("pattern", "convention")
                and getattr(s, "confidence", 0.0) >= 0.5
                and not _is_noise(getattr(s, "summary", ""))]
    avoids = [s for s in skills
              if getattr(s, "type", "") == "anti-pattern"
              and getattr(s, "confidence", 0.0) >= 0.6
              and not _is_noise(getattr(s, "summary", ""))]

    if not patterns and not avoids and not prefs:
        return ""

    context_block = "\n## Learned Context (from previous fixes)\n\n"

    if patterns:
        context_block += "### Patterns that work in this codebase:\n"
        for skill in patterns[:5]:  # Top 5 most relevant
            context_block += f"- {skill.summary}\n"

    if avoids:
        context_block += "\n### Known pitfalls to avoid:\n"
        for skill in avoids[:5]:
            context_block += f"- {skill.summary}\n"

    if prefs:
        context_block += "\n### User preferences:\n"
        for key, pref in list(prefs.items())[:5]:
            context_block += f"- {key}: {pref['value']}\n"

    return context_block


def get_tenant_learning_stats(tenant_id: str) -> dict:
    """Get learning statistics for dashboard."""
    learner = get_learner(tenant_id)
    return learner.get_learning_stats()
