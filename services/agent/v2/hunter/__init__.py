"""v2/hunter — the `/hunter` bug-hunt engine (scan → skeptical-triage → PROVE).

Public surface for the command handler + tests. The heavy real stages live in
`engine` (orchestration) and are wired by the caller; the flag + arg parser here
are pure and unit-tested.
"""
from __future__ import annotations

from dataclasses import dataclass

from v2.hunter.engine import (
    Candidate,
    Finding,
    HuntReport,
    is_proven,
    run_hunt,
    summarize,
    survives_triage,
)


@dataclass
class HuntTarget:
    """What the customer asked to hunt, parsed from the `/hunter` free-text."""
    mode: str = "repo"          # "repo" | "pr"
    repo: str = ""              # optional repo name/slug (else: connected repo)
    path: str = ""              # optional path/module scope
    pr_number: int = 0          # for mode == "pr"


def parse_hunt_args(text: str) -> HuntTarget:
    """PURE parse of the `/hunter` free-text (unit-tested). Forms:
        (empty)                 → repo mode, connected repo, whole tree
        <repo>                  → repo mode, that repo
        <repo> <path/module>    → repo mode, scoped to a path
        pr <#>                  → PR mode (hunt the PR diff)
    Tolerant: junk after a recognized form is ignored; a bad `pr` arg falls back
    to repo mode so a hunt is never silently dropped."""
    toks = (text or "").strip().split()
    if not toks:
        return HuntTarget(mode="repo")
    if toks[0].lower() in {"pr", "#pr", "pull"}:
        num = "".join(ch for ch in (toks[1] if len(toks) > 1 else "") if ch.isdigit())
        if num:
            return HuntTarget(mode="pr", pr_number=int(num))
        return HuntTarget(mode="repo")            # `pr` with no number → whole repo
    repo = toks[0]
    path = toks[1] if len(toks) > 1 else ""
    return HuntTarget(mode="repo", repo=repo, path=path)


__all__ = ["parse_hunt_args", "HuntTarget",
    "run_hunt", "summarize", "survives_triage", "is_proven",
    "Candidate", "Finding", "HuntReport",
]
