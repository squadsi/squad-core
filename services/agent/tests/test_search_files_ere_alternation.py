"""test_search_files_ere_alternation — grep engine regex flavor regression.

Locks in the 2026-06-25 root-cause fix. LocalRepoManager.search_files
shells out to grep against a real clone. It MUST run in extended-regex
(ERE) mode so an LLM-written alternation query `a|b|c` means "a OR b OR c",
NOT a literal string containing pipes.

Pre-fix the engine was `grep -rn` (BRE), where `|` is a literal pipe. The
analyzer searched `payrequestoffers|PayRequestOffers|...` against a clone
that DID contain `payrequestoffers`, got 0 matches (it was grepping for
the literal pipe-joined string), burned 20 rounds, concluded the code
didn't exist, and emitted placeholder analysis — which made the planner
emit an empty plan and the spec fail (spec_051b8bd2e0fb4bb1).

This test patches ensure_repo to a real temp dir with a real file so the
real grep subprocess runs — a mock of search_files would not catch a
regex-flavor regression, since the bug lives in the grep args.
"""
from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest

from workspace.local_repo import LocalRepoManager


@pytest.fixture
def repo_with_endpoint(tmp_path: Path) -> Path:
    """A fake clone containing the symbol the analyzer couldn't find."""
    controllers = tmp_path / "MAS.APII" / "Controllers"
    controllers.mkdir(parents=True)
    (controllers / "API.cs").write_text(
        '        [HttpPost("payrequestoffers")]\n'
        "        public async Task<IActionResult> PayRequestOffers() { }\n",
        encoding="utf-8",
    )
    (controllers / "Other.cs").write_text(
        "        public void Unrelated() { }\n", encoding="utf-8"
    )
    return tmp_path


def _mgr(repo_path: Path) -> LocalRepoManager:
    mgr = LocalRepoManager(
        project_id="proj_test",
        repos={"v1API": "owner/v1API"},
        github_token="",
        tenant_id="tenant_test",
    )
    # search_files calls ensure_repo (clones). Point it at our temp dir.
    mgr.ensure_repo = lambda _alias, *a, **k: repo_path  # type: ignore[assignment]
    return mgr


def test_alternation_query_matches(repo_with_endpoint: Path):
    """`a|b|c` must mean alternation (ERE), not a literal pipe string.

    This is the exact query shape that returned 0 matches pre-fix.
    """
    mgr = _mgr(repo_with_endpoint)
    matches = mgr.search_files(
        "v1API",
        "payrequestoffers|PayRequestOffers|payrequestoffer|PayRequestOffer",
        "*.cs",
    )
    assert matches, "alternation query found nothing — grep is in BRE mode again"
    files = {m["file"] for m in matches}
    assert any("API.cs" in f for f in files), files


def test_literal_pipe_string_does_not_match(repo_with_endpoint: Path):
    """The literal pipe-joined string is NOT present in the file.

    Pins the meaning of the fix: ERE treats `|` as alternation, so the
    literal string `a|b` (which is what BRE matched on) finds nothing.
    """
    mgr = _mgr(repo_with_endpoint)
    # Escaped pipes => literal pipe chars; file has no pipes, so 0 matches.
    matches = mgr.search_files("v1API", r"payrequestoffers\|PayRequestOffers", "*.cs")
    assert matches == [], matches


def test_plain_literal_still_matches(repo_with_endpoint: Path):
    """Backward-compat: a plain literal query keeps working under ERE."""
    mgr = _mgr(repo_with_endpoint)
    matches = mgr.search_files("v1API", "payrequestoffers", "*.cs")
    assert any("API.cs" in m["file"] for m in matches), matches


def test_grouping_without_backslash(repo_with_endpoint: Path):
    """ERE: `(a|b)` groups without backslashes (BRE needed `\\(\\)`)."""
    mgr = _mgr(repo_with_endpoint)
    matches = mgr.search_files("v1API", "(HttpPost|HttpGet)", "*.cs")
    assert any("API.cs" in m["file"] for m in matches), matches
