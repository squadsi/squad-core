"""2026-11-01 — the user's attached files reach analysis / planner / executor.

Prod: spec_3a40bcee38294416 (Example «Super Agent»): the .docx was received,
parsed and merged into spec.user_message, but the planner context put 18 397
chars of vibe first and unified.py head-clips at 16 000 → the request + file
never reached the planner; it asked Alex to paste the file (twice).
"""
from __future__ import annotations

import io
import os
import zipfile

import pytest

from v2 import attachment_context as ac
from v2 import attachments as att


def _docx(text: str) -> bytes:
    body = "".join(f"<w:p><w:r><w:t>{line}</w:t></w:r></w:p>" for line in text.split("\n"))
    doc = ('<?xml version="1.0" encoding="UTF-8"?><w:document xmlns:w="http://schemas.openxmlformats.org/'
           f'wordprocessingml/2006/main"><w:body>{body}</w:body></w:document>')
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("[Content_Types].xml", "<Types/>")
        z.writestr("word/document.xml", doc)
    return buf.getvalue()


def _request(tmp_path, text="سطر البرومبت\nالسطر الثاني", name="البرومبت الرئيسي لصفحات الدورات.docx"):
    data = _docx(text)
    a = att.extract(name, "", data)
    p = tmp_path / f"saved-{a.sha}.docx"
    p.write_bytes(data)
    a.saved_path = str(p)
    bad = att.Attachment(name="old.pdf", kind="pdf", status="failed", reason="no_access")
    return "بدي تستبدل ال prompt بهذا الموجود في الملف\n\n" + att.render_context([a, bad]), a


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    ac._cache.clear()
    ac._text_cache.clear()


SID = "bdcce076-b5f1-467a-9cc7-df78f473065a"


def _stub(monkeypatch, items):
    monkeypatch.setattr(ac, "collect", lambda sid: items if sid == SID else [])


def test_parse_round_trips_render_context(tmp_path):
    req, a = _request(tmp_path)
    items = ac.parse(req)
    assert [i["name"] for i in items] == ["البرومبت الرئيسي لصفحات الدورات.docx", "old.pdf"]
    ok, bad = items
    assert ok["status"] == "ok" and ok["path"] == a.saved_path and "سطر البرومبت" in ok["text"]
    assert "Word" in ok["meta"]
    assert bad["status"] == "failed" and bad["reason"]


def test_parse_stops_at_next_request_section(tmp_path):
    req, _ = _request(tmp_path)
    items = ac.parse(req + "\n\n## Previous todos in this spec\n### 📎 not-a-file (x)\n")
    assert len(items) == 2


def test_merge_resent_file_drops_the_failure():
    failed = {"name": "a.docx", "meta": "docx", "status": "failed", "reason": "no_access", "path": "", "text": ""}
    ok = {"name": "a.docx", "meta": "Word", "status": "ok", "reason": "", "path": "/x/a.docx", "text": "t"}
    assert ac._merge([[failed], [ok]]) == [ok]


def test_collect_reads_spec_and_earlier_chat_messages(monkeypatch, tmp_path):
    import db
    req, _ = _request(tmp_path)
    earlier, _ = _request(tmp_path, text="ملف أقدم", name="earlier.txt")
    calls = []

    def fetch_one(sql, params=None):
        return {"phone": "905348707240", "chat_id": "D0AQ", "created_at": "2026-11-01T14:39:37Z"}

    def fetch_all(sql, params=None):
        calls.append(sql)
        if "FROM specs" in sql:
            return [{"user_message": req}]
        assert params[0] == SID and params[1] == "905348707240" and params[2] == "D0AQ"
        return [{"text": earlier}]

    monkeypatch.setattr(db, "fetch_one", fetch_one)
    monkeypatch.setattr(db, "fetch_all", fetch_all)
    names = [i["name"] for i in ac.collect(SID)]
    assert "البرومبت الرئيسي لصفحات الدورات.docx" in names and "earlier.txt" in names
    assert ac.collect(SID) and len(calls) == 2          # cached


def test_collect_off_or_not_a_session(monkeypatch):
    assert ac.collect(SID) == []
    assert ac.collect("xrepo:proj_1") == []


def test_full_text_rereads_saved_file_past_the_20k_inline_clip(tmp_path):
    long = "\n".join(f"line {i} " + "س" * 40 for i in range(800))      # ~40k chars
    req, a = _request(tmp_path, text=long)
    assert a.truncated
    item = ac.parse(req)[0]
    assert len(ac.full_text(item)) > 30_000


def test_prompt_block_inline_then_paging_hint(monkeypatch, tmp_path):
    long = "\n".join("x" * 50 for _ in range(200))
    req, _ = _request(tmp_path, text=long)
    _stub(monkeypatch, ac.parse(req))
    block = ac.prompt_block(SID, cap=1000)
    assert block.lstrip().startswith("## Files the user attached to this request — READ FIRST")
    assert "NEVER ask the user to paste" in block
    assert "read_attachment(" in block and "shown 1000 of" in block
    assert "old.pdf" in block and "could NOT be read" in block
    assert ac.prompt_block("00000000-0000-0000-0000-000000000000") == ""


def test_unified_puts_files_outside_the_context_clip():
    """The bug: vibe first + head clip at 16k dropped the request. The block is
    composed OUTSIDE context[:_ctx_cap] and the tools are registered."""
    src = open(os.path.join(os.path.dirname(ac.__file__), "agents", "unified.py"), encoding="utf-8").read()
    # 2026-11-09: the clip moved into planner_protected.project_context (identical render without markers).
    assert 'attachment_context.pinned_block(session_id) + __import__("v2.orchestration.planner_protected"' in src
    assert ".project_context(context, _ctx_cap)" in src
    assert "attachment_context.extend_tools(" in src


def test_answers_block_pins_the_customer_answer(monkeypatch):
    import db
    monkeypatch.setattr(db, "fetch_all", lambda sql, params=None: [
        {"q": "هل يمكنك لصق النص الكامل؟", "a": "موجود في الملف المرفق"}] if "FROM milestones" in sql else [])
    block = ac.answers_block(SID)
    assert "ALREADY ANSWERED" in block and "موجود في الملف المرفق" in block
    assert ac.answers_block("xrepo:1") == ""
    monkeypatch.setattr(ac, "collect", lambda sid: [])
    assert ac.pinned_block(SID) == block


def test_tools_list_and_page(monkeypatch, tmp_path):
    long = "\n".join("y" * 50 for _ in range(100))
    req, _ = _request(tmp_path, text=long)
    _stub(monkeypatch, ac.parse(req))
    lst, rd = ac.build_tools(SID)
    assert "البرومبت" in lst.invoke({})
    out = rd.invoke({"name": "البرومبت", "offset": 100, "limit": 1000})
    assert out.startswith("[البرومبت الرئيسي لصفحات الدورات.docx — chars 100..1100 of")
    assert "could not be read" in rd.invoke({"name": "old.pdf"})
    assert "no attached file matches" in rd.invoke({"name": "zzz"})
    assert len(ac.extend_tools([], SID)) == 2 and ac.extend_tools([], "x") == []


def test_materialise_copies_into_checkout_git_excluded(monkeypatch, tmp_path):
    req, _ = _request(tmp_path)
    _stub(monkeypatch, ac.parse(req))
    repo = tmp_path / "repo"
    (repo / ".git" / "info").mkdir(parents=True)
    block = ac.materialise(str(repo), {"spec_id": "spec_x"}, session_id=SID)
    files = sorted(os.listdir(repo / ".sq-attachments"))
    assert any(f.endswith(".docx") for f in files) and any(f.endswith(".docx.txt") for f in files)
    assert "/.sq-attachments/" in (repo / ".git" / "info" / "exclude").read_text()
    assert ".sq-attachments/" in block and "سطر البرومبت" in block
    assert ac.materialise(str(repo), {}, session_id="") == ""


def test_redirect_ask_once_when_file_is_attached(monkeypatch, tmp_path):
    req, _ = _request(tmp_path)
    _stub(monkeypatch, ac.parse(req))
    flags = iter([True, False])
    monkeypatch.setattr(ac, "_milestone_flag", lambda mid: next(flags))
    q = "لم أجد الملف المرفق «البرومبت الرئيسي لصفحات الدورات» ولا نصه. هل يمكنك لصق النص الكامل؟"
    sess, ms = {"id": SID}, {"id": "ms_1"}
    err = ac.redirect_ask(sess, ms, q)
    assert err.startswith(ac.REDIRECT_PREFIX) and "البرومبت" in err
    assert ac.redirect_ask(sess, ms, q) == ""                      # once per milestone
    assert ac.redirect_ask(sess, ms, "Which color should the button be?") == ""
    assert ac.redirect_ask({"id": "other"}, ms, q) == ""


def test_retry_feedback_redirects_to_the_files():
    from v2.orchestration.spec_pipeline_v2 import _retry_feedback
    fb = _retry_feedback(2, f"{ac.REDIRECT_PREFIX}: [a.docx] لم أجد الملف")
    assert "ALREADY ATTACHED" in fb and "read_attachment" in fb


def test_explain_failed_names_file_and_reason(monkeypatch):
    _stub(monkeypatch, [{"name": "old.pdf", "meta": "pdf", "status": "failed", "reason": "Slack refused access",
                         "path": "", "text": ""}])
    out = ac.explain_failed({"id": SID}, "ممكن تبعت الملف؟")
    assert "old.pdf" in out and "Slack refused access" in out
    assert ac.explain_failed({"id": SID}, "Which color?") == "Which color?"


def test_pipeline_checks_attachments_before_parking():
    src = open(os.path.join(os.path.dirname(ac.__file__), "orchestration", "spec_pipeline_v2.py"),
               encoding="utf-8").read()
    i = src.index("_attctx.redirect_ask(session, milestone, ask_user_question)")
    assert i < src.index("_pp.park_and_ask(", i)
    pp = open(os.path.join(os.path.dirname(ac.__file__), "orchestration", "planner_park.py"), encoding="utf-8").read()
    assert "explain_failed(session, question)" in pp


def test_executor_gets_the_files():
    src = open(os.path.join(os.path.dirname(ac.__file__), "..", "claude_runner.py"), encoding="utf-8").read()
    assert "materialise_attachments(tmpdir, pr_meta) + memory_block" in src
