"""CI guard — no message content in logs (owner decision 2026-10-27).

Container stdout/stderr ships to CloudWatch. A log line may carry ids,
timestamps, lengths, sha8 hashes, language guesses and intent labels — never
what a customer (or a model on their behalf) wrote. This test fails when:

  1. a log call (structlog or stdlib: .info/.warning/.error/...) passes a
     content keyword (text, text_preview, body, prompt, answer, *_preview ...);
  2. a log call or print() interpolates a content-named value (text, body,
     prompt, final_text, ...) in an f-string / %-arg, unless it is wrapped in
     len() / bool() / text_tag() / text_meta() / sha8();
  3. the Node channel services (whatsapp/slack) console.log a message text.

Fix a failure by logging metadata (observability.log_privacy.text_meta /
text_tag). If the value is genuinely NOT content (e.g. an HTTP error body from
GitHub), add it to the allow-list below WITH the reason.

Also covers the runtime safety net (observability.log_privacy.
redact_content_processor) end-to-end through configure_logging().
"""
from __future__ import annotations

import ast
import io
import json
import logging
import re
import sys
from pathlib import Path

import pytest

AGENT = Path(__file__).resolve().parents[1]
REPO = AGENT.parents[1]
sys.path.insert(0, str(AGENT))

from observability.log_privacy import (  # noqa: E402
    is_content_key,
    lang_guess,
    redact_content_processor,
    sha8,
    text_meta,
    text_tag,
)

LOG_METHODS = {"debug", "info", "warning", "warn", "error", "exception", "critical", "fatal", "msg", "log"}
SAFE_WRAPPERS = {"len", "bool", "text_tag", "text_meta", "sha8", "_hash6", "type", "isinstance", "_arg_keys"}
# Names that hold content when interpolated. Error/stderr-ish names are not content.
CONTENT_NAME = re.compile(
    r"^_?(text|texts|message_text|msg_text|body|raw_body|content|content_text|prompt|user_prompt|"
    r"system_prompt|answer|reply|query|question|utterance|transcript|caption|final_text|last_final_text|"
    r"user_message|user_text|raw_text|snippet|preview|feedback|revision_feedback|spec_request|"
    r"original_text|clarified_text|full_text|fullText|image_description|screenshot_summary|"
    r"task_summary|_preview|_hit_preview)$"
)
# HTTP response objects: \`<resp>.text\` is a vendor API error body, not customer content.
HTTP_RESP_NAMES = {"r", "resp", "res", "response", "push_r", "img_resp"}
SKIP_DIRS = {"tests", "node_modules", ".venv", "__pycache__", "alembic", "eval", "scripts"}

# (relative path, keyword) — keyword args that look like content but are not.
ALLOW_KW: dict[tuple[str, str], str] = {}
# (relative path, unparsed expression) — interpolations that look like content but are not.
ALLOW_EXPR: dict[tuple[str, str], str] = {
    ("claude_runner.py", "_hit_preview"): "already-masked secret findings from find_secrets_in_diff",
    ("commands/adapters/slack_common.py", "body"): "Slack API response dict; logs body['error'] code only",
}


def _py_files():
    for p in AGENT.rglob("*.py"):
        rel = p.relative_to(AGENT)
        if set(rel.parts[:-1]) & SKIP_DIRS or p.name.startswith("test_"):
            continue
        yield p, rel.as_posix()


def _call_name(n: ast.Call) -> str:
    f = n.func
    return f.attr if isinstance(f, ast.Attribute) else (f.id if isinstance(f, ast.Name) else "")


def _content_refs(expr: ast.AST) -> list[str]:
    hits: list[str] = []

    def walk(n: ast.AST) -> None:
        if isinstance(n, ast.Call) and _call_name(n) in SAFE_WRAPPERS:
            return
        if isinstance(n, ast.Name) and CONTENT_NAME.match(n.id):
            hits.append(n.id)
        elif isinstance(n, ast.Attribute):
            if n.attr == "text" and isinstance(n.value, ast.Name) and n.value.id in HTTP_RESP_NAMES:
                return
            if CONTENT_NAME.match(n.attr):
                hits.append(ast.unparse(n))
        elif isinstance(n, ast.Subscript) and isinstance(n.slice, ast.Constant) \
                and isinstance(n.slice.value, str) and CONTENT_NAME.match(n.slice.value):
            hits.append(ast.unparse(n))
            return
        for c in ast.iter_child_nodes(n):
            walk(c)

    walk(expr)
    return hits


def _scan() -> tuple[list[str], list[str]]:
    kw_viol: list[str] = []
    fs_viol: list[str] = []
    for path, rel in _py_files():
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"))
        except SyntaxError:
            continue
        _scan_tree(tree, rel, kw_viol, fs_viol)
    return kw_viol, sorted(set(fs_viol))


def _scan_tree(tree: ast.AST, rel: str, kw_viol: list, fs_viol: list) -> None:
    if True:
        for n in ast.walk(tree):
            if not isinstance(n, ast.Call):
                continue
            name = _call_name(n)
            is_log = name in LOG_METHODS and isinstance(n.func, ast.Attribute)
            if is_log:
                for kw in n.keywords:
                    keys = [kw.arg] if kw.arg else (
                        [k.value for k in kw.value.keys if isinstance(k, ast.Constant)]
                        if isinstance(kw.value, ast.Dict) else [])
                    for k in keys:
                        if is_content_key(k) and (rel, k) not in ALLOW_KW:
                            kw_viol.append(f"{rel}:{n.lineno} {name}(..., {k}=...)")
            if not (is_log or name == "print"):
                continue
            args = list(n.args) + ([kw.value for kw in n.keywords] if is_log else [])
            for i, a in enumerate(args):
                exprs = [s.value for s in ast.walk(a) if isinstance(s, ast.FormattedValue)]
                if is_log and i > 0 and not isinstance(a, ast.JoinedStr):
                    exprs.append(a)   # %-style positional args
                for e in exprs:
                    for ref in _content_refs(e):
                        if (rel, ref) not in ALLOW_EXPR:
                            fs_viol.append(f"{rel}:{n.lineno} {name}(... {{{ref}}} ...)")


def test_no_content_keys_in_log_calls():
    kw_viol, _ = _scan()
    assert not kw_viol, (
        "log calls pass message content — log text_meta(text) instead "
        "(observability/log_privacy.py):\n  " + "\n  ".join(kw_viol))


def test_no_content_interpolated_in_log_or_print():
    _, fs_viol = _scan()
    assert not fs_viol, (
        "log/print interpolates message content — use text_tag(x) / len(x) "
        "(observability/log_privacy.py):\n  " + "\n  ".join(fs_viol))


_JS_CONSOLE = re.compile(r"console\.(?:log|info|warn|error|debug)\((.*)$")
_JS_EXPR = re.compile(r"\$\{([^{}]*)\}")
_JS_NAME = re.compile(r"(?<![\w.])(?:text|fullText|body|content|caption|message\.text|msg\.text)\b")
_JS_SAFE_CALL = re.compile(r"textTag\([^()]*\)")


class _JsContent:
    """A console.* template whose template expression uses a content name other than as
    textTag(x), x.length, or a ternary/boolean test (x ? ... : ...)."""

    @staticmethod
    def search(args: str) -> bool:
        for expr in _JS_EXPR.findall(args):
            expr = _JS_SAFE_CALL.sub("", expr)
            for m in _JS_NAME.finditer(expr):
                rest = expr[m.end():].lstrip()
                if rest.startswith((".length", "?.length")) or (rest.startswith("?") and not rest.startswith(("??", "?."))):
                    continue
                return True
        return False


_JS_CONTENT = _JsContent()


def test_channel_services_do_not_console_log_message_text():
    bad = []
    for svc in ("whatsapp", "slack"):
        src = REPO / "services" / svc / "src"
        if not src.exists():
            continue
        for p in src.rglob("*.js"):
            for i, line in enumerate(p.read_text(encoding="utf-8").splitlines(), 1):
                m = _JS_CONSOLE.search(line)
                if m and _JS_CONTENT.search(m.group(1)):
                    bad.append(f"{p.relative_to(REPO)}:{i}")
    assert not bad, "console.* logs message text — use textTag(text) (src/log-safe.js):\n  " + "\n  ".join(bad)


_BAD_PY = '''
log.info("message.received", text_preview=msg.text[:50])
_log.warning("x", **{"prompt": p})
print(f"[spec] handling: {text[:60]}")
logger.info("ping %s: %s", epic_id, text[:120])
_log.info("v", final=f"{final_text[:300]!r}")
'''
_GOOD_PY = '''
log.info("message.received", text_len=len(msg.text), **text_meta(msg.text))
print(f"[spec] handling: {text_tag(text)} ({len(content)} chars)")
print(f"[gh] failed: {r.status_code} {r.text[:200]}")
logger.info("ping %s: %s", epic_id, text_tag(text))
'''


def test_guard_catches_known_bad_patterns():
    kw, fs = [], []
    _scan_tree(ast.parse(_BAD_PY), "x.py", kw, fs)
    assert len(kw) == 2 and len(fs) == 4, (kw, fs)
    kw, fs = [], []
    _scan_tree(ast.parse(_GOOD_PY), "x.py", kw, fs)
    assert not kw and not fs, (kw, fs)


@pytest.mark.parametrize("line,bad", [
    ("console.log(`📨 [${phone}]: ${fullText.slice(0, 50) || '[image]'}`)", True),
    ("console.log(`[cloudapi] Incoming: ${phone}: ${action ? '[button]' : text.substring(0, 50)}`)", True),
    ("console.log(`📨 [${userId}] ${text}`)", True),
    ("console.log(`📨 [${phone}]: ${fullText ? textTag(fullText) : '[image]'}`)", False),
    ("console.log(`len=${text.length}`)", False),
])
def test_js_guard_patterns(line, bad):
    m = _JS_CONSOLE.search(line)
    found = bool(m and _JS_CONTENT.search(m.group(1)))
    assert found is bad


# ── helpers ─────────────────────────────────────────────────────────────

def test_text_meta_is_metadata_only():
    m = text_meta("مرحبا كيفك", intent="greeting")
    assert m == {"text_len": 10, "text_sha": sha8("مرحبا كيفك"), "text_lang": "ar", "intent": "greeting"}
    assert len(m["text_sha"]) == 8 and re.fullmatch(r"[0-9a-f]{8}", m["text_sha"])
    assert text_meta(None, "q") == {"q_len": 0, "q_sha": sha8(""), "q_lang": "none"}
    tag = text_tag("please fix the login page")
    assert tag.startswith("len=25 sha=") and tag.endswith("lang=en") and "login" not in tag


def test_lang_guess():
    assert lang_guess("hello") == "en"
    assert lang_guess("أهلا") == "ar"
    assert lang_guess("fix الصفحة please now") in ("mixed", "en")
    assert lang_guess("12345") == "other"
    assert lang_guess("") == "none"


@pytest.mark.parametrize("key", ["text", "text_preview", "message_text", "body", "content", "prompt",
                                 "answer", "reply_preview", "final_text_preview", "args_preview",
                                 "question_preview", "message", "user_prompt", "raw_body"])
def test_content_keys(key):
    assert is_content_key(key)


@pytest.mark.parametrize("key", ["text_len", "text_sha", "text_lang", "content_len", "body_len",
                                 "content_type", "preview_url", "event", "intent", "phone",
                                 "session_id", "error", "reason", "message_id", "prompt_chars"])
def test_non_content_keys(key):
    assert not is_content_key(key)


def test_processor_drops_content_and_redacts_secrets():
    secret = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"
    ev = {"event": "message.received", "phone": "abc123", "text_preview": "my secret plan",
          "body": b"raw", "nested": {"answer": "hi", "n": 1}, "error": f"push failed token={secret}",
          "text_len": 14}
    out = redact_content_processor(None, "info", dict(ev))
    assert "text_preview" not in out and "body" not in out and "answer" not in out["nested"]
    assert out["text_len"] == 14 and out["phone"] == "abc123" and out["nested"] == {"n": 1}
    assert out["content_dropped"] == 3 and len(out["content_dropped_sha"]) == 3
    assert secret not in out["error"]
    assert "my secret plan" not in json.dumps(out, default=str)


def test_processor_never_raises():
    class Boom:
        def __repr__(self):
            raise RuntimeError("x")
    out = redact_content_processor(None, "info", {"event": "e", "content": [Boom()]})
    assert out["event"] == "e"


def test_configured_logging_end_to_end(monkeypatch):
    import structlog

    from observability import logging as obs_logging

    buf = io.StringIO()
    monkeypatch.setattr(sys, "stdout", buf)
    monkeypatch.setattr(sys, "stderr", io.StringIO())  # configure_logging masks stderr too (log_pii)
    root = logging.getLogger()
    saved = (root.handlers[:], root.level, logging.getLogRecordFactory())
    try:
        obs_logging.configure_logging("INFO", json_logs=True)
        log = structlog.get_logger("privacy-e2e")
        log.info("message.received", phone="abc123", text_preview="customer words here", **text_meta("x"))
        logging.getLogger("privacy-e2e-std").info("stdlib line")
        for h in root.handlers:
            h.flush()
    finally:
        root.handlers, _ = saved[0], root.setLevel(saved[1])
        logging.setLogRecordFactory(saved[2])
        structlog.reset_defaults()
    raw = buf.getvalue()
    assert "customer words here" not in raw
    lines = [json.loads(ln[ln.index("{"):]) for ln in raw.splitlines() if "{" in ln]
    rec = next(r for r in lines if r.get("event") == "message.received")
    assert "text_preview" not in rec and rec["content_dropped"] == 1 and rec["text_len"] == 1
    assert any(r.get("event") == "stdlib line" for r in lines)
