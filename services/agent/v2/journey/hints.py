"""v2/journey/hints.py — request-body fields + answers a Node / Python route's CODE reads and returns
(sq-e2e-followalong, 2026-11-18). C# has them in run.body_fields / route_hints; this module gives the
same two hints for the other stacks the journey derivation meets:

  Node:   Express / Koa-style routers (req.body, destructuring, zod schemas parsed from req.body),
          NestJS (@Body() dto: T → class T's properties, class-validator decorators or not),
          Next.js API routes (pages/api: req.body; app/**/route.ts: await req.json()).
  Python: FastAPI (a Pydantic BaseModel parameter; Field(alias=…) wins), Flask (request.json /
          get_json() / form keys), Django REST (serializer_class / XSerializer(data=request.data):
          its declared fields or Meta.fields).

Answers: res.status(404).json({ message: "x" }), NextResponse.json({ error: "x" }, { status: 400 }),
throw new NotFoundException("x"), raise HTTPException(status_code=404, detail="x"),
return jsonify(message="x"), 404 / abort(404, "x"), Response({"detail": "x"}, status=…).
Each answer is {"status", "says"?, "field"?} — field = the JSON key holding the text, so a journey can
expect "$.<field>": ["<says>"] for the branch it tests.

PURE / stdlib only (ships to CodeBuild with the rest of v2/journey). Unknown → nothing (never a guess).
"""
from __future__ import annotations

import os
import re
import sys
from typing import Optional

NODE_EXT = (".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs")
PY_EXT = (".py",)
_SKIP_DIRS = {"node_modules", ".git", "dist", "build", ".next", "out", "coverage", "__pycache__", ".venv", "venv",
              "env", "site-packages", "migrations", "bin", "obj", "wwwroot"}
_IDENT = r"[A-Za-z_$][\w$]*"
_Q = "['\"`]"


def debug(msg: str) -> None:
    sys.stderr.write("hints: %s\n" % msg)


def source_texts(root: str, exts: tuple = NODE_EXT + PY_EXT, limit: int = 6000) -> dict:
    """{relpath: text} of the Node / Python sources under root (tests, builds, deps skipped)."""
    out: dict = {}
    if not root or not os.path.isdir(root):
        return out
    for dp, dns, fns in os.walk(root):
        dns[:] = [d for d in dns if d not in _SKIP_DIRS and not d.startswith(".")]
        for f in fns:
            if not f.endswith(exts) or re.search(r"(\.(spec|test)\.|^test_|_test\.py$|\.d\.ts$|\.min\.js$)", f):
                continue
            p = os.path.join(dp, f)
            try:
                with open(p, encoding="utf-8", errors="replace") as fh:
                    out[os.path.relpath(p, root).replace(os.sep, "/")] = fh.read(300_000)
            except OSError:
                debug("ignored %s (hints.py:source_texts)" % sys.exc_info()[0].__name__)
                continue
            if len(out) >= limit:
                return out
    return out


# ── locating the handler of a route in its file ─────────────────────────────
_REG_RX = re.compile(
    r"(?:\b(?:router|app|api|route|routes|server|r|bp|blueprint|\w+Router|\w+_bp)\s*\.\s*(?:get|post|put|patch|delete|all|route|api_route)\s*\("
    r"|@\s*(?:Get|Post|Put|Patch|Delete|All)\s*\("
    r"|@\s*\w+\s*\.\s*(?:get|post|put|patch|delete|route|api_route)\s*\("
    r"|\bexport\s+(?:async\s+)?function\s+(?:GET|POST|PUT|PATCH|DELETE)\b"
    r"|\bexport\s+const\s+(?:GET|POST|PUT|PATCH|DELETE)\s*="
    r"|\b(?:re_)?path\s*\()")


def _last_literal(path: str) -> str:
    segs = [s for s in str(path or "").split("?")[0].strip("/").split("/")
            if s and not s.startswith(("{", ":", "<", "[")) and s != "*"]
    return segs[-1] if segs else ""


def _method_near(t: str, i: int, method: str) -> bool:
    m = method.upper()
    if m in ("ANY", ""):
        return True
    win = t[max(0, i - 220):i + 260]
    return bool(re.search(r"(?i)(\.|@)\s*" + m.lower() + r"\s*\(", win) or re.search("['\"]" + m + "['\"]", win)
                or re.search(r"\bfunction\s+" + m + r"\b|\bconst\s+" + m + r"\s*=", win))


def _block_after(t: str, i: int, cap: int = 6000) -> str:
    """The text from i to the next route registration (or cap chars)."""
    nxt = _REG_RX.search(t, i + 30)
    j = nxt.start() if nxt else i + cap
    return t[i:min(j, i + cap)]


def _is_next_route(file: str) -> bool:
    return bool(re.search(r"(^|/)app/(.*/)?route\.(t|j)sx?$", file or "") or re.search(r"(^|/)pages/api/", file or ""))


def handler_text(texts: dict, file: str, method: str, path: str) -> str:
    """The route's handler code: the registration in its file + the function / class it names
    (a controller method, a Django view class …) when the handler lives elsewhere."""
    file = str(file or "").replace(os.sep, "/")
    t = texts.get(file) or ""
    if not t:
        return ""
    method = str(method or "").upper()
    if _is_next_route(file):
        # Next.js: the file IS the route; app router: the exported verb function
        m = re.search(r"\bexport\s+(?:async\s+)?function\s+" + method + r"\b|\bexport\s+const\s+" + method + r"\s*=", t)
        start = m.start() if m else 0
        return t[start:start + 8000]
    lit = _last_literal(path)
    cands = []
    if lit:
        cands = [m.start() for m in re.finditer(_Q + r"/?(?:[^'\"`\n]*/)?" + re.escape(lit) + r"/?" + _Q, t)]
    else:     # the route is the root of its router / controller: '/' or ''
        cands = [m.start() for m in re.finditer(r"\(\s*" + _Q + r"/?" + _Q, t)]
    start = next((c for c in cands if _method_near(t, c, method)), -1)
    if start < 0:
        # Django: path("orders/", views.OrderView.as_view()) carries no verb — the view's def post() does
        start = next((c for c in cands if method in ("ANY", "")
                      or re.search(r"\b(?:re_)?path\s*\(\s*r?$|\burl\s*\(\s*r?$", t[max(0, c - 40):c])), -1)
    if start < 0:
        # a decorator without a path (@Post()) on a controller whose prefix is the path
        m = re.search(r"@\s*" + method.capitalize() + r"\s*\(\s*\)", t)
        if not m:
            return ""
        start = m.start()
    block = _block_after(t, start)
    # the handler named on the registration line: views.OrderView.as_view(), controller.create, login)
    first = block.split("\n", 1)[0]
    ref = re.search(r"(\w+)\s*\.as_view\s*\(", first) or re.search(r",\s*(?:\w+\.)*(\w+)\s*\)\s*[;,]?\s*$", first)
    if ref and not re.search(r"=>|\bfunction\b|\bdef\b", first):
        name = ref.group(1)
        rx = re.compile(r"\bclass\s+" + re.escape(name) + r"\b|\bdef\s+" + re.escape(name) + r"\s*\("
                        r"|\bfunction\s+" + re.escape(name) + r"\s*\(|\b(?:const|let|var)\s+" + re.escape(name)
                        + r"\s*=|^\s*(?:async\s+)?" + re.escape(name) + r"\s*\(", re.M)
        for _f, ft in texts.items():
            m = rx.search(ft)
            if m:
                body = ft[m.start():m.start() + 8000]
                if method not in ("ANY", "") and body.lstrip().startswith("class"):
                    mm = re.search(r"\bdef\s+" + method.lower() + r"\s*\(", body)
                    if mm:
                        d0 = re.search(r"\n\s+(?:async\s+)?def\s", body)
                        nxt = re.search(r"\n\s+(?:async\s+)?def\s", body[mm.end():])
                        body = (body[:d0.start()] if d0 else "") + "\n" + body[mm.start():mm.end() + (nxt.start() if nxt else 5000)]
                block += "\n" + body
                break
    return block


# ── body fields ─────────────────────────────────────────────────────────────
def _braced(t: str, i: int, open_ch: str = "{", close_ch: str = "}") -> str:
    """The balanced {...} (or (...)) starting at t[i] == open_ch, inner text."""
    depth = 0
    for k in range(i, min(len(t), i + 20000)):
        if t[k] == open_ch:
            depth += 1
        elif t[k] == close_ch:
            depth -= 1
            if depth == 0:
                return t[i + 1:k]
    return t[i + 1:i + 2000]


def _top_keys(obj_inner: str) -> list:
    """Top-level keys of a JS object literal body ('a: z.string(), b, ...rest' → [a, b])."""
    out, depth, cur = [], 0, ""
    for ch in obj_inner + ",":
        if ch in "{([":
            depth += 1
        elif ch in "})]":
            depth -= 1
        if ch == "," and depth == 0:
            s = re.sub(r"^\s*(//[^\n]*\n|/\*[\s\S]*?\*/)*", "", cur)
            m = re.match(r"\s*(?:['\"]([\w$-]+)['\"]|(" + _IDENT + r"))\s*[:?=]?", s)
            if m and not s.strip().startswith("..."):
                k = m.group(1) or m.group(2)
                if k not in out:
                    out.append(k)
            cur = ""
        else:
            cur += ch
    return out


def _destructured(text: str, source_rx: str) -> list:
    out: list = []
    for m in re.finditer(r"(?:const|let|var)\s*\{", text):
        inner = _braced(text, m.end() - 1)
        tail = text[m.end() + len(inner):m.end() + len(inner) + 120]
        if re.match(r"\s*\}\s*(?::[^=]{0,80})?=\s*(?:await\s+)?" + source_rx, tail):
            for k in _top_keys(re.sub(r":\s*" + _IDENT, "", inner)):
                if k not in out:
                    out.append(k)
    return out


def _zod_keys(texts: dict, name: str) -> list:
    rx = re.compile(r"\b(?:const|let|var)\s+" + re.escape(name) + r"\s*(?::[^=]+)?=\s*z\s*\.\s*object\s*\(\s*\{")
    for t in texts.values():
        m = rx.search(t)
        if m:
            return _top_keys(_braced(t, m.end() - 1))
    return []


def _ts_class_props(texts: dict, name: str) -> list:
    rx = re.compile(r"\b(?:class|interface)\s+" + re.escape(name) + r"\b[^{]*\{")
    for t in texts.values():
        m = rx.search(t)
        if not m:
            continue
        inner = _braced(t, m.end() - 1)
        out: list = []
        depth = 0
        for line in inner.split("\n"):
            if depth == 0:
                pm = re.match(r"\s*(?:@\w+\([^)]*\)\s*)*(?:public\s+|readonly\s+)*(" + _IDENT + r")\s*[!?]?\s*:", line)
                if pm and pm.group(1) != "constructor" and pm.group(1) not in out:
                    out.append(pm.group(1))
            depth += line.count("{") - line.count("}")
        if not out:          # class X extends Base {} / PartialType(Base)
            base = re.search(r"\bextends\s+(?:\w+Type\s*\(\s*)?(\w+)", t[m.start():m.end()])
            if base and base.group(1) != name:
                return _ts_class_props(texts, base.group(1))
        return out
    return []


_PY_NOT_MODEL = {"Request", "Response", "Session", "BackgroundTasks", "UploadFile", "Depends", "AsyncSession",
                 "HTTPException", "Optional", "List", "Dict", "Any", "WebSocket", "HTTPAuthorizationCredentials"}


def _py_class_fields(texts: dict, name: str, _seen: Optional[set] = None) -> list:
    seen = (_seen or set()) | {name}
    rx = re.compile(r"^class\s+" + re.escape(name) + r"\s*(?:\(([^)]*)\))?\s*:\s*\n", re.M)
    for t in texts.values():
        m = rx.search(t)
        if not m:
            continue
        body = t[m.end():]
        stop = re.search(r"^\S", body, re.M)
        body = body[:stop.start()] if stop else body
        out: list = []
        for line in body.split("\n"):
            fm = re.match(r"(?: {4}|\t)(\w+)\s*(:\s*[^=\n]+)?(?:=\s*(.*))?$", line)
            if not fm or fm.group(1) in ("model_config", "Config", "Meta", "objects") or fm.group(1).startswith("_"):
                continue
            rhs = fm.group(3) or ""
            if not (fm.group(2) or re.search(r"\b(serializers|fields|ma)\.\w+Field\b|\bField\s*\(|\bfields\.\w+\(", rhs)):
                continue
            al = re.search(r"alias\s*=\s*['\"]([\w-]+)['\"]", rhs) or re.search(r"data_key\s*=\s*['\"]([\w-]+)['\"]", rhs)
            k = al.group(1) if al else fm.group(1)
            if k not in out:
                out.append(k)
        meta = re.search(r"class\s+Meta\s*:[\s\S]*?\bfields\s*=\s*[\[(]([^\])]*)[\])]", body)
        if meta:
            for x in re.findall(r"['\"](\w+)['\"]", meta.group(1)):
                if x not in out and x != "__all__":
                    out.append(x)
        if not out:          # a subclass without own fields: its base's
            for base in re.findall(r"\w+", m.group(1) or ""):
                if base not in ("BaseModel", "Serializer", "ModelSerializer", "Schema", "object") and base not in seen:
                    out = _py_class_fields(texts, base, seen)
                    if out:
                        break
        return out
    return []


def node_body_fields(texts: dict, file: str, method: str, path: str) -> list:
    h = handler_text(texts, file, method, path)
    if not h:
        return []
    out: list = []

    def add(ks):
        for k in ks:
            if k and k not in out and k not in ("req", "res", "body", "params", "query", "json"):
                out.append(k)
    # NestJS: @Body() dto: CreateDto  /  @Body('field') x
    for m in re.finditer(r"@Body\s*\(\s*(?:new\s+\w+\([^)]*\)\s*)?\)\s*(?:\w+\s*)?:\s*(" + _IDENT + r")", h):
        add(_ts_class_props(texts, m.group(1)) or _zod_keys(texts, m.group(1)))
    add(re.findall(r"@Body\s*\(\s*['\"](\w+)['\"]\s*\)", h))
    # zod: Schema.parse(req.body) / safeParse(await req.json()) / validate(Schema)
    for m in re.finditer(r"(" + _IDENT + r")\s*\.\s*(?:parse|safeParse|parseAsync|safeParseAsync)\s*\(", h):
        add(_zod_keys(texts, m.group(1)))
    for m in re.finditer(r"\b(?:validate|validateBody|validateRequest|zValidator)\s*\(\s*(?:['\"]json['\"]\s*,\s*)?(" + _IDENT + r")", h):
        add(_zod_keys(texts, m.group(1)))
    # Express / pages/api: const { a, b } = req.body; req.body.a; req.body["a"]
    add(_destructured(h, r"(?:req|request|ctx\.request)\s*\.\s*body\b"))
    add(re.findall(r"\b(?:req|request|ctx\.request)\s*\.\s*body\s*(?:\?\.|\.)\s*(" + _IDENT + r")", h))
    add(re.findall(r"\b(?:req|request)\s*\.\s*body\s*\[\s*['\"]([\w$-]+)['\"]\s*\]", h))
    # Next app router: const { a } = await req.json(); const body = await req.json(); body.a
    add(_destructured(h, r"(?:req|request)\s*\.\s*json\s*\(\s*\)"))
    bv = re.search(r"\b(?:const|let|var)\s+(" + _IDENT + r")\s*(?::[^=]+)?=\s*(?:await\s+)?(?:req|request)\s*\.\s*(?:json\s*\(\s*\)|body\b)", h)
    if bv and bv.group(1) not in ("req", "res"):
        v = re.escape(bv.group(1))
        add(re.findall(r"\b" + v + r"\s*(?:\?\.|\.)\s*(" + _IDENT + r")\b(?!\s*\()", h))
        add(_destructured(h, v + r"\b"))
    return out[:20]


def py_body_fields(texts: dict, file: str, method: str, path: str) -> list:
    h = handler_text(texts, file, method, path)
    if not h:
        return []
    out: list = []

    def add(ks):
        for k in ks:
            if k and k not in out:
                out.append(k)
    # FastAPI: def create(item: ItemIn, db: Session = Depends(...))
    for sig in re.finditer(r"\bdef\s+\w+\s*\(", h):
        params = _braced(h, sig.end() - 1, "(", ")")
        for pm in re.finditer(r"(\w+)\s*:\s*(?:Annotated\[\s*)?([A-Z]\w*)", params):
            if pm.group(2) not in _PY_NOT_MODEL:
                add(_py_class_fields(texts, pm.group(2)))
        add(re.findall(r"(\w+)\s*:\s*[\w\[\], ]+=\s*Body\(", params))
        break
    # Django REST: serializer_class = X / XSerializer(data=request.data); marshmallow XSchema().load(...)
    for m in re.finditer(r"\b(\w*Serializer|\w*Schema)\s*\(\s*(?:data\s*=\s*)?request\.(?:data|json|get_json\(\))", h):
        add(_py_class_fields(texts, m.group(1)))
    for m in re.finditer(r"\bserializer_class\s*=\s*(\w+)", h):
        add(_py_class_fields(texts, m.group(1)))
    for m in re.finditer(r"\b(\w+Schema)\s*\(\s*\)\s*\.\s*load\s*\(", h):
        add(_py_class_fields(texts, m.group(1)))
    # Flask / Django: request.json["a"], request.json.get("a"), request.form["a"], request.data.get("a")
    add(re.findall(r"\brequest\s*\.\s*(?:json|form|data|get_json\(\s*[^)]*\))\s*(?:\.get\s*\(|\[)\s*['\"]([\w-]+)['\"]", h))
    bv = re.search(r"\b(\w+)\s*=\s*request\s*\.\s*(?:get_json\s*\([^)]*\)|(?:json|form|data)\b)", h)
    if bv:
        v = re.escape(bv.group(1))
        add(re.findall(r"\b" + v + r"\s*(?:\.get\s*\(|\[)\s*['\"]([\w-]+)['\"]", h))
    return out[:20]


# ── answers ─────────────────────────────────────────────────────────────────
_NEST_EXC = {"BadRequestException": 400, "UnauthorizedException": 401, "ForbiddenException": 403,
             "NotFoundException": 404, "ConflictException": 409, "UnprocessableEntityException": 422,
             "GoneException": 410, "PayloadTooLargeException": 413, "InternalServerErrorException": 500}
_PY_STATUS = re.compile(r"HTTP_(\d{3})\w*|\b(\d{3})\b")
_SAYS_KEYS = "message|error|detail|msg|status|result|code|title|reason"


def _obj_says(obj: str) -> tuple:
    """('message', 'User Suspended') from a JS / Python object literal or kwargs (first string-valued key)."""
    m = re.search(r"['\"]?(" + _SAYS_KEYS + r")['\"]?\s*[:=]\s*(?:_\(\s*)?" + _Q + r"([^'\"`\n]{1,120})" + _Q, obj)
    if m:
        return m.group(1), m.group(2)
    m = re.search(r"['\"]?(\w+)['\"]?\s*:\s*" + _Q + r"([^'\"`\n]{1,120})" + _Q, obj)
    return (m.group(1), m.group(2)) if m else ("", "")


def _row(st: int, field: str = "", says: str = "") -> dict:
    return {"status": st, **({"says": says} if says else {}), **({"field": field} if says and field else {})}


def node_responses(texts: dict, file: str, method: str, path: str) -> list:
    h = handler_text(texts, file, method, path)
    out: list = []

    def add(r):
        if r not in out and len(out) < 8:
            out.append(r)
    for m in re.finditer(r"\b(?:res|response|reply)\s*\.\s*(?:status|code)\s*\(\s*(\d{3})\s*\)\s*\.\s*(?:json|send)\s*\(", h):
        f, s = _obj_says(_braced(h, m.end() - 1, "(", ")"))
        add(_row(int(m.group(1)), f, s))
    for m in re.finditer(r"\b(?:res|response|reply)\s*\.\s*(?:json|send)\s*\(", h):
        f, s = _obj_says(_braced(h, m.end() - 1, "(", ")"))
        add(_row(200, f, s))
    for m in re.finditer(r"\b(?:NextResponse|Response)\s*\.\s*json\s*\(", h):
        inner = _braced(h, m.end() - 1, "(", ")")
        st = re.search(r"status\s*:\s*(\d{3})", inner)
        f, s = _obj_says(inner[:st.start()] if st else inner)
        add(_row(int(st.group(1)) if st else 200, f, s))
    for m in re.finditer(r"\bthrow\s+new\s+(\w+Exception)\s*\(\s*(?:" + _Q + r"([^'\"`\n]{1,120})" + _Q + r")?", h):
        if m.group(1) in _NEST_EXC:
            add(_row(_NEST_EXC[m.group(1)], "message", m.group(2) or ""))
    for m in re.finditer(r"\bthrow\s+new\s+HttpException\s*\(\s*" + _Q + r"([^'\"`\n]{1,120})" + _Q + r"\s*,\s*(\d{3})", h):
        add(_row(int(m.group(2)), "message", m.group(1)))
    if re.search(r"@\s*(?:Get|Post|Put|Patch|Delete)\s*\(", h) and re.search(r"\breturn\b", h):
        hc = re.search(r"@HttpCode\s*\(\s*(\d{3})", h)
        add(_row(int(hc.group(1)) if hc else (201 if str(method).upper() == "POST" else 200)))
    return out


def py_responses(texts: dict, file: str, method: str, path: str) -> list:
    h = handler_text(texts, file, method, path)
    out: list = []

    def add(r):
        if r not in out and len(out) < 8:
            out.append(r)

    def st_of(s: str, default: int) -> int:
        m = _PY_STATUS.search(s or "")
        return int(m.group(1) or m.group(2)) if m else default
    for m in re.finditer(r"\braise\s+HTTPException\s*\(", h):
        inner = _braced(h, m.end() - 1, "(", ")")
        sc = re.search(r"status_code\s*=\s*([\w.]+)", inner) or re.match(r"\s*([\w.]+)\s*,", inner)
        d = re.search(r"detail\s*=\s*['\"]([^'\"]{1,120})['\"]", inner) or re.match(r"\s*[\w.]+\s*,\s*['\"]([^'\"]{1,120})['\"]", inner)
        add(_row(st_of(sc.group(1) if sc else "", 500), "detail", d.group(1) if d else ""))
    for m in re.finditer(r"\babort\s*\(\s*(\d{3})\s*(?:,\s*(?:description\s*=\s*)?['\"]([^'\"]{1,120})['\"])?", h):
        add(_row(int(m.group(1)), "message", m.group(2) or ""))
    for m in re.finditer(r"\b(?:Response|JsonResponse|JSONResponse)\s*\(", h):
        inner = _braced(h, m.end() - 1, "(", ")")
        sc = re.search(r"status(?:_code)?\s*=\s*([\w.]+)", inner)
        f, s = _obj_says(inner)
        add(_row(st_of(sc.group(1), 200) if sc else 200, f, s))
    for m in re.finditer(r"\breturn\s+jsonify\s*\(", h):
        inner = _braced(h, m.end() - 1, "(", ")")
        tail = h[m.end() + len(inner):m.end() + len(inner) + 20]
        sc = re.match(r"\s*\)\s*,\s*(\d{3})", tail)
        f, s = _obj_says(inner)
        add(_row(int(sc.group(1)) if sc else 200, f, s))
    for m in re.finditer(r"\breturn\s+\{([^\n]{0,300})\}\s*(?:,\s*(\d{3}))?", h):
        f, s = _obj_says(m.group(1))
        add(_row(int(m.group(2)) if m.group(2) else 200, f, s))
    return out


# ── body value types (sq-e2e-followalong: "type": "course_offer" sent to an int enum → 400) ──
def _ts_enum(texts: dict, name: str) -> str:
    rx = re.compile(r"\benum\s+" + re.escape(name) + r"\s*\{([^}]*)\}")
    for t in texts.values():
        m = rx.search(t)
        if m:
            vals, nxt = [], 0
            for part in m.group(1).split(","):
                mm = re.match(r"\s*(\w+)\s*(?:=\s*(?:(-?\d+)|['\"]([^'\"]*)['\"]))?\s*$", part)
                if not mm:
                    continue
                if mm.group(3) is not None:
                    vals.append(repr(mm.group(3)))
                else:
                    nxt = int(mm.group(2)) if mm.group(2) else nxt
                    vals.append(f"{mm.group(1)}={nxt}")
                    nxt += 1
            return f"enum {name} — send one of: " + ", ".join(vals[:12]) if vals else ""
    return ""


def _ts_type(texts: dict, ty: str) -> str:
    t = (ty or "").strip().rstrip(";").strip()
    if not t:
        return ""
    if re.fullmatch(r"number|bigint", t):
        return "number"
    if t == "boolean":
        return "true/false"
    if t == "Date":
        return "ISO date-time string"
    lits = re.findall(r"['\"]([^'\"]+)['\"]", t)
    if lits and re.fullmatch(r"(\s*['\"][^'\"]+['\"]\s*\|?)+", t):
        return "one of: " + ", ".join(lits[:12])
    if re.fullmatch(_IDENT, t):
        return _ts_enum(texts, t)
    return ""


def _zod_types(texts: dict, name: str) -> dict:
    rx = re.compile(r"\b(?:const|let|var)\s+" + re.escape(name) + r"\s*(?::[^=]+)?=\s*z\s*\.\s*object\s*\(\s*\{")
    for t in texts.values():
        m = rx.search(t)
        if not m:
            continue
        inner = _braced(t, m.end() - 1)
        out: dict = {}
        for k in _top_keys(inner):
            vm = re.search(r"(?:^|[,{\s])['\"]?" + re.escape(k) + r"['\"]?\s*:\s*([^,\n]+(?:\([^)]*\))?)", inner)
            v = vm.group(1) if vm else ""
            if re.search(r"z\s*\.\s*enum\s*\(\s*\[", v):
                lits = re.findall(r"['\"]([^'\"]+)['\"]", inner[inner.find(v):inner.find(v) + 400].split("])")[0])
                out[k] = "one of: " + ", ".join(lits[:12])
            elif re.search(r"z\s*\.\s*nativeEnum\s*\(\s*(\w+)", v):
                out[k] = _ts_enum(texts, re.search(r"nativeEnum\s*\(\s*(\w+)", v).group(1))
            elif re.search(r"z\s*\.\s*(?:coerce\s*\.\s*)?number\s*\(", v):
                out[k] = "number"
            elif re.search(r"z\s*\.\s*boolean\s*\(", v):
                out[k] = "true/false"
        return {k: v for k, v in out.items() if v}
    return {}


def _ts_class_types(texts: dict, name: str) -> dict:
    rx = re.compile(r"\b(?:class|interface)\s+" + re.escape(name) + r"\b[^{]*\{")
    for t in texts.values():
        m = rx.search(t)
        if not m:
            continue
        out: dict = {}
        for pm in re.finditer(r"^\s*(?:@\w+\([^)]*\)\s*)*(?:public\s+|readonly\s+)*(" + _IDENT + r")\s*[!?]?\s*:\s*([^;=\n]+)",
                              _braced(t, m.end() - 1), re.M):
            h = _ts_type(texts, pm.group(2))
            if h:
                out[pm.group(1)] = h
        return out
    return {}


def _py_enum(texts: dict, name: str) -> str:
    rx = re.compile(r"^class\s+" + re.escape(name) + r"\s*\(([^)]*Enum[^)]*)\)\s*:\s*\n((?:[ \t]+.*\n?)+)", re.M)
    for t in texts.values():
        m = rx.search(t)
        if m:
            vals = re.findall(r"^\s+\w+\s*=\s*(['\"][^'\"]*['\"]|-?\d+)", m.group(2), re.M)
            return f"enum {name} — send one of: " + ", ".join(v.strip("'\"") for v in vals[:12]) if vals else ""
    return ""


def _py_types(texts: dict, name: str) -> dict:
    rx = re.compile(r"^class\s+" + re.escape(name) + r"\s*\([^)]*\)\s*:\s*\n((?:[ \t]+.*\n?|\s*\n)+)", re.M)
    for t in texts.values():
        m = rx.search(t)
        if not m:
            continue
        out: dict = {}
        for fm in re.finditer(r"^(?: {4}|\t)(\w+)\s*:\s*([^=\n]+)(?:=\s*(.*))?$", m.group(1), re.M):
            ann = fm.group(2).strip()
            al = re.search(r"alias\s*=\s*['\"]([\w-]+)['\"]", fm.group(3) or "")
            k = al.group(1) if al else fm.group(1)
            ann = re.sub(r"^Optional\[(.*)\]$", r"\1", ann)
            if ann.startswith("Literal["):
                out[k] = "one of: " + ", ".join(x.strip().strip("'\"") for x in ann[8:-1].split(",") if x.strip())
            elif ann in ("int", "float", "Decimal", "PositiveInt", "conint"):
                out[k] = "number" if ann != "int" else "integer"
            elif ann == "bool":
                out[k] = "true/false"
            elif ann in ("datetime", "date"):
                out[k] = "ISO date-time string" if ann == "datetime" else "ISO date string (yyyy-mm-dd)"
            elif re.fullmatch(r"[A-Z]\w*", ann):
                e = _py_enum(texts, ann)
                if e:
                    out[k] = e
        return out
    return {}


def body_types(texts: dict, file: str, method: str, path: str) -> dict:
    """{wire field: what value it takes} for the body DTO / schema a Node or Python handler reads."""
    h = handler_text(texts, file, method, path)
    if not h:
        return {}
    out: dict = {}
    if file.endswith(NODE_EXT):
        for m in re.finditer(r"@Body\s*\(\s*(?:new\s+\w+\([^)]*\)\s*)?\)\s*(?:\w+\s*)?:\s*(" + _IDENT + r")", h):
            out.update(_ts_class_types(texts, m.group(1)) or _zod_types(texts, m.group(1)))
        for m in re.finditer(r"(" + _IDENT + r")\s*\.\s*(?:parse|safeParse|parseAsync|safeParseAsync)\s*\(", h):
            out.update(_zod_types(texts, m.group(1)))
    else:
        for sig in re.finditer(r"\bdef\s+\w+\s*\(", h):
            for pm in re.finditer(r"(\w+)\s*:\s*(?:Annotated\[\s*)?([A-Z]\w*)", _braced(h, sig.end() - 1, "(", ")")):
                if pm.group(2) not in _PY_NOT_MODEL:
                    out.update(_py_types(texts, pm.group(2)))
            break
    return out


def for_route(texts: dict, route: dict) -> dict:
    """{"body": [...], "responses": [...]} for one Node / Python route with a source file (empty keys dropped)."""
    f = str(route.get("file") or "").replace(os.sep, "/")
    if not f:
        return {}
    m, p = str(route.get("method") or "").upper(), str(route.get("path") or "")
    try:
        if f.endswith(NODE_EXT):
            body = node_body_fields(texts, f, m, p) if m in ("POST", "PUT", "PATCH", "ANY") else []
            resp = node_responses(texts, f, m, p)
            bt = body_types(texts, f, m, p) if body else {}
        elif f.endswith(PY_EXT):
            body = py_body_fields(texts, f, m, p) if m in ("POST", "PUT", "PATCH", "ANY") else []
            resp = py_responses(texts, f, m, p)
            bt = body_types(texts, f, m, p) if body else {}
        else:
            return {}
    except (re.error, RecursionError, ValueError, IndexError):
        debug("ignored %s (hints.py:for_route %s %s)" % (sys.exc_info()[0].__name__, m, p))
        return {}
    return {k: v for k, v in (("body", body), ("responses", resp), ("body_types", bt)) if v}

# sq-draft r4: a C# action's query-string parameters
_SIMPLE_TY = re.compile(r"^(?:int|long|short|string|Guid|bool|DateTime|DateTimeOffset|decimal|double|float|byte)\??$")


def action_query(t: str, start: int, path: str = "") -> list:
    """PURE. The query-string parameters of the C# action declared after start: simple-typed parameters
    ([FromQuery] or unannotated) that its route template does not carry."""
    m = re.compile(r"\s*(?:\[[^\]]*\]\s*)*(?:public|private|protected|internal)\s+[^(;{]*?\(([^)]*)\)").match(t, start)
    if not m:
        return []
    out = []
    in_path = {x.lower() for x in re.findall(r"\{(\w+)", path or "")}
    for part in [p.strip() for p in m.group(1).split(",") if p.strip()]:
        attrs = " ".join(re.findall(r"\[([^\]]*)\]", part))
        bare = re.sub(r"\[[^\]]*\]", "", part).split("=")[0].strip()
        bits = bare.split()
        if len(bits) != 2 or re.search(r"From(Body|Route|Services|Form|Header)", attrs):
            continue
        ty, name = bits
        if _SIMPLE_TY.match(ty) and name.lower() not in in_path and (not attrs or "FromQuery" in attrs):
            out.append(name)
    return out[:8]


def annotate(routes: list, root: str, *, texts: Optional[dict] = None) -> int:
    """Adds "body" / "responses" to the Node / Python routes (in place) that lack them. Returns how
    many routes got a hint. Never raises."""
    want = [r for r in routes or [] if str(r.get("file") or "").endswith(NODE_EXT + PY_EXT)
            and not (r.get("body") and r.get("responses"))]
    if not want:
        return 0
    try:
        texts = texts if texts is not None else source_texts(root)
    except OSError:
        debug("ignored %s (hints.py:annotate)" % sys.exc_info()[0].__name__)
        return 0
    n = 0
    for r in want:
        h = for_route(texts, r)
        for k, v in h.items():
            r.setdefault(k, v)
        n += bool(h)
    return n


__all__ = ["source_texts", "handler_text", "node_body_fields", "py_body_fields", "node_responses", "py_responses",
           "body_types", "for_route", "annotate"]
