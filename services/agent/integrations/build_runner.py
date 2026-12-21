"""integrations/build_runner.py — single chokepoint for build runs.

Wraps `run_local_test` (the existing local-builder path) and the new
CodeBuild path behind ONE async function with a unified result shape
(LocalTestResult). Preflight calls this; it never has to know which
runner ran underneath.

Decision tree:
  1. codebuild.enabled(tenant_id) AND no `force_local` flag → CodeBuild path
  2. otherwise → local builder via run_local_test
  3. CodeBuild path errors fall back to local automatically (with a warning)
     so a misconfigured AWS account never strands a customer's spec

The CodeBuild path:
  - Generates a fresh buildspec from stack detection (or customer's
    .squadcode/buildspec.yaml if committed)
  - Uploads the workspace zip to S3 (lifecycle-managed, encrypted)
  - Starts a build with `buildspecOverride` so customer's repo is untouched
  - Polls until terminal status
  - Pulls log tail from CloudWatch into the result's error_output for the
    self-heal model to read
  - Deletes the S3 source object on completion (success OR failure)

The local path:
  - Calls run_local_test(cwd, command) in a thread executor (existing behavior)

Returns the SAME `LocalTestResult` shape either way so preflight + caller
code is identical.
"""
from __future__ import annotations

import asyncio
import re
import time
from typing import Optional

from agent.ci.ratchet import LocalTestResult, run_local_test

# ── Public entry ────────────────────────────────────────────────────────

_NODE_HEAP_MB = {
    "BUILD_GENERAL1_SMALL":   "1536",
    "BUILD_GENERAL1_MEDIUM":  "6144",
    "BUILD_GENERAL1_LARGE":   "12288",
    "BUILD_GENERAL1_2XLARGE": "32768",
}
_NEXT_TIER = {"BUILD_GENERAL1_SMALL": "BUILD_GENERAL1_MEDIUM", "BUILD_GENERAL1_MEDIUM": "BUILD_GENERAL1_LARGE"}
_NODE_OOM_RE = re.compile(r"The service was stopped|write EPIPE|JavaScript heap out of memory|Reached heap limit|"
                          r"exit(?:ed)? (?:with )?(?:code|status) 137|(?:^|\n)\s*Killed\s*(?:$|\n)", re.I)


def _log_br_get():
    from observability.logging import get_logger  # noqa: PLC0415
    return get_logger("squadcode.build_runner")


_log_br = _log_br_get()


def node_oom_tier_up(stack_name: str, compute_type: Optional[str], cb_result) -> Optional[str]:
    """PURE (flag read). The next CodeBuild tier for a Node build that FAILED for memory; None otherwise."""
    if getattr(cb_result, "passed", True) or not str(stack_name or "").startswith("node-"):
        return None
    if not _NODE_OOM_RE.search(str(getattr(cb_result, "logs_tail", "") or "")):
        return None
    try:
        from integrations.buildspec_gen import node_engines_on  # noqa: PLC0415
        if not node_engines_on():
            return None
    except ImportError as e:
        _log_br.debug("build_runner.flag_import_failed", error=type(e).__name__)
        return None
    from integrations import codebuild  # noqa: PLC0415
    cur = compute_type or codebuild.default_compute_type()
    return _NEXT_TIER.get(cur)


async def run_build(
    cwd: str,
    command: str,
    *,
    spec_id: str = "",
    tenant_id: str = "",
    build_label: str = "",
    timeout: Optional[int] = None,
    on_phase=None,
    force_local: bool = False,
    compute_type: Optional[str] = None,
    project_id: str = "",
) -> LocalTestResult:
    """Run the build and return a LocalTestResult.

    Args:
      cwd, command, timeout: pass-through to local runner.
      spec_id, tenant_id: required for CodeBuild path (used in S3 keys
        and project naming). When CodeBuild is disabled they're ignored.
      build_label: optional label appended to the S3 key for traceability
        (e.g. "todo3_iter2"). Auto-generated if empty.
      on_phase: async callback (phase: str, elapsed: float) -> None for
        live UI updates during long CodeBuild runs.
      force_local: bypass CodeBuild even when enabled (used by some
        diagnostic paths that need stdout-style output).

    NEVER raises — returns a LocalTestResult with passed=False + error
    populated on any failure. Caller's existing error-handling already
    handles that shape.
    """
    # `force_local=True` is reserved for explicit dev/diagnostic paths
    # that need stdout-style output. Production preflight never sets it.
    if force_local:
        return await _local(cwd, command, timeout)

    # CodeBuild is the ONLY path that actually builds in prod (agent
    # container is Python-only — no `ng`, no `dotnet`, no `pnpm`). If
    # boto3/codebuild is unreachable, fail loud with a real error
    # instead of silently re-running inside the agent container, which
    # produces fake "command not found" build failures and pushes
    # broken code (or refuses to push for the wrong reason).
    try:
        from integrations import codebuild
    except Exception as e:  # noqa: BLE001
        msg = (
            f"CodeBuild integration import failed: {e}. "
            f"Refusing to build — local fallback is disabled in prod "
            f"because the agent container has no SDK."
        )
        print(f"[build_runner] {msg}", flush=True)
        return LocalTestResult(
            passed=False, error_output=msg, command=command, duration_seconds=0,
        )

    if not codebuild.enabled(tenant_id):
        # squad-core: no cloud build service — the build runs in the sandboxed builder
        # service (BUILDER_URL; run_local_test routes there for workspace paths) or, with
        # BUILDER_URL unset (dev / single container), in-process.
        print(f"[build_runner] builder path tenant={tenant_id[:16] or '<empty>'} label={build_label or '-'}",
              flush=True)
        return await _local(cwd, command, timeout)

    print(
        f"[build_runner] codebuild ON tenant={tenant_id[:16]} spec={spec_id[:12]} "
        f"label={build_label or _default_label()} — starting CodeBuild path",
        flush=True,
    )
    try:
        return await _codebuild(
            cwd=cwd, command=command,
            spec_id=spec_id, tenant_id=tenant_id,
            build_label=build_label or _default_label(),
            timeout=timeout,
            on_phase=on_phase,
            compute_type=compute_type,
            project_id=project_id,   # sq-sibbuild: finds the sibling repos its build files reference
        )
    except Exception as e:  # noqa: BLE001
        msg = (
            f"CodeBuild path crashed: {type(e).__name__}: {str(e)[:300]}. "
            f"Local fallback is disabled — fix the CodeBuild error above."
        )
        print(f"[build_runner] {msg}", flush=True)
        return LocalTestResult(
            passed=False, error_output=msg, command=command, duration_seconds=0,
        )


# ── Internals ───────────────────────────────────────────────────────────

async def _local(cwd: str, command: str, timeout: Optional[int]) -> LocalTestResult:
    """Pass-through to the existing local builder."""
    return await asyncio.get_event_loop().run_in_executor(
        None, lambda: run_local_test(cwd, command, timeout=timeout)
    )


async def _codebuild(
    *,
    cwd: str,
    command: str,
    spec_id: str,
    tenant_id: str,
    build_label: str,
    timeout: Optional[int],
    on_phase,
    compute_type: Optional[str] = None,
    project_id: str = "",
) -> LocalTestResult:
    """Run via CodeBuild + S3 source. Returns LocalTestResult shape."""
    from integrations import codebuild
    from integrations.build_source import delete_source, upload_workspace
    from integrations.buildspec_gen import build_inline_buildspec

    # 1. Stack detection + buildspec render (cheap, local)
    spec, stack = build_inline_buildspec(cwd)
    if stack.name == "unknown":
        # No buildable stack — preflight has nothing to verify. Return
        # green; preflight callers treat this as skipped.
        print(
            f"[build_runner] no buildable stack at {cwd[:60]}... — skipping build",
            flush=True,
        )
        return LocalTestResult(
            passed=True,
            error_output="",
            command=command,
            duration_seconds=0,
        )

    # 2. Ensure CodeBuild project exists (idempotent)
    project_name = codebuild.project_name_for(tenant_id or "default")
    project = codebuild.ensure_project(project_name=project_name)
    if project is None:
        return LocalTestResult(
            passed=False,
            error_output=(
                f"CodeBuild project provisioning failed for {project_name}. "
                f"Check the CodeBuild service role is set + the agent's IAM "
                f"role has codebuild:CreateProject + iam:PassRole."
            ),
            command=command,
            duration_seconds=0,
        )

    # 3. Upload workspace. sq-sibbuild: a repo whose build files reference a sibling
    # repo of the workspace (sso → ../AcmeAPI/ACA.Data) ships as a staging tree with the siblings laid out
    # per v2/journey/layout.plan and the buildspec run inside the repo's own folder; None → the repo alone.
    from integrations import sibling_source as _sib  # noqa: PLC0415
    staged = await asyncio.to_thread(_sib.stage, cwd, spec_id=spec_id, project_id=project_id, tenant_id=tenant_id)
    rebased = _sib.rebase_buildspec(spec, staged.rel) if staged else None
    spec = rebased or spec
    upload_started = time.time()
    src = upload_workspace(
        workspace_path=staged.root if rebased else cwd, spec_id=spec_id or "anon", build_label=build_label,
    )
    if not src.ok:
        return LocalTestResult(
            passed=False,
            error_output=f"S3 upload failed: {src.error}",
            command=command,
            duration_seconds=0,
        )

    # ── Node heap sizing (2026-05-18 Apple Pay OOM repeat fix) ──────
    # Node's default V8 heap is ~1.7 GB regardless of host RAM. On
    # MEDIUM compute (7.5 GB RAM) the build container has plenty of
    # memory but `ng build --configuration production` for any non-
    # trivial Angular app blows the default 1.7 GB heap and SIGABRT
    # (exit 134). Force `NODE_OPTIONS=--max-old-space-size=N` sized
    # to the actual compute so Node uses the RAM it's actually been
    # given. Without this, MEDIUM is silently no better than SMALL
    # for Node builds.
    _build_env_vars = {
        "SQUADCODE_SPEC_ID":   spec_id or "",
        "SQUADCODE_TENANT_ID": tenant_id or "",
        "SQUADCODE_STACK":     stack.name,
    }
    if stack.name.startswith("node-") or "nodejs" in (stack.runtime_versions or {}):
        # Leave 1.5 GB headroom for the OS + native deps + Webpack
        # child workers. Map: SMALL(3GB)→1500, MEDIUM(7.5GB)→6144,
        # LARGE(15GB)→12288, 2XLARGE(145GB)→32768 (no point going higher).
        _node_heap_mb = _NODE_HEAP_MB.get(compute_type or "BUILD_GENERAL1_SMALL", "1536")
        _build_env_vars["NODE_OPTIONS"] = f"--max-old-space-size={_node_heap_mb}"
        print(
            f"[build_runner] Node stack {stack.name!r} on compute "
            f"{compute_type or 'SMALL'} → NODE_OPTIONS=--max-old-space-size="
            f"{_node_heap_mb}",
            flush=True,
        )

    try:
        # 4. Start build with inline buildspec.
        # Build wall-clock cap: caller's `timeout` if given, else the
        # configured CodeBuild default (30 min as of 2026-05-20 — the
        # old 15-min cap killed heavy cold-cache Angular/.NET builds
        # mid-compile and reported them as failures).
        _build_timeout_s = timeout or (codebuild.default_timeout_minutes() * 60)
        timeout_minutes = max(1, int(_build_timeout_s / 60))
        build_id = codebuild.start_build(
            project_name=project_name,
            source_s3_url=src.location,
            buildspec_yaml=spec,
            env_vars=_build_env_vars,
            timeout_minutes=timeout_minutes,
            compute_type_override=compute_type,
        )
        if build_id is None:
            return LocalTestResult(
                passed=False,
                error_output="CodeBuild StartBuild API call failed (see agent logs)",
                command=command,
                duration_seconds=time.time() - upload_started,
            )

        # 5. Poll until terminal — a little longer than the build cap.
        cb_result = await codebuild.wait_for_build(
            build_id,
            timeout_seconds=_build_timeout_s + 60,
            on_progress=on_phase,
        )
        bigger = node_oom_tier_up(stack.name, compute_type, cb_result)
        if bigger:
            # build-node-engines (audit 2026-11-23): a Node build that died for memory («The service was
            # stopped: write EPIPE» = esbuild killed, heap exhausted, 137) is NOT a code error — run it ONCE more
            # on the next box (same source) before anyone reads it as red.
            _build_env_vars["NODE_OPTIONS"] = f"--max-old-space-size={_NODE_HEAP_MB[bigger]}"
            _log_br.warning("build_runner.node_oom_tier_up", was=compute_type or "default", now=bigger,
                            build_id=build_id)
            retry_id = codebuild.start_build(project_name=project_name, source_s3_url=src.location,
                                             buildspec_yaml=spec, env_vars=_build_env_vars,
                                             timeout_minutes=timeout_minutes, compute_type_override=bigger)
            if retry_id:
                cb_result = await codebuild.wait_for_build(retry_id, timeout_seconds=_build_timeout_s + 60,
                                                           on_progress=on_phase)

        # buildfix-errors-first (acmev1#159): a .NET compiler/analyzer out-of-memory is infra, not a code
        # error — run it ONCE more on the next tier (same source) before anyone reads it as red; and a failed build's
        # distinct compiler errors (full log, not the warning-flooded 4000-char tail) go FIRST in the error block.
        _digest = ""
        if not cb_result.passed:
            try:
                from agent.ci import buildfix_errors as _bfe  # noqa: PLC0415
                if _bfe.on() and cb_result.log_group and cb_result.log_stream:
                    _full = await codebuild.fetch_full_log(cb_result.log_group, cb_result.log_stream)
                    _bigger = _bfe.oom_next_tier(stack.name, compute_type, _full or cb_result.logs_tail or "")
                    if _bigger and _bigger != compute_type and not bigger:
                        _log_br.warning("build_runner.dotnet_oom_tier_up", was=compute_type or "default",
                                        now=_bigger, build_id=build_id)
                        _rid = codebuild.start_build(project_name=project_name, source_s3_url=src.location,
                                                     buildspec_yaml=spec, env_vars=_build_env_vars,
                                                     timeout_minutes=timeout_minutes, compute_type_override=_bigger)
                        if _rid:
                            cb_result = await codebuild.wait_for_build(_rid, timeout_seconds=_build_timeout_s + 60,
                                                                       on_progress=on_phase)
                            _full = "" if cb_result.passed else await codebuild.fetch_full_log(
                                cb_result.log_group, cb_result.log_stream)
                    if not cb_result.passed:
                        _digest = _bfe.error_digest(_full)
            except Exception as e:  # noqa: BLE001 — the digest is an aid; never break the build result
                _log_br.warning("build_runner.error_digest_failed", error=type(e).__name__)

        # 6. Compose LocalTestResult
        passed = cb_result.passed
        # Combine logs + status into error_output so the model self-heal
        # prompt has actionable text. Leading status line is grep-friendly.
        # Phase-level breakdown comes BEFORE logs_tail because when
        # CloudWatch logs are empty (build died before stream existed,
        # eventual-consistency window, perms gap) the phase line is
        # the only useful signal — without it the customer sees just
        # "[CodeBuild status=FAILED exit=None build_id=...]" which is
        # what kicked off this fix.
        out_parts = [
            f"[CodeBuild status={cb_result.status} exit={cb_result.exit_code} "
            f"build_id={cb_result.build_id} duration={cb_result.duration_seconds:.1f}s]",
        ]
        if cb_result.failed_phase:
            phase_line = (
                f"[failed phase] {cb_result.failed_phase}: "
                f"{cb_result.failed_phase_status or 'FAILED'}"
            )
            if cb_result.failed_phase_message:
                phase_line += f" — {cb_result.failed_phase_message}"
            out_parts.append(phase_line)
        if _digest:
            out_parts.append(_digest)
        if cb_result.logs_tail:
            out_parts.append(cb_result.logs_tail)
        elif not passed:
            # No logs AND no phase info means CodeBuild gave us
            # nothing usable. Tell the operator where to look manually
            # so they can pull it from the AWS console themselves.
            if cb_result.log_group and cb_result.log_stream:
                out_parts.append(
                    f"[no log tail captured] check CloudWatch: "
                    f"{cb_result.log_group}/{cb_result.log_stream}"
                )
            else:
                out_parts.append(
                    f"[no log stream] build failed before logs were "
                    f"created — check CodeBuild console: build_id="
                    f"{cb_result.build_id}"
                )
        if cb_result.error:
            out_parts.append(f"\n[runner-error] {cb_result.error}")
        total_duration = (time.time() - upload_started)
        _err = "\n".join(out_parts) if not passed else ""
        return LocalTestResult(
            passed=passed,
            error_output=_sib.relabel(_err, staged) if (rebased and _err) else _err,
            command=command,
            duration_seconds=int(total_duration),
        )
    finally:
        # ── 2026-05-19 (S3 iter race fix) ──
        # DO NOT delete the source zip in finally.
        #
        # Pre-fix: every build called `delete_source(src)` in its finally
        # block. The preflight self-heal loop runs iter0 → iter1 → iter2 → iter3,
        # each iter uploading a NEW zip with a label like `build_iter{N}`
        # to a per-spec prefix. The S3 PUT of iter{N+1} and the
        # delete_source() finally from iter{N} occasionally raced. When
        # they did, CodeBuild's DOWNLOAD_SOURCE phase for iter{N+1} got
        # `AccessDenied` on its OWN freshly-uploaded zip — observed live
        # on 2026-05-16 spec_900756497bca4051 build_iter3 (8.9 s fail at
        # DOWNLOAD_SOURCE phase, no other phase ran).
        #
        # Fix: rely on the bucket's 24h lifecycle policy
        # (`squadcode-build-sources-prod` has it configured per the
        # docstring on `codebuild.source_bucket()`). Storage cost is
        # negligible (each zip is a few MB; lifecycle deletes within 24h
        # anyway). The explicit delete only saved seconds of object-
        # lifetime and was the source of the race.
        #
        # If storage cost ever becomes a concern, run a separate
        # housekeeping cron that batch-deletes objects older than 1 h
        # in a non-overlapping window — never inline with the build
        # itself.
        pass  # noqa: PIE790 — explicit no-op so the race is visible to readers


def _default_label() -> str:
    """Cheap unique-ish label for the S3 key when caller doesn't supply one."""
    return f"build-{int(time.time())}"
