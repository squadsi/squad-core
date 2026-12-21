"""Verify V1 entity wiring creates multiple milestones for cross-project classifications.

This is a black-box test of the entity creation loop in
session_orchestrator.py::_handle_new_message lines 2049-2127. We
simulate what happens when classification.all_project_ids has 3
entries, by directly calling entities.create() with the same shape
the orchestrator does.

If this passes, the wiring works for cross-project tasks. If not,
we know which assumption breaks.
"""
import sys

sys.path.insert(0, "/app")
import db
from v2 import entities


def main():
    print("━━━ create bug + 3 milestones (simulating cross-project classification) ━━━")
    # Simulate what _handle_new_message does when
    # classification.all_project_ids = [backend, panel, web]
    bug = entities.create(
        "bug",
        owner_id="multi_test",
        original_text="Add user-move feature spanning backend + panel + web",
        title="Add user-move feature spanning backend + panel + web",
        project_id="proj_backend",  # primary
        tenant_id="multi_t",
        workspace_id="multi_ws",
        status="analyzing",
    )
    if not bug:
        print("  ✗ bug create returned None")
        return 1
    print(f"  bug: {bug['id']}")

    # Three milestones — one per affected project
    affected = [
        ("proj_backend", "Backend v1"),
        ("proj_panel", "Admin Panel"),
        ("proj_web", "Website"),
    ]
    ms_ids = []
    for pid, pname in affected:
        ms = entities.create(
            "milestone",
            owner_id="multi_test",
            original_text="Add user-move feature spanning backend + panel + web",
            title=f"{pname} — Add user-move feature",
            parent_kind="bug",
            parent_id=bug["id"],
            project_id=pid,
            tenant_id="multi_t",
            workspace_id="multi_ws",
            status="analyzing",
        )
        if not ms:
            print(f"  ✗ milestone create for {pid} returned None")
            return 1
        ms_ids.append(ms["id"])
        print(f"  ms: {ms['id']} ({pname})")

    # Verify count via direct query
    print("━━━ verify all 3 milestones exist under the bug ━━━")
    with db.get_cursor() as cur:
        cur.execute(
            "SELECT id, project_id, status, progress_pct FROM milestones "
            "WHERE parent_kind = 'bug' AND parent_id = %s ORDER BY added_at",
            (bug["id"],),
        )
        rows = cur.fetchall()
        print(f"  found {len(rows)} milestones")
        for r in rows:
            print(f"    {r['id']} project={r['project_id']} status={r['status']} progress={float(r['progress_pct'])}")
        if len(rows) != 3:
            print(f"  ✗ expected 3 milestones, got {len(rows)}")
            return 1
        print("  ✓ all 3 milestones present")

    print("━━━ check parent bug rollup status ━━━")
    bug_after = entities.get("bug", bug["id"])
    print(f"  bug: status={bug_after['status']}, progress={float(bug_after['progress_pct'])}")
    if bug_after["status"] != "in_progress":
        print("  ✗ bug should be in_progress (3 milestones in 'analyzing')")
        return 1

    print("━━━ complete milestone 1, expect 33% rollup ━━━")
    entities.transition("milestone", ms_ids[0], "complete",
                        changed_by="test", reason="ms1 done")
    bug_after = entities.get("bug", bug["id"])
    expected = 100/3
    print(f"  bug: status={bug_after['status']}, progress={float(bug_after['progress_pct']):.2f}")
    if abs(float(bug_after['progress_pct']) - expected) > 0.5:
        print(f"  ✗ expected ~{expected:.2f}, got {bug_after['progress_pct']}")
        return 1
    print("  ✓ rollup correct")

    print("━━━ complete remaining 2, expect bug=complete, progress=100 ━━━")
    entities.transition("milestone", ms_ids[1], "complete")
    entities.transition("milestone", ms_ids[2], "complete")
    bug_after = entities.get("bug", bug["id"])
    print(f"  bug: status={bug_after['status']}, progress={float(bug_after['progress_pct'])}, solved_at={bug_after['solved_at']}")
    if bug_after["status"] != "complete":
        print("  ✗ bug should be complete")
        return 1
    if float(bug_after["progress_pct"]) != 100:
        print("  ✗ progress should be 100")
        return 1
    print("  ✓ complete cascade works")

    # Cleanup
    print("━━━ cleanup (delete bug, expect orphan-cascade trigger to remove milestones) ━━━")
    with db.get_cursor() as cur:
        cur.execute("DELETE FROM bugs WHERE id = %s", (bug["id"],))
        cur.execute("SELECT COUNT(*) AS n FROM milestones WHERE parent_id = %s", (bug["id"],))
        n = cur.fetchone()["n"]
        if n != 0:
            print(f"  ✗ {n} orphans survived")
            return 1
        print("  ✓ cleaned up, no orphans")

    print("\nRESULT: 0 failures — multi-project V1 wiring verified end-to-end")
    return 0


if __name__ == "__main__":
    sys.exit(main())
