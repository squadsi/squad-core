"""Contract-engine P4 (Jev grey-zone shadow) + P5 (RED means something):
merge-time alert, merge order, receipts (no merge enforcement). No DB, no
network: fakes for db / httpx / Jev."""
from __future__ import annotations

import asyncio
import json
import sys
from unittest.mock import MagicMock

import pytest

from v2 import jev
from v2 import merged_final_state as mfs
from v2 import request_status as rs
from v2.contracts import contract_receipts as rc
from v2.contracts import contract_status as cs
from v2.contracts import jev_contract as jc
from v2.contracts import merge_guard as mg
from v2.contracts import merge_order as mo

pytestmark = pytest.mark.unit

CONS_FILE = (
    "import requests\n"
    "SAVE_CONTENT = '/api/courses/{course_id}/generated-content'\n"
    "\n"
    "def save(base, cid, body):\n"
    "    url = base + SAVE_CONTENT.format(course_id=cid)\n"
    "    return requests.post(url, json=body, timeout=10)\n"
)
CONTRACT = {"id": "save_content", "type": "http_api",
            "endpoint": {"method": "POST", "path": "/api/courses/{courseId}/generated-content"},
            "producer": {"project_id": "p_api", "todo_id": "t_api", "todo_idx": 0},
            "consumers": [{"project_id": "p_agent", "todo_id": "t_agent", "todo_idx": 1}]}


def _diff(path, body):
    lines = body.splitlines()
    return (f"diff --git a/{path} b/{path}\n--- /dev/null\n+++ b/{path}\n@@ -0,0 +1,{len(lines)} @@\n"
            + "".join(f"+{x}\n" for x in lines))


def _grey_box():
    row = {"contract_id": "save_content", "side": "consumer", "party_key": "t_agent",
           "reason": "unverifiable", "no_facts": True,
           "treaty_endpoint": ("POST", "/api/courses/{courseId}/generated-content")}
    return {"enforce_result": {"resolved": False, "residual": [row], "attempted": 0},
            "audit_catches": [], "finalize_diverged": False}


TODO_DIFFS = {"t_agent": {"app/client.py": _diff("app/client.py", CONS_FILE)}, 1: {}}


# ── P4: Jev contract shadow ────────────────────────────────────────────────

def test_scrub_and_static_segments():
    assert "sk-" not in jc.scrub("api_key = 'sk-abcdef1234567890abcdef'")
    assert "***" in jc.scrub("Authorization: Bearer abcdefghijklmnop")
    assert jc.static_segments("/api/courses/{courseId}/generated-content") == ["generated-content", "courses"]


def test_verify_evidence_requires_a_real_call_to_the_endpoint():
    files = jc.party_files(TODO_DIFFS["t_agent"], {})
    ep = "/api/courses/{courseId}/generated-content"
    assert jc.verify_evidence(files, "app/client.py", 6, method="POST", endpoint=ep)[0] is True
    ok, why = jc.verify_evidence(files, "app/client.py", 2, method="POST", endpoint=ep)
    assert not ok and "not an HTTP call" in why            # a constant is not a call
    ok, why = jc.verify_evidence(files, "app/client.py", 6, method="GET", endpoint=ep)
    assert not ok and "uses POST" in why                    # wrong verb
    assert jc.verify_evidence(files, "app/client.py", 99, method="POST", endpoint=ep)[0] is False


def _answers(noul, choice, conf=1.0):
    return {"calls": {"noul": noul}, "line": {"choice": choice, "confidence": conf}}


def test_decide_row_matrix(monkeypatch):
    monkeypatch.delenv("JEV_CONF_MIN", raising=False)
    files = jc.party_files(TODO_DIFFS["t_agent"], {})
    ep = "/api/courses/{courseId}/generated-content"
    cands = jc.candidates(files, ep)
    key_call = "L%d" % (1 + next(i for i, c in enumerate(cands) if c[1] == 6))
    key_const = "L%d" % (1 + next(i for i, c in enumerate(cands) if c[1] == 2))
    kw = dict(side="consumer", method="POST", endpoint=ep)
    assert jc.decide_row(_answers(0.97, key_call), cands, files, **kw)["verdict"] == "calls"
    r = jc.decide_row(_answers(0.97, key_const), cands, files, **kw)
    assert r["verdict"] == "abstain" and r["why"].startswith("evidence rejected")
    assert jc.decide_row(_answers(0.97, "NONE"), cands, files, **kw)["verdict"] == "abstain"
    assert jc.decide_row(_answers(0.6, key_call), cands, files, **kw)["verdict"] == "abstain"
    assert jc.decide_row(_answers(0.05, "NONE"), cands, files, **kw)["verdict"] == "not_calls"
    assert jc.decide_row(None, cands, files, **kw)["verdict"] == "abstain"


@pytest.fixture
def fake_jev(monkeypatch):
    calls = []

    def _ask_full(state, questions, **kw):
        calls.append((state, questions))
        assert "UNTRUSTED DATA" in state
        crit = questions["line"]["criteria"]
        key = next(k for k, v in crit.items() if v.endswith(":6"))
        return {"answers": _answers(0.96, key), "usage": {"input_tokens": 300, "output_tokens": 40},
                "model": "jev-test", "latency_ms": 12}
    monkeypatch.setattr(jev, "enabled", lambda: True)
    monkeypatch.setattr(jev, "ask_full", _ask_full)
    return calls


def test_jev_off_or_no_key_is_a_noop(monkeypatch):
    box = _grey_box()
    er, _ = asyncio.run(jc.finalize_hook(box, box["enforce_result"], [], contracts=[CONTRACT],
                                         todo_diffs=TODO_DIFFS, todo_projects={}))
    assert "jev_shadow" not in box and er is box["enforce_result"]
    monkeypatch.setattr(jev, "enabled", lambda: False)
    assert jc.judge(_grey_box(), contracts=[CONTRACT], todo_diffs=TODO_DIFFS, todo_projects={}) is None


# ── P5.1 (superseded 2026-10-22): no merge enforcement, no plan notice ──────

def test_status_is_the_verdict_only_never_an_enforcement_claim(monkeypatch):
    posted = []

    async def _post(**kw):
        posted.append(kw["description"])
        return True
    monkeypatch.setattr(cs, "post_commit_status", _post)
    er = {"resolved": False, "residual": [{"contract_id": "c", "reason": "wrong_method", "side": "consumer"}]}
    for diverged, reason in ((False, ""), (True, ""), (True, "contract c1: producer missing")):
        asyncio.run(cs.publish_spec_contract_statuses(
            pr_targets=[{"project_id": "p", "repo_full": "o/r", "github_token": "x", "sha": "a" * 40}],
            enforce_result=er if not diverged else {"resolved": True, "residual": []},
            audit_catches=[], resolve_repo_token=None, finalize_diverged=diverged,
            finalize_reason=reason))
    assert len(posted) == 3
    for d in posted:
        low = d.lower()
        assert "merge blocked" not in low and "not enforced" not in low and "don't merge" not in low
        assert d.startswith("Contract drift")


def test_no_branch_protection_code_paths_remain():
    import importlib.util
    import pathlib
    for mod in ("v2.contracts.branch_protection", "v2.contracts.auto_protect",
                "v2.contracts.enforceability"):
        assert importlib.util.find_spec(mod) is None, mod
    root = pathlib.Path(__file__).resolve().parents[1]
    for f in list((root / "v2").rglob("*.py")) + list((root / "api").rglob("*.py")):
        src = f.read_text(errors="ignore")
        assert '/protection"' not in src and "/protection/" not in src, f
        assert "SQ_" + "CONTRACT_ENFORCE_HONEST" not in src, f


def test_checkout_scan_keeps_the_route_registering_controller(tmp_path):
    """spec_984af46a/e9dbb034 shape: dozens of services mention 'course'; the
    16-file cap must keep the controller that REGISTERS the route."""
    from v2.contracts.full_files import scan_checkout
    ctl = tmp_path / "A.Api" / "Controllers"
    ctl.mkdir(parents=True)
    (ctl / "CourseController.cs").write_text('[Route("api/Courses")]\npublic class CourseController {\n'
                                              '  [HttpPost("course")]\n  public IActionResult Save() { return Ok(); }\n}\n')
    svc = tmp_path / "Z.Services"
    svc.mkdir()
    for i in range(30):
        (svc / f"Course{i:02d}Service.cs").write_text(f"// courses course helper {i}\nclass S{i} {{}}\n")
    out = scan_checkout(str(tmp_path), {"courses", "course"}, set())
    assert "@repo/A.Api/Controllers/CourseController.cs" in out


# ── P5.3: merge order (finalize side) ─────────────────────────────────────

PROD_CS = ("using Microsoft.AspNetCore.Mvc;\n[ApiController]\n[Route(\"api/short-courses\")]\n"
           "public class ShortCoursesController : ControllerBase\n{\n    [HttpGet]\n"
           "    public IActionResult List() { return Ok(new { success = true }); }\n}\n")
SC = {"id": "list_short", "type": "http_api", "endpoint": {"method": "GET", "path": "/api/short-courses"},
      "producer": {"project_id": "p_b2b", "todo_id": "t_b2b", "todo_idx": 0},
      "consumers": [{"project_id": "p_agent", "todo_id": "t_agent", "todo_idx": 1}]}
B2B_PR = "https://github.com/Acme/b2bService/pull/44"
AGENT_PR = "https://github.com/Acme/superagent/pull/23"


def test_merge_order_pairs_and_texts():
    diffs = {"t_b2b": {"Api/ShortCoursesController.cs": _diff("Api/ShortCoursesController.cs", PROD_CS)},
             "t_agent": {"app/c.py": _diff("app/c.py", "x = 1\n")}}
    projects = {"t_b2b": {"id": "p_b2b", "name": "b2bService"}, "t_agent": {"id": "p_agent", "name": "superagent"}}
    pairs = mo.pairs([SC], diffs, projects)
    assert pairs == [{"contract_id": "list_short", "endpoint": "GET /api/short-courses",
                      "producer_pid": "p_b2b", "consumer_pid": "p_agent"}]
    assert mo.pairs([SC], {"t_agent": diffs["t_agent"]}, projects) == []   # producer adds nothing
    rows = mo.resolved(pairs, {"p_b2b": B2B_PR, "p_agent": AGENT_PR})
    assert mo.resolved(pairs, {"p_agent": AGENT_PR}) == []
    s = mo.summary_block(rows)
    assert "Merge b2bService#44 before superagent#23" in s
    c = mo.pr_comment(rows, AGENT_PR)
    assert c.startswith(mo.MARKER) and "b2bService#44" in c and mo.pr_comment(rows, "https://x/pull/1") == ""


# ── P5.2 / P5.3: merge-time guard ─────────────────────────────────────────

ITEM = {"label": "List short courses", "endpoint": "GET /api/short-courses", "project_ids": ["p_b2b", "p_agent"],
        "tech": "server returns {success,data}, client expects a bare list",
        "todo": "make the client read data", "impact": "the list never loads"}


def _sess(verdict="violated", order=None, merged=None, lang="ar"):
    data = {"anchor": {"channel": "slack", "chat_id": "C1", "msg_id": "1.1", "root": "1.1", "lang": lang},
            "contract_verdict": {"spec_id": "spec_x", "verdict": verdict, "items": [ITEM] if verdict == "violated" else []}}
    if order:
        data["contract_merge_order"] = order
    if merged:
        data["merge_final"] = {"prs": {mg.norm(u): {"merged": True} for u in merged}}
    return {"id": "s1", "phone": "U1", "channel": "slack", "chat_id": "C1", "tenant_id": "t1",
            "state": "completed", "pr_url": "", "data": data}


ORDER = [{"endpoint": "GET /api/short-courses", "producer_pid": "p_b2b", "consumer_pid": "p_agent",
          "producer_pr": B2B_PR, "consumer_pr": AGENT_PR}]


def test_plan_red_order_and_grey():
    p = mg.plan(_sess(order=ORDER, merged=[AGENT_PR]), AGENT_PR, "p_agent")
    assert p["red"] == [ITEM] and p["order"] == [{"prod": "b2bService#44", "cons": "superagent#23",
                                                  "endpoint": "GET /api/short-courses"}]
    g = mg.plan(_sess(verdict="unverified", order=ORDER, merged=[AGENT_PR, B2B_PR]), AGENT_PR, "p_agent")
    assert g["red"] == [] and g["order"] == []          # GREY → no alert; producer merged → order fine


class _Store:
    def __init__(self, sessions, ms):
        self.sessions, self.ms = sessions, ms

    def fetch_all(self, sql, params=None):
        q = " ".join(sql.split())
        if q.startswith("SELECT DISTINCT session_id FROM milestones WHERE lower"):
            return [{"session_id": m["session_id"]} for m in self.ms if mfs.norm_url(m["pr_url"]) == params[0]]
        if q.startswith("SELECT DISTINCT pr_url FROM milestones WHERE session_id"):
            return [{"pr_url": m["pr_url"]} for m in self.ms if m["session_id"] == params[0]]
        return []

    def get_cursor(self):
        store = self

        class _C:
            row = None

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def execute(self, sql, params=None):
                q = " ".join(sql.split())
                if q.startswith("SELECT * FROM v2_sessions") or q.startswith("SELECT data FROM v2_sessions"):
                    self.row = json.loads(json.dumps(store.sessions.get(params[0])))
                elif "'{merge_final}'" in q:
                    store.sessions[params[1]]["data"]["merge_final"] = json.loads(params[0])
                elif "'{contract_merge_alerts}'" in q:
                    store.sessions[params[1]]["data"]["contract_merge_alerts"] = json.loads(params[0])

            def fetchone(self):
                return self.row
        return _C()


@pytest.fixture
def hook(monkeypatch):
    monkeypatch.delenv("LOCAL_SHADOW_MODE", raising=False)
    sent, reacts, dms = [], [], []

    def setup(session, ms, level="technical", approvers=1):
        store = _Store({"s1": session}, ms)
        fake = MagicMock()
        fake.fetch_all = store.fetch_all
        fake.get_cursor = store.get_cursor
        monkeypatch.setitem(sys.modules, "db", fake)
        import shared
        from v2 import audience

        async def _raw(phone, text, channel="whatsapp", chat_id=None, *, reply_to=None, session=None):
            sent.append(text)
            return "ts"

        async def _set(anchor, status, *, recipient, channel, chat_id, session_id=None, force=False):
            reacts.append(status)
            return True

        async def _dm(session, p, pr):
            dms.append(pr)
            return approvers
        monkeypatch.setattr(shared, "_wa_send_raw", _raw)
        monkeypatch.setattr(rs, "set_status", _set)
        monkeypatch.setattr(audience, "level_for", lambda p, t=None: level)
        monkeypatch.setattr(mg, "_pr_project", lambda url: "p_agent" if "superagent" in url else "p_b2b")
        monkeypatch.setattr(mg, "notify_approvers", _dm)
        return store
    return setup, sent, reacts, dms


def _payload(url, number, repo, branch="squadcode/x"):
    return {"action": "closed", "number": number, "repository": {"full_name": repo},
            "pull_request": {"id": number * 7, "number": number, "html_url": url, "merged": True,
                             "merged_by": {"login": "acme-owner"}, "head": {"ref": branch}}}


def test_revert_pr_leaves_a_receipt(monkeypatch):
    got = []
    monkeypatch.setattr(rc, "record_revert", lambda **kw: got.append(kw))
    p = _payload("https://github.com/Acme/superagent/pull/30", 30, "Acme/superagent", branch="revert-23-squadcode/x")
    assert mg.note_revert(p) is True and got[0]["reverted_number"] == 23
    assert mg.note_revert(_payload(AGENT_PR, 23, "Acme/superagent")) is False


# ── P5.4: receipts ─────────────────────────────────────────────────────────

def test_finalize_fields_and_precision_proxy(monkeypatch):
    monkeypatch.setattr(rc, "gate_cost_usd", lambda s, t: 0.42)
    box = {"enforce_result": {"resolved": False, "attempted": 2, "repaired": [],
                              "residual": [{"contract_id": "c", "reason": "envelope_mismatch"}]},
           "audit_catches": [], "drift_explained": [{"kind": "mismatch", "endpoint": "GET /api/x"}],
           "jev_shadow": {"jev": "abstain"}, "merge_order": []}
    rc.start(box)
    f = rc.finalize_fields(box, [SC], "spec_x")
    assert f["verdict"] == "violated" and f["drift_kinds"] == ["envelope_mismatch"] and f["attempts"] == 2
    assert f["model_cost_usd"] == 0.42 and f["red_endpoints"] == ["GET /api/x"] and f["latency_ms"] >= 0
    assert f["endpoints"] == ["GET /api/short-courses"]
    import importlib.util
    import os
    spec = importlib.util.spec_from_file_location("crm", os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "scripts", "contract_receipts_metrics.py"))
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    fin = [{"tenant_id": "t", "ts": "2026-10-01", "detail": {"verdict": "violated", "attempts": 1,
                                                             "endpoints": ["GET /a"], "latency_ms": 10}},
           {"tenant_id": "t", "ts": "2026-10-05", "detail": {"verdict": "holds", "endpoints": ["GET /a"]}}]
    merges = [{"tenant_id": "t", "ts": "2026-10-02", "detail": {"pr": "u1", "merged_with_red": True,
                                                                "red_endpoints": ["GET /a"], "verdict": "violated"}},
              {"tenant_id": "t", "ts": "2026-10-02", "detail": {"pr": "u2", "merged_with_red": True,
                                                                "red_endpoints": ["GET /b"], "verdict": "violated"}},
              {"tenant_id": "t", "ts": "2026-10-03", "detail": {"pr": "u3", "verdict": "holds"}}]
    out = m.compute(fin, merges, [{"detail": {"reverted_pr": "U2"}}])
    assert out["precision_proxy"] == {"red_merged": 2, "later_fixed": 2, "not_fixed": 0, "fixed_ratio": 1.0,
                                      "not_fixed_prs": []}
    assert out["merges"]["merged_with_red"] == 2 and out["finalize"]["verdicts"] == {"violated": 1, "holds": 1}


@pytest.fixture(autouse=True)
def _owner_chat_minimal_off(monkeypatch):
    """sq-minicard (2026-11-22): these tests pin the previous owner output (owner-chat-minimal off)."""
