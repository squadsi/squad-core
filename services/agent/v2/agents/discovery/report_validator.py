"""Deterministic validation for Discovery reports.

This is the missing heart of the old single-file implementation.
Prompt rules are not security. Prompt rules are suggestions.
This validator turns the important rules into runtime law:

    * Missing per_project_analysis entries are auto-filled for
      schema completeness — not a hard error.
    * Every cited file path must be one the agent ACTUALLY READ
      via the gateway (tracked in DiscoverySessionState.read_files
      / .previewed_files / .atlas_file_paths). A finding citing an
      unread file is a hallucination — hard error.
    * Every plan step's files_hint must reference a connected
      workspace project — a hallucinated project id is a hard error.
      (Grounding is verified by what was READ, never by an `affects`
      classification — `affects` is a label, not a gate.)
    * Confidence is auto-downgraded when the evidence base is thin
      (no full files read, only one preview, etc).
    * Unknown project IDs in per_project_analysis indicate the
      model invented a project from training data — hard error.

If any hard error fires, report.error is set and report.ok flips
to False; the orchestrator falls back to spec_gen with the
discovery context discarded.
"""
from __future__ import annotations

from dataclasses import dataclass, field

from observability.logging import get_logger

from .models import DiscoveryReport, DiscoverySessionState

_log = get_logger("squadcode.discovery")


def _grounded_by_search(file: str, searched: set[str]) -> bool:
    """A finding citing a file that appeared in a search/find/list RESULT is
    grounded — the model saw the path exists (and a matching snippet), so it is
    not a hallucination. Tail-match at a segment boundary tolerates the
    project_id/repo prefix on a finding citation vs the repo-relative path a
    search returned (e.g. finding 'proj_x/repo/Controllers/Foo.cs' is grounded
    by searched 'Controllers/Foo.cs')."""
    if not file or not searched:
        return False
    f = file.strip()
    for sp in searched:
        if len(sp) < 5:
            continue
        if f == sp or f.endswith("/" + sp):
            return True
    return False


@dataclass(slots=True)
class ValidationResult:
    report: DiscoveryReport
    hard_errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.hard_errors


def validate_report(
    report: DiscoveryReport, state: DiscoverySessionState,
) -> ValidationResult:
    result = ValidationResult(report=report)
    known_projects = state.project_ids

    _validate_summary(report, result)
    _validate_per_project_analysis(report, state, result)
    _validate_findings(report, state, result)
    _validate_component_inventory(report, state, result)
    _validate_plan(report, state, result)
    _validate_questions(report, result)
    _validate_confidence(report, state, result)

    # Unknown project IDs are hard errors — usually hallucination.
    for p in report.per_project_analysis:
        if p.project_id not in known_projects:
            result.hard_errors.append(
                f"unknown project in per_project_analysis: {p.project_id}"
            )

    if result.hard_errors:
        # Preserve the parser's specific error markers (e.g.,
        # `dsml_tool_call_leaked: ...`) when set. The validator's
        # "summary is required" / "no findings" errors are downstream
        # CONSEQUENCES of upstream model-output failures — overwriting
        # the parser's diagnosis with a generic validator complaint
        # hides the root cause. (2026-05-27: DSML leak detection was
        # being clobbered by `summary is required` in S-PPQ3N6 and
        # the run at 12:28:14 — ops thought discovery silently failed
        # when it had actually hit the known DeepSeek-via-litellm
        # DSML output quirk.)
        validator_summary = "; ".join(result.hard_errors[:5])
        if report.error and report.error.startswith("dsml_tool_call_leaked"):
            # Parser already set a specific marker (DSML or future
            # markers in that family). PRESERVE the marker and
            # append validator findings — root cause first, downstream
            # consequences second.
            report.error = f"{report.error} | validator: {validator_summary}"
        else:
            # No specific parser marker — validator's summary is the
            # primary signal. Overwrite as before.
            report.error = validator_summary
    return result


# ─────────────────────────────────────────────────────────────────────
# Individual rule checks
# ─────────────────────────────────────────────────────────────────────


def _validate_summary(report: DiscoveryReport, result: ValidationResult) -> None:
    """Missing summary is a soft warning, not a hard failure.

    Discovery often produces excellent findings + plan + classification
    while skipping the human-facing summary field. Throwing away the
    grounded report for that omission means falling back to a blind
    spec_gen that hallucinates wrong stacks (session 574a815b).
    Auto-repair from the first available source so the report still
    delivers value downstream.
    """
    if report.summary:
        return
    derived = ""
    if report.findings:
        derived = (report.findings[0].text or "").strip()[:240]
    if not derived and report.per_project_analysis:
        for entry in report.per_project_analysis:
            if entry.affects and (entry.why or "").strip():
                derived = entry.why.strip()[:240]
                break
    if not derived and report.plan:
        derived = (report.plan[0].action or "").strip()[:240]
    if derived:
        report.summary = derived
        result.warnings.append(
            "summary auto-derived from first finding/why/plan"
        )
    else:
        # Truly empty report — no findings, no plan, no analysis. That
        # IS a hard error; nothing to derive from.
        result.hard_errors.append(
            "summary is required (no findings, plan, or analysis to derive from)"
        )


def _validate_per_project_analysis(
    report: DiscoveryReport,
    state: DiscoverySessionState,
    result: ValidationResult,
) -> None:
    """Auto-fill missing project entries instead of hard-erroring.

    The model often focuses on the affected projects and skips the
    boilerplate row for unaffected ones. Validator was throwing the
    whole report away for that — a grounded report with the bug
    already pinpointed (session 574a815b). Auto-fill missing entries
    with `affects=False, why="not investigated"` so the schema is
    complete without losing the real findings.
    """
    from .models import ProjectInvolvement

    expected = state.project_ids
    actual = {p.project_id for p in report.per_project_analysis}
    missing = expected - actual
    if missing:
        for pid in sorted(missing):
            report.per_project_analysis.append(
                ProjectInvolvement(
                    project_id=pid,
                    affects=False,
                    why="not investigated by this discovery run",
                    summary="",
                )
            )
        result.warnings.append(
            "per_project_analysis auto-filled with affects=false stubs for: "
            + ", ".join(sorted(missing))
        )

    # Reading a project then concluding it is NOT affected is normal,
    # healthy discovery — not an error. There is intentionally no
    # check that read files stay inside the affected set.


def _validate_findings(
    report: DiscoveryReport,
    state: DiscoverySessionState,
    result: ValidationResult,
) -> None:
    # Atlas-known files count as grounded evidence: when atlas_lookup /
    # atlas_endpoint / atlas_table returned a node citing a file, the
    # model has authoritative knowledge of that file's existence and
    # the cited symbol's location, even if read_file later refused to
    # open it (e.g. the local clone uses a different repo alias). See
    # state.atlas_file_paths population in tool_gateway._harvest_atlas_paths.
    readable = state.read_files | state.previewed_files | state.atlas_file_paths
    searched = getattr(state, "searched_file_paths", None) or set()
    ungrounded: list[int] = []
    for idx, finding in enumerate(report.findings):
        if not finding.text:
            result.warnings.append(f"finding {idx} has empty text")
        # Grounding = the agent actually read/previewed/atlas-indexed the file,
        # OR it appeared in a search/find/list RESULT (the model saw the path
        # exists — a legitimate citation, not a hallucination). Project prefix
        # is irrelevant — every connected project is in scope.
        if finding.file and finding.file not in readable \
                and not _grounded_by_search(finding.file, searched):
            ungrounded.append(idx)
    if not ungrounded:
        return
    # Internal re-do, not a customer error (live 2026-07-20 11:11Z,
    # /feature on Acme): ONE finding cited an "(inferred from …)"
    # path among six grounded plan steps, the whole report hard-failed,
    # and the customer saw "temporary problem reading your code" after
    # 8 rounds of real, grounded discovery. Same principle as the
    # inventory validator below: discarding the whole discovery over
    # one ungrounded citation regresses more runs than it protects.
    # DROP the ungrounded finding(s) — the hallucinated citation never
    # survives — and keep the grounded remainder. Only when EVERY
    # finding is ungrounded AND there is no plan does the report stay
    # a hard failure (nothing trustworthy would remain).
    if len(ungrounded) == len(report.findings) and not report.plan:
        for idx in ungrounded:
            result.hard_errors.append(
                f"finding cites unread file: {report.findings[idx].file}"
            )
        return
    for idx in reversed(ungrounded):
        dropped = report.findings.pop(idx)
        result.warnings.append(
            f"dropped finding citing unread file: {dropped.file}"
        )


def _validate_component_inventory(
    report: DiscoveryReport,
    state: DiscoverySessionState,
    result: ValidationResult,
) -> None:
    # Inventory verdicts (complete/partial = "already built, don't rebuild")
    # drive spec_gen's CREATE-vs-FIX gap-diff (the CURRENT_STATE_INVENTORY
    # block in spec_orchestrator). A hallucinated "complete" silently
    # suppresses a todo, so the feature never gets built. We only WARN here
    # (never hard-error): inventory evidence is supporting, and discarding the
    # whole discovery over one stale path would regress more builds than it
    # protects. Warnings flag untrusted verdicts for review/spec-gen caution.
    readable = state.read_files | state.previewed_files | state.atlas_file_paths
    for item in report.component_inventory:
        name = item.component or "?"
        grounded_ev = [e for e in (item.evidence or []) if e in readable]
        for ev in (item.evidence or []):
            if ev not in readable:
                result.warnings.append(
                    f"inventory '{name}' cites ungrounded evidence: {ev}"
                )
        if item.status in ("complete", "partial") and not grounded_ev:
            result.warnings.append(
                f"inventory '{name}' marked {item.status} with no grounded "
                f"evidence — verdict untrusted (spec_gen may skip building it)"
            )


def _validate_plan(
    report: DiscoveryReport,
    state: DiscoverySessionState,
    result: ValidationResult,
) -> None:
    grounded = state.read_files or state.previewed_files or state.atlas_file_paths
    if report.plan and not grounded:
        result.hard_errors.append(
            "plan produced without reading, previewing, or querying atlas for any files"
        )
    for step in report.plan:
        for path in step.files_hint:
            if _project_from_path(path) not in state.project_ids:
                result.hard_errors.append(
                    f"plan references unknown project: {path}"
                )


def _validate_questions(report: DiscoveryReport, result: ValidationResult) -> None:
    if len(report.questions) > 3:
        result.warnings.append("questions capped to 3")
        del report.questions[3:]


def _validate_confidence(
    report: DiscoveryReport,
    state: DiscoverySessionState,
    result: ValidationResult,
) -> None:
    """Phase 6 — empirical confidence.

    The LLM-emitted `report.confidence` is no longer trusted. We
    compute confidence from VERIFIABLE EVIDENCE the agent actually
    produced and replace the LLM's number with the computed score.
    The LLM's value is preserved on `report.attrs` indirectly via
    the warnings list (operators can compare them when triaging).

    The score components (each 0.0 - 1.0):

      cited_files_read  — fraction of findings whose file_path is in
                          state.read_files. Hallucinated paths drag
                          this to zero. (Weight: 0.40)
      plan_files_read   — fraction of plan files_hint paths that the
                          agent actually read OR previewed. (0.30)
      affected_have_reads — fraction of affects=true projects with
                          at least one read file. A project marked
                          affected with zero reads = zero evidence.
                          (0.20)
      coverage_floor    — small constant for having ANY reads at all.
                          (0.10)

    The result is a number in [0.0, 1.0] derived entirely from what
    happened during the run, not from what the LLM claimed.
    """
    # Sanitize LLM-emitted value — purely defensive for downstream
    # consumers; we replace it below regardless.
    if report.confidence < 0:
        report.confidence = 0.0
    if report.confidence > 1:
        report.confidence = 1.0
    llm_claim = report.confidence
    report.self_check_confidence = getattr(state, "self_check_confidence", None)  # routefix
    report.self_check_threshold = getattr(state, "self_check_threshold", None)

    # Atlas-grounded evidence counts. The agent may have located the
    # bug exclusively via atlas (file_path + line returned by
    # atlas_lookup / atlas_endpoint) without ever calling read_file —
    # that's still valid grounding; atlas IS the structured index. We
    # treat read_files | previewed_files | atlas_file_paths as the
    # full evidence base for the confidence calculation.
    grounded_files = state.read_files | state.previewed_files | state.atlas_file_paths

    # Hard floor: if the agent has no grounded evidence at all (no reads,
    # no previews, no atlas hits), its confidence is zero regardless of
    # what it claims.
    if not grounded_files:
        report.confidence = 0.0
        if llm_claim > 0.10:
            result.warnings.append(
                f"confidence overridden: LLM claimed {llm_claim:.2f}, "
                f"empirical 0.00 (zero grounded files — no reads, no atlas hits)"
            )
        return

    findings_with_path = [f for f in report.findings if (f.file or "").strip()]
    if findings_with_path:
        verified = [f for f in findings_with_path if f.file in grounded_files]
        cited_files_read = len(verified) / len(findings_with_path)
    else:
        # No file-cited findings — neither punish nor reward; the
        # other components carry the score.
        cited_files_read = 1.0

    plan_paths = [
        h for step in report.plan
        for h in (step.files_hint or [])
        if (h or "").strip()
    ]
    if plan_paths:
        verified_plan = [p for p in plan_paths if p in grounded_files]
        plan_files_read = len(verified_plan) / len(plan_paths)
    else:
        plan_files_read = 1.0

    affected = state.affected_project_ids or {
        p.project_id for p in report.per_project_analysis if p.affects
    }
    if affected:
        projects_with_grounded = {
            _project_from_path(path) for path in grounded_files
        }
        coverage = len(affected & projects_with_grounded) / len(affected)
        affected_have_reads = coverage
    else:
        affected_have_reads = 1.0

    coverage_floor = 1.0 if grounded_files else 0.0

    empirical = (
        0.40 * cited_files_read
        + 0.30 * plan_files_read
        + 0.20 * affected_have_reads
        + 0.10 * coverage_floor
    )
    # Clamp + replace.
    empirical = max(0.0, min(1.0, empirical))
    report.confidence = round(empirical, 2)
    _min_with_self_check(report, state, empirical)

    # Surface the swap in warnings so operators can see when a high
    # LLM-claimed confidence got overruled by thin evidence.
    if abs(llm_claim - empirical) >= 0.10:
        result.warnings.append(
            f"confidence overridden: LLM claimed {llm_claim:.2f}, "
            f"empirical {empirical:.2f} "
            f"(cited_files={cited_files_read:.2f}, "
            f"plan_files={plan_files_read:.2f}, "
            f"affected_coverage={affected_have_reads:.2f})"
        )


def _project_from_path(path: str) -> str:
    """Canonical path format: <project_id>/<repo>/<path>.

    The tool gateway prepends `project_id` to whatever path the LLM
    passed when calling a read tool, so once a file lands in
    `state.read_files` it always has the project_id prefix. The
    validator parses that prefix back out here. If you ever change
    where path canonicalization happens, change BOTH places.
    """
    return (path or "").split("/", 1)[0]


def _min_with_self_check(
    report: DiscoveryReport, state: DiscoverySessionState, empirical: float,
) -> None:
    """routefix:
    the empirical score measures whether cited files were READ, not whether the
    TARGET was identified — a report that said "I can't tell which system 'mcp'
    means" (self-check 25 < 72, emitted only because the budget ran out) came out
    at 0.78. When the agent's own last confidence check was below its threshold,
    confidence = min(self-check, empirical). Both numbers are always logged.
    Flag off = the empirical score alone (legacy)."""
    sc = getattr(state, "self_check_confidence", None)
    thr = getattr(state, "self_check_threshold", None)
    report.empirical_confidence = round(empirical, 2)
    applied = False
    if sc is not None and thr is not None and sc < thr:
        from v2.route_target import enabled  # noqa: PLC0415 — flag: env > feature_flags > on
        if enabled():
            report.confidence = round(min(max(0.0, sc / 100.0), empirical), 2)
            applied = True
    _log.info(
        "discovery.confidence_both",
        self_check=sc, threshold=thr, empirical=round(empirical, 2),
        final=report.confidence, min_applied=applied,
    )
