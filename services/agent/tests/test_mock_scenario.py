"""scripts/dev/mock_openai.py scenario fixtures: valid stage outputs for scripted e2e runs."""
from __future__ import annotations

import importlib.util
import json
import pathlib
import threading
import urllib.request
from http.server import ThreadingHTTPServer

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[3]


@pytest.fixture
def mock(tmp_path):
    spec = importlib.util.spec_from_file_location("mock_openai", ROOT / "scripts/dev/mock_openai.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    m.SCENARIO.update({"name": "t", "rules": [
        {"name": "spec", "match": {"tool": "submit_spec"},
         "tool_args": {"intent": "add health", "confidence": 0.95,
                       "todos": [{"description": "Add GET /health", "edit_project_ids": ["{{project_id}}"]}]}},
        {"name": "verdict", "match": {"json": True, "prompt": "verdict"}, "json": {"verdict": "pass"}},
        {"name": "once", "match": {"system": "classify", "times": 1}, "content": "feature"},
    ]})
    srv = ThreadingHTTPServer(("127.0.0.1", 0), m.H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()


def _post(base, body):
    req = urllib.request.Request(base + "/v1/chat/completions", data=json.dumps(body).encode(), method="POST",
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=10) as r:
        return json.loads(r.read())


def test_tool_fixture_fills_project_ids(mock):
    out = _post(mock, {"model": "m", "messages": [{"role": "user", "content": "projects: proj_0123456789ab"}],
                       "tools": [{"type": "function", "function": {"name": "submit_spec", "parameters": {}}}]})
    call = out["choices"][0]["message"]["tool_calls"][0]
    args = json.loads(call["function"]["arguments"])
    assert call["function"]["name"] == "submit_spec"
    assert args["todos"][0]["edit_project_ids"] == ["proj_0123456789ab"]


def test_json_and_times_rules(mock):
    j = _post(mock, {"model": "m", "response_format": {"type": "json_object"},
                     "messages": [{"role": "user", "content": "give a verdict"}]})
    assert json.loads(j["choices"][0]["message"]["content"]) == {"verdict": "pass"}
    s1 = _post(mock, {"model": "m", "messages": [{"role": "system", "content": "Classify it"},
                                                 {"role": "user", "content": "x"}]})
    s2 = _post(mock, {"model": "m", "messages": [{"role": "system", "content": "Classify it"},
                                                 {"role": "user", "content": "x"}]})
    assert s1["choices"][0]["message"]["content"] == "feature"
    assert "MOCK" in s2["choices"][0]["message"]["content"]          # times=1: the fallback after
    with urllib.request.urlopen(mock + "/scenario", timeout=5) as r:
        fired = json.loads(r.read())["fired"]
    assert [f["name"] for f in fired] == ["verdict", "once"]
