"""Contract drift clarity (2026-10-21 Example, session 5aa67b8e, spec_2a27145c).

Replays the exact residual shape of that finalize: the treaty repair ended with
2 residual rows — consumer (Super Agent, step 4 = todo_72f38eed) "no extractable
call" for list_short_courses (GET /api/short-courses, producer B2b Servicee,
step 1) and save_course_content (POST /api/courses/{courseId}/generated-content,
producer Backend v1, step 5). The owner only saw a vague "violation"; step 4
stayed ✅ done; the summary said the work was done.
"""
from __future__ import annotations

import asyncio

import pytest

from addons import chat_profiles  # noqa: E402
from v2 import request_status as rs
from v2 import security_note as sn
from v2 import todo_messages as tm
from v2.contracts import contract_status as cs
from v2.contracts import drift_explain as dx
from v2.orchestration import spec_pipeline as sp


@pytest.fixture(autouse=True)
def _legacy_verdict_semantics(monkeypatch):
    """These tests pin the LEGACY (pre-tri-state) verdict: UNVERIFIED blocks,
    no_facts rows re-execute, legacy wording. contract-tristate off keeps
    that behaviour reachable; the tri-state default is covered by
    tests/test_contract_tristate.py."""

T_B2B, T_SVC, T_UI_PROMPT, T_UI_LIST, T_V1 = (
    "todo_14c213800afb4abd", "todo_7a57b99da6824bf2", "todo_62f36f0e2d364cce",
    "todo_72f38eed51e34d0c", "todo_164e51e637e64298")
TODO_IDS = [T_B2B, T_SVC, T_UI_PROMPT, T_UI_LIST, T_V1]
P_SA, P_B2B, P_V1 = "proj_704a0869bc8c", "proj_0a132aa24ec9", "proj_27940e9afbc2"
NAMES = {P_SA: "Super Agent", P_B2B: "B2b Servicee", P_V1: "Backend v1"}
PR_SA = "https://github.com/Example-Academy/superagent/pull/23"
PR_B2B = "https://github.com/Example-Academy/b2bService/pull/44"
PR_V1 = "https://github.com/Example-Academy/v1API/pull/381"

CONTRACTS = [
    {"id": "list_short_courses", "type": "http_api", "status": "locked",
     "endpoint": {"path": "/api/short-courses", "method": "GET"},
     "producer": {"todo_id": T_B2B, "todo_idx": 0, "project_id": P_B2B},
     "consumers": [{"todo_id": T_UI_LIST, "todo_idx": 3, "project_id": P_SA}],
     "response_body": {"type": "array", "items": {"type": "object", "required": ["id", "name"],
                       "properties": {"id": {"type": "integer"}, "name": {"type": "string"},
                                      "description": {"type": ["string", "null"]}}}}},
    {"id": "save_course_content", "type": "http_api", "status": "locked",
     "endpoint": {"path": "/api/courses/{courseId}/generated-content", "method": "POST"},
     "producer": {"todo_id": T_V1, "todo_idx": 4, "project_id": P_V1},
     "consumers": [{"todo_id": T_UI_LIST, "todo_idx": 3, "project_id": P_SA}],
     "request_body": {"type": "object", "required": ["description"], "properties": {
         "info_items": {"type": "array", "items": {"type": "object", "required": ["key", "value"],
                        "properties": {"key": {"type": "string"}, "value": {"type": "string"}}}},
         "description": {"type": "string"}}},
     "response_body": {"type": "object", "required": ["success"],
                       "properties": {"success": {"type": "boolean"}}}},
    {"id": "derived_link_0_1", "type": "shared_dto", "status": "locked",
     "producer": {"todo_id": T_B2B, "todo_idx": 0, "project_id": P_B2B},
     "consumers": [{"todo_id": T_SVC, "todo_idx": 1, "project_id": P_SA}]},
]
RESIDUAL = [
    {"contract_id": "list_short_courses", "side": "consumer", "party_key": T_UI_LIST,
     "reason": "unverifiable", "unverifiable": True, "no_facts": True,
     "treaty_endpoint": ("GET", "/api/short-courses"), "emitted_endpoint": ("", "")},
    {"contract_id": "save_course_content", "side": "consumer", "party_key": T_UI_LIST,
     "reason": "unverifiable", "unverifiable": True, "no_facts": True,
     "treaty_endpoint": ("POST", "/api/courses/{courseId}/generated-content"),
     "emitted_endpoint": ("", "")},
]
DIFFS = {
    T_UI_LIST: {
        "app/integrations/b2b/client.py": (
            '+LIST_SHORT_COURSES = "/api/short-courses"\n'
            '+SAVE_COURSE_CONTENT = "/api/courses/{courseId}/generated-content"\n'
            "+        response = await client.get(self._base_url + LIST_SHORT_COURSES)\n"),
        "app/ui/static/app.js": '+      const list = await api("/api/short-courses");\n',
        "app/schemas/course_content.py": "+class ShortCourseOut(BaseModel):\n",
    },
    T_B2B: {"integrations/views.py": "+def short_courses_list(request):\n",
            "integrations/urls.py": '+    path("short-courses", short_courses_list),\n'},
    T_V1: {"MAS.APII/Controllers/CourseController.cs":
           '+        [HttpPost("{courseId:int}/generated-content")]\n',
           "MAS.Services/Services/CourseService.cs": "+ var itemJson = JObject.FromObject(item);\n"},
}
ENFORCE = {"attempted": 2, "repaired": [], "resolved": False, "residual": RESIDUAL}
PRS = {P_SA: PR_SA, P_B2B: PR_B2B, P_V1: PR_V1}


@pytest.fixture(autouse=True)
def _flags(monkeypatch):
    pass


def _items():
    return dx.build(residual=RESIDUAL, catches=[], contracts=CONTRACTS, project_names=NAMES,
                    todo_ids=TODO_IDS, todo_diffs=DIFFS)


def _ctx(level="technical"):
    return {"items": _items(), "level": level, "pr_by_project": PRS, "explain": True,
            "honest": True, "attention_steps": [4]}


def test_build_one_item_per_contract_with_both_sides():
    items = _items()
    assert [i["contract_id"] for i in items] == ["list_short_courses", "save_course_content"]
    a, b = items
    assert a["endpoint"] == "GET /api/short-courses"
    assert b["endpoint"] == "POST /api/courses/{courseId}/generated-content"
    assert a["producer"]["name"] == "B2b Servicee" and a["producer"]["step"] == 1
    assert b["producer"]["name"] == "Backend v1" and b["producer"]["step"] == 5
    assert a["consumers"][0]["name"] == "Super Agent" and a["consumers"][0]["step"] == 4
    assert a["kind"] == b["kind"] == "unconfirmed"          # can't-see, not a proven break
    assert a["blamed_todo_ids"] == b["blamed_todo_ids"] == [T_UI_LIST]   # the step that left it
    # WHERE: the consumer file holding the full path literal ranks first
    assert b["consumers"][0]["mentions"][0] == "app/integrations/b2b/client.py"
    assert "integrations/urls.py" in a["producer"]["files"]
    assert set(b["project_ids"]) == {P_V1, P_SA}


def test_shape_text_renders_the_agreed_contract():
    a, b = _items()
    assert a["shape"]["response"] == "list of {id: integer, name: string, description?: string|null}"
    assert b["shape"]["request"].startswith("{info_items?: list of {key: string, value: string}")
    assert "description: string" in b["shape"]["request"]


def _rows():
    return [dict(ok=True, milestone_id="m0", project_name="B2b Servicee", project_id=P_B2B,
                 pr_url=PR_B2B, step_no=1, steps_total=5),
            dict(ok=False, milestone_id="m1", project_name="Super Agent", project_id=P_SA,
                 pr_url="", error="exhausted retries", step_no=2, steps_total=5),
            dict(ok=True, milestone_id="m2", project_name="Super Agent", project_id=P_SA,
                 pr_url=PR_SA, step_no=3, steps_total=5),
            dict(ok=True, milestone_id="m3", project_name="Super Agent", project_id=P_SA,
                 pr_url=PR_SA, step_no=4, steps_total=5),
            dict(ok=True, milestone_id="m4", project_name="Backend v1", project_id=P_V1,
                 pr_url=PR_V1, step_no=5, steps_total=5)]


def test_flags_off_keep_legacy_summary(monkeypatch):
    monkeypatch.setattr(sp, "_milestone_customer_summary", lambda _m: "")
    rows = [r for r in _rows() if r["ok"]]
    ctx = _ctx()
    ctx.update(honest=False, explain=False)
    assert sp._format_final_summary(rows, contract_drift=ctx) == sp._format_final_summary(rows)
    assert "Review & merge" in sp._format_final_summary(rows, contract_drift=ctx)


def test_attention_swaps_reaction_and_posts_note(monkeypatch):
    rec = {"ts": "1792590506.985579", "status": "done", "chat_id": "D0", "lang": "ar"}
    saved, sent, reacted = {}, [], []

    async def _load(_t):
        return dict(rec)

    async def _save(_t, r):
        saved.update(r)

    async def _react(_s, _r, status, prev):
        reacted.append((status, prev))
        return True

    async def _render(_s, body):
        return body, "en"

    async def _send(_s, text):
        sent.append(text)
        return "ts2"
    monkeypatch.setattr(tm, "_load_record", _load)
    monkeypatch.setattr(tm, "_save_record", _save)
    monkeypatch.setattr(tm, "_react", _react)
    monkeypatch.setattr(tm, "_render", _render)
    monkeypatch.setattr(tm, "_send_text", _send)
    ok = asyncio.run(tm.attention({"id": "s", "channel": "slack"}, T_UI_LIST, 3, 5, "⚠️ note"))
    assert ok and reacted == [(tm.ATTENTION, "done")] and saved["status"] == tm.ATTENTION
    assert sent == ["⚠️ note"]
    assert chat_profiles.SLACK["step_reactions"][tm.ATTENTION] == "warning" and tm.ATTENTION in tm.TERMINAL


def test_attach_noop_when_contract_holds():
    box = {"enforce_result": {"resolved": True, "residual": []}, "audit_catches": []}
    dx.attach(box, contracts=CONTRACTS, todo_diffs=DIFFS, all_projects={}, todo_ids=TODO_IDS)
    assert "drift_explained" not in box


def test_pr_comment_is_markdown_with_marker():
    body = dx.render_pr_comment(_items(), pr_by_project={P_SA: PR_SA})
    assert body.startswith(dx.PR_COMMENT_MARKER)
    assert "**1. List short courses**" in body and "- What differs:" in body


def test_proven_wrong_endpoint_reads_as_mismatch():
    rows = [{"contract_id": "list_short_courses", "side": "consumer", "party_key": T_UI_LIST,
             "reason": "wrong_endpoint", "treaty_endpoint": ("GET", "/api/short-courses"),
             "emitted_endpoint": ("GET", "/course-content/short-courses")}]
    items = dx.build(residual=rows, catches=[], contracts=CONTRACTS, project_names=NAMES,
                     todo_ids=TODO_IDS, todo_diffs=DIFFS)
    assert items[0]["kind"] == "mismatch" and dx.noun(items) == "1 contract mismatch"
    assert ("*Super Agent* calls `GET /course-content/short-courses`, but *B2b Servicee* "
            "serves `GET /api/short-courses`") in items[0]["issues"][0]["tech"]
    assert "will fail to load" in items[0]["impact"]


SEC_REASON = ("MAS.Services/Services/CourseService.cs saveGeneratedContent runs "
              "`JObject.FromObject(item)` on each element of the user-supplied `List<object> "
              "InfoItems` (SaveCourseContentRequestDto), and nothing validates it first. A string, "
              "number or null element throws ArgumentException or ArgumentNullException")
PANEL = {"verdict": "refuted", "lens_verdicts": [
    {"lens": "input_validation", "verdict": "refuted", "reason": SEC_REASON},
    {"lens": "duplication", "verdict": "refuted", "reason": "CourseService.cs duplicates `x()` logic"},
    {"lens": "authorization", "verdict": "unverified", "reason": ""}]}


def test_security_note_high_confidence_only():
    assert sn.high_confidence("input_validation", SEC_REASON)
    assert not sn.high_confidence("input_validation",
                                  "The handler may not validate input in Foo.cs `x()` ok")
    assert not sn.high_confidence("duplication", SEC_REASON)
    assert [f["lens"] for f in sn.select(PANEL)] == ["input_validation"]
    txt = sn.render(sn.select(PANEL))
    assert txt.startswith("⚠️ *Security note — Input validation:* MAS.Services/Services/CourseService.cs")
    assert "nothing was blocked" in txt
