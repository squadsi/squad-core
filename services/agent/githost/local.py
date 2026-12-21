"""githost.local — a git host on the local disk (CI / offline / air-gapped).

Layout:  <root>/<owner>/<repo>.git        bare repository (clone + push target)
         <root>/<owner>/<repo>.git/squad/prs.json   pull requests (JSON records)

A pull request is a record {number, head, base, title, body, state, head_sha}
plus a ref refs/pull/<n>/head pinned at the pushed head. Merging fast-forwards
(or merges) base in the bare repo with plain git. PR URLs look like
`local://<owner>/<repo>/pull/<n>` so nobody mistakes them for GitHub links.
"""
from __future__ import annotations

import fcntl
import json
import os
import subprocess
import tempfile
from pathlib import Path

from githost.base import GitHost, PullRequest
from observability.logging import get_logger

log = get_logger("githost.local")

URL_PREFIX = "local://"


def _git(*args: str, cwd: str | None = None) -> str:
    r = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, timeout=60)
    if r.returncode != 0:
        raise RuntimeError(f"git {' '.join(args[:2])} failed: {r.stderr.strip()[:300]}")
    return r.stdout.strip()


class LocalGitHost(GitHost):
    name = "local"

    def __init__(self, root: str):
        if not root:
            raise ValueError("SQ_LOCAL_GIT_ROOT is required for SQ_GIT_HOST=local")
        self.root = Path(root)

    # ── repos ────────────────────────────────────────────────────────────
    def repo_path(self, repo_full: str) -> Path:
        owner, _, name = repo_full.strip("/").partition("/")
        return self.root / owner / f"{name or owner}.git"

    def clone_url(self, repo_full: str, token: str = "") -> str:
        return self.repo_path(repo_full).as_uri()

    def create_repo(self, repo_full: str, files: dict[str, str] | None = None, branch: str = "main") -> Path:
        """Create a bare repo with one initial commit (files: path -> content). Idempotent."""
        bare = self.repo_path(repo_full)
        if bare.exists():
            return bare
        bare.parent.mkdir(parents=True, exist_ok=True)
        _git("init", "-q", "--bare", "-b", branch, str(bare))
        with tempfile.TemporaryDirectory(dir=str(self.root)) as wd:
            _git("init", "-q", "-b", branch, wd)
            for rel, body in (files or {"README.md": f"# {repo_full}\n"}).items():
                p = Path(wd) / rel
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text(body)
            _git("add", "-A", cwd=wd)
            _git("-c", "user.name=squad", "-c", "user.email=squad@localhost", "commit", "-q", "-m", "initial", cwd=wd)
            _git("push", "-q", str(bare), f"{branch}:{branch}", cwd=wd)
        return bare

    def default_branch(self, repo_full: str) -> str:
        try:
            ref = _git("symbolic-ref", "--short", "HEAD", cwd=str(self.repo_path(repo_full)))
            return ref or "main"
        except Exception as e:  # noqa: BLE001 — empty / missing repo
            log.debug("githost.local.default_branch_failed", repo=repo_full, error=str(e)[:160])
            return "main"

    def is_empty(self, repo_full: str, token: str = "") -> bool:
        """A bare repo without any branch (git init --bare, nothing pushed yet)."""
        bare = self.repo_path(repo_full)
        if not bare.exists():
            return False
        try:
            return not _git("for-each-ref", "--count=1", "--format=%(refname)", "refs/heads", cwd=str(bare))
        except Exception as e:  # noqa: BLE001 — unreadable: not known to be empty
            log.debug("githost.local.is_empty_failed", repo=repo_full, error=str(e)[:160])
            return False

    def branch_sha(self, repo_full: str, branch: str) -> str:
        try:
            return _git("rev-parse", f"refs/heads/{branch}", cwd=str(self.repo_path(repo_full)))
        except Exception as e:  # noqa: BLE001 — branch not pushed (yet)
            log.debug("githost.local.branch_missing", repo=repo_full, branch=branch, error=str(e)[:160])
            return ""

    # ── pull requests ────────────────────────────────────────────────────
    def _db(self, repo_full: str) -> Path:
        p = self.repo_path(repo_full) / "squad" / "prs.json"
        p.parent.mkdir(parents=True, exist_ok=True)
        return p

    def _load(self, repo_full: str) -> list[dict]:
        p = self._db(repo_full)
        return json.loads(p.read_text()) if p.exists() else []

    def _save(self, repo_full: str, rows: list[dict]) -> None:
        p = self._db(repo_full)
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps(rows, indent=1))
        os.replace(tmp, p)

    def _url(self, repo_full: str, n: int) -> str:
        return f"{URL_PREFIX}{repo_full}/pull/{n}"

    def _locked(self, repo_full: str):
        fh = open(self._db(repo_full).with_suffix(".lock"), "w")  # noqa: SIM115 — closed by caller
        fcntl.flock(fh, fcntl.LOCK_EX)
        return fh

    def list_pull_requests(self, repo_full: str) -> list[PullRequest]:
        return [PullRequest(**r) for r in self._load(repo_full)]

    async def open_pull_request(self, repo_full: str, *, head: str, base: str, title: str, body: str = "",
                                draft: bool = False, token: str = "") -> PullRequest | None:
        sha = self.branch_sha(repo_full, head)
        if not sha:
            return None                      # nothing pushed: GitHub answers 422 here too
        fh = self._locked(repo_full)
        try:
            rows = self._load(repo_full)
            for r in rows:
                if r["head"] == head and r["state"] == "open":
                    return PullRequest(**r)
            n = 1 + max((r["number"] for r in rows), default=0)
            pr = PullRequest(number=n, url=self._url(repo_full, n), repo=repo_full, head=head,
                             base=base or self.default_branch(repo_full), title=title, body=body,
                             draft=draft, head_sha=sha)
            rows.append(pr.to_dict())
            self._save(repo_full, rows)
            _git("update-ref", f"refs/pull/{n}/head", sha, cwd=str(self.repo_path(repo_full)))
            return pr
        finally:
            fh.close()

    async def find_open_pull_request(self, repo_full: str, head: str, token: str = "") -> PullRequest | None:
        return next((p for p in self.list_pull_requests(repo_full) if p.head == head and p.state == "open"),
                     None)

    async def get_pull_request(self, repo_full: str, number: int, token: str = "") -> PullRequest | None:
        return next((p for p in self.list_pull_requests(repo_full) if p.number == int(number)), None)

    def update_pull_request(self, repo_full: str, number: int, *, body: str | None = None,
                            title: str | None = None, draft: bool | None = None) -> PullRequest | None:
        """PATCH-like update of a PR record (body / title / draft); None when not found."""
        fh = self._locked(repo_full)
        try:
            rows = self._load(repo_full)
            row = next((r for r in rows if r["number"] == int(number)), None)
            if row is None:
                return None
            for k, v in (("body", body), ("title", title), ("draft", draft)):
                if v is not None:
                    row[k] = bool(v) if k == "draft" else str(v)
            row["head_sha"] = self.branch_sha(repo_full, row["head"]) or row.get("head_sha", "")
            self._save(repo_full, rows)
            return PullRequest(**row)
        finally:
            fh.close()

    async def merge_pull_request(self, repo_full: str, number: int, token: str = "") -> bool:
        bare = str(self.repo_path(repo_full))
        fh = self._locked(repo_full)
        try:
            rows = self._load(repo_full)
            row = next((r for r in rows if r["number"] == int(number) and r["state"] == "open"), None)
            if row is None:
                return False
            with tempfile.TemporaryDirectory(dir=str(self.root)) as wd:
                _git("clone", "-q", bare, wd)
                _git("checkout", "-q", row["base"], cwd=wd)
                _git("-c", "user.name=squad", "-c", "user.email=squad@localhost", "merge", "-q", "--no-ff",
                     "-m", f"Merge pull request #{number} from {row['head']}", f"origin/{row['head']}", cwd=wd)
                _git("push", "-q", "origin", row["base"], cwd=wd)
            row["state"] = "merged"
            self._save(repo_full, rows)
            return True
        finally:
            fh.close()


def parse_url(url: str) -> tuple[str, int] | None:
    """local://owner/repo/pull/7 -> ("owner/repo", 7)."""
    if not (url or "").startswith(URL_PREFIX):
        return None
    rest = url[len(URL_PREFIX):]
    repo, _, n = rest.partition("/pull/")
    return (repo, int(n)) if n.isdigit() else None
