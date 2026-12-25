"""v2/orchestration/success_gate.py — ONE success gate: no ✅ / 'completed' without
positive build evidence (2026-10-29, spec_07cc82d842044b68 / v1API#389).

The incident: a spec was stamped 'completed', its PR body said "✅ Ready for
review" and Slack got a ✅ while (1) the build check was OFF for the tenant, (2)
GitHub CI on the PR was red and nothing read it, (3) the red→green probe was
inconclusive on every todo (old AND new "passed" though the code didn't compile),
(4) Jev flagged false_completion 8x, (5) a failed repair kept the "prior success",
(6) the planner ran 4 milestones without a structured plan.

The rule (single source of truth for "may this spec read as success?"):

  A spec may be 'completed' / show ✅ ONLY when
    • no hard blocker was recorded for it (Jev false completion that was never
      repaired, a failed repair pass, the planner running without a structured
      plan, ...), AND
    • EVERY PR it opened has positive build evidence:
        - the sandbox build/test (finalize preflight) went GREEN on the final
          head for that project, OR
        - the PR head's GitHub CI (check-runs + commit statuses, excluding our own
          squadcode/* contexts) concluded success,
      and no PR's CI is red.

  Anything else is NOT success:
    • CI still running          → 'completed_unverified' + status awaiting_ci
                                  (watched <= SQ_SUCCESS_GATE_CI_WAIT_S, default
                                  30 min, by the cron sweep + check_run webhook;
                                  upgraded to 'completed' + "✅ Done" only when
                                  green and nothing else blocks)
    • CI red                    → 'completed_unverified' + ⚠️ card naming the
                                  failing checks
    • no CI and build check off → 'completed_unverified' + "لم يُتحقَّق من البناء"
    • hard blocker              → 'completed_unverified' + ⚠️ reasons
  A PR whose CI turns red AFTER we reported success → Ops Attention incident +
  ⚠️ card + state back to 'completed_unverified'.

Persistence (no migration): spec.analysis (jsonb, top-level merge) keys
  sg_blocker:<kind>:<ref>  one key per blocker (concurrency-safe merge),
  sg_build:<project_id>    finalize sandbox build verdict,
  success_gate             the gate record (status, prs, deadline, ...).

Mode success-gate on (default) | shadow (log only) | off.
"""
from __future__ import annotations

import asyncio
import os
import re
import time
from datetime import datetime, timezone
from typing import Any, Callable, Optional

from agent.ci import ci_presence as _cip  # fix #8a: does the repo's CI run on the PR's base?
from observability.logging import get_logger
from v2.orchestration import gate_checks as _gc  # the strict «ready» gate's checks (agent/ci/preflight)
from v2.orchestration import ready_rules as _rr  # sq-why-draft: built + green = ready

_log = get_logger("squadcode.success_gate")

BLOCKER_PREFIX = "sg_blocker:"
BUILD_PREFIX = "sg_build:"
GATE_KEY = "success_gate"

# gate statuses
VERIFIED = "verified"
VERIFIED_DONE = "verified_done"
AWAITING_CI = "awaiting_ci"
CI_RED = "ci_red"
NO_CI = "unverified_no_ci"
BLOCKED = "blocked"
RED_AFTER_POSITIVE = "ci_red_after_positive"
AUTOFIX_RUNNING = "ci_autofix_running"   # F3: the one CI-red repair is running (ci_red_autofix)

# blocker kinds
JEV_FALSE_COMPLETION = "jev_false_completion"
REPAIR_FAILED = "repair_failed"
PLAN_STRICT_EXHAUSTED = "plan_no_structured_plan"
REDGREEN_NOT_BUILT = "redgreen_not_built"
BUILD_OOM = "build_oom"   # fix #8b: the sandbox build ran out of memory (also after the low-memory retry)

_RUNNING_SPEC_STATES = ("generating", "pending_approval", "approved", "revising", "executing")
_RED_CONCLUSIONS = frozenset({"failure", "timed_out", "cancelled", "action_required",
                              "startup_failure", "stale"})
_OK_CONCLUSIONS = frozenset({"success", "neutral", "skipped"})
# Our own contexts are never CI: squadcode/contract-compliance AND the neutral
# "SquadCode contracts" check run (2026-11-01: its neutral conclusion read as CI
# GREEN, so Acme PRs with no CI at all and the build check off were gated
# 'verified_done').
_OWN_CONTEXT = re.compile(r"^squadcode(?:[/:]|\s+contracts\b)", re.I)
_PR_RE = re.compile(r"(?:github\.com|local:/)/([^/\s]+/[^/\s]+)/pull/(\d+)")   # + local://owner/repo/pull/N (githost.local)


# ── config ───────────────────────────────────────────────────────────────
def mode() -> str:
    return "on"


def _env_int(name: str, default: int, floor: int) -> int:
    try:
        return max(floor, int(os.getenv(name, str(default)) or default))
    except ValueError:
        _log.warning("success_gate.bad_env_int", name=name)
        return default


def _local_host() -> bool:
    try:
        from githost import is_local  # noqa: PLC0415
        return is_local()
    except Exception as e:  # noqa: BLE001
        _log.debug("success_gate.githost_failed", error=type(e).__name__)
        return False


def ci_wait_s() -> int:
    return _env_int("SQ_SUCCESS_GATE_CI_WAIT_S", 1800, 60)


def no_ci_grace_s() -> int:
    """How long a PR may show NO checks at all before we conclude the repo has no
    CI (GitHub creates check-runs seconds-minutes after the push)."""
    return _env_int("SQ_SUCCESS_GATE_NO_CI_GRACE_S", 600, 30)


def watch_after_positive_s() -> int:
    return _env_int("SQ_SUCCESS_GATE_WATCH_AFTER_S", 259200, 0)


# ── pure helpers ─────────────────────────────────────────────────────────
def parse_pr(url: Any) -> Optional[tuple]:
    m = _PR_RE.search(str(url or ""))
    return (m.group(1), int(m.group(2))) if m else None


def blocker_key(kind: str, ref: Any = "") -> str:
    ref_s = re.sub(r"[^A-Za-z0-9_.-]", "_", str(ref or "spec"))[:60] or "spec"
    return f"{BLOCKER_PREFIX}{kind}:{ref_s}"


def blockers_of(analysis: Any) -> list:
    """PURE. The live hard blockers recorded on a spec's analysis (cleared = null)."""
    a = analysis if isinstance(analysis, dict) else {}
    out = []
    for k, v in a.items():
        if isinstance(k, str) and k.startswith(BLOCKER_PREFIX) and v is not None:
            row = dict(v) if isinstance(v, dict) else {"detail": str(v)}
            row.setdefault("kind", k[len(BLOCKER_PREFIX):].split(":", 1)[0])
            out.append(row)
    out.sort(key=lambda r: str(r.get("kind")))
    return out


def builds_of(analysis: Any) -> dict:
    """PURE. project_id → {verdict, at} finalize sandbox build verdicts."""
    a = analysis if isinstance(analysis, dict) else {}
    return {k[len(BUILD_PREFIX):]: (v if isinstance(v, dict) else {"verdict": str(v)})
            for k, v in a.items()
            if isinstance(k, str) and k.startswith(BUILD_PREFIX) and v is not None}


def classify_ci(check_runs: Optional[list], statuses: Optional[list]) -> dict:
    """PURE. GitHub check-runs + commit statuses on ONE head sha → verdict.

    Our own squadcode/* contexts (contract-compliance) are NOT build evidence and
    are excluded. Returns {state: green|red|pending|none, failing, pending, passed}.
    """
    failing, pending, passed = [], [], []
    for c in check_runs or []:
        if not isinstance(c, dict):
            continue
        name = str(c.get("name") or "check")
        if _OWN_CONTEXT.match(name) or __import__("branding").is_own_context(name):
            continue
        if (c.get("status") or "") != "completed":
            pending.append(name)
            continue
        concl = str(c.get("conclusion") or "").lower()
        if concl in _RED_CONCLUSIONS:
            failing.append(name)
        elif concl in _OK_CONCLUSIONS:
            passed.append(name)
        else:
            pending.append(name)
    for s in statuses or []:
        if not isinstance(s, dict):
            continue
        ctx = str(s.get("context") or "status")
        if _OWN_CONTEXT.match(ctx) or __import__("branding").is_own_context(ctx):
            continue
        st = str(s.get("state") or "").lower()
        if st in ("failure", "error"):
            failing.append(ctx)
        elif st == "success":
            passed.append(ctx)
        else:
            pending.append(ctx)
    if failing:
        state = "red"
    elif pending:
        state = "pending"
    elif passed:
        state = "green"
    else:
        state = "none"
    return {"state": state, "failing": sorted(set(failing)),
            "pending": sorted(set(pending)), "passed": sorted(set(passed))}


def redgreen_not_built(redgreen: Any, any_red_build: bool) -> bool:
    """PURE. The red→green probe reported the focused tests PASSING on the new
    code while the real build/CI of that code is red → the probe never compiled the
    change (spec_07cc82d8: 'dotnet test' passed old & new, CI red on CS0535)."""
    if not any_red_build:
        return False
    if isinstance(redgreen, dict):
        rows = list(redgreen.values())
    elif isinstance(redgreen, (list, tuple)):
        rows = list(redgreen)
    else:
        rows = []
    return any(isinstance(r, dict) and r.get("new_passed") is True for r in rows)


def evaluate(*, prs: list, builds: dict, ci: dict, blockers: list,
             started_at: float, now: Optional[float] = None,
             redgreen: Any = None) -> dict:
    """PURE. The single decision.

    prs      [{url, project_id}]          every PR this spec opened
    builds   project_id → {verdict}       finalize sandbox build ("green" = pass)
    ci       url → classify_ci() result   (missing url = not fetched → pending)
    blockers [{kind, detail}]
    """
    now = time.time() if now is None else now
    reasons: list = []
    failing: list = []
    per_pr: list = []
    waiting = no_ci = False
    local = _local_host()
    for pr in prs or []:
        url = str(pr.get("url") or "")
        pid = str(pr.get("project_id") or "")
        sandbox = str((builds.get(pid) or {}).get("verdict") or "").lower()
        static = str((builds.get(pid) or {}).get("static") or "").lower()   # agent/ci/static_checks.py
        c = ci.get(url) or {"state": "pending", "failing": [], "pending": [], "passed": []}
        st = c.get("state")
        g_failed, g_nr = _gc.gate_problems(builds.get(pid))
        if local and st in ("pending", "none", None):
            st = "none"                 # a local git host has no CI: never wait for one
        if st == "red":
            failing.append({"url": url, "checks": list(c.get("failing") or [])[:8]})
            verdict = "red"
        elif g_failed:            # the strict «ready» gate: Squad's own checks failed after its repair attempts
            failing.append({"url": url, "checks": list(g_failed)})
            verdict = "red"
        elif sandbox in ("red", "red_tests", "red_static"):   # red_tests: self build+test (selftest.py)
            failing.append({"url": url, "checks": [{"red_tests": "sandbox tests", "red_static": "static checks"}
                                                   .get(sandbox, "sandbox build")]})
            verdict = "red"
        elif g_nr:                # a check that could not run: never green, never «ready»
            verdict, no_ci = "none", True
        elif st == "green" or (_rr.sandbox_green(sandbox, st) and static != "not_run"):   # built, tests n/a
            verdict = "green"           # green_build (repo HAS CI) waits for that CI below
        elif local and sandbox == "green_build" and static == "clean":
            verdict = "green"           # no CI on this host: Squad's build + the repo's own static checks decide
        elif st == "none" and c.get("docs_only") and docs_only_gate():
            verdict = "green"           # sq-draft: a documentation-only PR has nothing to build or run
        elif (local and not sandbox) or (not local and (
                st == "pending" or (st == "none" and now - started_at < no_ci_grace_s()
                                    and not _cip.not_on_base(c.get("presence"))))):   # its CI never runs here
            # local host: only Squad's own sandbox build is awaited (it is recorded minutes after the PR opens)
            verdict = "pending"
            waiting = True
        else:
            verdict = "none"
            no_ci = True
        off = (builds.get(pid) or {}).get("offload")
        per_pr.append({"url": url, "project_id": pid, "ci": st, "sandbox": sandbox,
                       "verdict": verdict, **({"static": static} if static else {}),
                       **({"static_chat": str((builds.get(pid) or {}).get("static_chat"))[:200]}
                          if (builds.get(pid) or {}).get("static_chat") else {}),
                       **_gc.row_fields(builds.get(pid), g_failed, g_nr),
                       **({"ci_presence": c["presence"]} if c.get("presence") else {}),
                       **({"head": str(c["head"])[:40], "passed": list(c.get("passed") or [])[:6]}
                          if c.get("head") else {}),
                       **({"offload": off, "offload_cap": (builds.get(pid) or {}).get("offload_cap")}
                          if off else {}),
                       **({"docs_only": True} if c.get("docs_only") and verdict == "green" and st == "none" else {})})
    any_red = bool(failing)
    blk, info = _rr.gate_blockers(list(blockers or []), per_pr)   # repro unproven on green PRs
    blk += [{"kind": BUILD_OOM, "ref": p["project_id"], "detail": "build could not run: memory"}
            for p in per_pr if p["sandbox"] == "oom" and p["verdict"] != "green"]   # CI green = proven anyway
    if redgreen_not_built(redgreen, any_red):
        blk.append({"kind": REDGREEN_NOT_BUILT,
                    "detail": "focused tests 'passed' on code whose build is red"})
    if not prs:
        reasons.append("no_pr")
    if any_red:
        status = CI_RED
        reasons.append("ci_red")
    elif blk:
        status = BLOCKED
    elif waiting and now - started_at < ci_wait_s():
        status = AWAITING_CI
        reasons.append("awaiting_ci")
    elif no_ci or waiting or not prs:
        status = NO_CI
        reasons.append("no_build_evidence")
    else:
        status = VERIFIED
    reasons += [f"blocker:{b.get('kind')}" for b in blk]
    return {"status": status, "positive": status == VERIFIED and not blk,
            "prs": per_pr, "failing": failing, "blockers": blk, "reasons": reasons, **({"info": info} if info else {})}


_BLOCKER_TEXT = {
    "ar": {
        JEV_FALSE_COMPLETION: "فحص Squad شكّ إن خطوة انعلنت خالصة بدون ما يتسلّم المطلوب، وما انصلحت",
        REPAIR_FAILED: "محاولة إصلاح فشلت وانحفظت النسخة السابقة بدل ما تنصلح",
        PLAN_STRICT_EXHAUSTED: "خطوة اشتغلت بدون خطة منظّمة",
        REDGREEN_NOT_BUILT: "الاختبارات المركّزة 'نجحت' على كود ما بيبني — يعني ما اختبرت التغيير فعلاً",
        "repro_unproven": "ما انثبت إنو التصليح بيحلّ المشكلة (إعادة إنتاج الخطأ ما بيّنت أحمر ثم أخضر)",
        "needs_migration": "التغيير بيعدّل بنية قاعدة البيانات، وملف تعديل قاعدة البيانات ناقص أو مش كامل — لازم ينضاف قبل الدمج",
        BUILD_OOM: "البناء ما قدر يشتغل: الذاكرة — بيئة بناء Squad ما كفّتها الذاكرة (حتى بعد إعادة المحاولة بإعدادات ذاكرة أقل)، فما انتأكّد إنه بيبني",
        "journey_failed": "رحلة مستخدم فشلت لما انجرّبت على نسخة محلية من المنتج — التفاصيل بجدول ✅/❌ على الـ PR",
        "visual_regression": "فحص الصفحات المتغيّرة (كمبيوتر وموبايل) لقى مشكلة كبيرة بالشكل جديدة من هالتغيير — الصور والتفاصيل بقسم «Visual check» على الـ PR",
    },
    "en": {
        JEV_FALSE_COMPLETION: "Squad's check flagged a step as reported-done-but-not-delivered and it was never repaired",
        REPAIR_FAILED: "a repair pass failed and the previous attempt was kept instead",
        PLAN_STRICT_EXHAUSTED: "a step ran without a structured plan",
        REDGREEN_NOT_BUILT: "the focused tests 'passed' on code that doesn't build — they never exercised the change",
        "repro_unproven": "the fix was never proven: reproducing the bug did not show red before and green after",
        "needs_migration": "the change alters the database structure but its database change file is missing or incomplete — it must be added before merging",
        BUILD_OOM: "build could not run: memory — Squad's build sandbox ran out of memory (also after a retry with low-memory settings), so the build was never checked",
        "journey_failed": "a user journey failed when walked on a local copy of the product — see the ✅/❌ table on the PR",
        "visual_regression": "looking at the changed pages (desktop and mobile) found a high visual problem this change introduced — see the Visual check section on the PR",
    },
}


def _lang(lang: Any) -> str:
    return "ar" if str(lang or "").lower().startswith("ar") else "en"


def customer_message(verdict: Optional[dict], lang: str = "ar") -> str:
    """The ⚠️ / ⏳ card for a NON-positive verdict, in the user's language. '' for
    a verified one (the summary's own ✅ header covers it)."""
    L = _lang(lang)
    v = verdict or {}
    st = v.get("status")
    urls = [p.get("url") for p in v.get("prs") or [] if p.get("url")]
    if st in (VERIFIED, VERIFIED_DONE, None):
        return ""
    held = _gc.held_message(v, st in (CI_RED, RED_AFTER_POSITIVE), st == CI_RED, L == "ar")   # Squad's own checks
    if held and st in (CI_RED, RED_AFTER_POSITIVE, NO_CI):
        return held
    if st in (CI_RED, RED_AFTER_POSITIVE):
        lines = []
        for f in v.get("failing") or []:
            checks = ", ".join(f.get("checks") or []) or "CI"
            lines.append(f"• {f.get('url')} — {checks}")
        if L == "ar":
            head = ("⚠️ فحص البناء/الـ CI فشل على الـ PR — الشغل مش جاهز ومحتاج إصلاح قبل "
                    "المراجعة أو الدمج:" if st == CI_RED else
                    "⚠️ فحص الـ CI صار أحمر على PR سبق وانقال إنه جاهز — اعتبره مش جاهز لحد ما ينصلح:")
        else:
            head = ("⚠️ The build/CI check FAILED on the pull request — this is not done; it "
                    "needs a fix before review or merge:" if st == CI_RED else
                    "⚠️ CI turned red on a pull request that was reported as ready — treat it as "
                    "NOT ready until it's fixed:")
        return "\n".join([head] + lines)
    if st == AWAITING_CI:
        mins = max(1, ci_wait_s() // 60)
        if L == "ar":
            return (f"⏳ Squad فتح الـ PR بس لسا ما انتأكّد إنه بيبني — عم يستنّى نتيجة الـ CI "
                    f"(لحد {mins} دقيقة) والتحديث بيوصلك هون. لا تعتبره جاهز قبل ما يخضرّ.")
        return (f"⏳ The pull request is open but the build is NOT verified yet — waiting for "
                f"CI (up to {mins} min); an update follows here. Don't treat it as done until it's green.")
    if st == BLOCKED:
        txt = _BLOCKER_TEXT[L]
        rs: list = []
        for b in v.get("blockers") or []:
            t = txt.get(str(b.get("kind")), str(b.get("kind")))
            if t not in rs:
                rs.append(t)
        bullets = "\n".join(f"• {r}" for r in rs[:6])
        from v2 import owner_no_chores as _nc  # noqa: PLC0415
        if _nc.on():   # what Squad does, never «check it / make sure it builds»
            if blocks_merge(v):
                head = ("⛔ لا تدمج هالـ PR: الطلب مش منتهي:" if L == "ar" else
                        "⛔ Do NOT merge this pull request — the request is not done:")
                return head + "\n" + bullets + "\n" + _nc.sg_tail("dnm", L == "ar")
            head = "⚠️ Squad ما بيعتبر هالطلب منتهي بنجاح:" if L == "ar" else "⚠️ Squad is NOT marking this request as successfully done:"
            return head + "\n" + bullets + "\n" + _nc.sg_tail("blocked", L == "ar")
        if blocks_merge(v):  # Phase 8: a standing Jev false completion = do NOT merge
            if L == "ar":
                return ("⛔ لا تدمج هالـ PR: الطلب مش منتهي:\n" + bullets +
                        "\nفحص Squad شايف إن المطلوب ما تسلّم بالكود. جرّب الصفحة نفسها أو "
                        "ردّ بشو بتشوف، وبينصلّح على هالأساس.")
            return ("⛔ Do NOT merge this pull request — the request is not done:\n" + bullets +
                    "\nSquad's check judged that the requested change was not delivered in the "
                    "code. Check the real page or reply with what you see and it gets fixed from that.")
        if L == "ar":
            return ("⚠️ Squad ما بيعتبر هالطلب منتهي بنجاح:\n" + bullets +
                    "\nالـ PR مفتوح للمراجعة، بس لازم يتراجع ويتأكّد إنه بيبني قبل الدمج.")
        return ("⚠️ Squad is NOT marking this request as successfully done:\n" + bullets +
                "\nThe pull request is open for review, but it must be checked (and built) "
                "before merging.")
    tail = ("\n" + "\n".join(f"• {u}" for u in urls[:5])) if urls else ""
    from v2 import owner_no_chores as _nc  # noqa: PLC0415
    if _nc.on():   # an unverified build is Squad's job — no toggle, no CI branches, no «by hand»
        return ("⚠️ لم يُتحقَّق من البناء بعد. " if L == "ar" else "⚠️ Build NOT verified yet. ") + \
            _nc.sg_tail("unverified", L == "ar") + tail
    pres = _cip.first_presence(v.get("prs"))
    if pres:   # fix #8a: name the branch CI never runs on instead of "the repo has no CI"
        if L == "ar":
            return ("⚠️ " + _cip.unverified_ar(pres, _cip.first_build(v.get("prs"))) + ". الـ PR مفتوح "
                    "للمراجعة بس لازم يتبنى ويتجرّب يدوياً قبل الدمج." + tail)
        return (f"⚠️ Build NOT verified — {_cip.build_part_en(_cip.first_build(v.get('prs')))} and "
                f"{_cip.no_checks_en(pres)}. The PR is open for review but must be built and tested "
                "by hand before merging." + tail)
    if L == "ar":
        return ("⚠️ لم يُتحقَّق من البناء — فحص البناء مطفي بالإعدادات وما في CI على الريبو "
                "يأكّد إنه بيبني. الـ PR جاهز للمراجعة بس لازم يتبنى ويتجرّب يدوياً قبل الدمج."
                + tail)
    return ("⚠️ Build NOT verified — the build check is off in settings and the repo has no CI "
            "that confirms it compiles. The PR is ready for review but must be built and "
            "tested by hand before merging." + tail)


def blocks_merge(verdict: Optional[dict]) -> bool:
    """PURE. A standing Jev false completion blocks the merge offer (Phase 8):
    the customer card says 'do not merge' and no merge-order block is sent."""
    v = verdict or {}
    return v.get("status") == BLOCKED and any(
        str(b.get("kind")) == JEV_FALSE_COMPLETION for b in (v.get("blockers") or []))


def migration_hold(verdict: Optional[dict]) -> bool:
    """PURE apart from the flag. migration-integrity-gate (migfix2): a standing needs_migration
    blocker = the PR is not offered for merge (no 'merge X first'); the card says don't merge yet."""
    v = verdict or {}
    if v.get("status") != BLOCKED or not any(str(b.get("kind")) == "needs_migration"
                                             for b in (v.get("blockers") or []) if isinstance(b, dict)):
        return False
    from v2 import migration_integrity as _mi  # noqa: PLC0415
    return _mi.enabled()


def header_evidence_on() -> bool:
    """pr-header-evidence (default on). sq-draft r3: Example b2bService#48 — a documentation-only PR
    on a repository with no CI at all — was released with the header «✅ Ready for review — CI passed».
    The ✅ header / message now names the evidence the row really has. Off = the old fixed wording."""
    return True


_EVIDENCE_EN = {"ci": "CI passed", "build": "build verified",
                "docs": "documentation only (no code to build; this repository has no CI checks)",
                "checks": "checks passed",
                "static": "built in Squad's sandbox and the repository's own static checks (linters / type checker) "
                          "show no new errors"}
_EVIDENCE_AR = {"ci": "فحص الـ CI نجح", "build": "البناء تأكّد",
                "static": "انبنى ببيئة Squad وفحوصات المستودع نفسه (الـ linters وفحص الأنواع) ما بيّنت أخطاء جديدة",
                "docs": "تغيير توثيق بس (ما في كود ينبنى، وما في CI على هالمستودع)", "checks": "الفحوصات نجحت"}


def evidence_kind(row: Optional[dict]) -> str:
    """PURE. What proved a green PR row: 'ci' (its CI ran green), 'build' (our sandbox build was green),
    'docs' (documentation only, no checks at all) — 'checks' when the row does not say."""
    r = row if isinstance(row, dict) else {}
    if r.get("ci") == "green":
        return "ci"
    if str(r.get("static") or "") == "clean" and str(r.get("sandbox") or "").lower() in ("green", "green_build"):
        return "static"
    if str(r.get("sandbox") or "").lower() == "green":
        return "build"
    if r.get("docs_only"):
        return "docs"
    return "checks"


def _evidence_of(rows: Any) -> str:
    kinds = {evidence_kind(r) for r in rows or [] if isinstance(r, dict)}
    return kinds.pop() if len(kinds) == 1 else ("checks" if kinds else "ci")


def verified_message(verdict: Optional[dict], lang: str = "ar") -> str:
    """Late ✅ once CI went green on every PR (starts with a DONE marker the
    status-reaction catalogue maps to ✅)."""
    urls = [p.get("url") for p in (verdict or {}).get("prs") or [] if p.get("url")]
    bullets = "\n".join(f"• {u}" for u in urls[:5])
    # the static-check repair rounds («Static checks: round 1 6→0 ✅», agent/ci/static_repair.py, pytest #14853 run 4)
    _sc = list(dict.fromkeys(str(p.get("static_chat") or "").strip() for p in (verdict or {}).get("prs") or []
                             if isinstance(p, dict) and p.get("static_chat")))
    if _sc:
        bullets += "\n" + "\n".join(_sc[:3])
    bullets += ("\n" + _gc.gate_report(verdict)) if _gc.gate_report(verdict) else ""   # which checks ran
    ev = _evidence_of((verdict or {}).get("prs")) if header_evidence_on() else "ci"
    if ev != "ci":      # never "CI passed" without a CI run
        if _lang(lang) == "ar":
            return f"✅ خلص — {_EVIDENCE_AR[ev]}، والـ PR جاهز للمراجعة:\n" + bullets
        return f"✅ Done — {_EVIDENCE_EN[ev]}; the pull request is ready for review:\n" + bullets
    if _lang(lang) == "ar":
        return "✅ خلص — فحص الـ CI نجح، والـ PR جاهز للمراجعة:\n" + bullets
    return "✅ Done — CI passed; the pull request is ready for review:\n" + bullets


def summary_header(verdict: Optional[dict], pr_count: int) -> str:
    """The final-summary header for a NON-positive gate (never '✅ Done')."""
    st = (verdict or {}).get("status")
    pw = "pull request" if pr_count == 1 else f"{pr_count} pull requests"
    if st in (CI_RED, RED_AFTER_POSITIVE):
        return (f"*⚠️ Applied — but not yet verified.* The build/CI check failed on your "
                f"{pw} — it needs a fix before it can be merged.")
    if st == AWAITING_CI:
        return (f"*⚠️ Applied — but not yet verified.* Your {pw} is open; Squad is waiting for "
                "the build/CI to pass before calling it done.")
    if st == BLOCKED:
        return (f"*⚠️ Applied — but not yet verified.* Your {pw} is open, but Squad's checks "
                "found problems — please review carefully before merging.")
    pres = _cip.first_presence((verdict or {}).get("prs"))
    why = (f"{_cip.build_part_en(_cip.first_build((verdict or {}).get('prs')))}, and {_cip.no_checks_en(pres)}"
           if pres else "no build check and no CI")
    return (f"*⚠️ Applied — but not yet verified.* Your {pw} is open, but the build was not "
            f"verified ({why}) — build and test it before merging.")
DRAFT_UNVERIFIED = "⚠️ Draft — build not verified yet (مسودة — البناء ما تجرّب)"
# product-text-register (fusha2-squad 2026-11-18): a PR body is written INTO the repository — its Arabic is
# Modern Standard Arabic, never the owner's chat dialect.
DRAFT_UNVERIFIED_MSA = "⚠️ Draft — build not verified yet (مسودة — لم يُتحقَّق من البناء بعد)"


def draft_unverified(tenant_id: str = "") -> str:
    """The draft PR-body header: MSA (default on), legacy line when off."""
    try:
        from v2 import product_register as _preg  # noqa: PLC0415
        return DRAFT_UNVERIFIED_MSA if _preg.enabled(tenant_id) else DRAFT_UNVERIFIED
    except Exception as e:  # noqa: BLE001
        _log.debug("success_gate.register_flag_failed", error=type(e).__name__)
        return DRAFT_UNVERIFIED_MSA


def keep_draft(tenant_id: str = "") -> bool:
    """B3 (2026-11-02, owner, PR #77): a PR whose build is not verified is never called
    "Ready for review" — it stays a DRAFT (where the provider supports it) until the build
    is verified (sandbox build / CI green) or the owner merges it (explicit acceptance).
    pr-ready-requires-build (feature_flags tenant > global > env, default on)."""
    raw = ""
    try:
        raw = ""
    except Exception as e:  # noqa: BLE001 — flag store down → env
        _log.debug("success_gate.ready_flag_read_failed", error=type(e).__name__)
    raw = (raw or "on" or "on").strip().lower()
    return raw not in ("off", "false", "0", "no")


def keep_draft_for_pr(tenant_id: str = "", spec_id: str = "", project_id: str = "") -> bool:
    """keep_draft(tenant) OR the request's migration for this project is missing / broken
."""
    if keep_draft(tenant_id):
        return True
    from v2 import migration_integrity  # noqa: PLC0415
    return migration_integrity.keep_draft_for(spec_id, project_id)


def pr_header_status(build_verified: Optional[bool]) -> str:
    """PR body header for a final PR: ✅ only with build evidence."""
    if build_verified is True:
        return "✅ Ready for review — build verified"
    if keep_draft():
        return draft_unverified()
    return "🔎 Ready for review — ⚠️ build not verified yet"


def reviewer_note(verdict: Optional[dict]) -> str:
    """One line appended to the reviewer card when the build isn't proven."""
    if not verdict or verdict.get("positive"):
        return ""
    st = verdict.get("status")
    if st == CI_RED:
        return "⚠️ فحص الـ CI فاشل على هالـ PR — لا تدمج قبل الإصلاح."
    if st == AWAITING_CI:
        return "⏳ لسا ما انتأكّد إنه بيبني (عم يستنّى الـ CI)."
    if st == BLOCKED:
        return "⚠️ فحوصات Squad لقت مشاكل — راجع بحذر قبل الدمج."
    return "⚠️ لم يُتحقَّق من البناء (فحص البناء مطفي وما في CI)."


def rewrite_pr_header(body: str, verified: bool, evidence: str = "ci") -> str:
    """PURE. Swap the status in the first '> **...** · opened by Squad' line. evidence = what made
    a verified PR green (evidence_kind): the line never says "CI passed" when no CI ran."""
    new_status = (f"✅ Ready for review — {_EVIDENCE_EN.get(evidence) or _EVIDENCE_EN['ci']}" if verified
                  else "⚠️ NOT ready — CI failing, needs a fix")
    # an Arabic PR's header ends «· فتحه SquadCode» — kept, then rendered in MSA again
    new = re.sub(r"^> \*\*[^*\n]*\*\* (· opened by Squad|· فتحه Squad)",
                 lambda m: f"> **{new_status}** {m.group(1)}", body or "", count=1, flags=re.M)
    from v2 import pr_chrome_lang as _pcl  # noqa: PLC0415
    return _pcl.for_write(new) if new != (body or "") else new


def final_state(current: str, verdict: Optional[dict]) -> str:
    """PURE. A clean 'completed' without a positive gate → 'completed_unverified'.
    Never touches anything else (never upgrades; partial/failed stay)."""
    if mode() != "on" or not verdict or verdict.get("positive"):
        return current
    return "completed_unverified" if current == "completed" else current


def allowed_completed_write(prev_row: Optional[dict], analysis_update: Any = None) -> str:
    """The update_spec chokepoint: a write of state='completed' is honoured only
    when the spec carries a POSITIVE success-gate record (in the stored analysis
    or in the same write). Otherwise → 'completed_unverified'. Pure apart from
    logging; never raises."""
    try:
        if mode() != "on":
            return "completed"
        upd = analysis_update if isinstance(analysis_update, dict) else {}
        rec = upd.get(GATE_KEY) if GATE_KEY in upd else _analysis(prev_row).get(GATE_KEY)
        if isinstance(rec, dict) and rec.get("positive") is True:
            return "completed"
        _log.warning("success_gate.completed_write_downgraded",
                     spec_id=str((prev_row or {}).get("id") or "")[:16],
                     gate=str((rec or {}).get("status") if isinstance(rec, dict) else None))
        return "completed_unverified"
    except Exception as e:  # noqa: BLE001
        _log.warning("success_gate.chokepoint_failed", error=type(e).__name__)
        return "completed_unverified"


# ── I/O: recording ───────────────────────────────────────────────────────
def _resolve_spec_id(ref: Any) -> str:
    ref = str(ref or "").strip()
    if not ref:
        return ""
    if ref.startswith("spec_"):
        return ref
    try:
        from v2.spec import list_specs_for_session  # noqa: PLC0415
        rows = list_specs_for_session(ref) or []
        return str((rows[0] or {}).get("id") or "") if rows else ""
    except Exception as e:  # noqa: BLE001
        _log.warning("success_gate.resolve_failed", ref=ref[:16], error=type(e).__name__)
        return ""


def record_blocker(spec_ref: Any, kind: str, ref: Any = "", detail: str = "",
                   update_spec: Optional[Callable] = None, extra: Optional[dict] = None) -> bool:
    """Persist a hard blocker on the spec (one top-level analysis key per blocker,
    so parallel todos never clobber each other). `extra` = additive small fields
    (repair_brief.blocker_extra: why the repair wrote nothing). Never raises."""
    try:
        sid = _resolve_spec_id(spec_ref)
        if not sid:
            return False
        if update_spec is None:
            from v2.spec import update_spec  # noqa: PLC0415
        update_spec(sid, analysis={blocker_key(kind, ref): {
            **(extra if isinstance(extra, dict) else {}),
            "kind": kind, "ref": str(ref or "")[:60], "detail": str(detail or "")[:300],
            "at": datetime.now(timezone.utc).isoformat()}})
        _log.warning("success_gate.blocker_recorded", spec_id=sid[:16], kind=kind,
                     ref=str(ref or "")[:40])
        return True
    except Exception as e:  # noqa: BLE001
        _log.warning("success_gate.blocker_record_failed", kind=kind, error=type(e).__name__)
        return False


def clear_blocker(spec_ref: Any, kind: str, ref: Any = "",
                  update_spec: Optional[Callable] = None) -> bool:
    """A later successful repair of the SAME todo clears its blocker (null value)."""
    try:
        sid = _resolve_spec_id(spec_ref)
        if not sid:
            return False
        if update_spec is None:
            from v2.spec import update_spec  # noqa: PLC0415
        update_spec(sid, analysis={blocker_key(kind, ref): None})
        return True
    except Exception as e:  # noqa: BLE001
        _log.warning("success_gate.blocker_clear_failed", kind=kind, error=type(e).__name__)
        return False


def record_build(spec_ref: Any, project_id: str, verdict: str,
                 update_spec: Optional[Callable] = None, pf: Any = None,
                 offload: Optional[dict] = None) -> None:
    """Persist the finalize sandbox build verdict per project ('green' | 'red' |
    'skipped' | 'setup_failure' | 'toggle_off'; with the self build+test of a
    repo without CI, agent/ci/selftest.py: 'red_tests' | 'tests_unavailable' |
    'green_build' = repo has CI, its tests are CI's job). Never raises."""
    try:
        sid = _resolve_spec_id(spec_ref)
        if not sid or not project_id:
            return
        if pf is not None:
            from agent.ci.selftest import sandbox_verdict  # noqa: PLC0415
            verdict = sandbox_verdict(pf, str(verdict or ""))
        if update_spec is None:
            from v2.spec import update_spec  # noqa: PLC0415
        rec = {"verdict": str(verdict or "").lower()[:20],
               "at": datetime.now(timezone.utc).isoformat()}
        if pf is not None:
            rec.update(tests=str(getattr(pf, "tests", "") or "")[:20],
                       test_command=str(getattr(pf, "test_command", "") or "")[:200])
            rec["iterations"] = int(getattr(pf, "iterations", 0) or 0)   # self-heal rounds (final_no_wait.repair_ran)
            if str(getattr(pf, "static", "") or "none") not in ("none", ""):   # agent/ci/static_checks.py
                rec.update(static=str(getattr(pf, "static", ""))[:12],
                           static_summary=str(getattr(pf, "static_summary", "") or "")[:400],
                           static_tools=str(getattr(pf, "static_tools", "") or "")[:120],
                           static_chat=str(getattr(pf, "static_chat", "") or "")[:200])
            rec.update(_gc.record_fields(pf))     # the strict «ready» gate (agent/ci/preflight._ready_gates)
        if isinstance(offload, dict) and offload.get("status"):   # integrations/build_offload.py
            rec.update(offload=str(offload["status"])[:12], offload_cap=int(offload.get("cap") or 0))
        update_spec(sid, analysis={f"{BUILD_PREFIX}{project_id}": rec})
    except Exception as e:  # noqa: BLE001
        _log.warning("success_gate.build_record_failed", error=type(e).__name__)


def mark_held(spec_ref: Any, held_state: str,
              get_spec: Optional[Callable] = None,
              update_spec: Optional[Callable] = None) -> None:
    """Remember that the gate held back a would-be 'completed' — only such a hold
    may be lifted to 'completed' later when CI goes green. Never raises."""
    try:
        sid = _resolve_spec_id(spec_ref)
        if not sid:
            return
        if get_spec is None:
            from v2.spec import get_spec  # noqa: PLC0415
        if update_spec is None:
            from v2.spec import update_spec  # noqa: PLC0415
        rec = dict(_analysis(get_spec(sid) or {}).get(GATE_KEY) or {})
        if not rec:
            return
        rec["held_state"] = held_state
        update_spec(sid, analysis={GATE_KEY: rec})
    except Exception as e:  # noqa: BLE001
        _log.warning("success_gate.mark_held_failed", error=type(e).__name__)


# ── I/O: GitHub ──────────────────────────────────────────────────────────
def fetch_ci_sync(pr_url: str, *, token_for: Optional[Callable] = None,
                  http_get: Optional[Callable] = None) -> dict:
    """GitHub CI verdict for the PR's CURRENT head. Never raises — any failure
    reads as 'pending' (we never call a PR green because we couldn't look)."""
    out = {"state": "pending", "failing": [], "pending": [], "passed": [],
           "head": "", "pr_state": "", "merged": False}
    parsed = parse_pr(pr_url)
    if not parsed:
        out["state"] = "none"
        return out
    repo, num = parsed
    try:
        if token_for is None:
            from v2.epics.merge_watch import _token_for as token_for  # noqa: PLC0415
        if http_get is None:
            httpx = __import__("githost.rest_shim", fromlist=["_"]).http()   # httpx, or the local git host's shim

            def http_get(url, headers):
                return httpx.get(url, headers=headers, timeout=20).json()
        tok = token_for(repo) or ""
        if not tok:   # no App token → we cannot read CI → stays pending (never green)
            _log.warning("success_gate.no_token", repo=repo)
            return out
        hdr = {"Accept": "application/vnd.github+json", "Authorization": "token " + tok}
        api = "https://api.github.com/repos/" + repo
        pr = http_get(f"{api}/pulls/{num}", hdr) or {}
        sha = ((pr.get("head") or {}).get("sha") or "")
        out["pr_state"] = pr.get("state") or ""
        out["merged"] = bool(pr.get("merged_at"))
        if not sha:
            return out
        runs = (http_get(f"{api}/commits/{sha}/check-runs?per_page=100", hdr) or {}).get(
            "check_runs") or []
        sts = (http_get(f"{api}/commits/{sha}/status", hdr) or {}).get("statuses") or []
        out.update(classify_ci(runs, sts))
        out["head"] = sha
        if out["state"] == "none" and docs_only_gate():   # sq-draft: nothing to build or run
            try:
                if docs_only_files(http_get(f"{api}/pulls/{num}/files?per_page=100", hdr)):
                    out["docs_only"] = True
            except Exception as e:  # noqa: BLE001 — unknown files = not docs-only (held as before)
                _log.debug("success_gate.docs_only_files_failed", repo=repo, error=type(e).__name__)
        if out["state"] == "none":   # fix #8a: no checks at all — does the repo's CI even run on this base?
            pres = _cip.fetch_for_pr(repo, str((pr.get("base") or {}).get("ref") or ""), hdr, http_get)
            if _cip.not_on_base(pres):
                out["presence"] = pres
        return out
    except Exception as e:  # noqa: BLE001
        _log.warning("success_gate.ci_fetch_failed", repo=repo, pr=num,
                     error=type(e).__name__)
        return out


def docs_only_gate() -> bool:
    """gate-docs-only (default on). sq-draft (owner 2026-11-20): Example b2bService#48 — a
    read-only parity review whose PR adds two Markdown reports — stayed a draft "unverified: the build
    check is off and the repository has no checks on main": a PR that changes only documentation has
    nothing to build, test or walk, so a missing build / CI is not a reason to hold it. Its row reads
    green with docs_only; CI that does run (red / pending) and every blocker still hold it. Off = as before."""
    return True


def docs_only_files(files: Any) -> bool:
    """PURE. The GitHub /pulls/N/files list changes documentation only (Markdown / reST / AsciiDoc,
    README / CHANGELOG …, .txt under docs/ — never .mdx, which a site renders as code). A full page
    (100) may be truncated → False; an error object / empty list → False."""
    if not isinstance(files, list) or not files or len(files) >= 100:
        return False
    from v2.docs_todo import is_docs_path  # noqa: PLC0415
    names = []
    for f in files:
        if not isinstance(f, dict):
            return False
        names += [str(f.get("filename") or ""), str(f.get("previous_filename") or "")]
    names = [n for n in names if n]
    return bool(names) and all(is_docs_path(n) and not n.lower().endswith(".mdx") for n in names)


async def fetch_ci(pr_url: str) -> dict:
    return await asyncio.to_thread(fetch_ci_sync, pr_url)


# ── I/O: the gate at finalize ────────────────────────────────────────────
def prs_from_results(ms_results: Optional[list]) -> list:
    seen, out = set(), []
    for r in ms_results or []:
        if not isinstance(r, dict):
            continue
        url = str(r.get("pr_url") or "").strip()
        if url and url not in seen and parse_pr(url):
            seen.add(url)
            out.append({"url": url, "project_id": str(r.get("project_id") or "")})
    return out


def _analysis(spec: Optional[dict]) -> dict:
    a = (spec or {}).get("analysis") or {}
    if isinstance(a, str):
        import json  # noqa: PLC0415
        try:
            a = json.loads(a)
        except (ValueError, TypeError) as e:
            _log.warning("success_gate.analysis_parse_failed", error=type(e).__name__)
            a = {}
    return a if isinstance(a, dict) else {}


async def finalize_gate(*, spec_id: str, ms_results: Optional[list], lang: str = "ar",
                        phone: str = "", channel: str = "", chat_id: str = "",
                        get_spec: Optional[Callable] = None,
                        update_spec: Optional[Callable] = None,
                        ci_fetch: Optional[Callable] = None) -> Optional[dict]:
    """Run the gate at finalize (before ANY success surface). Persists the gate
    record so the sweep/webhook can resolve a pending CI later. Returns the verdict
    (None when the gate is off / there is no spec / no PR). Fails CLOSED."""
    prs = prs_from_results(ms_results)
    if mode() == "off" or not spec_id or not prs:
        return None
    try:
        if get_spec is None:
            from v2.spec import get_spec  # noqa: PLC0415
        if update_spec is None:
            from v2.spec import update_spec  # noqa: PLC0415
        mig = _migration_end_check(spec_id, prs, get_spec, update_spec)  # M1/M4: before evaluate
        an = _analysis(get_spec(spec_id) or {})
        fetch = ci_fetch or fetch_ci
        ci = {}
        for p in prs:
            ci[p["url"]] = await fetch(p["url"])
        now = time.time()
        v = evaluate(prs=prs, builds=builds_of(an), ci=ci, blockers=blockers_of(an),
                     started_at=now, now=now, redgreen=an.get("redgreen"))
        rec = {"status": v["status"], "positive": v["positive"], "prs": v["prs"],
               "failing": v["failing"], "reasons": v["reasons"][:12],
               "started_at": now, "deadline": now + ci_wait_s(), "lang": _lang(lang),
               "phone": phone, "channel": channel, "chat_id": chat_id,
               "mode": mode(), "checked_at": now,
               "verified_at": now if v["positive"] else None}
        update_spec(spec_id, analysis={GATE_KEY: rec})
        _log.info("success_gate.finalize", spec_id=spec_id[:16], status=v["status"],
                  positive=v["positive"], prs=len(prs),
                  reasons=",".join(v["reasons"])[:200], mode=mode())
        from v2.orchestration import pr_ready_gate as _prg  # noqa: PLC0415
        if ci_fetch is None:   # walk the user journeys on a local copy (background; "running" holds the draft)
            from v2.journey import run as _jr  # noqa: PLC0415
            jrec = await _jr.on_finalize(spec_id, v, rec, tenant_id=str((get_spec(spec_id) or {}).get("tenant_id") or ""),
                                         update_spec=update_spec)
            if jrec:
                v["journey"] = jrec
        if ci_fetch is None and _prg.enabled():   # ready ONLY when the gate passes
            holds = await _prg.apply_after_gate(spec_id, v, lang=lang or "en")   # ready → flip; held → draft + why
            held = {h.get("url") for h in holds if not h.get("ready")}
            if v["positive"] and [p for p in v["prs"] if p.get("url") not in held]:   # header ✅ only on ready PRs
                await asyncio.to_thread(_patch_pr_headers, [p for p in v["prs"] if p.get("url") not in held], True)
        elif v["positive"] and keep_draft() and ci_fetch is None:
            await asyncio.to_thread(_patch_pr_headers, v["prs"], True)   # B3: verified → ready
        if mig:
            v["migration"] = mig
        if ci_fetch is None:   # a same-PR follow-up lifts its parent's stale blocker
            await __import__("v2.followup_blocker", fromlist=["_"]).on_finalized(spec_id, at_finalize=True)
        return v
    except Exception as e:  # noqa: BLE001
        _log.error("success_gate.finalize_failed", spec_id=spec_id[:16],
                   error=type(e).__name__)
        return {"status": NO_CI, "positive": False, "prs": prs, "failing": [],
                "blockers": [], "reasons": ["gate_error"]}


def per_pr_ci() -> bool:
    """gate-per-pr-ci (default on): every re-evaluation rewrites the gate's per-PR rows
    (CI state, head sha, passed checks) from the PRs' CURRENT heads, and each PR is held or
    released on its OWN row (pr_ready_gate). Off = rows written at finalize only (legacy).
    Example «Advisor» v1API#452 2026-11-18: 'Run Tests' passed on the new head, the stored
    row still said CI pending, so the PR was held as awaiting_ci / "repository has no CI"."""
    return True


_FINISHED_STATES = ("completed", "completed_unverified", "partial_success")


async def regate_spec(spec: dict, *, ci_fetch: Optional[Callable] = None,
                      update_spec: Optional[Callable] = None, now: Optional[float] = None,
                      apply: Optional[Callable] = None, quiet: bool = False) -> str:
    """Re-run a FINISHED spec's success gate on its PRs' CURRENT heads (a head moved, a
    blocker was cleared). Still blocked → the record is updated quietly; otherwise →
    awaiting_ci with a fresh CI window, so the normal sweep finishes it (✅ / ⚠️). The
    per-PR rows are rewritten and the PR drafts follow (pr_ready_gate).
    Returns the new status ('' = nothing to gate). Never raises."""
    try:
        if update_spec is None:
            from v2.spec import update_spec  # noqa: PLC0415
        now = time.time() if now is None else now
        an = _analysis(spec)
        rec = dict(an.get(GATE_KEY) or {})
        prs = [{"url": p.get("url"), "project_id": p.get("project_id")}
               for p in rec.get("prs") or [] if isinstance(p, dict) and p.get("url")]
        if not prs or str(spec.get("state") or "") not in _FINISHED_STATES or mode() == "off":
            return ""
        fetch = ci_fetch or fetch_ci
        ci = {p["url"]: await fetch(p["url"]) for p in prs}
        v = evaluate(prs=prs, builds=builds_of(an), ci=ci, blockers=blockers_of(an),
                     started_at=now, now=now, redgreen=an.get("redgreen"))
        if per_pr_ci():
            rec["prs"] = v["prs"]
            rec["failing"] = v["failing"]
        if v["status"] == BLOCKED:
            rec.update(reasons=v["reasons"][:12], checked_at=now, status=BLOCKED)
        else:
            rec.update(status=AWAITING_CI, started_at=now, deadline=now + ci_wait_s(),
                       checked_at=now, positive=False, reasons=v["reasons"][:12], verified_at=None)
        if quiet and quiet_rerun_on():     # an operator's re-gate: the sweep that finishes it stays silent
            rec["quiet_until"] = now + QUIET_S
        sid = str(spec.get("id") or "")
        update_spec(sid, analysis={GATE_KEY: rec})
        _log.info("success_gate.regated", spec_id=sid[:16], status=rec["status"],
                  reasons=",".join(v["reasons"])[:200],
                  prs=",".join(f"{p.get('url', '')[-14:]}:{p.get('verdict')}" for p in v["prs"])[:300])
        if apply is not None:
            await apply(sid, dict(rec))
        elif ci_fetch is None and _prg_on():   # the drafts follow the re-run gate (quiet: GitHub only)
            from v2.orchestration import pr_ready_gate as _prg  # noqa: PLC0415
            await _prg.apply_after_gate(sid, dict(rec), lang=rec.get("lang") or "en")
        return str(rec["status"])
    except Exception as e:  # noqa: BLE001
        _log.warning("success_gate.regate_failed", spec_id=str(spec.get("id"))[:16], error=type(e).__name__)
        return ""


async def regate_spec_by_id(spec_id: str, *, get_spec: Optional[Callable] = None, **kw) -> str:
    try:
        if get_spec is None:
            from v2.spec import get_spec  # noqa: PLC0415
        spec = await asyncio.to_thread(get_spec, spec_id) or {}
        return await regate_spec(spec, **kw) if spec else ""
    except Exception as e:  # noqa: BLE001
        _log.warning("success_gate.regate_by_id_failed", spec_id=str(spec_id)[:16], error=type(e).__name__)
        return ""


# ── the watcher (cron sweep + check_run webhook) ─────────────────────────
_SQL_WATCH = (
    "SELECT id, state, tenant_id, phone, channel, analysis FROM specs "
    "WHERE analysis->'success_gate'->>'status' IN ('awaiting_ci','verified','ci_autofix_running') "
    "AND updated_at > NOW() - INTERVAL '4 days' "
    "ORDER BY updated_at ASC LIMIT 50"
)


def _ops_attention(spec: dict, verdict: dict, upsert: Optional[Callable] = None) -> None:
    try:
        if upsert is None:
            from v2.live_logs.incidents import upsert_incident as upsert  # noqa: PLC0415
        sid = str(spec.get("id") or "")
        fails = "; ".join(f"{f.get('url')} [{', '.join(f.get('checks') or [])}]"
                          for f in verdict.get("failing") or [])
        fp = f"success_gate_red:{sid}"
        upsert(spec.get("tenant_id") or "_platform", "_platform",
               {"pattern": fp, "level": "error", "count": 1,
                "sample": (f"CI turned RED after Squad reported spec {sid} as "
                           f"done/ready: {fails}")[:2000]},
               source="app", fingerprint=fp,
               title="CI red after Squad reported success — " + sid[:16])
    except Exception as e:  # noqa: BLE001
        _log.warning("success_gate.ops_attention_failed", error=type(e).__name__)


async def _send(rec: dict, msg: str, send: Optional[Callable], *, spec: Optional[dict] = None,
                where: str = "success_gate") -> bool:
    """True = handed to the requester's channel (anchored_send); False = not sent (logged)."""
    if not msg or not rec.get("phone") or send is _quiet_send:
        return False
    try:
        if send is None:
            from shared import wa_send as send  # noqa: PLC0415
        from v2.orchestration import gate_send_policy as _gsp  # noqa: PLC0415 — gate-thread-anchor
        return bool(await _gsp.anchored_send(spec, rec, msg, send, where=where))
    except Exception as e:  # noqa: BLE001
        _log.warning("success_gate.send_failed", error=type(e).__name__)
        return False


async def _quiet_send(*_a: Any, **_k: Any) -> None:
    """The suppressed late message (gate_send_policy.suppress_reason) — nothing reaches anyone."""
QUIET_S = 6 * 3600


def quiet_rerun_on() -> bool:
    """gate-quiet-rerun (default on). sq-draft r3: an operator re-gated Example b2bService#48 with no
    message; 2 min later the success-gate sweep resolved the new status and posted a «⚠️ blocked» card in
    the customer's Slack thread. A quiet re-run (journey notify=False, regate quiet=True) stamps the gate
    record quiet_until; until then every late message of the sweep is suppressed (GitHub still follows)."""
    return True


def is_quiet(rec: Optional[dict], now: Optional[float] = None) -> bool:
    """The gate record is inside a quiet re-run window."""
    try:
        until = float((rec or {}).get("quiet_until") or 0)
    except (TypeError, ValueError) as e:
        _log.debug("success_gate.quiet_until_unreadable", error=type(e).__name__)
        return False
    return until > (time.time() if now is None else now) and quiet_rerun_on()


def mark_quiet(spec_ref: Any, seconds: float = QUIET_S, *, get_spec: Optional[Callable] = None,
               update_spec: Optional[Callable] = None, now: Optional[float] = None) -> bool:
    """Stamp the spec's gate record quiet_until = now + seconds (an operator's quiet re-run). Never raises."""
    try:
        if not quiet_rerun_on():
            return False
        sid = _resolve_spec_id(spec_ref)
        if not sid:
            return False
        if get_spec is None:
            from v2.spec import get_spec  # noqa: PLC0415
        if update_spec is None:
            from v2.spec import update_spec  # noqa: PLC0415
        rec = dict(_analysis(get_spec(sid) or {}).get(GATE_KEY) or {})
        if not rec:
            return False
        rec["quiet_until"] = (time.time() if now is None else now) + float(seconds)
        update_spec(sid, analysis={GATE_KEY: rec})
        _log.info("success_gate.quiet_marked", spec_id=sid[:16], seconds=int(seconds))
        return True
    except Exception as e:  # noqa: BLE001
        _log.warning("success_gate.quiet_mark_failed", error=type(e).__name__)
        return False


def _patch_pr_headers(prs: list, verified: bool) -> None:
    """Flip Squad's own PR-body status line once CI decided (best-effort)."""
    try:
        from v2.epics.merge_watch import _token_for  # noqa: PLC0415
        httpx = __import__("githost.rest_shim", fromlist=["_"]).http()   # httpx, or the local git host's shim
        for p in prs or []:
            parsed = parse_pr(p.get("url"))
            if not parsed:
                continue
            repo, num = parsed
            tok = _token_for(repo)
            if not tok:
                continue
            hdr = {"Authorization": "token " + tok, "Accept": "application/vnd.github+json"}
            url = f"https://api.github.com/repos/{repo}/pulls/{num}"
            pr = httpx.get(url, headers=hdr, timeout=20).json() or {}
            body = pr.get("body") or ""
            ev = evidence_kind(p) if header_evidence_on() else "ci"
            new = __import__("pr_lifecycle.verdict_block", fromlist=["_"]).refresh(rewrite_pr_header(body, verified, ev), p)
            from v2 import pr_body_v2 as _pbv2  # noqa: PLC0415 — the status line from the current state
            new = _pbv2.for_write(new, "", str(p.get("url") or ""))
            if new != body:
                httpx.patch(url, headers=hdr, json={"body": new}, timeout=20)
            if verified and pr.get("draft") and pr.get("node_id") and keep_draft() and not _prg_on():
                _mark_ready(pr["node_id"], hdr)   # B3: the build is proven → out of draft (gate rule on: pr_ready_gate flips)
    except Exception as e:  # noqa: BLE001
        _log.warning("success_gate.pr_header_patch_failed", error=type(e).__name__)


def _prg_on() -> bool:
    from v2.orchestration import pr_ready_gate as _prg  # noqa: PLC0415
    return _prg.enabled()


def _mark_ready(node_id: str, hdr: dict) -> None:
    httpx = __import__("githost.rest_shim", fromlist=["_"]).http()   # httpx, or the local git host's shim
    q = "mutation($id: ID!) { markPullRequestReadyForReview(input: {pullRequestId: $id}) " \
        "{ pullRequest { isDraft } } }"
    httpx.post("https://api.github.com/graphql", headers=hdr,
               json={"query": q, "variables": {"id": node_id}}, timeout=20)


async def resolve_spec(spec: dict, *, now: Optional[float] = None,
                       ci_fetch: Optional[Callable] = None,
                       update_spec: Optional[Callable] = None,
                       send: Optional[Callable] = None,
                       upsert: Optional[Callable] = None,
                       patch_headers: Optional[Callable] = None,
                       autofix: Optional[Callable] = None) -> Optional[str]:
    """Re-evaluate ONE watched spec. Returns the new gate status when it changed."""
    now = time.time() if now is None else now
    an = _analysis(spec)
    rec = dict(an.get(GATE_KEY) or {})
    status = rec.get("status")
    if is_quiet(rec, now):     # an operator's quiet re-run — no late message
        _log.info("success_gate.quiet_rerun", spec_id=str(spec.get("id") or "")[:16], status=status)
        send = _quiet_send
    if status == AUTOFIX_RUNNING:
        return await _autofix_stale(spec, rec, now, update_spec=update_spec, send=send)
    if status not in (AWAITING_CI, VERIFIED):
        return None
    if str(spec.get("state") or "") not in ("completed", "completed_unverified", "partial_success"):
        return None   # not finalized (e.g. parked awaiting the customer) — finalize re-gates
    sid = str(spec.get("id") or "")
    if update_spec is None:
        from v2.spec import update_spec  # noqa: PLC0415
    fetch = ci_fetch or fetch_ci
    patch = patch_headers or _patch_pr_headers
    prs = [{"url": p.get("url"), "project_id": p.get("project_id")}
           for p in rec.get("prs") or [] if p.get("url")]
    ci = {}
    open_prs = 0
    for p in prs:
        c = await fetch(p["url"])
        ci[p["url"]] = c
        if c.get("pr_state") in ("", "open") and not c.get("merged"):
            open_prs += 1
    v = evaluate(prs=prs, builds=builds_of(an), ci=ci, blockers=blockers_of(an),
                 started_at=float(now if rec.get("started_at") is None else rec["started_at"]),
                 now=now,
                 redgreen=an.get("redgreen"))
    rec["checked_at"] = now
    if per_pr_ci():   # the per-PR rows always describe the CURRENT heads
        rec["prs"] = v["prs"]
        rec["failing"] = v["failing"]
    new_status = None
    if status == AWAITING_CI:
        if v["status"] != AWAITING_CI:
            new_status = v["status"]
    elif v["status"] == CI_RED:
        new_status = RED_AFTER_POSITIVE
    elif open_prs == 0 or now - float(now if rec.get("verified_at") is None
                                      else rec["verified_at"]) > watch_after_positive_s():
        new_status = VERIFIED_DONE        # merged/closed or watch window over
    new_status = __import__("v2.done_honesty", fromlist=["_"]).sg_status(new_status, an, v)  # done-honesty
    if not new_status:
        update_spec(sid, analysis={GATE_KEY: rec})
        return None
    rec.update({"status": new_status,
                "positive": new_status in (VERIFIED, VERIFIED_DONE),
                "failing": v["failing"], "reasons": v["reasons"][:12]})
    if new_status == VERIFIED:
        rec["verified_at"] = now
    kw: dict = {"analysis": {GATE_KEY: rec}}
    gate_on = mode() == "on"
    state = str(spec.get("state") or "")
    if new_status == VERIFIED and gate_on and state == "completed_unverified" \
            and rec.get("held_state") == "completed":
        kw["state"] = "completed"          # the gate's own hold, now proven
    elif new_status == RED_AFTER_POSITIVE and gate_on and state == "completed":
        kw["state"] = "completed_unverified"
    update_spec(sid, **kw)
    _log.info("success_gate.resolved", spec_id=sid[:16], was=status, now=new_status,
              state=kw.get("state") or state)
    lang = rec.get("lang") or "ar"
    from v2.orchestration import gate_send_policy as _gsp  # noqa: PLC0415 — owner 11-09 12:30, #102
    quiet = _gsp.suppress_reason(new_status, no_ci_status=NO_CI, prs=prs, ci=ci)
    if quiet:
        _log.info("success_gate.message_not_sent", spec_id=sid[:16], status=new_status, why=quiet)
        send = _quiet_send
    _held = __import__("v2.orchestration.result_settle", fromlist=["_"]).held_unsent(an)   # result-card-settled:
    send = _quiet_send if _held else send          # the ONE held final card says it (sent below, once nothing runs)
    fixing: list = []
    if new_status in (CI_RED, RED_AFTER_POSITIVE) and (autofix or ci_fetch is None):
        # F3 ci-red-autofix (default on): ONE capped repair on the same PR when the red is
        # compile errors in the PR's own files (v2/orchestration/ci_red_autofix.py). Started →
        # the gate waits for it (status ci_autofix_running) and ONE "fixing" line replaces the
        # ⚠️ card; the repair's push re-arms awaiting_ci → the normal ✅ / ⚠️ follows.
        try:
            from v2.orchestration import ci_red_autofix as _crf  # noqa: PLC0415
            got = await (autofix or _crf.on_ci_red)(spec, rec, an)
            fixing = [d for d in (got or []) if isinstance(d, dict) and d.get("started")]
        except Exception as e:  # noqa: BLE001
            _log.warning("success_gate.ci_red_autofix_failed", error=type(e).__name__)
    if fixing:
        rec.update(status=AUTOFIX_RUNNING, autofix_started_at=now, red_status=new_status)
        update_spec(sid, analysis={GATE_KEY: rec})
    if new_status == VERIFIED:   # a held PR never gets the ✅ "ready" line / header
        msg, ok_prs = await __import__("v2.orchestration.pr_ready_gate", fromlist=["_"]).ready_notice(
            an, rec, prs, verified_message(v, lang), lang=lang, tenant_id=str(spec.get("tenant_id") or ""))
        await _gsp.gate_say(rec, msg, send, spec, an, kw, now, prs, update_spec)   # sa-fixes2: one status, one verdict
        if ok_prs:      # the rows carry their evidence (ci / sandbox / docs_only) for the header line
            rows = {str(r.get("url") or ""): r for r in v["prs"] if isinstance(r, dict)}
            patch([{**(rows.get(str(p.get("url") or "")) or {}), **p} for p in ok_prs], True)
    elif new_status == RED_AFTER_POSITIVE:
        _ops_attention(spec, v, upsert)
        if not fixing:
            await _send(rec, customer_message({**v, "status": RED_AFTER_POSITIVE}, lang), send, spec=spec)
        patch(prs, False)
    elif new_status in (CI_RED, NO_CI, BLOCKED):
        if new_status == CI_RED:
            patch(prs, False)
        if not fixing:
            await _gsp.gate_say(rec, customer_message(v, lang), send, spec, an, kw, now, prs, update_spec, v)
    if fixing:
        from v2.orchestration import ci_red_autofix as _crf  # noqa: PLC0415
        await _send(rec, await _crf.fixing_message(fixing, spec, rec), send, spec=spec,
                    where="ci_red_autofix")
    if patch_headers is None and ci_fetch is None and _prg_on():   # the gate moved
        from v2.orchestration import pr_ready_gate as _prg  # noqa: PLC0415 — passed → ready; else draft + why
        await _prg.apply_after_gate(sid, dict(rec), lang=lang)
    if _held:
        await __import__("v2.orchestration.result_settle", fromlist=["_"]).maybe_send(sid)
    return new_status


async def _autofix_stale(spec: dict, rec: dict, now: float, *, update_spec: Optional[Callable] = None,
                         send: Optional[Callable] = None) -> Optional[str]:
    """A repair job that never reported back (worker restart, crash) → after the TTL the
    gate is ci_red again and the normal ⚠️ card goes out. Never raises."""
    try:
        from v2.orchestration import ci_red_autofix as _crf  # noqa: PLC0415
        raw = rec.get("autofix_started_at")
        started = float(raw if raw is not None else (rec.get("checked_at") if rec.get("checked_at") is not None
                                                     else now))
        if now - started < _crf.running_ttl_s():
            return None
        if update_spec is None:
            from v2.spec import update_spec  # noqa: PLC0415
        rec = dict(rec)
        rec["autofix"] = {**(rec.get("autofix") or {}), "ok": False, "why": "stale"}
        await _crf.restore_red(str(spec.get("id") or ""), rec, update_spec=update_spec, send=send, now=now)
        _log.warning("success_gate.ci_autofix_stale", spec_id=str(spec.get("id") or "")[:16])
        return CI_RED
    except Exception as e:  # noqa: BLE001
        _log.warning("success_gate.ci_autofix_stale_failed", error=type(e).__name__)
        return None


async def sweep_once(*, fetch_rows: Optional[Callable] = None, **kw) -> dict:
    """Cron: resolve every watched spec. Never raises."""
    out = {"scanned": 0, "changed": 0}
    if mode() == "off":
        return out
    try:
        if fetch_rows is None:
            import db  # noqa: PLC0415

            def fetch_rows():
                return db.fetch_all(_SQL_WATCH) or []
        rows = fetch_rows()
    except Exception as e:  # noqa: BLE001
        _log.warning("success_gate.sweep_query_failed", error=type(e).__name__)
        return out
    for r in rows:
        out["scanned"] += 1
        try:
            if await resolve_spec(r, **kw):
                out["changed"] += 1
        except Exception as e:  # noqa: BLE001
            _log.warning("success_gate.sweep_spec_failed", spec_id=str(r.get("id"))[:16],
                         error=type(e).__name__)
    return out


async def on_check_run(repo: str, pr_numbers: list) -> int:
    """check_run webhook: re-evaluate the watched specs owning these PRs now."""
    if mode() == "off" or not repo or not pr_numbers:
        return 0
    try:
        import json as _json  # noqa: PLC0415

        import db  # noqa: PLC0415
        n = 0
        for num in list(pr_numbers)[:5]:
            url = f"https://github.com/{repo}/pull/{int(num)}"
            rows = db.fetch_all(
                "SELECT id, state, tenant_id, phone, channel, analysis FROM specs "
                "WHERE analysis->'success_gate'->>'status' IN ('awaiting_ci','verified') "
                "AND analysis->'success_gate'->'prs' @> %s::jsonb LIMIT 5",
                (_json.dumps([{"url": url}]),)) or []
            for r in rows:
                if await resolve_spec(r):
                    n += 1
                await __import__("v2.orchestration.final_ci_gate", fromlist=["_"]).tick(str(r.get("id") or ""))
        return n
    except Exception as e:  # noqa: BLE001
        _log.warning("success_gate.webhook_failed", error=type(e).__name__)
        return 0


# ── thin wiring helpers (keep the frozen pipeline files from growing) ────
PLAN_STRICT_ERR = ("planner_no_structured_plan: PLAN_CONTRACT_STRICT retries exhausted without "
                   "a structured machine_plan — refusing to execute a prose plan.")


def record_exec_blockers(spec_ref: Any, todo_ref: Any, result: Any, jev_verdict: Any,
                         kept_prior_key: str = "repair_kept_prior") -> Optional[str]:
    """End of the executor repair loop: a FAILED repair pass (prior attempt kept) or a
    Jev false completion still standing → hard blocker. Returns the kind recorded."""
    try:
        if not isinstance(result, dict):
            return None
        if result.get(kept_prior_key):
            from v2.orchestration import repair_brief as _rb  # noqa: PLC0415 — why it wrote nothing
            _x = _rb.blocker_extra(result)
            record_blocker(spec_ref, REPAIR_FAILED, todo_ref,
                           "repair pass failed; the prior attempt was kept", **({"extra": _x} if _x else {}))
            return REPAIR_FAILED
        if (result.get("ok") and isinstance(jev_verdict, dict)
                and jev_verdict.get("false_completion") is True):
            record_blocker(spec_ref, JEV_FALSE_COMPLETION, todo_ref,
                           "Jev false_completion still flagged after the repair budget")
            return JEV_FALSE_COMPLETION
        return None
    except Exception as e:  # noqa: BLE001
        _log.warning("success_gate.exec_blockers_failed", error=type(e).__name__)
        return None


def build_green_for_session(session: Any, project_id: str,
                            get_spec: Optional[Callable] = None) -> bool:
    """Did the finalize sandbox build go GREEN for this project (→ PR body may
    say ✅)? Never raises; False when unknown."""
    try:
        s = session if isinstance(session, dict) else {}
        sid = _resolve_spec_id((s.get("data") or {}).get("spec_id") or s.get("id") or "")
        if not sid:
            return False
        if get_spec is None:
            from v2.spec import get_spec  # noqa: PLC0415
        an = _analysis(get_spec(sid) or {})
        return (builds_of(an).get(project_id) or {}).get("verdict") == "green"
    except Exception as e:  # noqa: BLE001
        _log.warning("success_gate.build_green_lookup_failed", error=type(e).__name__)
        return False


async def finalize_hold(*, n_pr: int, **kw) -> tuple:
    """(verdict, hold): run the gate when ≥1 PR shipped; hold = the gate is ON and
    the verdict is not positive (→ no ✅ anywhere). Fails closed."""
    if n_pr <= 0:
        return None, False
    try:   # joint front<->back check of ALL the request's PRs first (fix #4)
        from v2.orchestration import pr_contract_gate as _pcg  # noqa: PLC0415
        if kw.get("ci_fetch") is None:
            await _pcg.run(**kw)   # proven broken call -> blocker contract_mismatch -> the PR stays a draft
    except Exception as e:  # noqa: BLE001
        _log.warning("success_gate.contract_gate_failed", error=type(e).__name__)
    try:
        v = await finalize_gate(**kw)
    except Exception as e:  # noqa: BLE001
        _log.warning("success_gate.wire_failed", error=type(e).__name__)
        v = {"status": NO_CI, "positive": False, "prs": [], "failing": [],
             "blockers": [], "reasons": ["gate_error"]}
    return v, bool(v is not None and not v.get("positive") and mode() == "on")


async def send_hold_card(verdict: Optional[dict], lang: str, send: Callable) -> None:
    """The gate's own card (failing checks / waiting for CI / «لم يُتحقَّق من البناء» /
    blocker reasons) right after the final summary. Never a ✅; never raises.
    one-result-card on (2026-11-03): folded into the ONE result card — nothing sent.
    The end-of-request migration surface (owner card / one message) goes right after the
    summary in every case (v2/migration_owner.surface)."""
    try:
        if verdict and verdict.get("migration"):
            from v2 import migration_owner  # noqa: PLC0415
            await migration_owner.surface(verdict["migration"], lang, send)
        if verdict and verdict.get("status") is None:
            return   # end_only(): nothing but the migration surface
        return
    except Exception as e:  # noqa: BLE001
        _log.warning("success_gate.card_send_failed", error=type(e).__name__)


def _migration_end_check(spec_id: str, prs: list, get_spec: Callable,
                         update_spec: Callable) -> Optional[dict]:
    """v2/migration_check.end_check with this gate's spec accessors. Never raises."""
    try:
        from v2 import migration_check  # noqa: PLC0415
        return migration_check.end_check(
            spec_id, prs, get_spec=get_spec,
            record_blocker=lambda s, k, r, d: record_blocker(s, k, r, d, update_spec=update_spec))
    except Exception as e:  # noqa: BLE001
        _log.warning("success_gate.migration_check_failed", error=type(e).__name__)
        return None


def end_only(verdict: Optional[dict]) -> Optional[dict]:
    """A positive / not-held verdict still carries the end-of-request migration surface."""
    if verdict and verdict.get("migration"):
        return {"status": None, "migration": verdict["migration"]}
    return None


def hold_final_state(state: str, verdict: Optional[dict], spec_ref: Any) -> str:
    """The LAST word on a clean 'completed' at finalize: held → 'completed_unverified'
    and remember the hold (so a later green CI may lift it)."""
    if not verdict or state != "completed":
        return state
    new = final_state(state, verdict)
    if new != state:
        mark_held(spec_ref, state)
    return new


def recompute_cost(spec_id: str) -> Optional[int]:
    """specs.cost_cents_running = the real ledger total. Never raises."""
    try:
        from cost.meter import recompute_spec_cost  # noqa: PLC0415
        return recompute_spec_cost(spec_id)
    except Exception as e:  # noqa: BLE001
        _log.warning("success_gate.cost_recompute_failed", error=type(e).__name__)
        return None


async def success_gate_sweep(ctx) -> dict:
    """arq cron (every 2 min): resolve specs whose PR CI was still running at
    finalize (bounded by SQ_SUCCESS_GATE_CI_WAIT_S) and watch verified PRs for CI
    turning red after we reported success. Leader-locked; never raises."""
    try:
        from job_queue.cron_lock import try_acquire_cron_lock  # noqa: PLC0415
        if not try_acquire_cron_lock("success_gate_sweep", ttl_seconds=110):
            return {"skipped": "leader_lock"}
        await __import__("v2.followup_blocker", fromlist=["_"]).reconcile_once()  # deploy reconcile, once
        out = await sweep_once()   # then every held final card whose checks ended / wait is over
        out["settled"] = (await __import__("v2.orchestration.result_settle", fromlist=["_"]).sweep_once()).get("sent")
        out["nowait"] = await __import__("v2.orchestration.final_no_wait", fromlist=["_"]).sweep_once()   # final-no-wait
        out["prbody"] = await __import__("v2.pr_body_v2", fromlist=["_"]).sweep_once()   # never stale
        return out
    except Exception as e:  # noqa: BLE001
        _log.error("success_gate.sweep_failed", error=type(e).__name__)
        return {"error": type(e).__name__}


try:  # cost attribution for the cron (tests/test_cost_attribution guard)
    from cost.context import job_attributed as _job_attributed

    success_gate_sweep = _job_attributed(success_gate_sweep, source="arq:success_gate_sweep")
except Exception as _ja_err:  # noqa: BLE001
    _log.warning("success_gate.job_attribution_unavailable", error=type(_ja_err).__name__)


# ── zombie-PR guard ──────────────────────────────────────────────────────
# SQL fragment for the zombie-PR sweep (alias m = milestones): the milestone's
# spec must NOT still be running — finalize opens that PR, not the sweep.
SPEC_NOT_RUNNING_SQL = (
    "NOT EXISTS (SELECT 1 FROM todos zt JOIN specs zs ON zs.id = zt.spec_id "
    "WHERE zt.id = m.todo_id AND zs.state IN "
    "('generating','pending_approval','approved','revising','executing'))"
)


def spec_running_for_milestone(ms_id: str, fetch_one: Optional[Callable] = None) -> bool:
    """True when the milestone's spec is still running — the zombie-PR recovery must
    NOT open its PR (finalize will). Fails CLOSED (True) on a read error."""
    try:
        if fetch_one is None:
            import db  # noqa: PLC0415
            fetch_one = db.fetch_one
        row = fetch_one(
            "SELECT zs.state FROM milestones m JOIN todos zt ON zt.id = m.todo_id "
            "JOIN specs zs ON zs.id = zt.spec_id WHERE m.id = %s", (ms_id,))
        return str((row or {}).get("state") or "") in _RUNNING_SPEC_STATES
    except Exception as e:  # noqa: BLE001
        _log.warning("success_gate.zombie_guard_read_failed", error=type(e).__name__)
        return True


__all__ = [
    "mode", "classify_ci", "evaluate", "customer_message", "verified_message",
    "summary_header", "pr_header_status", "reviewer_note", "record_blocker",
    "clear_blocker", "record_build", "blockers_of", "builds_of", "finalize_gate",
    "final_state", "resolve_spec", "sweep_once", "on_check_run",
    "spec_running_for_milestone", "rewrite_pr_header", "SPEC_NOT_RUNNING_SQL",
    "regate_spec", "regate_spec_by_id", "per_pr_ci",
]
