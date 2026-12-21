"""docsfix 2026-11-09 (S-9GPC11 step 2, todo_11353e68d5604b71) — synthetic proofs.

a planned new doc (docs/STRIPE.md) is created; stray/unplanned .md
(NOTES.md ...) and an unplanned README stay refused; flag off = legacy block.
a refused write is recorded (kind + path), the 2nd identical
refusal ends the run, the retry is told why (never "write it again"), two attempts
ending on the same refusal stop the retries, and the card states the real our-side
reason (English source -> language layer: ar / tr / de).
"""
from __future__ import annotations

import asyncio
import os
import re
import subprocess

import pytest

import claude_runner as cr
from v2 import card_sentences as cs
from v2 import docs_create as dc
from v2 import tool_refusal as tr
from v2 import write_guard_ctx as wgc
from v2.orchestration import failure_copy as fc
from v2.orchestration import zero_change_replan as zcr

PLAN = {"files_to_create": [{"path": "docs/STRIPE.md", "reason": "config guide", "purpose": "guide"}],
        "files_to_modify": []}
# Same shape as the live todo (spec todo_type code_change, docs glob, Arabic title) — synthetic text.
TODO = {"title": "كتابة ملف توثيق الإعدادات", "todo_type": "code_change", "touches_files_glob": ["docs/**/*"],
        "description": "", "done_when": ""}
INTERNAL = ("write_file", "BLOCKED", "⛔", "tool", ".md file", "SQ_", "docs_new_md")


@pytest.fixture(autouse=True)
def _flags_on(monkeypatch):
    pass


@pytest.fixture
def repo(tmp_path):
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "REDIS.md").write_text("# Redis\n")
    (tmp_path / "README.md").write_text("# Project\n\nline\n")
    return str(tmp_path)


def _bctx(plan=PLAN, todo=TODO, expected=None):
    b = cr._new_build_context()
    b.update(wgc.for_run("write the configuration guide", {"spec_id": "", "todo_id": ""}, plan, expected))
    b["tests_ok"] = False
    b["rails_meta"] = {"spec_id": "spec_x", "todo_id": "todo_x"}
    b["docs_create"]["todo"] = todo                     # the todo row (no DB in tests)
    return b


def _write(repo, b, path, content="# Stripe\n\nvalues\n", **kw):
    return cr._exec_tool("write_file", {"path": path, "content": content, **kw}, repo, b)


# ── docs-create ─────────────────────────────────────────────────────────

def test_planned_doc_is_created(repo):
    b = _bctx()
    assert dc.docs_step(b["docs_create"]) is True          # docs glob -> docs step
    out = _write(repo, b, "docs/STRIPE.md")
    assert out.startswith("✅"), out
    assert open(os.path.join(repo, "docs/STRIPE.md")).read().startswith("# Stripe")


def test_planned_doc_allowed_even_on_a_code_step(repo):
    b = _bctx(todo={"title": "add stripe settings class", "todo_type": "code_change", "touches_files_glob": ["src/**"]})
    assert dc.docs_step(b["docs_create"]) is False
    assert _write(repo, b, "./docs/STRIPE.md").startswith("✅")


def test_unplanned_notes_md_still_blocked(repo):
    b = _bctx()
    for p in ("NOTES.md", "docs/NOTES.md", "SUMMARY.md", "CHANGES.md", "IMPLEMENTATION_SUMMARY.md"):
        out = _write(repo, b, p)
        assert out.startswith("⛔ BLOCKED"), (p, out)
        assert not os.path.exists(os.path.join(repo, p))


def test_docs_step_cannot_add_files_its_plan_does_not_list(repo):
    out = _write(repo, _bctx(), "docs/OTHER.md")
    assert out.startswith("⛔ BLOCKED") and "not one of the plan's files" in out


def test_code_step_stray_md_blocked(repo):
    b = _bctx(plan={"files_to_modify": ["src/app.py"]},
              todo={"title": "fix login bug", "todo_type": "code_change", "touches_files_glob": ["src/**"]})
    assert _write(repo, b, "docs/GUIDE.md").startswith("⛔ BLOCKED")


def test_docs_step_without_plan_list_may_create_docs_but_not_noise(repo):
    b = _bctx(plan={})
    assert _write(repo, b, "docs/GUIDE.md").startswith("✅")
    assert _write(repo, b, "NOTES.md").startswith("⛔ BLOCKED")


def test_readme_never_created_or_overwritten_unless_planned(repo):
    b = _bctx()
    assert _write(repo, b, "docs/README.md").startswith("⛔ BLOCKED")
    out = _write(repo, b, "README.md", content="# replaced\n")
    assert out.startswith("⛔ BLOCKED") and "README" in out
    assert open(os.path.join(repo, "README.md")).read().startswith("# Project")
    # a targeted patch still works
    assert cr._exec_tool("write_file", {"path": "README.md", "old_str": "line", "new_str": "line2"}, repo, b).startswith("✅")
    # planned -> overwrite allowed
    b2 = _bctx(plan={"files_to_modify": ["README.md"]})
    assert _write(repo, b2, "README.md", content="# new\n").startswith("✅")


def test_plan_verify_additions_are_seen(repo):
    plan = {"files_to_create": [], "files_to_modify": ["src/a.py"]}
    b = _bctx(plan=plan)
    plan["files_to_create"].append("docs/STRIPE.md")      # plan-verify repair after the context was built
    assert _write(repo, b, "docs/STRIPE.md").startswith("✅")


# ── tool-refusal-reason ─────────────────────────────────────────────────

def _loop(repo, b, path, n=17):
    """The executor loop's two calls per write (claude_runner: _exec_tool -> after_tool)."""
    res = ""
    for i in range(n):
        args = {"path": path, "content": "# x\n"}
        res = cr._exec_tool("write_file", args, repo, b)
        res, stop = tr.after_tool("write_file", args, res, repo, b)
        if stop:
            return i + 1, res
    return n, res


def test_with_the_fix_the_same_loop_writes_once(repo):
    b = _bctx()
    calls, last = _loop(repo, b, "docs/STRIPE.md", n=1)
    assert last.startswith("✅") and not b.get("tool_refusals")


def test_close_round_answers_every_later_tool_call():
    class T:
        def __init__(self, i):
            self.id = i
    calls, msgs = [T("a"), T("b"), T("c")], []
    assert tr.close_round(msgs, calls, calls[0]) is True
    assert [m["tool_call_id"] for m in msgs] == ["b", "c"] and all(m["role"] == "tool" for m in msgs)


def test_first_refusal_tells_the_model_not_to_repeat(repo):
    b = _bctx()
    res = _write(repo, b, "NOTES.md")
    res, stop = tr.after_tool("write_file", {"path": "NOTES.md"}, res, repo, b)
    assert not stop and "do not repeat the same write" in res


def test_classify_kinds():
    assert tr.classify("⛔ BLOCKED: Path traversal detected: ../x") == "path_outside"
    assert tr.classify("⛔ BLOCKED: `Dockerfile` is an infrastructure file (...)") == "infra_file"
    assert tr.classify("⛔ BLOCKED: the user did not ask for tests — do not create or change test files") == "test_file"
    assert tr.classify(dc.readme_refusal("README.md")) == "readme_overwrite"
    for why in ("legacy_block", "readme_unplanned", "noise_unplanned", "unplanned"):
        assert tr.classify(dc.new_md_refusal("a.md", why)) == "docs_new_md"
    assert tr.classify("✅ docs/a.md updated") == ""
    assert tr.classify("❌ old_str not found in a.py") == ""


def test_flag_off_records_nothing(repo, monkeypatch):
    b = _bctx()
    calls, _ = _loop(repo, b, "docs/STRIPE.md", n=5)
    assert calls == 5 and "tool_refusals" not in b
    assert zcr.collect_evidence([repo]) == []


def _hist(path="docs/STRIPE.md", n=2):
    ev = [{"kind": "tool_refused", "refusal": "docs_new_md", "path": path, "ts": 1.0}]
    return [zcr.attempt_record(i + 1, {"ok": False, "milestones": [{"ok": False, "error": ""}]}, ev) for i in range(n)]


def test_retry_is_told_why_and_never_to_write_it_again():
    h = _hist(n=1)
    fb = zcr.retry_feedback(h)
    assert "REFUSED" in fb and "Do NOT attempt it again" in fb and "`docs/STRIPE.md`" in fb
    assert "Write the change NOW with the file tools" not in fb
    note = zcr.PLAN_ERROR_PREFIX + zcr.summary(h)
    assert "NOT include any write the evidence above says was REFUSED" in zcr.planner_section(note)


def test_two_attempts_on_the_same_refusal_stop_the_retries():
    assert zcr.refusal_repeat_stop(_hist(n=2), True) is True
    assert zcr.refusal_repeat_stop(_hist(n=1), True) is False
    h = _hist(n=1) + _hist(path="docs/OTHER.md", n=1)
    assert zcr.refusal_repeat_stop(h, True) is False
    assert zcr.refusal_repeat_stop(_hist(n=2), False) is False


def test_pipeline_and_runner_wire_the_seams():
    src = open(os.path.join(os.path.dirname(cr.__file__), "v2/orchestration/spec_pipeline_v2.py")).read()
    assert "or _zcr.refusal_repeat_stop(_zc_hist, _zc_now)" in src
    rsrc = open(cr.__file__).read()
    assert "_tool_refusal.after_tool(_tool_name, _tool_args, result, tmpdir, _bctx)" in rsrc
    assert "_bctx.update(_write_guard_ctx.for_run(task, pr_meta, plan_machine, expected_files))" in rsrc
    assert "_docs_create.write_guard(path, full, inputs, bctx)" in rsrc
    assert "_tool_refusal.close_round(messages, _tool_calls, tc)" in rsrc


def test_exhausted_step_records_refusal_on_the_step():
    h = _hist(n=2)
    err = zcr.exhaustion_error(h)
    assert "refused=docs_new_md:docs/STRIPE.md" in err
    res = {"ok": False, "error": "", "milestones": [{"ok": False, "error": "", "milestone_id": "ms_1"}]}
    zcr.finish(res, h, True, "", "ar")
    assert res["milestones"][0]["tool_refusals"] == [{"kind": "docs_new_md", "path": "docs/STRIPE.md"}]
    assert res["tool_refusals"] and res["milestones"][0]["error"].startswith(zcr.EXHAUST_PREFIX)


# ── the card: real our-side reason, English source, language layer ────────

ERR = zcr.exhaustion_error(_hist(n=2))
WORD = {"ar": "السبب من طرفنا", "tr": "bizim tarafımızdaki neden", "de": "der Grund liegt bei uns"}


def _no_internal(text):
    for w in INTERNAL:
        assert w not in text, (w, text)


def test_customer_reason_english_no_internal_names():
    reason, nxt = fc.customer_failure(ERR, lang="ar")
    assert "our system refused to write `docs/STRIPE.md`" in reason
    assert "a safety rule on our side blocks creating new documentation files" in reason
    assert "this is on our side, not your request" in reason
    assert nxt == fc.NEXT_PLAIN   # verifyfix 2026-11-12: never a generic «by hand»
    _no_internal(reason)


def test_step_message_is_english_for_the_outbound_language_layer():
    out = fc.step_failure_lines({"title": "x"}, {"ok": False, "reader_lang": "de", "milestones": [
        {"ok": False, "project_name": "Auth Server", "error": ERR}]}, 1, 2, ["hdr", "_x_", ""])
    body = "\n".join(out)
    assert "Step 2 of 2 — not done" in body and "our system refused to write" in body
    _no_internal(body)


@pytest.mark.parametrize("lang", ["ar", "tr", "de"])
def test_card_reason_rendered_in_the_request_language(lang):
    calls: list = []

    async def fake(text, L):
        calls.append((L, text))
        ids = re.findall(r"`§(\d+)`", text)
        if ids:
            return "\n\n".join(f"`§{i}` {WORD[L]} {i}." for i in ids)
        return WORD[L] + "."

    st = {"lang": lang, "rendered": set(), "next": ""}
    r = {"step_no": 2, "error": ERR, "reader_lang": lang, "ok": False, "project_name": "Auth Server"}
    lines: list = []
    assert fc.render_step_failure(st, r, [r], lines) is True
    fc.finish_step_failures(st, lines)
    raw = "\n".join(lines)
    assert cs.SLOT_START in raw
    out = asyncio.run(cs.localize(raw, lang, translate=fake))
    assert calls and calls[0][0] == lang
    assert "our system refused" in calls[0][1]               # English source went to the layer
    # cardfix 2026-11-09: the whole line is ONE
    # sentence naming the step + project, rendered once in the reader's language
    assert "*Step 2 (Auth Server)* — " in calls[0][1]
    assert WORD[lang] in out and out.startswith("❌ ")
    assert "safety rule" not in out and cs.SLOT_START not in out
    _no_internal(out)


def test_card_english_reader_plain_english():
    st = {"lang": "en", "rendered": set(), "next": ""}
    r = {"step_no": 2, "error": ERR, "reader_lang": "en", "ok": False}
    lines: list = []
    fc.render_step_failure(st, r, [r], lines)
    assert cs.SLOT_START not in lines[0] and "our system refused to write" in lines[0]
