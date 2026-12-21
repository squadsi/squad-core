"""tests/test_clean_links_2026_11_06.py — URLs in chat messages stay clean.

Alex 2026-11-06: PR links in Squad's Slack messages opened ".../pull/94%E2%81%A9" —
card_layout wrapped the URL in FSI…PDI and Slack linked the PDI too; the Slack escaper
put U+2060 around "_" / "~" inside URLs. Synthetic data only (made-up org / repos).
"""
from __future__ import annotations

import re

import pytest

from chat import card_layout as cl
from chat import links

PR = "https://github.com/ExampleOrg/example_app/pull/94"
UNDER = "https://github.com/ExampleOrg/my__repo_name/pull/7?tab=files_changed&x=~a_b~"
TILDE = "https://example.com/~alex/docs/a_b_c.html"
BAD = set(links.MARKS)


@pytest.fixture(autouse=True)
def _flag_on(monkeypatch):
    links.reset_cache()
    yield
    links.reset_cache()


def _assert_clean(out: str, url: str):
    """url appears byte-identical, with no mark inside it or glued to either side."""
    assert url in out, (url, out)
    for m in re.finditer(re.escape(url), out):
        before = out[m.start() - 1] if m.start() else ""
        after = out[m.end()] if m.end() < len(out) else ""
        assert before not in BAD and after not in BAD, (repr(before), repr(after), repr(out))
    for s, e, u in links.spans(out):
        assert not (set(out[s:e]) & BAD), repr(out[s:e])


def _slack_links(out: str) -> list:
    return [(m.group(1).replace("&amp;", "&"), m.group(2))
            for m in re.finditer(r"<(https?://[^|>]+)(?:\|([^>]*))?>", out)]


# ── Arabic lines ────────────────────────────────────────────────────────

@pytest.mark.parametrize("line,url", [
    (f"فتحت PR للخطوة: {PR}", PR),
    (f"الرابط {UNDER} جاهز للمراجعة", UNDER),
    (f"الرابط آخر السطر {TILDE}", TILDE),
    (f"شوف التفاصيل ({PR}) وقلّي", PR),
    (f"{PR} هاد الرابط", PR),
    (f"شوف{PR}هون", PR),
    (f"شوف abc/{PR}", PR),
])
def test_rtl_line_never_wraps_or_glues_a_url(line, url):
    out = cl.rtl_line(line)
    _assert_clean(out, url)
    assert out.startswith(cl.RLM)
    assert out.count(cl.FSI) == out.count(cl.PDI)


def test_text_around_the_url_is_still_isolated():
    out = cl.rtl_line(f"خطوة Login API خلصت: {PR}")
    assert f"{cl.FSI}Login API{cl.PDI}" in out
    _assert_clean(out, PR)


def test_parentheses_stay_outside_the_url():
    out = cl.rtl_line(f"شوف ({PR})")
    assert f"({PR})" in out
    _assert_clean(out, PR)


def test_markdown_link_becomes_label_and_clean_url():
    out = cl.clean(f"[PR #94]({PR})")
    assert out == f"PR #94 ({PR})"
    assert cl.clean(f"[{PR}]({PR})") == PR
    _assert_clean(cl.rtl_line(f"فتحت [PR #94]({PR}) الرابط"), PR)


def test_clean_keeps_underscores_stars_and_backticks_inside_urls():
    url = "https://example.com/a__b__c/**x**/d_e"
    assert url in cl.clean(f"**شوف** {url} __هون__")
    assert cl.clean(f"\x60{UNDER}\x60") == UNDER


def test_short_never_cuts_a_url_in_half():
    s = cl.short(f"Step done see {PR} for details", 30)
    assert "https" not in s and s.endswith("…")


def test_english_text_untouched():
    line = f"Opened the PR: {PR} — please review"
    out = cl.compose(cl.Layout(emoji="✅", title="Done", lang="en", what=[line]))
    _assert_clean(out, PR)
    assert not set(out) & BAD


# ── per channel ────────────────────────────────────────────────────────

def _card(lang="ar"):
    what = ([f"فتحت PR للخطوة: {PR}", f"ملفات: {UNDER}", f"شوف ({TILDE})"] if lang == "ar"
            else [f"PR: {PR}", f"files {UNDER}", f"see ({TILDE})"])
    return cl.compose(cl.Layout(emoji="✅", title="خلصت" if lang == "ar" else "Done",
                                lang=lang, project="Funnels", goal=2, what=what,
                                rec=f"راجع {PR}" if lang == "ar" else f"Review {PR}"))


@pytest.mark.parametrize("lang", ["ar", "en"])
def test_slack_renders_mrkdwn_links(lang):
    out = cl.mrkdwn_text(_card(lang))
    got = _slack_links(out)
    urls = [u for u, _ in got]
    assert PR in urls and UNDER in urls and TILDE in urls
    if lang == "en":   # «PR:» right before -> no second "PR"
        assert (PR, "example_app#94") in got
    assert any(lab == "PR example_app#94" for u, lab in got if u == PR)   # «راجع» / «Review» before
    for m in re.finditer(r"<(https?://[^|>]+)", out):
        assert not set(m.group(1)) & BAD, repr(m.group(1))
        assert out[m.start() - 1] not in BAD


def test_slack_body_blocks_layout_and_plain():
    from addons.slack import render as render_slack
    for text in (_card("ar"), f"PR جاهز {PR}\nfiles {UNDER}"):
        blob = "\n".join(b["text"]["text"] for b in render_slack.body_blocks(text))
        assert PR in [u for u, _ in _slack_links(blob)]
        assert UNDER in [u for u, _ in _slack_links(blob)]
        assert "\u2060" not in blob.split(UNDER.replace("&", "&amp;"))[0][-1:]


def test_slack_escaping_of_text_around_links():
    out = cl.mrkdwn_text(cl.compose(cl.Layout(emoji="✅", title="Done", lang="en",
                                               what=[f"a <b> & c_d {PR}"])))
    assert "&lt;b&gt; &amp; c\u2060_\u2060d" in out
    assert f"<{PR}|PR example_app#94>" in out


@pytest.mark.parametrize("lang", ["ar", "en"])
def test_telegram_html_anchor(lang):
    out = cl.html_text(_card(lang))
    hrefs = re.findall(r'<a href="([^"]+)">', out)
    import html as _h
    assert PR in hrefs and TILDE in hrefs and UNDER in [_h.unescape(h) for h in hrefs]
    assert "<b>" in out


@pytest.mark.parametrize("lang", ["ar", "en"])
def test_whatsapp_and_plain_clean_urls(lang):
    from chat import render_text  # noqa: F401 — the plain renderer imports card_layout
    for out in (cl.numbered_text(_card(lang)), cl.plain(_card(lang))):
        for u in (PR, UNDER, TILDE):
            _assert_clean(out, u)


# ── outbound guards (hand-built f-strings next to an RLM) ──────────────

def test_unglue_guard():
    raw = f"\u200f✅ الخطوة خلصت\u200f{PR}\u200f\n\u2068{UNDER.replace('_', chr(0x2060) + '_' + chr(0x2060))}\u2069"
    out = links.unglue(raw)
    _assert_clean(out, PR)
    _assert_clean(out, UNDER)
    assert links.unglue(out) == out                      # idempotent
    assert links.unglue("no url \u200f here") == "no url \u200f here"
    assert links.unglue(f"plain {PR} text") == f"plain {PR} text"


def test_payload_walks_blocks_and_button_urls():
    body = {"channel": "C1", "text": f"PR\u200f{PR}\u2069",
            "blocks": [{"type": "section", "text": {"type": "mrkdwn", "text": f"<{PR}|x>\u2069 {PR}\u2069"}},
                       {"type": "actions", "elements": [{"type": "button", "url": PR + "\u2069",
                                                         "text": {"type": "plain_text", "text": "View"}}]}]}
    out = links.payload(body)
    _assert_clean(out["text"], PR)
    _assert_clean(out["blocks"][0]["text"]["text"], PR)
    assert out["blocks"][1]["elements"][0]["url"] == PR
    assert out["channel"] == "C1"


def test_slack_bare_links_and_leaves_existing_markup():
    msg = f"✅ Done\n🔗 PR: {PR}\nsee <{TILDE}|docs> and \x60{UNDER}\x60 <@U123>"
    out = links.angle_bare(msg)
    assert f"🔗 PR: <{PR}|example_app#94>" in out
    assert f"<{TILDE}|docs>" in out and f"\x60{UNDER}\x60" in out and "<@U123>" in out
    assert links.angle_bare(out) == out


def test_slack_formatted_links_sections_not_buttons():
    from addons.slack.blocks import format_for_slack
    f = links.angle_formatted(format_for_slack(f"PR ready {PR}\u2069\n\n✅ Approve | ❌ Reject", "s1"))
    assert f"<{PR}|PR example_app#94>" in f["blocks"][0]["text"]["text"]
    btns = [e["text"]["text"] for b in f["blocks"] if b["type"] == "actions" for e in b["elements"]]
    assert btns and not any("<" in x for x in btns)
    plain = links.angle_formatted(format_for_slack(f"🔗 PR: {PR}", ""))
    assert plain == {"text": f"🔗 PR: <{PR}|example_app#94>"}


def test_arch_card_bidi_never_marks_inside_a_url():
    from initiatives import arch_card
    url = "https://github.com/ExampleOrg/app#readme"
    out = arch_card.bidi(f"منستعمل C# هون {url}", "ar")
    assert "C#\u200e" in out
    _assert_clean(out, url)


def test_inventory_join_guard():
    from initiatives import inventory_focus as inv
    out = inv._join(["api", PR], True)
    _assert_clean(out, PR)


def test_labels():
    assert links.label(PR) == "PR example_app#94"
    assert links.label(PR, "🔗 PR: ") == "example_app#94"
    assert links.label("https://github.com/o/r/issues/3") == "r#3"
    assert links.label(TILDE) == ""
    assert links.angle_url("github.com/o/r/pull/5") == "<https://github.com/o/r/pull/5|PR r#5>"


def test_bare_github_and_trailing_punctuation():
    sp = links.spans("شوف github.com/o/r/pull/5، و https://x.example/a.")
    assert [u for _, _, u in sp] == ["github.com/o/r/pull/5", "https://x.example/a"]
