"""v2/orchestration/pr_ready_gate.py — a PR leaves draft ONLY when the success gate
passes (pr-ready-requires-gate, default on; Alex «بلش» 2026-11-16, fix #2 of the
funnel lessons).

The incident (Acme, out/forensic-squad-vs-manual-templates-2026-11-15.md):
every PR of the four funnel cases was flipped "ready for review" by the bot at PR
creation (spec_pipeline._open_pr_after_final_approval → mark_ready_for_review),
independent of the success gate, and a human merged each within 3-36 min while the
gate said blocked (repair_failed ×2, Jev false completion, reproduce "fix unproven")
or unverified (build check off, no CI). v1#96 shipped without its migration.

The rule (one place, PURE): a PR may be flipped ready only when
  * no hard blocker stands on the spec (repair_failed, Jev false completion, plan
    without structure, red/green not built, needs_migration, …),
  * reproduce_verify did not end "fix unproven",
  * and the gate is positive (verified / verified_done) — or, before the gate has
    run (PR just opened), the finalize sandbox build for that project is green.
Anything else keeps the PR a DRAFT: blocked, CI red, CI still running, unverified
(build check off / no CI), or "checks still pending". When the gate passes later
(CI turns green, a repair / re-run finalizes positive) the PR is flipped ready then
(success_gate._patch_pr_headers / finalize_gate → apply_after_gate).

A human can still merge a draft by hand (GitHub allows it after "ready" one click);
nothing here blocks people. What changes is honesty: the PR body gets a "why this
is still a draft" section per PR (what failed — command + last error lines from
Squad's own tool-call records — and the next action), and the result / project
cards name the blocker per PR in the reader's language (English source sentences
rendered once through the language layer).

Rollback: pr-ready-requires-gate off (env or feature_flags row) → the previous
behaviour (flip at PR creation unless the migration-integrity hold applies).
Never raises.
"""
from __future__ import annotations

import re
import sys
from typing import Any, Callable, Optional

from observability.logging import get_logger
from v2.orchestration import hold_no_chores as _nc

_log = get_logger("squadcode.pr_ready_gate")

_OFF = ("0", "off", "false", "no")

# hold kinds (besides the success-gate blocker kinds, which pass through as-is)
FIX_UNPROVEN = "fix_unproven"
CI_RED = "ci_red"
GATE_RED = "gate_red"     # Squad's own «ready» checks failed (success_gate.GATE_CHECKS)
AWAITING_CI = "awaiting_ci"
UNVERIFIED = "unverified"
BUILD_RED = "build_red"
CHECKS_PENDING = "checks_pending"
BLOCKED = "blocked"
JOURNEY_RUNNING = "journey_running"
JOURNEY_STALE_S = 90 * 60
# sq-merge-safety (owner 2026-11-25, acmev1#156 «✅ خلص — جاهز للدمج» at 04:03 while the journey had not run —
# the back end did not build —, the reproduction said red→red «the symptom STILL reproduces», and a whole entity had no
# migration): these are HARD holds — never information, never demoted by hold-info-only.
FIX_RED = "fix_red"                    # reproduce_verify red→red / green→red: the fix did not work (or broke it)
JOURNEY_NOT_RUN = "journey_not_run"    # journeys were planned but the local copy could not even start
JOURNEY_FAILED = "journey_failed"

SECTION_START = "<!-- sq:draft-hold:start -->"
SECTION_END = "<!-- sq:draft-hold:end -->"
_SECTION_RX = re.compile(re.escape(SECTION_START) + r"[\s\S]*?" + re.escape(SECTION_END) + r"\n?")
_PR_RE = re.compile(r"(?:github\.com|local:/)/([^/\s]+/[^/\s]+)/pull/(\d+)")   # + local://owner/repo/pull/N (githost.local)


def enabled(tenant_id: str = "") -> bool:
    """env > feature_flags row (tenant > global) > on."""
    try:
        return True
    except Exception as e:  # noqa: BLE001 — flag store down → the safe default (hold)
        _log.debug("pr_ready_gate.flag_read_failed", error=type(e).__name__)
        return True


def _an(spec_or_analysis: Any) -> dict:
    a = spec_or_analysis if isinstance(spec_or_analysis, dict) else {}
    if "analysis" in a and not any(str(k).startswith(("sg_", "success_gate")) for k in a):
        a = a.get("analysis") or {}
    if isinstance(a, str):
        import json  # noqa: PLC0415
        try:
            a = json.loads(a)
        except (ValueError, TypeError) as e:
            _log.debug("pr_ready_gate.analysis_parse_failed", error=type(e).__name__)
            a = {}
    return a if isinstance(a, dict) else {}


EVIDENCE_LINE = "verified by the local full-stack check (built from this PR)"


def _evidence_on() -> bool:
    """env > feature_flags row > on ("off" = rollback)."""
    try:
        return True
    except Exception as e:  # noqa: BLE001 — flag store down → the default
        _log.debug("pr_ready_gate.evidence_flag_read_failed", error=type(e).__name__)
        return True


def journey_build_proof(analysis: Any, pr_url: str) -> Optional[dict]:
    """sq-journey-complete (owner approved 2026-11-17): a journey check that BUILT this PR's
    repo (back / front / service) from the PR head AND passed ✅ is verified build evidence for
    that repo. → the journey record's built entry {repo, ref, sha, parts}, else None. ❌ /
    not_run / running never count, nor a repo the run did not build."""
    an = _an(analysis)
    jr = an.get("journey")
    if not isinstance(jr, dict) or jr.get("status") != "passed" or not pr_url:
        return None
    m = _PR_RE.search(str(pr_url))
    if not m:
        return None
    for b in jr.get("built") or []:
        if isinstance(b, dict) and str(b.get("repo") or "").lower() == m.group(1).lower() and b.get("parts"):
            return b if _evidence_on() else None
    return None


def hard_holds_on(tenant_id: str = "") -> bool:
    """ready-hard-holds (default on; "off" = the previous rule: red→red unseen, journey not_run never holds)."""
    return True


def fix_red(rv: Any) -> bool:
    """PURE. The reproduce receipt says the change did NOT fix the bug: the repro test ran on both sides and still
    fails after the change (red→red «symptom STILL reproduces»), or passed before and fails after (green→red). An
    infra red→red (the harness could not run the stack) and green→green («fix unproven») are not this."""
    if not isinstance(rv, dict) or str(rv.get("action") or "").strip().lower() != "repair":
        return False
    d = str(rv.get("detail") or "").lower()
    if "infra" in d or "harness" in d or "fix unproven" in d or "green->green" in d:
        return False
    return rv.get("new_passed") is False or "still reproduces" in d or "green->red" in d


def journeys_planned(jr: Any) -> bool:
    """PURE. The journey record carries a planned journey spec (at least one journey to walk)."""
    sp = (jr or {}).get("spec") if isinstance(jr, dict) else None
    return isinstance(sp, dict) and bool([j for j in sp.get("journeys") or [] if j])


def hard_rows(an: dict, existing: list) -> list:
    """PURE. The sq-merge-safety hard holds found on the analysis (fix_red, journey failed / not run)."""
    out: list = []
    kinds = {str((r or {}).get("kind") or "") for r in existing or [] if isinstance(r, dict)}
    rv = an.get("reproduce_verify")
    if fix_red(rv) and FIX_RED not in kinds:
        out.append({"kind": FIX_RED, "detail": str(rv.get("detail") or "")[:300],
                    "test_path": str(rv.get("test_path") or "")[:200]})
    jr = an.get("journey") if isinstance(an.get("journey"), dict) else {}
    st = str(jr.get("status") or "")
    if st == "failed" and JOURNEY_FAILED not in kinds:
        out.append({"kind": JOURNEY_FAILED, "detail": str(jr.get("reason") or "")[:300]})
    elif st == "not_run" and journeys_planned(jr) and JOURNEY_NOT_RUN not in kinds:
        out.append({"kind": JOURNEY_NOT_RUN, "detail": str(jr.get("reason") or "")[:300]})
    return out


def _pr_row(gate: dict, url: str) -> dict:
    for p in gate.get("prs") or []:
        if isinstance(p, dict) and str(p.get("url") or "") == url:
            return p
    return {}


# ── PURE: does a spec-level blocker belong to THIS pull request? ─────────────
def per_pr_blockers_on() -> bool:
    """pr-gate-per-pr-blockers (default on): a blocker recorded for ONE project
    (ref = proj_…, e.g. needs_migration of the .NET back end) holds only that
    project's PR. Off = every blocker holds every PR of the request (legacy).
    Example «Advisor» 2026-11-18: the stateless Python and Angular PRs were told
    "schema changed, migration missing" because v1API's blocker was spec-wide."""
    return True


def _own_gate_reasons(g: dict, others: int) -> bool:
    """The gate's 'blocked' reasons include more than the (other repos') blockers."""
    rs = [str(x) for x in (g.get("reasons") or [])]
    return len([x for x in rs if not x.startswith("blocker:")]) > 0 or len(rs) > others


def blocker_applies(b: Any, project_id: str) -> bool:
    """PURE. False only when the blocker names a DIFFERENT project than this PR's."""
    ref = str((b or {}).get("ref") or "") if isinstance(b, dict) else ""
    if not (project_id and ref.startswith("proj_")) or not per_pr_blockers_on():
        return True
    return ref == project_id


# ── PURE: why must this PR stay a draft? ─────────────────────────────────
def reasons(analysis: Any, *, pr_url: str = "", project_id: str = "") -> list:
    """PURE. Every reason the PR (pr_url, of project_id) must stay a draft, from the
    spec's analysis (success_gate record, sg_blocker:* keys, sg_build:*,
    reproduce_verify). [] = it may be flipped ready. the info-only
    kinds (journey still running, fix not proven) never hold a built, green PR."""
    return _split(analysis, all_reasons(analysis, pr_url=pr_url, project_id=project_id),
                  pr_url=pr_url, project_id=project_id)[0]


def info_kinds(analysis: Any, *, pr_url: str = "", project_id: str = "") -> list:
    """The information-only kinds on this PR (its one PR comment each): the info kinds the
    ready rule moved out of the hold, plus «tests could not run» on a green build."""
    from v2.orchestration import success_gate as sg  # noqa: PLC0415
    an = _an(analysis)
    rows = _split(an, all_reasons(an, pr_url=pr_url, project_id=project_id), pr_url=pr_url, project_id=project_id)[1]
    kinds = [str(r.get("kind") or "") for r in rows]
    g = an.get(sg.GATE_KEY) if isinstance(an.get(sg.GATE_KEY), dict) else {}
    row = _pr_row(g, pr_url) if pr_url else {}
    if str(row.get("sandbox") or "") == "tests_unavailable" and row.get("verdict") == "green":
        kinds.append("tests_unavailable")
    return list(dict.fromkeys(k for k in kinds if k))


def _split(analysis: Any, rows: list, *, pr_url: str = "", project_id: str = "") -> tuple:
    from v2.orchestration import ready_rules as _rr  # noqa: PLC0415 — sq-why-draft (Alex 2026-11-24)
    from v2.orchestration import success_gate as sg  # noqa: PLC0415
    an = _an(analysis)
    g = an.get(sg.GATE_KEY) if isinstance(an.get(sg.GATE_KEY), dict) else {}
    pid = project_id or str(_pr_row(g, pr_url).get("project_id") or "")
    build = str((sg.builds_of(an).get(pid) or {}).get("verdict") or "") if pid else ""
    row = _pr_row(g, pr_url) if (g and pr_url) else {}
    return _rr.split(rows, row=row or None, build=build, journey_proof=bool(journey_build_proof(an, pr_url)))


def all_reasons(analysis: Any, *, pr_url: str = "", project_id: str = "") -> list:
    """PURE. Every reason found on the PR, before the info-only split (see reasons())."""
    from v2.orchestration import hold_build_state as _hbs  # noqa: PLC0415 — hold-build-state
    from v2.orchestration import success_gate as sg  # noqa: PLC0415
    an = _an(analysis)
    out: list = []
    _g0 = an.get(sg.GATE_KEY) if isinstance(an.get(sg.GATE_KEY), dict) else {}
    _pid0 = project_id or str(_pr_row(_g0, pr_url).get("project_id") or "")
    _others = 0
    for b in sg.blockers_of(an):
        if not blocker_applies(b, _pid0):   # another repo's blocker
            _others += 1
            continue
        row = {"kind": str(b.get("kind") or BLOCKED), "ref": str(b.get("ref") or ""),
               "detail": str(b.get("detail") or "")[:300]}
        if isinstance(b.get("repair"), dict):
            row["repair"] = {k: b["repair"].get(k) for k in ("kind", "detail", "rounds", "max_rounds")}
        out.append(row)
    if hard_holds_on():     # red→red, journey failed / not run (planned) always hold
        out += hard_rows(an, out)
    rv = an.get("reproduce_verify")
    if isinstance(rv, dict) and (str(rv.get("action") or "") == "unproven"
                                 or "fix unproven" in str(rv.get("detail") or "")) \
            and not any(r["kind"] == "repro_unproven" for r in out):
        out.append({"kind": FIX_UNPROVEN, "detail": str(rv.get("detail") or "")[:300],
                    "test_path": str(rv.get("test_path") or "")[:200],
                    **({"exhausted": True, "tries": len(rv.get("tries") or [])} if rv.get("exhausted") else {})})
    jr = an.get("journey")
    if isinstance(jr, dict) and jr.get("status") == "running" and _fresh(jr.get("at")):
        out.append({"kind": JOURNEY_RUNNING})          # v2/journey: walked before ready
    g = an.get(sg.GATE_KEY) if isinstance(an.get(sg.GATE_KEY), dict) else {}
    pid = project_id or str(_pr_row(g, pr_url).get("project_id") or "")
    build = str((sg.builds_of(an).get(pid) or {}).get("verdict") or "") if pid else ""
    if "blocker:" + sg.BUILD_OOM in (g.get("reasons") or []):   # fix #8b (computed by the gate)
        out.append({"kind": sg.BUILD_OOM})
    if g:
        st = str(g.get("status") or "")
        row = _pr_row(g, pr_url) if pr_url else {}
        rv = str(row.get("verdict") or "")
        own_row = bool(rv) and sg.per_pr_ci() and (
            st in (sg.AWAITING_CI, sg.NO_CI)
            or (st == sg.BLOCKED and not out and _others and not _own_gate_reasons(g, _others)))
        if g.get("positive") is True and st in (sg.VERIFIED, sg.VERIFIED_DONE):
            pass
        elif own_row:
            # this PR's OWN row (its current head) decides — another repo
            # still waiting for CI / without CI never holds a PR whose CI passed.
            if rv == "green":
                pass
            elif rv == "red":
                checks = [c for f in g.get("failing") or [] if isinstance(f, dict)
                          and f.get("url") == pr_url for c in (f.get("checks") or [])]
                # Squad's own «ready» checks (repo tests, static checks, requested items, clean import) — not «CI»
                from v2.orchestration.gate_checks import GATE_CHECKS  # noqa: PLC0415
                own = bool(checks) and set(checks) <= set(GATE_CHECKS)
                out.append({"kind": GATE_RED if own else CI_RED, "checks": checks[:6]})
            elif rv == "pending":
                out.append({"kind": AWAITING_CI})
            elif journey_build_proof(an, pr_url):
                pass
            else:
                out.append({"kind": UNVERIFIED, "build": build or str(row.get("sandbox") or ""),
                            "ci_presence": row.get("ci_presence") or {}, **_hbs.of(an, pid)})
        elif st in (sg.CI_RED, sg.RED_AFTER_POSITIVE, sg.AUTOFIX_RUNNING):
            checks = [c for f in g.get("failing") or [] if isinstance(f, dict)
                      and (not pr_url or f.get("url") == pr_url) for c in (f.get("checks") or [])]
            out.append({"kind": CI_RED, "checks": checks[:6]})
        elif st == sg.AWAITING_CI:
            out.append({"kind": AWAITING_CI})
        elif st == sg.NO_CI and journey_build_proof(an, pr_url):
            pass          # the journey built this repo from the PR head and passed: verified build evidence
        elif st == sg.NO_CI:
            out.append({"kind": UNVERIFIED, "build": build or str(_pr_row(g, pr_url).get("sandbox") or ""),
                        "ci_presence": _pr_row(g, pr_url).get("ci_presence") or {}, **_hbs.of(an, pid)})
        elif st == sg.BLOCKED and not out and _others and not _own_gate_reasons(g, _others):
            out.append({"kind": UNVERIFIED, "build": build or str(_pr_row(g, pr_url).get("sandbox") or ""),
                        "ci_presence": _pr_row(g, pr_url).get("ci_presence") or {}, **_hbs.of(an, pid)})
        elif st == sg.BLOCKED and not out:
            out.append({"kind": BLOCKED, "detail": ", ".join(str(x) for x in (g.get("reasons") or []))[:300]})
        elif st and g.get("positive") is not True and not out:
            out.append({"kind": UNVERIFIED, "build": build})
    elif build not in ("green", "green_build"):
        # the gate has not run yet (PR just opened): only a green sandbox build is evidence
        out.append({"kind": BUILD_RED if build in ("red", "red_tests", "red_static") else CHECKS_PENDING,
                    "build": build})
    return out


def _fresh(at: Any, now: Optional[float] = None) -> bool:
    """A "running" journey record holds the draft only while it is younger than
    JOURNEY_STALE_S (a restart mid-run must never hold a PR forever)."""
    from datetime import datetime  # noqa: PLC0415
    try:
        import time  # noqa: PLC0415
        t = datetime.fromisoformat(str(at)).timestamp()
        return ((now or time.time()) - t) < JOURNEY_STALE_S
    except (TypeError, ValueError):
        _log.debug("journey.ignored", at="pr_ready_gate.py:151", error=sys.exc_info()[0].__name__)
        return False


def decide(analysis: Any, *, pr_url: str = "", project_id: str = "") -> dict:
    """PURE. {"ready": bool, "reasons": [...]} for one PR."""
    rs = reasons(analysis, pr_url=pr_url, project_id=project_id)
    return {"ready": not rs, "reasons": rs}


# ── PURE: plain-language English sentences (rendered once by the language layer) ──
_WHAT = {
    "repair_failed": "a step was judged incomplete and the automatic repair did not produce a better version",
    "jev_false_completion": "our check found a step reported as done without the requested change in the code",
    "plan_no_structured_plan": "a step ran without a structured plan",
    "redgreen_not_built": "the focused tests 'passed' on code that does not build, so they never tested the change",
    "repro_unproven": "the fix was never proven: reproducing the bug did not show it failing before and passing after",
    FIX_UNPROVEN: "the fix is unproven: the reproduction never showed the bug, so nothing proves the change fixes it",
    "needs_migration": "the change alters the database structure but its migration file is missing or incomplete",
    CI_RED: "the build/CI check failed",
    AWAITING_CI: "the build/CI check is still running",
    UNVERIFIED: "it could not be verified",
    BUILD_RED: "the build check failed",
    CHECKS_PENDING: "our checks have not finished yet",
    BLOCKED: "our checks found problems",
    "build_oom": "the build could not run: memory — Squad's build sandbox ran out of memory (also after a "
                 "retry with low-memory settings), so the build was never checked",
    "contract_mismatch": "the front end calls back-end routes that will fail",
    JOURNEY_RUNNING: "the user-journey check (a local copy of the product walked as the owner and as a visitor) "
                     "is still running",
    "journey_failed": "a user journey failed when walked on a local copy of the product",
    "visual_regression": "the screenshots of the changed pages show a high visual problem this change introduced",
    FIX_RED: "the reproduction test of the reported problem still fails after the change, so the fix did not work",
    JOURNEY_NOT_RUN: "the user-journey check could not run: the local copy of the product did not start",
}
_NEXT = {
    "repair_failed": "finish the missing part of that step (or ask Squad to redo the step with what you see), "
                     "then the checks run again",
    "jev_false_completion": "check that the step really does what was asked; if not, ask Squad to redo it and "
                            "say what is missing",
    "plan_no_structured_plan": "review the step's changes by hand before merging",
    "redgreen_not_built": "build the branch and run its tests before merging",
    "repro_unproven": "try the real page or endpoint on a test environment, or send Squad the exact error you see",
    FIX_UNPROVEN: "try the real page or endpoint on a test environment, or send Squad the exact error you see",
    "needs_migration": "add the missing migration (Squad's migration card says how) before merging",
    CI_RED: "fix the failing check; Squad marks the PR ready by itself once CI passes",
    AWAITING_CI: "wait for CI; Squad marks the PR ready by itself once it passes",
    UNVERIFIED: "build and test it yourself before merging, or turn the build check on for this workspace",
    BUILD_RED: "fix the build error before merging",
    CHECKS_PENDING: "wait for the final check; Squad marks the PR ready by itself when it passes",
    BLOCKED: "review the changes carefully before merging",
    "build_oom": "build it yourself before merging; this is a capacity limit on Squad's side, not an error in "
                 "your code",
    "contract_mismatch": "make each call match a route the back-end really serves (or add the missing route "
                         "in the same request), then the check runs again",
    JOURNEY_RUNNING: "wait for the journey table on this pull request; Squad marks it ready by itself when it passes",
    "journey_failed": "see the ❌ rows of the journey table on this pull request, then ask Squad to fix them",
    "visual_regression": "see the before/after screenshots and the 🔴 findings in the Visual check section of this pull "
                         "request, then ask Squad to fix them (or merge by hand if you accept the look)",
    FIX_RED: "do not merge yet; Squad works on the fix again and the reproduction runs again",
    JOURNEY_NOT_RUN: "do not merge yet; Squad makes the product start and walks the journeys again",
}
# checks that end by themselves: «wait …, it's marked ready by itself» — never the «next» while the owner must act
_AUTO = (JOURNEY_RUNNING, AWAITING_CI, CHECKS_PENDING)
# owner chat voice: the card speaks as «we» (one card said «الفريق رح يعلّم», the next «Squad رح يعلّم»)
_VOICE = (("Squad marks the PR ready by itself", "we mark the PR ready ourselves"),
          ("Squad marks it ready by itself", "we mark it ready ourselves"), ("ask Squad to", "ask us to"),
          ("send Squad", "send us"), ("Squad's ", "our "), ("Squad ran", "we ran"),
          ("a user journey failed when walked on a local copy of the product",
           "a user journey we tried on a local copy of the product failed"),
          ("on this pull request", "on the pull request"))


def facts_on() -> bool:
    """card-facts-consistent (default on; owner 2026-11-21, superagent#58 · v1API#461): one card never
    says two things that cannot both be true — «waiting for CI» names the PRs that wait, CI is not «build/CI»
    while the build check is off, «we mark it ready when it passes» only when nothing else holds it, and the
    owner card speaks as «we» (never «Squad» next to «the team»)."""
    return True


def by_owner_action(rs: Any) -> list:
    """The reasons with those the owner must act on first (their «next» wins over «wait, it ends by itself»)."""
    rs = [r for r in rs or [] if isinstance(r, dict)]
    return sorted(rs, key=lambda r: str(r.get("kind") or "") in _AUTO) if facts_on() else rs


def owner_voice(s: str) -> str:
    for a, b in _VOICE:
        s = s.replace(a, b)
    return s


def _unverified_why(r: dict) -> str:
    if _nc.on():     # Squad's own build only — no toggle, no CI branches
        return _nc.unverified_why(r, "en")
    b = str(r.get("build") or "")
    if (r.get("ci_presence") or {}).get("base"):   # fix #8a: "no automatic checks on branch X"
        from agent.ci import ci_presence as _cip  # noqa: PLC0415
        return _cip.unverified_en(r["ci_presence"], b)
    if b in ("toggle_off", "skipped", ""):
        return "it could not be verified: the build check is off for this workspace and the repository has no CI"
    if b in ("setup_failure", "tests_unavailable"):
        return "it could not be verified: our build sandbox could not set the project up and the repository has no CI"
    return f"it could not be verified (build check: {b}; no CI result)"


# sq-repro-gate: every bounded proof attempt ran (the reproduction with seeded data + a direct test
# of the changed code) and none showed the bug before the change → ONE honest line, no «what to do», no promise.
EXHAUSTED = {
    "en": "Squad could not prove the fix with a test: it tried to reproduce the bug and then tested the changed code "
          "directly, and neither showed the bug before the change",
    "ar": "تعذّر على Squad إثبات الإصلاح باختبار: حاول إعادة إنتاج الخلل ثم اختبر الشيفرة المعدّلة مباشرة، ولم يُظهر "
          "أيٌّ منهما الخلل قبل التعديل",
    "lev": "ما قدرنا نثبت الإصلاح باختبار: جرّبنا نعيد المشكلة وبعدين اختبرنا الكود المعدّل مباشرة، وولا واحد بيّن "
           "المشكلة قبل التعديل",
}


def _exhausted(r: Any) -> bool:
    return isinstance(r, dict) and str(r.get("kind") or "") == FIX_UNPROVEN and bool(r.get("exhausted"))


def _only_exhausted(rs: list) -> bool:
    own = [r for r in by_owner_action(rs) if str((r or {}).get("kind") or "") not in _AUTO]
    return bool(own) and all(_exhausted(r) for r in own)


def what_line(r: dict) -> str:
    k = str(r.get("kind") or "")
    if _exhausted(r):
        return EXHAUSTED["en"]
    if k == UNVERIFIED:
        return _unverified_why(r)
    if k == AWAITING_CI and facts_on():   # the repository's CI only — Squad's build check may be off
        from githost import is_local  # noqa: PLC0415 — a local git host has no CI (pytest #14853 run 2)
        return ("Squad's own build and checks of it are still running" if is_local()
                else "its CI checks on GitHub are still running")
    if k == CI_RED and list(r.get("checks") or []) == ["static checks"]:
        return "the repository's own static checks (linters / type checker) report new errors in this change"
    if k == CI_RED and r.get("checks"):
        return f"the build/CI check failed ({', '.join(r['checks'][:4])})"
    base = _WHAT.get(k) or f"our checks found a problem ({k})"
    pv = _verbatim()     # server errors / ids / calls in code spans
    if k in ("journey_failed", "visual_regression") and r.get("detail"):
        # sq-e2e r6: shortened at a sentence / clause end, never mid-word ("…(productId + productT")
        from v2.journey.verdict import clip as _clip  # noqa: PLC0415
        return f"{base} ({pv(_clip(str(r['detail']), 300))})"
    rep = r.get("repair") if isinstance(r.get("repair"), dict) else {}
    if k == "contract_mismatch" and r.get("detail"):   # call, file:line, missing / mismatched route
        return f"{base}: {pv(str(r['detail'])[:300])}"
    if k == "repair_failed" and rep.get("detail"):
        base += f" ({pv(str(rep['detail']).replace('❌', '').strip()[:140])})"
    return base


def _verbatim() -> Callable:
    """protect_detail when pr-text-verbatim-errors is on, else identity (never raises)."""
    try:
        from v2 import pr_text_verbatim as _pvt  # noqa: PLC0415
        if _pvt.enabled() and code_spans_on():   # an extension of hold-code-spans
            return _pvt.protect_detail
    except Exception as e:  # noqa: BLE001
        _log.debug("pr_ready_gate.verbatim_unavailable", error=type(e).__name__)
    return lambda x: x


# ── fusha3-squad: the fixed Modern Standard Arabic hold text — used when the
# language layer's rendering fails the verbatim post-check (an English start, a half-translated error,
# Arabic inside a code span). Every detail is shown only as its code spans, never as English prose.
_WHAT_MSA = {
    "repair_failed": "حُكم على خطوة بأنها غير مكتملة ولم ينتج الإصلاح التلقائي نسخة أفضل",
    "jev_false_completion": "وجد فحصنا خطوة وُصفت بأنها اكتملت دون أن يكون التعديل المطلوب في الشيفرة",
    "plan_no_structured_plan": "نُفِّذت خطوة دون خطة منظَّمة",
    "redgreen_not_built": "نجحت الاختبارات المركّزة على شيفرة لا تُبنى، فلم تختبر التعديل قط",
    "repro_unproven": "لم يثبت الإصلاح: لم تُظهر إعادة إنتاج الخلل فشله قبل التعديل ونجاحه بعده",
    FIX_UNPROVEN: "لم يثبت الإصلاح: لم تُظهر إعادة الإنتاج الخلل، فلا شيء يثبت أن التعديل يعالجه",
    "needs_migration": "يغيّر التعديل بنية قاعدة البيانات وملف الترحيل (migration) ناقص أو غير مكتمل",
    CI_RED: "فشل فحص البناء/التكامل المستمر (CI)",
    AWAITING_CI: "ما زال فحص البناء/التكامل المستمر (CI) قيد التشغيل",
    UNVERIFIED: "تعذّر التحقق منه: لم يُشغَّل فحص البناء ولا توجد فحوصات تلقائية تُثبت نجاحه",
    BUILD_RED: "فشل فحص البناء",
    CHECKS_PENDING: "لم تنتهِ فحوصاتنا بعد",
    BLOCKED: "وجدت فحوصاتنا مشكلات",
    "build_oom": "تعذّر تشغيل البناء: نفدت ذاكرة بيئة البناء لدى Squad حتى بعد إعادة المحاولة، فلم يُفحص البناء",
    "contract_mismatch": "تستدعي الواجهة الأمامية مسارات في الواجهة الخلفية ستفشل",
    JOURNEY_RUNNING: "ما زال فحص مسارات المستخدم (نسخة محلية من المنتج تُجرَّب بصفة المالك والزائر) قيد التشغيل",
    "journey_failed": "فشل أحد مسارات المستخدم عند تجربته على نسخة محلية من المنتج",
    "visual_regression": "تُظهر لقطات الصفحات المعدّلة مشكلة بصرية جسيمة أدخلها هذا التعديل",
    FIX_RED: "ما زال اختبار إعادة إنتاج المشكلة المُبلَّغ عنها يفشل بعد التعديل، فالإصلاح لم ينجح",
    JOURNEY_NOT_RUN: "تعذّر تشغيل فحص مسارات المستخدم: لم تعمل النسخة المحلية من المنتج",
}
_NEXT_MSA = {
    "repair_failed": "أكمل الجزء الناقص من تلك الخطوة (أو اطلب من Squad إعادتها مع وصف ما تراه)، ثم تُعاد الفحوصات",
    "jev_false_completion": "تحقّق من أن الخطوة تؤدي المطلوب فعلًا؛ وإن لم تفعل فاطلب من Squad إعادتها مع ذكر الناقص",
    "plan_no_structured_plan": "راجع تعديلات الخطوة يدويًا قبل الدمج",
    "redgreen_not_built": "ابنِ الفرع وشغّل اختباراته قبل الدمج",
    "repro_unproven": "جرّب الصفحة أو نقطة النهاية الحقيقية في بيئة اختبار، أو أرسل إلى Squad الخطأ كما يظهر لك",
    FIX_UNPROVEN: "جرّب الصفحة أو نقطة النهاية الحقيقية في بيئة اختبار، أو أرسل إلى Squad الخطأ كما يظهر لك",
    "needs_migration": "أضف ملف الترحيل الناقص (تشرح بطاقة الترحيل من Squad الطريقة) قبل الدمج",
    CI_RED: "أصلح الفحص الفاشل؛ يجعل Squad طلب الدمج جاهزًا للمراجعة تلقائيًا عند نجاح CI",
    AWAITING_CI: "انتظر نتيجة CI؛ يجعل Squad طلب الدمج جاهزًا للمراجعة تلقائيًا عند نجاحه",
    UNVERIFIED: "ابنِه واختبره بنفسك قبل الدمج، أو فعّل فحص البناء لمساحة العمل هذه",
    BUILD_RED: "أصلح خطأ البناء قبل الدمج",
    CHECKS_PENDING: "انتظر الفحص الأخير؛ يجعل Squad طلب الدمج جاهزًا للمراجعة تلقائيًا عند نجاحه",
    BLOCKED: "راجع التعديلات بعناية قبل الدمج",
    "build_oom": "ابنِه بنفسك قبل الدمج؛ هذا حدّ في سعة Squad وليس خطأ في شيفرتك",
    "contract_mismatch": "اجعل كل استدعاء مطابقًا لمسار تقدّمه الواجهة الخلفية فعلًا (أو أضف المسار الناقص في الطلب "
                         "نفسه)، ثم يُعاد الفحص",
    JOURNEY_RUNNING: "انتظر جدول المسارات على طلب الدمج هذا؛ يجعله Squad جاهزًا للمراجعة تلقائيًا عند نجاحه",
    "journey_failed": "راجع الصفوف التي تحمل ❌ في جدول المسارات على طلب الدمج هذا، ثم اطلب من Squad إصلاحها",
    "visual_regression": "راجع لقطات «قبل/بعد» والملاحظات 🔴 في قسم الفحص البصري من طلب الدمج هذا، ثم اطلب من Squad "
                         "إصلاحها (أو ادمجه يدويًا إن قبلت الشكل)",
    FIX_RED: "لا تدمجه بعد؛ يعمل Squad على الإصلاح مجددًا ثم يُعاد اختبار إعادة الإنتاج",
    JOURNEY_NOT_RUN: "لا تدمجه بعد؛ يجعل Squad المنتج يعمل ثم يعيد تجربة المسارات",
}


def _spans_only(detail: str) -> str:
    """The code spans of a protected detail, joined — no English prose (MSA fallback)."""
    from v2 import pr_text_verbatim as _pvt  # noqa: PLC0415
    sp = _pvt.spans(_pvt.protect_detail(detail))
    return " — ".join(f"`{x}`" for x in sp[:6])


def _what_msa(r: dict) -> str:
    k = str(r.get("kind") or "")
    if _exhausted(r):
        return EXHAUSTED["ar"]
    base = _WHAT_MSA.get(k) or f"وجدت فحوصاتنا مشكلة (`{k}`)"
    if k == AWAITING_CI and facts_on():
        base = "ما زالت فحوصات CI على GitHub قيد التشغيل"
    if k == UNVERIFIED and _nc.on():
        base = _nc.unverified_why(r, "ar")
    elif k == UNVERIFIED and (r.get("ci_presence") or {}).get("base"):
        base += f" على الفرع `{r['ci_presence']['base']}`"
    if k == CI_RED and r.get("checks"):
        base += " (" + "، ".join(f"`{c}`" for c in r["checks"][:4]) + ")"
    rep = r.get("repair") if isinstance(r.get("repair"), dict) else {}
    det = str(r.get("detail") or "") if k in ("journey_failed", "visual_regression", "contract_mismatch") \
        else (str(rep.get("detail") or "").replace("❌", "").strip() if k == "repair_failed" else "")
    sp = _spans_only(det[:300]) if det else ""
    return base + (f" ({sp})" if sp else "")


def sentences_msa(pr_url: str, rs: list, failed: Optional[dict] = None) -> list:
    """PURE. The hold sentences in fixed Modern Standard Arabic; PR ref, errors and commands verbatim
    in code spans."""
    if not rs:
        return []
    whats: list = []
    for r in rs:
        w = _what_msa(r)
        if w not in whats:
            whats.append(w)
    out = [f"يبقى طلب الدمج `{pr_ref(pr_url)}` مسودةً، " + ("والأسباب: " if len(whats) > 1 else "والسبب: ")
           + "؛ ".join(whats[:3]) + "."]
    if not any(str(r.get("kind") or "").startswith(("journey", "contract")) for r in rs) and failed \
            and failed.get("cmd") and not no_raw_commands():
        out.append(f"ما فشل: `{str(failed['cmd'])[:200]}`.")
    if _only_exhausted(rs):
        return out
    nk = next((str(r.get("kind") or "") for r in by_owner_action(rs) if str(r.get("kind") or "") in _NEXT_MSA), BLOCKED)
    out.append(f"الخطوة التالية: {_nc.squad_next(nk, 'ar') if _nc.on() and nk not in _AUTO else _NEXT_MSA[nk]}.")
    return out


def next_line(rs: list) -> str:
    for r in by_owner_action(rs):
        if _nc.on() and str(r.get("kind") or "") not in _AUTO:   # what Squad does
            return _nc.squad_next(str(r.get("kind") or ""), "en")
        if str(r.get("kind") or "") == UNVERIFIED and (r.get("ci_presence") or {}).get("base"):
            from agent.ci import ci_presence as _cip  # noqa: PLC0415 — no CI on this base: say what to do
            return _cip.next_en(r["ci_presence"])
        n = _NEXT.get(str(r.get("kind") or ""))
        if n:
            return n
    return _NEXT[BLOCKED]


def pr_ref(url: str) -> str:
    m = _PR_RE.search(str(url or ""))
    return f"{m.group(1).split('/')[-1]}#{m.group(2)}" if m else str(url or "this pull request")


# sq-e2e r5 (acmeapp#135): the Arabic hold came back with "acmeapp#135" as "أكاديميا آب#135" and
# "GET /v1/funnels/{funnelId:int}/structure" as "{funnelId:دولي}" — names and calls are code, not prose:
# inline-code spans the language layer keeps verbatim.
_CODE_TOKEN = re.compile(r"\b(?:GET|POST|PUT|PATCH|DELETE|HEAD|OPTIONS) /\S+|(?<![\w`])[\w.-]+#\d+\b")
_TRAIL = ".,;:)"


def code_spans_on() -> bool:
    return True


def _span(m: "re.Match") -> str:
    t = m.group(0)
    core = t.rstrip(_TRAIL)
    return "`" + core + "`" + t[len(core):]


def code_spans(s: str) -> str:
    """PURE. Wrap API calls ("GET /path") and PR refs ("repo#12") outside existing `code` in backticks."""
    parts = str(s or "").split("`")
    for i in range(0, len(parts), 2):
        parts[i] = _CODE_TOKEN.sub(_span, parts[i])
    return "`".join(parts)


def sentences(pr_url: str, rs: list, failed: Optional[dict] = None) -> list:
    """PURE. English full sentences for one held PR: headline, what failed, next."""
    if not rs:
        return []
    if code_spans_on():
        return [code_spans(x) for x in _sentences(pr_url, rs, failed)]
    return _sentences(pr_url, rs, failed)


def _sentences(pr_url: str, rs: list, failed: Optional[dict] = None) -> list:
    if not rs:
        return []
    whats = []
    for r in rs:
        w = what_line(r)
        if w not in whats:
            whats.append(w)
    out = [f"Pull request {pr_ref(pr_url)} stays a draft because {'; '.join(whats[:3])}."]
    # sq-e2e-followalong: a journey / contract hold already names what failed; the newest failing bash
    # call of the executor (acmeapp#135: a local tsc run on the sandbox's toolchain) is unrelated
    # to it and misled the reader.
    if any(str(r.get("kind") or "").startswith(("journey", "contract")) for r in rs or []):
        failed = None
    if failed and no_raw_commands():   # a plain cause, never the command
        # only a build / CI hold is explained by a failed command; a migration or "unverified" hold is not
        # (2026-11-18: an executor's mid-run tsc error was shown under "migration missing")
        cause = plain_cause(failed) if any(_explained_by_a_command(str(r.get("kind") or ""))
                                           for r in rs or []) else ""
        if cause:
            out.append(f"What failed: {cause}.")
    elif failed and failed.get("cmd"):
        tail = " / ".join(str(x) for x in (failed.get("lines") or [])[:3]).rstrip(". ")
        out.append(f"What failed: `{failed['cmd']}`" + (f" — {tail}" if tail else "") + ".")
    if not _only_exhausted(rs):
        out.append(f"Next: {next_line(rs)}.")
    return out


def body_section(pr_url: str, rs: list, failed: Optional[dict] = None, translated: str = "", lang: str = "") -> str:
    """PURE. The PR-body block (markers make it replaceable / removable). lang 'ar' / 'en' on:
    wholly in that language (heading, why, what to do, footnote); otherwise the legacy English block + translation."""
    from v2 import pr_chrome_lang as _pcl  # noqa: PLC0415
    lg = _pcl.base(lang)
    if lg in ("ar", "en") and _pcl.enabled():
        hl = hold_lines(pr_url, rs, failed, lg)
        if not hl:
            return ""
        lines = [SECTION_START, _pcl.HOLD_HEADING[lg], ""] + [f"- {x}" for x in hl]
        lines += ["", _pcl.HOLD_FOOT[lg], SECTION_END]
        return "\n".join(lines) + "\n"
    s = sentences(pr_url, rs, failed)
    if not s:
        return ""
    lines = [SECTION_START, _pcl.HOLD_HEADING["en"], ""]
    lines += [f"- {x}" for x in s]
    lines += ["", _pcl.HOLD_FOOT["en"]]
    if translated:
        lines += ["", translated]
    lines.append(SECTION_END)
    return "\n".join(lines) + "\n"


# ── sq-pr-hold-text (owner 2026-11-21): the hold says plainly WHY and WHAT TO DO, in the PR's language ──
# «لا يوجد دليل على أنّ الكود يُبنى: فحص البناء في Squad معطّل لهذا المشروع ولا يوجد CI. لإخراجه من المسودة: فعّل
# فحص البناء أو أضف CI، أو ابنِه واختبره يدويًا ثم حوّله إلى جاهز.» Fixed text (no model), errors / ids in code spans.
def _build_off(b: str) -> bool:
    return b in ("toggle_off", "skipped", "")


def _unverified_plain(r: dict, lg: str) -> tuple:
    """PURE. (why, what to do) of an 'unverified' hold in lg ('ar' MSA / 'en')."""
    if _nc.on():     # pr-hold-no-chores
        return _nc.unverified_why(r, lg)[:1].upper() + _nc.unverified_why(r, lg)[1:], _nc.squad_next(UNVERIFIED, lg)
    b = str(r.get("build") or "")
    p = r.get("ci_presence") or {}
    nob = isinstance(p, dict) and p.get("state") == "not_on_base" and bool(p.get("base"))
    ar = lg == "ar"
    if _build_off(b):
        bp = "فحص البناء في Squad معطّل لهذا المشروع" if ar else "Squad's build check is off for this project"
    elif b in ("setup_failure", "tests_unavailable"):
        bp = "لم تستطع بيئة البناء في Squad تجهيز المشروع" if ar else "Squad's build sandbox could not set the project up"
    else:
        bp = (f"انتهى فحص البناء في Squad بالنتيجة \x60{b}\x60" if ar else f"Squad's build check ended as \x60{b}\x60")
    if nob:
        br = [str(x) for x in (p.get("branches") or [])][:5]
        if ar:
            cp = (f"، وCI المستودع لا يعمل على طلبات الدمج إلى الفرع \x60{p['base']}\x60"
                  + (" (يعمل فقط على: " + "، ".join(f"\x60{x}\x60" for x in br) + ")" if br else ""))
            ci_do = f"اجعل CI المستودع يعمل على طلبات الدمج إلى \x60{p['base']}\x60"
        else:
            cp = (f", and the repository's CI does not run for pull requests into \x60{p['base']}\x60"
                  + (" (it only runs for " + ", ".join(f"\x60{x}\x60" for x in br) + ")" if br else ""))
            ci_do = f"make the repository's CI also run for pull requests into \x60{p['base']}\x60"
    else:
        cp = " ولا يوجد CI" if ar else " and there is no CI"
        ci_do = "أضف CI" if ar else "add CI"
    if ar:
        why = "لا يوجد دليل على أنّ الكود يُبنى: " + bp + cp
        do = ("فعّل فحص البناء أو " if _build_off(b) else "") + ci_do + "، أو ابنِه واختبره يدويًا ثم حوّله إلى جاهز"
    else:
        why = "There is no proof the code builds: " + bp + cp
        do = (("turn on the build check or " if _build_off(b) else "") + ci_do
              + ", or build and test it by hand, then mark it ready for review")
    return why, do


def hold_lines(pr_url: str, rs: list, failed: Optional[dict] = None, lang: str = "en") -> list:
    """PURE. The hold bullets in lang ('ar' MSA / 'en'): one plain «why» per reason, then «what to do» to take the PR
    out of draft."""
    if not rs:
        return []
    ar = str(lang or "").lower().startswith("ar")
    whys: list = []
    dos: list = []
    for r in by_owner_action(rs):
        k = str(r.get("kind") or "")
        if k == UNVERIFIED:
            w, d = _unverified_plain(r, "ar" if ar else "en")
        elif ar:
            w, d = _what_msa(r), _NEXT_MSA.get(k) or _NEXT_MSA[BLOCKED]
        else:
            w = what_line(r)
            w = w[:1].upper() + w[1:]
            d = _NEXT.get(k) or _NEXT[BLOCKED]
        if _nc.on() and k not in _AUTO:      # what Squad does, never a chore
            d = _nc.squad_next(k, "ar" if ar else "en")
        if _exhausted(r):                    # the why is the whole, honest line
            d = ""
        if w not in whys:
            whys.append(w)
        if d and d not in dos and not (k in _AUTO and dos and facts_on()):   # «wait, it's ready by itself» is untrue
            dos.append(d)                                                     # while the owner must still act
    out = [w.rstrip(".") + "." for w in whys[:3]]
    if not any(str(r.get("kind") or "").startswith(("journey", "contract")) for r in rs) and failed:
        if no_raw_commands():
            cause = plain_cause(failed) if any(_explained_by_a_command(str(r.get("kind") or "")) for r in rs) else ""
            if cause and not ar:
                out.append(f"What failed: {cause}.")
        elif failed.get("cmd"):
            out.append((f"ما فشل: \x60{str(failed['cmd'])[:200]}\x60." if ar else f"What failed: \x60{failed['cmd']}\x60."))
    lead = _nc.prefix(ar) if _nc.on() else ("لإخراجه من المسودة: " if ar else "To take it out of draft: ")
    if dos:
        out.append(lead + ("؛ " if ar else "; ").join(dos[:3]) + ".")
    if code_spans_on():
        out = [code_spans(x) for x in out]
    return out


def with_section(body: str, section: str) -> str:
    """PURE. Put (or replace / remove when section == '') the hold section right after
    the first header line of a PR body."""
    b = _SECTION_RX.sub("", body or "")
    if not section:
        return b
    lines = b.split("\n")
    at = 1 if lines and lines[0].startswith(">") else 0
    return "\n".join(lines[:at] + ([""] if at else []) + [section.rstrip("\n")] + lines[at:])


# ── sq-card-1121: the owner card's hold bullet in fixed Levantine (the model rendered the same
# English sentence once «بضلّ مسودة … الفريق رح يعلّم» and once «بضل Draft لأنو user journey …»)
_WHAT_LEV = {
    "repair_failed": "خطوة انحكم عليها إنها ناقصة والإصلاح التلقائي ما طلّع نسخة أحسن",
    "jev_false_completion": "فحصنا لقى خطوة انعلنت خالصة بدون التعديل المطلوب بالكود",
    "plan_no_structured_plan": "خطوة اشتغلت بدون خطة مرتّبة",
    "redgreen_not_built": "الاختبارات المركّزة نجحت على كود ما بيبني، فما اختبرت التعديل أصلاً",
    "repro_unproven": "الإصلاح ما انثبت: إعادة المشكلة ما بيّنت إنها كانت فاشلة قبل وصارت ناجحة بعد",
    FIX_UNPROVEN: "الإصلاح ما انثبت: إعادة المشكلة ما بيّنت الخلل، فما في شي بيثبت إنه التعديل بيحلّه",
    "needs_migration": "التعديل بيغيّر بنية قاعدة البيانات وملف تغيير قاعدة البيانات ناقص",
    CI_RED: "فحص الـ CI فشل",
    AWAITING_CI: "فحوصات الـ CI على GitHub لسّا شغّالة",
    BUILD_RED: "فحص البناء فشل",
    CHECKS_PENDING: "فحوصاتنا لسّا ما خلصت",
    BLOCKED: "فحوصاتنا لقت مشاكل",
    "build_oom": "البناء ما قدر يشتغل: الذاكرة ما كفّت عنا حتى بعد إعادة المحاولة، فما انفحص البناء",
    "contract_mismatch": "الواجهة الأمامية بتنادي على مسارات بالواجهة الخلفية رح تفشل",
    JOURNEY_RUNNING: "تجربة رحلة المستخدم على نسخة محلية لسّا شغّالة",
    "journey_failed": "رحلة مستخدم جرّبناها على نسخة محلية من المنتج فشلت",
    "visual_regression": "لقطات الصفحات يلّي تغيّرت بتبيّن مشكلة شكل كبيرة جابها هالتعديل",
    FIX_RED: "اختبار المشكلة يلّي بلّغت عنها لسّا بيفشل بعد التعديل، يعني الإصلاح ما زبط",
    JOURNEY_NOT_RUN: "ما قدرنا نجرّب رحلة المستخدم لأنه النسخة المحلية من المنتج ما اشتغلت",
}
_NEXT_LEV = {
    "repair_failed": "كمّل الجزء الناقص من هالخطوة (أو اطلب منا نعيدها مع يلّي بتشوفه)، وبعدها الفحوصات بتنعاد",
    "jev_false_completion": "تأكّد إنه الخطوة بتعمل المطلوب فعلاً؛ وإذا لأ اطلب منا نعيدها وقلّنا شو ناقص",
    "plan_no_structured_plan": "راجع تعديلات الخطوة بإيدك قبل الدمج",
    "redgreen_not_built": "ابني الفرع وشغّل اختباراته قبل الدمج",
    "repro_unproven": "جرّب الصفحة أو الـ API الحقيقي على بيئة تجريبية، أو ابعتلنا الخطأ متل ما بيطلعلك",
    FIX_UNPROVEN: "جرّب الصفحة أو الـ API الحقيقي على بيئة تجريبية، أو ابعتلنا الخطأ متل ما بيطلعلك",
    "needs_migration": "ضيف ملف تغيير قاعدة البيانات الناقص قبل الدمج (بطاقة ملف التغيير بتشرح كيف)",
    CI_RED: "صلّح الفحص الفاشل؛ ومنعلّم طلب الدمج جاهز لحالنا لما ينجح الـ CI",
    AWAITING_CI: "استنّى الـ CI؛ ومنعلّمه جاهز لحالنا لما ينجح",
    UNVERIFIED: "ابنيه وجرّبه بنفسك قبل الدمج، أو شغّل فحص البناء لهالمساحة",
    BUILD_RED: "صلّح خطأ البناء قبل الدمج",
    CHECKS_PENDING: "استنّى الفحص الأخير؛ ومنعلّمه جاهز لحالنا لما ينجح",
    BLOCKED: "راجع التعديلات منيح قبل الدمج",
    "build_oom": "ابنيه بنفسك قبل الدمج؛ هاد حدّ بقدرتنا مش خطأ بكودك",
    "contract_mismatch": "خلّي كل نداء يطابق مسار موجود فعلاً بالواجهة الخلفية (أو ضيف المسار الناقص بنفس الطلب)، "
                         "وبعدها الفحص بينعاد",
    JOURNEY_RUNNING: "استنّى جدول الرحلات على طلب الدمج؛ ومنعلّمه جاهز لحالنا لما ينجح",
    "journey_failed": "شوف صفوف الـ ❌ بجدول الرحلات على طلب الدمج، وبعدين اطلب منا نصلّحها",
    "visual_regression": "شوف لقطات «قبل/بعد» وملاحظات 🔴 بقسم الفحص البصري على طلب الدمج، وبعدين اطلب منا نصلّحها "
                         "(أو ادمجه بإيدك إذا الشكل عاجبك)",
    FIX_RED: "لا تدمجه هلّق؛ رح نشتغل عالإصلاح مرّة تانية ونعيد الاختبار",
    JOURNEY_NOT_RUN: "لا تدمجه هلّق؛ رح نخلّي المنتج يشتغل ونرجع نجرّب الرحلات",
}


def owner_line_lev(pr_url: str, rs: list) -> str:
    """PURE. One held PR's owner-card bullet in fixed Levantine; '' when a reason has no fixed text (→ the model)."""
    from agent.ci import ci_presence as _cip  # noqa: PLC0415
    whats: list = []
    nxt = ""
    for r in by_owner_action(rs):
        k = str(r.get("kind") or "")
        p = r.get("ci_presence") or {}
        if k == UNVERIFIED and _nc.on():
            w, n = _nc.unverified_why(r, "lev"), _nc.squad_next(UNVERIFIED, "lev")
        elif k == UNVERIFIED:
            w = "ما تأكدنا إنه بيبني: " + _cip.build_part_ar(str(r.get("build") or "")) + "، و" + _cip.no_checks_ar(p)
            n = ((f"خلّي الـ CI بالريبو يشتغل كمان على طلبات الدمج لـ `{p['base']}`، أو شغّل فحص البناء لهالمساحة؛ "
                  "ولحد ما يشتغل واحد منهم ابنيه وجرّبه بإيدك قبل الدمج") if _cip.not_on_base(p) else _NEXT_LEV[UNVERIFIED])
        elif _exhausted(r):
            w, n = EXHAUSTED["lev"], ""
        elif k in _WHAT_LEV:
            w, n = _WHAT_LEV[k], (_nc.squad_next(k, "lev") if _nc.on() and k not in _AUTO else _NEXT_LEV[k])
            if k == CI_RED and r.get("checks"):
                w += " (" + "، ".join(f"`{c}`" for c in r["checks"][:4]) + ")"
            if k == "contract_mismatch" and r.get("detail"):
                sp = _spans_only(str(r["detail"])[:300])
                w += f" ({sp})" if sp else ""
        else:
            return ""
        if w not in whats:
            whats.append(w)
        nxt = nxt or n
    if not whats:
        return ""
    out = f"طلب الدمج `{pr_ref(pr_url)}` بضلّ مسودة لأنّ " + "؛ ".join(whats[:3]) + (f". الخطوة الجاية: {nxt}." if nxt else ".")
    return code_spans(out) if code_spans_on() else out


def card_bullets(holds: Optional[list], lang: str = "en") -> list:
    """Result-card bullets (one sentence group per held PR). English source; an Arabic
    reader gets slots that card_truth.finish renders once through the language layer;
    other languages are translated by the outbound layer."""
    out: list = []
    try:
        from v2 import card_sentences as _cs  # noqa: PLC0415
        slot = (str(lang or "").lower().startswith("ar") and True)
        for h in holds or []:
            if not isinstance(h, dict) or h.get("ready"):
                continue
            rs = h.get("reasons") or []
            if facts_on():   # the journey line / PR table carry the ❌ detail; the owner bullet says why + next
                rs = [dict(r, detail="") if isinstance(r, dict) and r.get("kind") in ("journey_failed", "visual_regression")
                      else r for r in rs]
            txt = " ".join(sentences(str(h.get("url") or ""), rs, h.get("failed")))
            txt = owner_voice(txt) if facts_on() else txt
            if txt and slot:   # fixed Levantine / MSA for this exact sentence (fixed_sentences)
                from v2 import fixed_sentences as _fx  # noqa: PLC0415
                _fx.remember(txt, {"levantine": owner_line_lev(str(h.get("url") or ""), rs),
                                   "msa": " ".join(sentences_msa(str(h.get("url") or ""), rs))})
            if txt:
                out.append(_cs.slot(txt) if slot else txt)
    except Exception as e:  # noqa: BLE001
        _log.warning("pr_ready_gate.card_bullets_failed", error=type(e).__name__)
    return out


# ── PURE: a failed tool call as a plain cause ─────
# Example «Advisor» 2026-11-18: owner cards showed raw shell / python heredocs
# ("python3 - <<'E' …", "cd /; git log …| tail -100") and the language layer
# translated them ("git سجل", "ذيل"); the "failures" were a successful dotnet build
# ("0 Error(s)") and a CSS line (var(--mdc-theme-error)). Owner cards now carry a
# plain cause only; a failure needs a STRONG signal.
_STRONG_FAIL_RX = re.compile(
    r"\berror\s+(?:CS|TS|MSB|NU|NG|BC)\d{3,5}\b|\bBuild FAILED\b|\bnpm ERR!|\bERR_PNPM_|"
    r"Traceback \(most recent call last\)|\bexit(?:ed)? (?:code|status) [1-9]\d*|"
    r"\b[1-9]\d* (?:errors?|failed|failures?|failing)\b|^FAILED\b|^E\s{2,}\w|\bERROR in\b|"
    r"\bfatal:|\bSyntaxError\b|\bModuleNotFoundError\b|\bcommand not found\b", re.I | re.M)
_BUILD_RX = re.compile(r"\b(?:dotnet|msbuild|tsc|ng build|npm run build|vite build|webpack|gradle|mvn|"
                       r"error (?:CS|TS|MSB|NG)\d+|Build FAILED)\b", re.I)
_TEST_RX = re.compile(r"\b(?:pytest|jest|vitest|karma|dotnet test|npm test|go test|[1-9]\d* failed|"
                      r"FAILED tests?|failing)\b", re.I)


def _explained_by_a_command(kind: str) -> bool:
    """A build / test / CI hold (build_red, ci_red, build_failed, redgreen_not_built …)."""
    k = (kind or "").lower()
    return k in (BUILD_RED, CI_RED, "redgreen_not_built") or (
        ("build" in k or "test" in k) and ("fail" in k or "red" in k))


def no_raw_commands() -> bool:
    return True


def plain_cause(failed: Optional[dict]) -> str:
    """PURE. One plain English cause for a failed tool call — no command, no
    path, no code (the language layer must never see shell text)."""
    if not isinstance(failed, dict):
        return ""
    blob = str(failed.get("cmd") or "") + "\n" + "\n".join(str(x) for x in failed.get("lines") or [])
    if _TEST_RX.search(blob):
        return "the tests Squad ran for this repository reported failures"
    if _BUILD_RX.search(blob):
        return "the build Squad ran for this repository reported errors"
    return "a check Squad ran on this repository reported an error"


def real_failure(out: str) -> bool:
    """PURE. Does a tool output show a REAL failure (not '0 Error(s)', not a CSS
    token named *error*)?"""
    return bool(_STRONG_FAIL_RX.search(out or ""))


# ── I/O: what failed (from Squad's own tool-call records) ─────────────────
_FAIL_RX = re.compile(r"\berror\b|\bfailed\b|\bfailure\b|\bexception\b|traceback|exit code [1-9]|"
                      r"build failed|\[error\]|❌", re.I)


def failed_from_rows(rows: list, project_id: str = "") -> Optional[dict]:
    """PURE. The newest bash tool call (of project_id) whose output shows a failure →
    {"cmd", "lines" (≤3 last error lines), "at"}; None when none failed."""
    from utils import tool_output as _to  # noqa: PLC0415
    for r in rows or []:
        d = r.get("decision") if isinstance(r, dict) else None
        if not isinstance(d, dict) or d.get("tool") != "bash":
            continue
        if project_id and d.get("project_id") and str(d.get("project_id")) != project_id:
            continue
        out = str(r.get("response_raw") or "")
        if not _FAIL_RX.search(out):
            continue
        if no_raw_commands() and not real_failure(out):   # "0 Error(s)" / --theme-error is not a failure
            continue
        lines = [ln for ln in _to.key_lines(out, max_lines=40, max_chars=4000) if _FAIL_RX.search(ln)]
        cmd = str(((d.get("args") or {}) if isinstance(d.get("args"), dict) else {}).get("command") or "")
        return {"cmd": cmd[:160], "lines": [x[:200] for x in lines[-3:]], "at": str(r.get("created_at") or "")[:19]}
    return None


def failed_command(spec_id: str, project_id: str = "", fetch: Optional[Callable] = None) -> Optional[dict]:
    """Read-only: the last failed bash call of this spec (llm_decisions kind=tool_call,
    session_id = spec id — claude_runner's per-tool-call log). Never raises."""
    if not spec_id:
        return None
    try:
        if fetch is None:
            import db  # noqa: PLC0415

            def fetch(sid: str) -> list:
                return db.fetch_all(
                    "SELECT created_at, decision, response_raw FROM llm_decisions "
                    "WHERE session_id = %s AND kind = 'tool_call' ORDER BY created_at DESC LIMIT 150",
                    (sid,)) or []
        return failed_from_rows(fetch(spec_id), project_id)
    except Exception as e:  # noqa: BLE001
        _log.debug("pr_ready_gate.failed_command_skipped", error=type(e).__name__)
        return None


# ── I/O: after the gate — flip ready or keep draft + say why ─────────────
def _gh(repo: str) -> Optional[dict]:
    from v2.epics.merge_watch import _token_for  # noqa: PLC0415
    tok = _token_for(repo)
    return {"Authorization": "token " + tok, "Accept": "application/vnd.github+json"} if tok else None


def refresh_header(body: str) -> str:
    """sq-e2e r7 (acmeapp#135): a PR opened before product-text-register kept its first-line header
    «⚠️ Draft — build not verified yet (مسودة — البناء ما تجرّب)» on every journey rerun — the header is rendered again
    on each gate apply (the legacy line → the current one; nothing else touched). pr-header-refresh, default on."""
    try:
        from v2.orchestration import success_gate as sg  # noqa: PLC0415
        cur = sg.draft_unverified()
        if cur != sg.DRAFT_UNVERIFIED and sg.DRAFT_UNVERIFIED in (body or ""):
            head, sep, rest = body.partition("\n")
            if sg.DRAFT_UNVERIFIED in head:          # the header line only — never a quote further down
                return head.replace(sg.DRAFT_UNVERIFIED, cur) + sep + rest
    except Exception as e:  # noqa: BLE001
        _log.debug("pr_ready_gate.header_refresh_failed", error=type(e).__name__)
    return body


def body_for_write(body: str, lang: str = "", pr_url: str = "") -> str:
    """A Squad PR body about to be PATCHed, its own headings in the PR language. Never raises."""
    from v2 import pr_body_v2 as _pbv2  # noqa: PLC0415 — the layout renders from state, so it goes last
    from v2 import pr_chrome_lang as _pcl  # noqa: PLC0415
    return _pbv2.for_write(_nc.scrub_body(_pcl.for_write(body, lang)), lang, pr_url)   # pr-hold-no-chores


def apply_one(pr_url: str, decision: dict, *, section: str = "", hdr: Optional[dict] = None,
              http: Any = None, mark_ready: Optional[Callable] = None, lang: str = "") -> dict:
    """GitHub side for ONE PR: ready → flip out of draft + drop the hold section;
    held → write the section (never converts a human-readied PR back). Never raises."""
    res = {"url": pr_url, "flipped": False, "patched": False}
    try:
        m = _PR_RE.search(pr_url or "")
        if not m:
            return res
        repo, num = m.group(1), int(m.group(2))
        if http is None:
            from githost.rest_shim import http as _http  # noqa: PLC0415 — httpx, or the local git host's shim
            http = _http()
        hdr = hdr or _gh(repo)
        if not hdr:
            return res
        url = f"https://api.github.com/repos/{repo}/pulls/{num}"
        pr = http.get(url, headers=hdr, timeout=20).json() or {}
        if pr.get("merged") or pr.get("state") == "closed":
            return res
        body = pr.get("body") or ""
        new = with_section(body, "" if decision.get("ready") else section)
        new = refresh_header(new)
        from v2 import pr_chrome_lang as _pcl  # noqa: PLC0415 — Squad's headings in the PR language
        new = _pcl.for_write(new, lang, pr_url=pr_url)      # + the layout from the current state
        if new != body:
            http.patch(url, headers=hdr, json={"body": new}, timeout=20)
            res["patched"] = True
        if decision.get("ready") and pr.get("draft") and pr.get("node_id"):
            if mark_ready is None:
                from v2.orchestration.success_gate import _mark_ready as mark_ready  # noqa: PLC0415
            mark_ready(pr["node_id"], hdr)
            res["flipped"] = True
        elif (not decision.get("ready") and pr.get("draft") is False and pr.get("node_id") and redraft_on()
              and bot_readied(repo, num, hdr, http)):
            # Squad itself took it out of draft earlier and it is held now → back to draft
            q = ("mutation($id: ID!) { convertPullRequestToDraft(input: {pullRequestId: $id}) "
                 "{ pullRequest { isDraft } } }")
            http.post("https://api.github.com/graphql", headers=hdr,
                      json={"query": q, "variables": {"id": pr["node_id"]}}, timeout=20)
            res["redrafted"] = True
            _log.info("pr_ready_gate.redrafted", repo=repo, pr=num,
                      kinds=",".join(str((r or {}).get("kind") or "") for r in decision.get("reasons") or [])[:120])
    except Exception as e:  # noqa: BLE001
        _log.warning("pr_ready_gate.apply_failed", error=type(e).__name__)
    return res


def redraft_on(tenant_id: str = "") -> bool:
    return True


def last_ready_actor(events: Any) -> Optional[dict]:
    """PURE. The actor of the LAST ready_for_review / convert_to_draft timeline event (None when there is none or
    the last one is a convert_to_draft)."""
    last = None
    for e in events or []:
        if isinstance(e, dict) and e.get("event") in ("ready_for_review", "convert_to_draft"):
            last = e
    if not last or last.get("event") != "ready_for_review":
        return None
    return last.get("actor") or {}


def is_squad_bot(actor: Any) -> bool:
    """PURE. Squad's GitHub App bot (a "<app>[bot]" login) — never a person."""
    a = actor if isinstance(actor, dict) else {}
    login = str(a.get("login") or "").lower()
    app = (__import__("os").getenv("GITHUB_APP_NAME") or "").strip().lower()
    own = login.startswith("squadcode") or bool(app and login == f"{app}[bot]")
    return login.endswith("[bot]") and own and str(a.get("type") or "Bot") == "Bot"


def bot_readied(repo: str, num: int, hdr: dict, http: Any) -> bool:
    """Squad's bot was the last to mark the PR ready (timeline). Fails closed (False) on any error."""
    try:
        tl = http.get(f"https://api.github.com/repos/{repo}/issues/{num}/timeline?per_page=100",
                      headers=hdr, timeout=20).json() or []
        return is_squad_bot(last_ready_actor(tl if isinstance(tl, list) else []))
    except Exception as e:  # noqa: BLE001
        _log.debug("pr_ready_gate.timeline_failed", error=type(e).__name__)
        return False


async def apply_after_gate(spec_id: str, verdict: Optional[dict], *, lang: str = "en",
                           get_spec: Optional[Callable] = None, apply: Optional[Callable] = None,
                           failed: Optional[Callable] = None, translate: Optional[Callable] = None) -> list:
    """finalize_gate hook: per PR of the verdict decide ready / keep draft, act on
    GitHub, and return the holds [{url, project_id, ready, reasons, failed}] (also
    put on verdict["draft_holds"] for the result card). Never raises."""
    holds: list = []
    try:
        if not verdict or not spec_id:
            return holds
        from v2 import pr_body_v2 as _pbv2  # noqa: PLC0415 — the header renders from the state as it is NOW
        for _p in verdict.get("prs") or []:
            if isinstance(_p, dict) and _p.get("url"):
                _pbv2.invalidate(str(_p["url"]))
        if get_spec is None:
            from v2.spec import get_spec  # noqa: PLC0415
        spec = get_spec(spec_id) or {}
        if not enabled(str(spec.get("tenant_id") or "")):
            return holds
        an = dict(_an(spec))
        from v2.orchestration import success_gate as sg  # noqa: PLC0415
        an[sg.GATE_KEY] = {k: verdict.get(k) for k in ("status", "positive", "prs", "failing", "reasons")}
        for p in verdict.get("prs") or []:
            url = str((p or {}).get("url") or "")
            pid = str((p or {}).get("project_id") or "")
            if not url:
                continue
            d = decide(an, pr_url=url, project_id=pid)
            f = None if d["ready"] else (failed or failed_command)(spec_id, pid)
            h = {"url": url, "project_id": pid, "ready": d["ready"], "reasons": d["reasons"], "failed": f}
            tr = ""
            from v2 import pr_chrome_lang as _pcl  # noqa: PLC0415
            whole = _pcl.base(lang or "en") in ("ar", "en") and _pcl.enabled(str(spec.get("tenant_id") or ""))
            if not d["ready"] and str(lang or "en")[:2] != "en" and not whole:
                try:
                    if translate is None:
                        from v2.language_layer import translate_from_english as translate  # noqa: PLC0415
                    from v2 import pr_text_verbatim as _pvt  # noqa: PLC0415
                    from v2 import product_register as _preg  # noqa: PLC0415 — PR body section: Arabic is MSA
                    src = "\n".join(sentences(url, d["reasons"], f))
                    with _preg.product_text():
                        if _pvt.enabled(str(spec.get("tenant_id") or "")):
                            # fusha3-squad: wholly MSA; errors / commands verbatim; post-check → fixed MSA
                            _fb = (lambda u=url, rs=d["reasons"], ff=f: "\n".join(sentences_msa(u, rs, ff))) \
                                if str(lang).lower().startswith("ar") else None
                            tr = await _pvt.translate_verbatim(src, lang, translate=translate, fallback=_fb,
                                                               where="pr_hold")
                        else:
                            tr = await translate(src, lang)
                except Exception as e:  # noqa: BLE001 — English only
                    _log.debug("pr_ready_gate.translate_skipped", error=type(e).__name__)
            sec = (body_section(url, d["reasons"], f, lang=_pcl.base(lang or "en")) if whole else
                   body_section(url, d["reasons"], f, translated=tr)) if not d["ready"] else ""
            import asyncio  # noqa: PLC0415
            if apply is None:   # the PR body's own headings in the PR language too
                h["github"] = await asyncio.to_thread(apply_one, url, d, section=sec, lang=lang or "en")
            else:
                h["github"] = await asyncio.to_thread(apply, url, d, section=sec)
            if apply is None:   # hold-info-only / information goes on the PR, once
                h["info"] = await asyncio.to_thread(_post_info, an, url, pid, bool(d["ready"]), lang or "en")
            holds.append(h)
        verdict["draft_holds"] = holds
        _log.info("pr_ready_gate.applied", spec_id=spec_id[:16], prs=len(holds),
                  held=sum(1 for h in holds if not h["ready"]),
                  kinds=",".join(sorted({r.get("kind", "") for h in holds for r in h["reasons"]}))[:200])
    except Exception as e:  # noqa: BLE001
        _log.warning("pr_ready_gate.after_gate_failed", error=type(e).__name__)
    return holds


def _post_info(an: dict, url: str, pid: str, ready: bool, lang: str) -> int:
    """The info-only lines of a ready PR, and the base-fix PR it builds on, as PR comments (once each)."""
    from v2 import base_break as _bb  # noqa: PLC0415
    from v2.orchestration import ready_rules as _rr  # noqa: PLC0415
    kinds = info_kinds(an, pr_url=url, project_id=pid) if ready else []
    fx = _bb.fix_pr_of(an, pid)
    base = str((an.get(f"base_break:{pid}") or {}).get("base") or "")
    texts = {"base_fix": _bb.note_text(fx, base, lang)} if fx else {}
    return _rr.info_comment(url, kinds + list(texts), lang=lang, texts=texts) if (kinds or texts) else 0


def _mark_bot_ready(spec_id: str, project_id: str) -> None:
    """Remember that Squad itself marked this project's PR ready (never raises)."""
    try:
        from v2.spec import update_spec  # noqa: PLC0415
        update_spec(spec_id, analysis={"prg_bot_ready:" + project_id: 1})
    except Exception as e:  # noqa: BLE001
        _log.warning("pr_ready_gate.bot_ready_mark_failed", error=type(e).__name__)


def may_flip_at_open(session_or_spec_id: Any, project_id: str, *, tenant_id: str = "",
                     get_spec: Optional[Callable] = None) -> bool:
    """PR-creation hook (spec_pipeline._open_pr_after_final_approval, claude_runner):
    True = flip ready now (legacy, or the build is already proven and nothing blocks);
    False = keep the draft — apply_after_gate flips it once the gate passes. Never
    raises (fails closed = keep draft)."""
    try:
        if not enabled(tenant_id):
            return True
        sid = session_or_spec_id
        if isinstance(sid, dict):
            sid = (sid.get("data") or {}).get("spec_id") or sid.get("id") or ""
        if not sid:
            return False
        if get_spec is None:
            from v2.spec import get_spec  # noqa: PLC0415
        ok = decide(get_spec(str(sid)) or {}, project_id=project_id)["ready"]
        if ok and project_id:   # Squad flipped it → a proven broken call may re-draft it
            _mark_bot_ready(str(sid), project_id)
        _log.info("pr_ready_gate.at_open", spec_id=str(sid)[:16], project=(project_id or "")[:16], ready=ok)
        return ok
    except Exception as e:  # noqa: BLE001
        _log.warning("pr_ready_gate.at_open_failed", error=type(e).__name__)
        return False


# ── "ready / done" notices go through the same rule (follow-up 2026-11-16) ──
# CI turning green does not prove the fix: a PR the rule still holds (fix unproven,
# a standing blocker…) must never get the "✅ CI passed — ready for review" message.
_WHAT_AR = {
    "repair_failed": "في خطوة ما كملت والإصلاح التلقائي ما طلّع نسخة أحسن",
    "jev_false_completion": "فحصنا لقى خطوة مكتوب إنها خلصت بس التعديل المطلوب مش بالكود",
    "repro_unproven": "الإصلاح ما انثبت: إعادة المشكلة ما بيّنتها قبل وبعد التعديل",
    FIX_UNPROVEN: "الإصلاح ما انثبت: إعادة المشكلة ما بيّنت الخطأ، فما في شي بيأكّد إن التعديل بيحلّه",
    "needs_migration": "التعديل بيغيّر قاعدة البيانات وملف الـ migration ناقص",
    "contract_mismatch": "الواجهة بتنادي مسارات بالـ back-end مش موجودة أو بدها مفتاح ما بتقدر تبعته",
}


def held_prs(analysis: Any, gate: Optional[dict], prs: Optional[list] = None) -> list:
    """PURE. The PRs of this gate record the rule still holds → [{url, project_id, reasons}]."""
    from v2.orchestration import success_gate as sg  # noqa: PLC0415
    g = gate or {}
    an = dict(_an(analysis))
    an[sg.GATE_KEY] = {k: g.get(k) for k in ("status", "positive", "prs", "failing", "reasons")}
    out: list = []
    for p in (g.get("prs") if prs is None else prs) or []:
        url, pid = str((p or {}).get("url") or ""), str((p or {}).get("project_id") or "")
        d = decide(an, pr_url=url, project_id=pid) if url else {"ready": True}
        if not d["ready"]:
            out.append({"url": url, "project_id": pid, "reasons": d["reasons"]})
    return out


def notice_en(holds: list, ready_urls: Optional[list] = None) -> str:
    """PURE. The honest English line(s) instead of «✅ CI passed — ready for review»."""
    if not holds:
        return ""
    lines = ["⏳ CI passed, but Squad keeps "
             + ("this pull request as a draft" if len(holds) == 1 else "these pull requests as drafts")
             + " — not ready for review yet:"]
    lines += ["• " + " ".join(sentences(h["url"], h.get("reasons") or [])) for h in holds[:5]]
    if ready_urls:
        lines += ["✅ Ready for review:"] + [f"• {u}" for u in ready_urls[:5]]
    return "\n".join(lines)


def notice_ar(holds: list, ready_urls: Optional[list] = None) -> str:
    """PURE. Fixed Arabic fallback when the language layer is unavailable."""
    if not holds:
        return ""
    lines = ["⏳ فحص الـ CI نجح، بس الـ PR لسا مسودة ومش جاهز للمراجعة:"]
    for h in holds[:5]:
        rs = h.get("reasons") or []
        why = next((_WHAT_AR[str(r.get("kind"))] for r in rs if str(r.get("kind")) in _WHAT_AR),
                   "فحوصاتنا لسا ما أكّدت إن التعديل شغّال")
        lines.append(f"• {pr_ref(h['url'])}: {why}. {h['url']}")
    if ready_urls:
        lines += ["✅ جاهز للمراجعة:"] + [f"• {u}" for u in ready_urls[:5]]
    return "\n".join(lines)


async def ready_notice(analysis: Any, gate: Optional[dict], prs: list, msg: str, *, lang: str = "en",
                       tenant_id: str = "", translate: Optional[Callable] = None) -> tuple:
    """A «ready / done» notice (msg) about prs through the rule → (text to send, PRs that
    may be called ready). Nothing held (or flag off) → (msg, prs) unchanged; held → the
    honest «still a draft: <reason>» line(s) in the reader's language. Never raises
    (fails closed: nothing is sent, nothing is called ready)."""
    try:
        if not enabled(tenant_id):
            return msg, list(prs or [])
        holds = held_prs(analysis, gate, prs)
        if not holds:
            return msg, list(prs or [])
        held = {h["url"] for h in holds}
        ok = [p for p in prs or [] if str((p or {}).get("url") or "") not in held]
        en = notice_en(holds, [p["url"] for p in ok])
        L = str(lang or "en").lower()[:2]
        text = en
        if L != "en":
            try:
                if translate is None:
                    from v2.language_layer import translate_from_english as translate  # noqa: PLC0415
                from v2 import pr_text_verbatim as _pvt  # noqa: PLC0415
                if _pvt.enabled(tenant_id):   # fusha3-squad: errors / commands verbatim, post-checked
                    text = await _pvt.translate_verbatim(en, lang, translate=translate, where="ready_notice",
                                                         prose_check=False)
                else:
                    text = await translate(en, lang) or ""
            except Exception as e:  # noqa: BLE001 — fixed copy below
                _log.debug("pr_ready_gate.notice_translate_skipped", error=type(e).__name__)
                text = ""
            if not text or text.strip() == en.strip():
                text = notice_ar(holds, [p["url"] for p in ok]) if L == "ar" else en
        _log.info("pr_ready_gate.ready_notice_held", prs=len(prs or []), held=len(holds),
                  kinds=",".join(sorted({str(r.get("kind")) for h in holds for r in h["reasons"]}))[:200])
        return text, ok
    except Exception as e:  # noqa: BLE001
        _log.warning("pr_ready_gate.ready_notice_failed", error=type(e).__name__)
        return "", []


__all__ = ["EVIDENCE_LINE", "journey_build_proof", "enabled", "reasons", "decide", "sentences", "body_section", "with_section",
           "card_bullets", "failed_from_rows", "failed_command", "apply_one", "apply_after_gate",
           "may_flip_at_open", "held_prs", "notice_en", "notice_ar", "ready_notice", "sentences_msa", "hold_lines",
           "SECTION_START", "SECTION_END"]
