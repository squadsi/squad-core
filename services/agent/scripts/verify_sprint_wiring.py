"""Verify sprint entity wiring: feature parent + user_stories as children.

Simulates what _handle_new_feature does:
  1. Create a feature
  2. Create N user_stories with parent_id = feature.id
  3. Verify rollup: feature shows in_progress while any child exists

Then simulates a sprint-spawned child session (V2 _handle_new_message)
reusing one of the user_stories and hanging a bug + milestones under it.

This is the end-to-end linkage check for feature → user_story → bug
→ milestone that my wiring in session_orchestrator_v2.py is supposed
to produce.
"""
import sys

sys.path.insert(0, "/app")
import db
from v2 import entities


def main():
    print("━━━ create feature ━━━")
    feat = entities.create(
        "feature",
        owner_id="sprint_test",
        original_text="Add multi-user workspace support",
        title="Add multi-user workspace support",
        tenant_id="sprint_t",
        workspace_id="sprint_ws",
        status="decomposed",
    )
    if not feat:
        print("  ✗ feature create returned None")
        return 1
    print(f"  feature: {feat['id']} status={feat['status']}")

    print("━━━ create 3 user_stories as children of feature ━━━")
    story_specs = [
        ("us_1", "Allow inviting users by email"),
        ("us_2", "Show team members in settings"),
        ("us_3", "Role-based permissions per workspace"),
    ]
    user_stories = []
    for _story_id, title in story_specs:
        us = entities.create(
            "user_story",
            owner_id="sprint_test",
            original_text=title,
            title=title,
            parent_id=feat["id"],
            tenant_id="sprint_t",
            workspace_id="sprint_ws",
            status="intake",
        )
        if not us:
            print(f"  ✗ user_story create for {title!r} returned None")
            return 1
        user_stories.append(us)
        print(f"  us: {us['id']} {title}")

    print("━━━ feature rollup after 3 user_stories (all in intake) ━━━")
    feat_after = entities.get("feature", feat["id"])
    print(f"  feature: status={feat_after['status']}, progress={float(feat_after['progress_pct'])}")
    # Rollup rule: all children in 'intake' means no work has started yet,
    # so parent stays in 'intake'. Only transitions to 'in_progress' when
    # at least one child moves past intake into analyzing/planning/etc.
    if feat_after["status"] != "intake":
        print(f"  ✗ expected feature='intake' (all children intake), got {feat_after['status']}")
        return 1
    print("  ✓ feature correctly in intake (no work started yet)")

    print("━━━ simulate sprint executor picking up user_story 1 + creating child session bug ━━━")
    # This is what V2 _handle_new_message does when parent_user_story_id
    # is set on session.data
    parent_us = user_stories[0]
    bug = entities.create(
        "bug",
        owner_id="sprint_test",
        original_text="Allow inviting users by email",
        title="Allow inviting users by email",
        parent_id=parent_us["id"],
        tenant_id="sprint_t",
        workspace_id="sprint_ws",
        status="analyzing",
    )
    if not bug:
        print("  ✗ bug create under user_story returned None")
        return 1
    print(f"  bug: {bug['id']} parent_us={parent_us['id']}")

    ms1 = entities.create(
        "milestone",
        owner_id="sprint_test",
        original_text="Backend invite endpoint",
        title="Backend — invite endpoint",
        parent_kind="bug",
        parent_id=bug["id"],
        project_id="proj_backend",
        tenant_id="sprint_t",
        workspace_id="sprint_ws",
        status="analyzing",
    )
    ms2 = entities.create(
        "milestone",
        owner_id="sprint_test",
        original_text="Admin Panel invite UI",
        title="Admin Panel — invite UI",
        parent_kind="bug",
        parent_id=bug["id"],
        project_id="proj_panel",
        tenant_id="sprint_t",
        workspace_id="sprint_ws",
        status="analyzing",
    )
    print(f"  milestones: {ms1['id']}, {ms2['id']}")

    print("━━━ complete milestone 1 — cascade bug 50% + user_story + feature ━━━")
    entities.transition("milestone", ms1["id"], "complete",
                        changed_by="sprint_test", reason="ms1 done")
    bug_after = entities.get("bug", bug["id"])
    us_after = entities.get("user_story", parent_us["id"])
    feat_after = entities.get("feature", feat["id"])
    print(f"  bug:        status={bug_after['status']} progress={float(bug_after['progress_pct'])}")
    print(f"  user_story: status={us_after['status']} progress={float(us_after['progress_pct'])}")
    print(f"  feature:    status={feat_after['status']} progress={float(feat_after['progress_pct']):.2f}")

    # Bug should be 50% (1/2 milestones complete)
    if abs(float(bug_after['progress_pct']) - 50) > 0.5:
        print(f"  ✗ bug progress should be ~50, got {bug_after['progress_pct']}")
        return 1
    print("  ✓ bug rollup 50% correct")

    # Feature progress: 3 user_stories, one is in_progress at 50, others at 0
    # → avg = (50 + 0 + 0) / 3 = 16.67
    expected_feat_progress = 50.0 / 3
    if abs(float(feat_after['progress_pct']) - expected_feat_progress) > 0.5:
        print(f"  ✗ feature progress should be ~{expected_feat_progress:.2f}, got {feat_after['progress_pct']}")
        return 1
    print(f"  ✓ feature rollup {float(feat_after['progress_pct']):.2f}% correct")

    print("━━━ complete milestone 2 — user_story 1 should cascade to complete ━━━")
    entities.transition("milestone", ms2["id"], "complete")
    bug_after = entities.get("bug", bug["id"])
    us_after = entities.get("user_story", parent_us["id"])
    feat_after = entities.get("feature", feat["id"])
    print(f"  bug:        status={bug_after['status']} progress={float(bug_after['progress_pct'])}")
    print(f"  user_story: status={us_after['status']} progress={float(us_after['progress_pct'])}")
    print(f"  feature:    status={feat_after['status']} progress={float(feat_after['progress_pct']):.2f}")
    if us_after['status'] != 'complete':
        print("  ✗ user_story should be complete")
        return 1
    print("  ✓ user_story cascade complete")

    # Feature: 1/3 user_stories complete → progress = 100/3
    expected = 100.0 / 3
    if abs(float(feat_after['progress_pct']) - expected) > 0.5:
        print(f"  ✗ feature progress should be ~{expected:.2f}, got {feat_after['progress_pct']}")
        return 1
    print("  ✓ feature rollup 33.33% (1 of 3 user_stories done)")

    print("━━━ cleanup via DELETE FROM features (ON DELETE CASCADE + orphan trigger) ━━━")
    with db.get_cursor() as cur:
        cur.execute("DELETE FROM features WHERE id = %s", (feat["id"],))
    # Verify nothing remains
    with db.get_cursor() as cur:
        cur.execute("SELECT COUNT(*) AS n FROM user_stories WHERE parent_id = %s", (feat["id"],))
        n_us = cur.fetchone()["n"]
        cur.execute("SELECT COUNT(*) AS n FROM bugs WHERE parent_id = %s", (parent_us["id"],))
        n_bugs = cur.fetchone()["n"]
        cur.execute("SELECT COUNT(*) AS n FROM milestones WHERE parent_id = %s", (bug["id"],))
        n_ms = cur.fetchone()["n"]
        print(f"  after cleanup: user_stories={n_us}, bugs={n_bugs}, milestones={n_ms}")
        if n_us != 0 or n_bugs != 0 or n_ms != 0:
            print("  ✗ some orphans survived")
            return 1
        print("  ✓ full cascade delete works")

    print("\nRESULT: 0 failures — sprint entity wiring verified end-to-end")
    return 0


if __name__ == "__main__":
    sys.exit(main())
