"""resolve_message_lang: a neutral-token message (bare ✅/1/👍, no alphabetic
word) must KEEP the prior [lang:xx] language instead of letting detect_language's
"en" strip the tag — which flipped the rest of an Arabic task's replies to
English mid-run (customer report 2026-10-19). A real English SENTENCE still
switches to English (no regression of the 2026-05-16 stickiness fix).
"""
import v2.language_layer as ll


def test_neutral_token_keeps_prior_arabic(monkeypatch):
    # bare approval tokens, prior session tagged Arabic
    assert ll.resolve_message_lang("✅", "en", "[lang:ar]discovery notes") == "ar"
    assert ll.resolve_message_lang("1", "en", "[lang:ar]x") == "ar"
    assert ll.resolve_message_lang("👍 🎉", "en", "[lang:ar]") == "ar"


def test_real_english_sentence_switches_to_english(monkeypatch):
    assert ll.resolve_message_lang("ok sounds good", "en", "[lang:ar]x") == "en"
    assert ll.resolve_message_lang("yes do it", "en", "[lang:ar]x") == "en"


def test_detected_non_english_is_untouched(monkeypatch):
    assert ll.resolve_message_lang("تمام نفّذها", "ar", "") == "ar"
    assert ll.resolve_message_lang("تمام", "ar", "[lang:ar]x") == "ar"


def test_no_prior_tag_defaults_english(monkeypatch):
    assert ll.resolve_message_lang("✅", "en", "") == "en"
    assert ll.resolve_message_lang("1", "en", "no tag here") == "en"


def test_malformed_inputs_never_raise(monkeypatch):
    assert ll.resolve_message_lang("", "en", None) == "en"
    assert ll.resolve_message_lang(None, "en", "[lang:ar]x") == "ar"  # None text = no alpha
