"""Manual (non-code) plan steps — incident 2026-10-21 session 94ea0801.

Two todos that were deployment-environment / security-group settings were run
as code: planner empty ×2, 3/3 attempts, 0 PRs, a cut "⚠️ Step 1 of 2 … غير…"
and "resend with one more line" advice. These tests pin: classification
(codeable vs manual), exact instructions, never-truncated step sentences,
honest all-manual close, mixed runs + dependency notes, runtime detection, the
final summary, and the manual-steps kill switch. Hermetic (no DB, no LLM).

Integrated with the first cut (60b85752): its tests follow at the bottom
("first-cut tests") and pin is_manual / stamp_manual_milestones / step_title /
the _start_execution gate. One copy per surface: where both versions rendered
the same thing (approval card, start gate) the richer 🛠 copy is asserted.
"""
from __future__ import annotations

import asyncio
import importlib
import pathlib

import pytest

from v2.orchestration import manual_steps as ms

# ── the incident's real rows (prod, spec_66fcf4c5cf6645cd) ─────────────────
T1 = {
    "id": "todo_ed3a6085e33d4813",
    "description": (
        "خادم المصادقة لا يستطيع الوصول إلى خدمة الكاش لأن عنوان الاتصال المضبوط في بيئة النشر غير صحيح "
        "أو لا يمكن حله. يجب ضبط عنوان الكاش والمنفذ وتفعيل التشفير وكلمة المرور بالقيم الصحيحة لبيئة "
        "الإنتاج. هذا تعديل إعدادات فقط. لا يُعدَّل كود معالجة الأخطاء الذي يرجع رسالة عدم التوفر المؤقت، "
        "ولا كود قراءة الإعدادات، فكلاهما يعمل كما صُمم."),
    "acceptance": "بعد إعادة تشغيل خادم المصادقة بالإعدادات المصححة، يرجع فحص صحة الكاش في خادم المصادقة "
                  "حالة سليمة بدلاً من فشل الاتصال.",
    "project_ids": ["proj_57fcfe040580"],
    "data": {
        "title": "تصحيح إعدادات الاتصال بالكاش في نشر خادم المصادقة",
        "stable_id": "todo", "todo_type": "config_change", "depends_on_todos": [],
        "edit_project_ids": ["proj_57fcfe040580"], "touches_files_glob": ["**/*"],
        "primary_artifact": "إعدادات بيئة النشر لخادم المصادقة: ConnectionStrings__Redis أو AWS__Redis أو "
                            "Redis__Host/Port/Ssl/Password",
    },
}
T2 = {
    "id": "todo_b6c174b3c88c4f88",
    "description": (
        "يجب أن تسمح مجموعة الأمان الخاصة بالكاش بالاتصال الداخلي من خادم المصادقة على المنفذ 6379، وأن "
        "يكون الكاش وخادم المصادقة في شبكة تسمح بالوصول بينهما. هذا تعديل بنية تحتية فقط ولا يغيّر أي سلوك "
        "في الكود."),
    "acceptance": "خادم المصادقة قادر على فتح اتصال بالكاش على المنفذ 6379، وفحص صحة الكاش يرجع حالة سليمة.",
    "project_ids": ["proj_57fcfe040580"],
    "data": {
        "title": "السماح لخادم المصادقة بالوصول إلى الكاش عبر الشبكة",
        "stable_id": "todo_2", "todo_type": "config_change",
        "edit_project_ids": ["proj_57fcfe040580"], "touches_files_glob": ["**/*"],
        "primary_artifact": "إعدادات الشبكة الخاصة (VPC) ومجموعة الأمان (security group) بين خادم المصادقة "
                            "وخدمة الكاش على المنفذ 6379",
    },
}
SUMMARY = (
    "This is not a code bug. The Auth Server returns that 503 on purpose when it cannot reach its Redis cache. "
    "I probed https://auth.acme.test/health/redis and it returned HTTP 503: {\"health\":\"Unhealthy\","
    "\"status\":\"UnableToConnect\",\"elapsedMs\":2}. The fix is outside the repo: correct the Redis setting on "
    "the auth.acme.test deployment (ConnectionStrings__Redis, AWS__Redis, or Redis__Host/Port/Ssl/Password) "
    "and/or the AWS network (VPC, subnet, security group allowing 6379 from the Auth Server).")
SPEC = {
    "id": "spec_66fcf4c5cf6645cd",
    "user_message": "وقت جرب اوصل ال mcp في claude بياخدني على تسجيل الدخول لكن بتظهر هي الرسالة",
    "discovery": {
        "discovery_summary": SUMMARY,
        "discovery_root_cause": {
            "evidence": ["Controllers/McpOAuthController.cs:620-625", "docs/REDIS.md:3"],
            "divergence": "It is not a code defect.",
            "minimal_fix_target": "No code change. Fix the deployment's Redis settings (ConnectionStrings__Redis, "
                                  "AWS__Redis or Redis__Host/Port/Ssl/Password) and the VPC/security group.",
        },
    },
}
SESSION = {"id": "94ea0801-4703-43cf-aebe-124ea7c9a499", "phone": "user_x", "tenant_id": "t1",
           "channel": "slack", "chat_id": "D0B2XF1HEKC", "data": {"anchor": {"lang": "ar"}}}
PROJECTS = {"proj_57fcfe040580": {"name": "Auth Server"}}
CODE_TODO = {
    "id": "todo_code", "description": "Read the REDIS_URL environment variable in src/config/cache.ts and fall back "
    "to an in-memory store when it is missing.", "project_ids": ["p1"],
    "data": {"title": "Fallback cache store", "todo_type": "code_change"},
}
_RESEND = ("one line", "add one line", "resend", "سطر", "send it again", "send the task again")


@pytest.fixture(autouse=True)
def _flag_on(monkeypatch):
    monkeypatch.setattr(ms, "reader_is_technical", lambda phone, tenant_id="": True)
    yield


def _ev():
    return ms.gather_evidence(SPEC, SESSION)


# ── A: classification ──────────────────────────────────────────────────────

def test_incident_todos_are_manual():
    v1, v2 = ms.classify_todo(T1, evidence=_ev()), ms.classify_todo(T2, evidence=_ev())
    assert v1["manual"] and "env_config" in v1["kinds"]
    assert v2["manual"] and "network" in v2["kinds"]


def test_incident_todos_are_manual_even_without_discovery():
    # the todos themselves say "settings change only" / "infrastructure only"
    assert ms.classify_todo(T1)["manual"] and ms.classify_todo(T2)["manual"]


def test_code_todo_touching_env_var_stays_codeable():
    assert not ms.classify_todo(CODE_TODO, evidence=_ev())["manual"]


def test_config_change_naming_a_repo_file_stays_codeable():
    t = {"id": "x", "description": "Add Redis__Host to appsettings.Production.json and the env var to "
         "docker-compose.yml", "data": {"todo_type": "config_change"}}
    assert not ms.classify_todo(t, evidence=_ev())["manual"]


def test_config_change_without_statement_needs_evidence():
    t = {"id": "x", "description": "Set the Redis__Host environment variable on the deployment.",
         "data": {"todo_type": "config_change"}}
    assert not ms.classify_todo(t)["manual"]
    assert ms.classify_todo(t, evidence=_ev())["manual"]


def test_code_typed_todo_with_repo_file_is_never_manual():
    t = {"id": "x", "description": "No code change to the controller; update the security group rule in "
         "infra/main.tf", "data": {"todo_type": "code_change"}}
    assert not ms.classify_todo(t, evidence=_ev())["manual"]


def test_plain_ui_todo_is_codeable():
    t = {"id": "x", "description": "Change the login button colour to blue", "data": {"todo_type": "code_change"}}
    assert ms.classify_todo(t, evidence=_ev())["manual"] is False


@pytest.mark.parametrize("text,kind", [
    ("Add a CNAME record for app.example.com in Route 53. No code change.", "dns"),
    ("Rotate the secret in AWS Secrets Manager — configuration only.", "secrets"),
    ("Enable the webhook in the Stripe dashboard; this is outside the repo.", "third_party"),
])
def test_other_out_of_repo_kinds(text, kind):
    v = ms.classify_todo({"id": "x", "description": text, "data": {"todo_type": "config_change"}})
    assert v["manual"] and kind in v["kinds"]


# ── exact instructions ─────────────────────────────────────────────────────

def test_build_step_has_setting_service_shape_and_verify():
    s = ms.build_step(T1, evidence=_ev(), projects=PROJECTS, kinds=["env_config"])
    names = [n for g in s["settings"] for n in g]
    assert names == ["ConnectionStrings__Redis", "AWS__Redis", "Redis__Host", "Redis__Port", "Redis__Ssl",
                     "Redis__Password"]
    assert s["alternatives"] is True
    assert s["service"] == "Auth Server" and s["host"] == "auth.acme.test"
    assert s["verify_url"] == "https://auth.acme.test/health/redis"
    assert s["current_status"] == "UnableToConnect"
    assert s["port"] == 6379 and s["tech"] == "redis"
    assert "docs/REDIS.md" in s["docs"]


def test_value_shapes():
    assert "6379" in ms.value_shape("Redis__Port", tech="redis")[0]
    assert "true" in ms.value_shape("Redis__Ssl", tech="redis")[0]
    assert "never in the repo" in ms.value_shape("Redis__Password")[0]
    assert "abortConnect=false" in ms.value_shape("ConnectionStrings__Redis", tech="redis")[0]
    assert "hostname only" in ms.value_shape("Redis__Host", tech="redis")[0]


def test_docs_hints_cite_repo_docs():
    files = {"docs/REDIS.md": "# Redis\nSet Redis__Host to the ElastiCache primary endpoint.\n", "README.md": "hi"}
    assert ms.docs_hints(files, ["Redis__Host"]) == [
        {"path": "docs/REDIS.md", "line": "Set Redis__Host to the ElastiCache primary endpoint."}]


def test_all_manual_arabic_message_is_exact_and_honest():
    plan = ms.plan_for(spec=SPEC, todos=[T1, T2], session=SESSION, projects=PROJECTS)
    assert len(plan["manual"]) == 2 and not plan["codeable"]
    msg = ms.render_all_manual_message(plan["manual"], lang="ar", technical=True, code_ok=plan["code_ok"])
    assert "لا يلزم أي تعديل في الكود" in msg
    assert "خطوة يدوية 1: تصحيح إعدادات الاتصال بالكاش في نشر خادم المصادقة" in msg
    assert "`Redis__Host`" in msg and "`ConnectionStrings__Redis`" in msg
    assert "TCP 6379" in msg and "Security Group" in msg
    assert "GET https://auth.acme.test/health/redis" in msg and "Healthy" in msg
    assert "بدون Pull Request" in msg
    assert "…" not in msg
    assert not any(x in msg for x in _RESEND)


def test_plain_wording_for_tech_support_has_no_env_names():
    plan = ms.plan_for(spec=SPEC, todos=[T1, T2], session=SESSION, projects=PROJECTS)
    msg = ms.render_all_manual_message(plan["manual"], lang="en", technical=False)
    assert "__" not in msg and "Security Group" not in msg
    assert "forward this step to whoever manages your hosting" in msg
    assert "https://auth.acme.test/health/redis" in msg


# ── C: never cut the step's main sentence ──────────────────────────────────

def test_step_headline_uses_title_never_ellipsis():
    assert ms.step_headline(T1) == "تصحيح إعدادات الاتصال بالكاش في نشر خادم المصادقة"
    no_title = {"description": T1["description"]}
    h = ms.step_headline(no_title)
    assert not h.endswith("…") and h.endswith("حله.")


def test_step_headline_long_sentence_is_shown_in_full():
    long = "word " * 60 + "end"
    assert ms.step_headline({"description": long}) == long.strip()


# ── D: dependency of a codeable step on a manual one ──────────────────────

def test_mixed_message_lists_manual_runs_code_and_notes_dependency():
    code = {"id": "todo_c", "description": "Show a clearer sign-in error in src/Login.tsx",
            "data": {"title": "Clearer sign-in error", "todo_type": "code_change",
                     "depends_on_todos": ["todo"]}}
    plan = ms.plan_for(spec=SPEC, todos=[T1, code], session=SESSION, projects=PROJECTS)
    assert [s["todo_id"] for s in plan["manual"]] == [T1["id"]]
    assert [c["todo_id"] for c in plan["codeable"]] == ["todo_c"]
    msg = ms.render_mixed_message(plan["manual"], plan["codeable"], lang="en")
    assert "1 of 2 steps are manual" in msg and "Clearer sign-in error" in msg
    assert "depends on the manual step" in msg and "doing the code part now" in msg


def test_dag_index_dependency_is_detected():
    code = {"id": "todo_c", "description": "Show a clearer error in src/Login.tsx",
            "data": {"title": "Clearer error", "todo_type": "code_change"}}
    spec = {**SPEC, "analysis": {"dag": [{"prerequisite": 0, "dependent": 1}]}}
    plan = ms.plan_for(spec=spec, todos=[T1, code], session=SESSION, projects=PROJECTS)
    assert ms.dependency_notes(plan["manual"], plan["codeable"], "ar")


# ── A: execution gates ────────────────────────────────────────────────────

class _Sent:
    def __init__(self):
        self.msgs = []

    async def __call__(self, phone, text, channel, chat_id):
        self.msgs.append(text)
        return "ts"


@pytest.mark.asyncio
async def test_close_if_all_manual_sends_and_closes(monkeypatch):
    closed = {}
    monkeypatch.setattr(ms, "_persist_manual_close", lambda **kw: closed.update(kw))

    async def _noop(_sid):
        return None
    monkeypatch.setattr(ms, "_mark_attention", _noop)
    sent = _Sent()
    ok = await ms.close_if_all_manual(spec=SPEC, todos=[T1, T2], sid=SESSION["id"], phone="p", channel="slack",
                                      chat_id="c", wa_send=sent, projects=PROJECTS, session=SESSION)
    assert ok is True and len(sent.msgs) == 1
    assert "لا يلزم أي تعديل في الكود" in sent.msgs[0]
    assert len(closed["steps"]) == 2 and closed["sid"] == SESSION["id"]


@pytest.mark.asyncio
async def test_prepare_execution_all_manual_closes(monkeypatch):
    monkeypatch.setattr(ms, "_persist_manual_close", lambda **kw: None)

    async def _noop(_sid):
        return None
    monkeypatch.setattr(ms, "_mark_attention", _noop)
    sent = _Sent()
    out = await ms.prepare_execution(session=SESSION, spec=SPEC, todos=[T1, T2], wa_send=sent, projects=PROJECTS)
    assert out == {"closed": True} and len(sent.msgs) == 1


@pytest.mark.asyncio
async def test_prepare_execution_mixed_skips_manual_only(monkeypatch):
    skipped = []
    monkeypatch.setattr(ms, "_skip_manual_todos",
                        lambda **kw: [dict(s, milestone_ids=["ms_1"]) for s in kw["steps"] if skipped.append(s["todo_id"]) is None])
    sent = _Sent()
    out = await ms.prepare_execution(session=SESSION, spec=SPEC, todos=[T1, CODE_TODO], wa_send=sent,
                                     projects=PROJECTS)
    assert skipped == [T1["id"]]
    assert out["registry"]["steps"][0]["milestone_ids"] == ["ms_1"]
    assert "خطوات يدوية" in sent.msgs[0]


@pytest.mark.asyncio
async def test_prepare_execution_nothing_manual_is_noop():
    sent = _Sent()
    assert await ms.prepare_execution(session=SESSION, spec=SPEC, todos=[CODE_TODO], wa_send=sent,
                                      projects=PROJECTS) == {}
    assert sent.msgs == []


# ── B: runtime detection + final summary ──────────────────────────────────

_BLOCK_ERR = ("planner blocked: لا يوجد ملف في المشروع يحتوي على إعدادات الكاش، فهي تُضبط داخل بيئة النشر على AWS "
              "ولا يمكن تعديلها من الكود.")


def _failed(todo_id, err, mid):
    return {"todo_id": todo_id, "ok": False, "idx": 0, "error": err,
            "milestones": [{"ok": False, "error": err, "milestone_id": mid, "project_name": "Auth Server"}]}


def test_runtime_detect_planner_blocked_noncode():
    r = _failed("todo_x", _BLOCK_ERR, "ms_1")
    vague = {"id": "todo_x", "description": "Fix the sign-in error", "data": {"todo_type": "code_change"}}
    assert ms.runtime_detect(vague, r, session=SESSION, spec=SPEC, projects=PROJECTS)
    assert r["manual_step"]["milestone_ids"] == ["ms_1"]


def test_runtime_detect_empty_plan_on_manual_todo():
    r = _failed(T2["id"], "planner_emitted_empty_plan: machine_plan has no files_to_modify", "ms_2")
    assert ms.runtime_detect(T2, r, session=SESSION, spec=SPEC, projects=PROJECTS)


def test_preview_message_for_manual_step_and_no_ellipsis():
    from v2.orchestration.spec_pipeline_v2 import _format_todo_preview_message
    r = _failed(T1["id"], _BLOCK_ERR, "ms_1")
    assert ms.runtime_detect(T1, r, session=SESSION, spec=SPEC, projects=PROJECTS)
    msg = _format_todo_preview_message(T1, r, 0, 2)
    assert "Step 1 of 2 — a settings change outside the code" in msg
    assert "Redis__Host" in msg and "health/redis" in msg
    assert "…" not in msg and not any(x in msg for x in _RESEND)
    # C: an ordinary failed step shows its full main sentence (title), never "…"
    plain = _format_todo_preview_message(T1, {"ok": False, "milestones": []}, 0, 2)
    assert "تصحيح إعدادات الاتصال بالكاش في نشر خادم المصادقة" in plain and "…" not in plain


def test_final_summary_all_manual_is_honest():
    from v2.orchestration.spec_pipeline import _format_final_summary
    steps = [ms.build_step(T1, evidence=_ev(), projects=PROJECTS, kinds=["env_config"]),
             ms.build_step(T2, evidence=_ev(), projects=PROJECTS, kinds=["network"])]
    steps[0]["milestone_ids"], steps[1]["milestone_ids"] = ["ms_1"], ["ms_2"]
    results = [{"ok": False, "milestone_id": "ms_1", "project_name": "Auth Server", "error": _BLOCK_ERR},
               {"ok": False, "milestone_id": "ms_2", "project_name": "Auth Server",
                "error": "planner_emitted_empty_plan: machine_plan has no files"}]
    block = ms.annotate_final({"manual_steps": {"steps": steps}}, results)
    assert all(r["manual_step"] for r in results) and ms.only_manual_failures(results)
    out = ms.insert_before_tail(_format_final_summary(results), block)
    assert out.startswith("*🛠 No code change needed")
    assert out.index("Still needed on your side") < out.rindex("---")
    assert "❌" not in out and not any(x in out for x in ("one line", "send the task again", "resend"))
    assert "Redis__Host" in out and "TCP 6379" in out


def test_final_summary_with_pr_and_manual_says_partly():
    from v2.orchestration.spec_pipeline import _format_final_summary
    step = ms.build_step(T1, evidence=_ev(), projects=PROJECTS, kinds=["env_config"])
    step["milestone_ids"] = ["ms_1"]
    results = [{"ok": False, "milestone_id": "ms_1", "project_name": "Auth Server", "error": _BLOCK_ERR},
               {"ok": True, "milestone_id": "ms_9", "project_name": "Portal", "pr_url": "https://gh/pr/1"}]
    block = ms.annotate_final({"manual_steps": {"steps": [step]}}, results)
    out = ms.insert_before_tail(_format_final_summary(results), block)
    assert "Partly done" in out and "settings change outside the code" in out
    assert not ms.only_manual_failures([r for r in results if r.get("ok") is False] + [
        {"ok": False, "milestone_id": "ms_z", "error": "boom"}])


def test_final_summary_without_manual_block_is_unchanged():
    from v2.orchestration.spec_pipeline import _format_final_summary
    results = [{"ok": True, "milestone_id": "m", "project_name": "P", "pr_url": "https://gh/pr/2"}]
    before = _format_final_summary(results)
    assert ms.annotate_final({}, results) == ""
    assert ms.insert_before_tail(before, "") == before == _format_final_summary(results)


def test_register_dedupes_by_todo():
    v2 = {}
    ms.register(v2, {"manual_step": {"todo_id": "a", "n": 1}})
    ms.register(v2, {"manual_step": {"todo_id": "a", "n": 2}})
    assert v2["manual_steps"]["steps"] == [{"todo_id": "a", "n": 2}]


# ── approval card ──────────────────────────────────────────────────────────

def _card(ts):
    return "Plan:\n" + "\n".join(f"  ⏳ {ms._todo_data(t).get('title') or t['description']}" for t in ts) + \
        "\n\n---\n\n✅ Approve All\n📝 Revise\n❌ Cancel"


def test_card_marks_manual_steps_above_the_tail():
    out = ms.decorate_approval_card(_card, SPEC, [T1, CODE_TODO], projects=PROJECTS)
    assert "🛠 Manual step (outside the code) — تصحيح" in out
    assert out.index("Manual steps — outside the code") < out.index("---")
    assert out.rstrip().endswith("❌ Cancel")


def test_session_lang_falls_back_to_script():
    assert ms.session_lang({}, SPEC) == "ar"
    assert ms.session_lang({}, {"user_message": "please fix the login"}) == "en"
    assert ms.session_lang(SESSION, {}) == "ar"


def test_pipeline_wiring_pins():
    """The non-code path is wired at every gate (source pins — the drivers
    are too heavy to run hermetically here)."""
    import pathlib
    root = pathlib.Path(__file__).resolve().parents[1] / "v2" / "orchestration"
    v2 = (root / "spec_pipeline_v2.py").read_text(encoding="utf-8")
    assert "_manual.prepare_execution(session=session, spec=spec, todos=approved_todos" in v2
    assert '_cause = "manual_settings"' in v2 and "cur_attempts = MAX_ATTEMPTS\n        _manual.register" in v2
    assert "break  # a settings change outside the code" in v2          # DAG-parallel: no retry
    assert '!= "skipped":  # skipped = manual step' in v2                # PR still opens on the code todo
    assert "_manual.insert_before_tail(msg, _manual_block)" in v2
    assert '_short(todo.get("description")' not in v2                   # C: no 90-char cut of the step
    orch = (root / "spec_orchestrator.py").read_text(encoding="utf-8")
    assert orch.count("_manual.close_if_all_manual(") == 4


# ══ first-cut tests (60b85752) ══════════════════════════════════════════════

AGENT = pathlib.Path(__file__).resolve().parents[1]

# The two real todos from spec_66fcf4c (prod rows, 2026-10-21).
TODO_ENV = {
    "id": "todo_ed3a6085e33d4813", "project_ids": ["proj_57fcfe040580"],
    "description": ("خادم المصادقة لا يستطيع الوصول إلى خدمة الكاش لأن عنوان الاتصال المضبوط في بيئة "
                    "النشر غير صحيح أو لا يمكن حله. يجب ضبط عنوان الكاش والمنفذ وتفعيل التشفير وكلمة "
                    "المرور بالقيم الصحيحة لبيئة الإنتاج. هذا تعديل إعدادات فقط. لا يُعدَّل كود معالجة "
                    "الأخطاء الذي يرجع رسالة عدم التوفر المؤقت، ولا كود قراءة الإعدادات، فكلاهما يعمل كما صُمم."),
    "data": {"title": "تصحيح إعدادات الاتصال بالكاش في نشر خادم المصادقة", "todo_type": "config_change",
             "primary_artifact": ("إعدادات بيئة النشر لخادم المصادقة: ConnectionStrings__Redis أو "
                                  "AWS__Redis أو Redis__Host/Port/Ssl/Password"),
             "touches_files_glob": ["**/*"],
             "done_when": ("بعد إعادة تشغيل خادم المصادقة بالإعدادات المصححة، يرجع فحص صحة الكاش في "
                           "خادم المصادقة حالة سليمة بدلاً من فشل الاتصال.")},
}
TODO_SG = {
    "id": "todo_b6c174b3c88c4f88", "project_ids": ["proj_57fcfe040580"],
    "description": ("يجب أن تسمح مجموعة الأمان الخاصة بالكاش بالاتصال الداخلي من خادم المصادقة على المنفذ "
                    "6379، وأن يكون الكاش وخادم المصادقة في شبكة تسمح بالوصول بينهما. هذا تعديل بنية "
                    "تحتية فقط ولا يغيّر أي سلوك في الكود."),
    "data": {"title": "السماح لخادم المصادقة بالوصول إلى الكاش عبر الشبكة", "todo_type": "config_change",
             "primary_artifact": "إعدادات الشبكة الخاصة (VPC) ومجموعة الأمان (security group) بين خادم المصادقة وخدمة الكاش على المنفذ 6379",
             "touches_files_glob": ["**/*"], "done_when": "خادم المصادقة قادر على فتح اتصال بالكاش على المنفذ 6379"},
}
TODO_IN_REPO_CONFIG = {
    "id": "t3", "description": "Set the Redis connection string in the deployment environment config",
    "data": {"title": "Fix Redis config", "todo_type": "config_change",
             "primary_artifact": "src/Auth/appsettings.Production.json", "touches_files_glob": ["**/*"]},
}
TODO_CODE = {"id": "t4", "description": "Add a retry around the Redis health check",
             "data": {"title": "Retry health check", "todo_type": "code_change",
                      "primary_artifact": "the env var reader", "touches_files_glob": ["src/**/*.cs"]}}


@pytest.fixture(autouse=True)
def _flag(monkeypatch):
    pass


def test_incident_steps_are_manual_and_code_steps_are_not():
    assert ms.is_manual(TODO_ENV) and ms.is_manual(TODO_SG)
    assert not ms.is_manual(TODO_IN_REPO_CONFIG)   # a repo file -> it IS a code change
    assert not ms.is_manual(TODO_CODE)
    code, manual = ms.split_manual([TODO_CODE, TODO_ENV, TODO_SG])
    assert code == [TODO_CODE] and manual == [TODO_ENV, TODO_SG]


def test_instructions_say_what_where_and_how_to_verify():
    out = ms.instructions(TODO_ENV, project_name="Auth Server")
    assert out.startswith("This is a settings change outside the code")
    assert "ConnectionStrings__Redis" in out and "(service: Auth Server)" in out
    assert "How to check it worked: بعد إعادة تشغيل" in out
    assert "resend" not in out.lower() and "send it again" not in out.lower()
    plain = ms.instructions(TODO_ENV, plain=True)
    assert "pass it to whoever manages your servers/hosting" in plain


def test_plan_card_shows_manual_steps_above_buttons(monkeypatch):
    from v2.orchestration import spec_approval_ui as ui
    spec = {"id": "spec_66fcf4c", "user_message": "MCP login shows temporarily_unavailable",
            "analysis": {"intent": "Fix the sign-in outage"}}
    for nontech in (True, False):
        card = ui.format_spec_approval_message(spec, [TODO_ENV, TODO_SG], nontechnical=nontech)
        i = card.index("Manual steps — outside the code")   # one block (integrated 🛠 copy)
        assert i < card.rindex("✅") and i < card.rindex("❌")
        assert " 1: تصحيح إعدادات الاتصال بالكاش في نشر خادم المصادقة*" in card
        assert " 2: السماح لخادم المصادقة بالوصول إلى الكاش عبر الشبكة*" in card and "6379" in card
        assert card.count("Manual steps — outside the code") == 1 and "🧩" not in card
    assert "Manual step" not in ui.format_spec_approval_message(spec, [TODO_CODE])


def test_after_empty_plan_stamps_milestone_and_renders_plainly(monkeypatch):
    spec_mod = importlib.import_module("v2.spec")
    persisted = []
    monkeypatch.setattr(spec_mod, "update_milestone_status",
                        lambda mid, st, **k: persisted.append((mid, st, k.get("error", "")[:40])))
    plain_todo = {"id": "x", "description": "Point the auth server at the right cache host in the deployment environment",
                  "data": {"todo_type": "code_change"}}
    outs = [{"ok": False, "milestone_id": "ms_9df9", "project_name": "Auth Server",
             "error": "planner_emitted_empty_plan: machine_plan has no files_to_modify"},
            {"ok": True, "milestone_id": "ms_ok"}]
    assert ms.stamp_manual_milestones(plain_todo, outs)
    assert outs[0]["manual_step"] and outs[0]["error"].startswith(ms.MARKER)
    assert persisted == [("ms_9df9", "failed", ms.MARKER + " This is a settings")]
    from v2.orchestration.spec_pipeline_v2 import _classify_failure_cause, scrub_error_for_customer
    assert _classify_failure_cause(outs[0]["error"]) == "manual_step"
    txt = scrub_error_for_customer(outs[0]["error"])
    assert txt.startswith("This is a settings change outside the code") and "resend" not in txt.lower()
    from v2.orchestration.spec_pipeline import _render_failure_singleton
    line = _render_failure_singleton("Auth Server", outs[0]["error"])
    assert line.startswith("🧩 *Auth Server* — This is a settings change") and "❌" not in line


def test_real_code_gap_stays_a_failure():
    outs = [{"ok": False, "error": "planner_emitted_empty_plan: machine_plan has no files_to_modify"}]
    assert not ms.stamp_manual_milestones(TODO_CODE, outs)
    assert "manual_step" not in outs[0]


def test_planner_blocked_has_no_resend_advice():
    from v2.orchestration.spec_pipeline_v2 import _CASCADE_CUSTOMER_BLURB, scrub_error_for_customer
    for key in ("planner_blocked", "manual_step"):
        b = _CASCADE_CUSTOMER_BLURB[key].lower()
        assert "resend" not in b and "send it again" not in b and "add one line" not in b
    out = scrub_error_for_customer("planner_emitted_empty_plan: machine_plan has no files_to_modify")
    assert "resend" not in out.lower() and "one line" not in out.lower()


def test_step_title_never_cuts_mid_sentence():
    assert ms.step_title(TODO_ENV) == "تصحيح إعدادات الاتصال بالكاش في نشر خادم المصادقة"
    no_title = {"description": TODO_SG["description"]}
    assert ms.step_title(no_title) == TODO_SG["description"]          # 194 chars: whole
    long = {"description": ("First sentence is the reason it matters. " * 12).strip()}
    out = ms.step_title(long, limit=120)
    assert out.endswith(".") and "…" not in out and len(out) <= 120
    from v2.orchestration.spec_pipeline_v2 import _format_todo_preview_message
    msg = _format_todo_preview_message({"description": TODO_SG["description"]},
                                       {"ok": True, "milestones": []}, 0, 2)
    assert TODO_SG["description"] in msg and "…" not in msg


def test_per_todo_message_for_manual_step():
    from v2.orchestration.spec_pipeline_v2 import _format_todo_preview_message
    msg = _format_todo_preview_message(TODO_ENV, {"ok": False, "manual_step": True, "milestones": []}, 0, 2)
    assert msg.startswith("\n🧩 *Step 1 of 2 — manual step*")
    assert "needs attention" not in msg and "resend" not in msg.lower()


@pytest.mark.asyncio()
async def test_start_execution_skips_manual_and_runs_codeable(monkeypatch):
    import v2.orchestration.spec_orchestrator as so
    spec_mod = importlib.import_module("v2.spec")
    sent, skipped, closed, started = [], [], [], []

    async def _wa(phone, text, channel, chat_id):
        sent.append(text)
    monkeypatch.setattr(spec_mod, "update_todo", lambda tid, **k: skipped.append((tid, k)))
    monkeypatch.setattr(spec_mod, "update_spec", lambda sid, **k: closed.append(("spec", k)))
    sm = so.session_manager
    monkeypatch.setattr(sm, "close", lambda sid, reason: closed.append(("session", reason)))
    monkeypatch.setattr(sm, "update", lambda sid, **k: None)
    monkeypatch.setattr(ms, "reader_is_plain", lambda s: False)
    from v2.orchestration import background_utils as bu
    monkeypatch.setattr(bu, "_safe_background", lambda coro, *a, **k: (started.append(1), coro.close()))
    o = so.SpecOrchestrator(_wa)
    sess = {"id": "94ea0801", "phone": "u1", "tenant_id": "t"}
    # all manual -> instructions, closed honestly, nothing executed
    out = await o._start_execution(sess, {"id": "spec_66fcf4c"}, [TODO_ENV, TODO_SG], "t", "w", "slack", "D")
    assert out == "" and started == [] and len(sent) == 1
    assert ("session", "completed") in closed          # honest close: no_changes_needed + completed_manual
    assert [c for c in closed if c[0] == "spec"][0][1]["state"] == "no_changes_needed"
    assert [c for c in closed if c[0] == "spec"][0][1]["analysis"]["outcome"] == "completed_manual"
    assert [s[0] for s in skipped] == ["todo_ed3a6085e33d4813", "todo_b6c174b3c88c4f88"]
    assert skipped[0][1]["state"] == "skipped" and skipped[0][1]["data"]["manual_step"]
    assert "Manual step 1: " in sent[0] and "Manual step 2: " in sent[0]
    assert "No code change is needed" in sent[0] and "resend" not in sent[0].lower()
    # mixed, v2 driver -> the pipeline gate (prepare_execution) owns it; the codeable one executes
    import v2.orchestration.spec_pipeline_v2 as v2mod
    monkeypatch.setattr(v2mod, "is_v2_enabled", lambda: True)
    sent.clear(); closed.clear(); skipped.clear()
    await o._start_execution(sess, {"id": "spec_x"}, [TODO_CODE, TODO_ENV], "t", "w", "slack", "D")
    await asyncio.sleep(0)
    assert started == [1] and closed == [] and sent == [] and skipped == []
    # mixed, legacy driver -> manual told + skipped here, codeable one executes
    monkeypatch.setattr(v2mod, "is_v2_enabled", lambda: False)
    monkeypatch.setattr(ms, "_skip_manual_todos", lambda **kw: [skipped.append(st["todo_id"]) or st for st in kw["steps"]])
    await o._start_execution(sess, {"id": "spec_x"}, [TODO_CODE, TODO_ENV], "t", "w", "slack", "D")
    await asyncio.sleep(0)
    assert started == [1, 1] and closed == [] and skipped == ["todo_ed3a6085e33d4813"]
    assert "1 of 2 steps are manual" in sent[0] and "No code change is needed" not in sent[0]


def test_retry_loops_never_retry_a_manual_step():
    src = (AGENT / "v2" / "orchestration" / "spec_pipeline_v2.py").read_text(encoding="utf-8")
    assert '("manual_step" if result.get("manual_step") else "")' in src          # DAG loop
    assert 'cur_attempts < MAX_ATTEMPTS and not todo_result.get("manual_step")' in src  # serial loop
    assert '"manual_step": _manual_hit' in src
    assert "stamp_manual_milestones(todo, milestones_out)" in src


# ══ integration (first cut + full version, one flow) ═══════════════════════

def test_first_cut_stamp_becomes_full_step_for_final_block(monkeypatch):
    """A milestone stamped by stamp_manual_milestones() (manual_step=True) is
    upgraded by runtime_detect() to the full step, so register() + the final
    🛠 block see it (the DAG park branch + serial path both call it)."""
    spec_mod = importlib.import_module("v2.spec")
    monkeypatch.setattr(spec_mod, "update_milestone_status", lambda *a, **k: None)
    outs = [{"ok": False, "milestone_id": "ms_1", "project_name": "Auth Server",
             "error": "planner_emitted_empty_plan: machine_plan has no files_to_modify"}]
    assert ms.stamp_manual_milestones(TODO_ENV, outs)
    result = {"ok": False, "milestones": outs, "manual_step": True, "idx": 0}
    assert ms.runtime_detect(TODO_ENV, result, session={}, spec={}, projects={})
    assert isinstance(result["manual_step"], dict) and result["manual_step"]["milestone_ids"] == ["ms_1"]
    v2 = {}
    ms.register(v2, result)
    block = ms.annotate_final(v2, [{"ok": False, "milestone_id": "ms_1", "error": outs[0]["error"]}])
    assert "Still needed on your side" in block and "Redis__Host" in block


def test_plan_for_joins_first_cut_rule():
    t = {"id": "x", "description": "Set the Redis__Host environment variable on the deployment.",
         "data": {"todo_type": "config_change"}}
    assert not ms.classify_todo(t)["manual"] and ms.is_manual(t)
    plan = ms.plan_for(spec={}, todos=[t], projects={})
    assert [s["todo_id"] for s in plan["manual"]] == ["x"]
    assert "first_cut_is_manual" in plan["verdicts"]["x"]["reasons"]


def test_repo_file_in_description_blocks_first_cut_rule():
    t = {"id": "x", "description": "Read the env var in src/config/cache.ts", "data": {"todo_type": "config_change"}}
    assert not ms.is_manual(t)
