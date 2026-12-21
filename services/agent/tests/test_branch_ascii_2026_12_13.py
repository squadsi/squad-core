"""Head branches are ASCII only (2026-12-13).

Single-agent on mode passed the Arabic spec title to claude_runner._gen_branch,
which kept every str.isalnum() char -> head branch
"squad/20261213-101644-إضافة_أدوات_داخل_الـ_mcp_…" (Acme acmev1#174 /
v2#48, spec_135a91a1) and GitHub showed a "Hidden character warning" on the PR.
"""
from __future__ import annotations

import asyncio
import re

import pytest

import claude_runner

ARABIC_TITLE = "إضافة أدوات داخل الـ mcp لرفع وقراءة محتوى الملفات"
ASCII_BRANCH = re.compile(r"^squad/\d{8}-\d{6}-[a-z0-9_]+$")


def test_arabic_title_gives_ascii_only_branch():
    b = claude_runner._gen_branch(ARABIC_TITLE[:40])
    assert b.isascii() and ASCII_BRANCH.match(b), b


def test_pure_arabic_title_falls_back_to_random_suffix():
    b = claude_runner._gen_branch("إضافة شرط كلمة السر ٨ أحرف")
    assert b.isascii() and re.match(r"^squad/\d{8}-\d{6}-[a-z]{4}$", b), b


def test_ascii_slug_filters_and_min_length():
    assert claude_runner._ascii_branch_slug(ARABIC_TITLE) == "mcp"
    assert claude_runner._ascii_branch_slug("الـ ab") == ""
    assert claude_runner._ascii_branch_slug("Café déjà vu") == "caf_dj_vu"
    assert claude_runner._ascii_branch_slug("") == ""


def test_branch_names_still_unique_same_second():
    names = {claude_runner._gen_branch("Add login page") for _ in range(20)}
    assert len(names) == 20
    arabic = {claude_runner._gen_branch(ARABIC_TITLE[:40]) for _ in range(20)}
    assert len(arabic) == 20 and all(n.isascii() for n in arabic)


def _spec(**kw):
    s = {"id": "spec_x", "user_message": ARABIC_TITLE, "analysis": {"intent": ARABIC_TITLE}}
    s.update(kw)
    return s


def test_other_branch_builders_stay_ascii():
    from pr_lifecycle.branch import branch_name_for
    assert branch_name_for("spec_135a91a1", ARABIC_TITLE) == "squad/spec_135-mcp"
    assert branch_name_for("spec_135a91a1", "إضافة أدوات") == "squad/spec_135"
