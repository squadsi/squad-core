"""owner-facing chat text never carries Squad's internal reasoning (owner 2026-11-23,
spec_a5ce0bf1ac914697 / sso#60: «_(ما في داعي … TryIssueOwnerSessionForNewAcademyAsync على السطر 1271 …
[evidence:  Controllers/AuthenticationController.cs::1268-1271])_» reached her Slack)."""
from __future__ import annotations

import asyncio
import re

import pytest

from v2 import owner_internals as oi

LEAK = ("_(ما في داعي لأي تغيير في Auth Server: الـ refresh token cookie متحطة أصلاً في CreateAcademy عن طريق الـ "
        "helper method TryIssueOwnerSessionForNewAcademyAsync على السطر 1271، والـ refresh token منشال من الـ "
        "response body على السطر 1268، وهيك بيطابق الـ pattern اللي مستخدم في getin. "
        "[evidence:  Controllers/AuthenticationController.cs::1268-1271])_")
LEAK_CUT = LEAK[: LEAK.index("1268-1271") + 5]          # the owner's paste: cut mid-tag
_BAD = re.compile(r"evidence|\.cs\b|::|1271|1268|TryIssue|السطر|_\(|\)_")


@pytest.fixture(autouse=True)
def _on(monkeypatch):
    pass


@pytest.mark.parametrize("text", [LEAK, LEAK_CUT])
def test_live_leak_becomes_one_plain_sentence(text):
    out, n = oi.strip(text, ("Auth Server",))
    assert n == 1
    assert out == "ما في داعي لأي تغيير في Auth Server."
    assert not _BAD.search(out)


def test_step_post_parentheses_of_code_names_removed():
    t = (":gear: الخطوة 1 من 2: إخفاء تكلفة الـ AI من شاشات الفانل في Acme Main App\n\n"
         "إزالة لوحة التكلفة (FunnelAiCostComponent / funnel-ai-cost.component) من شاشة تعديل الفانل "
         "(funnel-edit.component) بحيث لا تظهر نداءات Bedrock.")
    out, _ = oi.strip(t, ("Acme Main App",))
    assert "FunnelAiCostComponent" not in out and "component" not in out
    assert "إزالة لوحة التكلفة من شاشة تعديل الفانل بحيث لا تظهر نداءات Bedrock." in out
    assert out.startswith(":gear: الخطوة 1 من 2")


def test_lone_code_name_in_a_plan_sentence_stays_its_parenthesis_goes():
    t = ("بعد إزالة العرض من الواجهة، يتوقف الخادم عن كشف بيانات التكلفة: إزالة حقل التكلفة التقديرية "
         "(estimatedCostUsd) من ردود إعادة التصميم في AIFunnelController، وإيقاف مسار القراءة.")
    out, _ = oi.strip(t)
    assert out == ("بعد إزالة العرض من الواجهة، يتوقف الخادم عن كشف بيانات التكلفة: إزالة حقل التكلفة التقديرية "
                   "من ردود إعادة التصميم في AIFunnelController، وإيقاف مسار القراءة.")


def test_plan_item_with_a_code_name_is_never_dropped():
    t = "  1. :hammer_and_wrench: إصلاح إصدار التوكن في RegisterNewUser بإضافة الدومين والدور — Acme Backend V1"
    assert oi.strip(t, ("Acme Backend V1",)) == (t, 0)


def test_code_talk_clause_cut_at_the_clause_before_it():
    t = "Auth Server already does this, the helper method TryIssueOwnerSessionAsync sets the cookie."
    out, n = oi.strip(t, ("Auth Server",))
    assert n == 1 and out == "Auth Server already does this."


@pytest.mark.parametrize("text", [
    "✅ خلص\n• https://github.com/Acme/sso/pull/60\n:white_check_mark: تمام، بلّشت",
    "هاي خطتي: بترجع بالرد توكن فيه academyDomain وrole عشان يقدر يدخل على أكاديميته.",
    "We use Next.js and Node.js; the branch `main` is ready. Merge sso#60 first.",
    "<https://auth.acme.test/account/createacademy|auth.acme.test/account/createacademy> صار بيرجع توكن.",
    "«ليش get_cost_total ظاهرة؟» — صلّحناها.",
])
def test_clean_owner_text_untouched(text):
    assert oi.strip(text) == (text, 0)


@pytest.mark.parametrize("text", [
    "The fix lives in src/app/foo.component.ts at line 42.",
    "I checked Controllers/AuthenticationController.cs (lines 1268–1271).",
    "[evidence: path/to/file.ext:L10-40]",
])
def test_never_empty(text):
    out, n = oi.strip(text)
    assert n and out and out.strip()
    assert not re.search(r"evidence|\.cs|\.ts|\d{2,}", out)


def test_other_lines_kept_when_one_line_dropped():
    out, _ = oi.strip("✅ الخطوة 2 خلصت\nI checked Controllers/AuthenticationController.cs at line 1271.")
    assert out == "✅ الخطوة 2 خلصت"


@pytest.mark.parametrize("text,word", [
    ("Wir mussten Auth Server nicht ändern: der Cookie wird schon gesetzt, siehe Zeile 1271.", "Zeile"),
    ("Auth Server değişmedi: çerez zaten ayarlanıyor, 1271. satırda.", "satır"),
    ("Auth Server n'a pas changé : le cookie est déjà posé ligne 1271.", "ligne"),
])
def test_line_refs_in_other_languages(text, word):
    out, n = oi.strip(text, ("Auth Server",))
    assert n == 1 and word not in out and "1271" not in out and "Auth Server" in out


def test_command_reply_keeps_code_answers(monkeypatch):
    from v2 import command_reply as cr
    monkeypatch.setattr(cr, "current", lambda: object())
    t = "It is in Controllers/AuthenticationController.cs at line 1271."
    assert oi.sanitize(t) == t


def test_no_change_line_and_pr_detail():
    assert oi.no_change_line("Auth Server") == "ℹ️ We didn't need to change *Auth Server* — it already does this."
    assert oi.strip(oi.no_change_line("Auth Server"), ("Auth Server",))[1] == 0
    d = oi.pr_detail("Auth Server", "Cookie set at line 1271. [evidence: a/B.cs:1268-1271]")
    assert d.startswith("No change was needed in Auth Server:") and "[evidence: a/B.cs:1268-1271]" in d


def test_clip_sentence_never_mid_word():
    long = ("The refresh cookie is already set. " * 40).strip()
    c = oi.clip_sentence(long, 300)
    assert len(c) <= 300 and c.endswith(".")
    one = "word " * 400
    c2 = oi.clip_sentence(one, 100)
    assert c2.endswith("…") and not c2[:-1].endswith(" ") and c2[:-1].split()[-1] == "word"


def test_execution_callback_sends_plain_line_and_puts_reason_on_pr(monkeypatch):
    from v2.orchestration import spec_pipeline as sp
    sent, pr = [], []

    async def wa_send(phone, msg, channel, chat_id):
        sent.append(msg)

    async def to_pr(recipient, channel, chat_id, text, where="no-change"):
        pr.append(text)
        return True

    monkeypatch.setattr(oi, "to_pr", to_pr)
    cb = sp._make_execution_callback(phone="u1", channel="slack", chat_id="D1", project_name="Auth Server",
                                     tenant_id="", wa_send=wa_send)
    asyncio.run(cb({"type": "preflight_status", "data": {
        "msg": oi.no_change_line("Auth Server"),
        "pr_detail": oi.pr_detail("Auth Server", "set at line 1271 [evidence: a/B.cs:1268-1271]")}}))
    assert sent == ["ℹ️ We didn't need to change *Auth Server* — it already does this."]
    assert pr and "1271" in pr[0]


def test_step_failure_lines_no_change_is_one_plain_line():
    from v2.orchestration import failure_copy as fc
    out = fc.step_failure_lines(
        {"title": "x"},
        {"milestones": [{"ok": False, "no_diff": True, "project_name": "Auth Server",
                         "no_diff_reason": "TryIssueOwnerSessionForNewAcademyAsync line 1271 [evidence: a.cs:1]"},
                        {"ok": False, "project_name": "Web", "error": "boom"}]},
        0, 2, ["hdr", "_desc_", ""])
    joined = "\n".join(out)
    assert "ℹ️ We didn't need to change *Auth Server* — it already does this." in joined
    assert "TryIssue" not in joined and "evidence" not in joined


def test_wa_send_raw_sanitizes_every_sender(monkeypatch):
    """Every outbound message (any channel adapter) is sanitized before delivery."""
    import shared
    from channels.registry import enabled_adapters
    asyncio.run(shared._wa_send_raw("u_sanitize", LEAK, "web", ""))
    web = next(a for a in enabled_adapters() if a.name == "web")
    got = [m["text"] for m in web.list(to="u_sanitize")]
    assert got and not re.search(r"evidence|TryIssue|1271", got[-1])
