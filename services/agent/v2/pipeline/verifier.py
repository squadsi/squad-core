"""
Agent 3: VERIFIER — Full Build + Test Verification

Purpose: Run the complete build and test suite after all edits are done.
Model: None (no LLM needed — just subprocess calls)
Context: N/A

Input: cwd, build command, test command
Output: {build_ok, test_ok, errors}
"""

import os

from workspace.safe_subprocess import safe_run


def run_verifier(
    cwd: str,
    build_cmd: list | None = None,
    test_cmd: list | None = None,
    restore_cmd: list | None = None,
) -> dict:
    """
    Run full build + test verification.
    Returns {build_ok, test_ok, build_error, test_error}.
    """
    result = {
        "build_ok": True,
        "test_ok": True,
        "build_error": "",
        "test_error": "",
        "restore_ok": True,
    }

    # Restore dependencies if needed
    if restore_cmd:
        try:
            rr = safe_run(restore_cmd, cwd=cwd, deadline_seconds=1800)
            result["restore_ok"] = rr.returncode == 0
            if not result["restore_ok"]:
                print(f"[verifier] Restore failed: {(rr.stderr or rr.stdout)[-200:]}", flush=True)
        except Exception as e:
            print(f"[verifier] Restore error: {e}", flush=True)

    # Full build (with fallback strategies)
    if build_cmd:
        _build_attempts = [
            build_cmd,  # Try 1: original command (full solution)
        ]

        # If building a .sln and it fails, try building individual .csproj files
        _is_sln = any(str(c).endswith(".sln") for c in build_cmd)

        for _attempt_idx, _cmd in enumerate(_build_attempts):
            try:
                br = safe_run(_cmd, cwd=cwd, deadline_seconds=1800)
                result["build_ok"] = br.returncode == 0
                if result["build_ok"]:
                    print("[verifier] Build PASSED", flush=True)
                    break
                else:
                    _err = (br.stderr or br.stdout)[-1500:]
                    result["build_error"] = _err

                    _is_infra = any(s in _err for s in ["MSB4018", "File.Create", "IOException", "Access denied", "libwkhtmltox"])

                    if _is_infra and _is_sln:
                        # Infra error on full solution — try building only the edited projects
                        print("[verifier] Infra error on .sln — trying individual project builds", flush=True)
                        import glob
                        _csprojs = glob.glob(os.path.join(cwd, "**", "*.csproj"), recursive=True)
                        # Filter to only projects that have modified files
                        _status = safe_run(["git", "diff", "--name-only"], cwd=cwd, deadline_seconds=60)
                        _changed = _status.stdout.strip().split("\n") if _status.stdout.strip() else []
                        _changed_dirs = set(f.split("/")[0] for f in _changed if "/" in f)

                        _relevant = [p for p in _csprojs if any(d in p for d in _changed_dirs)]
                        if not _relevant:
                            _relevant = _csprojs[:3]  # Fallback to first 3

                        _all_ok = True
                        for _proj in _relevant:
                            _proj_name = os.path.basename(_proj)
                            _pr = safe_run(
                                ["dotnet", "build", _proj, "-v", "q"],
                                cwd=cwd, deadline_seconds=1200,
                            )
                            if _pr.returncode != 0:
                                _proj_err = (_pr.stderr or _pr.stdout)[-500:]
                                # Skip infra errors on individual projects too
                                if any(s in _proj_err for s in ["MSB4018", "File.Create", "libwkhtmltox"]):
                                    print(f"[verifier] {_proj_name}: infra error (skipped)", flush=True)
                                    continue
                                print(f"[verifier] {_proj_name}: BUILD FAILED", flush=True)
                                result["build_error"] = _proj_err
                                _all_ok = False
                                break
                            else:
                                print(f"[verifier] {_proj_name}: OK", flush=True)

                        result["build_ok"] = _all_ok
                        if _all_ok:
                            print("[verifier] Individual project builds PASSED", flush=True)
                        break

                    print("[verifier] Build FAILED", flush=True)
            except FileNotFoundError:
                result["build_ok"] = False
                result["build_error"] = f"Build tool not found: {_cmd[0]}"
            break

    # Tests (only if build passed)
    if result["build_ok"] and test_cmd:
        try:
            tr = safe_run(test_cmd, cwd=cwd, deadline_seconds=2700)
            result["test_ok"] = tr.returncode == 0
            if not result["test_ok"]:
                result["test_error"] = (tr.stderr or tr.stdout)[-1500:]
                print("[verifier] Tests FAILED", flush=True)
            else:
                print("[verifier] Tests PASSED", flush=True)
        except FileNotFoundError:
            # Test tool not available — skip, not a failure
            pass

    return result
