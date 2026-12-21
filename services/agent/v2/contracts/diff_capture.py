"""Git argv for the per-file diff capture the contract extractors read.

Every language adapter keys its facts on the `+++ b/<path>` file header
(`typescript._added_lines_per_file`) and on the `{path: diff}` dict the
executor builds from `git diff --cached --name-only`. A repo (or a user-level
gitconfig inherited by the worker) that sets `diff.noprefix=true` drops the
`b/`, `diff.mnemonicPrefix=true` turns it into `i/`/`w/`/`c/`, and
`core.quotePath=true` (the default) octal-escapes a non-ASCII path so the
header never equals the dict key — the extractor then sees ZERO added lines
for that file and the contract gate silently judges an empty diff
(2026-09-06 extractor audit, PR 461). The `-c` overrides below pin the
header shape the extractors were written against.
"""

from __future__ import annotations

# `-c key=value` pairs: precede the sub-command so they apply to `git diff`.
GIT_DIFF_HEADER_CONFIG: tuple[str, ...] = (
    "-c", "diff.noprefix=false",
    "-c", "diff.mnemonicPrefix=false",
    "-c", "core.quotePath=false",
)


def git_diff_cached_cmd(*args: str) -> list[str]:
    """`git -c … diff --cached <args>` — the staged diff with the `a/`/`b/`
    prefixes and unquoted paths the extractors key on."""
    return ["git", *GIT_DIFF_HEADER_CONFIG, "diff", "--cached", *args]


__all__ = ["GIT_DIFF_HEADER_CONFIG", "git_diff_cached_cmd"]
