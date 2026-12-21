"""Target-service binding for consumer base URLs.

A consumer call is `<base> + <path>`. The path alone cannot tell WHICH service
is called: superagent posted `settings.b2b_api_base_url + SAVE_COURSE_CONTENT`
while the contract's producer was v1API (audit 2026-10-21, D2 -> 404 in prod).

This module binds the base expression (a settings attribute, an env var, an
Angular environment member, or a literal URL) to ONE project, from:
  1. explicit project config  - consumer project settings.service_bindings
     {"b2b_api_base_url": "<project_id>"} (or a project's settings.base_urls);
  2. the configured default URL of that setting - Python settings defaults /
     os.getenv(.., default), .env / docker-compose / environment.ts values
     found in the consumer's files (diff + unchanged @ctx/ modules);
  3. the setting's own name tokens (b2b_api_base_url -> "b2b").
Candidates are the spec's projects (+ the tenant's when the pipeline passes
them). A binding is returned only when exactly ONE project matches; anything
else is unbound (UNKNOWN). Pure, never raises.
"""
from __future__ import annotations

import re

from observability.logging import get_logger

_log = get_logger("squadcode.contracts.service_bind")

_GENERIC = {"api", "apis", "base", "url", "urls", "uri", "host", "hostname", "endpoint", "endpoints",
            "service", "services", "svc", "server", "backend", "http", "https", "next", "public",
            "vite", "react", "app", "env", "root", "origin", "domain", "address", "addr", "prefix",
            "path", "internal", "external", "client", "remote", "target", "web", "default", "the",
            "local", "localhost", "com", "net", "org", "io", "www", "dev", "prod", "staging", "svc",
            "cluster", "example", "port", "v", "ng", "environment", "settings", "config", "self"}


def _split(s: str) -> list:
    s = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", str(s or ""))
    return [t for t in re.split(r"[^A-Za-z0-9]+", s.lower()) if t]


def tokens(label: str) -> set:
    """Distinctive name tokens of a base-URL label or URL host."""
    lab = str(label or "")
    if "://" in lab:
        lab = lab.split("://", 1)[1].split("/", 1)[0].split(":", 1)[0]
        parts = [x for x in lab.split(".") if x]
        if len(parts) >= 3 and not lab.replace(".", "").isdigit() and _config_bind():
            # auth.acme.com -> "auth": the registrable domain is the tenant's
            # brand (shared by every service), the subdomain names the service.
            lab = ".".join(parts[:-2])
    toks = {t for t in _split(lab) if t not in _GENERIC and len(t) >= 2 and not t.isdigit()}
    return toks


def _config_bind() -> bool:
    from .repo_evidence import config_bind_on  # noqa: PLC0415
    return config_bind_on()


def _norm(s: str) -> str:
    return re.sub(r"[^a-z0-9]", "", str(s or "").lower())


def project_keys(p: dict) -> set:
    keys = set()
    for k in ("name", "slug", "repo_full", "repo", "github_repo", "repo_name"):
        v = str((p or {}).get(k) or "")
        if v:
            keys.add(_norm(v.rsplit("/", 1)[-1]))
    return {k for k in keys if k}


def _matches(tok: str, key: str) -> bool:
    if not tok or not key:
        return False
    if tok == key or key.startswith(tok) or key.endswith(tok):
        return True
    return tok in {_norm(t) for t in _split(key)}


def default_url(label: str, texts: dict) -> str:
    """The configured default URL of a settings attribute / env var, if any."""
    raw = str(label or "")
    if not re.fullmatch(r"[A-Za-z_][\w.-]{0,79}", raw):
        return ""
    lab, up = re.escape(raw), re.escape(raw.upper())
    # [ \t] (never \s) around optional parts: overlapping \s* runs backtrack
    # catastrophically on whitespace-heavy files (found in the prod replay).
    pats = [
        r"\b" + lab + r"[ \t]*(?::[^=\n]{0,120})?=[ \t]*(?:Field\([ \t]*(?:default[ \t]*=[ \t]*)?)?[\"'](https?://[^\"'\s]+)",
        r"(?:getenv|environ\.get|config)\([ \t]*[\"'](?:" + lab + "|" + up + r")[\"'][ \t]*,[ \t]*(?:default[ \t]*=[ \t]*)?[\"'](https?://[^\"'\s]+)",
        r"(?im)^[ \t]*(?:-[ \t]*)?(?:export[ \t]+)?(?:" + lab + "|" + up + r")[ \t]*[=:][ \t]*[\"']?(https?://[^\s\"']+)",
        r"\b" + lab + r"[ \t]*:[ \t]*[\"'\x60](https?://[^\"'\x60\s]+)",
    ]
    for _p, t in (texts or {}).items():
        if not t or (raw not in t and raw.upper() not in t) or len(t) > 1_000_000:
            continue
        for pat in pats:
            m = re.search(pat, t or "")
            if m:
                return m.group(1)
    return ""


def bind(label: str, catalog: list, texts: dict, consumer_project: dict | None = None,
         preferred: set | None = None):
    """(project, evidence) the base label targets, or (None, reason). Name
    matches are tried among the spec's own projects (`preferred`) first, then
    the tenant's: `b2b_api_base_url` is the spec's b2bService even when the
    tenant also has a b2b-management-panel."""
    try:
        if not label:
            return None, "no base"
        cat = [p for p in (catalog or []) if isinstance(p, dict) and p.get("id")]
        st = ((consumer_project or {}).get("settings") or {}) if isinstance(consumer_project, dict) else {}
        explicit = (st.get("service_bindings") or {}).get(label) if isinstance(st, dict) else None
        if explicit:
            hit = next((p for p in cat if p.get("id") == explicit), None)
            if hit:
                return hit, f"project config service_bindings[{label}]"
        for p in cat:
            urls = ((p.get("settings") or {}).get("base_urls") or []) if isinstance(p.get("settings"), dict) else []
            if label in urls:
                return p, f"project {p.get('name')} base_urls"
        url = label if "://" in label else default_url(label, texts)
        for source, toks in (("default " + url, tokens(url)) if url else ("", set()),
                             ("name " + label, tokens(label))):
            if not toks:
                continue
            hits = [p for p in cat if any(_matches(t, k) for t in toks for k in project_keys(p))]
            pref = [p for p in hits if p.get("id") in (preferred or set())]
            if len(pref) == 1:
                return pref[0], f"{label} -> {source} (spec project)".strip()
            if len(hits) == 1:
                return hits[0], f"{label} -> {source}".strip()
            if len(hits) > 1:
                return None, "ambiguous"
        return None, "unbound"
    except Exception as e:  # noqa: BLE001
        _log.warning("service_bind_failed", error=str(e)[:160])
        return None, "error"


__all__ = ["bind", "default_url", "project_keys", "tokens"]
