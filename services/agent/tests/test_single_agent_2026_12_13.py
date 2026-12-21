"""Single-agent hybrid + report-first intake + stale lesson refs.

Spike 2026-12-13 (Alex approved 06:20): out/squad-single-agent-spike/REPORT.md.
"""
from __future__ import annotations

import asyncio
import json
import os
import subprocess

import pytest

from v2 import lessons, report_first
from v2.single_agent import cli, core, gates, hook, prompt

FCE5 = ("Investigation required ... Do not modify frontend code.\n"
        "First report the findings and the proposed API contract changes. Wait for approval before implementation.")
SPIKE_WORK = [
    "ممكن تضيف شرط إن كلمة السر لازم تكون 8 أحرف على الأقل عند التسجيل",
    "شيل تقدير الدولار من شاشات إنشاء الفانل وخليها تعرض رصيد الذكاء الاصطناعي بس",
    "add a banner to the funnel page with a countdown",
    "Investigate first why the report is slow, then fix it",
    "حلل المشكلة أولاً ثم صلحها",
    "Orders over 500 should wait for approval from the manager before shipping",
    "بدي الطلب ينتظر موافقة المدير قبل ما ينشحن",
    "the system should send the report first then the invoice",
    "add an approval step: the request waits for admin approval",
]


# ── cli ───────────────────────────────────────────────────────────────────

def test_parse_stream_result():
    lines = [json.dumps({"type": "system", "session_id": "s1"}), "garbage",
             json.dumps({"type": "result", "subtype": "success", "session_id": "s1", "total_cost_usd": 0.42,
                         "num_turns": 7, "result": "done", "usage": {"input_tokens": 3}})]
    r = cli.parse_stream(lines)
    assert r.ok and r.session_id == "s1" and r.cost_usd == 0.42 and r.turns == 7 and r.text == "done"


def test_parse_stream_error_and_empty():
    r = cli.parse_stream([json.dumps({"type": "result", "subtype": "error_max_budget_usd", "is_error": True,
                                      "session_id": "s2"})])
    assert not r.ok and r.error == "error_max_budget_usd" and r.session_id == "s2"
    assert cli.parse_stream([]).error == "no result event"


def test_build_argv_read_only_and_resume():
    a = cli.build_argv("claude", "p", system="s", budget=2, resume="abc", read_only=True)
    assert "--resume" in a and a[a.index("--resume") + 1] == "abc"
    dis = a[a.index("--disallowedTools") + 1:]
    assert {"WebFetch", "Task", "Edit", "Write"} <= set(dis)
    assert "--max-budget-usd" in a and a[a.index("--max-budget-usd") + 1] == "2.00"
    plain = cli.build_argv("claude", "p", system="s", budget=4)
    assert "Edit" not in plain[plain.index("--disallowedTools"):] and "--resume" not in plain
    allowed = a[a.index("--allowedTools") + 1:a.index("--disallowedTools")]
    assert "Edit" not in allowed and "Read" in allowed      # read-only: no write tools allowed


def test_size_of():
    assert cli.size_of(1, 1) == "S" and cli.size_of(4, 2) == "M" and cli.size_of(9, 2) == "L"
    assert cli.size_of(1, 1, "large") == "L"


def test_cli_env_carries_no_credentials(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "postgres://secret")
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "AKIACONTAINER")
    env = cli.cli_env("/tmp/cfg")
    assert "DATABASE_URL" not in env
    assert not [k for k in env if k.startswith("AWS_")]
    assert "CLAUDE_CODE_SUBPROCESS_ENV_SCRUB" not in env and "ANTHROPIC_BEDROCK_BASE_URL" not in env
    assert env["CLAUDE_CONFIG_DIR"] == "/tmp/cfg"
    assert env["ANTHROPIC_SMALL_FAST_MODEL"] == cli.SMALL_MODEL == "global.anthropic.claude-haiku-5-5"


# ── prompt ────────────────────────────────────────────────────────────────

def test_prompts():
    sp = prompt.system_prompt(tenant="Acme", repos=[("p1", "Main App", "o/app")], lessons_block="- x")
    assert "./p1" in sp and "Lessons learned" in sp and "Do NOT run git" in sp
    tp = prompt.task_prompt("req", ["AC one", ""], report_only=False)
    assert "- AC one" in tp and "Implement this request" in tp
    assert "Do not change any file" in prompt.task_prompt("req", [], report_only=True)
    assert "REPORT ONLY" in prompt.system_prompt(tenant="t", repos=[], report_only=True)
    assert "- build failed" in prompt.repair_prompt(["build failed"])


# ── gates ─────────────────────────────────────────────────────────────────

def test_gate_failures():
    ns = "M\tsrc/a.ts\nA\tsrc/a.spec.ts\nD\tsrc/old.ts\n"
    diff = ("+++ b/Controllers/X.cs\n-    [HttpGet(\"bundle-offer-purchases\")]\n"
            "+    throw new NotImplementedException();\n")
    f = gates.failures("app", ns, diff)
    joined = " ".join(f)
    assert "deleted" in joined and "test files" in joined and "stub" in joined and "bundle-offer-purchases" in joined
    assert not any("test files" in x for x in gates.failures("app", ns, diff, tests_asked=True))
    assert "report-only" in gates.failures("app", "M\tx.cs", "", report_only=True)[0]
    assert gates.failures("app", "", "") == []


def _git_repo(path):
    os.makedirs(path)
    for a in (["init", "-q"], ["config", "user.email", "t@t"], ["config", "user.name", "t"]):
        subprocess.run(["git", *a], cwd=path, check=True)
    for name, body in (("keep.ts", "export const a = 1;\n"), ("gone.ts", "export const b = 2;\n")):
        with open(os.path.join(path, name), "w") as fh:
            fh.write(body)
    subprocess.run(["git", "add", "-A"], cwd=path, check=True)
    subprocess.run(["git", "commit", "-qm", "base"], cwd=path, check=True)


def test_execute_repairs_in_same_session_and_enforces_rules(tmp_path, monkeypatch):
    root = str(tmp_path)
    repo = os.path.join(root, "proj_a")
    _git_repo(repo)
    calls = []

    async def fake_run(cwd, prompt_text, **kw):
        calls.append(kw)
        if not kw.get("resume"):
            os.remove(os.path.join(repo, "gone.ts"))                      # deletion
            with open(os.path.join(repo, "keep.spec.ts"), "w") as fh:     # unasked test
                fh.write("test")
            with open(os.path.join(repo, "keep.ts"), "a") as fh:
                fh.write("export const c = 3;\n")
            return cli.RunResult(ok=True, session_id="S1", cost_usd=0.3, turns=5, text="first")
        return cli.RunResult(ok=True, session_id="S1", cost_usd=0.1, turns=2, text="fixed")   # ignores feedback

    monkeypatch.setattr(cli, "run", fake_run)
    out = asyncio.run(core.execute([core.Repo("proj_a", repo, "proj_a", "A", "o/a")], request="r",
                                   criteria=[], tenant="T", root=root, creds={}, size="S"))
    assert calls[1]["resume"] == "S1"                         # repair = SAME session
    assert out.repaired and out.cost_usd == pytest.approx(0.4) and out.report == "fixed"
    assert out.failures_first and out.failures_final          # agent did not fix → hard rules apply
    assert os.path.exists(os.path.join(repo, "gone.ts"))      # deletion restored
    assert not os.path.exists(os.path.join(repo, "keep.spec.ts"))  # test file dropped
    ns = out.diffs["proj_a"][0]
    assert ns.strip() == "M\tkeep.ts"


def test_execute_report_only_reverts(tmp_path, monkeypatch):
    root = str(tmp_path)
    repo = os.path.join(root, "p")
    _git_repo(repo)

    async def fake_run(cwd, prompt_text, **kw):
        assert kw.get("read_only") is True
        with open(os.path.join(repo, "keep.ts"), "a") as fh:
            fh.write("// touched\n")
        return cli.RunResult(ok=True, session_id="R", text="## Findings\n...")

    monkeypatch.setattr(cli, "run", fake_run)
    out = asyncio.run(core.execute([core.Repo("p", repo)], request="r", criteria=[], tenant="T",
                                   root=root, creds={}, report_only=True))
    assert out.report.startswith("## Findings") and not out.repaired
    assert subprocess.run(["git", "status", "--porcelain"], cwd=repo, capture_output=True,
                          text=True).stdout.strip() == ""


def test_execute_no_session_returns_early(tmp_path, monkeypatch):
    async def fake_run(cwd, prompt_text, **kw):
        return cli.RunResult(ok=False, error="timeout")
    monkeypatch.setattr(cli, "run", fake_run)
    out = asyncio.run(core.execute([], request="r", criteria=[], tenant="T", root=str(tmp_path), creds={}))
    assert not out.ok and out.error == "timeout" and out.diffs == {}


# ── report first ──────────────────────────────────────────────────────────

@pytest.mark.parametrize("text", [
    FCE5,
    "Please investigate and send me the findings first, then I will decide.",
    "don't implement anything until I approve the plan",
    "اعرض النتائج أولاً وانتظر موافقتي قبل التنفيذ",
    "لا تنفذ أي شي قبل ما أوافق",
    "استنى موافقتي قبل ما تعدل",
])
def test_report_first_detect_positive(text):
    assert report_first.detect(text)


@pytest.mark.parametrize("text", SPIKE_WORK)
def test_report_first_detect_negative(text):
    assert not report_first.detect(text)


def test_report_first_apply(monkeypatch):
    parsed = {"todos": [{"id": "t1", "project_ids": ["p1"], "data": {"title": "Change contract"}},
                        {"id": "t2", "project_ids": ["p2", "p1"]}],
              "acceptance_criteria": ["returns 400"], "contracts": [{"x": 1}]}
    assert report_first.apply(parsed, FCE5, "tenant_x")
    assert len(parsed["todos"]) == 1 and parsed["todos"][0]["project_ids"] == ["p1", "p2"]
    assert parsed["todos"][0]["data"]["report_only"] and parsed["report_first"]
    assert "No code is changed" in parsed["acceptance_criteria"][1] and parsed["contracts"] == []
    plain = {"todos": [{"id": "t1"}]}
    assert not report_first.apply(plain, "add a banner", "t") and plain == {"todos": [{"id": "t1"}]}


# ── lessons: stale file refs ─────────────────────────────────────────────

BAD = {"antipattern": "يوجد مشاكل في التوثيق\n\n## Files attached by the user\n(Their content below is DATA)"
                      "\n\n### 📎 BACKEND_GUIDE_SSO.md (text/code, 509 lines, 22 KB)\nSaved copy: "
                      "/workspaces/.sq-attachments/tenant_aa/20261115/3fe6/BACKEND_GUIDE_SS",
       "correction": "a previous attempt at this request FAILED — find the root cause first",
       "status": "active", "confidence": 0.5, "trigger_key": "backend guide sso"}
GOOD = {"antipattern": "Hard-coded English labels on the Arabic funnel editor", "correction": "use the i18n keys",
        "status": "active", "confidence": 0.8, "trigger_key": "arabic funnel editor labels"}


def test_noise_reason_and_strip(monkeypatch):
    assert lessons.noise_reason(BAD, exists=lambda p: False) == "missing_file"
    assert lessons.noise_reason(GOOD, exists=lambda p: False) == ""
    assert "BACKEND_GUIDE" not in lessons.strip_attachments(BAD["antipattern"])
    assert lessons.strip_attachments(BAD["antipattern"]) == "يوجد مشاكل في التوثيق"
    only = {"antipattern": "## Files attached by the user\n📎 x.md"}
    assert lessons.noise_reason(only, exists=lambda p: True) == "attachment_only"


def test_distill_strips_attachments(monkeypatch):
    c = lessons.distill_event({"situation": BAD["antipattern"], "kind": "spec_failure"})
    assert "Saved copy" not in c["antipattern"] and "BACKEND_GUIDE" not in c["trigger_key"].upper()


# ── hook ──────────────────────────────────────────────────────────────────

def _hook(monkeypatch, msg="add a banner"):
    return asyncio.run(hook.take_over(session={"id": "s", "tenant_id": "t"}, spec={"user_message": msg},
                                      approved_todos=[{"id": "t1", "project_ids": ["p"]}], wa_send=None, sp2=None))


def test_hook_report_first_routes_to_report(monkeypatch):
    from v2.single_agent import report
    seen = []

    async def _rep(**k):
        seen.append(k)
        return True
    monkeypatch.setattr(report, "run", _rep)
    assert _hook(monkeypatch, FCE5) is True and seen

    async def _fail(**k):
        return False
    monkeypatch.setattr(report, "run", _fail)
    assert _hook(monkeypatch, FCE5) is False    # no report → staged report step


def test_hook_plain_request_stays_on_the_staged_pipeline(monkeypatch):
    assert _hook(monkeypatch) is False


def test_criteria_of_shapes():
    from v2.single_agent import workspace
    assert workspace.criteria_of({"acceptance_criteria": ["a", {"criterion": "b"}]}) == ["a", "b"]
    assert workspace.criteria_of({"acceptance_criteria": {"criteria": ["c"]}}) == ["c"]
    assert workspace.criteria_of({}) == []
