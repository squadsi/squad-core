"""security/secret_redactor.py — the ONE secret detector/redactor for indexed content.

Every write path that persists customer-derived text (atlas rows + links,
code_index, code_embeddings, atlas_topics, vibe/workspace files, workspace
memory, lessons, decision_log, jev_calls, inventory reports, LLM request logs,
kickoff/plan prompts) runs its text through this module BEFORE it is stored,
embedded or sent to a model. Pinned by tests/test_secret_redaction_guard.py
(a write path that bypasses the redactor fails CI).

Design
  * gitleaks-style vendor rules (AWS, Azure, GCP, Stripe, OpenAI, Anthropic,
    Slack, GitHub, GitLab, SendGrid, Twilio, npm, HuggingFace, Telegram, JWT,
    private keys) — replaced wherever they appear;
  * credentials inside connection strings / URLs (user:pass@host,
    Password=...;, AccountKey=...);
  * key-name heuristics (*key*, *secret*, *token*, *password*, *credential*,
    connection strings ...) with an entropy/shape check on the value so
    token = "auth_token" identifiers stay;
  * config files (appsettings*.json, .env*, *.config, web.config, secrets.*,
    *.pem/*.key ...) get every string VALUE masked, key names kept.

Replacement marker: «redacted:<type>» — key names are always kept. The marker
never matches any rule, so redaction is idempotent (re-running over
already-redacted text changes nothing — the purge job relies on that).

Never log or return the matched values: callers only ever see the redacted
text and a Counter of detector-type -> hits.
"""
from __future__ import annotations

import json
import logging
import math
import re
from collections import Counter
from typing import Any, Iterable, Optional

MARK_PREFIX = "«redacted:"


def mark(kind: str) -> str:
    return f"{MARK_PREFIX}{kind}»"


# ── vendor / structural rules (always on) ────────────────────────────────
# (type, compiled pattern, group to replace — 0 = whole match)
_VENDOR_RULES: list[tuple[str, re.Pattern, int]] = [
    ("private_key", re.compile(
        r"-----BEGIN[ A-Z0-9_-]{0,40}PRIVATE KEY(?: BLOCK)?-----"
        r"(?:[\s\S]*?-----END[ A-Z0-9_-]{0,40}PRIVATE KEY(?: BLOCK)?-----|[\s\S]*\Z)"), 0),
    ("putty_private_key", re.compile(r"PuTTY-User-Key-File-\d: [\s\S]*?Private-MAC: [0-9a-f]+"), 0),
    ("aws_access_key", re.compile(
        r"\b(?:AKIA|ASIA|AGPA|AIDA|AROA|AIPA|ANPA|ANVA|A3T[A-Z0-9])[A-Z0-9]{16}\b"), 0),
    ("github_token", re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{30,255}|github_pat_[A-Za-z0-9_]{40,255})"), 0),
    ("gitlab_token", re.compile(r"\bgl(?:pat|dt|rt|ptt|soat)-[A-Za-z0-9_-]{20,}"), 0),
    ("slack_webhook", re.compile(
        r"https://hooks\.slack(?:-gov)?\.com/(?:services|workflows|triggers)/[A-Za-z0-9+/_-]{20,}"), 0),
    ("slack_token", re.compile(r"\bxox[abposre]-(?:\d+-)?[A-Za-z0-9-]{10,}"), 0),
    ("slack_app_token", re.compile(r"\bxapp-\d-[A-Z0-9]+-\d+-[a-z0-9]+", re.I), 0),
    ("stripe_key", re.compile(r"\b(?:sk|rk)_(?:live|test|prod)_[A-Za-z0-9]{10,}"), 0),
    ("stripe_webhook_secret", re.compile(r"\bwhsec_[A-Za-z0-9]{16,}"), 0),
    ("anthropic_key", re.compile(r"\bsk-ant-(?:api|admin|sid)\d{2}-[A-Za-z0-9_-]{20,}"), 0),
    ("openai_key", re.compile(
        r"\bsk-(?:proj-|svcacct-|admin-|None-)?(?:[A-Za-z0-9_-]{20,}T3BlbkFJ[A-Za-z0-9_-]{20,}"
        r"|[A-Za-z0-9_-]{32,})"), 0),
    ("google_api_key", re.compile(r"\bAIza[0-9A-Za-z_-]{30,}"), 0),
    ("gcp_oauth_secret", re.compile(r"\bGOCSPX-[A-Za-z0-9_-]{20,}"), 0),
    ("azure_storage_key", re.compile(r"(?i)(AccountKey\s*=\s*)([A-Za-z0-9+/]{40,}={0,2})"), 2),
    ("azure_sas_signature", re.compile(r"(?i)([?&;]sig=)([A-Za-z0-9%+/=]{20,})"), 2),
    ("azure_shared_access_key", re.compile(r"(?i)(SharedAccessKey\s*=\s*)([A-Za-z0-9+/]{20,}={0,2})"), 2),
    ("azure_client_secret", re.compile(
        r"(?<![A-Za-z0-9_~.-])[A-Za-z0-9_~.]{3}\dQ~[A-Za-z0-9_~.-]{31,34}(?![A-Za-z0-9_~.-])"), 0),
    ("sendgrid_key", re.compile(r"\bSG\.[A-Za-z0-9_-]{16,32}\.[A-Za-z0-9_-]{30,64}"), 0),
    ("twilio_key", re.compile(r"\bSK[0-9a-fA-F]{32}\b"), 0),
    ("mailgun_key", re.compile(r"\bkey-[0-9a-z]{32}\b"), 0),
    ("npm_token", re.compile(r"\bnpm_[A-Za-z0-9]{36}\b"), 0),
    ("huggingface_token", re.compile(r"\bhf_[A-Za-z0-9]{30,}\b"), 0),
    ("telegram_bot_token", re.compile(r"\b\d{8,10}:AA[A-Za-z0-9_-]{30,}"), 0),
    ("shopify_token", re.compile(r"\bshp(?:at|ca|pa|ss)_[a-fA-F0-9]{32}\b"), 0),
    ("jwt", re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}"), 0),
    # scheme://user:password@host — keep scheme/user/host, mask the password
    ("url_credentials", re.compile(
        r"(?i)\b([a-z][a-z0-9+.-]{1,30}://[^\s:/@\"'<>]{1,128}:)([^\s@/\"'<>]{1,256})(@)"), 2),
    # ADO/ODBC-style connection strings: Password=...; Pwd=...
    ("connection_string_password", re.compile(
        r"(?i)([;\"']\s*(?:password|pwd|user\s*password)\s*=\s*)([^;\"'\s][^;\"'\r\n]*)"), 2),
]

# ── key-name heuristic ───────────────────────────────────────────────────
_KEY_WORDS = (
    r"api[_.-]?key|apikey|secret|token|passw(?:or)?d|passwd|pwd|passphrase|credential|"
    r"private[_.-]?key|access[_.-]?key|client[_.-]?secret|auth[_.-]?key|signing[_.-]?key|"
    r"encryption[_.-]?key|master[_.-]?key|account[_.-]?key|conn(?:ection)?[_.-]?str(?:ing)?|"
    r"connectionstring|dsn|webhook[_.-]?url|bearer|session[_.-]?key|cookie[_.-]?secret|salt"
)
_KEY_NAME_RE = re.compile(rf"(?i)(?:{_KEY_WORDS})")
# dict keys that look secret-ish but hold non-secret metadata
_SAFE_KEY_RE = re.compile(
    r"(?i)^(?:.*_(?:count|counts|len|length|limit|max|min|type|types|kind|name|names|id|ids|"
    r"env|var|header|field|label|url_env|ttl|expiry|expires(?:_at)?|at|set|present|configured|"
    r"source|path|file|ref|hint)|(?:max_|min_|num_|n_)tokens?|tokens(?:_in|_out|_used|_total)?|"
    r"token_(?:in|out|used|total)|"
    r"token_?usage|input_tokens|output_tokens|tokens_(?:in|out)|key|keys|has_.*|is_.*|.*_enabled)$")

# assignment forms:  KEY = "v"   KEY: 'v'   "KEY": "v"   KEY=v (line)   <KEY>v</KEY>
_ASSIGN_QUOTED = re.compile(
    rf"(?i)((?:[\"']?)[A-Za-z0-9_.\-:\[\]]*(?:{_KEY_WORDS})[A-Za-z0-9_.\-]*(?:[\"']?)\s*"
    r"(?::=|=>|==|=|:)\s*(?:@|r|b|f|u|new\s+string\()?)"
    r"(\"(?:[^\"\\\r\n]|\\.){0,512}(?:\"|(?=\r?\n)|\Z)|'(?:[^'\\\r\n]|\\.){0,512}(?:'|(?=\r?\n)|\Z)"
    r"|`[^`\r\n]{0,512}(?:`|(?=\r?\n)|\Z))")
_ASSIGN_BARE = re.compile(
    rf"(?im)^(\s*(?:export\s+|set\s+|-\s+)?[A-Za-z0-9_.\-]*(?:{_KEY_WORDS})[A-Za-z0-9_.\-]*\s*[:=]\s*)"
    r"([^\s\"'`#;,(){}\[\]<>][^\s\"'`#;,(){}\[\]<>]{3,})\s*$")
# bare "*key" names (key, stripeKey, SIGNING_KEY …) are common for non-secrets
# (dict keys, cache keys) — only a long, high-entropy literal counts.
_ASSIGN_KEYISH = re.compile(
    r"(?i)((?:[\"']?)[A-Za-z0-9_.\-]*key(?:[\"']?)\s*(?::=|=>|=|:)\s*(?:@|r|b|f|u)?)"
    r"(\"(?:[^\"\\\r\n]|\\.){0,512}(?:\"|(?=\r?\n)|\Z)|'(?:[^'\\\r\n]|\\.){0,512}(?:'|(?=\r?\n)|\Z))")
# Password=… / Pwd=… at the start of a string/line or after whitespace (an ADO
# connection-string fragment) — no spaces around "=", unlike code assignments.
_CONN_PW_BARE = re.compile(
    r"(?i)((?:^|(?<=[\s\[(]))(?:password|pwd|user\s*password)=)([^;\"'\s][^;\"'\s]*)")
_LINE_PREFILTER = re.compile(rf"(?i)(?:{_KEY_WORDS}|key)")
# which "*key" names may hold a credential: bare "key" or a vendor/role prefix.
# Internal identifiers (atlas_key, subject_key, cache_key, idempotency_key …) never match.
_KEYISH_NAME_RE = re.compile(
    r"(?i)^(?:key|[a-z0-9_.-]*?(?:license|subscription|app|consumer|functions|instrumentation|maps|search|"
    r"admin|primary|secondary|storage|shared|publishable|merchant|partner|integration|webhook|signing|"
    r"private|secret|access|auth|api|master|encryption|account|session|service|client|stripe|twilio|"
    r"sendgrid|mailgun|openai|google|azure|firebase|algolia|mapbox|pusher|recaptcha|captcha|site|hmac|"
    r"jwt|crypto|cipher|aes|rsa|license)[_.-]?key)$")
_KEY_LITERAL_RE = re.compile(r"[A-Za-z0-9+/=_\-]{16,}")


def _keyish_name(text: str) -> bool:
    m = re.findall(r"[A-Za-z0-9_\-]+", text or "")
    return bool(m) and bool(_KEYISH_NAME_RE.match(m[-1]))


def _keyish_value_ok(name_text: str, value: str) -> bool:
    """Strict literal check; a BARE "key" (dict keys, cache keys, our own
    "v1_<sha>" atlas keys) additionally needs base64-style mixed case — hex
    digests and ids under a bare "key" are identifiers, not credentials."""
    if not plausible_secret(value, strict=True):
        return False
    m = re.findall(r"[A-Za-z0-9_\-]+", name_text or "")
    if m and m[-1].lower() == "key":
        return bool(re.search(r"[a-z]", value) and re.search(r"[A-Z]", value))
    return True
_XML_SECRET_ELEM = re.compile(
    rf"(?i)(<([A-Za-z0-9_.:-]*(?:{_KEY_WORDS})[A-Za-z0-9_.:-]*)(?:\s[^>]*)?>)([^<\r\n]{{4,512}})(</\2>)")
_XML_SECRET_ATTR = re.compile(
    rf"(?i)(\s[A-Za-z0-9_.:-]*(?:{_KEY_WORDS})[A-Za-z0-9_.:-]*\s*=\s*)(\"[^\"]{{4,512}}\"|'[^']{{4,512}}')")

_PLACEHOLDER_RE = re.compile(
    r"(?i)^(?:\$\{[^}]*\}?|\{\{[^}]*\}?\}?|\{[^}]*\}?|<[^>]*>?|%[A-Za-z0-9_]+%|\$\([^)]*\)?|\$[A-Za-z_][A-Za-z0-9_]*|"
    r"#\{[^}]*\}|x+|\*+|\.+|-+|_+|0+|null|none|nil|true|false|undefined|string|str|"
    r"process\.env\..*|os\.environ.*|os\.getenv.*|env\(.*|getenv.*|environment\..*|"
    r"configuration\[.*|config\[.*|settings\..*|\[.*\]|bearer|basic|token|password|secret|"
    r"apikey|api_key|key|changeme|change_me|redacted|hidden|masked|example|sample|test|dummy|"
    r"placeholder|todo|tbd|n/?a)$")
_PLACEHOLDER_WORDS = re.compile(r"(?i)(your[_ -]?|placeholder|example\.com|_here\b|<your|replace[_ -]?me|xxxx)")
_IDENT_LIKE = re.compile(
    r"^(?:_?[a-z][a-z_.\-/]*|_[a-z][a-z0-9_]*|(?:\.{0,2}/|~/)[a-z0-9_.\-/]+|[A-Z][A-Z0-9_]*[A-Z_]|[a-z]+(?:[A-Z][a-z]+)+|[A-Z][a-z]+(?:[A-Z][a-z]+)*|"
    r"[a-z][a-z0-9]*(?:[._-][a-z][a-z0-9]*)+|https?://[^\s:@]+)$")


_TEMPLATE_RE = re.compile(r"\{[^{}]*\}|%\(\w+\)s|%s")
_NAMESPACE_RE = re.compile(r"^[a-z0-9_]+(?::[a-z0-9_.*-]+)+:?$")


def shannon_entropy(s: str) -> float:
    if not s:
        return 0.0
    n = len(s)
    return -sum((c / n) * math.log2(c / n) for c in Counter(s).values())


def _strip_quotes(v: str) -> tuple[str, str, str]:
    if v and v[0] in "\"'`":
        q = v[0]
        if len(v) >= 2 and v[-1] == q:
            return q, v[1:-1], q
        return q, v[1:], ""
    return "", v, ""


def plausible_secret(value: str, *, strict: bool = False) -> bool:
    """Is a value next to a secret-looking key name a real secret literal?"""
    v = (value or "").strip()
    if not v or MARK_PREFIX in v or v.startswith("«"):   # « = our (possibly truncated) marker
        return False
    if len(v) < (8 if strict else 4):
        return False
    if " " in v:
        # free text ("Enter your password") is never a credential literal
        return False
    if _PLACEHOLDER_RE.match(v) or _PLACEHOLDER_WORDS.search(v):
        return False
    if _IDENT_LIKE.match(v) or _TEMPLATE_RE.search(v) or _NAMESPACE_RE.match(v):
        return False
    if strict:
        # a bare key literal: one token of key-alphabet chars (no paths, no "a:b" ids)
        if not _KEY_LITERAL_RE.fullmatch(v) or shannon_entropy(v) < 3.5:
            return False
        classes = sum(bool(re.search(p, v)) for p in (r"[a-z]", r"[A-Z]", r"\d", r"[^A-Za-z0-9]"))
        return classes >= 3 and bool(re.search(r"\d", v))
    # short/medium values: need some character variety (digit / symbol / mixed case)
    classes = sum(bool(re.search(p, v)) for p in (r"[a-z]", r"[A-Z]", r"\d", r"[^A-Za-z0-9]"))
    return classes >= 2 or shannon_entropy(v) >= 3.0


def _key_type(key_text: str) -> str:
    k = key_text.lower()
    for word, t in (("connection", "connection_string"), ("connstr", "connection_string"),
                    ("dsn", "connection_string"), ("private", "private_key"),
                    ("passw", "password"), ("pwd", "password"), ("passphrase", "password"),
                    ("client_secret", "client_secret"), ("clientsecret", "client_secret"),
                    ("secret", "secret"), ("token", "token"), ("bearer", "token"),
                    ("webhook", "webhook_url"), ("credential", "credential"),
                    ("salt", "secret")):
        if word in k:
            return t
    return "api_key"


# ── config files: every value masked ─────────────────────────────────────
_CONFIG_NAME_RE = re.compile(
    r"(?i)(?:^|/)(?:appsettings[^/]*\.json|local\.settings\.json|usersecrets\.json|secrets?(?:\.[^/]*)?"
    r"|[^/]*\.secrets?(?:\.[^/]*)?|\.env(?:\.[^/]*)?|[^/]*\.env|[^/]*\.config|web\.config|app\.config"
    r"|[^/]*\.pem|[^/]*\.key|[^/]*\.p12|[^/]*\.pfx|[^/]*\.jks|[^/]*\.keystore|id_(?:rsa|dsa|ecdsa|ed25519)(?![^/]*\.pub$)[^/]*"
    r"|[^/]*\.tfvars(?:\.json)?|\.npmrc|\.pypirc|\.netrc|\.git-credentials|credentials(?:\.json)?"
    r"|service[-_]?account[^/]*\.json|[^/]*firebase[^/]*adminsdk[^/]*\.json|application(?:-[^/]*)?\.properties"
    r"|application(?:-[^/]*)?\.ya?ml|settings\.local\.py|local_settings\.py)$")
_KEY_FILE_RE = re.compile(
    r"(?i)(?:^|/)(?:[^/]*\.(?:pem|key|p12|pfx|jks|keystore)|id_(?:rsa|dsa|ecdsa|ed25519)(?!\.pub)[^/]*)$")
_JSON_STRING = re.compile(r"\"((?:[^\"\\\r\n]|\\.)*)(\"|(?=\r?\n)|\Z)(\s*:)?")
_LINE_KV = re.compile(
    r"(?m)^(\s*(?:export\s+|-\s+)?[\"']?[A-Za-z0-9_.\-\[\]/]+[\"']?\s*(?:=|:)(?!//)[ \t]*)"
    r"(?![|>&*!{\[\r\n#])([^\r\n]*?)(\s*(?:#[^\r\n]*)?)$")
_XML_VALUE_ATTR = re.compile(
    r"(?i)(\s(?:value|connectionString|password|pwd|secret|token|apikey|key[A-Za-z]*value)\s*=\s*)"
    r"(\"[^\"]*\"|'[^']*')")
_XML_TEXT = re.compile(r">([^<>\r\n]*[^<>\s][^<>\r\n]*)<")


def is_config_path(path: Optional[str]) -> bool:
    if not path:
        return False
    p = str(path).replace("\\", "/")
    base = p.rsplit("/", 1)[-1].lower()
    if base.startswith(".env") and base.endswith((".example", ".sample", ".template", ".dist")):
        # documented templates — still scanned by the rules, values kept readable
        return False
    return bool(_CONFIG_NAME_RE.search(p))


def _mask_config(text: str, path: str, counts: Counter) -> str:
    p = str(path).replace("\\", "/")
    base = p.rsplit("/", 1)[-1].lower()
    if _KEY_FILE_RE.search(p):
        if text.strip() and MARK_PREFIX not in text:
            counts["private_key_file"] += 1
            return mark("private_key")
        return text
    stripped = text.lstrip()
    if base.endswith(".json") or stripped[:1] in ("{", "["):
        def _js(m: re.Match) -> str:
            body, close, colon = m.group(1), m.group(2), m.group(3)
            if colon:  # a key
                return m.group(0)
            if not body or MARK_PREFIX in body:
                return m.group(0)
            counts["config_value"] += 1
            return f"\"{mark('config_value')}{close}"
        return _JSON_STRING.sub(_js, text)
    if base.endswith((".config", ".xml")) or stripped[:1] == "<":
        def _xa(m: re.Match) -> str:
            q, body, close = _strip_quotes(m.group(2))
            if not body or MARK_PREFIX in body:
                return m.group(0)
            counts["config_value"] += 1
            return f"{m.group(1)}{q}{mark('config_value')}{close}"
        out = _XML_VALUE_ATTR.sub(_xa, text)

        def _xt(m: re.Match) -> str:
            if MARK_PREFIX in m.group(1):
                return m.group(0)
            counts["config_value"] += 1
            return f">{mark('config_value')}<"
        return _XML_TEXT.sub(_xt, out)

    def _kv(m: re.Match) -> str:
        val = m.group(2)
        if not val.strip() or MARK_PREFIX in val:
            return m.group(0)
        q, body, close = _strip_quotes(val.strip())
        if not body:
            return m.group(0)
        counts["config_value"] += 1
        return f"{m.group(1)}{q}{mark('config_value')}{close}{m.group(3)}"
    return _LINE_KV.sub(_kv, text)


# ── public API ───────────────────────────────────────────────────────────

def redact_text_counts(text: Any, *, path: Optional[str] = None) -> tuple[Any, Counter]:
    """(redacted_text, Counter(type -> hits)). Non-strings pass through."""
    counts: Counter = Counter()
    if not isinstance(text, str) or not text:
        return text, counts
    out = text
    # Config masking is skipped for text that already carries our marker: it was
    # produced by this redactor (path-aware), and a FRAGMENT of it (a 300-char
    # embedding snippet starting mid-string) flips JSON quote parity, so key names
    # would look like values. Vendor + key-name rules below still apply.
    if path and is_config_path(path) and MARK_PREFIX not in out:
        out = _mask_config(out, path, counts)
    for kind, pat, grp in _VENDOR_RULES:
        if grp == 0:
            def _w(m: re.Match, _k: str = kind) -> str:
                if MARK_PREFIX in m.group(0):
                    return m.group(0)
                counts[_k] += 1
                return mark(_k)
            out = pat.sub(_w, out)
        else:
            def _g(m: re.Match, _k: str = kind, _grp: int = grp) -> str:
                val = m.group(_grp)
                q, body, close = _strip_quotes(val)
                if not body.strip() or MARK_PREFIX in val or _PLACEHOLDER_RE.match(body.strip()):
                    return m.group(0)
                counts[_k] += 1
                s, e = m.span(_grp)
                b0 = m.start(0)
                g0 = m.group(0)
                return g0[: s - b0] + q + mark(_k) + close + g0[e - b0:]
            out = pat.sub(_g, out)

    def _aq(m: re.Match) -> str:
        q, body, close = _strip_quotes(m.group(2))
        if not plausible_secret(body):
            return m.group(0)
        t = _key_type(m.group(1))
        counts[t] += 1
        return f"{m.group(1)}{q}{mark(t)}{close}"

    def _ab(m: re.Match) -> str:
        if not plausible_secret(m.group(2)):
            return m.group(0)
        t = _key_type(m.group(1))
        counts[t] += 1
        return f"{m.group(1)}{mark(t)}"

    def _xe(m: re.Match) -> str:
        if not plausible_secret(m.group(3)):
            return m.group(0)
        t = _key_type(m.group(2))
        counts[t] += 1
        return f"{m.group(1)}{mark(t)}{m.group(4)}"

    def _xattr(m: re.Match) -> str:
        q, body, close = _strip_quotes(m.group(2))
        if not plausible_secret(body):
            return m.group(0)
        t = _key_type(m.group(1))
        counts[t] += 1
        return f"{m.group(1)}{q}{mark(t)}{close}"

    def _ak(m: re.Match) -> str:
        q, body, close = _strip_quotes(m.group(2))
        if not _keyish_name(m.group(1)) or not _keyish_value_ok(m.group(1), body):
            return m.group(0)
        counts["api_key"] += 1
        return f"{m.group(1)}{q}{mark('api_key')}{close}"

    def _cpw(m: re.Match) -> str:
        val = m.group(2)
        core = val.rstrip(")],}")
        if not plausible_secret(core):
            return m.group(0)
        counts["connection_string_password"] += 1
        return f"{m.group(1)}{mark('connection_string_password')}{val[len(core):]}"

    def _line(line: str) -> str:
        line = _CONN_PW_BARE.sub(_cpw, line)
        line = _ASSIGN_QUOTED.sub(_aq, line)
        line = _ASSIGN_KEYISH.sub(_ak, line)
        line = _ASSIGN_BARE.sub(_ab, line)
        line = _XML_SECRET_ELEM.sub(_xe, line)
        return _XML_SECRET_ATTR.sub(_xattr, line)

    # key-name rules are single-line: only lines that contain a key word pay
    # for them (keeps a 500 KB file well under 100 ms).
    if _LINE_PREFILTER.search(out):
        lines = out.splitlines(keepends=True)
        out = "".join(_line(ln) if _LINE_PREFILTER.search(ln) else ln for ln in lines)
    return out, counts


def redact_text(text: Any, *, path: Optional[str] = None) -> Any:
    return redact_text_counts(text, path=path)[0]


def _is_secret_key(key: str) -> bool:
    return bool(_KEY_NAME_RE.search(key)) and not _SAFE_KEY_RE.match(key)


def redact_obj_counts(obj: Any, *, path: Optional[str] = None,
                      _counts: Optional[Counter] = None, _depth: int = 0) -> tuple[Any, Counter]:
    """Deep-redact a JSON-like structure (dict/list/str). Dict values under a
    secret-looking key are masked whole; every string is run through the
    text rules. Keys are kept. Returns a NEW object."""
    counts = _counts if _counts is not None else Counter()
    if _depth > 40:
        return obj, counts
    if isinstance(obj, str):
        red, c = redact_text_counts(obj, path=path)
        counts.update(c)
        return red, counts
    if isinstance(obj, dict):
        out: dict = {}
        for k, v in obj.items():
            ks = str(k)
            if isinstance(v, str) and _is_secret_key(ks) and plausible_secret(v):
                t = _key_type(ks)
                counts[t] += 1
                out[k] = mark(t)
            elif (isinstance(v, str) and _keyish_name(ks)
                  and _keyish_value_ok(ks, v)):
                counts["api_key"] += 1
                out[k] = mark("api_key")
            else:
                out[k] = redact_obj_counts(v, path=path, _counts=counts, _depth=_depth + 1)[0]
        return out, counts
    if isinstance(obj, (list, tuple)):
        res = [redact_obj_counts(v, path=path, _counts=counts, _depth=_depth + 1)[0] for v in obj]
        return (res if isinstance(obj, list) else tuple(res)), counts
    return obj, counts


def redact_obj(obj: Any, *, path: Optional[str] = None) -> Any:
    return redact_obj_counts(obj, path=path)[0]


_NOT_JSON = object()


def redact_fields(*values: Any) -> tuple:
    """Redact several values at once (str -> text rules, dict/list -> deep)."""
    return tuple(redact_obj(v) if isinstance(v, (dict, list, tuple)) else redact_text(v)
                 for v in values)


def redact_json_text(raw: Any) -> tuple[Any, Counter]:
    """For a column holding serialized JSON (text/jsonb as str): parse ->
    redact_obj -> re-serialize when parseable, else plain text rules."""
    if not isinstance(raw, str) or not raw:
        return raw, Counter()
    data: Any = _NOT_JSON
    if raw.lstrip()[:1] in ("{", "["):
        try:
            data = json.loads(raw)
        except (ValueError, TypeError) as e:
            logging.getLogger(__name__).debug("redact_json_text: not JSON (%s)", type(e).__name__)
            data = _NOT_JSON
    if data is _NOT_JSON:
        return redact_text_counts(raw)
    red, c = redact_obj_counts(data)
    if not c:
        return raw, c
    return json.dumps(red, ensure_ascii=False), c


def contains_secret(text: Any, *, path: Optional[str] = None) -> bool:
    return bool(redact_text_counts(text, path=path)[1])


def detector_types() -> list[str]:
    """Every detector type label (for docs/metrics)."""
    base = [k for k, _, _ in _VENDOR_RULES]
    return sorted(set(base) | {"config_value", "private_key_file", "api_key", "password", "token",
                               "secret", "client_secret", "connection_string", "credential",
                               "webhook_url", "private_key"})


def redacted_output(fn):
    """Decorator for vibe-file generators: the returned text is redacted, so
    every caller (DB store, disk copy, prompt) gets a clean document."""
    import functools

    @functools.wraps(fn)
    def _wrap(*a: Any, **kw: Any) -> Any:
        return redact_text(fn(*a, **kw))
    return _wrap


def merge(*cs: Iterable[Counter]) -> Counter:
    total: Counter = Counter()
    for c in cs:
        total.update(c)
    return total
