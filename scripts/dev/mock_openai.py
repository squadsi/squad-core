#!/usr/bin/env python3
"""A tiny OpenAI-compatible mock server for dry runs (no paid model calls).

    python scripts/dev/mock_openai.py --port 18080
    # provider: kind=openai_compatible, api_base=http://<host>:18080/v1, no key

Endpoints: GET /v1/models, POST /v1/chat/completions (non-streaming and
streaming), POST /v1/embeddings (1024-dim deterministic vectors).
Every chat reply is a short fixed text (or {"ok": true} when JSON mode is
requested). When the request offers tools, the mock CALLS one (the forced
tool_choice, else the first) with arguments generated from its JSON schema
(required fields, minimal values) so tool-driven stages can run end to end. Requests are appended to --log (JSON lines) so tests can assert
what the engine sent.

Scenarios (scripted end-to-end runs, CI): --scenario <file.json> loads
fixtures that return VALID stage outputs (spec, plan, edits ...) instead of
schema-minimal values. Each rule matches a request and answers it:

    {"name": "health-endpoint",
     "rules": [
       {"match": {"tool": "submit_spec"},            "tool_args": {...}},
       {"match": {"system": "classify the intent"},  "content": "feature"},
       {"match": {"json": true, "prompt": "verdict"}, "json": {"ok": true}}
     ]}

match keys (all must hold): tool (a tool the request offers; the mock calls
it), system / prompt (case-insensitive substring of the system prompt / of
all messages), user_head (case-insensitive substring of the first 400 chars of
the first user message — e.g. "Milestone 2 of 2", to tell executor runs of
different todos apart), json (JSON mode requested), times (answer at most N times).
Answers: tool_args (call the matched tool), content (text), json (object).
Templates in answers: {{project_id}} / {{project_ids}} (ids seen in the
prompt), {{prompt_tail}} (last 200 chars of the last user message).
Unmatched requests fall back to the schema-driven behaviour above.
GET /scenario returns which rules fired (for test assertions).
POST /scenario {"name": "<file stem>"} loads scripts/dev/scenarios/<name>.json
(the directory of --scenario) and resets the fired list — the benchmark harness
(scripts/bench/) switches fixtures per task; {"name": ""} clears the scenario.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

LOG = None
REPLY = "MOCK: acknowledged. This is a dry-run reply from the local mock model."


def _vec(text: str, dim: int = 1024) -> list[float]:
    h = hashlib.sha256(text.encode()).digest()
    return [((h[i % len(h)] / 255.0) - 0.5) for i in range(dim)]


IDS: list = []   # ids seen in the prompt (proj_...), reused for *project_id* fields
SCENARIO: dict = {}
DUMP_DIR = ""
FIRED: list = []   # [{"rule": i, "t": ...}] in order


def _messages_text(req: dict) -> tuple[str, str]:
    msgs = req.get("messages") or []

    def _txt(c):
        if isinstance(c, list):
            return " ".join(str(p.get("text") or "") for p in c if isinstance(p, dict))
        return str(c or "")
    system = " ".join(_txt(m.get("content")) for m in msgs if m.get("role") == "system")
    return system, " ".join(_txt(m.get("content")) for m in msgs)


def _fill(obj, ids: list, tail: str):
    if isinstance(obj, str):
        if obj == "{{project_ids}}":
            return list(ids)
        return obj.replace("{{project_id}}", ids[0] if ids else "proj_unknown").replace("{{prompt_tail}}", tail)
    if isinstance(obj, list):
        out = []
        for x in obj:
            v = _fill(x, ids, tail)
            out.extend(v) if (x == "{{project_ids}}" and isinstance(v, list)) else out.append(v)
        return out
    if isinstance(obj, dict):
        return {(_fill(k, ids, tail) if isinstance(k, str) else k): _fill(v, ids, tail) for k, v in obj.items()}
    return obj


def _scenario_answer(req: dict):
    """(kind, payload, tool_name) of the first matching rule, or None."""
    import re
    rules = SCENARIO.get("rules") or []
    if not rules:
        return None
    system, every = _messages_text(req)
    users = " ".join(str(m.get("content") or "") for m in (req.get("messages") or []) if m.get("role") == "user")
    # ids the REQUEST talks about (user turns) first; ids in the system prompt are often examples
    ids = list(dict.fromkeys(re.findall(r"proj_[0-9a-f]{12}", users) + re.findall(r"proj_[0-9a-f]{12}", every)))
    first_user = next((m for m in (req.get("messages") or []) if m.get("role") == "user"), {})
    fc = first_user.get("content")
    head = (fc if isinstance(fc, str) else json.dumps(fc or ""))[:400].lower()
    last_user = next((m for m in reversed(req.get("messages") or []) if m.get("role") == "user"), {})
    tail = str(last_user.get("content") or "")[-200:]
    offered = [(t.get("function") or {}).get("name") for t in (req.get("tools") or [])]
    json_mode = (req.get("response_format") or {}).get("type") in ("json_object", "json_schema")
    for i, r in enumerate(rules):
        m = r.get("match") or {}
        if m.get("tool") and m["tool"] not in offered:
            continue
        if m.get("system") and m["system"].lower() not in system.lower():
            continue
        if m.get("prompt") and m["prompt"].lower() not in every.lower():
            continue
        if m.get("user_head") and m["user_head"].lower() not in head:
            continue
        if "json" in m and bool(m["json"]) != json_mode:
            continue
        if m.get("times") and sum(1 for f in FIRED if f["rule"] == i) >= int(m["times"]):
            continue
        FIRED.append({"rule": i, "name": r.get("name") or m.get("tool") or "", "t": time.time()})
        if "tool_args" in r:
            return "tool", _fill(r["tool_args"], ids, tail), m.get("tool") or (offered[0] if offered else "")
        if "json" in r:
            return "text", json.dumps(_fill(r["json"], ids, tail)), None
        return "text", str(_fill(r.get("content") or "", ids, tail)), None
    return None


def _fake(schema: dict, name: str = "", depth: int = 0):
    """Minimal value that satisfies a JSON schema (required fields only)."""
    schema = schema or {}
    if IDS and "project_id" in (name or ""):
        if schema.get("type") == "array":
            return [IDS[0]]
        if schema.get("type") in (None, "string"):
            return IDS[0]
    if "enum" in schema and schema["enum"]:
        pref = [v for v in schema["enum"] if v in ("edit", "modify", "code", "feature", "bug_fix", "approve", "yes")]
        return (pref or schema["enum"])[0]
    for key in ("anyOf", "oneOf"):
        if schema.get(key):
            return _fake(schema[key][0], name, depth)
    t = schema.get("type")
    if isinstance(t, list):
        t = next((x for x in t if x != "null"), "string")
    if t == "object" or "properties" in schema:
        props = schema.get("properties") or {}
        req = list(dict.fromkeys((schema.get("required") or list(props)[:3])
                                 + [k for k in props if "project_id" in k]))
        return {k: _fake(props.get(k) or {}, k, depth + 1) for k in req if depth < 6}
    if t == "array":
        n = max(1, int(schema.get("minItems") or 1))
        return [_fake(schema.get("items") or {"type": "string"}, name, depth + 1) for _ in range(n)]
    if t == "integer":
        return int(schema.get("minimum") or 1)
    if t == "number":
        return float(schema.get("minimum") or 1)
    if t == "boolean":
        return True
    return f"mock {name or 'value'}"


def _tool_call(req: dict):
    tools = req.get("tools") or []
    if not tools:
        return None
    choice = req.get("tool_choice")
    fn = None
    if isinstance(choice, dict):
        want = (choice.get("function") or {}).get("name")
        fn = next((t.get("function") for t in tools if (t.get("function") or {}).get("name") == want), None)
    if fn is None and choice != "none":
        fn = tools[0].get("function")
    if not fn:
        return None
    import re
    text = json.dumps(req.get("messages") or [])
    IDS[:] = list(dict.fromkeys(re.findall(r"proj_[0-9a-f]{12}", text)))
    args = _fake(fn.get("parameters") or {"type": "object"})
    return {"id": "call_mock_1", "type": "function",
            "function": {"name": fn.get("name"), "arguments": json.dumps(args)}}


class H(BaseHTTPRequestHandler):
    def log_message(self, *a):  # quiet
        pass

    def _send(self, code: int, obj) -> None:
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _stream_tool(self, req: dict, name: str, args, usage: dict) -> None:
        """A tool call as OpenAI streaming chunks (name first, then the arguments)."""
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        base = {"id": "mock-1", "object": "chat.completion.chunk", "created": int(time.time()), "model": req.get("model")}
        first = {**base, "choices": [{"index": 0, "delta": {"role": "assistant", "content": None, "tool_calls": [
            {"index": 0, "id": "call_mock_1", "type": "function", "function": {"name": name, "arguments": ""}}]},
            "finish_reason": None}]}
        body = {**base, "choices": [{"index": 0, "delta": {"tool_calls": [
            {"index": 0, "function": {"arguments": json.dumps(args)}}]}, "finish_reason": None}]}
        end = {**base, "choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}], "usage": usage}
        for chunk in (first, body, end):
            self.wfile.write(b"data: " + json.dumps(chunk).encode() + b"\n\n")
        self.wfile.write(b"data: [DONE]\n\n")

    def do_GET(self):
        if self.path.rstrip("/").endswith("/models"):
            return self._send(200, {"object": "list", "data": [{"id": "mock-model", "object": "model"}]})
        if self.path.rstrip("/") == "/scenario":
            return self._send(200, {"name": SCENARIO.get("name") or "", "fired": FIRED})
        if self.path in ("/", "/health"):
            return self._send(200, {"ok": True})
        return self._send(404, {"error": "not found"})

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        req = json.loads(self.rfile.read(n) or b"{}")
        if self.path.rstrip("/") == "/scenario":
            return self._send(*_switch_scenario(str(req.get("name") or "")))
        if LOG:
            with open(LOG, "a") as fh:
                system, _all = _messages_text(req)
                fh.write(json.dumps({"t": time.time(), "path": self.path, "model": req.get("model"),
                                     "n_messages": len(req.get("messages") or []),
                                     "tools": [(t.get("function") or {}).get("name") for t in (req.get("tools") or [])],
                                     "json": bool(req.get("response_format")),
                                     "system_head": system[:160]}) + "\n")
        if self.path.endswith("/embeddings"):
            inp = req.get("input")
            items = inp if isinstance(inp, list) else [inp]
            return self._send(200, {"object": "list", "model": req.get("model"),
                                    "data": [{"object": "embedding", "index": i, "embedding": _vec(str(x))}
                                             for i, x in enumerate(items)],
                                    "usage": {"prompt_tokens": 1, "total_tokens": 1}})
        if self.path.endswith("/chat/completions"):
            text = REPLY
            if DUMP_DIR:   # --dump-dir: last request per offered tool set (debugging fixtures)
                tag = "-".join(sorted((t.get("function") or {}).get("name") or "" for t in (req.get("tools") or [])))[:80]
                if not tag:
                    import re as _re
                    tag = "text-" + _re.sub(r"[^a-z0-9]+", "_", _messages_text(req)[0][:48].lower()).strip("_")
                with open(f"{DUMP_DIR}/req-{tag or 'text'}.json", "w") as fh:
                    json.dump(req, fh)
            sc = _scenario_answer(req)
            usage = {"prompt_tokens": 10, "completion_tokens": 12, "total_tokens": 22}
            if sc is not None and sc[0] == "tool" and req.get("stream"):
                return self._stream_tool(req, sc[2], sc[1], usage)
            if sc is not None and sc[0] == "tool" and not req.get("stream"):
                call = {"id": "call_mock_1", "type": "function",
                        "function": {"name": sc[2], "arguments": json.dumps(sc[1])}}
                return self._send(200, {"id": "mock-1", "object": "chat.completion", "created": int(time.time()),
                                        "model": req.get("model"),
                                        "choices": [{"index": 0, "message": {"role": "assistant", "content": None,
                                                                             "tool_calls": [call]},
                                                     "finish_reason": "tool_calls"}],
                                        "usage": usage})
            if sc is not None and sc[0] == "text":
                return self._send(200, {"id": "mock-1", "object": "chat.completion", "created": int(time.time()),
                                        "model": req.get("model"),
                                        "choices": [{"index": 0, "message": {"role": "assistant", "content": sc[1]},
                                                     "finish_reason": "stop"}],
                                        "usage": usage})
            rf = (req.get("response_format") or {}).get("type")
            if rf in ("json_object", "json_schema"):
                text = json.dumps({"ok": True, "note": "mock"})
            usage = {"prompt_tokens": 10, "completion_tokens": 12, "total_tokens": 22}
            call = _tool_call(req)
            if call is not None and not req.get("stream"):
                return self._send(200, {"id": "mock-1", "object": "chat.completion", "created": int(time.time()),
                                        "model": req.get("model"),
                                        "choices": [{"index": 0, "message": {"role": "assistant", "content": None,
                                                                             "tool_calls": [call]},
                                                     "finish_reason": "tool_calls"}],
                                        "usage": usage})
            if req.get("stream"):
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                chunk = {"id": "mock-1", "object": "chat.completion.chunk", "created": int(time.time()),
                         "model": req.get("model"), "choices": [{"index": 0, "delta": {"role": "assistant", "content": text},
                                                                  "finish_reason": None}]}
                self.wfile.write(b"data: " + json.dumps(chunk).encode() + b"\n\n")
                end = dict(chunk, choices=[{"index": 0, "delta": {}, "finish_reason": "stop"}], usage=usage)
                self.wfile.write(b"data: " + json.dumps(end).encode() + b"\n\ndata: [DONE]\n\n")
                return
            return self._send(200, {"id": "mock-1", "object": "chat.completion", "created": int(time.time()),
                                    "model": req.get("model"),
                                    "choices": [{"index": 0, "message": {"role": "assistant", "content": text},
                                                 "finish_reason": "stop"}],
                                    "usage": usage})
        return self._send(404, {"error": "not found"})


SCENARIO_DIR = ""


def _switch_scenario(name: str) -> tuple:
    """Load <SCENARIO_DIR>/<name>.json (a bare file stem only) and reset FIRED; '' clears."""
    import re
    if name and (not SCENARIO_DIR or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", name)):
        return 400, {"error": "bad scenario name"}
    data = {}
    if name:
        try:
            with open(f"{SCENARIO_DIR}/{name}.json") as fh:
                data = json.load(fh)
        except (OSError, ValueError) as e:
            return 404, {"error": f"scenario {name!r}: {type(e).__name__}"}
    SCENARIO.clear()
    SCENARIO.update(data)
    FIRED.clear()
    return 200, {"name": SCENARIO.get("name") or "", "rules": len(SCENARIO.get("rules") or [])}


def main() -> None:
    global LOG, SCENARIO_DIR
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", default="0.0.0.0")
    ap.add_argument("--port", type=int, default=18080)
    ap.add_argument("--log", default="")
    ap.add_argument("--scenario", default="", help="JSON fixture file (see module doc)")
    ap.add_argument("--dump-dir", default="", help="write the last request per tool set here (debugging)")
    a = ap.parse_args()
    LOG = a.log or None
    global DUMP_DIR
    DUMP_DIR = a.dump_dir
    if a.scenario:
        import os
        SCENARIO_DIR = os.path.dirname(os.path.abspath(a.scenario))
        with open(a.scenario) as fh:
            SCENARIO.update(json.load(fh))
    ThreadingHTTPServer((a.host, a.port), H).serve_forever()


if __name__ == "__main__":
    main()
