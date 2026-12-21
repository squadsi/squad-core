"""sq-audit-fixes 2026-11-23 (owner, audit of 11-23 13:3x) — general fixes for all tenants, flags default on.

1. spec_3cc29b1a's final «✅ خلص sso#63 / acmeapp#146» went into spec_27151e60's thread
   (same owner DM): a durable job never bound its own session → sends resolved the owner's NEWEST session.
   a 551-char step post was cut to its 90-char title (description line dropped).
2. journeys stayed "running" with every PR merged; now closed + one follow-up.
3. acmeapp (Angular 22) built on Node 20 → «requires a minimum Node.js v22.22.3».
4. heavy-subprocess / deadman-hard-exit / worker OOM 04:02 (k-means), starvation,
   deadman exit no-op, journey front heap.
"""
from __future__ import annotations

import asyncio

import pytest

# ── 1. two concurrent specs of the SAME owner in the SAME DM ─────────────────────────────────────────────
SESS = {
    "sess-A": {"id": "sess-A", "phone": "U_ALEX", "channel": "slack", "chat_id": "D0B2X", "tenant_id": "t1",
               "state": "completed"},
    "sess-B": {"id": "sess-B", "phone": "U_ALEX", "channel": "slack", "chat_id": "D0B2X", "tenant_id": "t1",
               "state": "executing"},       # the NEWER request — the old fallback picked this one for both
}


@pytest.fixture
def two_sessions(monkeypatch):
    import db
    monkeypatch.setattr(db, "get_v2_session_by_id", lambda sid: dict(SESS[sid]) if sid in SESS else None,
                        raising=False)

    class _Cur:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def execute(self, *a, **k):
            pass

        def fetchone(self):
            return dict(SESS["sess-B"])          # "the owner's newest session in this chat"
    monkeypatch.setattr(db, "get_cursor", lambda *a, **k: _Cur(), raising=False)
    return SESS


def test_two_concurrent_jobs_each_resolve_their_own_session(two_sessions):
    from job_queue import durable_runner as dr
    from v2 import request_anchor as ra
    seen: dict = {}

    async def handler(job, ctx):
        for _ in range(3):
            await asyncio.sleep(0)                # interleave the two jobs
        s = await asyncio.to_thread(ra.resolve_session_sync, "U_ALEX", "slack", "D0B2X")
        seen[job["id"]] = s["id"]

    class Ctx:
        def __init__(self, sid):
            self.payload = {"sid": sid}

    async def main():
        await asyncio.gather(
            asyncio.create_task(dr._bound_to_request(handler, {"id": "job-A", "tenant_id": "t1"}, Ctx("sess-A"))),
            asyncio.create_task(dr._bound_to_request(handler, {"id": "job-B", "tenant_id": "t1"}, Ctx("sess-B"))))
        return ra.current_session_id()
    outer = asyncio.run(main())
    assert seen == {"job-A": "sess-A", "job-B": "sess-B"}
    assert outer == ""                            # the binding never leaks to the runner loop


def test_send_early_posts_into_the_specs_own_thread(two_sessions):
    from v2 import request_anchor as ra
    from v2.orchestration import final_no_wait as fnw
    got = []

    async def send(text):
        s = await asyncio.to_thread(ra.resolve_session_sync, "U_ALEX", "slack", "D0B2X")
        got.append((text, s["id"]))

    async def main():
        await fnw._send_bound(send, "✅ خلص — sso#63", "sess-A")   # spec A finishes while B runs (newer)
        return ra.current_session_id()
    assert asyncio.run(main()) == ""
    assert got == [("✅ خلص — sso#63", "sess-A")]


# ── 1b. the sanitizer never reduces a message to a stub ─────────────────────────────────────────────────
STEP = (":gear: الخطوة 3 من 3: التطبيق الرئيسي: إكمال إعادة إرسال OTP لـ direct-checkout و free-product\n\n"
        "في src/app/checkout/direct-checkout/direct-checkout.component.ts بنضيف زر «إعادة الإرسال» تحت خانة الرمز، "
        "وبيستعمل نفس خدمة الإرسال يلي بصفحة الدخول على السطر 120، وبنفس الشي بصفحة free-product مع عدّاد 60 ثانية "
        "قبل ما يقدر يطلب رمز جديد.")


# ── 2. a running journey with every PR merged / past the hard cap is closed + one follow-up ──────────────
def _row(sid, age_s, prs=("https://github.com/o/r/pull/1",)):
    import datetime as dt
    at = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(seconds=age_s)).isoformat()
    return {"id": sid, "tenant_id": "t1", "journey": {"status": "running", "at": at},
            "gate": {"prs": [{"url": u} for u in prs]}}


@pytest.fixture
def journey_env(monkeypatch):
    from v2.journey import resume as rs
    from v2.journey import run as jr
    rec, closed, fu = {}, [], []
    monkeypatch.setattr(jr, "_record", lambda sid, r, *a, **k: rec.__setitem__(sid, r))

    async def _close(sid, why, gate=None):
        closed.append((sid, why))
    monkeypatch.setattr(rs, "close", _close)

    async def _after(sid):
        fu.append(sid)
        return "same"
    monkeypatch.setattr(rs, "_after_close", _after)
    return rs, jr, rec, closed, fu


def test_all_merged_closes_now_and_follows_up(journey_env):
    rs, jr, rec, closed, fu = journey_env
    rows = [_row("spec_merged", 20 * 60), _row("spec_open", 20 * 60, ("https://github.com/o/r/pull/2",)),
            _row("spec_fresh", 60)]
    st = {"https://github.com/o/r/pull/1": "closed", "https://github.com/o/r/pull/2": "open"}
    out = asyncio.run(rs.close_done_or_overdue(rows, state_of=lambda u: st.get(u, "")))
    assert out == {"merged": ["spec_merged"], "capped": []}
    assert rec["spec_merged"]["status"] == "not_run" and rec["spec_merged"]["prs_closed"]
    assert "spec_open" not in rec and "spec_fresh" not in rec
    assert fu == ["spec_merged"]


def test_hard_cap_closes_even_a_run_owned_here(journey_env, monkeypatch):
    rs, jr, rec, closed, fu = journey_env
    cancelled = []

    class T:
        def done(self):
            return False

        def cancel(self):
            cancelled.append(1)
    rs._task_of["spec_slow"] = T()
    jr._active.add("spec_slow")
    rows = [_row("spec_slow", 2 * 3600, ("https://github.com/o/r/pull/9",))]
    out = asyncio.run(rs.close_done_or_overdue(rows, state_of=lambda u: "open"))
    assert out["capped"] == ["spec_slow"] and cancelled == [1] and "spec_slow" not in jr._active
    assert closed and "time limit (90 min)" in closed[0][1]
    assert fu == ["spec_slow"]


# ── 3. Node major from the project's engines ───────────────────────────────────────────────────────────






class _CB:
    def __init__(self, passed, tail):
        self.passed, self.logs_tail = passed, tail






# ── 4. heavy work in a capped child; k-means memory; deadman hard exit; front heap ─────────────────────
def test_kmeans_matches_and_stays_small():
    np = pytest.importorskip("numpy")
    from atlas import clustering as cl
    rng = np.random.default_rng(1)
    centers = rng.standard_normal((5, 64))
    X = np.concatenate([c + 0.05 * rng.standard_normal((40, 64)) for c in centers]).astype(np.float32)
    X /= np.linalg.norm(X, axis=1, keepdims=True)
    labels, cents = cl._kmeans_numpy(X, k=5, chunk=16)
    assert cents.shape == (5, 64)
    groups = [set(labels[i * 40:(i + 1) * 40].tolist()) for i in range(5)]
    assert all(len(g) == 1 for g in groups) and len({next(iter(g)) for g in groups}) == 5


def test_lifecycle_extract_capped_equals_inprocess(monkeypatch):
    from memory import lifecycle_graph as lg
    files = {f"src/Controllers/C{i}Controller.cs": ('[HttpGet("api/x%d")]\npublic class C%dController {}\n' % (i, i)) * 50
             for i in range(60)}
    monkeypatch.setattr(lg, "_CAPPED_MIN_CHARS", 10)
    assert lg.extract_all(files) == lg._extract_many(files)


def test_route_truth_capped_equals_inprocess_and_failure_is_unavailable(monkeypatch):
    from utils import capped_proc as cp
    from v2.contracts import route_truth as rt
    files = {"src/app/api.service.ts": "export class ApiService { constructor(private http: HttpClient) {}\n"
             "  load() { return this.http.get('/api/funnels'); }\n  save(x) { return this.http.post('/api/funnels', x); } }\n"}
    want = rt._extract_facts_inproc(dict(files))
    monkeypatch.setattr(rt, "CAPPED_MIN_CHARS", 10)
    assert rt.extract_facts(dict(files))["calls"] == want["calls"]

    def boom(*a, **k):
        raise cp.CappedError("memory")
    monkeypatch.setattr(cp, "run_capped", boom)
    got = rt.extract_facts(dict(files))
    assert got["unavailable"] and got["routes"] == [] and got["calls"] == []


def test_deadman_hard_exit_arms_gil_free_timer(monkeypatch):
    import faulthandler

    from job_queue import deadman as dm
    calls = []
    monkeypatch.setattr(faulthandler, "dump_traceback_later", lambda *a, **k: calls.append((a, k)))
    monkeypatch.setattr(faulthandler, "cancel_dump_traceback_later", lambda: calls.append("cancel"))
    monkeypatch.setitem(dm._DUMP, "hard", True)
    monkeypatch.setitem(dm._DUMP, "hard_after_s", 270)
    dm._rearm_dump()
    assert calls and calls[-1][0] == (270,) and calls[-1][1].get("exit") is True
    monkeypatch.setitem(dm._DUMP, "hard", False)
    monkeypatch.setitem(dm._DUMP, "on", True)
    dm._rearm_dump()
    assert calls[-1][1].get("exit") is not True


@pytest.mark.parametrize("res,remote,free,want", [
    ({"front_build_mb": 4096}, True, None, 6144),
    ({"front_build_mb": 12000}, True, None, 8192),
    ({"front_build_mb": 4096}, False, None, 3584),
    ({"front_build_mb": 4096}, False, 3000, 2232),
    ({"front_build_mb": 4096}, False, 1000, 1536),
])
def test_front_heap(res, remote, free, want, monkeypatch):
    from v2.journey import stackplan as sp
    assert sp.front_heap_mb(res, remote=remote, cgroup_free_mb=free) == want
