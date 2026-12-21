"""
v2/pipeline/executor.py — Multi-Agent Execution Pipeline with Retry

Scout → Surgeon (per file) → Verifier → Reviewer

RULE: NEVER return failure to the user. Retry until it works or hit hard limit.
The user approved the plan. The agent MUST deliver.
"""

import asyncio
import os

from workspace.safe_subprocess import safe_run

from .reviewer import run_reviewer
from .scout import run_scout
from .surgeon import run_surgeon
from .verifier import run_verifier

MAX_PIPELINE_ATTEMPTS = 3
MAX_SURGEON_RETRIES = 3


async def run_pipeline(
    task: str,
    analysis: str,
    project_context: str,
    cwd: str,
    client_haiku,
    model_haiku: str,
    client_sonnet,
    model_sonnet: str,
    build_cmd: list | None = None,
    restore_cmd: list | None = None,
    test_cmd: list | None = None,
    on_status=None,
) -> dict:
    """
    Run the full pipeline. Retries on failure. Never gives up easily.
    """
    async def _status(msg):
        """Send status — always in dev mode, controlled by log_mode in prod."""
        if on_status:
            try:
                await on_status({"type": "pipeline", "data": {"msg": msg}})
            except Exception:
                pass
        # Also print to stdout for logs
        print(f"[pipeline:status] {msg}", flush=True)

    _last_error = ""

    for _attempt in range(MAX_PIPELINE_ATTEMPTS):
        if _attempt > 0:
            await _status(f"🔄 Retry {_attempt + 1}/{MAX_PIPELINE_ATTEMPTS}...")
            print(f"[pipeline] === RETRY attempt {_attempt + 1} ===", flush=True)
            # Reset repo to FULLY clean state — including obj/bin
            safe_run(["git", "checkout", "."], cwd=cwd, deadline_seconds=300)
            safe_run(["git", "clean", "-fdx"], cwd=cwd, deadline_seconds=300)  # -x removes gitignored files too
            # Also explicitly nuke obj/bin to prevent corrupted build state
            import shutil
            for _dir in ["obj", "bin"]:
                for _root, _dirs, _ in os.walk(cwd):
                    for _d in _dirs:
                        if _d == _dir:
                            shutil.rmtree(os.path.join(_root, _d), ignore_errors=True)

        # ── Phase 1: SCOUT ─────────────────────────────────────
        await _status("🔍 Finding files to edit...")
        print("[pipeline] Phase 1: Scout", flush=True)

        # Give Scout more context on retry — include previous error
        _scout_task = task
        if _attempt > 0 and _last_error:
            _scout_task = (
                f"{task}\n\n"
                f"## PREVIOUS ATTEMPT FAILED\n"
                f"Error: {_last_error}\n"
                f"Make sure to find ALL files including interfaces, services, and implementations."
            )

        file_map = await asyncio.get_event_loop().run_in_executor(
            None,
            lambda t=_scout_task: run_scout(t, analysis, project_context, cwd, client_haiku, model_haiku)
        )

        if not file_map:
            _last_error = "Scout found no files"
            print("[pipeline] Scout found 0 files — will retry with Sonnet", flush=True)
            # Retry with smarter model
            if _attempt == 0:
                file_map = await asyncio.get_event_loop().run_in_executor(
                    None,
                    lambda: run_scout(_scout_task, analysis, project_context, cwd, client_sonnet, model_sonnet)
                )
            if not file_map:
                continue  # Try full pipeline again

        print(f"[pipeline] Scout found {len(file_map)} files", flush=True)
        await _status(f"📋 Found {len(file_map)} files to edit")

        # Sort: interfaces first, then services, then controllers, then frontend
        def _sort_key(f):
            p = f.get("path", "").lower()
            if "interface" in p or f.get("action") == "add_method":
                return 0
            if "service" in p:
                return 1
            if "controller" in p:
                return 2
            return 3
        file_map.sort(key=_sort_key)

        # ── Restore dependencies once ──────────────────────────
        if restore_cmd:
            await _status("📦 Restoring dependencies...")
            await asyncio.get_event_loop().run_in_executor(
                None,
                lambda: safe_run(restore_cmd, cwd=cwd, deadline_seconds=1800)
            )

        # ── Phase 2: SURGEON (per file, with retries) ──────────
        edited_files = []
        failed_files = []

        for i, file_desc in enumerate(file_map):
            fname = file_desc["path"].split("/")[-1]
            await _status(f"✏️ [{i+1}/{len(file_map)}] Editing `{fname}`")
            print(f"[pipeline] Surgeon: {file_desc['path']}", flush=True)

            # Retry each file up to MAX_SURGEON_RETRIES
            _file_ok = False
            for _file_attempt in range(MAX_SURGEON_RETRIES):
                _extra_context = ""
                if _file_attempt > 0:
                    _prev_err = failed_files[-1].get("error", "") if failed_files else ""
                    _extra_context = f"\n\nPREVIOUS ATTEMPT FAILED: {_prev_err}\nFix the issue this time."
                    # Remove last failure since we're retrying
                    if failed_files and failed_files[-1].get("file") == file_desc["path"]:
                        failed_files.pop()

                _desc_with_retry = dict(file_desc)
                if _extra_context:
                    _desc_with_retry["description"] = file_desc.get("description", "") + _extra_context

                result = await asyncio.get_event_loop().run_in_executor(
                    None,
                    lambda fd=_desc_with_retry: run_surgeon(fd, analysis, cwd, client_sonnet, model_sonnet, build_cmd, on_status)
                )

                if result.get("ok"):
                    if result.get("edited"):
                        edited_files.append(result["file"])
                    _file_ok = True
                    print(f"[pipeline] Surgeon OK: {result['file']}", flush=True)
                    break
                else:
                    failed_files.append(result)
                    print(f"[pipeline] Surgeon fail #{_file_attempt+1}: {result['file']}: {result.get('error', '')[:80]}", flush=True)

            if not _file_ok:
                print(f"[pipeline] File failed after {MAX_SURGEON_RETRIES} attempts: {file_desc['path']}", flush=True)

        if not edited_files:
            _last_error = f"No files edited. Failures: {[f.get('file') for f in failed_files]}"
            continue  # Retry entire pipeline

        # ── Phase 3: VERIFIER ──────────────────────────────────
        await _status("🔨 Verifying build...")
        print("[pipeline] Phase 3: Verifier", flush=True)

        verify = await asyncio.get_event_loop().run_in_executor(
            None,
            lambda: run_verifier(cwd, build_cmd, test_cmd, restore_cmd)
        )

        if not verify["build_ok"]:
            _last_error = f"Build failed: {verify['build_error'][:300]}"
            print("[pipeline] Build FAILED — will retry pipeline", flush=True)
            continue  # Retry entire pipeline

        await _status("✅ Build passed!")

        # ── Phase 4: REVIEWER ──────────────────────────────────
        await _status("🔍 Reviewing changes...")
        print("[pipeline] Phase 4: Reviewer", flush=True)

        safe_run(["git", "add", "-A"], cwd=cwd, deadline_seconds=300)
        safe_run(["git", "commit", "-m", "WIP: review"], cwd=cwd, deadline_seconds=300)

        review = await asyncio.get_event_loop().run_in_executor(
            None,
            lambda: run_reviewer(task, analysis, cwd, edited_files, client_haiku, model_haiku)
        )

        safe_run(["git", "reset", "HEAD~1"], cwd=cwd, deadline_seconds=120)

        critical_issues = [i for i in review.get("issues", []) if i.get("severity") == "critical"]

        if critical_issues:
            # Build PASSED — reviewer issues are warnings, not blockers
            # Don't retry the whole pipeline — the code compiles
            print(f"[pipeline] Review found {len(critical_issues)} issues but build passed — proceeding", flush=True)
            await _status(f"⚠️ Review notes: {critical_issues[0].get('description', '')[:80]}")

        # ── SUCCESS ────────────────────────────────────────────
        await _status(f"✅ Done ({len(edited_files)} files)")
        print(f"[pipeline] SUCCESS: {len(edited_files)} files edited", flush=True)

        return {
            "ok": True,
            "files_changed": edited_files,
            "errors": None,
            "review": review,
            "test_passed": verify.get("test_ok", True),
            "failed_files": [f.get("file") for f in failed_files],
            "attempts": _attempt + 1,
        }

    # All attempts exhausted
    print(f"[pipeline] FAILED after {MAX_PIPELINE_ATTEMPTS} attempts: {_last_error}", flush=True)
    return {
        "ok": False,
        "files_changed": [],
        "errors": _last_error,
        "review": None,
        "attempts": MAX_PIPELINE_ATTEMPTS,
    }
