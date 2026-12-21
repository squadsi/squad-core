"""
shared_utils.py — Shared utility functions used across the codebase.
"""


def normalize_repo_url(url: str) -> str:
    """
    Normalize ANY GitHub repo reference to owner/repo format.

    Handles:
      - https://github.com/owner/repo.git
      - https://github.com/owner/repo
      - git@github.com:owner/repo.git
      - owner/repo.git
      - owner/repo

    Returns: "owner/repo" (no protocol, no .git)
    Raises ValueError if format is invalid.
    """
    if not url:
        raise ValueError("Empty repo URL")

    url = url.strip()

    # SSH format
    if url.startswith("git@github.com:"):
        url = url[len("git@github.com:"):]
    # HTTPS format
    elif "github.com/" in url:
        url = url.split("github.com/", 1)[1]

    # Strip .git suffix
    if url.endswith(".git"):
        url = url[:-4]

    # Strip trailing slashes
    url = url.strip("/")

    # Validate format
    if not url or "/" not in url:
        raise ValueError(f"Invalid repo format: '{url}'. Expected 'owner/repo'.")

    return url
