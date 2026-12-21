"""v2/journey/route_scope.py — the journey check proves the routes THIS change touched, nothing else
(journey-changed-scope, default on; "off" = the previous file-level behaviour everywhere).

spec_135a91a1 (acmev1#174 + v2#48, 2026-12-13): the PR ADDED `POST /v1/websites/file-bank` and
`POST /v1/websites/file-bank/links` to WebsitesController.cs. changed_routes() counted EVERY route served from a
changed file, so the re-derived journey called the existing `GET /v1/websites/media/signed-url` (a neighbour in
the same controller) without its required `path`, got the expected 400 «path is required», the journey
self-repair then "fixed" that unrelated endpoint (commit 334b9b28) and the owner got «⚠️ تحديث: فحص رحلة المستخدم
لسا فاشل».

Now (all tenants, staged and single-agent paths alike):
  * file_entry(): the PR's file patch is parsed BEFORE it is clipped — the new-file line numbers of the added
    lines ("ranges") and of the meaningful ones ("code": not blank / comment / brace / attribute-only, plus the
    point of every removed line) ride along with the file;
  * with_local(): the single-agent session's own full local diff (stored on the spec as sa_diff_ranges when the
    session ends) fills any file whose PR patch is missing (GitHub omits patches of big files);
  * changed(): a route of a changed file is "changed" only when its own declaration line was added or a
    meaningful added / removed line falls inside its handler block (declaration → next declaration). A route whose
    declaration cannot be located stays counted (the previous behaviour);
  * off_change(): an API step on a route that is not in the changed set of its app says nothing about this
    change: dropped, never counted, never repaired, never shown to the owner;
  * proves(): a journey with no page step and no call on a changed route proves nothing → not walked;
  * repair_violations(): a journey code repair whose hunk lands outside the changed routes' blocks and the PR's
    own lines of a route file is reverted (scope lock).
PURE except flag reads / reading the checked-out file; never raises.
"""
from __future__ import annotations

import os
import re
from typing import Any, Optional

from observability.logging import get_logger

log = get_logger("squadcode.journey.route_scope")

LOCAL_KEY = "sa_diff_ranges"          # spec.analysis: {repo short: {path: {"ranges": [...], "code": [...]}}}
_OFF = ("0", "off", "false", "no")
_HUNK = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
_NOISE = re.compile(r"^\s*(?:$|[{}()\[\];,]+\s*$|//|#|/\*|\*|<!--|\[[A-Za-z_][\w.]*(?:\(.*\))?\]\s*$|@\w)")
_VERB_MARK = {v: (rf"(?:Http{v.title()}\b|\.{v.lower()}\s*\(|@(?:\w+\.)?{v.lower()}\b|Map{v.title()}\b|"
                  rf"{v.title()}Mapping|methods\s*=\s*\[[^\]]*['\"]{v})")
              for v in ("GET", "POST", "PUT", "PATCH", "DELETE")}
_ANY_MARK = r"(?:\[Route\(|@(?:\w+\.)?(?:route|api_route)\b|\.route\s*\(|\.all\s*\(|Map\w*\(|RequestMapping)"
_LIT = re.compile(r"[\"'`]([^\"'`\n]*)[\"'`]")
_PARAM = re.compile(r"\{[^}]*\}|:[A-Za-z_]\w*|<[^>]*>")
_CTX = 3          # lines around the PR's own lines a repair may still touch


def on(tenant_id: str = "") -> bool:
    return "on" not in _OFF


# ── PURE: diff → new-file line numbers ─────────────────────────────────────
def _compress(nums: list) -> list:
    out: list = []
    for n in sorted(set(nums)):
        if out and n <= out[-1][1] + 1:
            out[-1][1] = n
        else:
            out.append([n, n])
    return out


def _overlaps(lo: int, hi: int, ranges: list) -> bool:
    return any(a <= hi and b >= lo for a, b in ranges or [])


def parse_patch(patch: str) -> dict:
    """PURE. {"ranges": added new-file lines, "code": meaningful added lines + the point of each removed line}."""
    added, code = [], []
    new = 0
    for ln in str(patch or "").splitlines():
        m = _HUNK.match(ln)
        if m:
            new = int(m.group(3))
            continue
        if not new or ln.startswith(("+++", "---", "\\")):
            continue
        if ln.startswith("+"):
            added.append(new)
            if not _NOISE.match(ln[1:]):
                code.append(new)
            new += 1
        elif ln.startswith("-"):
            if not _NOISE.match(ln[1:]):
                code.append(new)
        else:
            new += 1
    return {"ranges": _compress(added), "code": _compress(code)}


def file_entry(f: dict, clip: int = 6000) -> dict:
    """One PR file for visual.pr_changes(): path / status / clipped patch + the parsed FULL patch (when sent)."""
    patch = str((f or {}).get("patch") or "")
    out = {"path": (f or {}).get("filename"), "status": (f or {}).get("status"), "patch": patch[:clip]}
    if patch:
        out.update(parse_patch(patch))
    return out


def split_diff(diff_text: str) -> dict:
    """PURE. {path: parse_patch(...)} of a multi-file unified diff (git diff HEAD)."""
    out: dict = {}
    cur, buf = "", []
    for ln in str(diff_text or "").splitlines() + ["diff --git a/ b/"]:
        if ln.startswith("diff --git "):
            if cur:
                out[cur] = parse_patch("\n".join(buf))
            m = re.match(r"diff --git a/(.+?) b/(.+)$", ln)
            cur, buf = (m.group(2) if m else ""), []
        else:
            buf.append(ln)
    return out


def local_ranges(diffs: dict, repos: list, limit: int = 200) -> dict:
    """{repo short: {path: ranges}} from the single agent's {dir_name: (name_status, diff)}."""
    out: dict = {}
    for r in repos or []:
        short = str(getattr(r, "repo_full", "") or getattr(r, "dir_name", "")).split("/")[-1]
        files = split_diff(((diffs or {}).get(getattr(r, "dir_name", "")) or ("", ""))[1])
        if short and files:
            out[short] = dict(list(files.items())[:limit])
    return out


def with_local(changes: Optional[list], analysis: Any) -> Optional[list]:
    """The PR files, each completed from the single-agent session's own diff when its patch is missing; with no PR
    files at all, the session's diff alone. Never raises."""
    try:
        loc = (analysis or {}).get(LOCAL_KEY) if isinstance(analysis, dict) else None
        if not isinstance(loc, dict) or not loc or not on():
            return changes
        if not changes:
            return [{"repo": short, "files": [{"path": p, "status": "modified", **v} for p, v in files.items()]}
                    for short, files in loc.items()]
        for c in changes:
            files = loc.get(str(c.get("repo") or "").split("/")[-1]) or {}
            for f in c.get("files") or []:
                if "code" not in f and f.get("path") in files:
                    f.update(files[f["path"]])
        return changes
    except Exception as e:  # noqa: BLE001
        log.warning("route_scope.with_local_failed", error=type(e).__name__)
        return changes


# ── PURE: which routes of a changed file the change is about ───────────────
def _norm(path: str) -> str:
    segs = _PARAM.sub("{}", str(path or "").split("?")[0].lower()).strip("/").split("/")
    return "/".join(s for s in segs if s)


def anchors(text: str, routes: list) -> dict:
    """PURE. {route index: declaration line (1-based)} — the line with the route's verb marker and the longest quoted
    literal that ends its path (C# [HttpPost("x")], FastAPI @router.post("/x"), Express router.post('/x') …)."""
    lines = str(text or "").splitlines()
    best: dict = {}
    for i, r in enumerate(routes or []):
        full = _norm(r.get("path"))
        mark = re.compile(_VERB_MARK.get(str(r.get("method") or "").upper(), _ANY_MARK), re.I)
        top = (-1, 0)
        for n, ln in enumerate(lines, 1):
            if not mark.search(ln):
                continue
            for lit in _LIT.findall(ln):
                lt = _norm(lit)
                if lt and (full == lt or full.endswith("/" + lt)) and len(lt) > top[0]:
                    top = (len(lt), n)
        if top[1]:
            best[i] = top[1]
    return best


def _key(app: str, r: dict) -> str:
    return (f"{app} " if app else "") + f"{str(r.get('method') or '').upper()} {r.get('path')}"


def _read(root: str, path: str) -> str:
    try:
        with open(os.path.join(root, path), encoding="utf-8", errors="replace") as fh:
            return fh.read()
    except OSError as e:
        log.debug("route_scope.read_failed", error=type(e).__name__)
        return ""


def changed(changes: Optional[list], pools: list, roots: Optional[dict]) -> tuple:
    """([route keys], {short: {path: {"code", "ranges", "blocks"}}}) for the changed files of `changes` —
    pools = [(app, repo short, routes)] as run.changed_routes builds them; roots = {repo short: checkout dir}."""
    keys: list = []
    scope: dict = {}

    def add(k: str) -> None:
        if k not in keys:
            keys.append(k)
    for c in changes or []:
        short = str(c.get("repo") or "").split("/")[-1]
        for f in c.get("files") or []:
            path = str(f.get("path") or "")
            if not path or f.get("status") == "removed":
                continue
            for app, repo, rs in pools:
                mine = [r for r in rs if repo == short and str(r.get("file") or "").replace("\\", "/") == path]
                if not mine:
                    continue
                root = (roots or {}).get(short)
                text = _read(root, path) if root and "code" in f else ""
                an = anchors(text, mine) if text else {}
                order = sorted(set(an.values()))
                blocks: dict = {}
                for i, r in enumerate(mine):
                    if i not in an:                        # not located → counted, as before
                        add(_key(app, r))
                        continue
                    start = an[i]
                    end = next((x for x in order if x > start), 10 ** 9) - 1
                    blocks[_key(app, r)] = [start, end]
                    if _overlaps(start, start, f.get("ranges") or []) or _overlaps(start, end, f.get("code") or []):
                        add(_key(app, r))
                if blocks:
                    scope.setdefault(short, {})[path] = {"code": f.get("code") or [], "ranges": f.get("ranges") or [],
                                                         "blocks": blocks}
    return keys, scope


class Changed(list):
    """changed_routes() result: the list as before + the per-file scope for the repair lock."""

    def __init__(self, items=(), scope: Optional[dict] = None):
        super().__init__(items)
        self.scope = scope or {}


def rec_fields(reach: dict) -> dict:
    """What the journey record keeps for triage / repair (execute → rec)."""
    ch = (reach or {}).get("changed_routes")
    return {"changed_routes": [str(x) for x in ch or []], "changed_scope": getattr(ch, "scope", None) or {}}


# ── PURE: journey steps vs the changed routes ──────────────────────────────
def _by_app(changed_routes: Optional[list]) -> dict:
    from v2.journey import spec as _spec  # noqa: PLC0415
    return _spec._changed_by_app(changed_routes)


def is_changed_call(method: str, path: str, app: str, changed_routes: Optional[list]) -> Optional[bool]:
    """True / False; None when nothing is known for that app (no judgement)."""
    from v2.journey import spec as _spec  # noqa: PLC0415
    ch = _by_app(changed_routes).get(app or "")
    if not ch:
        return None
    m = str(method or "GET").upper()
    return any(cm in (m, "ANY") and _spec.route_exists(m, path, [{"method": cm, "path": p}]) for cm, p in ch)


def off_change(call: str, service: str, changed_routes: Optional[list]) -> bool:
    """PURE. A failed step's call («GET /x?q» of app `service`) is on a route this change does not touch."""
    parts = str(call or "").split(" ", 1)
    return len(parts) == 2 and is_changed_call(parts[0], parts[1], service or "", changed_routes) is False


def proves(journey: dict, changed_routes: Optional[list]) -> bool:
    """PURE. The journey walks a page, or calls at least one route this change touched (True when unknown)."""
    if not _by_app(changed_routes):
        return True
    for s in (journey or {}).get("steps") or []:
        k = s.get("kind")
        if k in ("ui", "walk"):
            return True
        if k in ("api", "poll") and is_changed_call(str(s.get("method") or "GET"), str(s.get("path") or ""),
                                                    str(s.get("app") or ""), changed_routes):
            return True
    return False


def derive_problems(spec_obj: dict, changed_routes: Optional[list]) -> list:
    """PURE (+flag). One problem per journey that proves nothing about the change (spec.derive's repair round)."""
    if not changed_routes or not on():
        return []
    ch = ", ".join(str(x) for x in list(changed_routes)[:8])
    return [f"{j.get('id')}: calls none of the routes this change is about (changed_routes: {ch}) — call one of "
            "them (setup reads may come first) or drop the journey"
            for j in (spec_obj or {}).get("journeys") or [] if isinstance(j, dict) and not proves(j, changed_routes)]


# ── PURE: a journey code repair stays inside the change ────────────────────
def repair_violations(repair_diff: str, scope: dict, changed_routes: Optional[list]) -> list:
    """PURE. Hunks of a repair (git diff -U0 vs the PR head) in a route file of the PR that land outside both the
    changed routes' blocks and the PR's own lines (±3). Old-side line numbers = the PR head's line numbers."""
    keep = {str(x) for x in changed_routes or []}
    bad: list = []
    cur = ""
    for ln in str(repair_diff or "").splitlines():
        if ln.startswith("diff --git "):
            m = re.match(r"diff --git a/(.+?) b/(.+)$", ln)
            cur = m.group(1) if m else ""
            continue
        m = _HUNK.match(ln)
        if not m or cur not in (scope or {}):
            continue
        lo = int(m.group(1))
        hi = lo + max(int(m.group(2) if m.group(2) is not None else 1), 1) - 1
        sc = scope[cur]
        allowed = [v for k, v in (sc.get("blocks") or {}).items() if k in keep] + \
            [[x - _CTX, y + _CTX] for x, y in (sc.get("ranges") or []) + (sc.get("code") or [])]
        if not _overlaps(lo, hi, allowed):
            bad.append(f"{cur}:{lo}-{hi}")
    return bad


__all__ = ["LOCAL_KEY", "Changed", "anchors", "changed", "derive_problems", "file_entry", "is_changed_call",
           "local_ranges", "off_change", "on", "parse_patch", "proves", "rec_fields", "repair_violations",
           "split_diff", "with_local"]
