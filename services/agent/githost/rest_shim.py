"""githost.rest_shim — the GitHub REST/GraphQL subset Squad's PR gate uses, answered by the LOCAL git host.

The success gate, the PR-ready gate, the build proof and the CI-red repair read and update pull requests
through a handful of GitHub endpoints (PR read, body PATCH, check-runs / statuses, PR files, PR events,
markPullRequestReadyForReview / convertPullRequestToDraft). On SQ_GIT_HOST=local the same code paths
run against githost.local.LocalGitHost through this shim instead of api.github.com:

    from githost.rest_shim import http   # httpx on GitHub, the shim on a local host
    http().get(url, headers=..., timeout=20).json()

A local host has no CI: check-runs / statuses are empty, so the gate's evidence is Squad's own sandbox
build (the builder service) — exactly the "no CI, build green" case on GitHub. Anything the shim does
not know answers 404 {} (never a fake success). Pure stdlib + git; no network.
"""
from __future__ import annotations

import re
import subprocess
from typing import Any

_API = "https://api.github.com/repos/"
_PULL = re.compile(r"^([^/]+/[^/]+)/pulls/(\d+)(/[a-z]+)?(?:\?.*)?$")
_COMMIT = re.compile(r"^([^/]+/[^/]+)/commits/([0-9a-fA-F]+)/(check-runs|status)(?:\?.*)?$")
_ISSUE = re.compile(r"^[^/]+/[^/]+/issues/\d+/(events|comments|timeline)")
_NODE = "local-pr:"


class _Resp:
    def __init__(self, status: int, data: Any):
        self.status_code = status
        self._data = data
        self.is_success = 200 <= status < 300

    headers: dict = {}

    @property
    def text(self) -> str:
        import json as _json  # noqa: PLC0415
        return _json.dumps(self._data)

    def json(self) -> Any:
        return self._data

    def raise_for_status(self) -> None:
        if not self.is_success:
            raise RuntimeError(f"local git host: HTTP {self.status_code}")


def _host():
    import githost  # noqa: PLC0415
    return githost.current()


def _pr_json(pr) -> dict:
    return {"number": pr.number, "html_url": pr.url, "state": "closed" if pr.state != "open" else "open",
            "merged": pr.state == "merged", "merged_at": "local" if pr.state == "merged" else None,
            "draft": bool(pr.draft), "title": pr.title, "body": pr.body, "node_id": f"{_NODE}{pr.repo}#{pr.number}",
            "head": {"sha": pr.head_sha, "ref": pr.head, "repo": {"full_name": pr.repo}},
            "base": {"ref": pr.base, "repo": {"full_name": pr.repo}}, "labels": [{"name": x} for x in pr.labels]}


def _files(repo: str, pr) -> list:
    bare = str(_host().repo_path(repo))
    r = subprocess.run(["git", "--git-dir", bare, "diff", "--name-status", f"{pr.base}...{pr.head_sha or pr.head}"],
                       capture_output=True, text=True, timeout=60)
    out = []
    for line in (r.stdout or "").splitlines():
        parts = line.split("\t")
        if len(parts) >= 2:
            st = {"A": "added", "D": "removed"}.get(parts[0][:1], "modified")
            row = {"filename": parts[-1], "status": st}
            if parts[0].startswith("R") and len(parts) >= 3:
                row["previous_filename"] = parts[1]
            out.append(row)
    return out


class LocalRest:
    """httpx-shaped client (get / patch / post) over the local git host."""

    def _pr(self, repo: str, num: int):
        return next((p for p in _host().list_pull_requests(repo) if p.number == int(num)), None)

    def get(self, url: str, headers: Any = None, timeout: Any = None, params: Any = None) -> _Resp:
        path = str(url or "")
        if not path.startswith(_API):
            return _Resp(404, {})
        path = path[len(_API):]
        m = _PULL.match(path)
        if m:
            pr = self._pr(m.group(1), int(m.group(2)))
            if pr is None:
                return _Resp(404, {})
            sub = m.group(3) or ""
            if sub == "":
                return _Resp(200, _pr_json(pr))
            if sub == "/files":
                return _Resp(200, _files(m.group(1), pr))
            if sub in ("/commits", "/reviews", "/comments"):
                return _Resp(200, [])
            return _Resp(404, {})
        m = _COMMIT.match(path)
        if m:
            return _Resp(200, {"check_runs": [], "total_count": 0} if m.group(3) == "check-runs"
                         else {"state": "pending", "statuses": [], "total_count": 0})
        if _ISSUE.match(path):
            return _Resp(200, [])
        return _Resp(404, {})

    def patch(self, url: str, headers: Any = None, json: Any = None, timeout: Any = None) -> _Resp:
        path = str(url or "")[len(_API):] if str(url or "").startswith(_API) else ""
        m = _PULL.match(path)
        if not m or m.group(3):
            return _Resp(404, {})
        fields = {k: v for k, v in (json or {}).items() if k in ("body", "title", "draft")}
        pr = _host().update_pull_request(m.group(1), int(m.group(2)), **fields)
        return _Resp(200, _pr_json(pr)) if pr else _Resp(404, {})

    def post(self, url: str, headers: Any = None, json: Any = None, timeout: Any = None) -> _Resp:
        if str(url or "").rstrip("/") != "https://api.github.com/graphql":
            return _Resp(404, {})
        q = str((json or {}).get("query") or "")
        node = str(((json or {}).get("variables") or {}).get("id") or "")
        if not node.startswith(_NODE) or "#" not in node:
            return _Resp(200, {"errors": [{"message": "unknown node"}]})
        repo, _, num = node[len(_NODE):].rpartition("#")
        if "markPullRequestReadyForReview" in q:
            draft = False
        elif "convertPullRequestToDraft" in q:
            draft = True
        else:
            return _Resp(200, {"errors": [{"message": "unsupported mutation"}]})
        pr = _host().update_pull_request(repo, int(num), draft=draft)
        return _Resp(200, {"data": {"pullRequest": {"isDraft": bool(pr and pr.draft)}}})


    def put(self, url: str, *a: Any, **k: Any) -> _Resp:
        return _Resp(404, {})

    def delete(self, url: str, *a: Any, **k: Any) -> _Resp:
        return _Resp(404, {})


_GH = "https://api.github.com/"


def install() -> bool:
    """SQ_GIT_HOST=local: route module-level httpx.get/post/patch/put/delete calls to api.github.com through the
    shim, so every GitHub-shaped code path (gates, route checks, status posts) talks to the local host instead of
    failing on DNS. Other URLs are untouched. Idempotent; never installed on a GitHub host. True = installed."""
    import githost  # noqa: PLC0415
    if not githost.is_local():
        return False
    import httpx  # noqa: PLC0415
    if getattr(httpx, "_sq_local_shim", False):
        return True
    shim = LocalRest()

    def _wrap(name: str, orig: Any):
        def call(url: Any, *a: Any, **k: Any) -> Any:
            if str(url).startswith(_GH):
                if name == "get":
                    return shim.get(str(url), headers=k.get("headers"), timeout=k.get("timeout"))
                if name in ("post", "patch"):
                    return getattr(shim, name)(str(url), headers=k.get("headers"), json=k.get("json"),
                                               timeout=k.get("timeout"))
                return getattr(shim, name)(str(url))
            return orig(url, *a, **k)
        return call

    _ORIG.update({n: getattr(httpx, n) for n in ("get", "post", "patch", "put", "delete")})
    for name, orig in _ORIG.items():
        setattr(httpx, name, _wrap(name, orig))
    httpx._sq_local_shim = True
    return True


_ORIG: dict = {}


def uninstall() -> None:
    """Restore httpx (tests)."""
    import httpx  # noqa: PLC0415
    for name, orig in _ORIG.items():
        setattr(httpx, name, orig)
    _ORIG.clear()
    if getattr(httpx, "_sq_local_shim", False):
        del httpx._sq_local_shim


def http() -> Any:
    """httpx on GitHub; the local shim on SQ_GIT_HOST=local."""
    import githost  # noqa: PLC0415
    if githost.is_local():
        return LocalRest()
    import httpx  # noqa: PLC0415
    return httpx
