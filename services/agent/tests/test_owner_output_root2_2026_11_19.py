"""sq-output-root2 (owner, 2026-11-19) — the re-rendered «Advisor» result card, read line by line.

Request: superagent#57 (Super Agent) · v1API#452 (Backend v1) · Studyportal#256 (Student Portal).
v1API#452 CALLS Super Agent's POST /api/advisor/chat; Studyportal#256 calls Backend v1's /api/advisor/*.
The card still said (anonymized excerpt):

  ⚠️ انطبّق — راجعه قبل الدمج            <- held: build not verified
  🔗 راجع وادمج: <…/superagent/pull/57|PR superagent#57>      <- «review AND merge» under a held header
  *🔀 ترتيب الدمج والنشر*
  • 1. ادمج v1API#452 على main.                                   <- the CALLER first
  • 2. انشر Backend v1 … قبل لا تدمج superagent#57، عشان اللي بيحتاجه يكون live أول شي.
  • 3. ادمج superagent#57 على main: v1API#452 فيه ملف تغيير قاعدة البيانات، فلازم ينشر أول شي.
  • 4. انشر Super Agent … قبل لا تدمج Studyportal#256 …         <- Studyportal does not call Super Agent
  ---
  ابعتلي المهمة الجاية وقت ما تكون جاهز.                          <- «send the next task» on a held card

And the PR commit status kept «Not verified: 7 call(s) not tied to a service» (route_truth never joined
`${this.base}`), and the 15-minute repeat-warning memory lived in one process only.
"""
from __future__ import annotations

import asyncio
import re

import pytest

from v2 import owner_gate as og
from v2.orchestration import merge_plan as mp
from v2.orchestration import result_card as rc
from v2.orchestration import spec_pipeline as sp
from v2.orchestration import success_gate as sg

SA = "https://github.com/acme/superagent/pull/57"
V1 = "https://github.com/acme/v1API/pull/452"
SP = "https://github.com/acme/Studyportal/pull/256"
PRS = [   # the order the card listed them in (v1API first) — the builder must not depend on it
    {"url": V1, "repo": "acme/v1API", "base": "main", "head": "sq/advisor-api", "service": "Backend v1",
     "project_id": "p_v1", "files": ["MAS.APII/Controllers/AdvisorController.cs",
                                     "MAS.Data/Migrations/20261118161423_Squad_database_change.cs"]},
    {"url": SA, "repo": "acme/superagent", "base": "main", "head": "sq/advisor-agent", "service": "Super Agent",
     "project_id": "p_sa", "files": ["app/agent/advisor.py", "app/api/deps.py"]},
    {"url": SP, "repo": "acme/Studyportal", "base": "main", "head": "sq/advisor-ui", "service": "Student Portal",
     "project_id": "p_sp", "files": ["src/app/views/advisor/advisor.component.ts",
                                     "src/app/views/advisor/advisor.component.html"]},
]
CONTRACTS = [   # the spec's declared contracts (producer = the server, consumers = the callers)
    {"id": "advisor_agent_chat", "endpoint": {"method": "POST", "path": "/api/advisor/chat"},
     "producer": {"project_id": "p_sa"}, "consumers": [{"project_id": "p_v1"}]},
    {"id": "advisor_send_message", "endpoint": {"method": "POST", "path": "/api/advisor/messages"},
     "producer": {"project_id": "p_v1"}, "consumers": [{"project_id": "p_sp"}]},
    {"id": "advisor_list_sessions", "endpoint": {"method": "GET", "path": "/api/advisor/sessions"},
     "producer": {"project_id": "p_v1"}, "consumers": [{"project_id": "p_sp"}]},
]
PBP = {"p_sa": SA, "p_v1": V1, "p_sp": SP}


@pytest.fixture(autouse=True)
def _flags(monkeypatch):
    monkeypatch.setattr(mp, "caller_server_on", lambda tenant_id="": True)


def _merge_pos(plan: dict) -> dict:
    return {mp.label(s["url"]): i for i, s in enumerate(plan["steps"]) if s["kind"] == "merge"}


def _line(ls: list, start: str) -> str:
    return next(x for x in ls if x.split(". ", 1)[1].startswith(start))


# ── 1. merge order: the caller depends on the server ───────────────────────────
def test_advisor_order_server_before_caller():
    rows = mp.declared_rows(CONTRACTS, PBP)
    plan = mp.build(PRS, contract_rows=rows, strict=True)
    pos = _merge_pos(plan)
    assert pos["superagent#57"] < pos["v1API#452"] < pos["Studyportal#256"]
    assert plan["broken"] == []
    ls = mp.lines(plan)
    text = "\n".join(ls)
    # each reason names THAT PR's own dependency
    assert "it calls POST /api/advisor/chat, which superagent#57" in _line(ls, "Merge v1API#452")
    spl = _line(ls, "Merge Studyportal#256")
    assert "it calls" in spl and "v1API#452" in spl and "superagent" not in spl
    sa = _line(ls, "Merge superagent#57")
    assert "first" in sa and "it serves POST /api/advisor/chat, which v1API#452 calls" in sa
    # a migration in v1API is never a reason for another repo's order
    assert "database" not in text and "migration" not in text
    # Studyportal does not call Super Agent: no «deploy Super Agent before Studyportal#256»
    assert not re.search(r"deploy Super Agent[^\n]*Studyportal#256", text)
    assert "After merging superagent#57, deploy Super Agent before you merge v1API#452." in text
    assert "After merging v1API#452, deploy Backend v1 before you merge Studyportal#256." in text
    # branch names as code, no «live»
    assert "into `main`" in text and "live" not in text


def test_migration_orders_only_its_own_repo():
    plan = mp.build(PRS, contract_rows=[], strict=True)
    assert not any(e["kind"] == mp.MIGRATION for e in plan["edges"])
    same = [dict(PRS[0]), {**PRS[0], "url": "https://github.com/acme/v1API/pull/453", "head": "sq/other",
                           "files": ["MAS.APII/Controllers/X.cs"]}]
    p2 = mp.build(same, contract_rows=[], strict=True)
    assert [e["kind"] for e in p2["edges"]] == [mp.MIGRATION]


def test_server_client_guess_never_names_a_deploy():
    plan = mp.build(PRS, contract_rows=[], strict=True)
    assert not any(s["kind"] == "deploy" for s in plan["steps"])


def test_side_fallback_skipped_when_known_graph_links_them():
    plan = mp.build(PRS, contract_rows=mp.declared_rows(CONTRACTS, PBP), strict=True)
    assert not any(e["kind"] == mp.SIDE for e in plan["edges"])


def test_order_breaking_a_known_edge_drops_the_block():
    plan = mp.build(PRS, contract_rows=mp.declared_rows(CONTRACTS, PBP), strict=True)
    steps = plan["steps"]   # tamper: the caller first → the check catches it and the block disappears
    i = steps.index(next(s for s in steps if s.get("url") == SA))
    j = steps.index(next(s for s in steps if s.get("url") == V1))
    steps[i], steps[j] = steps[j], steps[i]
    known = [{"a": mp.norm(SA), "b": mp.norm(V1), "cross": True, "service": "Super Agent"}]
    plan["broken"] = mp.check_order(plan, known)
    assert plan["broken"]
    assert mp.lines(plan) == [] and mp.card_block(plan, lang="en") == "" and mp.body_section(plan, V1) == ""


def test_missing_deploy_for_cross_repo_edge_is_broken():
    plan = {"steps": [{"kind": "merge", "url": SA}, {"kind": "merge", "url": V1}]}
    known = [{"a": mp.norm(SA), "b": mp.norm(V1), "cross": True, "service": "Super Agent"}]
    assert mp.check_order(plan, known)[0]["broken"] == "deploy"


def test_declared_rows_and_known_rows_merge_proven_pairs():
    rows = mp.declared_rows(CONTRACTS, PBP)
    assert {(mp.label(r["producer_pr"]), mp.label(r["consumer_pr"])) for r in rows} == {
        ("superagent#57", "v1API#452"), ("v1API#452", "Studyportal#256")}
    box = {"merge_order": [{"contract_id": "advisor_agent_chat", "endpoint": "POST /api/advisor/chat",
                            "producer_pid": "p_sa", "consumer_pid": "p_v1"}]}
    got = mp.known_rows(box, PRS, contracts=CONTRACTS)
    assert len(got) == 2 and got[0].get("kind") != mp.DECLARED   # the proven pair first, not duplicated


def test_flag_off_keeps_the_old_builder():
    plan = mp.build(PRS, contract_rows=[], strict=False)
    assert any(e["kind"] == mp.MIGRATION for e in plan["edges"])
    assert "so that what it needs is live first" in "\n".join(mp.lines(plan))


# ── 2. single English workflow words in Arabic prose ──────────────────────────
NAMES = ("Super Agent", "Backend v1", "Student Portal", "Example Main Mobile App")


def test_gate_catches_single_english_words():
    line = ("• 2. انشر Backend v1 (مع v1API#452 معمول له دمج) قبل لا تدمج superagent#57، "
            "عشان اللي بيحتاجه يكون live أول شي.")
    out, n = og.arabic_terms(line, NAMES)
    assert n and "live" not in out and "منشور" in out and "Backend v1" in out and "superagent#57" in out
    out2, _ = og.arabic_terms("• 1. ادمج v1API#452 على main.", NAMES)
    assert "على `main`" in out2
    out3, _ = og.arabic_terms("\u200f• ما تأكدنا إنه بيبني — ما في فحوصات على الفرع \u2068main\u2069.", NAMES)
    assert "`main`" in out3
    keep, _ = og.arabic_terms("طلب الدمج على Example Main Mobile App جاهز", NAMES)
    assert "Example Main Mobile App" in keep and "`Main`" not in keep
    d, _ = og.arabic_terms("خلّيناه draft لحتى يصير ready", NAMES)
    assert "draft" not in d and "ready" not in d


def test_gate_flags_any_other_single_workflow_word_for_the_rewrite():
    masked, _t = og._mask("لازم تعمل build قبل ما تجرّب", NAMES)
    assert og.off_register_lines(masked, "ar", "levantine") == [0]


# ── 3 + 4. held card: «راجع» only, no «next task» footer ─────────────────────
RES = [{"ok": True, "pr_url": SA, "project_name": "Super Agent", "milestone_id": "",
        "files_changed": ["app/agent/advisor.py"]},
       {"ok": True, "pr_url": V1, "project_name": "Backend v1", "milestone_id": "",
        "files_changed": ["MAS.APII/Controllers/AdvisorController.cs"]}]
HELD = {"status": sg.NO_CI, "positive": False, "prs": [{"url": SA}, {"url": V1}], "reasons": []}


def _plain(s: str) -> str:
    return re.sub("[\u200e\u200f\u2060-\u2064\u2066-\u2069\u202a-\u202e]", "", s)


def test_held_card_links_say_review_only_and_no_footer():
    summary = sp._format_final_summary(RES, build_gate=HELD)
    m = _plain(rc.build(summary, gate=HELD, lang="ar"))
    assert "راجعه قبل الدمج" in m
    assert "راجع وادمج" not in m and "🔗 راجع:" in m
    assert "المهمة الجاية" not in m
    en = _plain(rc.build(summary, gate=HELD, lang="en"))
    assert "Review & merge" not in en and "🔗 Review:" in en and "next task" not in en


def test_clean_success_card_keeps_merge_label_and_footer():
    summary = sp._format_final_summary(RES[:1])
    m = _plain(rc.build(summary, gate=None, lang="ar"))
    assert m.startswith("✅") and "🔗 راجع وادمج" in m and "ابعتلي المهمة الجاية" in m


# ── 5. route_truth joins the member base (anonymized from Studyportal#256) ─────
SERVICE_TS = """
import { HttpClient } from '@angular/common/http';
import { Injectable, inject } from '@angular/core';
import { API_URL } from '@shared/constant';
export const ADVISOR_GET_SESSION = '/api/advisor/sessions/{sessionId}';
@Injectable({ providedIn: 'root' })
export class AdvisorService {
  private readonly http = inject(HttpClient);
  private readonly apiUrl = inject(API_URL);
  private get base(): string {
    return `${this.apiUrl}/api/advisor`;
  }
  listSessions() {
    return this.http.get<any[]>(
      `${this.base}/sessions`,
      {}
    );
  }
  getSession(sessionId: number) {
    return this.http.get<any>(
      `${this.apiUrl}${ADVISOR_GET_SESSION.replace('{sessionId}', String(sessionId))}`,
      {}
    );
  }
  sendMessage(message: string) {
    return this.http.post<any>(
      `${this.base}/messages`,
      { message },
      {}
    );
  }
  deleteSession(id: number) {
    return this.http.delete(`${this.base}/sessions/${id}`, {});
  }
}
"""
API = {"routes": [{"method": m, "path": p, "file": "AdvisorController.cs"} for m, p in (
    ("GET", "/api/advisor/sessions"), ("GET", "/api/advisor/sessions/{sessionId}"),
    ("POST", "/api/advisor/messages"), ("DELETE", "/api/advisor/sessions/{id}"))],
    "calls": [], "unresolved": {}}


def _judge():
    from v2.contracts import route_truth as rt
    facts = rt.extract_facts({"src/app/advisor/advisor.service.ts": SERVICE_TS})
    return facts, rt.judge({"acme/Studyportal": facts, "acme/v1API": API}, {"acme/Studyportal"},
                           {"acme/Studyportal": "Student Portal", "acme/v1API": "Backend v1"})


def test_route_truth_joins_member_base():
    facts, res = _judge()
    paths = sorted(c["path"] for c in facts["calls"])
    assert "/api/advisor/sessions" in paths and "/api/advisor/messages" in paths
    assert "/sessions" not in paths
    assert res["verdict"] == "verified" and "not tied to a service" not in res["summary"]


# ── 6. warning dedupe shared between agent and worker ─────────────────────────
WARN = "ℹ️ في 2 من الروابط بين الخدمات ما قدرنا نفحصها تلقائياً — POST /api/advisor/chat, POST /api/advisor/title"


def test_repeat_warning_shared_across_processes(monkeypatch):
    store: dict = {}

    def claim_once(key, ttl_s=120):
        if key in store:
            return False
        store[key] = ttl_s
        return True

    from utils import once
    monkeypatch.setattr(once, "claim_once", claim_once)
    assert og.repeated_warning(WARN, "slack:D1") is False          # the agent sends it
    og._RECENT.clear()                                              # another process: empty local memory
    assert og.repeated_warning(WARN, "slack:D1") is True           # the worker's copy is a repeat
    assert og.repeated_warning(WARN, "slack:D2") is False          # another chat
    assert og.repeated_warning("نص عادي بدون تحذير", "slack:D1") is False
    assert store and all(ttl == 15 * 60 for ttl in store.values())


def test_review_at_send_uses_shared_memory(monkeypatch):
    seen: set = set()

    def claim_once(key, ttl_s=120):
        new = key not in seen
        seen.add(key)
        return new

    from utils import once
    monkeypatch.setattr(once, "claim_once", claim_once)
    out1, _f = asyncio.run(og.review(WARN, lang="ar", recipient="slack:D9", rewrite=lambda ls, lb: []))
    out2, f2 = asyncio.run(og.review(WARN, lang="ar", recipient="slack:D9", rewrite=lambda ls, lb: []))
    assert out1 and out2 is None and "repeat_warning" in f2


def test_card_block_arabic_keeps_step_numbers_outside_the_translation():
    from v2 import card_sentences as cs
    plan = mp.build(PRS, contract_rows=mp.declared_rows(CONTRACTS, PBP), strict=True)
    if not cs.enabled():
        pytest.skip("card sentences off")
    ar = mp.card_block(plan, lang="ar", held=True).split("\n")[1:]
    assert [ln[:5] for ln in ar] == ["• 1. ", "• 2. ", "• 3. ", "• 4. ", "• 5. "]
    assert all(cs.SLOT_START in ln for ln in ar)


def test_server_first_reason_has_no_dangling_its():
    ls = mp.lines(mp.build(PRS, contract_rows=mp.declared_rows(CONTRACTS, PBP), strict=True))
    assert _line(ls, "Merge superagent#57") == ("1. Merge superagent#57 into `main` first: it serves "
                                                "POST /api/advisor/chat, which v1API#452 calls.")


def test_msa_line_with_one_levantine_looking_substring_is_rewritten():
    # the re-rendered line 5: «يستدعي … والذي يضيفه» (MSA) — «يضيفه» contains the Levantine marker «ضيف»
    line = "• 5. ادمج Studyportal#256 في `main`: يستدعي POST /api/advisor/messages، والذي يضيفه v1API#452."
    masked, _t = og._mask(line, NAMES)
    assert og.off_register_lines(masked, "ar", "levantine") == [0]
    lev = "• 3. ادمج v1API#452 في `main`: هو بينادي POST /api/advisor/chat، واللي superagent#57 بيضيفه."
    masked, _t = og._mask(lev, NAMES)
    assert og.off_register_lines(masked, "ar", "levantine") == []


def test_after_before_you_merge_is_not_a_negation():
    # the live re-render: «بعد ما تعمل Merge لـ superagent#57، اعمل deploy لـ Super Agent قبل ما تعمل Merge لـ v1API#452»
    src = "• 2. بعد ما تعمل Merge لـ superagent#57، اعمل deploy لـ Super Agent قبل ما تعمل Merge لـ v1API#452."
    out, _ = og.arabic_terms(src, NAMES)
    assert "بعد ما تدمج superagent#57" in out and "قبل ما تدمج v1API#452" in out
    assert "لا تدمج" not in out and "انشر Super Agent" in out
    neg, _ = og.arabic_terms("لا تعمل merge لـ v1API#452 هلق", NAMES)
    assert "لا تدمج v1API#452" in neg



def test_final_live_rerender_leftovers():
    # third live re-render (49a9bfa3): «ترتيب الـ دمج والـ نشر», «ادمج superagent#57 داخل `main`»,
    # «موجودين بهذا طلب الدمج» (MSA «بهذا» in a Levantine line)
    out, _ = og.arabic_terms("*🔀 ترتيب الـ Merge والـ Deploy*", NAMES)
    assert "الـ" not in out and "ترتيب الدمج والنشر" in out
    out, _ = og.arabic_terms("• 1. ادمج superagent#57 داخل `main` أولاً: هو بيخدم POST /api/advisor/chat.", NAMES)
    assert "على `main`" in out and "داخل" not in out
    out, _ = og.arabic_terms("_الخطوات 1 و2 موجودين بهذا طلب الدمج._", NAMES)
    assert "بطلب الدمج هاد" in out and "بهذا" not in out   # sq-output-root3: the demonstrative after the noun
    msa, _ = og.arabic_terms("هذا التعديل يضيف واجهة جديدة.", NAMES, "msa")
    assert "هذا" in msa
    keep, _ = og.arabic_terms("راجع الـ PR وادمجه", NAMES)
    assert "الـ PR" in keep


def test_card_block_arabic_header_is_fixed():
    plan = mp.build(PRS, contract_rows=mp.declared_rows(CONTRACTS, PBP), strict=True)
    assert mp.card_block(plan, lang="ar", held=True).split("\n")[0] == "*🔀 ترتيب الدمج والنشر* (بعد ما تنحل المشاكل اللي فوق)"
    assert mp.card_block(plan, lang="en").split("\n")[0] == "*🔀 Merge and deploy order*"
