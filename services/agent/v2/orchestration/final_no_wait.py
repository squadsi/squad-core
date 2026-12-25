"""v2/orchestration/final_no_wait.py — the requester's final goes out when the CODE is done and the PRs are open;
nothing after that waits.

Owner, 2026-11-23 09:25 UTC: «Why do tasks hang when the work finishes?!». spec_0190094a (tenant_aa43): the last
code step pushed at 09:10:40, finalize then waited on Squad's CodeBuild build proof (6 min) before it opened the PRs,
ran a route check per PR (~70 s each), a contract repair round (4 min), the whole-spec route check (80 s), and only at
09:24:24 built the final — which result_settle then HELD behind the running user-journey check for the 10-minute cap.
spec_4133228d: code done 02:39:52, one build proof took 19 min, final forced out at 03:13:24 (34 min).

final-no-wait (default on; env > feature_flags row (per tenant) > default; "off" = the previous behaviour):
  * finalize does NOT wait on Squad's build: the branch is already pushed, the PR opens at once (a draft while no
    build evidence exists) and the build proof (same sandbox build + self-heal, pushed onto the PR) runs in the
    background after finalize; its verdict goes to the gate / PR;
  * the short final goes to the requester's thread right after the PRs are open (send_early) — «✅ Done» + one line
    per PR + one honest status line («checks are running — the result goes on the PR»), never a task;
  * every later post-code stage in finalize is bounded (bounded(): route checks, contract repair, contract statuses,
    reproduce gate, probe drain, success gate) so finalize itself always ends;
  * result_settle never holds the final behind a journey / CI / build: when finalize ends the long card goes to the
    PR, and when the last check ends followup() posts ONE short line in the thread ONLY if the verdict changed
    from what the final said (e.g. «⚠️ Update: A user-journey check failed — details on the PR (sso#58)»);
  * the final's «What you need to do: …» line is replaced by a status line (no owner chore).
Never raises into finalize or a sender.
"""
from __future__ import annotations

import asyncio
import os
import time
from typing import Any, Awaitable, Callable, Optional

from observability.logging import get_logger

_log = get_logger("squadcode.final_no_wait")

KEY = "final_nowait"
_OFF = ("0", "off", "false", "no")

# per-stage budgets (seconds) — env SQ_FINAL_STAGE_<STAGE>_S overrides
_BUDGET = {"route_check": 240, "zero_contract": 300, "xspec_repair": 900, "contract_status": 300,
           "reproduce": 600, "redgreen_drain": 180, "success_gate": 300, "build": 5400}   # build: + repo tests / gates
# reasons that end by themselves — never a verdict the final has to correct
WAIT_KINDS = ("journey_running", "awaiting_ci", "checks_pending")
_BUILD_PENDING = ("queued", "running")
_FOLLOWUP_GIVE_UP_S = 4 * 3600


def on(tenant_id: str = "") -> bool:
    return True


def budget_s(stage: str) -> int:
    try:
        return max(5, int(os.getenv(f"SQ_FINAL_STAGE_{stage.upper()}_S", "") or _BUDGET.get(stage, 300)))
    except ValueError as e:
        _log.debug("final_no_wait.budget_unreadable", stage=stage, error=type(e).__name__)
        return _BUDGET.get(stage, 300)


async def bounded(stage: str, aw: Awaitable, *, default: Any = None, spec_id: str = "", tenant_id: str = "") -> Any:
    """Await a post-code stage within its budget (flag on); on timeout the stage is abandoned and default returned."""
    if not on(tenant_id):
        return await aw
    t0 = time.monotonic()
    try:
        return await asyncio.wait_for(aw, timeout=budget_s(stage))
    except asyncio.TimeoutError:
        _log.warning("final_no_wait.stage_timeout", stage=stage, spec_id=str(spec_id)[:16],
                     budget_s=budget_s(stage), waited_s=round(time.monotonic() - t0, 1))
        return default


def _an(spec: Optional[dict]) -> dict:
    from v2.orchestration import result_settle as _rs  # noqa: PLC0415
    return _rs._an(spec)


def _state(an: Optional[dict]) -> dict:
    st = (an or {}).get(KEY)
    return dict(st) if isinstance(st, dict) else {}


def run_key(spec: Optional[dict]) -> str:
    """This execution of the spec (a re-run of the same spec gets a new final and a new follow-up decision)."""
    return str((spec or {}).get("started_at") or (spec or {}).get("approved_at") or "")[:32]


_FRESH_DROP = ("final_at", "followup_at", "followup", "followup_text", "finalize_done_at", "sent_at", "held_at_send",
               "text", "ci_wait", "ci_outcome")


def fresh_state(an: Optional[dict], spec: Optional[dict]) -> dict:
    """The state for this run: kept as is for the same run, else only the deferred builds survive."""
    st = _state(an)
    if str(st.get("run") or "") == run_key(spec):
        return st
    st = {k: v for k, v in st.items() if k not in _FRESH_DROP}
    st["run"] = run_key(spec)
    return st


def _save(spec_id: str, st: dict, update_spec: Optional[Callable] = None) -> None:
    if update_spec is None:
        from v2.spec import update_spec  # noqa: PLC0415
    update_spec(spec_id, analysis={KEY: st})


# ── the build: deferred out of finalize, run after it ────────────────────
def defer_build(spec_id: str, project_id: str, *, tenant_id: str = "", get_spec: Optional[Callable] = None,
                update_spec: Optional[Callable] = None) -> bool:
    """finalize: skip the inline CodeBuild wait for this project (True) — the build proof runs after finalize."""
    if not spec_id or not project_id or not on(tenant_id):
        return False
    try:
        if get_spec is None:
            from v2.spec import get_spec  # noqa: PLC0415
        spec = get_spec(spec_id) or {}
        st = fresh_state(_an(spec), spec)
        builds = dict(st.get("builds") or {})
        prev = builds.get(project_id) if isinstance(builds.get(project_id), dict) else {}
        builds[project_id] = {"state": "queued", "at": time.time(), "tries": int(prev.get("tries") or 0)}
        st["builds"] = builds
        st.pop("finalize_done_at", None)
        _save(spec_id, st, update_spec)
        _log.info("final_no_wait.build_deferred", spec_id=spec_id[:16], project_id=project_id[:16])
        return True
    except Exception as e:  # noqa: BLE001 — cannot record → build inline as before
        _log.warning("final_no_wait.defer_failed", error=type(e).__name__)
        return False


def defer_at_finalize(spec_id: str, project_id: str, project: Optional[dict], session: Optional[dict],
                      preflight_on: bool) -> bool:
    """finalize._finalize_one_project: True = no inline build here (Squad's build check is on for the project, or
    build-proof-always builds it anyway) — the build proof runs on the open PR after finalize."""
    try:
        tid = str((project or {}).get("tenant_id") or (session or {}).get("tenant_id") or "")
        if not on(tid):
            return False
        from v2 import build_proof as bp  # noqa: PLC0415
        return bool((preflight_on or bp.always(tid)) and defer_build(spec_id, project_id, tenant_id=tid))
    except Exception as e:  # noqa: BLE001 — build inline as before
        _log.warning("final_no_wait.defer_at_finalize_failed", error=type(e).__name__)
        return False


def xspec_timed_out() -> dict:
    """The contract repair round ran out of its budget: nothing repaired, nothing claimed resolved."""
    return {"attempted": 0, "repaired": [], "resolved": False, "residual": [], "honest_note": "", "timed_out": True}


def builds_pending(an: Optional[dict], now: Optional[float] = None) -> list:
    """PURE. Project ids whose deferred build is queued / running and not stale."""
    now = time.time() if now is None else now
    out = []
    for pid, b in (_state(an).get("builds") or {}).items():
        if isinstance(b, dict) and b.get("state") in _BUILD_PENDING \
                and now - float(b.get("at") or 0) < budget_s("build") + 600:
            out.append(pid)
    return out


_tasks: set = set()
_running: set = set()
MAX_DEATHS = 2       # a build killed by a restart / deploy is started again without using one of its 2 tries
BEAT_S = 120          # a running deferred build writes a heartbeat this often
_DEAD_S = 600         # no heartbeat for this long = no live task runs it (worker restarted / deploy)


def last_alive(b: Any) -> float:
    """PURE. When a deferred build was last known alive (its heartbeat, else its start)."""
    b = b if isinstance(b, dict) else {}
    return max(float(b.get("beat") or 0), float(b.get("at") or 0))


def build_dead(b: Any, now: float) -> bool:
    """PURE. A queued / running deferred build that no live task runs any more: a build that writes heartbeats is
    dead after _DEAD_S without one (a deploy killed the worker → rekicked within minutes, not after the 45-min cap);
    one without heartbeats (older code) after the whole build budget."""
    b = b if isinstance(b, dict) else {}
    if b.get("state") not in _BUILD_PENDING:
        return False
    age = now - last_alive(b)
    if b.get("state") == "queued":
        return age > 300
    return age > (_DEAD_S if b.get("beat") else budget_s("build") + 60)


async def _with_beat(spec_id: str, pid: str, aw: Awaitable, *, get_spec: Callable,
                     update_spec: Optional[Callable] = None) -> Any:
    """Await aw while writing builds[pid].beat every BEAT_S (so a restart is noticed). Never raises past aw."""
    task = asyncio.ensure_future(aw)
    while True:
        try:
            done, _ = await asyncio.wait({task}, timeout=BEAT_S)
        except asyncio.CancelledError:      # bounded() hit the build cap → the build itself stops too
            task.cancel()
            raise
        if done:
            return task.result()
        try:
            st = _state(_an(get_spec(spec_id)))
            b = (st.get("builds") or {}).get(pid)
            if isinstance(b, dict) and b.get("state") == "running":
                b["beat"] = time.time()
                _save(spec_id, st, update_spec)
        except Exception as e:  # noqa: BLE001
            _log.debug("final_no_wait.beat_failed", error=type(e).__name__)


def start_builds(spec_id: str, tenant_id: str = "") -> bool:
    """After finalize (workspace cleanups done): the deferred build proofs, in this process's loop. True = started."""
    try:
        if not spec_id or not on(tenant_id) or spec_id in _running:
            return False
        task = asyncio.get_running_loop().create_task(run_builds(spec_id))
        _tasks.add(task)
        _running.add(spec_id)

        def _done(t: Any) -> None:
            _tasks.discard(t)
            _running.discard(spec_id)
        task.add_done_callback(_done)
        _log.info("final_no_wait.builds_started", spec_id=spec_id[:16])
        return True
    except Exception as e:  # noqa: BLE001
        _log.warning("final_no_wait.start_builds_failed", error=type(e).__name__)
        return False


def finalize_done(spec_id: str, tenant_id: str = "", *, get_spec: Optional[Callable] = None,
                  update_spec: Optional[Callable] = None, start: Optional[Callable] = None) -> None:
    """End of finalize (result_settle.dispatch): mark it, then start the deferred builds. Never raises."""
    try:
        if not spec_id or not on(tenant_id):
            return
        if get_spec is None:
            from v2.spec import get_spec  # noqa: PLC0415
        st = _state(_an(get_spec(spec_id)))
        if not st:
            return
        st["finalize_done_at"] = time.time()
        _save(spec_id, st, update_spec)
        if any(isinstance(b, dict) and b.get("state") in _BUILD_PENDING for b in (st.get("builds") or {}).values()):
            (start or start_builds)(spec_id, tenant_id)
    except Exception as e:  # noqa: BLE001
        _log.warning("final_no_wait.finalize_done_failed", error=type(e).__name__)


async def run_builds(spec_id: str, *, prove: Optional[Callable] = None, regate: Optional[Callable] = None,
                     get_spec: Optional[Callable] = None, update_spec: Optional[Callable] = None,
                     after: Optional[Callable] = None, resolve_now: Optional[Callable] = None) -> dict:
    """Squad's build of every deferred project's PR (bounded), the gate again, then the follow-up check.
    A GREEN build resolves the gate at once (event-driven ✅ + fresh PR verdict block); the success_gate_sweep cron
    is the fallback when that resolution cannot finish (CI still running, a crash)."""
    out: dict = {}
    try:
        if get_spec is None:
            from v2.spec import get_spec  # noqa: PLC0415
        if update_spec is None:
            from v2.spec import update_spec  # noqa: PLC0415
        if prove is None:
            from v2.build_proof import prove_pr as prove  # noqa: PLC0415
        if regate is None:
            from v2.orchestration.success_gate import regate_spec_by_id as regate  # noqa: PLC0415
        spec = get_spec(spec_id) or {}
        an = _an(spec)
        tid = str(spec.get("tenant_id") or "")
        rows = {str(p.get("project_id") or ""): str(p.get("url") or "")
                for p in (an.get("success_gate") or {}).get("prs") or [] if isinstance(p, dict)}
        for pid, b in (_state(an).get("builds") or {}).items():
            if not isinstance(b, dict) or b.get("state") not in _BUILD_PENDING:
                continue
            url = rows.get(pid) or ""
            died = b.get("state") == "running" and build_dead(b, time.time())   # killed by a restart / deploy
            deaths = int(b.get("deaths") or 0) + (1 if died else 0)
            tries = int(b.get("tries") or 0) + (0 if died and deaths <= MAX_DEATHS else 1)
            st = _state(_an(get_spec(spec_id)))
            st.setdefault("builds", {})[pid] = {"state": "running", "at": time.time(), "tries": tries, "deaths": deaths}
            _save(spec_id, st, update_spec)
            res: Any = {"why": "no_pr"}
            if url:
                res = await bounded("build", _with_beat(spec_id, pid, prove(spec_id, url, pid, tenant_id=tid),
                                                        get_spec=get_spec, update_spec=update_spec),
                                    default={"why": "timeout"}, spec_id=spec_id, tenant_id=tid)
            res = res if isinstance(res, dict) else {}
            out[pid] = res
            st = _state(_an(get_spec(spec_id)))
            st.setdefault("builds", {})[pid] = {"state": "done", "at": time.time(), "tries": tries, "deaths": deaths,
                                                "verdict": str(res.get("verdict") or ""),
                                                "why": str(res.get("why") or "")[:200]}
            _save(spec_id, st, update_spec)
            if url and not str(res.get("verdict") or "") and not str(res.get("why") or "").startswith("pr_"):
                try:   # no verdict recorded (timeout / no workspace) → honest evidence, never «still missing»
                    from v2.orchestration import success_gate as sg  # noqa: PLC0415
                    sg.record_build(spec_id, pid, "timeout" if res.get("why") == "timeout" else "setup_failure")
                except Exception as e:  # noqa: BLE001
                    _log.debug("final_no_wait.record_build_failed", error=type(e).__name__)
        if out:
            await regate(spec_id)
            from pr_lifecycle import verdict_block as _vb  # noqa: PLC0415
            if any(str(r.get("verdict") or "") in _vb.GREEN for r in out.values()):
                await (resolve_now or _vb.resolve_now)(spec_id, get_spec=get_spec)
        _log.info("final_no_wait.builds_done", spec_id=spec_id[:16],
                  builds=",".join(f"{k[:10]}={v.get('verdict') or v.get('why')}" for k, v in out.items()))
        await (after or followup)(spec_id)
    except Exception as e:  # noqa: BLE001
        _log.warning("final_no_wait.run_builds_failed", spec_id=str(spec_id)[:16], error=type(e).__name__)
    return out


# ── the owner-chat lines (fixed per-dialect templates; other languages → English, rendered once) ─────
_T = {
    "en": {"done": "✅ Done", "running": "The checks (build, user journey) are still running — the result goes on "
                                       "the PR; you only get another message here if it changes anything.",
           "status": {"journey_failed": "A user-journey check failed — details on the PR",
                      "fix_red": "The check shows the reported problem still happens after the change — details on "
                                 "the PR",
                      "journey_not_run": "The product could not be started to try the change — details on the PR",
                      "contract_mismatch": "Some front-end calls have no matching server route — details on the PR",
                      "needs_migration": "The database migration is missing — details on the PR",
                      "ci_red": "The CI check failed — details on the PR",
                      "gate_red": "Squad's checks on the change failed — details below and on the PR",
                      "build_red": "Squad's build failed — details on the PR",
                      "build": "The build could not be verified — details on the PR",
                      "static": "Built, but the repository's own checks could not run — details on the PR",
                      "visual_regression": "The page screenshots show a visual problem — details on the PR",
                      "other": "Still a draft — the reason is on the PR",
                      "wait": "The checks are still running — the result goes on the PR"},
           "fu_bad": "⚠️ Update: {what} ({refs})", "fu_good": "✅ Update: the checks passed — {refs} ready to merge"},
    "levantine": {"done": "✅ خلص", "running": "الفحوصات (البناء ورحلة المستخدم) لسا شغّالة — النتيجة بتنزل عالـPR، "
                                             "وما بتوصلك رسالة تانية إلا إذا غيّرت شي.",
                  "status": {"journey_failed": "رحلة المستخدم فشلت — التفاصيل بالـPR",
                             "fix_red": "الفحص بيّن إنه المشكلة لسّا موجودة بعد التعديل — التفاصيل بالـPR",
                             "journey_not_run": "ما قدر Squad يشغّل نسخة من المنتج ليجرّب التعديل — التفاصيل بالـPR",
                             "contract_mismatch": "في طلبات من الواجهة ما إلها مقابل بالسيرفر — التفاصيل بالـPR",
                             "needs_migration": "ناقصه ملف تغيير قاعدة البيانات — التفاصيل بالـPR",
                             "ci_red": "فحص الـCI فشل — التفاصيل بالـPR",
                             "gate_red": "فحوصات Squad على التعديل فشلت — التفاصيل تحت وبالـPR",
                             "build_red": "بناء Squad فشل — التفاصيل بالـPR",
                             "build": "ما قدر Squad يتأكد من البناء — التفاصيل بالـPR",
                             "static": "انبنى، بس فحوصات المستودع نفسه ما قدرت تشتغل — التفاصيل بالـPR",
                             "visual_regression": "صور الصفحات بيّنت مشكلة بالشكل — التفاصيل بالـPR",
                             "other": "لسا مسودة — السبب بالـPR",
                             "wait": "الفحوصات لسا شغّالة — النتيجة بتنزل عالـPR"},
                  "fu_bad": "⚠️ تحديث: {what} ({refs})", "fu_good": "✅ تحديث: الفحوصات نجحت — {refs} جاهز للدمج"},
    "msa": {"done": "✅ اكتمل", "running": "الفحوصات (البناء ومسار المستخدم) ما زالت جارية — تُنشر النتيجة في طلب الدمج، "
                                       "ولن نراسلك مجددًا إلا إذا غيّرت شيئًا.",
            "status": {"journey_failed": "فشل فحص مسار المستخدم — التفاصيل في طلب الدمج",
                       "fix_red": "أظهر الفحص أن المشكلة ما زالت قائمة بعد التعديل — التفاصيل في طلب الدمج",
                       "journey_not_run": "تعذّر تشغيل نسخة من المنتج لتجربة التعديل — التفاصيل في طلب الدمج",
                       "contract_mismatch": "توجد طلبات من الواجهة بلا مسار مقابل في الخادم — التفاصيل في طلب الدمج",
                       "needs_migration": "ملف تغيير قاعدة البيانات ناقص — التفاصيل في طلب الدمج",
                       "ci_red": "فشل فحص CI — التفاصيل في طلب الدمج",
                       "gate_red": "فشلت فحوصات Squad على التعديل — التفاصيل أدناه وفي طلب الدمج",
                       "build_red": "فشل بناء Squad — التفاصيل في طلب الدمج",
                       "build": "تعذّر التحقق من البناء — التفاصيل في طلب الدمج",
                       "static": "بُني، لكن تعذّر تشغيل فحوصات المستودع نفسه — التفاصيل في طلب الدمج",
                       "visual_regression": "أظهرت صور الصفحات مشكلة في الشكل — التفاصيل في طلب الدمج",
                       "other": "ما زال مسودة — السبب في طلب الدمج",
                       "wait": "الفحوصات ما زالت جارية — تُنشر النتيجة في طلب الدمج"},
            "fu_bad": "⚠️ تحديث: {what} ({refs})", "fu_good": "✅ تحديث: نجحت الفحوصات — {refs} جاهز للدمج"},
}
STATIC_NOT_RUN = "static_not_run"   # with_static_kind(): built, the repo's own checks could not run
# sq-merge-safety: «the fix did not work» first — it is the one thing the owner must know
_STATUS_ORDER = (("fix_red", "fix_red"), ("journey_failed", "journey_failed"), ("journey_not_run", "journey_not_run"),
                 ("contract_mismatch", "contract_mismatch"),
                 ("needs_migration", "needs_migration"), ("gate_red", "gate_red"), ("ci_red", "ci_red"),
                 ("build_red", "build_red"),
                 ("visual_regression", "visual_regression"), (STATIC_NOT_RUN, "static"), ("unverified", "build"),
                 ("build_oom", "build"),
                 ("redgreen_not_built", "build"))
_FU = {
    "en": {"journey_failed": "the user-journey check still fails", "build_red": "the build still fails",
           "fix_red": "the reported problem still happens after the change",
           "journey_not_run": "Squad could not start the product to try the change",
           "ci_red": "the CI check still fails", "build": "Squad could not confirm that it builds",
           "gate_red": "it is NOT ready — Squad's own checks on the change still fail (details below)",
           "static": "it builds in Squad's sandbox, but the repository's own checks (linters / type checker) could "
                     "not run, so it is not verified",
           "contract_mismatch": "some front-end calls still have no matching server route",
           "needs_migration": "the database migration is still missing",
           "visual_regression": "the page screenshots still show a visual problem", "other": "it is not ready yet",
           "tried": " after Squad's own repair attempts", "line": "⚠️ Update: {what}{tried} ({refs})"},
    "levantine": {"journey_failed": "فحص رحلة المستخدم لسا فاشل", "build_red": "البناء لسا فاشل",
                  "fix_red": "المشكلة لسّا بتصير بعد التعديل",
                  "journey_not_run": "ما قدر Squad يشغّل المنتج ليجرّب التعديل",
                  "ci_red": "فحص الـCI لسا فاشل", "build": "ما قدر Squad يتأكد إنه بينبني",
                  "gate_red": "مش جاهز — فحوصات Squad على التعديل لسا فاشلة (التفاصيل تحت)",
                  "static": "بينبني عنا، بس فحوصات المستودع نفسه (الـ linters وفحص الأنواع) ما قدرت تشتغل، فما تأكّد",
                  "contract_mismatch": "في طلبات من الواجهة لسا ما إلها مقابل بالسيرفر",
                  "needs_migration": "لسا ناقصه ملف تغيير قاعدة البيانات",
                  "visual_regression": "صور الصفحات لسا بتبيّن مشكلة بالشكل", "other": "لسا مش جاهز",
                  "tried": " بعد ما Squad حاول يصلّحه لحاله", "line": "⚠️ تحديث: {what}{tried} ({refs})"},
    "msa": {"journey_failed": "ما زال فحص مسار المستخدم يفشل", "build_red": "ما زال البناء يفشل",
            "fix_red": "ما زالت المشكلة تحدث بعد التعديل",
            "journey_not_run": "تعذّر تشغيل المنتج لتجربة التعديل",
            "ci_red": "ما زال فحص CI يفشل", "build": "تعذّر التأكد من البناء",
            "gate_red": "غير جاهز — ما زالت فحوصات Squad على التعديل تفشل (التفاصيل أدناه)",
            "static": "يُبنى في بيئة Squad، لكن تعذّر تشغيل فحوصات المستودع نفسه (أدوات الفحص وفحص الأنواع)، فلم يُتحقَّق منه",
            "contract_mismatch": "ما زالت طلبات من الواجهة بلا مسار مقابل في الخادم",
            "needs_migration": "ما زال ملف تغيير قاعدة البيانات ناقصًا",
            "visual_regression": "ما زالت صور الصفحات تُظهر مشكلة في الشكل", "other": "لم يجهز بعد",
            "tried": " بعد محاولات Squad لإصلاحه بنفسه", "line": "⚠️ تحديث: {what}{tried} ({refs})"},
}


def with_static_kind(an: Any, kinds: list) -> list:
    """PURE. An «unverified» PR whose build was green but whose repository checks could not run says THAT (pytest
    #14853 run 3: «could not confirm that it builds» although it built and only the static checks did not run)."""
    a = an if isinstance(an, dict) else {}
    ks = list(kinds or [])
    if "unverified" not in ks or STATIC_NOT_RUN in ks:
        return ks
    recs = [v for k, v in a.items() if str(k).startswith("sg_build:") and isinstance(v, dict)]
    if recs and all(str(v.get("verdict") or "") in ("green", "green_build") for v in recs) \
            and any(str(v.get("static") or "") == "not_run" for v in recs):
        return [STATIC_NOT_RUN, *ks]
    return ks


def static_chat_line(an: Any) -> str:
    """PURE. The static-check repair rounds for the chat («Static checks: round 1 6→2, round 2 2→0 ✅»), one line per
    PR build that ran a repair ('' = none ran) — agent/ci/static_repair.py, pytest #14853 run 4."""
    a = an if isinstance(an, dict) else {}
    lines = [str(v.get("static_chat") or "").strip() for k, v in sorted(a.items())
             if str(k).startswith("sg_build:") and isinstance(v, dict)]
    return "\n".join(dict.fromkeys(x for x in lines if x))


def gate_chat_lines(an: Any) -> str:
    """PURE. The strict «ready» gate's per-check lines (✅ / ❌ / ⚠️ — which checks ran, failed, could not run) of every
    PR build, for the chat (agent/ci/preflight._ready_gates)."""
    a = an if isinstance(an, dict) else {}
    lines = [str(x).strip() for k, v in sorted(a.items()) if str(k).startswith("sg_build:") and isinstance(v, dict)
             for x in v.get("gate_lines") or []]
    return "\n".join(dict.fromkeys(x for x in lines if x))


def repair_ran(an: Any) -> bool:
    """PURE. Squad really tried to repair something: a journey code repair / setup re-derivation, or a sandbox
    build / static-check self-heal round (sg_build iterations > 0). A build attempt (tries) or a journey record
    that only says «rewalk not run» is no repair (pytest #14853 run 2: «… after Squad's own repair attempts»
    while nothing was ever repaired)."""
    a = an if isinstance(an, dict) else {}
    jr = a.get("journey") if isinstance(a.get("journey"), dict) else {}
    sr = jr.get("self_repair") if isinstance(jr.get("self_repair"), dict) else {}
    if any(isinstance(x, dict) and x.get("kind") in ("code_repair", "setup_rederive") for x in sr.get("actions") or []):
        return True
    return any(str(k).startswith("sg_build:") and isinstance(v, dict) and int(v.get("iterations") or 0) > 0
               for k, v in a.items())


def fu_verdict_on(tenant_id: str = "") -> bool:
    return True


def verdict_line(kinds: list, refs: str, lang: str = "en", dialect: str = "", tried: bool = False) -> str:
    """PURE. The honest final verdict after Squad's repair attempts — what is still wrong, never a task."""
    ar = str(lang or "").lower().startswith("ar")
    t = _FU["en"] if not ar else (_FU["msa"] if dialect == "msa" else _FU["levantine"])
    ks = [str(k or "").lower() for k in kinds or [] if k]
    key = next((w for k, w in _STATUS_ORDER if k in ks), "other")
    what = t.get(key) or t["other"]
    tried = tried and key != "fix_red"    # «still happens after the change» already says what was tried
    return t["line"].format(what=what, tried=t["tried"] if tried else "", refs=refs)


def table(lang: str, dialect: str = "") -> dict:
    if str(lang or "").lower().startswith("ar"):
        return _T["msa"] if dialect == "msa" else _T["levantine"]
    return _T["en"]


def status_line(reason_kinds: list, lang: str = "en", dialect: str = "") -> str:
    """PURE. The one honest status line for held PRs (what is true now; never a task); '' when nothing holds."""
    kinds = [str(k or "").lower() for k in reason_kinds or [] if k]
    if not kinds:
        return ""
    t = table(lang, dialect)["status"]
    for k, what in _STATUS_ORDER:
        if k in kinds:
            return t[what]
    if all(k in WAIT_KINDS for k in kinds):
        return t["wait"]
    return t["other"]


def early_message(prs: list, *, lang: str = "en", dialect: str = "", no_pr: Optional[list] = None,
                  running: bool = True) -> str:
    """PURE. The final at PRs-open: title + one line per PR + repos without a PR + the checks-running line
."""
    from v2 import owner_final as _of  # noqa: PLC0415
    from v2 import owner_minimal as _om  # noqa: PLC0415
    t = table(lang, dialect)
    lines = [_om._table(lang, dialect)["review"] if no_pr else t["done"]]
    seen: set = set()
    for u in prs or []:
        if u and _om.norm(u) not in seen:
            seen.add(_om.norm(u))
            lines.append(f"• {u}")
    lines += _of.no_pr_lines(no_pr or [], lang, dialect)
    if running:
        lines.append(t["running"])
    return "\n".join(lines)


def real_hold(an: dict, prs: list) -> tuple:
    """(held, kinds) ignoring reasons that end by themselves and builds still running in the background."""
    from v2 import owner_minimal as _om  # noqa: PLC0415
    held, kinds = _om.held_state(an or {}, prs, {"unverified": False})
    building = bool(builds_pending(an))
    real = list(dict.fromkeys(k for k in kinds if k and k not in WAIT_KINDS and not (building and k == "unverified")))
    return bool(held and real), real


def followup_line(held: bool, kinds: list, prs: list, lang: str = "en", dialect: str = "",
                  verdict: bool = False, tried: bool = False) -> str:
    """PURE. ONE short line when the verdict changed after the final."""
    from v2 import owner_minimal as _om  # noqa: PLC0415
    t = table(lang, dialect)
    sep = "، " if str(lang or "").lower().startswith("ar") else ", "
    refs = sep.join(_om.pr_ref(u) for u in prs or [] if u)
    if held and verdict:
        return verdict_line(kinds, refs, lang, dialect, tried)
    if held:
        return t["fu_bad"].format(what=status_line(kinds, lang, dialect) or t["status"]["other"], refs=refs)
    return t["fu_good"].format(refs=refs)


def _prs_of(results: Any) -> list:
    from v2 import owner_minimal as _om  # noqa: PLC0415
    prs: list = []
    for r in results or []:
        u = str((r or {}).get("pr_url") or "") if isinstance(r, dict) else ""
        if u and _om.norm(u) not in {_om.norm(x) for x in prs}:
            prs.append(u)
    return prs


# ── send: the final at PRs-open, the one follow-up line ─────────────────
async def _send_bound(send: Callable[[str], Awaitable[Any]], text: str, session_id: str) -> Any:
    """send(text) with THIS spec's own request session bound: the final lands in the spec's
    own thread even when the same owner has a newer request running in the same chat (audit 2026-11-23:
    spec_3cc29b1a's final went into spec_27151e60's thread). A task with a copied context: the binding never
    leaks to the caller."""
    import asyncio  # noqa: PLC0415
    import contextvars  # noqa: PLC0415
    try:
        from job_queue.durable_runner import job_session_bind_on  # noqa: PLC0415
        bind = bool(session_id) and job_session_bind_on()
    except Exception as e:  # noqa: BLE001
        _log.debug("final_no_wait.bind_flag_failed", error=type(e).__name__)
        bind = False
    if not bind:
        return await send(text)

    async def _go() -> Any:
        from v2 import request_anchor as _ra  # noqa: PLC0415
        _ra.bind_session(session_id)
        return await send(text)
    return await asyncio.get_running_loop().create_task(_go(), context=contextvars.copy_context())


async def send_early(*, spec_id: str, session: Optional[dict], results: Any, send: Callable[[str], Awaitable[Any]],
                     code_done_at: Optional[float] = None, get_spec: Optional[Callable] = None,
                     update_spec: Optional[Callable] = None, claim: Optional[Callable] = None,
                     phone: str = "", channel: str = "", chat_id: str = "") -> bool:
    """finalize, right after the PRs are open: the short final to the request's thread, once. True = sent (now or
    before) or armed on the repos' CI. Only with
    owner-chat-minimal + result-card-settled (the long card follows on the PR)."""
    try:
        tid = str((session or {}).get("tenant_id") or "")
        if not spec_id or not on(tid):
            return False
        from v2 import owner_minimal as _om  # noqa: PLC0415
        from v2.orchestration import result_settle as _rs  # noqa: PLC0415
        if not _om.enabled(tid) or not _rs.enabled(tid):
            return False
        prs = _prs_of(results)
        if not prs:
            return False
        if get_spec is None:
            from v2.spec import get_spec  # noqa: PLC0415
        if update_spec is None:
            from v2.spec import update_spec  # noqa: PLC0415
        spec = get_spec(spec_id) or {}
        an = _an(spec)
        st = fresh_state(an, spec)
        if st.get("final_at"):
            return True
        if claim is None:
            from utils.once import claim_once as claim  # noqa: PLC0415
        ckey = f"final_nowait:{spec_id}:{run_key(spec)}"
        if not claim(ckey, 900):
            return True
        _om.mark_finished(spec_id, get_spec=get_spec, update_spec=update_spec)
        from v2 import owner_final as _of  # noqa: PLC0415
        lang, dialect = _om.lang_dialect(session)
        no_pr = _of.repos_without_pr(str(spec.get("session_id") or (session or {}).get("id") or ""), prs)
        from v2.orchestration import final_ci_gate as _fcg  # noqa: PLC0415
        gated = _fcg.on(tid)
        if gated:   # a repo with CI on this PR → the final waits for that CI (tick sends it)
            info = await _fcg.classify(prs)
            if _fcg.any_ci(info):
                _fcg.arm(spec_id, info, prs=prs, lang=lang, dialect=dialect, no_pr=no_pr, session=session, phone=phone,
                         channel=channel, chat_id=chat_id, get_spec=get_spec, update_spec=update_spec)
                return True
        text = early_message(prs, lang=lang, dialect=dialect, no_pr=no_pr, running=not gated)
        from v2.orchestration import final_ready as _fr  # noqa: PLC0415 — ✅ only when ready
        rw = await _fr.hold_final(spec_id, prs, lang=lang, dialect=dialect, no_pr=no_pr, tenant_id=tid,
                                  get_spec=get_spec)
        text = rw["text"] if rw else text
        from v2 import owner_db_note as _odn  # noqa: PLC0415 — sq-merge-safety: the database line (lane A), once
        text = _odn.append(text, spec_id=spec_id, an=an, prs=prs, lang=lang, dialect=dialect, update_spec=update_spec)
        try:
            with _om.allow(_om.FINAL):
                await _send_bound(send, text, str(spec.get("session_id") or (session or {}).get("id") or ""))
        except Exception:
            try:
                from utils.once import release  # noqa: PLC0415
                release(ckey)
            except Exception as e2:  # noqa: BLE001
                _log.debug("final_no_wait.release_failed", error=type(e2).__name__)
            raise
        cur = get_spec(spec_id) or spec
        st = fresh_state(_an(cur), cur)
        st.update(final_at=time.time(), prs=prs[:10], held_at_send=bool(no_pr) or bool(rw), lang=lang, text=text[:600],
                  **({_fr.KEY: rw["wait"]} if rw else {}))
        _save(spec_id, st, update_spec)
        _log.info("final_no_wait.final_sent", spec_id=spec_id[:16], prs=len(prs),
                  after_code_s=round(time.time() - code_done_at, 1) if code_done_at else None)
        return True
    except Exception as e:  # noqa: BLE001 — the dispatch at the end of finalize still sends it
        _log.warning("final_no_wait.send_early_failed", spec_id=str(spec_id)[:16], error=type(e).__name__)
        return False


def early_sent(an: Optional[dict], spec: Optional[dict] = None) -> Optional[dict]:
    """This run's early final (None = not sent in this run) — or the final armed on the repos' CI:
    either way finalize's own card goes to the PR and is never sent as the final."""
    st = _state(an)
    if spec is not None and str(st.get("run") or "") != run_key(spec):
        return None
    return st if st.get("final_at") or isinstance(st.get("ci_wait"), dict) else None


async def ci_arm_late(spec_id: str, rec: dict, session: Optional[dict], *, get_spec: Optional[Callable] = None,
                      update_spec: Optional[Callable] = None) -> Optional[dict]:
    """result_settle.dispatch when no early final went out (send_early skipped): final-ci-gate arms the final on
    the repos' CI instead of sending it now. The armed state, or None (no CI → send now as before). Never raises."""
    try:
        from v2.orchestration import final_ci_gate as _fcg  # noqa: PLC0415
        tid = str((session or {}).get("tenant_id") or "")
        prs = [u for u in (rec or {}).get("prs") or [] if u]
        if not spec_id or not prs or not _fcg.on(tid):
            return None
        info = await _fcg.classify(prs)
        if not _fcg.any_ci(info):
            return None
        if get_spec is None:
            from v2.spec import get_spec  # noqa: PLC0415
        if update_spec is None:
            from v2.spec import update_spec  # noqa: PLC0415
        from v2 import owner_minimal as _om  # noqa: PLC0415
        lang, dialect = _om.lang_dialect(session, str((rec or {}).get("lang") or ""))
        _om.mark_finished(spec_id, get_spec=get_spec, update_spec=update_spec)
        _fcg.arm(spec_id, info, prs=prs, lang=lang, dialect=dialect, no_pr=[], session=session, get_spec=get_spec,
                 update_spec=update_spec)
        return _state(_an(get_spec(spec_id)))
    except Exception as e:  # noqa: BLE001 — send now as before
        _log.warning("final_no_wait.ci_arm_late_failed", spec_id=str(spec_id)[:16], error=type(e).__name__)
        return None


async def followup(spec_id: str, *, send: Optional[Callable] = None, get_spec: Optional[Callable] = None,
                   update_spec: Optional[Callable] = None, claim: Optional[Callable] = None,
                   now: Optional[float] = None, session: Optional[dict] = None, ignore_quiet: bool = False) -> str:
    """When nothing runs any more: ONE short line in the thread if the verdict changed since the final.
    ignore_quiet: the journey was closed by Squad itself (PRs merged / time cap / orphan) — its quiet stamp is
    about that close, not an operator's re-run, so the one verdict line may still go out.
    → 'sent' | 'same' | 'pending' | 'expired' | ''. Never raises."""
    try:
        if get_spec is None:
            from v2.spec import get_spec  # noqa: PLC0415
        if update_spec is None:
            from v2.spec import update_spec  # noqa: PLC0415
        from v2.orchestration import result_settle as _rs  # noqa: PLC0415
        from v2.orchestration import success_gate as sg  # noqa: PLC0415
        spec = get_spec(spec_id) or {}
        tid = str(spec.get("tenant_id") or "")
        if not on(tid):
            return ""
        an = _an(spec)
        st = _state(an)
        rec = an.get(_rs.KEY) if isinstance(an.get(_rs.KEY), dict) else {}
        sent_at = float(st.get("final_at") or st.get("sent_at") or 0)
        if not sent_at or st.get("followup_at") or not st.get("finalize_done_at"):
            return ""
        now = time.time() if now is None else now
        from v2.orchestration import final_ready as _fr  # noqa: PLC0415 — the ✅ once ready
        if _fr.waiting(st):
            return await _fr.followup(spec_id, spec, st, now, pending=bool(_rs.pending(an, now=now) or
                                                                       builds_pending(an, now)),
                                      send=send, session=session, get_spec=get_spec, update_spec=update_spec)
        if _rs.pending(an, now=now) or builds_pending(an, now):
            if now - sent_at > _FOLLOWUP_GIVE_UP_S:
                st["followup_at"], st["followup"] = now, "expired"
                _save(spec_id, st, update_spec)
                return "expired"
            return "pending"
        g = an.get(sg.GATE_KEY) or {}
        prs = list(st.get("prs") or rec.get("prs") or [])
        if not prs:
            from v2 import owner_minimal as _om  # noqa: PLC0415
            prs = _om.pr_urls_of(spec)
        from v2.orchestration import final_ci_gate as _fcg  # noqa: PLC0415
        if _fcg.on(tid):   # journeys / Squad's build never post — only a real code bug Squad fixed
            return await _ci_gate_followup(spec_id, spec, st, prs, now, send=send, session=session, claim=claim,
                                           get_spec=get_spec, update_spec=update_spec)
        held, kinds = real_hold(an, prs)
        if held == bool(st.get("held_at_send")) or (sg.is_quiet(g) and not ignore_quiet):
            st["followup_at"], st["followup"] = now, "same"
            _save(spec_id, st, update_spec)
            return "same"
        if claim is None:
            from utils.once import claim_once as claim  # noqa: PLC0415
        if not claim(f"final_nowait_fu:{spec_id}", 900):
            return ""
        from v2 import owner_minimal as _om  # noqa: PLC0415
        if session is None:
            try:
                import db  # noqa: PLC0415
                session = db.get_v2_session_by_id(str(spec.get("session_id") or "")) or {}
            except Exception as e:  # noqa: BLE001
                _log.debug("final_no_wait.session_failed", error=type(e).__name__)
                session = {}
        lang, dialect = _om.lang_dialect(session, str(st.get("lang") or rec.get("lang") or ""))
        tried = repair_ran(an)
        line = followup_line(held, with_static_kind(an, kinds), prs, lang, dialect, verdict=fu_verdict_on(tid),
                             tried=tried)
        _scl = static_chat_line(an)
        if _scl:
            line = f"{line}\n{_scl}"
        _gcl = gate_chat_lines(an)          # which checks ran / failed / could not run
        if _gcl:
            line = f"{line}\n{_gcl}"
        from v2.orchestration import spec_status as _ss  # noqa: PLC0415 — sa-fixes2: one status, one verdict
        said = _ss.ATTENTION if held else _ss.READY
        ok_say, why = _ss.allow(an, said, now=now, prs=prs, kinds=kinds if held else None, tenant_id=tid)
        if not ok_say and why.startswith("checks_running") and now - sent_at <= _FOLLOWUP_GIVE_UP_S:
            return "pending"
        if not ok_say:
            st.update(followup_at=now, followup="same")
            _save(spec_id, st, update_spec)
            _log.info("final_no_wait.followup_suppressed", spec_id=spec_id[:16], why=why)
            return "same"
        from v2 import owner_db_note as _odn  # noqa: PLC0415 — sq-merge-safety: the database line (lane A), once
        line = _odn.append(line, spec_id=spec_id, an=an, prs=prs, lang=lang, dialect=dialect, update_spec=update_spec)
        with _om.allow(_om.FINAL):
            await sg._send(g, line, send, spec=spec, where="final_followup")
        _ss.record(spec_id, said, "final_followup", kinds=kinds if held else [], update_spec=update_spec)
        st = _state(_an(get_spec(spec_id)))
        st.update(followup_at=time.time(), followup="sent", followup_text=line[:300])
        _save(spec_id, st, update_spec)
        _log.info("final_no_wait.followup_sent", spec_id=spec_id[:16], held=held, kinds=",".join(kinds)[:120])
        return "sent"
    except Exception as e:  # noqa: BLE001
        _log.warning("final_no_wait.followup_failed", spec_id=str(spec_id)[:16], error=type(e).__name__)
        return ""


async def _ci_gate_followup(spec_id: str, spec: dict, st: dict, prs: list, now: float, *, send: Optional[Callable],
                            session: Optional[dict], claim: Optional[Callable], get_spec: Callable,
                            update_spec: Callable) -> str:
    """the one later line exists only when a check found a real bug in the code and Squad fixed it
    on the PR; a failed journey / Squad build stays on the PR. → 'sent' | 'same' | ''."""
    from v2.orchestration import final_ci_gate as _fcg  # noqa: PLC0415
    from v2.orchestration import success_gate as sg  # noqa: PLC0415
    fixed = _fcg.code_fix_prs(_an(spec), prs)
    if not fixed or not st.get("final_at"):
        if st.get("final_at"):
            st["followup_at"], st["followup"] = now, "same"
            _save(spec_id, st, update_spec)
        return "same" if st.get("final_at") else ""
    if claim is None:
        from utils.once import claim_once as claim  # noqa: PLC0415
    if not claim(f"final_nowait_fu:{spec_id}", 900):
        return ""
    from v2 import owner_minimal as _om  # noqa: PLC0415
    if session is None:
        try:
            import db  # noqa: PLC0415
            session = db.get_v2_session_by_id(str(spec.get("session_id") or "")) or {}
        except Exception as e:  # noqa: BLE001
            _log.debug("final_no_wait.session_failed", error=type(e).__name__)
            session = {}
    lang, dialect = _om.lang_dialect(session, str(st.get("lang") or ""))
    line = _fcg.fixed_line(fixed, lang, dialect)
    g = _an(spec).get(sg.GATE_KEY) or {}
    with _om.allow(_om.FINAL):
        await sg._send(g, line, send, spec=spec, where="final_followup")
    st = _state(_an(get_spec(spec_id)))
    st.update(followup_at=time.time(), followup="sent", followup_text=line[:300])
    _save(spec_id, st, update_spec)
    _log.info("final_no_wait.code_fix_followup_sent", spec_id=spec_id[:16], prs=len(fixed))
    return "sent"


_SQL_OPEN = ("SELECT id FROM specs WHERE analysis ? 'final_nowait' "
             "AND (analysis->'final_nowait'->>'followup_at') IS NULL "
             "AND updated_at > NOW() - INTERVAL '2 days' ORDER BY updated_at ASC LIMIT 40")


def _orphan_build(st: dict, now: float) -> bool:
    """PURE. A deferred build that no live task runs (worker restarted) and may be started again (≤ 2 tries)."""
    if not st.get("finalize_done_at"):
        return False
    for b in (st.get("builds") or {}).values():
        if not isinstance(b, dict) or int(b.get("tries") or 0) >= 2:
            continue
        if build_dead(b, now):
            return True
    return False


def _stale_builds(st: dict, now: float) -> list:
    """PURE. Project ids whose deferred build no task runs any more and that may not be started again (2 tries used):
    they must END (sq-banner-pr: a PR never sits at «not built yet» for ever)."""
    out = []
    if not st.get("finalize_done_at"):
        return out
    for pid, b in (st.get("builds") or {}).items():
        if isinstance(b, dict) and int(b.get("tries") or 0) >= 2 and build_dead(b, now):
            out.append(pid)
    return out


async def _end_stale(sid: str, pids: list, now: float, *, get_spec: Callable, update_spec: Optional[Callable] = None,
                     regate: Optional[Callable] = None) -> None:
    """The stale deferred builds end as 'timeout' (honest evidence: the hold says the build did not finish in time),
    then the gate runs again so the PR text says so. hold-build-state. Never raises."""
    try:
        from v2.orchestration import hold_build_state as _hbs  # noqa: PLC0415
        if not _hbs.on():
            return
        from v2.orchestration import success_gate as sg  # noqa: PLC0415
        st = _state(_an(get_spec(sid)))
        for pid in pids:
            b = (st.get("builds") or {}).get(pid) or {}
            st.setdefault("builds", {})[pid] = {**b, "state": "done", "at": now, "verdict": "", "why": "timeout"}
            sg.record_build(sid, pid, "timeout")
        _save(sid, st, update_spec)
        _log.info("final_no_wait.stale_builds_ended", spec_id=sid[:16], projects=",".join(p[:10] for p in pids))
        await (regate or sg.regate_spec_by_id)(sid)
    except Exception as e:  # noqa: BLE001
        _log.warning("final_no_wait.end_stale_failed", error=type(e).__name__)


async def sweep_once(*, fetch_rows: Optional[Callable] = None, now: Optional[float] = None,
                     get_spec: Optional[Callable] = None, start: Optional[Callable] = None,
                     ci_tick: Optional[Callable] = None) -> dict:
    """success_gate_sweep (worker, every 2 min): restart-orphaned deferred builds are started again, and every
    request whose checks ended gets its follow-up decision. Never raises."""
    out = {"scanned": 0, "rekicked": 0, "followups": 0}
    try:
        if fetch_rows is None:
            import db  # noqa: PLC0415

            def fetch_rows():
                return db.fetch_all(_SQL_OPEN) or []
        if get_spec is None:
            from v2.spec import get_spec  # noqa: PLC0415
        now = time.time() if now is None else now
        for r in fetch_rows():
            sid = str(r.get("id") or "")
            out["scanned"] += 1
            spec = get_spec(sid) or {}
            tid = str(spec.get("tenant_id") or "")
            if not on(tid):
                continue
            st = _state(_an(spec))
            if _orphan_build(st, now):
                if sid not in _running and (start or start_builds)(sid, tid):
                    out["rekicked"] += 1
                continue
            stale = [] if sid in _running else _stale_builds(st, now)
            if stale:
                await _end_stale(sid, stale, now, get_spec=get_spec)
                out["ended"] = out.get("ended", 0) + 1
                continue
            from v2.orchestration import final_ci_gate as _fcg  # noqa: PLC0415
            if _fcg.waiting(st):   # the final armed on CI goes out when CI ends / the cap
                if await (ci_tick or _fcg.tick)(sid, get_spec=get_spec, now=now) == "sent":
                    out["ci_finals"] = out.get("ci_finals", 0) + 1
                continue
            if await followup(sid, get_spec=get_spec, now=now) == "sent":
                out["followups"] += 1
    except Exception as e:  # noqa: BLE001
        _log.warning("final_no_wait.sweep_failed", error=type(e).__name__)
    return out


__all__ = ["KEY", "WAIT_KINDS", "bounded", "budget_s", "builds_pending", "defer_build", "early_message",
           "early_sent", "finalize_done", "followup", "followup_line", "on", "real_hold", "run_builds", "send_early",
           "start_builds", "status_line", "sweep_once", "table"]
