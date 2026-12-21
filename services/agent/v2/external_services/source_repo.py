"""An external service's SOURCE REPO - code Squad can READ, never change (sq-external2, owner 2026-11-22).

Owner 2026-11-22: «Atlas is the service that uses repo acme-org/atlas-core to build the Example embeddings so Orbit
can use them» / «Orbit's source repo is acme-org/demo-app». A service outside the workspace may still have its code on
GitHub. The owner says so in chat:

    «الخدمة مدار كودها بـ https://github.com/acme-org/demo-app»     "service Orbit code is at https://github.com/acme-org/demo-app"
    «كود الخدمة أطلس موجود على github.com/acme-org/atlas-core»  "Atlas source repo: acme-org/atlas-core"

and Squad then
  * checks it can READ it with the TENANT's own GitHub App installation (an installation of that tenant on the repo's
    account), or anonymously when the repo is public - never another tenant's installation, never a personal token;
    no access -> one plain line that says exactly what access is missing (never a silent failure);
  * indexes it read-only (route_truth facts at its default branch, cached per SHA: the routes it really serves, the
    settings / env it reads, the services it calls, its README head) into the workspace's EXTERNAL_SERVICES record;
  * gives the planner / spec / contract checker that real API: a call the workspace makes to the service is checked
    against the routes its own code serves;
  * NEVER opens a PR, branch, issue or comment on it: it is not a workspace repo (only adding it as a real project
    does that). The planner section says so in its rules.

(default on; "off" = previous behaviour; needs external-services on).
"""
from __future__ import annotations

import re
import time
from typing import Optional

from observability.logging import get_logger

_log = get_logger("squadcode.external_services")

REINDEX_S = 24 * 3600
MAX_ROUTES = 60
MAX_SETTINGS = 20
_GH = re.compile(r"(?:https?://)?(?:www\.)?github\.com[/:]([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+?)(?:\.git)?(?=[/#?\s»\"')،,]|$)",
                 re.I)
_SLUG = re.compile(r"(?<![\w/.:-])([A-Za-z0-9][A-Za-z0-9-]{0,38})/([A-Za-z0-9_.-]{1,100})(?![\w/-])")
_KODHA = r"(?:كودها|كوده|كودو|سورسها|سورسه|ريبوها|ريبوه|الكود\s+تبعها|الكود\s+تبعه|الكود\s+تبعو)"
_PREP = r"\s*(?:موجود\s+|محطوط\s+)?(?:بـ\s*|ب\s+|على\s+|عـ\s*|في\s+|هون\s*:?\s*|:\s*)?"
_SRC_AR = [
    # «الخدمة مدار كودها بـ <link>» / «خدمة أطلس الكود تبعها على <link>» / «مدار كودها بـ <link>»
    re.compile(r"(?:(?:ال)?خدم(?:ة|ه)\s+(?:ال)?(?:خارجي(?:ة|ه)\s+)?)?[«\"']?(?P<name>[^\s«»\"'،,.:؛;()]+)[»\"']?\s+"
               + _KODHA + _PREP),
    # «كود الخدمة مدار (موجود) ب/على <link>» / «سورس مدار على <link>»
    re.compile(r"(?:كود|سورس|ريبو|مستودع)\s+(?:ال)?(?:خدم(?:ة|ه)\s+)?(?:ال)?(?:خارجي(?:ة|ه)\s+)?[«\"']?"
               r"(?P<name>[^\s«»\"'،,.:؛;()]+)[»\"']?\s+(?:موجود\s+|محطوط\s+)?(?:بـ\s*|ب\s+|على\s+|عـ\s*|في\s+|هو\s+)"),
]
_SRC_EN = [
    re.compile(r"\b(?:the\s+)?(?:external\s+)?service\s+[\"'«]?(?P<name>[\w.-]{2,40})[\"'»]?(?:'s)?\s+(?:source\s+)?"
               r"(?:code|repo(?:sitory)?|source)\s+(?:is|lives)\s+(?:at|in|on)\b", re.I),
    re.compile(r"\b(?:the\s+)?(?:source\s+)?(?:code|repo(?:sitory)?|source)\s+(?:of|for)\s+(?:the\s+)?(?:external\s+)?"
               r"(?:service\s+)?[\"'«]?(?P<name>[\w.-]{2,40})[\"'»]?\s+(?:is|lives)\s+(?:at|in|on)\b", re.I),
    re.compile(r"(?<![\w/.-])[\"'«]?(?P<name>[A-Za-z][\w.-]{1,40})[\"'»]?(?:'s)?\s+source\s+repo(?:sitory)?\s*"
               r"(?:is\s*|:\s*|=\s*|-\s*)", re.I),
]
_NOT_NAME = {"is", "at", "the", "code", "repo", "source", "service", "external", "its", "it", "this", "that"}


def enabled(tenant_id: str = "") -> bool:
    from v2.external_services import enabled as _parent  # noqa: PLC0415
    if not _parent(tenant_id):
        return False
    return True


# ── parsing (PURE) ────────────────────────────────────────────────────────────

def repo_of(text: str) -> str:
    """PURE. 'owner/repo' of the first GitHub link (or bare owner/repo slug) in the text; '' = none."""
    s = str(text or "")
    m = _GH.search(s)
    if m:
        return f"{m.group(1)}/{m.group(2)}"
    if re.search(r"https?://", s):
        s = re.sub(r"https?://\S+", " ", s)
    for m in _SLUG.finditer(s):
        o, r = m.group(1), m.group(2).rstrip(".")
        if r.lower().endswith((".json", ".yaml", ".yml", ".md")) or not re.search(r"[A-Za-z]", o + r):
            continue
        return f"{o}/{r}"
    return ""


def parse(text: str) -> Optional[dict]:
    """PURE. {'op': 'source', 'name', 'repo'} for «الخدمة X كودها بـ <github link>» / "service X code is at <link>";
    None when the text is not that (or names no GitHub repo)."""
    s = str(text or "").strip()
    if not s or s.startswith("/") or len(s) > 1500:
        return None
    repo = repo_of(s)
    if not repo:
        return None
    if not _GH.search(s) and not re.search(r"خدم(?:ة|ه)|\bservice\b|\brepo(?:sitory)?\b|ريبو|مستودع", s, re.I):
        return None          # a bare a/b slug only counts when the line is about a service / repo
    for rx in _SRC_AR + _SRC_EN:
        m = rx.search(s)
        if m:
            name = m.group("name").strip("«»\"'،,.:؛;")
            if name and "/" not in name and name.lower() not in _NOT_NAME and not re.fullmatch(
                    r"(?:ال)?(?:خدم(?:ة|ه)|خارجي(?:ة|ه)|كود|هي|هو)", name):
                return {"op": "source", "name": name, "repo": repo}
    return None


# ── access (the tenant's own GitHub App installation, or public) ──────────────

def _installs(tenant_id: str) -> list:
    try:
        from identity.resolver import load_json  # noqa: PLC0415
        t = (load_json("tenants") or {}).get(tenant_id) or {}
    except Exception as e:  # noqa: BLE001
        _log.debug("external_source_installs_failed", error=str(e)[:120])
        return []
    raw = t.get("github_app") if isinstance(t, dict) else None
    out = []
    for i in ([raw] if isinstance(raw, dict) else (raw or [])):
        if not isinstance(i, dict) or not i.get("installation_id"):
            continue
        login = ((i.get("account") or {}).get("login") if isinstance(i.get("account"), dict) else None) \
            or i.get("account_login") or ""
        out.append({"login": str(login).strip(), "installation_id": int(i["installation_id"])})
    return out


def _mint(installation_id: int) -> str:
    import asyncio  # noqa: PLC0415
    import concurrent.futures  # noqa: PLC0415

    from api.github_app import get_installation_token  # noqa: PLC0415
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(asyncio.run, get_installation_token(installation_id)).result(timeout=15) or ""


def access(tenant_id: str, repo: str, *, installs: Optional[list] = None, mint=None, http=None) -> dict:
    """{'status': 'app' | 'public' | 'no_access', 'token', 'private', 'branch', 'account', 'installed'}.
    Only THIS tenant's installations are tried (never another tenant's, never a personal token)."""
    import httpx  # noqa: PLC0415
    owner = repo.split("/", 1)[0].lower()
    ins = installs if installs is not None else _installs(tenant_id)
    hit = next((i for i in ins if i["login"].lower() == owner), None)
    client = http or httpx.Client(timeout=20, follow_redirects=True)
    out = {"status": "no_access", "token": "", "private": None, "branch": "", "account": repo.split("/", 1)[0],
           "installed": bool(hit)}
    try:
        if hit:
            try:
                tok = (mint or _mint)(hit["installation_id"])
            except Exception as e:  # noqa: BLE001
                _log.warning("external_source_mint_failed", repo=repo, error=str(e)[:120])
                tok = ""
            if tok:
                r = client.get(f"https://api.github.com/repos/{repo}",
                               headers={"Authorization": "token " + tok, "Accept": "application/vnd.github+json"})
                if r.status_code == 200:
                    j = r.json()
                    return {**out, "status": "app", "token": tok, "private": bool(j.get("private")),
                            "branch": j.get("default_branch") or "main", "description": j.get("description") or ""}
        r = client.get(f"https://api.github.com/repos/{repo}", headers={"Accept": "application/vnd.github+json"})
        if r.status_code == 200:
            j = r.json()
            if not j.get("private"):
                return {**out, "status": "public", "private": False, "branch": j.get("default_branch") or "main",
                        "description": j.get("description") or ""}
        return out
    except Exception as e:  # noqa: BLE001
        _log.warning("external_source_access_failed", repo=repo, error=str(e)[:120])
        return out
    finally:
        if http is None:
            client.close()


def need_line(repo: str, acc: dict, lang: str = "en") -> str:
    """PURE. Exactly what access is missing (one line)."""
    acct = acc.get("account") or repo.split("/", 1)[0]
    ar = str(lang or "").startswith("ar")
    if acc.get("installed"):
        return (f"تطبيق Squad على GitHub مركّب على «{acct}» بس ما إلو وصول لـ {repo} — ضيف الريبو لتطبيق Squad "
                "(قراءة بس: Contents + Metadata)." if ar else
                f"Squad's GitHub App is installed on «{acct}» but not on {repo} — add that repo to the Squad app's "
                "installation (read-only: Contents + Metadata).")
    return (f"ما عندي وصول لـ {repo}: هو private وتطبيق Squad على GitHub مش مركّب على «{acct}» — ركّبه على «{acct}» "
            f"واختار {repo} (قراءة بس: Contents + Metadata)، أو خلّي الريبو public." if ar else
            f"No access to {repo}: it is private (or missing) and Squad's GitHub App is not installed on «{acct}» — "
            f"install it on «{acct}» with access to {repo} (read-only: Contents + Metadata), or make the repo public.")


# ── indexing (read-only) ──────────────────────────────────────────────────────

def _readme(repo: str, token: str, http=None) -> str:
    import httpx  # noqa: PLC0415
    hdr = {"Accept": "application/vnd.github.raw", **({"Authorization": "token " + token} if token else {})}
    try:
        client = http or httpx.Client(timeout=20, follow_redirects=True)
        try:
            r = client.get(f"https://api.github.com/repos/{repo}/readme", headers=hdr)
            return r.text if r.status_code == 200 else ""
        finally:
            if http is None:
                client.close()
    except Exception as e:  # noqa: BLE001
        _log.debug("external_source_readme_failed", repo=repo, error=str(e)[:120])
        return ""


def readme_head(text: str, limit: int = 420) -> str:
    """PURE. The README's first real paragraph (no badges / html / headings)."""
    out: list = []
    for ln in str(text or "").splitlines():
        t = ln.strip()
        if not t:
            if out:
                break
            continue
        if t.startswith(("<", "!", "[!", "```", "|", "---", "> ")) or re.match(r"^#+\s", t):
            if out:
                break
            continue
        out.append(re.sub(r"\*\*|__|`", "", t))
    s = re.sub(r"<[^<>]{0,200}>", "", re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", " ".join(out))).strip()
    return s[:limit].rstrip() + ("…" if len(s) > limit else "")


def summarize_facts(facts: Optional[dict]) -> dict:
    """PURE. What the planner / contract check need from the service's own code."""
    f = facts or {}
    routes, seen = [], set()
    for r in f.get("routes") or []:
        k = ((r.get("method") or "ANY").upper(), str(r.get("path") or ""))
        if k[1] and k not in seen and not re.search(r"(^|/)tests?/", str(r.get("file") or "")):
            seen.add(k)
            routes.append({"method": k[0], "path": k[1], "file": r.get("file") or ""})
    ext = f.get("ext") or {}
    keys: list = []
    for s in ext.get("settings") or []:
        k = s.get("key") if isinstance(s, dict) else None
        if k and k not in keys:
            keys.append(k)
    calls = sorted({str(c.get("name")) for c in ext.get("clients") or [] if isinstance(c, dict) and c.get("name")}
                   | {str(x) for x in ext.get("sdks") or []})
    return {"routes": routes[:MAX_ROUTES], "routes_total": len(routes), "settings": keys[:MAX_SETTINGS],
            "talks_to": calls[:12], "n_files": int(f.get("n_files") or 0)}


def index(repo: str, acc: dict, *, fetch=None, readme=None) -> dict:
    """The read-only index of one source repo (never raises). Unreadable -> readable False."""
    from v2.contracts import route_truth as _rt  # noqa: PLC0415
    tok = acc.get("token") or ""
    branch = acc.get("branch") or "main"
    try:
        facts = (fetch or _rt.fetch_repo_facts)(repo, branch, tok, allow_anon=acc.get("status") == "public")
    except Exception as e:  # noqa: BLE001
        _log.warning("external_source_index_failed", repo=repo, error=str(e)[:160])
        facts = None
    out = {"repo": repo, "branch": branch, "access": acc.get("status"), "private": acc.get("private"),
           "indexed_at": time.time(), "sha": (facts or {}).get("sha") or "", "readable": facts is not None}
    out.update(summarize_facts(facts))
    desc = re.sub(r"\s+", " ", str(acc.get("description") or "")).strip()[:300]
    out["readme"] = (desc or readme_head((readme or _readme)(repo, tok))) if facts is not None else ""
    return out


def unreadable(repo: str, acc: dict) -> dict:
    return {"repo": repo, "access": "no_access", "readable": False, "indexed_at": time.time(),
            "need": need_line(repo, acc)}


# ── records (PURE) ────────────────────────────────────────────────────────────

def attach(doc: dict, name: str, repo: str, src: dict, *, by: str = "", now: Optional[float] = None) -> dict:
    """PURE. The service (created when new, confirmed by the owner) now points at its source repo + its index."""
    from v2.external_services import registry as _reg  # noqa: PLC0415
    out = _reg.upsert_owner(doc, name, {"source_repo": repo, "aliases": []}, by=by, now=now)
    rec = _reg.find(out, name)
    if rec is not None:
        rec["source"] = dict(src or {}, repo=repo)
    return out


def repo_in(rec: dict) -> str:
    return str((rec.get("owner") or {}).get("source_repo") or "")


def detail_lines(rec: dict) -> list:
    """PURE. The planner / spec lines for a record's source repo ([] = none)."""
    repo = repo_in(rec)
    if not repo:
        return []
    s = rec.get("source") or {}
    lines = [f"  source repo: {repo} - READ-ONLY context (not a workspace repo: never a step, branch or PR in it)"]
    if s.get("access") == "no_access" or s.get("readable") is False:
        lines.append("  its code could not be read (no GitHub access) - rely on what is listed here")
        return lines
    if s.get("readme"):
        lines.append(f"  what its code says it is: {s['readme'][:300]}")
    rs = s.get("routes") or []
    if rs:
        more = int(s.get("routes_total") or len(rs)) - min(len(rs), 24)
        lines.append("  its real HTTP API (from its own code" + (f" @ {s['sha'][:8]}" if s.get("sha") else "") + "): "
                     + ", ".join(f"{r['method']} {r['path']}" for r in rs[:24]) + (f" (+{more} more)" if more > 0
                                                                                      else ""))
    if s.get("settings"):
        lines.append("  settings / env it reads: " + ", ".join(s["settings"][:12]))
    if s.get("talks_to"):
        lines.append("  it talks to: " + ", ".join(s["talks_to"][:8]))
    return lines


def routes_of(rec: dict) -> list:
    """PURE. The routes its own code serves ([] = unknown -> no contract check against it)."""
    s = rec.get("source") or {}
    return list(s.get("routes") or []) if repo_in(rec) and s.get("readable") else []


def stale(rec: dict, now: Optional[float] = None) -> bool:
    s = rec.get("source") or {}
    repo = repo_in(rec)
    return bool(repo) and (s.get("repo") != repo or (now or time.time()) - float(s.get("indexed_at") or 0) >= REINDEX_S)


def reindex(tenant_id: str, doc: dict, *, access_fn=None, index_fn=None, force: bool = False) -> int:
    """Re-index every record's source repo that is new / a day old (in place). Number re-indexed. Never raises."""
    if not enabled(tenant_id):
        return 0
    n = 0
    for rec in (doc or {}).get("services") or []:
        repo = repo_in(rec)
        if not repo or not (force or stale(rec)):
            continue
        try:
            acc = (access_fn or access)(tenant_id, repo)
            rec["source"] = (index_fn or index)(repo, acc) if acc["status"] != "no_access" else unreadable(repo, acc)
            n += 1
        except Exception as e:  # noqa: BLE001
            _log.warning("external_source_reindex_failed", repo=repo, error=str(e)[:160])
    return n


def workspace_repo(tenant_id: str, repo: str, projects: Optional[list] = None) -> str:
    """The project name when the repo is ALREADY a workspace repo ('' = it is not)."""
    from v2.external_services import registry as _reg  # noqa: PLC0415
    try:
        for p in projects if projects is not None else _reg.projects_of(tenant_id):
            if (_reg._repo_full(p) or "").lower() == repo.lower():
                return p.get("name") or repo
    except Exception as e:  # noqa: BLE001
        _log.debug("external_source_projects_failed", error=str(e)[:120])
    return ""


# ── the owner's chat line ─────────────────────────────────────────────────────

def handle(tenant_id: str, user: Optional[dict], req: dict, lang: str = "en", *, access_fn=None, index_fn=None,
           projects: Optional[list] = None) -> str:
    """«الخدمة X كودها بـ <link>» -> link (+ index) or say exactly what access is missing. Owner checked by caller."""
    from v2.external_services import registry as _reg  # noqa: PLC0415
    ar = str(lang or "").startswith("ar")
    name, repo = req["name"], req["repo"]
    proj = workspace_repo(tenant_id, repo, projects)
    if proj:
        return (f"{repo} هو أصلاً مشروع «{proj}» بالمساحة — مش خدمة خارجية." if ar else
                f"{repo} is already the workspace project «{proj}» — not an external service.")
    acc = (access_fn or access)(tenant_id, repo)
    src = (index_fn or index)(repo, acc) if acc["status"] != "no_access" else unreadable(repo, acc)
    doc = _reg.load(tenant_id, fresh=True)
    doc = attach(doc, name, repo, src, by=str((user or {}).get("id") or ""))
    _reg.save(tenant_id, "", doc)
    rec = _reg.find(doc, name) or {}
    shown = _reg.names_of(rec)[0] if rec else name
    _log.info("external_source_linked", tenant=tenant_id[:16], service=shown, repo=repo, access=acc["status"],
              routes=len(src.get("routes") or []))
    if acc["status"] == "no_access":
        return ((f"سجّلت إن كود «{shown}» بـ {repo}، بس " if ar else f"Noted that «{shown}»'s code is {repo}, but ")
                + need_line(repo, acc, "ar" if ar else "en"))
    if not src.get("readable"):
        return (f"✅ ربطت «{shown}» بـ {repo} (قراءة بس)، بس ما قدرت إقرا الكود هلّق — رح جرّب مرة تانية." if ar else
                f"✅ Linked «{shown}» to {repo} (read-only), but couldn't read the code right now — will retry.")
    return (f"✅ ربطت «{shown}» بكودها {repo} (قراءة بس، ما رح أفتح PR عليه)." if ar else
            f"✅ Linked «{shown}» to its code {repo} (read-only — no PRs there).")


__all__ = ["access", "attach", "detail_lines", "enabled", "handle", "index", "need_line", "parse",
           "readme_head", "reindex", "repo_in", "repo_of", "routes_of", "stale", "summarize_facts", "unreadable",
           "workspace_repo"]
