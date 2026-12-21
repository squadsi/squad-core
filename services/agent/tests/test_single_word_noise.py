"""A bare one-word message that isn't a reply to an open prompt must NOT
open a spec session (founder standing rule, 2026-08-17: user typed "waiting"
and Squad opened a full session). The fresh-message path drops it with a
cheap nudge instead of running spec_generator on noise.
"""
from v2.orchestration.spec_orchestrator import _is_single_word_noise


def test_bare_words_are_noise():
    for w in ("waiting", "hi", "hello", "ok", "okay", "thanks",
              "hey", "yo", "sup", "مرحبا", "شكرا", "تمام",
              "waiting?", "ok!", "Hello."):
        assert _is_single_word_noise(w), f"{w!r} should be single-word noise"


def test_multi_word_is_not_noise():
    for t in ("fix login", "add dark mode", "the assignment window has no search",
              "login bug", "الويب سايت كمان"):
        assert not _is_single_word_noise(t), f"{t!r} is a real (multi-word) task"


def test_links_emails_paths_are_real_tasks_even_as_one_token():
    for t in ("https://v1.example-academy.test/x", "www.site.com",
              "user@example.com", "src/app/page.tsx", "GET /api/courses",
              "example-academy.test"):
        assert not _is_single_word_noise(t), f"{t!r} must reach the normal path"


def test_long_single_token_is_not_noise():
    # ids / error codes / stack frames — one token but not a bare word
    assert not _is_single_word_noise("chunk-K5VOXQPKjs2averylongidentifier")
    assert not _is_single_word_noise("NullReferenceException")  # 22 chars, alpha → borderline
    assert not _is_single_word_noise("supercalifragilisticword")  # >24 chars


def test_tokens_with_digits_or_symbols_reach_normal_path():
    for t in ("bug#42", "v1API", "add-logo", "500error", "todo_2"):
        assert not _is_single_word_noise(t)


def test_empty_is_not_noise():
    assert not _is_single_word_noise("")
    assert not _is_single_word_noise("   ")
