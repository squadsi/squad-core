"""initiatives/pr_hygiene.py — two PR checks Squad runs on its OWN step PRs
(2026-11-03, owner on acmev1 PR #80).

PR #80 (step «Define the V1 course catalog port and its HTTP adapter to Python Backend V2»)
defined IFunnelCourseCatalog TWICE (ACA.Services/FunnelCatalog and ACA.Services/FunnelPricing)
and put a guessed Backend V2 address into appsettings.json.

  F3 duplicate_types(changes) — the same interface / class / record / struct / enum name
     DECLARED in two different (non-test) files of one PR. A bounds violation
     (step_bounds.check_changes): the step is NOT done (held, 🔧 Fix / ✅ Accept card).
     'partial' declarations, test files and generated EF files are never counted.
     (default on).
  F4 guessed_urls(changes) — an external http(s) address ADDED to a config file
     (appsettings*.json, .env*, *.config, *.yml, environment*.ts, *.properties …). Not a
     hold: a ⚠️ line on the PR card (initiatives/progress.py) — Squad must not invent
     addresses; the owner checks it. (default on).

Both PURE over GitHub /pulls/{n}/files rows ({filename, status, patch}).
"""
from __future__ import annotations

import os
import re
from typing import Iterable

from observability.logging import get_logger

log = get_logger(__name__)

_DECL_RXS = (
    # C# / Java / Kotlin / TS / Swift: [attributes] [modifiers] (interface|class|record|struct|enum) Name
    re.compile(r"^\s*(?:\[[^\]]*\]\s*)*(?P<mods>(?:(?:public|internal|private|protected|export|"
               r"default|sealed|static|abstract|partial|readonly|final|open|data|declare)\s+)*)"
               r"(?P<kind>interface|class|record|struct|enum)\s+(?P<name>[A-Z][A-Za-z0-9_]*)\b"),
    # TypeScript type alias: export type Name =
    re.compile(r"^\s*(?P<mods>export\s+)(?P<kind>type)\s+(?P<name>[A-Z][A-Za-z0-9_]*)\s*"
               r"(?:<[^=]*>)?\s*="),
)
_TEST_RX = re.compile(r"(\.spec\.|\.test\.|(^|/)tests?/|Tests?/|\.Tests?\.|_test\.|(^|/)test_|"
                      r"(^|/)__tests__/|(^|/)[^/]*(Fake|Mock|Stub)[^/]*$)", re.I)
_GEN_RX = re.compile(r"(\.Designer\.cs$|ModelSnapshot\.cs$|\.g\.cs$|\.generated\.|(^|/)Migrations/)",
                     re.I)
_SRC_RX = re.compile(r"\.(cs|java|kt|ts|tsx|swift|py|go|php|scala)$", re.I)
_PY_RX = re.compile(r"^class\s+(?P<name>[A-Z][A-Za-z0-9_]*)\b")

_CONFIG_RX = re.compile(r"(^|/)(appsettings[^/]*\.json|\.env[^/]*|[^/]*\.config|[^/]*\.ya?ml|"
                        r"environment[^/]*\.ts|[^/]*\.properties|[^/]*\.toml|[^/]*\.ini|"
                        r"config/[^/]*\.json|settings[^/]*\.json|launchSettings\.json)$", re.I)
_CI_RX = re.compile(r"(^|/)\.github/|(^|/)\.gitlab-ci|docker-compose|(^|/)k8s/|(^|/)helm/", re.I)
_URL_RX = re.compile(r"https?://[^\s\"'<>,)]+", re.I)
_LOCAL_RX = re.compile(r"^https?://(localhost|127\.|0\.0\.0\.0|\[::1\]|host\.docker\.internal|"
                       r"[^/]*\.local\b|[^/]*\.localhost\b|[^/]*example\.(com|org|net)\b|"
                       r"schemas?\.|json\.schemastore\.org|www\.w3\.org)", re.I)


def _on(name: str, tenant_id: str = "") -> bool:
    raw = ""
    try:
        from flags import service as _flags  # noqa: PLC0415
        raw = str(_flags.get(name, tenant_id=tenant_id or None, default="") or "")
    except Exception as e:  # noqa: BLE001 — flag store down → env
        log.debug("pr_hygiene_flag_read_failed", error=str(e)[:120])
        raw = ""
    raw = (raw or os.getenv(name, "on") or "on").strip().lower()
    return raw not in ("off", "false", "0", "no")


def _added(patch: str) -> list:
    return [ln[1:] for ln in (patch or "").splitlines()
            if ln.startswith("+") and not ln.startswith("+++")]


def declarations(changes: Iterable[dict]) -> dict:
    """PURE. name -> [(file, kind)] for every type DECLARED on an added line of a non-test,
    non-generated source file (partial declarations excluded)."""
    out: dict = {}
    for c in changes or []:
        fn = str(c.get("filename") or "")
        if not _SRC_RX.search(fn) or _TEST_RX.search(fn) or _GEN_RX.search(fn):
            continue
        if str(c.get("status") or "") == "removed":
            continue
        for ln in _added(c.get("patch") or ""):
            if fn.endswith(".py"):
                m = _PY_RX.match(ln)
                if m:
                    out.setdefault(m.group("name"), []).append((fn, "class"))
                continue
            for rx in _DECL_RXS:
                m = rx.match(ln)
                if not m:
                    continue
                if "partial" not in (m.group("mods") or ""):
                    out.setdefault(m.group("name"), []).append((fn, m.group("kind")))
                break
    return out


def duplicate_types(changes: Iterable[dict]) -> list:
    """PURE. [{name, kind, files}] — a type name declared in >= 2 different files."""
    out = []
    for name, hits in sorted(declarations(changes).items()):
        files = sorted({f for f, _k in hits})
        if len(files) >= 2:
            out.append({"name": name, "kind": hits[0][1], "files": files})
    return out


def _short(path: str) -> str:
    parts = [p for p in (path or "").split("/") if p]
    return "/".join(parts[-2:]) if len(parts) > 1 else (path or "")


def duplicate_violations(changes: Iterable[dict], pr_url: str = "") -> list:
    """PURE. step_bounds violations (check 'duplicate_type')."""
    out = []
    for d in duplicate_types(changes)[:5]:
        where = ", ".join(_short(f) for f in d["files"][:3])
        where_ar = "، ".join(_short(f) for f in d["files"][:3])
        out.append({"check": "duplicate_type", "pr": pr_url, "name": d["name"],
                    "files": d["files"][:5],
                    "en": f"defines {d['kind']} {d['name']} twice ({where}) — one definition only",
                    "ar": f"عرّفت {d['name']} مرتين ({where_ar}) — لازم يكون تعريف واحد بس"})
    return out


def guessed_urls(changes: Iterable[dict]) -> list:
    """PURE. [{file, url, line}] — external http(s) addresses ADDED to config files."""
    out, seen = [], set()
    for c in changes or []:
        fn = str(c.get("filename") or "")
        if not _CONFIG_RX.search(fn) or _CI_RX.search(fn) or _TEST_RX.search(fn):
            continue
        for ln in _added(c.get("patch") or ""):
            s = ln.strip()
            if s.startswith(("//", "#", "<!--")):
                continue
            for u in _URL_RX.findall(s):
                u = u.rstrip(".;/\\")
                if _LOCAL_RX.match(u) or (fn, u) in seen:
                    continue
                seen.add((fn, u))
                out.append({"file": fn, "url": u, "line": s[:160]})
    return out[:5]


def url_warn_lines(items: list, lang: str = "en") -> list:
    """PURE. The PR card's ⚠️ lines for guessed config addresses."""
    if not items:
        return []
    shown = ", ".join(f"{i['url']} ({_short(i['file'])})" for i in items[:2])
    if (lang or "en").startswith("ar"):
        return [f"⚠️ زادت عنوان خارجي بملف الإعدادات: {shown} — ما في قرار بيحدده، تأكّد منه "
                "قبل الدمج."]
    return [f"⚠️ Added an external address to a config file: {shown} — no decision names it; "
            "check it before merging."]


def pr_warnings(tenant_id: str, pr_url: str, lang: str = "en", *, fetch=None) -> list:
    """The PR card's ⚠️ lines (F4 + F3 as an early heads-up). [] on any failure."""
    try:
        if not pr_url:
            return []
        if fetch is None:
            from initiatives import constraints  # noqa: PLC0415
            fetch = lambda u: constraints.pr_changes(tenant_id, u)  # noqa: E731
        ch = fetch(pr_url) or []
        out = url_warn_lines(guessed_urls(ch), lang)
        for d in duplicate_types(ch)[:2]:
            out.append(f"⚠️ {d['name']} معرّف مرتين — الخطوة ما بتنحسب خالصة لحتى ينصلح."
                       if (lang or "en").startswith("ar") else
                       f"⚠️ {d['name']} is defined twice — the step is not done until fixed.")
        return out
    except Exception as e:  # noqa: BLE001 — the card goes out without the warning
        log.info("pr_hygiene_warnings_failed", error=str(e)[:160])
        return []


__all__ = ["declarations", "duplicate_types", "duplicate_violations",
           "guessed_urls", "pr_warnings", "url_warn_lines"]
