"""v2/journey/required.py — THROWAWAY values for the config an app REQUIRES at startup
(sq-journey-complete, owner approved 2026-11-17; stdlib only: it is copied into the
run dir next to stack_journey.py and runs there, locally or on CodeBuild).

The scrub (scrub.py, the CodeBuild zip) blanks every real secret: secret-looking leaves
become "dummy", and a value that only lives in the production environment (an env var, a
secret store) is simply absent. An app that refuses to start without it —

    var s = configuration["AppSettings:Secret"];
    if (string.IsNullOrWhiteSpace(s)) throw new InvalidOperationException("Missing required …");
    if (Encoding.UTF8.GetByteCount(s) < 32) throw …

— never started, and the journey said "not run". Now the stack gets a RANDOM throwaway
value of the same shape for exactly those keys (hex / base64 / GUID / PEM / URL with a dead
host / alphanumeric; the original's length, at least the minimum the code asks for). Real
secrets never leave: only the SHAPE of an original value (kind + length) is used, never a
character of it; the leak check stays.

"Required" is found
  * from code (scan): a config read followed by an empty-check that throws / exits, an
    "?? throw", GetRequiredSection, options classes with [Required] bound to a section
    (ValidateDataAnnotations), process.env.X checks that throw, Python os.environ["X"];
  * from the app itself (missing_from_log): a startup failure that NAMES the key
    ("Missing required configuration 'X'", "… too short … at least 32", "Section 'X' not
    found", "Missing environment variable X", KeyError: 'X') -> stack_journey.py sets it
    and starts the process ONCE more.
(default on; "off" = rollback: nothing is filled).
"""
import base64
import os
import re
import secrets
import string
import uuid

DEAD_URL = "http://127.0.0.1:9"
_SKIP_DIRS = {".git", "node_modules", "bin", "obj", "dist", "build", "out", ".next", "__pycache__", "vendor",
              "wwwroot", "test", "tests", "Tests", "migrations", "Migrations"}
_MAX_FILES = 4000
_MAX_BYTES = 400_000
_KEY = r"[A-Za-z_][A-Za-z0-9_.\-]*(?::[A-Za-z0-9_.\-]+)*"
NOTES = []                      # skipped files / scan errors (stdlib module: no structured logger here)


def debug(msg):
    if len(NOTES) < 50:
        NOTES.append(str(msg)[:200])


_CFG = r"(?:[Cc]onfiguration|[Cc]onfig|_configuration|_config|cfg|builder\.Configuration|[Cc]onf)"


# ── shapes (never a value) ──────────────────────────────────────────────────
def shape_of(value):
    """PURE. The FORMAT of a value: {"kind", "len"(, "pad", "upper")} — kind in pem | url |
    guid | int | hex | base64 | base64url | alnum | text. Nothing of the value itself."""
    s = str(value or "").strip()
    if not s or s.lower() in ("dummy", "changeme", "todo", "xxx"):
        return {}
    if "PRIVATE KEY-----" in s:
        return {"kind": "pem", "len": len(s)}
    if re.match(r"(?i)^[a-z][a-z0-9+.-]*://", s):
        return {"kind": "url", "len": len(s)}
    if re.fullmatch(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}", s):
        return {"kind": "guid", "len": 36}
    if re.fullmatch(r"\d+", s):
        return {"kind": "int", "len": len(s)}
    if re.fullmatch(r"[0-9a-fA-F]+", s) and len(s) >= 16:
        return {"kind": "hex", "len": len(s), "upper": s.upper() == s}
    if re.fullmatch(r"[A-Za-z0-9+/]+={0,2}", s) and len(s) % 4 == 0 and len(s) >= 16 and re.search(r"[+/=\d]", s):
        return {"kind": "base64", "len": len(s), "pad": len(s) - len(s.rstrip("="))}
    if re.fullmatch(r"[A-Za-z0-9_\-]+", s) and len(s) >= 16 and re.search(r"[_\-]", s) and re.search(r"\d", s):
        return {"kind": "base64url", "len": len(s)}
    if re.fullmatch(r"[A-Za-z0-9]+", s):
        return {"kind": "alnum", "len": len(s)}
    return {"kind": "text", "len": len(s)}


def _kind_from_key(key):
    k = str(key or "").lower()
    leaf = re.split(r"__|[:_.]+", k)[-1] if k else ""
    if re.search(r"pem|privatekey|private_key", k):
        return "pem"
    if re.search(r"(url|uri|endpoint|authority|baseaddress|origin)$", leaf) or leaf in ("host", "domain"):
        return "url"
    if re.search(r"(guid|uuid)$", leaf) or (leaf.endswith("id") and not re.search(r"secret|key|token|password", k)):
        return "guid"
    if re.search(r"base64|b64", k):
        return "base64"
    return "hex"


_B64 = string.ascii_letters + string.digits + "+/"


def throwaway(key, shape=None, min_len=0, pem=""):
    """Random. A fresh value of the key's shape: the original's kind and length when known,
    else a kind from the key name; never shorter than min_len (the code's own check).
    pem = a throwaway private key (agent side: scrub.throwaway_pem()); without one a PEM-shaped
    key falls back to a long random string (a retry then shows the next honest error)."""
    sh = dict(shape or {})
    kind = sh.get("kind") or _kind_from_key(key)
    default = {"int": 6, "base64": 44, "base64url": 43, "alnum": 32, "text": 32}.get(kind, 64)
    n = max(int(sh.get("len") or 0) or default, int(min_len or 0))
    if kind == "pem":
        return pem or secrets.token_hex(max(32, n // 2))
    if kind == "url":
        return DEAD_URL
    if kind == "guid":
        return str(uuid.uuid4())
    if kind == "int":
        return str(secrets.randbelow(9) + 1) + "".join(secrets.choice(string.digits) for _ in range(n - 1))
    if kind == "base64":
        pad = int(sh.get("pad") or 0)
        n += (-n) % 4
        return "".join(secrets.choice(_B64) for _ in range(n - pad)) + "=" * pad
    if kind == "base64url":
        return secrets.token_urlsafe(n)[:n]
    if kind in ("alnum", "text"):
        return "".join(secrets.choice(string.ascii_letters + string.digits) for _ in range(n))
    v = secrets.token_hex((n + 1) // 2)[:n]          # hex; unknown length: 64 chars = 32 bytes (HS256 minimum)
    return v.upper() if sh.get("upper") else v


# ── required keys from code ─────────────────────────────────────────────────
def _files(root, exts):
    n = 0
    for dp, dns, fns in os.walk(root):
        dns[:] = [d for d in dns if d not in _SKIP_DIRS and not d.startswith(".")]
        for f in fns:
            if not f.endswith(exts):
                continue
            n += 1
            if n > _MAX_FILES:
                return
            p = os.path.join(dp, f)
            try:
                if os.path.getsize(p) <= _MAX_BYTES:
                    with open(p, encoding="utf-8", errors="replace") as fh:
                        yield p, fh.read()
            except OSError as e:
                debug("required.unreadable %s %s" % (type(e).__name__, f))
                continue


def _min_after(text, var):
    v = re.escape(var)
    m = re.search(r"(?:GetByteCount\(\s*%s\s*\)|%s\??\.Length)\s*(<=?)\s*(\d+)" % (v, v), text)
    if m:
        return int(m.group(2)) + (1 if m.group(1) == "<=" else 0)
    m = re.search(r"at least (\d+) (?:characters|chars|bytes)", text)
    return int(m.group(1)) if m else 0


def _put(out, key, min_len=0, why="code"):
    key = (key or "").strip()
    if not key or key.lower().startswith("connectionstrings"):
        return
    cur = out.get(key) or {"min_len": 0, "why": why}
    cur["min_len"] = max(int(cur.get("min_len") or 0), int(min_len or 0))
    out[key] = cur


def scan_dotnet(root):
    """{config key (':' path): {"min_len", "why"}} the C# code refuses to start without."""
    out = {}
    opts_sections = {}
    classes = {}
    read = (r"%s(?:\.GetValue<string\??>\(\s*\"(%s)\"\s*\)|\[\s*\"(%s)\"\s*\]|\.GetSection\(\s*\"(%s)\"\s*\)\.Value)"
            % (_CFG, _KEY, _KEY, _KEY))
    for _path, t in _files(root, (".cs",)):
        # var s = configuration["A:B"]; … if (string.IsNullOrWhiteSpace(s)) throw / Environment.Exit / Fail…(
        for m in re.finditer(r"(?:var|string\??)\s+(\w+)\s*=\s*" + read + r"\s*;", t):
            var, key = m.group(1), m.group(2) or m.group(3) or m.group(4)
            after = t[m.end(): m.end() + 1500]
            v = re.escape(var)
            chk = re.search(r"(?:IsNullOrWhiteSpace|IsNullOrEmpty)\(\s*%s\s*\)|\b%s\s*(?:==|is)\s*null" % (v, v), after)
            if chk and re.search(r"\b(throw|Environment\.Exit|Fail\w*\()", after[chk.end(): chk.end() + 400]):
                _put(out, key, _min_after(after, var))
        # configuration["A:B"] ?? throw … / GetValue<string>("A:B") ?? throw / .Value ?? throw
        for m in re.finditer(read + r"\s*\?\?\s*throw", t):
            _put(out, m.group(1) or m.group(2) or m.group(3))
        for m in re.finditer(r"GetRequiredSection\(\s*\"(%s)\"\s*\)" % _KEY, t):
            _put(out, m.group(1))
        # options: AddOptions<T>().Bind(…GetSection("S")) / .BindConfiguration("S") … .ValidateDataAnnotations()
        for m in re.finditer(r"AddOptions<(\w+)>\(\)([^;]{0,500});", t):
            chain = m.group(2)
            sec = re.search(r"(?:GetSection|BindConfiguration)\(\s*\"(%s)\"" % _KEY, chain)
            if sec and "ValidateDataAnnotations" in chain:
                opts_sections[m.group(1)] = sec.group(1)
        for m in re.finditer(r"\bclass\s+(\w+)[^{;]*\{", t):
            classes.setdefault(m.group(1), (t, m.end()))
    for cls, sec in opts_sections.items():
        if cls not in classes:
            continue
        t, at = classes[cls]
        body = t[at: at + 8000]
        for m in re.finditer(r"((?:\[[^\]]+\]\s*)+)public\s+[\w<>?\[\]]+\s+(\w+)\s*\{", body):
            attrs = m.group(1)
            if re.search(r"\[\s*Required\b", attrs):
                ml = re.search(r"MinLength\(\s*(\d+)|MinimumLength\s*=\s*(\d+)", attrs)
                _put(out, "%s:%s" % (sec, m.group(2)), int((ml.group(1) or ml.group(2)) if ml else 0))
    return out


# sq-draft 2026-11-20: a config value the code PARSES at startup —
# int.Parse(Configuration["FileExpirationInMinutes"]) — throws ArgumentNullException when the key only
# lives in production (Example v1API: "Value cannot be null. (Parameter 's') at System.Int32.Parse
# at MAS.Helpers.Constants.get_FileExpirationInMinutes()"); a random hex value would throw FormatException.
# Such keys get a fixed, parseable throwaway of the parsed type (never a production value).
PARSED = {"int": "60", "bool": "false", "num": "1", "timespan": "00:10:00", "guid": "00000000-0000-0000-0000-000000000001",
          "date": "2026-01-01T00:00:00Z", "url": DEAD_URL}
_PARSE_T = {"int": "int", "Int32": "int", "long": "int", "Int64": "int", "short": "int", "Int16": "int",
            "uint": "int", "UInt32": "int", "bool": "bool", "Boolean": "bool", "double": "num", "Double": "num",
            "decimal": "num", "Decimal": "num", "float": "num", "Single": "num", "TimeSpan": "timespan",
            "Guid": "guid", "DateTime": "date"}
_PARSE_RX = re.compile(
    r"\b(%s)\.Parse\(\s*(?:\w+\.)*(?:\w*[Cc]onfig\w*|AppSettings|\w*Settings)(?:\.\w+)*"
    r"(?:\[\s*\"(%s)\"\s*\]|\.GetSection\(\s*\"(%s)\"\s*\)\.Value|\.GetValue<string\??>\(\s*\"(%s)\"\s*\))"
    % ("|".join(_PARSE_T), _KEY, _KEY, _KEY))


_CFG_READ = (r"(?:\w+\.)*(?:\w*[Cc]onfig\w*|AppSettings|\w*Settings)(?:\.\w+)*"
             r"(?:\[\s*\"(%s)\"\s*\]|\.GetSection\(\s*\"(%s)\"\s*\)\.Value|\.GetValue<string\??>\(\s*\"(%s)\"\s*\))"
             % (_KEY, _KEY, _KEY))
_CFG_READ_RX = re.compile(_CFG_READ)


def _args(t, at):
    """The text of a call's argument list starting right after its '(' (balanced, at most 800 chars)."""
    depth, i = 1, at
    while i < len(t) and i - at < 800:
        c = t[i]
        depth += (c == "(") - (c == ")")
        if depth == 0:
            return t[at:i]
        i += 1
    return t[at:i]


def _read_keys(text):
    return [m.group(1) or m.group(2) or m.group(3) for m in _CFG_READ_RX.finditer(text or "")]


def _origin_keys(t, bound):
    """Config keys that feed a .WithOrigins(…) call of file text t: reads inside the arguments, reads in
    the statement that sets an argument variable, and <section>:<Prop> for an options object's property
    (bound = {property name: section} of the Configure<T>(GetSection("S")) classes of the repo)."""
    out = []
    for m in re.finditer(r"\.WithOrigins\(", t):
        args = _args(t, m.end())
        out += _read_keys(args)
        for v in re.finditer(r"(?<![\"\w.])([A-Za-z_]\w*)(?:\.(\w+))?", re.sub(r'"[^"]*"', '""', args)):
            base, prop = v.group(1), v.group(2)
            if base in ("new", "string", "var", "null"):
                continue
            a = re.search(r"\b%s\s*=\s*([^;]{0,600});" % re.escape(base), t)
            if a:
                ks = _read_keys(a.group(1))
                sec = re.search(r"GetSection\(\s*\"(%s)\"\s*\)" % _KEY, a.group(1))
                out += ks if ks else (["%s:%s" % (sec.group(1), prop)] if sec and prop else [])
            elif prop and prop in bound:
                out.append("%s:%s" % (bound[prop], prop))
    return out


def _bound_props(root):
    """{property name: section} — options classes bound with Configure<T>(….GetSection("S")) / Bind."""
    sections, props = {}, {}
    for _p, t in _files(root, (".cs",)):
        for m in re.finditer(r"Configure<(\w+)>\(\s*[\w.]*GetSection\(\s*\"(%s)\"\s*\)" % _KEY, t):
            sections[m.group(1)] = m.group(2)
        for m in re.finditer(r"\bclass\s+(\w+)[^{;]*\{", t):
            body = t[m.end(): m.end() + 12000]
            props[m.group(1)] = re.findall(r"public\s+string\??\s+(\w+)\s*\{", body)
    return {p: sec for cls, sec in sections.items() for p in props.get(cls, [])}


def scan_parsed(root):
    """{config key: {"min_len": 0, "why": "parse:<type>"}} — keys the C# code parses straight from config;
    a CORS origin read from config (WithOrigins(Configuration["X"]) or a variable set from one in the same
    file — Example v1API died "Value cannot be null. (Parameter 'origin')") → "parse:url"."""
    out = {}
    bound = None
    for _p, t in _files(root, (".cs",)):
        for m in _PARSE_RX.finditer(t):
            _put(out, m.group(2) or m.group(3) or m.group(4), why="parse:" + _PARSE_T[m.group(1)])
        if ".WithOrigins(" in t:
            bound = _bound_props(root) if bound is None else bound
            for key in _origin_keys(t, bound):
                _put(out, key, why="parse:url")
    return out


_NULL_PARSE = re.compile(r"at System\.(%s)\.Parse\(" % "|".join(k for k in _PARSE_T if k[0].isupper()))
_FRAME = re.compile(r"at [\w.\x60<>]+\.(?:get_)?(\w+)\(")


def parse_null_from_log(text):
    """PURE. [(member, type)] — a startup that died in X.Parse(null) ("Value cannot be null. (Parameter 's')"
    / "(Parameter 'input')") names the member that read the config right below the Parse frame."""
    lines = (text or "").splitlines()
    if not any("ArgumentNullException" in ln for ln in lines):
        return []
    out = []
    for i, ln in enumerate(lines):
        m = _NULL_PARSE.search(ln)
        if not m:
            continue
        for nxt in lines[i + 1: i + 4]:
            f = _FRAME.search(nxt)
            if f and not nxt.strip().startswith("at System."):
                item = (f.group(1), _PARSE_T[m.group(1)])
                if item not in out:
                    out.append(item)
                break
    return out


def key_for_member(root, member):
    """The config key a member reads: a key literal whose last segment is the member's name
    (case-insensitive) in a config read of the code at root; else the member name itself."""
    want = (member or "").lower()
    rx = re.compile(r"\"(%s)\"" % _KEY)
    for _p, t in _files(root, (".cs",)):
        if want not in t.lower():
            continue
        for m in rx.finditer(t):
            k = m.group(1)
            if re.split(r"[:.]", k)[-1].lower() == want:
                return k
    return member


def scan_node(root):
    """{ENV_NAME: {...}} — if (!process.env.X) throw / process.env.X ?? throw / requireEnv("X")."""
    out = {}
    for _p, t in _files(root, (".js", ".ts", ".mjs", ".cjs")):
        for m in re.finditer(r"if\s*\(\s*!\s*process\.env\.([A-Z][A-Z0-9_]+)\s*\)\s*\{?\s*throw", t):
            _put(out, m.group(1))
        for m in re.finditer(r"process\.env\.([A-Z][A-Z0-9_]+)\s*\?\?\s*(?:throw|\(\s*\(\)\s*=>\s*\{\s*throw)", t):
            _put(out, m.group(1))
        for m in re.finditer(r"\b(?:requireEnv|mustGetEnv|getRequiredEnv|requiredEnv)\(\s*['\"]([A-Z][A-Z0-9_]+)['\"]", t):
            _put(out, m.group(1))
    return out


def scan_python(root):
    out = {}
    for _p, t in _files(root, (".py",)):
        for m in re.finditer(r"os\.environ\[\s*['\"]([A-Z][A-Z0-9_]+)['\"]\s*\]", t):
            _put(out, m.group(1))
    return out


def scan(root, kind="dotnet"):
    """Required config keys of the project at root (reads files only). Never raises."""
    try:
        return {"dotnet": scan_dotnet, "node": scan_node, "python": scan_python}.get(kind, lambda _r: {})(root)
    except (OSError, re.error, ValueError) as e:
        debug("required.scan_failed %s" % type(e).__name__)
        return {}


# ── required keys named by a startup failure ───────────────────────────────
_LOG_PATTERNS = [
    r"(?i)missing (?:required )?(?:configuration|config(?:uration)? (?:value|key|setting)|setting|app ?setting|"
    r"environment variable|env(?:ironment)? var(?:iable)?)s?[^'\"\x60\n]{0,24}['\"\x60](%s)['\"\x60]" % _KEY,
    r"(?i)(?:configuration|setting|config)(?: value| key)?\s+['\"\x60](%s)['\"\x60][^\n]{0,160}?(?:is (?:required|missing|"
    r"not set|not configured|empty|too short)|must be (?:set|provided|configured))" % _KEY,
    r"(?i)['\"\x60](%s)['\"\x60] (?:is|was) (?:required|missing|not (?:set|configured|provided|defined))" % _KEY,
    r"Section '(%s)' not found in configuration" % _KEY,
    r"(?i)missing (?:required )?env(?:ironment)?(?: var(?:iable)?s?)?[:= ]+([A-Z][A-Z0-9_]{2,})\b",
    r"\b([A-Z][A-Z0-9_]{2,}) (?:env(?:ironment)? var(?:iable)? )?(?:is required|must be (?:set|defined|provided)|"
    r"is not (?:set|defined))",
    r"KeyError: '([A-Z][A-Z0-9_]{2,})'",
]
_NOT_KEYS = re.compile(r"(?i)^(the|a|an|this|that|value|key|null|none|true|false|it|id)$")


def missing_from_log(text):
    """PURE. [(key, min_len)] a failed start names as missing / too short (first-seen order).
    An env spelling 'A__B' is turned back into the config path 'A:B'."""
    out = []
    seen = set()
    for ln in (text or "").splitlines():
        for rx in _LOG_PATTERNS:
            for m in re.finditer(rx, ln):
                key = m.group(1).strip().replace("__", ":")
                if not key or key in seen or key.lower().startswith("connectionstrings") or len(key) > 120 \
                        or _NOT_KEYS.match(key):
                    continue
                ml = re.search(r"at least (\d+)", ln)
                seen.add(key)
                out.append((key, int(ml.group(1)) if ml else 0))
    return out


# ── filling ─────────────────────────────────────────────────────────────────
def _get(settings, key):
    d = settings
    for k in key.split(":"):
        if not isinstance(d, dict):
            return None
        hit = next((kk for kk in d if str(kk).lower() == k.lower()), None)
        if hit is None:
            return None
        d = d[hit]
    return d


def env_name(key, kind="dotnet"):
    return key.replace(":", "__") if kind == "dotnet" else key


def blank(v):
    return v is None or (isinstance(v, str) and v.strip().lower() in ("", "dummy"))


def fill(required, *, settings=None, env=None, shapes=None, kind="dotnet", same_as=None, pem=""):
    """{env name: throwaway} for every required key that is blank (missing / "" / the scrub's
    "dummy") or shorter than the code's minimum in the scrubbed settings AND not already in
    env. same_as = {key: value} — e.g. the run's local JWT secret for the key the back signs
    with, so the helper services agree with it."""
    env = env or {}
    adds = {}
    for key, info in (required or {}).items():
        name = env_name(key, kind)
        if name in env or key in env:
            continue
        need = int((info or {}).get("min_len") or 0)
        cur = _get(settings or {}, key) if kind == "dotnet" else None
        if not blank(cur) and not (isinstance(cur, str) and len(cur) < need):
            continue
        sa = (same_as or {}).get(key)
        if sa and len(sa) >= need:
            adds[name] = sa
            continue
        why = str((info or {}).get("why") or "")
        if why.startswith("parse:") and why[6:] in PARSED:
            adds[name] = PARSED[why[6:]]           # a parseable value, not random text
            continue
        adds[name] = throwaway(key, (shapes or {}).get(key), need, pem=pem)
    return adds


def shapes_of(settings, prefix=""):
    """PURE. {':' path: shape} of every non-empty string leaf of an ORIGINAL config (shape only)."""
    out = {}
    if isinstance(settings, dict):
        for k, v in settings.items():
            out.update(shapes_of(v, "%s:%s" % (prefix, k) if prefix else str(k)))
    elif isinstance(settings, str) and prefix:
        sh = shape_of(settings)
        if sh:
            out[prefix] = sh
    return out


__all__ = ["shape_of", "throwaway", "scan", "scan_dotnet", "scan_node", "scan_python", "missing_from_log",
           "fill", "shapes_of", "env_name", "blank", "DEAD_URL"]
