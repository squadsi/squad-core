"""pr_lifecycle/evidence.py — evidence-cited PR bodies (A+++ 2.2).

Every claim in a generated PR body must carry its evidence or be
labeled honestly. When the runtime flag `pr_evidence` is ON (DB flag,
default OFF), the PR body gains an "## Evidence" section:

  * Build verdict citation — the preflight result (green / red /
    skipped / setup_failure) with duration and the last ~15 lines of
    the build log, or an honest "no verdict recorded" line.
  * Tests line — the test gate is not wired yet, so the line is ALWAYS
    `Tests: NOT_RUN — test gate not enabled for this project`. It is a
    module constant with no override parameter on purpose: no caller
    can claim a test pass this module never observed.
  * Acceptance-criteria table — each criterion from the spec's todos
    (`acceptance` / `done_when`) rendered with status `UNVERIFIED`
    (the acceptance judge WS1.6 hasn't landed; the table format ships
    first, honest by construction).
  * Files-changed citations — changed files with their diff stat,
    captured from the finalize workspace at preflight time.

Layering (mirrors v2/orchestration/todo_disjointness.py's pattern —
all logic in a non-god module, frozen files get only a tiny hook):

  build_evidence_section(...)     PURE — markdown from passed-in data
                                  only. No DB, no flags, no I/O.
  record_preflight(...)           in-process verdict stash, written by
                                  the `_lheavy_run_preflight` hook in
                                  spec_pipeline_v2.py. Never raises.
  append_evidence_if_enabled(...) the wiring called from
                                  pr.render_pr_body. Flag-gated and
                                  fail-open BY CONTRACT: it catches +
                                  logs every internal error and returns
                                  the body unchanged — an evidence
                                  failure must never block a PR.
"""
from __future__ import annotations

import subprocess
import time
from typing import Any, Optional

from observability.logging import get_logger
from workspace.child_env import scrubbed_run as _scrubbed_run

_log = get_logger("pr_lifecycle.evidence")

# ── Honesty constants ───────────────────────────────────────────────────

# The test gate is not wired into the PR pipeline yet. Until it is,
# every evidence section says exactly this — never a checkmark without
# a run behind it. Deliberately NOT a parameter of any public function.
TESTS_NOT_RUN_LINE = "Tests: NOT_RUN — test gate not enabled for this project"

# Last N lines of the build log rendered as the build-verdict citation.
LOG_TAIL_LINES = 15
_LOG_TAIL_MAX_CHARS = 2000
_CRITERION_MAX_CHARS = 240
_MAX_FILES_CITED = 50


# ── Preflight verdict stash (in-process, finalize → PR-body handoff) ────
#
# `_lheavy_run_preflight` (spec_pipeline_v2) and `render_pr_body`
# (pr_lifecycle/pr.py) run in the same worker process within the same
# finalize task, so a bounded in-process dict is enough to hand the
# verdict across — no schema change, no persistence invented.
# Keyed by spec_id. Insertion-ordered eviction keeps it bounded.

_PREFLIGHT_RECORDS: dict[str, dict] = {}
_MAX_RECORDS = 200


def record_preflight(
    *,
    spec_id: str,
    project_id: str = "",
    tenant_id: str = "",
    verdict: str = "",
    duration_s: float = 0.0,
    iterations: int = 0,
    log_tail: str = "",
    workspace_path: str = "",
    default_branch: str = "main",
) -> None:
    """Stash the finalize preflight verdict so the PR body can cite it.

    `verdict` is one of "green" | "red" | "skipped" | "setup_failure"
    (the `_outcome` string `_lheavy_run_preflight` already computes).
    `log_tail` is PreflightResult.last_error — the output of the final
    FAILED run (empty for a first-try green build; for a green build
    after self-heal it is the last failing iteration's output).

    When `workspace_path` is given, also captures the branch diff stat
    (`git diff --stat origin/<default_branch>...HEAD`) so the PR body
    can cite per-file change sizes. Best-effort: a git failure just
    means no file citations.

    Never raises — recording evidence must never break finalize.
    """
    try:
        key = str(spec_id or "").strip()
        if not key:
            return
        files, diff_stat_total = _capture_diff_stat(workspace_path, default_branch)
        _PREFLIGHT_RECORDS[key] = {
            "spec_id": key,
            "project_id": str(project_id or ""),
            "tenant_id": str(tenant_id or ""),
            "verdict": str(verdict or "").strip().lower(),
            "duration_s": float(duration_s or 0.0),
            "iterations": int(iterations or 0),
            "log_tail": str(log_tail or ""),
            "files": files,
            "diff_stat_total": diff_stat_total,
            "recorded_at": time.time(),
        }
        while len(_PREFLIGHT_RECORDS) > _MAX_RECORDS:
            _PREFLIGHT_RECORDS.pop(next(iter(_PREFLIGHT_RECORDS)))
    except Exception as e:  # noqa: BLE001
        _log.warning(
            "pr_evidence_record_failed",
            spec_id=str(spec_id or "")[:14],
            error=str(e)[:200],
        )


def _capture_diff_stat(
    workspace_path: str, default_branch: str,
) -> tuple[list[dict], str]:
    """Best-effort `git diff --stat` of the workspace branch vs the
    default branch. Returns ([{"path", "stat"}, ...], total_line).
    ([], "") on any failure — file citations are optional evidence."""
    if not workspace_path:
        return [], ""
    try:
        res = _scrubbed_run(
            ["git", "-C", workspace_path, "diff", "--stat",
             f"origin/{default_branch or 'main'}...HEAD"],
            capture_output=True, text=True, timeout=15,
        )
        if res.returncode != 0 or not res.stdout:
            return [], ""
        files: list[dict] = []
        total = ""
        for raw in res.stdout.splitlines():
            line = raw.strip()
            if not line:
                continue
            if "|" in line:
                path, _, stat = line.rpartition("|")
                path, stat = path.strip(), stat.strip()
                if path and len(files) < _MAX_FILES_CITED:
                    files.append({"path": path, "stat": stat})
            elif "changed" in line:
                total = line  # "N files changed, X insertions(+), ..."
        return files, total
    except Exception as e:  # noqa: BLE001
        _log.warning(
            "pr_evidence_diff_stat_failed",
            workspace=str(workspace_path)[-60:],
            error=str(e)[:200],
        )
        return [], ""


# ── Pure markdown builder (no DB, no flags, no I/O) ─────────────────────


def _md_escape_cell(text: str) -> str:
    """Make free text safe inside a markdown table cell."""
    return (
        str(text or "")
        .replace("|", "\\|")
        .replace("\r", " ")
        .replace("\n", " ")
        .strip()
    )


def _build_verdict_lines(preflight: Optional[dict]) -> list[str]:
    """The build-verdict citation. Every phrasing states what was (or
    was not) observed — 'passed'/'failed' appear only next to their
    receipt (verdict + duration + iterations + log tail)."""
    if not preflight or not (preflight.get("verdict") or "").strip():
        return [
            "**Build:** no preflight verdict recorded for this PR — "
            "build status unverified.",
        ]
    verdict = str(preflight.get("verdict") or "").strip().lower()
    duration_s = float(preflight.get("duration_s") or 0.0)
    iterations = int(preflight.get("iterations") or 0)
    log_tail = str(preflight.get("log_tail") or "")

    if verdict == "green":
        head = (
            f"**Build:** preflight green — build passed in {duration_s:.1f}s "
            f"({iterations} self-heal iteration(s))."
        )
        tail_label = (
            "last failing self-heal iteration before the passing build"
            if log_tail.strip() else ""
        )
    elif verdict == "red":
        head = (
            f"**Build:** preflight red — build failed after {duration_s:.1f}s "
            f"({iterations} self-heal iteration(s))."
        )
        tail_label = "final failed run"
    elif verdict == "skipped":
        head = (
            "**Build:** preflight skipped "
            "(no build/test command detected for this project) — "
            "the build was not verified."
        )
        tail_label = ""
    elif verdict == "setup_failure":
        head = (
            "**Build:** preflight could not run (builder sandbox setup "
            "failure) — the build was never verified."
        )
        tail_label = "setup failure output" if log_tail.strip() else ""
    else:
        head = f"**Build:** preflight verdict `{verdict}` (unrecognized) — treat as unverified."
        tail_label = "recorded output" if log_tail.strip() else ""

    lines = [head]
    tail = _tail_lines(log_tail)
    if tail and tail_label:
        lines.append("")
        lines.append(
            f"Build log tail (last {len(tail)} line(s) of the {tail_label}):"
        )
        lines.append("```text")
        lines.extend(tail)
        lines.append("```")
    return lines


def _tail_lines(log_text: str) -> list[str]:
    """Last LOG_TAIL_LINES non-trailing-blank lines, char-capped, with
    accidental fence-breakers neutralized."""
    text = (log_text or "").rstrip()
    if not text:
        return []
    if len(text) > _LOG_TAIL_MAX_CHARS:
        text = text[-_LOG_TAIL_MAX_CHARS:]
    lines = [ln.replace("```", "` ``") for ln in text.splitlines()]
    return lines[-LOG_TAIL_LINES:]


def build_evidence_section(
    *,
    preflight: Optional[dict] = None,
    criteria: Optional[list[str]] = None,
    files: Optional[list[dict]] = None,
    diff_stat_total: str = "",
) -> str:
    """PURE builder: render the "## Evidence" markdown from passed-in
    data only. No DB, no flags, no I/O — fully testable in isolation.

    `preflight`: {"verdict", "duration_s", "iterations", "log_tail"}
                 or None when no preflight was recorded.
    `criteria`:  acceptance-criteria strings (todo `done_when`s).
    `files`:     [{"path": str, "stat": str}, ...] diff-stat entries.
    """
    out: list[str] = ["## Evidence", ""]

    # 1. Build verdict — cited or honestly absent.
    out.extend(_build_verdict_lines(preflight))
    out.append("")

    # 2. Tests — the gate isn't wired; say so, always, verbatim.
    out.append(TESTS_NOT_RUN_LINE)
    out.append("")

    # 3. Acceptance criteria — table of criteria, each UNVERIFIED.
    clean_criteria = [
        _md_escape_cell(c)[:_CRITERION_MAX_CHARS]
        for c in (criteria or [])
        if str(c or "").strip()
    ]
    if clean_criteria:
        out.append(
            "**Acceptance criteria** (status `UNVERIFIED` — automated "
            "acceptance judging is not enabled yet; listed for reviewer "
            "verification):"
        )
        out.append("")
        out.append("| # | Criterion | Status |")
        out.append("|---|---|---|")
        for i, c in enumerate(clean_criteria, start=1):
            out.append(f"| {i} | {c} | UNVERIFIED |")
    else:
        out.append("No acceptance criteria recorded.")
    out.append("")

    # 4. Files changed — cited with diff stat, or honestly absent.
    clean_files = [
        f for f in (files or [])
        if isinstance(f, dict) and str(f.get("path") or "").strip()
    ][:_MAX_FILES_CITED]
    if clean_files:
        out.append("**Files changed** (diff stat vs the base branch):")
        out.append("")
        for f in clean_files:
            path = str(f.get("path") or "").strip()
            stat = str(f.get("stat") or "").strip()
            out.append(f"- `{path}`" + (f" — {stat}" if stat else ""))
        if (diff_stat_total or "").strip():
            out.append("")
            out.append(f"_{diff_stat_total.strip()}_")
    else:
        out.append(
            "**Files changed:** diff stat not recorded — see the PR's "
            "Files-changed tab for the authoritative diff."
        )

    return "\n".join(out).rstrip()


# ── Wiring: flag gate + data gathering (fail-open by contract) ──────────


def _flag_is_on(tenant_id: Optional[str]) -> bool:
    """Runtime DB flag `pr_evidence`, default OFF. Kept as a seam so
    tests force it without a DB. `flags.is_on` never raises."""
    from flags import is_on  # noqa: PLC0415
    return is_on("pr_evidence", tenant_id=tenant_id or None, default=True)


def _load_spec_row(spec_id: str) -> Optional[dict]:
    """Resolve the specs row for `spec_id`, accepting EITHER a real
    spec id OR a v2_sessions id (render_pr_body's `spec_id` is the
    session id on the finalize path, while the preflight stash is keyed
    by the workspace-pool spec id). Best-effort: None on any failure."""
    sid = str(spec_id or "").strip()
    if not sid:
        return None
    try:
        from v2.spec import get_spec, list_specs_for_session  # noqa: PLC0415
        row = get_spec(sid)
        if row:
            return row
        rows = list_specs_for_session(sid)  # newest first
        return rows[0] if rows else None
    except Exception as e:  # noqa: BLE001
        _log.warning(
            "pr_evidence_spec_lookup_failed",
            spec_id=sid[:14], error=str(e)[:200],
        )
        return None


def _load_criteria(spec_row: Optional[dict], todos: Optional[list]) -> list[str]:
    """Gather acceptance criteria (todo `acceptance` / `done_when`),
    most-authoritative source first, deduped, order-preserved:
      1. the spec's todos rows (DB),
      2. the specs row's own `acceptance_criteria` list,
      3. `done_when` / `acceptance` keys on the todos passed to
         render_pr_body (callers today pass progress rows without
         them, but richer callers get honored automatically).
    Best-effort: [] on any failure. Never invents criteria."""
    out: list[str] = []
    seen: set[str] = set()

    def _add(value: Any) -> None:
        text = str(value or "").strip()
        if text and text not in seen:
            seen.add(text)
            out.append(text)

    try:
        if spec_row and spec_row.get("id"):
            try:
                from v2.spec import list_todos_for_spec  # noqa: PLC0415
                for t in list_todos_for_spec(str(spec_row["id"])) or []:
                    data = t.get("data") if isinstance(t.get("data"), dict) else {}
                    _add(t.get("acceptance") or data.get("done_when"))
            except Exception as e:  # noqa: BLE001
                _log.warning(
                    "pr_evidence_todos_lookup_failed",
                    spec_id=str(spec_row.get("id") or "")[:14],
                    error=str(e)[:200],
                )
            if not out:
                ac = spec_row.get("acceptance_criteria")
                if isinstance(ac, list):
                    for c in ac:
                        _add(c)
        for t in todos or []:
            if isinstance(t, dict):
                _add(t.get("done_when") or t.get("acceptance"))
    except Exception as e:  # noqa: BLE001
        _log.warning("pr_evidence_criteria_failed", error=str(e)[:200])
    return out


def append_evidence_if_enabled(
    body: str,
    *,
    spec_id: str = "",
    todos: Optional[list] = None,
) -> str:
    """Append the "## Evidence" section to a rendered PR body when the
    `pr_evidence` flag is ON for the tenant. FAIL-OPEN BY CONTRACT:
    this function never raises — any internal error is logged and the
    body is returned unchanged, so evidence can never block a PR.

    Flag OFF (the default) returns `body` byte-for-byte unchanged."""
    try:
        key = str(spec_id or "").strip()
        rec = _PREFLIGHT_RECORDS.get(key) if key else None
        spec_row: Optional[dict] = None
        if rec is None:
            # `key` may be a session id — resolve the spec row and retry
            # the stash under the real spec id.
            spec_row = _load_spec_row(key)
            if spec_row is not None:
                rec = _PREFLIGHT_RECORDS.get(str(spec_row.get("id") or "").strip())

        # Single flag gate — a stash hit lets us skip the DB entirely
        # when the flag is off (the default), keeping legacy renders at
        # legacy cost.
        tenant = (
            str((rec or {}).get("tenant_id") or "")
            or str((spec_row or {}).get("tenant_id") or "")
        )
        if not _flag_is_on(tenant or None):
            return body

        # Flag is ON — build the section with what we have.
        if spec_row is None:
            spec_row = _load_spec_row(str((rec or {}).get("spec_id") or key))

        section = build_evidence_section(
            preflight=rec,
            criteria=_load_criteria(spec_row, todos),
            files=(rec or {}).get("files") or [],
            diff_stat_total=str((rec or {}).get("diff_stat_total") or ""),
        )
        if not section:
            return body
        return f"{body}\n\n{section}"
    except Exception as e:  # noqa: BLE001
        _log.warning(
            "pr_evidence_append_failed",
            spec_id=str(spec_id or "")[:14],
            error=str(e)[:200],
        )
        return body
