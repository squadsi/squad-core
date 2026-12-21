"""v2/runtime_diag/mock_contract.py — route-faithful API mock for a runtime repro.

Every response the sandboxed front receives comes from ONE of (in priority):
  1. a customer-provided HAR / response sample (exact status + body),
  2. the back end's REAL contract: the controller route that serves the call and
     the DTO its action returns (ASP.NET Core: [Route]/[HttpX] templates, the
     Ok(x) expression → the service method's declared return type → the class
     properties; serializer naming policy honoured),
  3. the shape the front itself reads (properties accessed on the response),
  4. otherwise nothing: an unknown route answers like the real framework (404).

Sample values are deterministic and NON-EMPTY (counts 3, ids 1, durations 3600 …)
so "data present" vs "data empty" is a property of the scenario, never luck.
Every route records where its body came from (source) — the evidence says so.
"""
from __future__ import annotations

import json
import os
import re
from typing import Optional

from observability.logging import get_logger  # noqa: E402
from v2.runtime_diag.ui_tree import _consts, http_calls_in

_log = get_logger("squadcode.runtime_diag.mock_contract")

_SKIP = re.compile(r"(^|/)(bin|obj|Migrations?|node_modules|\.git|[Tt]ests?)(/|$)")
_PRIM_NUM = {"int", "long", "short", "byte", "uint", "ulong", "decimal", "double", "float", "Int32",
             "Int64", "Decimal", "Double", "Single"}


def _read(p: str) -> str:
    try:
        with open(p, encoding="utf-8", errors="replace") as f:
            return f.read()
    except OSError:
        _log.debug("runtime_diag.swallowed", where="mock_contract.py:34")
        return ""


def _cs_files(root: str, limit_bytes: int = 1_500_000) -> list:
    out = []
    for dp, dns, fns in os.walk(root):
        rel = os.path.relpath(dp, root)
        dns[:] = [d for d in dns if not _SKIP.search(os.path.join(rel, d) + "/")]
        for f in fns:
            if f.endswith(".cs") and not f.endswith((".Designer.cs", ".g.cs")):
                p = os.path.join(dp, f)
                try:
                    if os.path.getsize(p) <= limit_bytes:
                        out.append(p)
                except OSError:
                    _log.debug("runtime_diag.swallowed", where="mock_contract.py:49")
                    continue
    return sorted(out)


def _segs(path: str) -> list:
    return [s for s in re.sub(r"\?.*$", "", path or "").strip("/").split("/") if s]


def _is_param(s: str) -> bool:
    return s.startswith(("{", ":")) or s == "*"


def paths_match(front: str, back: str) -> bool:
    a, b = _segs(front), _segs(back)
    if len(a) != len(b) or not a:
        return False
    for x, y in zip(a, b):
        if _is_param(x) or _is_param(y):
            continue
        if x.lower() != y.lower():
            return False
    return True


# ── ASP.NET Core contract ───────────────────────────────────────────────────

class DotnetContract:
    """Controllers → routes → action → DTO → sample JSON."""

    _HTTP_ATTR = re.compile(r"\[\s*Http(Get|Post|Put|Patch|Delete)\s*(?:\(\s*\"([^\"]*)\"[^)]*\))?\s*\]")
    _CLASS = re.compile(r"\b(?:public|internal)\s+(?:sealed\s+|partial\s+|abstract\s+)*(?:class|record)\s+"
                        r"([A-Za-z_]\w*)(?:<[^>]*>)?\s*(?:\(([^)]*)\))?\s*(?::\s*([^{\n]+))?")
    _PROP = re.compile(r"\bpublic\s+(?:virtual\s+|override\s+|required\s+|new\s+)*([\w<>\[\],.? ]+?)\s+"
                       r"([A-Za-z_]\w*)\s*\{\s*get")
    _METHOD_DECL = re.compile(r"\b(?:Task|ValueTask)\s*<\s*([\w<>\[\],.? ]+?)\s*>\s+([A-Za-z_]\w*)\s*\(|"
                              r"\b(?:public|internal)\s+(?:static\s+|virtual\s+|async\s+)*"
                              r"([\w<>\[\],.?]+)\s+([A-Za-z_]\w*)\s*\(")

    def __init__(self, root: str):
        self.root = root
        self.files = _cs_files(root)
        self.classes: dict = {}      # name -> (props [(type,name)], base)
        self.methods: dict = {}      # name -> return type
        self.routes: list = []
        self.naming = "camel"
        self._scan()

    def _scan(self) -> None:
        for p in self.files:
            t = _read(p)
            if re.search(r"DefaultContractResolver\s*\(\s*\)|PropertyNamingPolicy\s*=\s*null", t) and \
                    "CamelCase" not in t:
                self.naming = "as_declared"
            for m in self._CLASS.finditer(t):
                name = m.group(1)
                o = t.find("{", m.end())
                if o < 0:
                    continue
                body = self._block(t, o)
                props = [(pm.group(1).strip(), pm.group(2)) for pm in self._PROP.finditer(body)
                         if " class " not in body[:pm.start()][-200:]]
                if m.group(2):   # positional record
                    for prm in m.group(2).split(","):
                        bits = prm.strip().split()
                        if len(bits) >= 2:
                            props.append((" ".join(bits[:-1]), bits[-1]))
                base = (m.group(3) or "").split(",")[0].strip().split("<")[0]
                self.classes.setdefault(name, (props, base))
            for m in self._METHOD_DECL.finditer(t):
                rtype = m.group(1) or m.group(3)
                mname = m.group(2) or m.group(4)
                if rtype and mname and rtype not in ("class", "new", "return", "await", "void"):
                    rt = rtype.strip()
                    cur = self.methods.get(mname)
                    if cur is None or (re.search(r"ActionResult|IActionResult", cur)
                                       and not re.search(r"ActionResult|IActionResult", rt)):
                        self.methods[mname] = rt
            if re.search(r"\[ApiController\]|:\s*(?:Controller|ControllerBase)\b", t):
                self._routes_in(p, t)

    @staticmethod
    def _block(t: str, o: int) -> str:
        depth, j = 0, o
        while j < len(t):
            if t[j] == "{":
                depth += 1
            elif t[j] == "}":
                depth -= 1
                if depth == 0:
                    return t[o:j + 1]
            j += 1
        return t[o:]

    def _routes_in(self, file: str, t: str) -> None:
        for cm in re.finditer(r"((?:\[[^\]]+\]\s*)*)public\s+(?:sealed\s+|partial\s+)*class\s+(\w+)\s*:[^{]*\{", t):
            attrs, cname = cm.group(1), cm.group(2)
            rm = re.search(r"\[\s*Route\s*\(\s*\"([^\"]*)\"", attrs)
            prefix = (rm.group(1) if rm else "").replace("[controller]", re.sub(r"Controller$", "", cname))
            body = self._block(t, cm.end() - 1)
            base_off = cm.end() - 1
            for am in re.finditer(r"((?:\[[^\]]*\]\s*)+)public\s+(?:async\s+)?(?:virtual\s+)?([\w<>\[\],.? ]+?)\s+"
                                  r"(\w+)\s*\(", body):
                hm = self._HTTP_ATTR.search(am.group(1))
                if not hm:
                    continue
                method = hm.group(1).upper()
                tmpl = hm.group(2) or ""
                rm2 = re.search(r"\[\s*Route\s*\(\s*\"([^\"]*)\"", am.group(1))
                if rm2 and not tmpl:
                    tmpl = rm2.group(1)
                tmpl = tmpl.replace("[action]", am.group(3))
                full = tmpl[1:] if tmpl.startswith(("/", "~/")) else "/".join(x for x in (prefix, tmpl) if x)
                full = "/" + re.sub(r"\{([^}:?]+)[^}]*\}", r"{\1}", full.lstrip("~/").strip("/"))
                ab = self._block(body, body.find("{", am.end()))
                self.routes.append({"method": method, "path": full, "action": am.group(3),
                                    "declared": am.group(2).strip(), "body": ab,
                                    "file": os.path.relpath(file, self.root),
                                    "line": t.count("\n", 0, base_off + am.start()) + 1})

    # types
    def _name(self, n: str) -> str:
        if self.naming == "as_declared":
            return n
        return n[:1].lower() + n[1:] if n else n

    def sample(self, typ: str, depth: int = 0, field_name: str = "") -> object:
        t = re.sub(r"\s+", "", typ or "").rstrip("?")
        inner = re.match(r"^(?:Task|ValueTask|ActionResult|IActionResult)<(.+)>$", t)
        if inner:
            return self.sample(inner.group(1), depth, field_name)
        m = re.match(r"^(?:List|IList|IEnumerable|ICollection|IReadOnlyList|IReadOnlyCollection|HashSet|"
                     r"IQueryable|Collection)<(.+)>$", t) or re.match(r"^(.+)\[\]$", t)
        if m:
            if depth > 3:
                return []
            # two items near the top (lists render), one deeper (keeps big object graphs small)
            return [self.sample(m.group(1), depth + 1, field_name) for _ in range(2 if depth < 2 else 1)]
        m = re.match(r"^(?:Dictionary|IDictionary|IReadOnlyDictionary)<([^,]+),(.+)>$", t)
        if m:
            return {"key1": self.sample(m.group(2), depth + 1)}
        base = t.split(".")[-1]
        fl = field_name.lower()
        if base in _PRIM_NUM:
            if fl in ("id",) or fl.endswith("id"):
                return 1
            if re.search(r"duration|seconds|time|length", fl):
                return 3600
            return 3
        if base in ("string", "String"):
            if re.search(r"jwt|^token$|accesstoken|access_token", fl):
                from v2.runtime_diag.session_seed import jwt  # noqa: PLC0415
                return jwt()
            if re.search(r"date|time", fl):
                return "2026-01-15T10:00:00Z"
            if re.search(r"type|kind", fl):
                return "type" + str(depth + 1)
            return (field_name or "value") + " 1"
        if base in ("bool", "Boolean"):
            return True
        if base in ("DateTime", "DateTimeOffset", "DateOnly"):
            return "2026-01-15T10:00:00Z"
        if base in ("Guid",):
            return "00000000-0000-0000-0000-000000000001"
        if base in ("object", "dynamic", "JObject", "JToken", "IActionResult", "ActionResult"):
            return {}
        if base in self.classes and depth <= 4:
            props, parent = self.classes[base]
            out = {}
            if parent and parent in self.classes and parent != base:
                pv = self.sample(parent, depth + 1)
                if isinstance(pv, dict):
                    out.update(pv)
            for pt, pn in props:
                out[self._name(pn)] = self.sample(pt, depth + 1, pn)
            return out
        return 1 if re.match(r"^[A-Z]\w*$", base) and base.endswith(("Type", "Status", "Enum", "Kind")) else {}

    def response_for(self, route: dict) -> tuple:
        """(body, source) for one action: declared generic result, Ok(x) var's
        service method return type, Ok(new T{…}), anonymous object keys."""
        decl = route["declared"]
        m = re.match(r"^(?:Task<)?\s*ActionResult<(.+)>>?$", re.sub(r"\s+", "", decl))
        if m:
            return self.sample(m.group(1)), "dto:" + m.group(1)
        if not re.search(r"IActionResult|ActionResult|JsonResult", decl):
            return self.sample(decl), "dto:" + decl
        body = route["body"]
        om = re.search(r"\b(?:Ok|Json)\s*\(\s*([^;]+?)\s*\)\s*;", body)
        if not om:
            return None, ""
        expr = om.group(1).strip()
        nm = re.match(r"^new\s+([A-Z]\w*)\s*[({]", expr)
        if nm:
            return self.sample(nm.group(1)), "dto:" + nm.group(1)
        if expr.startswith("new"):
            keys = re.findall(r"([A-Za-z_]\w*)\s*=", expr)
            return {self._name(k): 3 for k in keys}, "anonymous"
        var = re.match(r"^([A-Za-z_]\w*)$", expr)
        if var:
            am = re.search(r"\b%s\s*=\s*(?:await\s+)?[\w.]+\.(\w+)\s*(?:<[^>]*>)?\(" % re.escape(var.group(1)), body)
            if am and am.group(1) in self.methods:
                rt = self.methods[am.group(1)]
                return self.sample(rt), "dto:" + rt + " (via " + am.group(1) + ")"
            tm = re.search(r"\b([A-Z][\w<>]*)\s+%s\s*=" % re.escape(var.group(1)), body)
            if tm:
                return self.sample(tm.group(1)), "dto:" + tm.group(1)
        cm = re.match(r"^(?:await\s+)?[\w.]+\.(\w+)\s*\(", expr)
        if cm and cm.group(1) in self.methods:
            rt = self.methods[cm.group(1)]
            return self.sample(rt), "dto:" + rt + " (via " + cm.group(1) + ")"
        return None, ""

    def find(self, method: str, path: str) -> Optional[dict]:
        hits = [r for r in self.routes if r["method"] == method.upper() and paths_match(path, r["path"])]
        if not hits:
            return None
        hits.sort(key=lambda r: sum(1 for s in _segs(r["path"]) if not _is_param(s)), reverse=True)
        return hits[0]


# ── front-only shape inference ─────────────────────────────────────────────

def front_shape(component_text: str) -> dict:
    """Properties the front READS off a response variable (res.a.b, data.items[0].x)."""
    out: dict = {}
    for m in re.finditer(r"\b(?:res|resp|response|data|result|r)\s*((?:\??\.\w+)+)", component_text or ""):
        cur = out
        parts = [p for p in re.split(r"\??\.", m.group(1)) if p]
        for i, p in enumerate(parts):
            if p in ("subscribe", "pipe", "then", "map", "length", "toString"):
                break
            if i == len(parts) - 1:
                cur.setdefault(p, 3)
            else:
                nxt = cur.setdefault(p, {})
                if not isinstance(nxt, dict):
                    break
                cur = nxt
    return out


# ── HAR / samples ──────────────────────────────────────────────────────────

def from_har(har_text: str) -> list:
    """[{method, path, status, body, source:'har'}] from a HAR file's text."""
    try:
        har = json.loads(har_text)
    except ValueError:
        _log.debug("runtime_diag.swallowed", where="mock_contract.py:296")
        return []
    out = []
    for e in ((har.get("log") or {}).get("entries") or []):
        req, res = e.get("request") or {}, e.get("response") or {}
        url = str(req.get("url") or "")
        path = re.sub(r"^https?://[^/]+", "", url).split("?")[0]
        mime = str(((res.get("content") or {}).get("mimeType")) or "")
        if "json" not in mime and not path.startswith("/api"):
            continue
        txt = (res.get("content") or {}).get("text") or ""
        try:
            body = json.loads(txt) if txt else None
        except ValueError:
            _log.debug("runtime_diag.swallowed", where="mock_contract.py:309")
            body = txt
        out.append({"method": str(req.get("method") or "GET").upper(), "path": path,
                    "status": int(res.get("status") or 200), "body": body, "source": "har"})
    return out


# ── the mock table ─────────────────────────────────────────────────────────

def front_calls(front_root: str) -> list:
    """Every HTTP call the front's source declares (all services/components)."""
    src = os.path.join(front_root, "src") if os.path.isdir(os.path.join(front_root, "src")) else front_root
    out, seen = [], set()
    for dp, dns, fns in os.walk(src):
        dns[:] = [d for d in dns if d not in ("node_modules", "dist", "assets", "environments")]
        for f in fns:
            if not f.endswith((".ts", ".tsx", ".js", ".jsx", ".vue")) or re.search(r"\.(spec|test)\.", f):
                continue
            p = os.path.join(dp, f)
            t = _read(p)
            if not re.search(r"\.(get|post|put|patch|delete)\s*[<(]|fetch\s*\(", t):
                continue
            for c in http_calls_in(t, _consts(t)):
                k = (c["method"], c["path"].lower())
                if k not in seen:
                    seen.add(k)
                    out.append({**c, "file": os.path.relpath(p, front_root)})
    return out


def build_mock(front_root: str, back_root: Optional[str], *, har: str = "", samples: Optional[list] = None,
               latency_ms: int = 800, target_calls: Optional[list] = None) -> dict:
    """{routes:[{method,path,status,body,delay_ms,source}], unresolved:[…], backend:{…}}."""
    routes, unresolved = [], []
    provided = (from_har(har) if har else []) + [dict(s, source=s.get("source") or "sample")
                                                  for s in (samples or [])]
    contract = DotnetContract(back_root) if back_root and _cs_files(back_root)[:1] else None
    calls = front_calls(front_root)
    for t in target_calls or []:
        if not any(c["method"] == t["method"] and c["path"].lower() == t["path"].lower() for c in calls):
            calls.append(t)
    done = set()
    for p in provided:
        routes.append({"method": p["method"], "path": p["path"], "status": int(p.get("status") or 200),
                       "body": p.get("body"), "delay_ms": latency_ms, "source": p["source"]})
        done.add((p["method"], tuple(s.lower() for s in _segs(p["path"]))))
    for c in calls:
        key = (c["method"], tuple(s.lower() for s in _segs(c["path"])))
        if key in done or any(c["method"] == r["method"] and paths_match(c["path"], r["path"]) for r in routes):
            continue
        done.add(key)
        hit = contract.find(c["method"], c["path"]) if contract else None
        if hit:
            body, src = contract.response_for(hit)
            if body is not None and len(json.dumps(body, default=str)) > 20_000:
                body, src = _trim(body), (src or "") + " (trimmed)"
            if body is None and c["method"] == "GET":
                unresolved.append({"call": c, "route": hit["path"], "why": "return type not resolvable"})
                body, src = {}, "default"
            routes.append({"method": c["method"], "path": hit["path"], "status": 200,
                           "body": body if body is not None else {"success": True},
                           "delay_ms": latency_ms,
                           "source": f"{src or 'default'} @ {hit['file']}:{hit['line']} ({hit['action']})"})
        elif not contract:
            routes.append({"method": c["method"], "path": c["path"], "status": 200,
                           "body": {} if c["method"] == "GET" else {"success": True},
                           "delay_ms": latency_ms, "source": "front-call (no back end checked out)"})
        else:
            unresolved.append({"call": c, "route": None, "why": "no back-end route serves this call"})
    return {"routes": routes, "unresolved": unresolved[:60],
            "backend": {"kind": "dotnet" if contract else "", "routes": len(contract.routes) if contract else 0,
                        "naming": contract.naming if contract else ""}}


def _trim(body: object, depth: int = 0) -> object:
    """Keep a huge synthesized body renderable but small: ≤ 3 levels, 2 list items."""
    if isinstance(body, dict):
        return {k: (_trim(v, depth + 1) if depth < 3 else None) for k, v in list(body.items())[:40]}
    if isinstance(body, list):
        return [_trim(v, depth + 1) for v in body[:2]] if depth < 3 else []
    return body


def is_empty_body(body: object) -> bool:
    """True for 'no data' payloads: null, [], {}, or objects whose every leaf is
    empty / zero / false."""
    if body in (None, "", [], {}):
        return True
    if isinstance(body, list):
        return all(is_empty_body(x) for x in body)
    if isinstance(body, dict):
        return all(is_empty_body(v) or v in (0, 0.0, False) for v in body.values())
    return False


__all__ = ["build_mock", "DotnetContract", "front_calls", "front_shape", "from_har", "paths_match",
           "is_empty_body"]
