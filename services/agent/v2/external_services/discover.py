"""PURE discovery of external services from a workspace's code (sq-external, 2026-11-22).

scan(files, repo)            one repo {relpath: text} -> {"settings", "secrets", "clients", "sdks", "hosts",
                             "prefixes"} raw signals (no IO, never raises).
merge(scans, projects)       {repo: scan} + the workspace's projects -> candidate services, one per name:
    {"key", "name", "aliases", "maybe_aliases", "what", "signals", "settings": [{repo, file, key, url?}],
     "secrets": [{repo, file, key}], "auth": {scheme, header}, "paths": [{method, path, repo, file}],
     "used_by": [{repo, file}], "mentions": [{repo, file}], "hosts": [..], "score"}

Signals (strongest first):
  client   the tenant's OWN HTTP client for it (Python httpx/requests/aiohttp class or module, C# HttpClient class):
           its doc line ("Live client for the Orbit (مدار) practice/test engine."), aliases written next to the
           name, the auth header it sends (X-API-Key / Authorization Bearer) and its contract paths
           (constants "/units/{unit_id}" + the verb that uses them).
  setting  a base-URL setting: pydantic Settings field / os.getenv / .env* / appsettings*.json / Angular
           environment*.ts (orbit_base_url, AiService:BaseUrl, ORBIT_BASE_URL ...). A setting whose default URL
           is a known vendor host is that vendor (llm_base_url = https://api.openai.com/v1 -> OpenAI).
  sdk      a vendor SDK / API host in the code (Bedrock, Stripe, OpenAI, Anthropic, S3, SES, Twilio ...).
  host     a literal third-party URL in config.
A name that matches a sibling repo of the workspace (v1_api_base_url -> v1API, SuperAgentClient ->
superagent) is NOT external - it is a contract between the workspace's own repos. Secret VALUES are never
read into the output: only the NAMES of the settings that hold them.
"""
from __future__ import annotations

import json
import re
from typing import Any, Iterable, Optional

from observability.logging import get_logger

_log = get_logger("squadcode.external_services")
MAX_FILE = 400_000
_SKIP_PATH = re.compile(r"(^|/)(node_modules|dist|build|bin|obj|\.git|vendor|site-packages|\.venv|venv|assets|"
                        r"plugins|wwwroot|migrations|Migrations|__pycache__|coverage|\.angular|\.next)(/|$)")
_TEST_PATH = re.compile(r"(^|/)(tests?|__tests__|specs?|e2e|fixtures?|mocks?)(/|$)|\.(spec|test)\.[a-z]+$|"
                        r"(^|/)test_[^/]*\.py$|_test\.py$|Tests?\.cs$|\.d\.ts$|\.min\.js$", re.I)
_SRC = (".py", ".cs", ".ts", ".tsx", ".js", ".jsx", ".mjs")
_URL_LEAF = re.compile(r"(?i)(base_?url|base_?address|base_?uri|_url|url|_uri|uri|endpoint|_host|host(name)?)$")
_SECRET_LEAF = re.compile(r"(?i)(api_?key|apikey|secret|token|password|access_?key(_id)?|client_?secret|"
                          r"secret_?access_?key|private_?key)$")
_NOT_SERVICE = re.compile(r"(?i)(database|db_|_db|redis|postgres|mongo|sql|connection|cors|origin|redirect|"
                          r"callback|return_?url|frontend|front_?end|website|site_?url|app_?url|public_?url|"
                          r"self_?url|webhook|swagger|docs?_?url|logo|image|avatar|cdn|asset|static|media|"
                          r"issuer|audience|authority|jwks|proxy|health|smtp|imap|pop3|login_?url|logout|"
                          r"success_?url|cancel_?url|failure_?url|frontend|client_?url|portal_?url|dashboard|"
                          r"public|home_?url|homeurl|share_?url|invite|reset|verify_?url|confirm_?url|play|store|"
                          r"apple|itunes|facebook|twitter|instagram|linkedin|youtube|tiktok|social|terms|privacy|"
                          r"support|help|contact|download|whatsapp_?url|maps?_?url)")
_STOP = frozenset({"base", "url", "uri", "address", "endpoint", "host", "hostname", "api", "apis", "service",
                   "services", "svc", "server", "http", "https", "app", "settings", "setting", "config",
                   "options", "option", "default", "public", "next", "vite", "react", "ng", "env", "prod",
                   "production", "dev", "root", "the", "remote", "external", "client", "integration", "s", "my",
                   "end", "point", "graph", "ql", "graphql", "rest", "live", "sandbox", "gateway", "proxy"})
_ALIAS_STOP = frozenset({"internal", "external", "public", "private", "admin", "user", "users", "student",
                         "teacher", "service", "client", "server", "test", "tests", "input", "output", "read",
                         "write", "get", "post", "put", "delete", "create", "update", "and", "or", "the", "yes",
                         "true", "false", "none", "null", "json", "html", "http", "https", "api", "app"})
# a service word that names a vendor -> the vendor (one record for TapClient + api.tap.company + Tap:BaseUrl)
VENDOR_WORDS = {"tap": "Tap Payments", "openai": "OpenAI", "bedrock": "Amazon Bedrock", "stripe": "Stripe",
                "zoom": "Zoom", "vimeo": "Vimeo", "twilio": "Twilio", "firebase": "Firebase", "fcm": "Firebase",
                "ses": "Amazon SES", "s3": "Amazon S3", "mailgun": "Mailgun", "sendgrid": "SendGrid",
                "anthropic": "Anthropic", "paypal": "PayPal", "paymob": "Paymob", "moyasar": "Moyasar",
                "dyte": "Dyte", "agora": "Agora", "mux": "Mux", "onesignal": "OneSignal", "pusher": "Pusher",
                "cloudinary": "Cloudinary", "gemini": "Google Gemini", "whatsapp": "Meta Graph API (WhatsApp)"}
_CAPS_SUFFIX = re.compile(r"(BASEURL|APIURL|APIENDPOINT|ENDPOINT|BASEURI|URL|URI|HOST)$")
_GENERIC = frozenset({"ai", "llm", "api", "app", "web", "auth", "core", "main", "data", "base", "http", "mail",
                      "email", "sms", "file", "files", "storage", "cache", "queue", "log", "logs", "local",
                      "internal", "common", "shared", "util", "utils", "helper", "helpers", "model", "models"})
_HOST_IGNORE = re.compile(r"(?i)(^|\.)(localhost|example\.(com|org|net)|w3\.org|schema\.org|json-schema\.org|"
                          r"github\.com|githubusercontent\.com|gitlab\.com|npmjs\.(com|org)|pypi\.org|nuget\.org|"
                          r"googleapis\.com\.?$|fonts\.gstatic\.com|gstatic\.com|cdnjs\.cloudflare\.com|"
                          r"jsdelivr\.net|unpkg\.com|microsoft\.com|mozilla\.org|apache\.org|opensource\.org|"
                          r"stackoverflow\.com|wikipedia\.org|youtube\.com|google\.com|aka\.ms|"
                          r"go\.microsoft\.com|docs\.|swagger\.io|openapis\.org|xmlsoap\.org|purl\.org|"
                          r"tempuri\.org|apple\.com|android\.com)$")
_PRIVATE = re.compile(r"^(127\.|10\.|192\.168\.|172\.(1[6-9]|2\d|3[01])\.|0\.0\.0\.0|\[?::1)|\.local$|\.internal$")

# vendor SDK / API host -> display name (order = priority)
SDKS: tuple = (
    ("Amazon Bedrock", re.compile(r"bedrock-runtime|bedrock_runtime|BedrockRuntime|client-bedrock|AmazonBedrock|"
                                  r"bedrock-agent")),
    ("Stripe", re.compile(r"(?m)^\s*import stripe\b|from stripe\b|using Stripe\b|from ['\"]stripe['\"]|"
                          r"require\(['\"]stripe['\"]\)|@stripe/|StripeConfiguration|api\.stripe\.com")),
    ("OpenAI", re.compile(r"(?m)^\s*(import openai|from openai\b)|using OpenAI\b|from ['\"]openai['\"]|"
                          r"api\.openai\.com|Azure\.AI\.OpenAI")),
    ("Anthropic", re.compile(r"(?m)^\s*(import anthropic|from anthropic\b)|@anthropic-ai/|api\.anthropic\.com")),
    ("Google Gemini", re.compile(r"generativelanguage\.googleapis\.com|google\.generativeai|@google/generative-ai")),
    ("Amazon S3", re.compile(r"client\(\s*['\"]s3['\"]|@aws-sdk/client-s3|AmazonS3Client|IAmazonS3\b")),
    ("Amazon SES", re.compile(r"client\(\s*['\"]ses(v2)?['\"]|AmazonSimpleEmailService|@aws-sdk/client-ses")),
    ("Twilio", re.compile(r"(?m)^\s*from twilio\b|using Twilio\b|from ['\"]twilio['\"]|api\.twilio\.com")),
    ("SendGrid", re.compile(r"(?m)^\s*from sendgrid\b|using SendGrid\b|@sendgrid/|api\.sendgrid\.com")),
    ("Firebase", re.compile(r"firebase_admin|FirebaseAdmin|from ['\"]firebase(/[\w-]+)?['\"]|fcm\.googleapis\.com")),
    ("PayPal", re.compile(r"api(-m)?\.(sandbox\.)?paypal\.com|PayPalCheckoutSdk|@paypal/")),
    ("Paymob", re.compile(r"accept\.paymob\.com|paymob", re.I)),
    ("Tap Payments", re.compile(r"api\.tap\.company")),
    ("Moyasar", re.compile(r"api\.moyasar\.com")),
    ("Zoom", re.compile(r"api\.zoom\.us|zoom\.us/oauth")),
    ("Dyte", re.compile(r"api\.(cluster\.)?dyte\.io")),
    ("Agora", re.compile(r"agora-rtc|AgoraRTC|api\.agora\.io|agora_token", re.I)),
    ("Vimeo", re.compile(r"api\.vimeo\.com")),
    ("Mux", re.compile(r"api\.mux\.com")),
    ("OneSignal", re.compile(r"onesignal\.com|OneSignal", re.I)),
    ("Pusher", re.compile(r"pusher\.com|from ['\"]pusher(-js)?['\"]")),
    ("Mailgun", re.compile(r"api\.mailgun\.net")),
    ("Cloudinary", re.compile(r"api\.cloudinary\.com|from ['\"]cloudinary['\"]")),
    ("Google Maps", re.compile(r"maps\.googleapis\.com")),
    ("Meta Graph API (WhatsApp)", re.compile(r"graph\.facebook\.com")),
)
VENDOR_HOSTS = {"stripe.com": "Stripe", "openai.com": "OpenAI", "anthropic.com": "Anthropic",
                "twilio.com": "Twilio", "sendgrid.com": "SendGrid", "paypal.com": "PayPal", "paymob.com": "Paymob",
                "tap.company": "Tap Payments", "moyasar.com": "Moyasar", "zoom.us": "Zoom", "dyte.io": "Dyte",
                "agora.io": "Agora", "vimeo.com": "Vimeo", "mux.com": "Mux", "onesignal.com": "OneSignal",
                "pusher.com": "Pusher", "mailgun.net": "Mailgun", "cloudinary.com": "Cloudinary",
                "facebook.com": "Meta Graph API (WhatsApp)"}
_HTTP_LIB = {".py": re.compile(r"(?m)^\s*(import|from)\s+(httpx|requests|aiohttp|urllib3)\b"),
             ".cs": re.compile(r"\bHttpClient\b|IHttpClientFactory")}
_CLASS_CLIENT = {".py": re.compile(r"(?m)^class\s+([A-Z]\w*?)(?:Api|API|Http)?Client\b"),
                 ".cs": re.compile(r"\bclass\s+([A-Z]\w*?)(?:Api|API|Http)?(?:Client|Gateway|Proxy)\b")}
_PY_FIELD = re.compile(r"(?m)^\s{2,8}([a-z_][a-z0-9_]*)\s*:\s*[^=\n]{1,80}?=\s*(.{0,200})$")
_PY_ENV = re.compile(r"os\.(?:getenv|environ\.get)\(\s*['\"]([A-Za-z_][A-Za-z0-9_]*)['\"]|"
                     r"os\.environ\[\s*['\"]([A-Za-z_][A-Za-z0-9_]*)['\"]\s*\]")
_PY_PREFIX = re.compile(r"env_prefix\s*=\s*['\"]([A-Za-z0-9_]+)['\"]")
_DOTENV = re.compile(r"(?m)^[ \t]*#?[ \t]*([A-Z][A-Z0-9_]{2,})[ \t]*=[ \t]*(\S*)")
_TS_ENV = re.compile(r"(?m)^\s*['\"]?([A-Za-z_]\w*)['\"]?\s*:\s*['\"\x60]([^'\"\x60]*)['\"\x60]")
_CS_CFG = re.compile(r"\[\s*\"([\w:]+)\"\s*\]|GetValue<string>\(\s*\"([\w:]+)\"")
_URL = re.compile(r"https?://([a-z0-9][a-z0-9.-]*\.[a-z]{2,})(?::\d+)?(/[^\s\"'\x60<>)\]]*)?", re.I)
_HDR = re.compile(r"['\"](X-[A-Za-z0-9-]{2,40}|Authorization|api-key|apikey|Api-Key|Ocp-Apim-Subscription-Key)['\"]")
_HDR_SECRETISH = re.compile(r"(?i)key|token|auth|secret|signature|tenant")
_PY_CONST_PATH = re.compile(r"(?m)^\s*([A-Z][A-Z0-9_]*)\s*(?::\s*\w+\s*)?=\s*['\"](/[^'\"\s]{0,160})['\"]")
_VERB_CONST = re.compile(r"\(\s*['\"](GET|POST|PUT|PATCH|DELETE)['\"]\s*,\s*(?:self\.)?([A-Z][A-Z0-9_]*)")
_VERB_LIT_PY = re.compile(r"\.(get|post|put|patch|delete)\(\s*f?['\"](/[^'\"\s]{0,160})['\"]")
_VERB_LIT_STR = re.compile(r"\(\s*['\"](GET|POST|PUT|PATCH|DELETE)['\"]\s*,\s*f?['\"](/[^'\"\s]{0,160})['\"]")
_CS_VERB = re.compile(r"\b(Get|Post|Put|Patch|Delete|Send)(?:AsJson|FromJson)?Async\(\s*\$?\"(/?[^\"\s{]"
                      r"[^\"\s]{0,160})\"")
_PY_DOC = re.compile(r"^\s*(?:#[^\n]*\n|\s)*[rubRUB]{0,2}(?:\"\"\"|''')\s*([^\n]+)")
_CS_DOC = re.compile(r"///\s*<summary>\s*(?:///\s*)?([^\n<]+)")
_ARABIC = re.compile(r"[\u0600-\u06FF]")
_SLASH_PAIR = re.compile(r"\b([A-Z][a-z]{2,20})\s*/\s*([A-Z][a-z]{2,20})\b")


def _norm(s: Any) -> str:
    return re.sub(r"[^a-z0-9]", "", str(s or "").lower())


def tokens(name: Any) -> list:
    """'AGENT_ORBIT_BASE_URL' / 'AiService:BaseUrl' / 'orbit_base_url' -> lower-case word tokens."""
    s = re.sub(r"([a-z])([A-Z])", r"\1 \2", str(name or ""))
    s = re.sub(r"([0-9])([A-Z][a-z])", r"\1 \2", s)
    s = re.sub(r"([A-Z]+)([A-Z][a-z])", r"\1 \2", s)
    return [t for t in re.split(r"[^A-Za-z0-9]+", s.lower()) if t]


def service_name(key: str, prefixes: Iterable = ()) -> str:
    """The service word(s) of a setting key: 'AGENT_ORBIT_BASE_URL' (env prefix AGENT_) -> 'orbit'."""
    k = str(key or "")
    for p in prefixes or ():
        if p and k.upper().startswith(str(p).upper()) and len(k) > len(p):
            k = k[len(p):]
            break
    if re.fullmatch(r"[A-Z0-9]{4,}", k):          # 'B2BAPIURL' -> 'B2B'
        k = _CAPS_SUFFIX.sub("", k)
    leaf_free = [t for t in tokens(k) if t not in _STOP]
    return "_".join(leaf_free[:3])


def _src_ok(rel: str) -> bool:
    return not _SKIP_PATH.search(rel) and not _TEST_PATH.search(rel)


def _is_config(rel: str) -> bool:
    b = rel.rsplit("/", 1)[-1].lower()
    return bool(re.fullmatch(r"appsettings[\w.-]*\.json", b) or b == ".env" or b.startswith(".env.")
                or b.endswith(".env") or re.fullmatch(r"environment[\w.-]*\.ts", b))


def _flatten(obj: Any, prefix: str, out: dict) -> None:
    if isinstance(obj, dict):
        for k, v in obj.items():
            _flatten(v, f"{prefix}:{k}" if prefix else str(k), out)
    elif isinstance(obj, (str, int, float, bool)) or obj is None:
        out[prefix] = "" if obj is None else str(obj)


def _json_loose(text: str) -> Any:
    t = re.sub(r"(?m)^\s*//[^\n]*$", "", text or "")
    t = re.sub(r",(\s*[}\]])", r"\1", t)
    try:
        return json.loads(t)
    except ValueError as e:
        _log.debug("external_scan_json_unreadable", error=str(e)[:80])
        return None


def _url_key(key: str) -> bool:
    leaf = re.split(r"[:.]", str(key or ""))[-1]
    return bool(_URL_LEAF.search(leaf)) and not _NOT_SERVICE.search(str(key))


def _secret_key(key: str) -> bool:
    leaf = re.split(r"[:.]", str(key or ""))[-1]
    return bool(_SECRET_LEAF.search(leaf))


def _config_pairs(rel: str, text: str) -> list:
    """[(key, value)] of one config file (values are only kept for URL keys by the caller)."""
    b = rel.rsplit("/", 1)[-1].lower()
    if b.endswith(".json"):
        flat: dict = {}
        _flatten(_json_loose(text), "", flat)
        return list(flat.items())
    if b.endswith(".ts"):
        return [(m.group(1), m.group(2)) for m in _TS_ENV.finditer(text or "")]
    return [(m.group(1), m.group(2).strip("\"'")) for m in _DOTENV.finditer(text or "")]


def _scan_settings(rel: str, text: str, out: dict) -> None:
    pairs: list = []
    if _is_config(rel):
        pairs = _config_pairs(rel, text)
    elif rel.endswith(".py"):
        if "BaseSettings" in text or "pydantic_settings" in text:
            pairs += [(m.group(1), m.group(2).split("#", 1)[0].strip().strip("\"'")) for m in _PY_FIELD.finditer(text)]
        pairs += [(m.group(1) or m.group(2), "") for m in _PY_ENV.finditer(text)]
        out["prefixes"].update(m.group(1) for m in _PY_PREFIX.finditer(text))
    elif rel.endswith(".cs"):
        pairs += [(m.group(1) or m.group(2), "") for m in _CS_CFG.finditer(text) if ":" in (m.group(1) or m.group(2))]
    for key, val in pairs:
        if not key or len(key) > 120:
            continue
        if _url_key(key):
            url = val if re.match(r"(?i)^https?://", val or "") else ""
            out["settings"].append({"file": rel, "key": key, "url": url[:200]})
        elif _secret_key(key):
            out["secrets"].append({"file": rel, "key": key})      # the NAME only, never the value


def _doc_line(rel: str, text: str) -> str:
    m = (_PY_DOC.match(text or "") if rel.endswith(".py") else _CS_DOC.search(text or ""))
    return re.sub(r"\s+", " ", m.group(1)).strip()[:220] if m else ""


def _paths(text: str, ext: str) -> list:
    out: list = []
    if ext == ".py":
        consts = {m.group(1): m.group(2) for m in _PY_CONST_PATH.finditer(text)}
        verbs: dict = {}
        for m in _VERB_CONST.finditer(text):
            verbs.setdefault(m.group(2), m.group(1))
        for name, path in consts.items():
            out.append({"method": verbs.get(name, ""), "path": path})
        for m in _VERB_LIT_PY.finditer(text):
            out.append({"method": m.group(1).upper(), "path": m.group(2)})
        for m in _VERB_LIT_STR.finditer(text):
            out.append({"method": m.group(1), "path": m.group(2)})
    elif ext == ".cs":
        for m in _CS_VERB.finditer(text):
            verb = m.group(1).upper()
            out.append({"method": "" if verb == "SEND" else verb, "path": "/" + m.group(2).lstrip("/")})
    seen, uniq = set(), []
    for p in out:
        k = (p["method"], p["path"])
        if k not in seen and not p["path"].startswith("//"):
            seen.add(k)
            uniq.append(p)
    return uniq[:60]


def _client_name(rel: str, text: str, ext: str) -> str:
    m = _CLASS_CLIENT[ext].search(text)
    if m:
        return m.group(1)
    parts = rel.split("/")
    stem = parts[-1].rsplit(".", 1)[0].lower()
    if stem in ("client", "api", "__init__", "http", "service") and len(parts) > 1:
        return parts[-2]
    if stem.endswith(("_client", "client")):
        return re.sub(r"_?client$", "", stem)
    return ""


def _scan_client(rel: str, text: str, out: dict) -> None:
    ext = "." + rel.rsplit(".", 1)[-1] if "." in rel else ""
    if ext not in _HTTP_LIB or not _HTTP_LIB[ext].search(text):
        return
    low = rel.lower()
    if ext == ".py" and not ("client" in low or "integrations/" in low or _CLASS_CLIENT[ext].search(text)):
        return
    if ext == ".cs" and not _CLASS_CLIENT[ext].search(text):
        return
    name = _client_name(rel, text, ext)
    if not service_name(name):
        return
    hdrs = sorted({h for h in _HDR.findall(text) if h == "Authorization" or _HDR_SECRETISH.search(h)})
    bearer = bool(re.search(r"Bearer\s", text))
    out["clients"].append({"file": rel, "name": name, "doc": _doc_line(rel, text), "headers": hdrs,
                           "bearer": bearer, "paths": _paths(text, ext)})


def _scan_sdks(rel: str, text: str, out: dict) -> None:
    for name, rx in SDKS:
        if rx.search(text):
            out["sdks"].setdefault(name, [])
            if len(out["sdks"][name]) < 5:
                out["sdks"][name].append(rel)


def _scan_hosts(rel: str, text: str, out: dict) -> None:
    if not _is_config(rel):
        return
    for m in _URL.finditer(text or ""):
        h = m.group(1).lower()
        if _HOST_IGNORE.search(h) or _PRIVATE.search(h):
            continue
        out["hosts"].setdefault(h, [])
        if len(out["hosts"][h]) < 3:
            out["hosts"][h].append(rel)


def scan(files: dict, repo: str = "") -> dict:
    """PURE. Raw external-service signals of ONE repo. Never raises."""
    out: dict = {"repo": repo, "settings": [], "secrets": [], "clients": [], "sdks": {}, "hosts": {},
                 "prefixes": set(), "paths_index": {}}
    pairs: dict = {}
    for rel, text in (files or {}).items():
        try:
            if not isinstance(text, str) or len(text) > MAX_FILE or not _src_ok(rel):
                continue
            if not (rel.endswith(_SRC) or _is_config(rel)):
                continue
            _scan_settings(rel, text, out)
            if rel.endswith((".py", ".cs")):
                _scan_client(rel, text, out)
            if not _is_config(rel) or rel.endswith(".ts"):
                _scan_sdks(rel, text, out)
            _scan_hosts(rel, text, out)
            out["paths_index"][rel] = tokens(rel.rsplit("/", 1)[-1].rsplit(".", 1)[0])
            for m in _SLASH_PAIR.finditer(text):
                k = f"{m.group(1)}/{m.group(2)}"
                if k in pairs or len(pairs) < 400:
                    pairs[k] = pairs.get(k, 0) + 1
        except Exception as e:  # noqa: BLE001 - one odd file never stops the scan
            _log.debug("external_scan_file_failed", file=rel[:120], error=type(e).__name__)
            out["errors"] = out.get("errors", 0) + 1
    out["prefixes"] = sorted(out["prefixes"])
    out["slash_pairs"] = pairs
    return out


# ── merge across the workspace ───────────────────────────────────────────────

def _proj_norms(projects: Iterable) -> list:
    out = []
    for p in projects or []:
        if not isinstance(p, dict):
            continue
        names = [p.get("name"), p.get("repo"), str(p.get("repo") or "").rsplit("/", 1)[-1]] + list(p.get("aliases") or [])
        out.append((str(p.get("name") or p.get("repo") or ""), {_norm(n) for n in names if _norm(n)}))
    return out


def _sib1(n: str, projects: Iterable) -> str:
    if len(n) < 2:
        return ""
    for pname, norms in _proj_norms(projects):
        for pn in norms:
            if n == pn or (pn.startswith(n) and (len(n) >= 4 or re.search(r"\d", n))) or (len(pn) >= 4 and pn in n) \
                    or (len(n) >= 6 and n in pn):
                return pname
    return ""


def sibling_of(name: str, projects: Iterable) -> str:
    """The workspace project a service word names ('' = none): v1 -> v1API, V1Auth -> v1API, superagent."""
    hit = _sib1(_norm(name), projects)
    if hit:
        return hit
    for t in tokens(name):                       # 'V1Auth' / 'example_v1': a token with a digit names the repo
        if re.search(r"\d", t) and (hit := _sib1(_norm(t), projects)):
            return hit
    return ""


def doc_names_project(doc: str, projects: Iterable) -> str:
    """A client whose doc line names a workspace project ("client for the New API Management service") talks to
    that sibling repo, not to an outside service."""
    low = re.sub(r"\s+", " ", str(doc or "").lower())
    for p in projects or []:
        n = re.sub(r"\s+", " ", str((p or {}).get("name") or "").lower()).strip()
        if len(n) >= 6 and re.search(r"(?<![a-z0-9])" + re.escape(n) + r"(?![a-z0-9])", low):
            return str(p.get("name"))
    return ""


def vendor_word(name: str) -> str:
    """'OpenAICompatLLM' -> 'OpenAI', 'Tap' -> 'Tap Payments', 'SES_HOST' -> 'Amazon SES' ('' = none)."""
    toks = tokens(name)
    low = _norm(name)
    for w, v in VENDOR_WORDS.items():
        if w in toks or (len(w) >= 5 and w in low):
            return v
    return ""


def _vendor_of_host(host: str) -> str:
    h = (host or "").lower()
    for dom, name in VENDOR_HOSTS.items():
        if h == dom or h.endswith("." + dom):
            return name
    if "amazonaws.com" in h and "bedrock" in h:
        return "Amazon Bedrock"
    return ""


def _host_of(url: str) -> str:
    m = _URL.match(url or "")
    return m.group(1).lower() if m else ""


def _display(word: str) -> str:
    w = str(word or "").replace("_", " ").strip()
    return w[:1].upper() + w[1:] if w and not any(c.isupper() for c in w) else w


def _new(key: str, name: str) -> dict:
    return {"key": key, "name": name, "aliases": [], "maybe_aliases": [], "what": "", "signals": [],
            "settings": [], "secrets": [], "auth": {}, "paths": [], "used_by": [], "mentions": [], "hosts": [],
            "score": 0}


def _add(c: dict, field: str, row: dict, cap: int = 12) -> None:
    if row not in c[field] and len(c[field]) < cap:
        c[field].append(row)


def _aliases_from(doc: str, name: str) -> list:
    out = []
    for m in re.finditer(re.escape(name) + r"\s*\(([^()]{1,30})\)", doc or "", re.I):
        a = m.group(1).strip()
        if _ARABIC.search(a) or re.fullmatch(r"[A-Z][\w -]{1,28}", a):
            out.append(a)
    return out


def _cand(cands: dict, word: str, display: str) -> dict:
    k = _norm(word)
    if k not in cands:
        cands[k] = _new(k, display)
    return cands[k]


def _merge_clients(cands: dict, repo: str, sc: dict, projects: list) -> None:
    for cl in sc.get("clients") or []:
        word = service_name(cl["name"])
        if not word or sibling_of(cl["name"], projects) or doc_names_project(cl.get("doc") or "", projects):
            continue
        vendor = vendor_word(cl["name"])
        disp = vendor or _display(re.sub(r"(?i)(api|http)?client$", "", cl["name"]) or word)
        c = _cand(cands, vendor or word, disp)
        c["signals"].append("client")
        c["score"] += 6
        _add(c, "used_by", {"repo": repo, "file": cl["file"]})
        if cl.get("doc") and not c["what"]:
            c["what"] = cl["doc"].strip("\"' ")
        for a in _aliases_from(cl.get("doc") or "", c["name"]):
            if a not in c["aliases"]:
                c["aliases"].append(a)
        hdr = next((h for h in cl.get("headers") or [] if h != "Authorization"), "")
        if hdr and not c["auth"]:
            c["auth"] = {"scheme": "header", "header": hdr}
        elif cl.get("bearer") and not c["auth"]:
            c["auth"] = {"scheme": "bearer", "header": "Authorization"}
        for p in cl.get("paths") or []:
            _add(c, "paths", {**p, "repo": repo, "file": cl["file"]}, cap=60)


def _reg(host: str) -> str:
    parts = (host or "").lower().split(".")
    return ".".join(parts[-3:]) if len(parts) >= 3 and len(parts[-2]) <= 3 and len(parts[-1]) == 2 \
        else ".".join(parts[-2:])


def own_domains(scans: dict, projects: list) -> set:
    """Registered domains of the tenant's OWN apps: a URL a sibling-bound setting points to, or a domain seen
    with 3+ different sub-domains in the config (www. / panel. / study. / v1.example-academy.test)."""
    own: set = set()
    subs: dict = {}
    for sc in (scans or {}).values():
        pre = sc.get("prefixes") or []
        for s in sc.get("settings") or []:
            h = _host_of(s.get("url") or "")
            if not h or _vendor_of_host(h):
                continue
            subs.setdefault(_reg(h), set()).add(h)
            if sibling_of(service_name(s["key"], pre), projects):
                own.add(_reg(h))
        for h in (sc.get("hosts") or {}):
            if not _vendor_of_host(h):
                subs.setdefault(_reg(h), set()).add(h)
    return own | {d for d, hs in subs.items() if len(hs) >= 3}


def _merge_settings(cands: dict, repo: str, sc: dict, projects: list, own: frozenset = frozenset()) -> None:
    pre = sc.get("prefixes") or []
    for s in sc.get("settings") or []:
        word = service_name(s["key"], pre)
        host = _host_of(s.get("url") or "")
        vendor = _vendor_of_host(host) or vendor_word(word)
        if vendor:
            word = vendor
        if not word or (not vendor and (sibling_of(word, projects) or _norm(word) in _GENERIC)):
            continue
        if not vendor and host and _reg(host) in own:
            continue                              # the tenant's own domain = one of its own apps
        c = _cand(cands, word, vendor or _display(word))
        if "setting" not in c["signals"]:
            c["signals"].append("setting")
            c["score"] += 3
        _add(c, "settings", {"repo": repo, "file": s["file"], "key": s["key"], **({"url": s["url"]} if s.get("url") else {})})
        if host and not _PRIVATE.search(host) and host not in c["hosts"]:
            c["hosts"].append(host)
    for s in sc.get("secrets") or []:
        word = service_name(re.sub(r"(?i)(api_?key|apikey|secret(_?access_?key)?|token|password|access_?key(_id)?|"
                                   r"client_?secret|private_?key)$", "", s["key"]), pre)
        c = cands.get(_norm(vendor_word(word) or word)) if word else None
        if c is not None:
            _add(c, "secrets", {"repo": repo, "file": s["file"], "key": s["key"]}, cap=6)


def _merge_sdks(cands: dict, repo: str, sc: dict) -> None:
    for name, files in (sc.get("sdks") or {}).items():
        c = _cand(cands, name, name)
        if "sdk" not in c["signals"]:
            c["signals"].append("sdk")
            c["score"] += 2
        for f in files[:3]:
            _add(c, "used_by", {"repo": repo, "file": f})


def _merge_hosts(cands: dict, repo: str, sc: dict, known_hosts: set) -> None:
    """A literal vendor URL in config adds to that vendor (unknown hosts alone are too noisy to list)."""
    for host, files in (sc.get("hosts") or {}).items():
        vendor = _vendor_of_host(host)
        if host in known_hosts or not vendor:
            continue
        c = _cand(cands, vendor, vendor)
        if "host" not in c["signals"]:
            c["signals"].append("host")
            c["score"] += 1
        if host not in c["hosts"]:
            c["hosts"].append(host)
        _add(c, "used_by", {"repo": repo, "file": files[0]})


def _mentions(cands: dict, scans: dict) -> None:
    for c in cands.values():
        if "client" not in c["signals"] and "setting" not in c["signals"]:
            continue
        word = c["key"]
        if len(word) < 3 or word in _GENERIC:
            continue
        own = {(u["repo"], u["file"]) for u in c["used_by"]}
        for repo, sc in scans.items():
            for rel, toks in (sc.get("paths_index") or {}).items():
                if word in toks and (repo, rel) not in own:
                    _add(c, "mentions", {"repo": repo, "file": rel}, cap=8)


def maybe_aliases(cands: dict, scans: dict) -> None:
    """'Orbit/Atlas' or 'Orbit / Atlas' written twice or more in the code -> 'Atlas' may be another name for it."""
    pairs: dict = {}
    for sc in (scans or {}).values():
        for k, n in (sc.get("slash_pairs") or {}).items():
            pairs[k] = pairs.get(k, 0) + int(n or 0)
    for c in cands.values():
        if "client" not in c["signals"] or len(c["name"]) < 3:
            continue
        nm = c["name"].lower()
        counts: dict = {}
        for k, n in pairs.items():
            a, b = k.split("/", 1)
            other = b if a.lower() == nm else a if b.lower() == nm else ""
            if other and other.lower() != nm and other.lower() not in _STOP and other.lower() not in _ALIAS_STOP:
                counts[other] = counts.get(other, 0) + n
        c["maybe_aliases"] = [a for a, n in sorted(counts.items(), key=lambda kv: -kv[1]) if n >= 2
                              and a not in c["aliases"]][:3]


def merge(scans: dict, projects: Optional[list] = None) -> list:
    """PURE. Candidate external services of the workspace, strongest first. Never raises."""
    try:
        projects = list(projects or [])
        cands: dict = {}
        for repo, sc in sorted((scans or {}).items()):
            _merge_clients(cands, repo, sc, projects)
        own = frozenset(own_domains(scans or {}, projects))
        for repo, sc in sorted((scans or {}).items()):
            _merge_settings(cands, repo, sc, projects, own)
            _merge_sdks(cands, repo, sc)
        known = {h for c in cands.values() for h in c["hosts"]}
        for repo, sc in sorted((scans or {}).items()):
            _merge_hosts(cands, repo, sc, known)
        _mentions(cands, scans or {})
        maybe_aliases(cands, scans or {})
        out = [c for c in cands.values() if c["score"] > 0]
        for c in out:
            c["signals"] = sorted(set(c["signals"]), key=["client", "setting", "sdk", "host"].index)
        return sorted(out, key=lambda c: (-c["score"], c["name"].lower()))
    except Exception as e:  # noqa: BLE001 - discovery is advisory: nothing found beats a crash
        _log.warning("external_merge_failed", error=str(e)[:160])
        return []


def compact_scan(sc: dict) -> dict:
    """The scan as stored next to route_truth facts (JSON-safe, bounded)."""
    s = dict(sc or {})
    s["paths_index"] = {k: v for k, v in list((s.get("paths_index") or {}).items())[:6000]}
    s["slash_pairs"] = {k: v for k, v in (s.get("slash_pairs") or {}).items() if v >= 2}
    return s


__all__ = ["SDKS", "compact_scan", "maybe_aliases", "merge", "scan", "service_name", "sibling_of", "tokens"]
