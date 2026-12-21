"""v2/journey/answers — what a C# route ANSWERS on success, and the one preferred create route per record.

sq-e2e-followalong r7 (acmeapp#135 reruns f13/f14, owner approved 2026-11-18): the owner journey saved
"$.id" / "$.slug" from create calls whose answers carry neither, and created the funnel through a different route each
run (POST /v1/funnels, /academy-scoped, /from-template). (default on, read in run.py).
PURE helpers over source texts; never raise.
"""
from __future__ import annotations

import re
from typing import Any

from observability.logging import get_logger

log = get_logger("squadcode.journey.answers")


def _run():
    from v2.journey import run  # noqa: PLC0415 — run imports this module
    return run


# ── sq-e2e r7: what a route ANSWERS (acmeapp#135 f13/f14) ─────────────────────────────────────────────────
# The owner saved "$.id" / "$.slug" from create calls whose answers carry neither. A C# action's success answer is
# read from its code: Ok(new { id = …, name = … }) → [id, name]; Ok(new XDto …) / ActionResult<XDto> / a variable
# declared as XDto → XDto's wire fields; Ok(await _mediator.Send(cmd)) → the IRequest<T> the command declares
# (int → "a bare integer"); "return await Helper(…)" follows one private helper of the same file. Unknown → nothing.
_OK_CALL = re.compile(r"\b(Ok|Created|CreatedAtAction|CreatedAtRoute|Accepted|Json)\s*\(")
_IREQ_ANY = re.compile(r"\b(?:class|record)\s+(\w+)\b[^{;]*?\bIRequest\s*<\s*([\w.?\[\]]+(?:\s*<[\w.?,\s\[\]]+>)?)\s*>")
_IREQ_IDX: list = []


def _ireq_index(texts: dict) -> dict:
    """{command class: T} of every "class X : IRequest<T>" in one text set (built once)."""
    key = (id(texts), len(texts or {}), next(iter(texts), "") if texts else "")
    for k, v in _IREQ_IDX:
        if k == key:
            return v
    idx: dict = {}
    for t in (texts or {}).values():
        if "IRequest" in t:
            for m in _IREQ_ANY.finditer(t):
                idx.setdefault(m.group(1), re.sub(r"\s+", "", m.group(2)))
    _IREQ_IDX.append((key, idx))
    del _IREQ_IDX[:-4]
    return idx


def _inner(s: str, i: int) -> str:
    """PURE. The text inside the bracket opening at s[i] ('(' or '{'), balanced; '' if unbalanced."""
    op = s[i] if i < len(s) else ""
    cl = {"(": ")", "{": "}"}.get(op)
    if not cl:
        return ""
    d = 0
    for k in range(i, min(len(s), i + 6000)):
        if s[k] == op:
            d += 1
        elif s[k] == cl:
            d -= 1
            if d == 0:
                return s[i + 1:k]
    return ""


def _top_split(s: str) -> list:
    """PURE. s split on top-level commas (not inside () [] {} <> or strings)."""
    out, d, cur, q = [], 0, "", ""
    for ch in s:
        if q:
            cur += ch
            if ch == q:
                q = ""
            continue
        if ch in "\"'":
            q = ch
        elif ch in "([{<":
            d += 1
        elif ch in ")]}>":
            d -= 1
        if ch == "," and d == 0:
            out.append(cur)
            cur = ""
        else:
            cur += ch
    if cur.strip():
        out.append(cur)
    return [x.strip() for x in out if x.strip()]


def _wire(name: str, pol: str) -> str:
    try:
        from v2.contracts import cs_dto_fields as cdf  # noqa: PLC0415
        return cdf.wire_name(name, pol)
    except Exception as e:  # noqa: BLE001
        log.debug("journey.ignored", at="answers.py:_wire", error=type(e).__name__)
        return name[:1].lower() + name[1:]


def anon_fields(inner: str, pol: str = "camel") -> list:
    """PURE. The member names of an anonymous object's initializer text ("id = x, command.name, total")."""
    out = []
    for part in _top_split(inner):
        m = re.match(r"^(@?[A-Za-z_]\w*)\s*=(?!=)", part) or re.match(r"^(?:[\w.]*\.)?([A-Za-z_]\w*)\s*$", part)
        if m:
            n = _wire(m.group(1).lstrip("@"), pol)
            if n not in out:
                out.append(n)
    return out


def _type_shape(ty: str, texts: dict, pol: str, idx: dict) -> Any:
    t = re.sub(r"\s+", "", str(ty or "")).rstrip("?")
    for _ in range(3):
        w = re.match(r"^(?:Task|ValueTask|ActionResult)<(.+)>$", t)
        if not w:
            break
        t = w.group(1).rstrip("?")
    if not t or t in ("IActionResult", "ActionResult", "IResult", "object", "dynamic", "Unit"):
        return None
    lm = re.match(r"^(?:List|IList|IEnumerable|ICollection|IReadOnlyList|IReadOnlyCollection)<(.+)>$|^(.+)\[\]$", t)
    if lm:
        inner = _type_shape(lm.group(1) or lm.group(2), texts, pol, idx)
        if isinstance(inner, list):
            return "a list of objects with " + ", ".join(inner[:12])
        return f"a list of {inner}" if inner else "a list"
    if t in _run()._CS_SCALAR:
        return f"a bare {_run()._CS_SCALAR[t]}"
    from v2.contracts import cs_dto_fields as cdf  # noqa: PLC0415
    f = cdf.dto_fields(texts, t.split(".")[-1], pol)
    return list(f)[:15] if f else None


def _value_shape(val: str, body: str, sig: str, texts: dict, pol: str, idx: dict, depth: int = 0) -> Any:
    e = re.sub(r"^await\s+", "", str(val or "").strip())
    if depth > 3 or not e:
        return None
    if re.match(r"^new\s*\{", e):
        return anon_fields(_inner(e, e.index("{")), pol) or None
    m = re.match(r"^new\s+([A-Z][\w.]*)\s*(?:<[^>]*>)?\s*[({]?", e)
    if m:
        return _type_shape(m.group(1), texts, pol, idx)
    m = re.match(r"^(?:this\.)?_?\w*[mM]ediator\.Send\s*\(", e) or re.match(r"^(?:this\.)?_?\w*\.Send\s*\(", e)
    if m:
        arg = (_top_split(_inner(e, m.end() - 1)) or [""])[0]
        arg = re.sub(r"^await\s+", "", arg)
        cm = re.match(r"^new\s+([A-Z]\w*)", arg)
        cmd = cm.group(1) if cm else ""
        if not cmd and re.match(r"^\w+$", arg):
            d = re.search(r"\bvar\s+" + re.escape(arg) + r"\s*=\s*new\s+([A-Z]\w*)", body) or \
                re.search(r"([A-Z][\w.]*)\s+" + re.escape(arg) + r"\b", sig + "\n" + body)
            cmd = d.group(1).split(".")[-1] if d else ""
        t = idx.get(cmd) if cmd else None
        return _type_shape(t, texts, pol, idx) if t else None
    m = re.match(r"^([A-Za-z_]\w*)$", e)
    if m:
        v = re.escape(m.group(1))
        d = re.search(r"\bvar\s+" + v + r"\s*=\s*([^;]+);", body)
        if d:
            return _value_shape(d.group(1), body, sig, texts, pol, idx, depth + 1)
        d = re.search(r"([A-Z][\w.]*(?:<[^;{}()=]*>)?)\??\s+" + v + r"\s*[=;,)]", sig + "\n" + body)
        return _type_shape(d.group(1), texts, pol, idx) if d else None
    return None


def action_answer(t: str, start: int, texts: dict, pol: str = "camel", depth: int = 0) -> Any:
    """What the C# action after offset start answers on success: [wire fields], "a bare integer", "a list of …",
    or None (unknown). Never raises."""
    try:
        idx = _ireq_index(texts)
        sigm = re.search(r"\b(?:public|internal|protected|private)\b([^(;{=]*)\(", t[start:start + 2500])
        sig = (sigm.group(1) + "(" + _inner(t, start + sigm.end() - 1) + ")") if sigm else ""
        body = _run()._action_body(t, start)
        for m in _OK_CALL.finditer(body):
            args = _top_split(_inner(body, m.end() - 1))
            if not args:
                continue
            val = args[-1] if m.group(1).startswith("Created") and len(args) > 1 else args[0]
            r = _value_shape(val, body, sig, texts, pol, idx)
            if r:
                return r
        if sigm:
            rt = re.search(r"\b((?:Task|ValueTask)\s*<\s*)?ActionResult\s*<\s*([\w.<>\[\]?,\s]+?)\s*>\s*>?\s*\w+\s*$",
                           sigm.group(1))
            if rt:
                r = _type_shape(rt.group(2), texts, pol, idx)
                if r:
                    return r
        h = next((x for x in re.finditer(r"\breturn\s+(?:await\s+)?(?:this\.)?([A-Z]\w*)\s*\(", body)
                  if x.group(1) not in _run()._RESULT_STATUS and x.group(1) != "StatusCode"), None)
        if h and depth == 0:
            dm = re.search(r"\b(?:private|protected|public|internal)\b[^;{=()]*\b" + re.escape(h.group(1)) + r"\s*\(", t)
            if dm and dm.start() != start:
                return action_answer(t, dm.start(), texts, pol, depth + 1)
    except Exception as e:  # noqa: BLE001 — hints are optional
        log.debug("journey.ignored", at="run.py:action_answer", error=type(e).__name__)
    return None


_TYPE_BASE = re.compile(r"(?:Command|Request|Dto|Input|Model|Body|Payload)$")


def mark_create_routes(routes: list) -> int:
    """sq-e2e r7 (#135: the owner's funnel came from POST /v1/funnels, /academy-scoped or /from-template, a different
    one each run): among POST routes that create the same record — a POST on a collection and POSTs on literal
    sub-paths of it whose body type is a Create/Add/New type of the same name (CreateFunnelCommand,
    CreateFunnelFromTemplateCommand) — the collection POST is "preferred_create" and the others
    "create_alternative_of" it. Returns how many alternatives were marked."""
    posts = [r for r in routes or [] if str(r.get("method") or "").upper() == "POST" and r.get("body_type")
             and re.match(r"^(?:Create|Add|New)[A-Z]", str(r.get("body_type")))]
    n = 0
    for a in posts:
        pa = "/" + str(a.get("path") or "").strip("/")
        if "{" in pa.rsplit("/", 1)[-1]:
            continue
        ba = _TYPE_BASE.sub("", str(a["body_type"]))
        for b in posts:
            pb = "/" + str(b.get("path") or "").strip("/")
            if b is a or not pb.lower().startswith(pa.lower() + "/") or "{" in pb[len(pa):] \
                    or b.get("create_alternative_of"):
                continue
            if _TYPE_BASE.sub("", str(b["body_type"])).startswith(ba):
                a["preferred_create"] = True
                b["create_alternative_of"] = f"POST {a.get('path')}"
                n += 1
    return n


# sq-e2e r7 (#135 rerun f15): the owner's POST /v1/funnels/{id}/steps went out without siteId → HTTP 500 "siteId is
# required when pageId is not provided." — thrown by the command's MediatR handler, not the controller, so no hint
# showed it. A route whose body is a command gets "requires": the messages its handler throws (≤ 6).
_HANDLER_ANY = re.compile(r"\bclass\s+(\w+)\s*(?:<[^>]*>)?\s*:[^{]*?\bIRequestHandler\s*<\s*([\w.]+)")
_THROW = re.compile(r'throw\s+new\s+(\w*Exception)\s*\(\s*\$?"((?:[^"\\]|\\.){8,200})"')
_HANDLER_IDX: list = []


def _handler_index(texts: dict) -> dict:
    key = (id(texts), len(texts or {}), next(iter(texts), "") if texts else "")
    for k, v in _HANDLER_IDX:
        if k == key:
            return v
    idx: dict = {}
    for path, t in (texts or {}).items():
        if "IRequestHandler" in t:
            for m in _HANDLER_ANY.finditer(t):
                idx.setdefault(m.group(2).split(".")[-1], (path, m.start()))
    _HANDLER_IDX.append((key, idx))
    del _HANDLER_IDX[:-4]
    return idx


def handler_requires(texts: dict, command: str) -> list:
    """The messages the MediatR handler of command throws (validation / business rules), `{x}` → "…". Never raises."""
    try:
        hit = _handler_index(texts).get(str(command or "").split(".")[-1])
        if not hit:
            return []
        t = texts[hit[0]]
        nxt = re.search(r"\n\s*(?:public|internal)\s+(?:sealed\s+|static\s+|partial\s+)*class\s", t[hit[1] + 10:])
        body = t[hit[1]:hit[1] + 10 + nxt.start()] if nxt else t[hit[1]:]
        out: list = []
        for m in _THROW.finditer(body):
            if m.group(1) in ("NotImplementedException", "ArgumentNullException", "UnauthorizedAccessException"):
                continue
            msg = re.sub(r"\{[^}]*\}", "…", m.group(2)).strip()
            if msg not in out:
                out.append(msg)
            if len(out) >= 6:
                break
        return out
    except Exception as e:  # noqa: BLE001
        log.debug("journey.ignored", at="answers.py:handler_requires", error=type(e).__name__)
        return []
