"""pr_lifecycle — single-PR-per-(spec×project) lifecycle primitives.

Replaces the prior "open PR at last todo" behavior with:
  1. Open DRAFT PR at first commit
  2. Append todo commits with structured trailers
  3. Update PR body on every commit
  4. Flip to READY when last todo accepted
  5. Close + delete branch on spec cancel

Behind feature flag `single_pr_lifecycle` (default off). When off, the
legacy claude_runner._create_pr path runs unchanged.

Hard rules embedded:
  - One branch per (spec_id × repo). Reused across all todos.
  - Commits NEVER lose. Cancel paths commit any uncommitted WIP to a
    `wip/<spec-id>` branch before closing.
  - Trailers are mandatory: every agent commit includes Spec/Todo/etc.
"""
from pr_lifecycle.branch import branch_name_for, sanitize_slug  # noqa: F401
from pr_lifecycle.commits import build_commit_message, format_trailers  # noqa: F401
from pr_lifecycle.pr import (  # noqa: F401
    PRRef,
    close_pr_and_delete_branch,
    is_enabled,
    mark_ready_for_review,
    open_or_update_draft_pr,
    render_pr_body,
)
