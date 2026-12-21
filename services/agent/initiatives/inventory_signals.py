"""initiatives/inventory_signals.py — alive / dead evidence for the inventory (R4.4).

RULE (PROJECTS plan, pilot section 4): Jev NEVER decides alive/dead. An item's
health comes only from independent, checkable signals:

  git           last commit touching the path on the default branch (GitHub App,
                read-only REST) — fresh (<= SQ_PROJECTS_INV_STALE_DAYS, default
                365) / stale / not on the default branch (stale index)
  reachability  entry point in the file (endpoint / route), inbound links from
                OTHER files (imports, extends, frontend->endpoint calls), a table
                defined here read/written by an endpoint, a contract-registry
                consumer of an endpoint here, name-based callers ('calls' edges,
                low confidence)
  naming        old / legacy / deprecated / backup / placeholder markers, a
                superseded version (FooV1 while FooV3 exists) — supporting only

health:
  dead       a git dead signal AND an unreachable signal (two independent
             sources) AND no alive signal — never a single signal, never Jev
  working    fresh git AND reachable
  partial    still reachable but stale (legacy, partly used), or a superseded
             version that is still wired in
  uncertain  not enough evidence either way (missing git data, n/a reachability,
             fresh but no caller visible in the code index)
"""
from __future__ import annotations

import datetime as _dt
import os
import re
import threading
import time
from typing import Any, Optional

from observability.logging import get_logger

log = get_logger(__name__)

HEALTH = ("working", "partial", "dead", "uncertain")
NO_REACH_ROLES = ("test", "migration", "config", "docs")  # reachability is n/a for these

_MARKER_RX = re.compile(
    r"(?:^|[/_.\-\s])(old|legacy|deprecated|backup|bak|unused|obsolete|copy|temp|tmp)"
    r"(?:[/_.\-\s]|$)|works!", re.I)


def stale_days() -> int:
    try:
        return max(30, int(os.getenv("SQ_PROJECTS_INV_STALE_DAYS", "365") or 365))
    except ValueError:
        log.warning("inventory_stale_days_invalid")
        return 365


def name_markers(file_path: str, names=(), evidence=()) -> list[str]:
    out: list[str] = []
    for s in [file_path or ""] + list(names or []) + list(evidence or []):
        for m in _MARKER_RX.finditer(str(s)):
            tag = (m.group(1) or "placeholder").lower()
            if tag not in out:
                out.append(tag)
    return out[:5]


def _parse_ts(v) -> Optional[_dt.datetime]:
    if not v:
        return None
    if isinstance(v, _dt.datetime):
        return v if v.tzinfo else v.replace(tzinfo=_dt.timezone.utc)
    try:
        d = _dt.datetime.fromisoformat(str(v).replace("Z", "+00:00"))
    except ValueError:
        log.debug("inventory_bad_timestamp", raw=str(v)[:40])
        return None
    return d if d.tzinfo else d.replace(tzinfo=_dt.timezone.utc)


def classify(*, role: str, git: Optional[dict], reach: dict, markers=(),
             superseded: bool = False, now: Optional[_dt.datetime] = None) -> dict:
    """Pure. -> {health, confidence, signals:[{signal, kind, source, detail}],
    dead_sources:int}. reach keys: entry_points, inbound (dict link_type->n),
    table_used, contract_consumers, callers. git: {date} | {missing: True} |
    None (not checked / error)."""
    now = now or _dt.datetime.now(_dt.timezone.utc)
    sig: list[dict] = []

    def add(signal, kind, source, detail=""):
        sig.append({"signal": signal, "kind": kind, "source": source, "detail": str(detail)[:200]})

    # git
    if git and git.get("missing"):
        add("not_on_default_branch", "dead", "git", "no commit for this path on the default branch")
    elif git and _parse_ts(git.get("date")):
        d = _parse_ts(git.get("date"))
        age = (now - d).days
        if age <= stale_days():
            add("git_fresh", "alive", "git", f"last commit {d.date()} ({age} d)")
        else:
            add("git_stale", "dead", "git", f"last commit {d.date()} ({age} d)")
    # reachability
    reach = reach or {}
    if role not in NO_REACH_ROLES:
        found = False
        if reach.get("entry_points"):
            add("entry_point", "alive", "reachability",
                f"{reach['entry_points']} endpoint/route(s) in this file")
            found = True
        if reach.get("route_match"):
            add("route_match", "alive", "reachability", reach["route_match"])
            found = True
        inbound = {k: v for k, v in (reach.get("inbound") or {}).items() if v}
        if inbound:
            add("inbound_links", "alive", "reachability",
                ", ".join(f"{k}:{v}" for k, v in sorted(inbound.items())))
            found = True
        if reach.get("table_used"):
            add("table_used_by_endpoint", "alive", "reachability",
                f"{reach['table_used']} endpoint link(s) to tables defined here")
            found = True
        if reach.get("contract_consumers"):
            add("contract_consumer", "alive", "reachability",
                f"{reach['contract_consumers']} consumer(s) in the contract registry")
            found = True
        if reach.get("callers"):
            add("callers", "alive", "reachability",
                f"{reach['callers']} name-based caller file(s) (low confidence)")
            found = True
        if reach.get("name_refs"):
            add("referenced_by_name", "alive", "reachability",
                f"referenced in {reach['name_refs']} other file(s): "
                + ", ".join((reach.get("name_ref_files") or [])[:3]))
            found = True
        if not found:
            add("unreachable", "dead", "reachability",
                "no route/endpoint, no inbound link, no consumer, no caller in the code index")
    # naming (supporting only — never counted as an independent dead source)
    for m in markers or ():
        add("name_marker", "hint", "naming", m)
    if superseded:
        add("superseded_version", "hint", "naming", "a newer version of this symbol exists")

    alive = [s for s in sig if s["kind"] == "alive"]
    dead = [s for s in sig if s["kind"] == "dead"]
    hints = [s for s in sig if s["kind"] == "hint"]
    dead_sources = len({s["source"] for s in dead})
    alive_sources = {s["source"] for s in alive}
    dead_kinds = {s["signal"] for s in dead}
    if dead_sources >= 2 and not alive:
        health, conf = "dead", 0.7 + (0.1 if hints else 0.0)
    elif "git" in alive_sources and "reachability" in alive_sources and not dead:
        health, conf = ("partial", 0.6) if superseded else (
            "working", min(0.95, 0.75 + 0.05 * (len(alive) - 2)))
    elif "reachability" in alive_sources and dead_kinds & {"git_stale", "not_on_default_branch"}:
        # still wired in, but nobody touched it for a long time: legacy / partly used
        health, conf = "partial", 0.6
    elif alive and role in NO_REACH_ROLES and "git" in alive_sources:
        health, conf = "working", 0.6
    else:
        # e.g. recently changed but no caller visible in the code index (C# handlers,
        # templates): the index can't tell — ask, don't guess
        health, conf = "uncertain", 0.4 if alive else 0.3
    return {"health": health, "confidence": round(conf, 2), "signals": sig,
            "dead_sources": dead_sources}


# ── GitHub (read-only) ────────────────────────────────────────────────────

class GitBudget:
    """Thread-safe call counter + spacing for GitHub REST calls."""

    def __init__(self, max_calls: int, spacing_s: float = 0.1):
        self.max_calls = max(0, int(max_calls))
        self.spacing_s = max(0.0, float(spacing_s))
        self.calls = 0
        self.errors = 0
        self._lock = threading.Lock()
        self._last = 0.0

    def take(self) -> bool:
        with self._lock:
            if self.calls >= self.max_calls:
                return False
            wait = self._last + self.spacing_s - time.monotonic()
            if wait > 0:
                time.sleep(wait)
            self._last = time.monotonic()
            self.calls += 1
            return True


def _gh_get(url: str, token: str, params: dict, timeout: float = 10.0):
    import httpx  # noqa: PLC0415
    return httpx.get(url, params=params, timeout=timeout,
                     headers={"Authorization": f"Bearer {token}",
                              "Accept": "application/vnd.github+json",
                              "X-GitHub-Api-Version": "2022-11-28"})


def last_commit(repo_full: str, path: str, token: str, budget: GitBudget,
                *, getter=None) -> Optional[dict]:
    """{date, sha, message} | {missing: True} | None (budget/error). GET only."""
    if not (repo_full and token) or not budget.take():
        return None
    get = getter or _gh_get
    try:
        params: dict = {"per_page": 1}
        if path:
            params["path"] = path
        r = get(f"https://api.github.com/repos/{repo_full}/commits", token, params)
        if r.status_code != 200:
            budget.errors += 1
            log.info("inventory_git_non_200", repo=repo_full, status=r.status_code)
            return None
        data = r.json() or []
        if not data:
            return {"missing": True}
        c = data[0] or {}
        commit = c.get("commit") or {}
        return {"date": ((commit.get("committer") or {}).get("date")
                         or (commit.get("author") or {}).get("date")),
                "sha": str(c.get("sha") or "")[:12],
                "message": str(commit.get("message") or "").split("\n", 1)[0][:120]}
    except Exception as e:  # network / JSON — never raise into the sweep
        budget.errors += 1
        log.info("inventory_git_failed", repo=repo_full, error=str(e)[:200])
        return None


def repo_full_name(repos_field: Any, repo_name: str) -> str:
    """projects.repos ({alias: 'owner/name' | url}) -> 'owner/name'."""
    repos = repos_field or {}
    if isinstance(repos, str):
        import json  # noqa: PLC0415
        try:
            repos = json.loads(repos)
        except ValueError:
            log.debug("inventory_repos_field_unparsable")
            return ""
    if not isinstance(repos, dict):
        return ""
    val = repos.get(repo_name) or (next(iter(repos.values())) if len(repos) == 1 else "")
    s = str(val or "").strip().rstrip("/")
    if "github.com/" in s:
        s = s.split("github.com/", 1)[1]
    if s.endswith(".git"):
        s = s[:-4]
    return s if s.count("/") == 1 else ""


def freshness(index_rows: list[dict], heads: dict, *, grace_days: int = 1) -> list[dict]:
    """Pure. Per repo: atlas index date vs default-branch head commit date.
    stale = the repo has commits newer than the index (+ slack)."""
    out = []
    for r in index_rows:
        head = heads.get(r.get("project_id")) or {}
        li = _parse_ts(r.get("last_indexed"))
        hd = _parse_ts(head.get("date"))
        stale = bool(li and hd and hd > li + _dt.timedelta(days=grace_days))
        out.append({**r, "last_indexed": li.isoformat() if li else None,
                    "head_commit_at": hd.isoformat() if hd else None,
                    "stale_index": stale})
    return out
