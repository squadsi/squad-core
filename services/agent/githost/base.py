"""githost.base — the git host contract."""
from __future__ import annotations

from dataclasses import asdict, dataclass, field


@dataclass
class PullRequest:
    number: int
    url: str
    repo: str            # owner/name
    head: str            # work branch
    base: str            # target branch
    title: str = ""
    body: str = ""
    draft: bool = False
    state: str = "open"  # open | merged | closed
    head_sha: str = ""
    labels: list = field(default_factory=list)

    def to_dict(self) -> dict:
        return asdict(self)


class GitHost:
    """Where repos live. Implementations never raise for "not found": they return None."""

    name = "base"

    def clone_url(self, repo_full: str, token: str = "") -> str:
        raise NotImplementedError

    def default_branch(self, repo_full: str) -> str:
        return "main"

    def is_empty(self, repo_full: str, token: str = "") -> bool:
        """The repo exists but has no commit yet (no branch to start from). False when unknown."""
        return False

    async def open_pull_request(self, repo_full: str, *, head: str, base: str, title: str, body: str = "",
                                draft: bool = False, token: str = "") -> PullRequest | None:
        raise NotImplementedError

    async def find_open_pull_request(self, repo_full: str, head: str, token: str = "") -> PullRequest | None:
        return None

    async def get_pull_request(self, repo_full: str, number: int, token: str = "") -> PullRequest | None:
        return None

    async def merge_pull_request(self, repo_full: str, number: int, token: str = "") -> bool:
        return False
