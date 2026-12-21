"""v2/ci_readback.py — record GitHub CI outcome onto the shipped milestone (P0.2).

GitHub CI on the opened PR is a free, independent, high-coverage ground truth —
the codebase's own directive is "GitHub CI is the test authority". QUALITY_PLAN
reads that result back onto the milestone whose PR it ran on, so the routing
success signal (F1) and the redgreen calibration have an objective label to
learn from — instead of trusting the model's self-report.

Stamped into `milestones.data` (ci_conclusion / ci_url / ci_at). Read-mostly,
never raises, never blocks — a telemetry readback must not affect the pipeline.
"""
from __future__ import annotations

# Only the test-authority workflow is a quality signal; Deploy/lint/others aren't.
_TEST_WORKFLOWS = {"ci", "unit tests", "integration tests"}
_TERMINAL_CONCLUSIONS = {"success", "failure", "timed_out", "cancelled"}


def record_ci_result(branch: str, workflow_name: str, conclusion: str, url: str = "") -> int:
    """Stamp the CI conclusion onto milestone(s) whose PR branch == `branch`.
    Returns the number of rows stamped. Never raises; no-op for non-CI
    workflows or unknown conclusions (or external branches → 0 matches)."""
    if not branch:
        return 0
    if (workflow_name or "").strip().lower() not in _TEST_WORKFLOWS:
        return 0
    if (conclusion or "").strip().lower() not in _TERMINAL_CONCLUSIONS:
        return 0
    try:
        import json
        from datetime import datetime, timezone

        import db as _db

        payload = json.dumps({
            "ci_conclusion": conclusion.strip().lower(),
            "ci_workflow": (workflow_name or "").strip(),
            "ci_url": url or "",
            "ci_at": datetime.now(timezone.utc).isoformat(),
        })
        with _db.get_cursor() as cur:
            cur.execute(
                """
                UPDATE milestones
                   SET data = COALESCE(data, '{}'::jsonb) || %s::jsonb,
                       updated_at = NOW()
                 WHERE pr_branch = %s
                """,
                (payload, branch),
            )
            return cur.rowcount or 0
    except Exception:
        return 0
