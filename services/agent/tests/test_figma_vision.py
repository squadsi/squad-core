"""CI tests for the Figma → code VISION feature (2026-06-22).

Covers the two new pieces that turn a Slack Figma link into a faithful,
vision-grounded plan:

  1. integrations/figma.py
       - parse_figma_url / extract_figma_urls / is_figma_url
       - fetch_render_image / fetch_render_for_url  (the rendered PNG the
         vision stage reads — Figma links are images; the text models
         glm-5.2 / deepseek are blind, verified 2026-06-22).

  2. integrations/design_analysis.py
       - analyze_design  (the `design_analysis` vision stage; reuses
         quick_llm so routing/temperature/cost are the stage_model_config's
         job — kimi-k2.7-code by default).
       - format_analysis_context / _structured_block.

Network (httpx) and the LLM call (quick_llm) are mocked — these are pure
unit tests, no Figma token, no DB, no provider call.
"""
from __future__ import annotations

import asyncio
import sys
import types
from contextlib import contextmanager
from unittest import mock

# The real Figma URL the founder pasted (node-id uses dash; the API needs colon).
REAL_URL = (
    "https://www.figma.com/design/fsD5WETOJXDqtueLTtmeAI/Admin-Dashboard-UI--Example"
    "?node-id=40006001-26203&t=OILEVDLYhSAZmMgX-1"
)


def _run(coro):
    return asyncio.run(coro)


# ─────────────────────────────────────────────────────────────────────
# httpx stub — a fake AsyncClient whose .get returns a canned response.
# ─────────────────────────────────────────────────────────────────────
class _FakeResp:
    def __init__(self, status_code: int, payload: dict):
        self.status_code = status_code
        self._payload = payload

    def json(self):
        return self._payload


def _fake_httpx_client(resp: _FakeResp, captured: dict | None = None):
    class _Client:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def get(self, url, headers=None, params=None):
            if captured is not None:
                captured["url"] = url
                captured["headers"] = headers or {}
                captured["params"] = params or {}
            return resp

    return _Client


# ═══════════════════════ URL parsing (pure) ═══════════════════════════
def test_parse_figma_url_design_with_node():
    from integrations.figma import parse_figma_url
    parsed = parse_figma_url(REAL_URL)
    assert parsed["file_key"] == "fsD5WETOJXDqtueLTtmeAI"
    # dash form in the URL must become the colon form the REST API expects
    assert parsed["node_id"] == "40006001:26203"


def test_parse_figma_url_non_figma_returns_empty():
    from integrations.figma import parse_figma_url
    assert parse_figma_url("https://example.com/x") == {}


def test_is_and_extract_figma_urls():
    from integrations.figma import extract_figma_urls, is_figma_url
    text = f"please build this {REAL_URL} thanks"
    assert is_figma_url(text) is True
    urls = extract_figma_urls(text)
    assert len(urls) == 1 and "fsD5WETOJXDqtueLTtmeAI" in urls[0]
    assert is_figma_url("no link here") is False


# ═══════════════════════ fetch_render_image ═══════════════════════════
def test_fetch_render_image_no_key_errors():
    from integrations import figma
    with mock.patch.object(figma, "_get_api_key", return_value=""):
        out = _run(figma.fetch_render_image("FILEKEY", "1:2"))
    assert "error" in out and "key" in out["error"].lower()


def test_fetch_render_image_success_node_specific():
    from integrations import figma
    captured: dict = {}
    resp = _FakeResp(200, {"images": {"40006001:26203": "https://figma-cdn/img.png"}})
    with mock.patch.object(figma, "_get_api_key", return_value="tok"), \
         mock.patch.object(figma.httpx, "AsyncClient", _fake_httpx_client(resp, captured)):
        out = _run(figma.fetch_render_image("FILEKEY", "40006001:26203"))
    assert out == {"image_url": "https://figma-cdn/img.png"}
    # correct endpoint + auth + render params
    assert captured["url"].endswith("/images/FILEKEY")
    assert captured["headers"].get("X-Figma-Token") == "tok"
    assert captured["params"].get("format") == "png"
    assert captured["params"].get("ids") == "40006001:26203"


def test_fetch_render_image_falls_back_to_first_image_when_no_node():
    from integrations import figma
    resp = _FakeResp(200, {"images": {"0:1": "https://figma-cdn/first.png"}})
    with mock.patch.object(figma, "_get_api_key", return_value="tok"), \
         mock.patch.object(figma.httpx, "AsyncClient", _fake_httpx_client(resp)):
        out = _run(figma.fetch_render_image("FILEKEY", ""))
    assert out == {"image_url": "https://figma-cdn/first.png"}


def test_fetch_render_image_handles_figma_err_field():
    from integrations import figma
    resp = _FakeResp(200, {"err": "node not found", "images": {}})
    with mock.patch.object(figma, "_get_api_key", return_value="tok"), \
         mock.patch.object(figma.httpx, "AsyncClient", _fake_httpx_client(resp)):
        out = _run(figma.fetch_render_image("FILEKEY", "9:9"))
    assert "error" in out and "node not found" in out["error"]


def test_fetch_render_image_http_error():
    from integrations import figma
    resp = _FakeResp(403, {})
    with mock.patch.object(figma, "_get_api_key", return_value="tok"), \
         mock.patch.object(figma.httpx, "AsyncClient", _fake_httpx_client(resp)):
        out = _run(figma.fetch_render_image("FILEKEY", "1:2"))
    assert "error" in out


def test_fetch_render_for_url_invalid_url():
    from integrations import figma
    with mock.patch.object(figma, "_get_api_key", return_value="tok"):
        out = _run(figma.fetch_render_for_url("https://not-figma.com/x"))
    assert "error" in out and "Invalid Figma URL" in out["error"]


# ═══════════════════════ design_analysis (vision) ═════════════════════
@contextmanager
def _fake_quick_llm(return_value: str, captured: dict | None = None):
    """Inject a fake `claude_runner` module so analyze_design's lazy
    `from claude_runner import quick_llm` resolves to our stub — no heavy
    import, no real LLM call."""
    fake = types.ModuleType("claude_runner")

    def _qll(messages, task_type="metadata", max_tokens=500, temperature=0):
        if captured is not None:
            captured["messages"] = messages
            captured["task_type"] = task_type
            captured["max_tokens"] = max_tokens
        return return_value

    fake.quick_llm = _qll
    saved = sys.modules.get("claude_runner")
    sys.modules["claude_runner"] = fake
    try:
        yield captured
    finally:
        if saved is not None:
            sys.modules["claude_runner"] = saved
        else:
            sys.modules.pop("claude_runner", None)


def test_analyze_design_no_image_errors():
    from integrations.design_analysis import analyze_design
    out = _run(analyze_design("", None))
    assert "error" in out


def test_analyze_design_builds_vision_message_and_routes_to_stage():
    from integrations.design_analysis import analyze_design
    captured: dict = {}
    with _fake_quick_llm('{"screen_purpose":"dashboard"}', captured):
        out = _run(analyze_design("https://figma-cdn/img.png", None))
    assert out.get("analysis") == '{"screen_purpose":"dashboard"}'
    # routed to the dedicated vision stage
    assert captured["task_type"] == "design_analysis"
    # the message carries BOTH the instruction text and the image_url block
    content = captured["messages"][0]["content"]
    kinds = {c["type"] for c in content}
    assert kinds == {"text", "image_url"}
    img = next(c for c in content if c["type"] == "image_url")
    assert img["image_url"]["url"] == "https://figma-cdn/img.png"


def test_analyze_design_empty_model_output_is_error():
    from integrations.design_analysis import analyze_design
    with _fake_quick_llm("   "):  # blank → stage unconfigured / blind model
        out = _run(analyze_design("https://figma-cdn/img.png", None))
    assert "error" in out


def test_format_analysis_context_success_and_error():
    from integrations.design_analysis import format_analysis_context
    ok = format_analysis_context({"analysis": "COMPONENTS: sidebar, table"})
    assert "COMPONENTS: sidebar, table" in ok and "Design Analysis" in ok
    bad = format_analysis_context({"error": "stage unconfigured"})
    assert "unavailable" in bad and "stage unconfigured" in bad


def test_structured_block_skips_errored_design():
    from integrations.design_analysis import _structured_block
    assert _structured_block({"error": "no token"}) == ""
    assert _structured_block(None) == ""
