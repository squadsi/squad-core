"""test_fire_and_forget_guard.py — the silent-failure background-work review lens."""
from __future__ import annotations

from v2.fire_and_forget_guard import customer_block, scan

# The exact shape of v1 PR #239: fire-and-forget Task.Run whose failure only logs.
_PR239_DIFF = {
    "MAS.APII/Controllers/CuzFilesUploadingController.cs": (
        "@@\n"
        "+            _ = Task.Run(async () =>\n"
        "+            {\n"
        "+                try { await cuzService.CreateFromUploadAsync(...); }\n"
        "+                catch (Exception ex) {\n"
        "+                    capturedLogger.LogError(ex, \"CUZ processing failed\");\n"
        "+                }\n"
        "+            });\n"
    )
}


def test_flags_fire_and_forget_with_log_only_failure():
    f = scan(_PR239_DIFF)
    assert len(f) == 1
    assert "only logged" in f[0].reason
    assert "Task.Run" in f[0].line


def test_clean_when_failure_is_user_visible():
    diff = {"x.cs": (
        "@@\n"
        "+            _ = Task.Run(async () => {\n"
        "+                try { await Do(); job.Status = JobStatus.Completed; }\n"
        "+                catch { job.Status = JobStatus.Failed; await db.SaveChangesAsync(); }\n"
        "+            });\n"
    )}
    assert scan(diff) == []  # writes a status + persists → failure is visible


def test_no_flag_without_background_work():
    diff = {"x.cs": "@@\n+            await cuzService.CreateFromUploadAsync(...);\n"}
    assert scan(diff) == []


def test_flags_when_no_failure_handling_at_all():
    diff = {"x.ts": "@@\n+  fireAndForget(processUpload(file));\n"}
    f = scan(diff)
    assert len(f) == 1 and "no failure handling" in f[0].reason


def test_only_scans_added_lines():
    diff = {"x.cs": "@@\n-  _ = Task.Run(() => Old());\n+  await New();\n"}
    assert scan(diff) == []  # the Task.Run was REMOVED, not added


def test_never_raises_on_garbage():
    assert scan(None) == []
    assert scan({"a": None, "b": 3}) == []


def test_customer_block_renders_and_empty():
    assert "failure visibility" in customer_block(scan(_PR239_DIFF))
    assert customer_block([]) == ""
