"""v2/journey/unwrap.py — a server error names its real cause (sq-draft r3, 2026-11-20).

Example mainapp#7 (spec_95d8cf44): the journey's first call, GET /v1/extend-prices on the local back,
answered HTTP 500 {"error": "Exception has been thrown by the target of an invocation.", "stackTrace":
"   at System.Reflection.MethodBaseInvoker…", "inner": "…"} and the PR table / card kept only the first
160 characters — the wrapper's message and a reflection frame, never what failed. A wrapper exception
(TargetInvocationException, TypeInitializationException, AggregateException, "see the inner exception")
says nothing by itself:

  * body_summary(doc) — a 5xx answer read as error + inner message(s), the stack trace dropped;
  * log_inner(text, …) — the back's own log (back_run.log: ASP.NET logs the unhandled exception with its
    whole " ---> " chain) → the innermost exception and the app's first own frame below it;
  * detail(doc, log_path) — both, for the step / row reason.

journey-error-unwrap (default on; =off → the raw first 160 / 200 characters as before). PURE except
detail()'s log read. Runs inside the CodeBuild driver too (no flag store there → env / on).
"""
from __future__ import annotations

import json
import os
import re
from typing import Any, Optional

from observability.logging import get_logger

log = get_logger("squadcode.journey")
_WRAPPER = re.compile(r"(?i)target of an invocation|type initializer for|inner exception|one or more errors occurred|"
                      r"TargetInvocationException|TypeInitializationException|AggregateException")
_MSG_KEYS = ("error", "message", "title", "Message", "Error", "Title", "detail", "exceptionMessage", "ExceptionMessage")
_INNER_KEYS = ("inner", "innerException", "InnerException", "innerError", "inner_error", "cause")
_ARROW = re.compile(r"^\s*--->\s*(.+)$")
_EXC_LINE = re.compile(r"\b([A-Z][\w.]*(?:Exception|Error))\b:\s*(.+)")
_OWN_FRAME = re.compile(r"^\s*at\s+(?!System\.|Microsoft\.|Npgsql\.|lambda_method|Swashbuckle\.)(\S+)")


def enabled() -> bool:
    return True


def _msg(v: Any) -> str:
    if isinstance(v, str):
        return v.strip()
    if isinstance(v, dict):
        for k in _MSG_KEYS:
            if isinstance(v.get(k), str) and v[k].strip():
                return v[k].strip()
    return ""


def _chain(doc: dict, depth: int = 0) -> list:
    """The error message, then every inner message (nested objects or strings), outermost first."""
    if depth > 6 or not isinstance(doc, dict):
        return []
    out = []
    m = _msg(doc)
    if m:
        out.append(m)
    for k in _INNER_KEYS:
        v = doc.get(k)
        if isinstance(v, dict):
            out += _chain(v, depth + 1)
        elif isinstance(v, str) and v.strip():
            out.append(v.strip())
    err = doc.get("error")
    if isinstance(err, dict):
        out += _chain(err, depth + 1)
    return [x for i, x in enumerate(out) if x and x not in out[:i]]


def body_summary(doc: Any, n: int = 300) -> str:
    """PURE. A server error answer → "<error> — inner: <inner> — inner: <innermost>" without the stack
    trace ('' when the answer carries no message: the caller keeps its raw text)."""
    if isinstance(doc, str):
        try:
            doc = json.loads(doc)
        except ValueError as e:
            log.debug("journey.ignored", at="unwrap.body_summary", error=type(e).__name__)
            return ""
    if not isinstance(doc, dict):
        return ""
    msgs = _chain(doc)
    if not msgs:
        return ""
    return " — inner: ".join(msgs)[:n]


def is_wrapper(text: str) -> bool:
    """PURE. The message is only a wrapper's (the real error is an inner exception)."""
    return bool(_WRAPPER.search(text or ""))


def log_inner(text: str, hint: str = "", n: int = 300) -> str:
    """PURE. The innermost exception of the LAST wrapped exception in a back log (" ---> Type: msg"
    lines) + the app's own first frame below it — '' when the log has none.
    hint = the wrapper's message from the answer (the search starts at its last occurrence)."""
    lines = (text or "").splitlines()
    if not lines:
        return ""
    hits: list = []
    key = (hint or "").strip()[:60]
    if key:
        hits = [i for i, ln in enumerate(lines) if key in ln]
    if not hits:
        hits = [i for i, ln in enumerate(lines) if _WRAPPER.search(ln) and _EXC_LINE.search(ln)]
    start = hits[-1] if hits else 0
    inner, at = "", -1
    for i in range(start, min(len(lines), start + 400)):
        m = _ARROW.match(lines[i])
        if m:
            inner, at = m.group(1).strip(), i
        elif inner and lines[i].strip().startswith("--- End of inner exception"):
            break
    if not inner:
        return ""
    frame = ""
    for ln in lines[at + 1: at + 60]:
        if _ARROW.match(ln) or ln.strip().startswith("--- End of"):
            break
        f = _OWN_FRAME.match(ln)
        if f:
            frame = f.group(1)[:160]
            break
    return (inner + (f" (at {frame})" if frame else ""))[:n]


def log_frame(text: str, message: str) -> str:
    """PURE. The app's first own frame below the LAST log line carrying message (an unwrapped exception:
    "Object reference not set to an instance of an object." → "MAS.Services.UserService.getCourses(…)")."""
    key = (message or "").strip()[:60]
    if not key:
        return ""
    lines = (text or "").splitlines()
    hits = [i for i, ln in enumerate(lines) if key in ln]
    if not hits:
        return ""
    for ln in lines[hits[-1] + 1: hits[-1] + 60]:
        if _ARROW.match(ln) or ln.strip().startswith("--- End of"):
            break
        f = _OWN_FRAME.match(ln)
        if f:
            return f.group(1)[:160]
    return ""


def _read_tail(path: str, n: int = 400_000) -> str:
    try:
        with open(path, "rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            f.seek(max(0, size - n))
            return f.read().decode("utf-8", errors="replace")
    except OSError as e:
        log.debug("journey.ignored", at="unwrap._read_tail", error=type(e).__name__)
        return ""


def detail(doc: Any, log_path: Optional[str] = "", n: int = 400) -> str:
    """A 5xx answer → its message chain; when that is only a wrapper's, the innermost exception from
    the back's log is added ("— back log: …"). '' = nothing better than the raw answer."""
    s = body_summary(doc, n)
    if (not s or is_wrapper(s)) and log_path:
        inner = log_inner(_read_tail(log_path), hint=_msg(doc) if isinstance(doc, dict) else "")
        if inner and inner not in s:
            s = (s + " — back log: " if s else "back log: ") + inner
    elif s and log_path and "(at " not in s:      # a plain exception: where in the app it was thrown
        fr = log_frame(_read_tail(log_path), _msg(doc) if isinstance(doc, dict) else "")
        if fr:
            s += f" (at {fr})"
    return s[:n]


__all__ = ["enabled", "body_summary", "is_wrapper", "log_inner", "log_frame", "detail"]
