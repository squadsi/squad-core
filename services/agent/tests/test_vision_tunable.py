"""Vision primary is ops-tunable (2026-07-19). Vision was hardcoded
Gemini→Sonnet, outside the ops-tunable stage ladder. The `vision_model` flag now
picks the primary; the other is always the fallback. Default = gemini (cheapest
+ fast for describe-screenshot); sonnet promotable per tenant when quality
matters. Never raises.
"""
import sys

import flags  # ensures sys.modules["flags"] exists
from v2.reasoning import vision as v


def test_primary_defaults_to_gemini(monkeypatch):
    monkeypatch.setattr(sys.modules["flags"], "get", lambda k, **kw: kw.get("default"))
    assert v._vision_primary() == "gemini"


def test_primary_sonnet_when_flag_set(monkeypatch):
    monkeypatch.setattr(sys.modules["flags"], "get", lambda k, **kw: "sonnet")
    assert v._vision_primary() == "sonnet"


def test_primary_unknown_value_falls_back_to_gemini(monkeypatch):
    monkeypatch.setattr(sys.modules["flags"], "get", lambda k, **kw: "grok")   # not wired → gemini
    assert v._vision_primary() == "gemini"


def test_primary_never_raises(monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("flags down")
    monkeypatch.setattr(sys.modules["flags"], "get", boom)
    assert v._vision_primary() == "gemini"


def test_order_gemini_first_by_default(monkeypatch):
    calls = []
    monkeypatch.setattr(v, "_vision_primary", lambda: "gemini")
    monkeypatch.setattr(v, "_analyze_gemini", lambda *a: calls.append("gemini") or "desc")
    monkeypatch.setattr(v, "_analyze_sonnet", lambda *a: calls.append("sonnet") or "desc")
    out = v.analyze_image("abc", "image/png", "text")
    assert out == "desc"
    assert calls == ["gemini"]              # gemini first, returned → sonnet not called


def test_order_sonnet_first_when_flag(monkeypatch):
    calls = []
    monkeypatch.setattr(v, "_vision_primary", lambda: "sonnet")
    monkeypatch.setattr(v, "_analyze_gemini", lambda *a: calls.append("gemini") or "desc")
    monkeypatch.setattr(v, "_analyze_sonnet", lambda *a: calls.append("sonnet") or "desc")
    v.analyze_image("abc", "image/png", "text")
    assert calls == ["sonnet"]              # sonnet primary


def test_falls_through_to_secondary_when_primary_returns_none(monkeypatch):
    calls = []
    monkeypatch.setattr(v, "_vision_primary", lambda: "gemini")
    monkeypatch.setattr(v, "_analyze_gemini", lambda *a: calls.append("gemini") or None)
    monkeypatch.setattr(v, "_analyze_sonnet", lambda *a: calls.append("sonnet") or "s-desc")
    out = v.analyze_image("abc", "image/png", "text")
    assert out == "s-desc"
    assert calls == ["gemini", "sonnet"]    # primary None → fallback ran


def test_both_none_returns_placeholder(monkeypatch):
    monkeypatch.setattr(v, "_vision_primary", lambda: "gemini")
    monkeypatch.setattr(v, "_analyze_gemini", lambda *a: None)
    monkeypatch.setattr(v, "_analyze_sonnet", lambda *a: None)
    assert v.analyze_image("abc") == "[Image received but could not be analyzed]"


def test_empty_image_short_circuits():
    assert v.analyze_image("") == ""
