"""v2/runtime_diag/session_seed.py — a signed-in browser session for the repro.

The reporter was signed in. The diagnostic run reproduces that state WITHOUT the
auth server: it reads how the front itself reads its session from Web Storage
(JSON.parse(localStorage.getItem('k')) bound to a variable whose fields the code
then uses; raw token-like keys) and seeds those keys with values of the shape the
code expects (a JWT where the code splits/decodes a token, ids, names …).
Every seeded key is listed in the evidence as an observation edit.
"""
from __future__ import annotations

import base64
import json
import os
import re
import time

from observability.logging import get_logger  # noqa: E402

_log = get_logger("squadcode.runtime_diag.session_seed")

_SKIP = {"node_modules", "dist", "assets", ".git", ".angular"}
_PARSE = re.compile(r"(?:(?:const|let|var)\s+|this\.)?([A-Za-z_$][\w$]*)?\s*(?::\s*[\w<>\[\]]+\s*)?=?\s*"
                    r"JSON\.parse\(\s*(local|session)Storage\.getItem\(\s*['\"]([^'\"]+)['\"]\s*\)\s*\)"
                    r"(\s*(?:\?\.|\.)\s*[A-Za-z_$][\w$]*)?")
_RAW = re.compile(r"(local|session)Storage\.getItem\(\s*['\"]([^'\"]+)['\"]\s*\)")


def _b64(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def jwt(claims: dict = None) -> str:
    now = int(time.time())
    body = {"sub": "1", "nameid": "1", "unique_name": "squad-diagnostic", "iat": now, "nbf": now - 60,
            "exp": now + 6 * 3600, **(claims or {})}
    return ".".join([_b64(json.dumps({"alg": "HS256", "typ": "JWT"}).encode()),
                     _b64(json.dumps(body).encode()), _b64(b"squad-diagnostic-signature")])


def _value(field: str, uses: str) -> object:
    f = field.lower()
    if re.search(r"split\(\s*['\"]\.['\"]\s*\)|atob\(", uses) or re.search(r"jwt|^tk$|access_?token|^token$", f):
        return jwt()
    if re.search(r"refresh|^rt$", f):
        return "squad-diagnostic-refresh"
    if re.search(r"^(permissions|roles|claims|groups|items|list)$", f):
        return []
    if f.endswith("id") or f == "id":
        return 1
    if "email" in f:
        return "diagnostic@example.invalid"
    if re.search(r"avatar|image|photo|logo|pic", f):
        return ""
    if "name" in f:
        return "Squad Diagnostic"
    if re.search(r"^is|enabled|active", f):
        return True
    return "1"


def infer(front_root: str, limit_files: int = 4000) -> list:
    """[{kind, key, value (string as stored), fields, why}]"""
    src = os.path.join(front_root, "src") if os.path.isdir(os.path.join(front_root, "src")) else front_root
    keys: dict = {}
    raw: dict = {}
    n = 0
    for dp, dns, fns in os.walk(src):
        dns[:] = [d for d in dns if d not in _SKIP]
        for fn in fns:
            if not fn.endswith((".ts", ".tsx", ".js", ".jsx", ".vue")) or re.search(r"\.(spec|test)\.", fn):
                continue
            n += 1
            if n > limit_files:
                break
            try:
                t = open(os.path.join(dp, fn), encoding="utf-8", errors="replace").read()
            except OSError:
                _log.debug("runtime_diag.swallowed", where="session_seed.py:74")
                continue
            if "Storage.getItem" not in t:
                continue
            for m in _PARSE.finditer(t):
                var, kind, key, direct = m.group(1), m.group(2), m.group(3), m.group(4)
                e = keys.setdefault((kind, key), {"fields": {}, "array": False})
                if direct:
                    f = re.sub(r"[?.\s]", "", direct)
                    e["fields"].setdefault(f, "")
                if var and var not in ("const", "let", "var"):
                    for fm in re.finditer(r"\b%s\s*(?:\?\.|\.)\s*([A-Za-z_$][\w$]*)([^;\n]{0,40})" % re.escape(var), t):
                        f, rest = fm.group(1), fm.group(2)
                        if f in ("length", "map", "forEach", "includes", "filter", "indexOf", "some", "find"):
                            e["array"] = True
                            continue
                        e["fields"][f] = (e["fields"].get(f, "") + rest)[:200]
            for m in _RAW.finditer(t):
                k = (m.group(1), m.group(2))
                if k not in keys:
                    raw[k] = True
    out = []
    for (kind, key), e in keys.items():
        if e["fields"]:
            val = {f: _value(f, uses) for f, uses in e["fields"].items()}
            out.append({"kind": kind + "Storage", "key": key, "value": json.dumps(val),
                        "fields": sorted(val), "why": "JSON read with fields " + ", ".join(sorted(val)[:8])})
        elif e["array"]:
            out.append({"kind": kind + "Storage", "key": key, "value": "[]", "fields": [],
                        "why": "JSON list read"})
    for (kind, key) in raw:
        if re.search(r"token|jwt|auth|access", key, re.I) and not any(o["key"] == key for o in out):
            out.append({"kind": kind + "Storage", "key": key, "value": jwt(), "fields": [],
                        "why": "token-like key read raw"})
    return out[:20]


__all__ = ["infer", "jwt"]
