"""pr_lifecycle/branch.py — branch naming + slug sanitation.

Naming convention:
    <SQ_BRANCH_PREFIX, default squad/><spec-short>-<slug>

where:
  - spec-short = first 8 chars of spec_id (deterministic, collision-resistant)
  - slug       = first 3-5 words of the spec title, kebab-case, ≤ 40 chars

Same (spec_id, repo) → same branch name → reused across todos.

Branches that collide (e.g. user already pushed manually to a similar
name) get a `-2`, `-3` suffix. We never force-push or overwrite.
"""
from __future__ import annotations

import re


def sanitize_slug(text: str, *, max_words: int = 5, max_chars: int = 40) -> str:
    """Convert free text into a git-safe kebab-case slug.

    - lowercase
    - non-alnum becomes single dash
    - trim consecutive dashes
    - max N words, max C chars
    - never starts/ends with dash
    """
    if not text:
        return ""
    s = text.strip().lower()
    # Replace non-[a-z0-9] runs with single dash
    s = re.sub(r"[^a-z0-9]+", "-", s)
    s = s.strip("-")
    if not s:
        return ""
    parts = s.split("-")
    # Drop empty parts that may have slipped through
    parts = [p for p in parts if p]
    parts = parts[:max_words]
    out = "-".join(parts)[:max_chars].rstrip("-")
    return out


def branch_name_for(spec_id: str, title: str = "") -> str:
    """Deterministic branch name for a (spec_id, title) pair.

    Same spec_id → same branch, regardless of which todo runs first.
    """
    short = (spec_id or "").replace("-", "")[:8] or "noid"
    from pr_lifecycle.pii_guard import slug_source  # noqa: PLC0415 — never a phone/email in a branch name
    slug = sanitize_slug(slug_source(title))
    if slug:
        return __import__("branding").branch(f"{short}-{slug}")
    return __import__("branding").branch(short)


_UNDERSCORE_SLUG_MIN = 3


def ascii_branch_slug(short_name: str = "", *, max_chars: int = 40) -> str:
    """snake_case branch slug for claude_runner._gen_branch: ASCII [a-z0-9_] only,
    '' when fewer than 3 chars survive (caller then uses a random suffix).

    2026-12-13: _gen_branch kept every str.isalnum() char, so an Arabic spec
    title became an Arabic head branch and GitHub showed the owner a
    "Hidden character warning" on the PR (acmev1#174 / v2#48)."""
    if not short_name:
        return ""
    from pr_lifecycle.pii_guard import slug_source  # noqa: PLC0415 — never a phone/email in a branch name
    s = slug_source(short_name).strip().lower().replace(" ", "_").replace("-", "_")
    s = re.sub(r"[^a-z0-9_]", "", s)
    s = re.sub(r"_{2,}", "_", s).strip("_")[:max_chars].rstrip("_")
    return s if len(s) >= _UNDERSCORE_SLUG_MIN else ""
