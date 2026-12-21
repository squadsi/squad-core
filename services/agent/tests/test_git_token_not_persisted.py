"""Secret-leak fix (2026-06-16): GitHub App tokens must never rest in a
clone's .git/config.

A prod workspace's `git remote get-url origin` exposed a live
`https://x-access-token:ghs_...@github.com/...` URL. Every network git op
(clone/pull/push/reclone) used to set that tokenized URL on origin and leave
it there. The fix keeps origin TOKENLESS at rest and injects the token
just-in-time, scrubbing it in `finally`. These tests pin the deterministic
pieces of that contract.
"""
from __future__ import annotations


def test_strip_token_from_url():
    from v2.workspace_pool import _strip_token_from_url
    assert _strip_token_from_url(
        "https://x-access-token:ghs_LIVESECRET@github.com/Acme/v2.git"
    ) == "https://github.com/Acme/v2.git"
    # already clean → unchanged
    assert _strip_token_from_url(
        "https://github.com/Acme/v2.git"
    ) == "https://github.com/Acme/v2.git"
    # unrecognized → "" (caller leaves origin as-is)
    assert _strip_token_from_url("git@example:foo") == ""
    assert _strip_token_from_url("") == ""
    # the stripped result never contains the token
    out = _strip_token_from_url(
        "https://x-access-token:ghs_LIVESECRET@github.com/o/r.git"
    )
    assert "ghs_" not in out and "x-access-token" not in out


def test_local_repo_has_clean_url_builder():
    """LocalRepoManager exposes a tokenless URL builder + a just-in-time
    authed runner, and the network methods route through them."""
    import inspect

    from workspace import local_repo
    src = inspect.getsource(local_repo)
    # the tokenless builder + the just-in-time wrapper exist
    assert "def _clean_remote_url(" in src
    assert "def _run_git_authed(" in src
    # clone + pull + push all scrub origin back to the clean URL
    assert src.count("_clean_remote_url(repo_alias)") >= 3


def test_lheavy_push_scrubs_token():
    """The finalize push (spec_pipeline_v2._lheavy_push_branch) must scrub
    origin back to a tokenless URL after pushing."""
    import inspect

    from v2.orchestration import spec_pipeline_v2
    src = inspect.getsource(spec_pipeline_v2._lheavy_push_branch)
    assert "_scrub_origin" in src
    assert 'auth_clone_url(repo_full)' in src  # the clean (token-free) url of the current git host
    import githost
    assert githost.auth_clone_url("o/r") == "https://github.com/o/r.git"   # GitHub: no token in it
