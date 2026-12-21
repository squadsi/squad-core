"""Two root fixes from the 2026-07-19 stripe-key infinite loop.

Incident spec_ccea7931: customer asked to REPLACE the public Stripe key
(pk_live_…). Execution succeeded (GATE 3 passed, 2 files) — then the S6
secret rail blocked the commit on 'pk_live' 3× per todo; the exhausted
todos left milestones 'executing'; finalize refused; hung-claim recovery
re-drove the same todos forever.

  1. S6 diff-block: pk_live_/pk_test_ (Stripe PUBLISHABLE keys — public
     by design) no longer block a commit; sk_/rk_/whsec_ still do.
     Masking of chat OUTPUT stays broad (pk still masked — harmless).
  2. Exhausted todos write TERMINAL milestone state (failed) so finalize
     can settle and recovery never re-drives them.
"""
import inspect

from v2.agents.deep_analysis import safety


def test_publishable_stripe_key_does_not_block_commit():
    diff = "+  stripe_key: 'pk_live_51SwULAC9aXYZ0123456789abcd',\n"  # pragma: allowlist secret
    assert safety.find_secrets_in_diff(diff) == []


def test_secret_stripe_keys_still_block():
    for prefix in ("sk_live_", "rk_live_", "whsec_test_"):
        diff = f"+  key = '{prefix}51SwULAC9aXYZ0123456789abcd'\n"  # pragma: allowlist secret
        hits = safety.find_secrets_in_diff(diff)
        assert hits, prefix


def test_other_secrets_still_block():
    diff = "+  token = 'ghp_" + "a" * 30 + "'\n"
    assert safety.find_secrets_in_diff(diff)


def test_masking_output_still_masks_pk():
    # OUTPUT masking stays conservative — pk body still masked in prose.
    masked = safety.mask_secrets("use pk_live_51SwULAC9aXYZ0123456789abcd here")  # pragma: allowlist secret
    assert "51SwULAC9aXYZ0123456789abcd" not in masked
    assert "pk_live_" in masked


def test_exhausted_path_writes_terminal_milestones():
    from v2.orchestration import spec_pipeline_v2 as sp
    src = inspect.getsource(sp)
    block = src[src.index("EXHAUSTED"):]
    assert "update_milestone_status" in block
    assert "MILESTONE_TERMINAL" in block
    assert "exhausted.milestone_terminal_write_failed" in block
