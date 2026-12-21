"""v2/contracts/call_fields.py — which response fields does ONE front-end call read?

Incident 2026-11-18 (a 3-repo request: Angular front + .NET back + Python agent):
the contract check told the owner that the "approve" call reads
draft / reply / sessionId / title and the "messages" call reads
assignedEmployees / learningPathId — fields that belong to OTHER endpoints.
dto_guard.consumer_response_fields collected every *Response* interface of the
whole consumer diff (a union over every call of the component / service) and
every contract of the request was compared against that union, so each call was
accused of reading everybody else's fields.

This module attributes fields PER CALL:

  1. find the HTTP call for (METHOD, path) in the consumer's TS diff
     (http.post<T>(`${base}/messages`, ...); an unresolved base is allowed,
     the literal tail must be a suffix of the contract path);
  2. follow the call's observable / promise to where its answer is used:
     this.svc.sendMessage(...).subscribe(res => ... res.reply ...),
     { next: (r) => ... }, const r = await firstValueFrom(this.svc.x(...))
     -> the fields read off THAT answer;
  3. no traceable read (the answer is stored whole and used elsewhere) but the
     call declares its type T -> T's REQUIRED (non-optional) fields: a shared
     interface is compared as the interface, its optional members are not reads;
  4. anything else -> None = UNKNOWN. Unknown is never a violation.

(default on; off = the old diff-wide union).
Pure; never raises.
"""
from __future__ import annotations

import re
from typing import Optional

from observability.logging import get_logger

_log = get_logger("squadcode.contracts.call_fields")

_OFF = ("0", "off", "false", "no")
_IGNORE = {"data", "result", "value", "items", "message", "status", "success", "error"}
_JS_BUILTINS = {"length", "map", "filter", "forEach", "find", "some", "every", "reduce", "push",
                "slice", "concat", "includes", "indexOf", "join", "toString", "trim", "then",
                "subscribe", "pipe", "catch", "finally", "valueOf", "sort", "flatMap"}


def enabled() -> bool:
    return True


# -- file text ---------------------------------------------------------------
def _added(diff_text: str) -> str:
    """Post-change text of a TS file from its diff (added + context lines); a
    plain (non-diff) body is returned as-is."""
    t = diff_text or ""
    if not re.search(r"^(@@|\+\+\+|---) ", t, re.M):
        return t
    out = []
    for ln in t.splitlines():
        if ln.startswith(("+++", "---", "@@", "diff ", "index ")):
            continue
        if ln.startswith("+") or ln.startswith(" "):
            out.append(ln[1:])
    return "\n".join(out)


def _ts_texts(diff_files: dict) -> dict:
    out = {}
    for p, d in (diff_files or {}).items():
        sp = str(p)
        if sp.endswith((".ts", ".tsx", ".js", ".jsx")) and not re.search(r"\.(spec|test)\.[jt]sx?$", sp) \
                and isinstance(d, str) and len(d) <= 400_000:
            out[sp] = _added(d)
    return out


def _line(text: str, pos: int) -> int:
    return text.count("\n", 0, pos) + 1


# -- tiny balanced scanners --------------------------------------------------
_PAIRS = {"(": ")", "[": "]", "{": "}"}


def _skip_str(text: str, j: int) -> int:
    """Index just after the string / template literal starting at text[j]."""
    q, j, n = text[j], j + 1, len(text)
    while j < n and text[j] != q:
        if text[j] == "\\":
            j += 2
            continue
        if q == "`" and text.startswith("${", j):
            d2, j = 1, j + 2
            while j < n and d2:
                d2 += 1 if text[j] == "{" else -1 if text[j] == "}" else 0
                j += 1
            continue
        j += 1
    return j + 1


def _scan_arg(text: str, i: int) -> tuple:
    """(arg_text, end_index) of the expression starting at i up to the first
    top-level ',' or ')'. Quotes / template literals / brackets respected."""
    depth, j, n = 0, i, len(text)
    while j < n:
        ch = text[j]
        if ch in "'\"`":
            j = _skip_str(text, j)
            continue
        if ch in "([{":
            depth += 1
        elif ch in ")]}":
            if depth == 0:
                return text[i:j].strip(), j
            depth -= 1
        elif ch == "," and depth == 0:
            return text[i:j].strip(), j
        j += 1
    return text[i:j].strip(), j


def _close(text: str, i: int) -> int:
    """Index just after the bracket that closes the one at text[i]."""
    op = text[i] if 0 <= i < len(text) else "("
    cl = _PAIRS.get(op, ")")
    depth, j, n = 0, i, len(text)
    while j < n:
        ch = text[j]
        if ch in "'\"`":
            j = _skip_str(text, j)
            continue
        if ch == op:
            depth += 1
        elif ch == cl:
            depth -= 1
            if depth == 0:
                return j + 1
        j += 1
    return n


# -- URL expression -> path tail -------------------------------------------------
def _norm_segs(path: str) -> list:
    segs = []
    for s in re.split(r"/+", str(path or "").split("?")[0].strip()):
        s = s.strip()
        if not s:
            continue
        segs.append("{p}" if (s.startswith("{") or s.startswith(":")) else s.lower())
    return segs


def url_tail(expr: str) -> tuple:
    """(path, base_unknown) of a TS URL expression.
    `${this.base}/sessions/${id}/title` -> ('/sessions/{p}/title', True);
    '/api/x' -> ('/api/x', False); (None, True) when there is no literal part."""
    e = (expr or "").strip()
    if not e:
        return None, True
    if e[0] == "`" and e.endswith("`"):
        body = e[1:-1]
        lead = re.match(r"\s*\$\{[^}]*\}", body)
        base_unknown = bool(lead)
        if lead:
            body = body[lead.end():]
        body = re.sub(r"\$\{[^}]*\}", "{p}", body)
        if not body.strip("/"):
            return None, True
        return (body if body.startswith("/") else "/" + body), base_unknown
    parts = [p.strip() for p in re.split(r"\s\+\s|\+", e)]
    out, base_unknown = "", False
    for k, p in enumerate(parts):
        m = re.fullmatch(r"(['\"])(.*)\1", p)
        if m:
            out += m.group(2)
        elif k == 0:
            base_unknown = True
        else:
            out += "{p}"
    if not out.strip("/"):
        return None, True
    return (out if out.startswith("/") else "/" + out), base_unknown


def path_matches(call_path: str, base_unknown: bool, contract_path: str) -> int:
    """>0 when the call reaches contract_path: equal (scores higher), or — when the
    call's base is unknown — a trailing suffix of it. 0 otherwise."""
    c, k = _norm_segs(call_path), _norm_segs(contract_path)
    if not c or not k:
        return 0
    if c == k:
        return len(c) + 100
    if base_unknown and len(c) < len(k) and k[-len(c):] == c:
        return len(c)
    return 0


# -- calls / methods / interfaces ----------------------------------------------
_HTTP_RX = re.compile(
    r"\b(?:this\s*\.\s*)?(?:[A-Za-z_$][\w$]*\s*\.\s*)?(?:http|httpClient|_http|client|api|axios)\s*\.\s*"
    r"(get|post|put|patch|delete)\s*(<)?", re.I)
_METHOD_DEF_RX = re.compile(
    r"(?:^|\n)[ \t]*(?:(?:public|private|protected|async|static|readonly)\s+)*([A-Za-z_$][\w$]*)\s*"
    r"(?:=\s*(?:async\s*)?)?\(([^()]*(?:\([^()]*\)[^()]*)*)\)\s*(?::\s*([^{=;]+?))?\s*(?:=>\s*)?\{")
_KEYWORDS = {"if", "for", "while", "switch", "catch", "function", "return", "constructor", "else"}


def find_call(texts: dict, method: str, path: str) -> Optional[dict]:
    """The single HTTP call of texts that serves (method, path), or None (none /
    ambiguous)."""
    best, best_score, tie = None, 0, False
    want = (method or "").strip().lower()
    for fp, t in texts.items():
        for m in _HTTP_RX.finditer(t):
            verb = m.group(1).lower()
            if want and verb != want:
                continue
            i, generic = m.end(), ""
            if m.group(2):
                j, depth = i, 1
                while j < len(t) and depth:
                    depth += 1 if t[j] == "<" else -1 if t[j] == ">" else 0
                    j += 1
                generic, i = t[i:j - 1].strip(), j
            while i < len(t) and t[i] in " \t\r\n":
                i += 1
            if i >= len(t) or t[i] != "(":
                continue
            arg, _ = _scan_arg(t, i + 1)
            cp, bu = url_tail(arg)
            if not cp:
                continue
            sc = path_matches(cp, bu, path)
            if sc <= 0:
                continue
            row = {"file": fp, "pos": m.start(), "line": _line(t, m.start()), "generic": generic,
                   "url": cp, "base_unknown": bu}
            if sc > best_score:
                best, best_score, tie = row, sc, False
            elif sc == best_score and best and (best["file"], best["pos"]) != (fp, m.start()):
                tie = True
    return None if tie else best


def call_base_unknown(diff_files: dict, method: str, url: str) -> bool:
    """True when every TS call of (method, url-tail) in the diff builds its URL on a base
    we can't resolve (`${this.base}/sessions`, base + '/sessions'). False when any such
    call is a plain literal, or no call is found."""
    try:
        want, tail, seen = (method or "").lower(), _norm_segs(url), False
        for _fp, t in _ts_texts(diff_files).items():
            for m in _HTTP_RX.finditer(t):
                if want and m.group(1).lower() != want:
                    continue
                i = m.end()
                if m.group(2):
                    i = t.find(">", i) + 1
                    while 0 < i < len(t) and t[i] == ">":
                        i += 1
                while i < len(t) and t[i] in " \t\r\n":
                    i += 1
                if i <= 0 or i >= len(t) or t[i] != "(":
                    continue
                cp, bu = url_tail(_scan_arg(t, i + 1)[0])
                if cp and _norm_segs(cp) == tail:
                    if not bu:
                        return False
                    seen = True
        return seen
    except Exception as e:  # noqa: BLE001
        _log.debug("call_fields.base_unknown_failed", error=type(e).__name__)
        return False


# contract-base-join (owner 2026-11-19): a field `base = '${environment.apiUrl}/api/advisor'`
# + a call `this.http.get('${this.base}/sessions')` (template literals) is GET /api/advisor/sessions — join the base field's
# literal path instead of calling the route unknown («Shared API — ? calls GET /sessions»).
_BASE_HEAD_RX = re.compile(r"^\x60\s*\$\{\s*(?:this\s*\.\s*)?([A-Za-z_$][\w$]*)\s*\}"
                           r"|^(?:this\s*\.\s*)?([A-Za-z_$][\w$]*)\s*\+")


def base_join_on() -> bool:
    return True


def _base_value(text: str, name: str) -> str:
    """The literal API path a same-file base field / const holds ('/api/advisor'), '' when none."""
    rx = re.compile(r"(?:^|[\s;{(])(?:(?:private|public|protected|readonly|static|const|let|var)\s+)*"
                    + re.escape(name) + r"\s*(?::\s*[\w<>|\s]+?)?\s*=\s*"
                    # a getter: private get base(): string { return <template '${this.apiUrl}/api/advisor'>; }
                    + r"|\bget\s+" + re.escape(name) + r"\s*\(\s*\)\s*(?::\s*[\w<>|\s]+?)?\s*\{\s*return\s+", re.M)
    for m in rx.finditer(text):
        expr, _end = _scan_arg(text + ";", m.end())
        expr = expr.split(";")[0].strip()
        p, _bu = url_tail(expr)
        if p and p.strip("/") and "{p}" not in p:
            return "/" + p.strip("/")
    return ""


_MEMBER_USE_RX = re.compile(r"\$\{\s*this\s*\.\s*([A-Za-z_$][\w$]*)\s*\}\s*/|(?<![\w$.])this\s*\.\s*([A-Za-z_$][\w$]*)\s*\+\s*['\"\x60]/")


def member_base_path(call_text: str, file_text: str) -> str:
    """contract-base-join for the whole-repo route check (route_truth): the literal API path of the ONE
    same-file base member a call site uses (`${this.base}/sessions` with `get base() { return
    `${this.apiUrl}/api/advisor` }` → '/api/advisor'); '' when off, none, or more than one."""
    if not base_join_on():
        return ""
    try:
        names = {(m.group(1) or m.group(2)) for m in _MEMBER_USE_RX.finditer(call_text or "")}
        names = {n for n in names if n and n not in ("environment", "env")}
        if len(names) != 1:
            return ""
        return _base_value(file_text or "", names.pop())
    except Exception as e:  # noqa: BLE001
        _log.debug("call_fields.member_base_failed", error=type(e).__name__)
        return ""


def joined_call_paths(diff_files: dict, method: str, url: str) -> list:
    """Full paths of the TS calls of (method, url-tail) whose base is a same-file field or const
    with a literal API path. [] when the flag is off or nothing joins."""
    out: list = []
    if not base_join_on():
        return out
    try:
        want, tail = (method or "").lower(), _norm_segs(url)
        for _fp, t in _ts_texts(diff_files).items():
            for m in _HTTP_RX.finditer(t):
                if want and m.group(1).lower() != want:
                    continue
                i = m.end()
                if m.group(2):
                    i = t.find(">", i) + 1
                    while 0 < i < len(t) and t[i] == ">":
                        i += 1
                while i < len(t) and t[i] in " \t\r\n":
                    i += 1
                if i <= 0 or i >= len(t) or t[i] != "(":
                    continue
                arg = _scan_arg(t, i + 1)[0]
                cp, bu = url_tail(arg)
                if not (cp and bu and _norm_segs(cp) == tail):
                    continue
                h = _BASE_HEAD_RX.match(arg.strip())
                name = (h.group(1) or h.group(2)) if h else ""
                if not name or name in ("environment", "env"):
                    continue
                b = _base_value(t, name)
                if b:
                    j = b.rstrip("/") + "/" + cp.lstrip("/")
                    if j not in out:
                        out.append(j)
    except Exception as e:  # noqa: BLE001
        _log.debug("call_fields.joined_paths_failed", error=type(e).__name__)
    return out


def _enclosing_method(text: str, pos: int) -> tuple:
    """(name, return_annotation) of the innermost method / arrow property around pos."""
    name, ret = "", ""
    for m in _METHOD_DEF_RX.finditer(text, 0, pos):
        if m.group(1) in _KEYWORDS:
            continue
        if _close(text, m.end() - 1) >= pos:
            name, ret = m.group(1), (m.group(3) or "").strip()
    return name, ret


def _unwrap_type(t: str) -> tuple:
    """(type_name, is_list) — Observable<X> / Promise<X> / X[] / Array<X> peeled."""
    s = (t or "").strip()
    for _ in range(4):
        m = re.fullmatch(r"(?:Observable|Promise|HttpResponse)\s*<\s*(.+)\s*>", s)
        if not m:
            break
        s = m.group(1).strip()
    lst = False
    m = re.fullmatch(r"(?:Array|ReadonlyArray)\s*<\s*(.+)\s*>", s)
    if m:
        s, lst = m.group(1).strip(), True
    if s.endswith("[]"):
        s, lst = s[:-2].strip(), True
    return (s if re.fullmatch(r"[A-Za-z_$][\w$]*", s or "") else ""), lst


def interface_fields(texts: dict, name: str) -> Optional[dict]:
    """{"required", "optional", "where"} of a TS interface / object type alias, or None."""
    if not name:
        return None
    rx = re.compile(r"\b(?:interface\s+" + re.escape(name) + r"\b[^{]*|type\s+" + re.escape(name)
                    + r"\s*=\s*)\{")
    for fp, t in texts.items():
        m = rx.search(t)
        if not m:
            continue
        end = _close(t, m.end() - 1)
        body = t[m.end():end - 1]
        req, opt, depth, buf = set(), set(), 0, ""
        for ch in body + ";":
            if ch in "{([<":
                depth += 1
            elif ch in "})]>":
                depth -= 1
            if ch in ";,\n" and depth == 0:
                mm = re.match(r"\s*(?:readonly\s+)?([A-Za-z_$][\w$]*)\s*(\?)?\s*:", buf)
                if mm:
                    (opt if mm.group(2) else req).add(mm.group(1))
                buf = ""
            else:
                buf += ch
        return {"required": req, "optional": opt, "where": f"{fp}:{_line(t, m.start())}"}
    return None


def _reads_of(var: str, body: str) -> set:
    out = set()
    for m in re.finditer(r"(?<![\w$.])" + re.escape(var) + r"\s*[!?]?\s*\.\s*([A-Za-z_$][\w$]*)", body):
        if m.group(1) not in _JS_BUILTINS:
            out.add(m.group(1))
    for m in re.finditer(r"(?<![\w$.])" + re.escape(var) + r"\s*\[\s*['\"]([\w$]+)['\"]\s*\]", body):
        out.add(m.group(1))
    return out


def _callback_reads(text: str, i: int) -> tuple:
    """Reads in the first callback argument starting at text[i] (subscribe / then).
    (fields:set, traced:bool)."""
    seg_end = _close(text, i - 1) if i > 0 and text[i - 1] == "(" else min(len(text), i + 4000)
    seg = text[i:seg_end]
    m = re.match(r"\s*(?:\{\s*next\s*:\s*)?(?:async\s*)?\(\s*\{([^}]*)\}\s*(?::[^)]*)?\)\s*=>", seg)
    if m:    # destructuring ({ a, b }) =>
        return {x.split(":")[0].strip() for x in m.group(1).split(",") if x.strip()}, True
    m = re.match(r"\s*(?:\{\s*next\s*:\s*)?(?:async\s*)?(?:\(\s*([A-Za-z_$][\w$]*)\s*(?::[^)]*)?\)|"
                 r"([A-Za-z_$][\w$]*))\s*=>", seg)
    if m:
        var = m.group(1) or m.group(2)
        return _reads_of(var, seg[m.end():]), True
    return set(), False


def usage_reads(texts: dict, method_name: str) -> tuple:
    """Fields read off the answer of <x>.<method_name>(...) at its call sites.
    (fields:set, traced_sites:int, sites:int)."""
    fields, traced, sites = set(), 0, 0
    if not method_name:
        return fields, 0, 0
    rx = re.compile(r"\.\s*" + re.escape(method_name) + r"\s*\(")
    for _fp, t in texts.items():
        for m in rx.finditer(t):
            sites += 1
            j = _close(t, m.end() - 1)
            k = j
            for _ in range(6):    # .pipe(...) is skipped; .subscribe( / .then( carry the reads
                mm = re.match(r"\s*\.\s*(pipe|subscribe|then)\s*\(", t[k:])
                if not mm:
                    break
                if mm.group(1) == "pipe":
                    k = _close(t, k + mm.end() - 1)
                    continue
                got, ok = _callback_reads(t, k + mm.end())
                if ok:
                    fields |= got
                    traced += 1
                break
            line_start = t.rfind("\n", 0, m.start()) + 1
            head = t[line_start:m.start()]
            am = re.search(r"(?:const|let|var)\s+([A-Za-z_$][\w$]*)\s*(?::[^=]+)?=\s*await\s+", head)
            if am:    # const r = await firstValueFrom(this.svc.m(...)) / await this.svc.m(...)
                rest = t[j:j + 3000]
                stop = _METHOD_DEF_RX.search(rest)
                fields |= _reads_of(am.group(1), rest[:stop.start()] if stop else rest)
                traced += 1
    return fields, traced, sites


def fields_for_call(diff_files: dict, method: str, path: str) -> Optional[dict]:
    """{"fields": set, "source": "reads"|"interface", "where": str, "call": str} for the
    consumer call of (method, path); None = UNKNOWN (never a violation)."""
    try:
        texts = _ts_texts(diff_files)
        if not texts:
            return None
        call = find_call(texts, method, path)
        if not call:
            return None
        where = f"{call['file']}:{call['line']}"
        name, ret = _enclosing_method(texts[call["file"]], call["pos"])
        reads, _traced, _sites = usage_reads(texts, name) if name else (set(), 0, 0)
        reads = {f for f in reads if f.lower() not in _IGNORE}
        if reads:
            return {"fields": reads, "source": "reads", "where": where, "call": name}
        tname, is_list = _unwrap_type(call.get("generic") or ret)
        if tname and not is_list:
            iface = interface_fields(texts, tname)
            if iface and iface["required"]:
                req = {f for f in iface["required"] if f.lower() not in _IGNORE}
                return {"fields": req, "source": "interface", "where": iface["where"],
                        "call": name, "type": tname}
        return None
    except Exception as e:  # noqa: BLE001
        _log.debug("call_fields.failed", error=type(e).__name__)
        return None



# -- producer side (C#): the fields ONE action returns ---------------------------
# The same union bug on the producer side: dto_guard.producer_response_fields collects
# every Ok(new { ... }) of the whole C# diff, so an action was judged by the fields
# OTHER actions return. Per action: the [HttpVerb("template")] whose route reaches the
# contract path, the anonymous objects built inside THAT action's body.
_CS_ACTION_RX = re.compile(r"\[\s*Http(Get|Post|Put|Delete|Patch)\s*(?:\(\s*\"([^\"]*)\"[^)]*\))?\s*\]")
_CS_CLASS_ROUTE_RX = re.compile(r"\[\s*Route\s*\(\s*\"([^\"]*)\"\s*\)\s*\][^{;]*?\bclass\s+(\w+)")


def _cs_texts(diff_files: dict) -> dict:
    return {str(p): _added(d) for p, d in (diff_files or {}).items()
            if str(p).endswith(".cs") and isinstance(d, str) and len(d) <= 400_000}


# sq-advisor-migration 2026-11-18: GET /api/advisor/sessions was reported as "missing
# draftStatus" although the action returns Ok(result) of a named DTO that HAS draftStatus —
# the only anonymous object in the body was the EF projection `.Select(s => new { s.Id,
# s.title, s.updatedAt })`, an intermediate query shape, not the answer. What the action
# ANSWERS = the objects in a response position (inside Ok(...)/Created(...)/Json(...), or
# assigned to a variable that is passed to one); a named type declared in the diff counts
# with its serialized property names ([JsonPropertyName]/[JsonProperty] or camelCase).
# No object in a response position -> the old rule (every anonymous object of the body).
_CS_RESP_CALL_RX = re.compile(r"\b(Ok|Created|CreatedAtAction|CreatedAtRoute|Accepted|AcceptedAtAction|Json|JsonResult"
                              r"|ObjectResult)\s*\(")
_CS_NEW_NAMED_RX = re.compile(r"\bnew\s+([A-Z]\w*)\s*(?:\(\s*\))?\s*\{")
_CS_PROP_RX = re.compile(r"\bpublic\s+(?!class\b|record\b|static\b|const\b)[\w<>\[\],.?\s]+?\s+([A-Za-z_]\w*)\s*\{\s*get\b")
_CS_JSON_NAME_RX = re.compile(r"\[\s*(?:System\.Text\.Json\.Serialization\.)?(?:Newtonsoft\.Json\.)?"
                              r"(?:JsonPropertyName|JsonProperty)\s*\(\s*(?:PropertyName\s*=\s*)?\"([^\"]+)\"")


def _cs_dto_on() -> bool:
    return True


def cs_class_fields(texts: dict, name: str) -> Optional[set]:
    """Serialized top-level property names of the C# class/record `name` declared in the diff
    ([JsonPropertyName("x")] / [JsonProperty("x")] wins, else camelCase). None = not declared here."""
    rx = re.compile(r"\b(?:class|record)\s+" + re.escape(name) + r"\b[^{;]*\{")
    for t in (texts or {}).values():
        m = rx.search(t)
        if not m:
            continue
        b = m.end() - 1
        body = t[b + 1:_close(t, b) - 1]
        out, prev = set(), 0
        for pm in _CS_PROP_RX.finditer(body):
            # attributes between the previous member and this one belong to this property
            seg = body[prev:pm.start()]
            jn = _CS_JSON_NAME_RX.findall(seg)
            nm = jn[-1] if jn else pm.group(1)[:1].lower() + pm.group(1)[1:]
            out.add(nm)
            e = body.find("}", pm.end())
            prev = e + 1 if e >= 0 else pm.end()
        return out
    return None


def _response_spans(body: str) -> list:
    """[(start, end)] of the argument lists of Ok(...)/Created(...)/Json(...) in an action body."""
    spans = []
    for m in _CS_RESP_CALL_RX.finditer(body):
        o = m.end() - 1
        spans.append((o, _close(body, o)))
    return spans


def _response_vars(body: str, spans: list) -> set:
    """Plain identifiers passed straight to a response call: Ok(result) -> {"result"}."""
    out = set()
    for s, e in spans:
        arg = body[s + 1:e - 1].strip()
        if re.fullmatch(r"[A-Za-z_]\w*", arg):
            out.add(arg)
    return out


def _in_response(body: str, pos: int, spans: list, rvars: set) -> bool:
    if any(s < pos < e for s, e in spans):
        return True
    if not rvars:
        return False
    st = max(body.rfind(";", 0, pos), body.rfind("{\n", 0, pos))
    m = re.match(r"\s*(?:var|[\w<>\[\],.?]+)\s+([A-Za-z_]\w*)\s*=(?!=)", body[st + 1:pos])
    return bool(m and m.group(1) in rvars)


def _action_answer_fields(texts: dict, body: str) -> Optional[set]:
    """Fields of the objects in a response position of ONE action body; None = none found."""
    from v2.contracts.dto_guard import _cs_members  # noqa: PLC0415
    spans = _response_spans(body)
    rvars = _response_vars(body, spans)
    fields: set = set()
    found = False
    for nm in re.finditer(r"\bnew\s*\{", body):
        if _in_response(body, nm.start(), spans, rvars):
            found = True
            blk = body[nm.end():_close(body, nm.end() - 1) - 1]
            fields |= {f[:1].lower() + f[1:] for f in _cs_members(blk) if f.lower() not in _IGNORE}
    for nm in _CS_NEW_NAMED_RX.finditer(body):
        if not _in_response(body, nm.start(), spans, rvars):
            continue
        cls = cs_class_fields(texts, nm.group(1))
        if cls is None:
            continue
        found = True
        fields |= {f for f in cls if f.lower() not in _IGNORE}
    return fields if found and fields else None


def producer_fields_for(diff_files: dict, method: str, path: str) -> Optional[dict]:
    """{"fields", "where", "action"} — members of the objects the C# action serving
    (method, path) ANSWERS with: anonymous objects or named DTOs declared in the diff, in a
    response position; else every anonymous object of the body.
    None = UNKNOWN (no single matching action, or nothing readable)."""
    try:
        want = (method or "").strip().lower()
        hits = []
        for fp, t in _cs_texts(diff_files).items():
            croute = ""
            cm = _CS_CLASS_ROUTE_RX.search(t)
            if cm:
                croute = cm.group(1).replace("[controller]", cm.group(2).replace("Controller", "").lower())
            for m in _CS_ACTION_RX.finditer(t):
                if m.group(1).lower() != want:
                    continue
                tmpl = m.group(2) or ""
                full = tmpl if tmpl.startswith("/") or not croute else (croute.rstrip("/") + "/" + tmpl).rstrip("/")
                full = re.sub(r"\{(\w+)(?::[^}]*)?\}", r"{\1}", full)
                sc = path_matches("/" + full.lstrip("/"), not cm, path) or path_matches(
                    "/" + tmpl.lstrip("/"), True, path)
                if sc <= 0:
                    continue
                b = t.find("{", m.end())
                if b < 0:
                    continue
                body = t[b:_close(t, b)]
                hits.append((sc, fp, _line(t, m.start()), body))
        if not hits:
            return None
        hits.sort(key=lambda h: -h[0])
        if len(hits) > 1 and hits[0][0] == hits[1][0]:
            return None
        _sc, fp, line, body = hits[0]
        if _cs_dto_on():
            ans = _action_answer_fields(_cs_texts(diff_files), body)
            if ans:
                return {"fields": ans, "where": f"{fp}:{line}"}
        from v2.contracts.dto_guard import _cs_members  # noqa: PLC0415
        fields: set = set()
        for nm in re.finditer(r"\bnew\s*\{", body):
            blk = body[nm.end():_close(body, nm.end() - 1) - 1]
            fields |= {f for f in _cs_members(blk) if f.lower() not in _IGNORE}
        if not fields:
            return None
        return {"fields": {f[:1].lower() + f[1:] for f in fields}, "where": f"{fp}:{line}"}
    except Exception as e:  # noqa: BLE001
        _log.debug("call_fields.producer_failed", error=type(e).__name__)
        return None


__all__ = ["cs_class_fields", "enabled", "fields_for_call", "producer_fields_for", "find_call", "interface_fields", "path_matches",
           "url_tail", "usage_reads"]
