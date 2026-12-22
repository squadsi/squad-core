"""pr_lifecycle/verdict_block.py — the PR body's verdict block is re-rendered on every re-check.

The bug (squad-core M6, e2e PR #1): the PR opened before Squad's own build had run (final-no-wait defers the build
until after the PR exists), so its "## Evidence" section said

    **Build:** no preflight verdict recorded for this PR — build status unverified.
    Tests: NOT_RUN — test gate not enabled for this project

and it STILL said so after the build went green and the header flipped to "✅ Ready for review — build verified":
one PR, two contradicting verdicts. Every time the success gate rewrites the PR header (verified / CI red / red after
positive) the whole verdict block — the Build line, its log tail and the Tests line — is now rendered again from the
gate's persisted build record (`sg_build:<project_id>` on the spec: verdict, tests, test_command, at).

    refresh_block(body, build_rec)  PURE. Replace the verdict part of "## Evidence" (everything between the heading
                                    and the acceptance-criteria / files part). No record → body unchanged (never
                                    downgrade a block we cannot re-derive). No Evidence section → unchanged.
    verdict_lines(build_rec)        PURE. The Build + Tests lines for one record.
    refresh(body, pr_row)           I/O wiring used by success_gate._patch_pr_headers: finds the spec that owns the
                                    PR, its build record, then refresh_block. Never raises (body unchanged).
    resolve_now(spec_id)            Event-driven verified: called by final_no_wait.run_builds right after a GREEN
                                    build verdict was recorded — re-evaluates the gate at once instead of waiting
                                    for the next success_gate_sweep (cron, every 2 min, which stays the fallback).
"""
from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from typing import Any, Callable, Optional

from observability.logging import get_logger

_log = get_logger("pr_lifecycle.verdict_block")

TESTS_NOT_RUN_LINE = "Tests: NOT_RUN — test gate not enabled for this project"
_SECTION_RX = re.compile(
    r"(^## Evidence[ \t]*\n)([\s\S]*?)(?=^\*\*Acceptance criteria\*\*|^No acceptance criteria recorded\.|"
    r"^\*\*Files changed|<!-- sq:evidence:end -->|\Z)", re.M)
GREEN = ("green", "green_build", "tests_unavailable")
_RED = ("red", "red_tests")
_STATIC_RED = "red_static"


def _at(rec: dict) -> str:
    try:
        d = datetime.fromisoformat(str(rec.get("at") or ""))
        d = d.astimezone(timezone.utc) if d.tzinfo else d
        return d.strftime("%Y-%m-%d %H:%M UTC")
    except (TypeError, ValueError) as e:
        _log.debug("verdict_block.bad_time", error=type(e).__name__)
        return ""


def _cmd(rec: dict) -> str:
    c = str(rec.get("test_command") or "").strip().replace("`", "'")
    return f" (`{c[:160]}`)" if c else ""


def verdict_lines(build_rec: Optional[dict]) -> list[str]:
    """PURE. The Build line + the Tests line for a success-gate build record ([] = nothing recorded)."""
    rec = build_rec if isinstance(build_rec, dict) else {}
    v = str(rec.get("verdict") or "").strip().lower()
    if not v:
        return []
    when = _at(rec)
    at = f", recorded {when}" if when else ""
    if v in GREEN or v == _STATIC_RED:
        build = f"**Build:** green — Squad built the PR head in its builder{at}."
    elif v == "red_tests":
        build = f"**Build:** red — the PR head builds, but its tests fail in Squad's builder{at}."
    elif v == "red":
        build = f"**Build:** red — the PR head does not build in Squad's builder{at}."
    elif v == "skipped":
        build = "**Build:** skipped (no build/test command detected for this project) — the build was not verified."
    elif v in ("toggle_off",):
        build = "**Build:** Squad's build check is off for this project — the build was not verified."
    else:   # setup_failure / oom / timeout / anything new: it never ran to a verdict
        build = f"**Build:** could not run (`{v[:20]}`) — the build was never verified{at}."
    tests = str(rec.get("tests") or "").strip().lower()
    if v == "tests_unavailable":
        tline = "Tests: none run — the build passed but Squad found no tests it could run."
    elif tests == "green":
        tline = f"Tests: PASSED — Squad ran the project's tests{_cmd(rec)} on the PR head in its builder."
    elif tests in _RED or v == "red_tests":
        tline = f"Tests: FAILED — the project's tests{_cmd(rec)} fail on the PR head in Squad's builder."
    elif tests == "ci":
        tline = ("Tests: not run by Squad — the repository leaves its tests to CI, and this git host runs no CI."
                 if _local_host() else "Tests: left to the repository's CI.")
    else:
        tline = TESTS_NOT_RUN_LINE
    out = [build, "", tline]
    static = str(rec.get("static_summary") or "").strip()
    if static:                     # agent/ci/static_checks.py: the repo's own linters / type checkers
        out += ["", static]
    return out


def _local_host() -> bool:
    try:
        from githost import is_local  # noqa: PLC0415
        return is_local()
    except Exception as e:  # noqa: BLE001
        _log.debug("verdict_block.githost_failed", error=type(e).__name__)
        return False


def refresh_block(body: str, build_rec: Optional[dict]) -> str:
    """PURE. Re-render the whole verdict part of the PR body's "## Evidence" section from build_rec."""
    lines = verdict_lines(build_rec)
    text = body or ""
    if not lines or "## Evidence" not in text:
        return text
    fresh = "\n" + "\n".join(lines) + "\n\n"
    return _SECTION_RX.sub(lambda m: m.group(1) + fresh, text, count=1)


def _spec_analysis_for(url: str, fetch: Optional[Callable] = None) -> dict:
    if fetch is None:
        import db  # noqa: PLC0415

        def fetch(u):
            with db.get_cursor() as cur:
                cur.execute("SELECT analysis FROM specs WHERE analysis->'success_gate'->'prs' @> %s::jsonb "
                            "ORDER BY created_at DESC LIMIT 1", (json.dumps([{"url": u}]),))
                return cur.fetchone() or {}
    row = fetch(url) or {}
    an = row.get("analysis") if isinstance(row, dict) else None
    if isinstance(an, str):
        an = json.loads(an)
    return an if isinstance(an, dict) else {}


def build_rec_for(pr_row: dict, an: dict) -> Optional[dict]:
    """PURE. The sg_build record of the project that opened this PR (project id from the row or the gate's rows)."""
    url = str((pr_row or {}).get("url") or "")
    pid = str((pr_row or {}).get("project_id") or "")
    if not pid:
        for p in ((an.get("success_gate") or {}).get("prs") or []):
            if isinstance(p, dict) and str(p.get("url") or "") == url:
                pid = str(p.get("project_id") or "")
                break
    rec = an.get(f"sg_build:{pid}") if pid else None
    return rec if isinstance(rec, dict) else None


def refresh(body: str, pr_row: Any, *, fetch: Optional[Callable] = None) -> str:
    """The verdict block of one PR body, fresh from the spec's gate record. Never raises."""
    try:
        if "## Evidence" not in (body or "") or not isinstance(pr_row, dict) or not pr_row.get("url"):
            return body
        an = _spec_analysis_for(str(pr_row["url"]), fetch)
        return refresh_block(body, build_rec_for(pr_row, an))
    except Exception as e:  # noqa: BLE001 — a stale block is better than a failed header patch
        _log.warning("verdict_block.refresh_failed", error=type(e).__name__)
        return body


async def resolve_now(spec_id: str, *, get_spec: Optional[Callable] = None,
                      resolve: Optional[Callable] = None) -> Optional[str]:
    """Event-driven: re-evaluate a spec's success gate right after a green build verdict (the
    success_gate_sweep cron stays the fallback). Returns the new gate status, None when unchanged. Never raises."""
    try:
        if get_spec is None:
            from v2.spec import get_spec  # noqa: PLC0415
        from v2.orchestration import success_gate as sg  # noqa: PLC0415
        resolve = resolve or sg.resolve_spec
        spec = get_spec(spec_id) or {}
        an = sg._analysis(spec)
        if str((an.get("success_gate") or {}).get("status") or "") != "awaiting_ci":
            return None
        got = await resolve(spec)
        _log.info("verdict_block.resolved_now", spec_id=str(spec_id)[:16], status=str(got))
        return got
    except Exception as e:  # noqa: BLE001 — the sweep resolves it on its next tick
        _log.warning("verdict_block.resolve_now_failed", spec_id=str(spec_id)[:16], error=type(e).__name__)
        return None
