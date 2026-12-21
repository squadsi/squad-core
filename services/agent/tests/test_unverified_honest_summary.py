"""A completed_unverified spec must NOT be rendered to the customer as "✅ Done".

2026-09-11 (spec_d489ce): the reproduce+verify gate applied but could not prove
the fix; the spec ended `completed_unverified`, yet `_format_final_summary`
rendered the exact same "✅ Done — your pull request is ready" header as a clean
success (the ⚠️ warning arrived only as a trailing afterthought). This is how a
customer gets told a broken/unproven change is done.

Source-level pins (file-read, so no heavy v2 import under 3.9):
  * `_format_final_summary` takes an `unverified` flag and, when set, renders an
    honest "not yet verified" header instead of "Done";
  * finalize computes `_will_be_unverified` from the reproduce gate and passes it
    to the summary BEFORE sending it.
"""
import os

_AGENT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_SP = os.path.join(_AGENT, "v2", "orchestration", "spec_pipeline.py")
_SPV2 = os.path.join(_AGENT, "v2", "orchestration", "spec_pipeline_v2.py")


def _read(p):
    with open(p, encoding="utf-8") as f:
        return f.read()


def test_summary_takes_unverified_flag():
    src = _read(_SP)
    assert "def _format_final_summary(results: list[dict], unverified: bool = False" in src


def test_summary_renders_honest_header_when_unverified():
    src = _read(_SP)
    # the dedicated branch exists and does NOT claim "Done"
    assert "elif unverified:" in src
    assert "not yet verified" in src.lower()
    # the honest branch must come BEFORE the plain success headers so it wins
    i_unv = src.index("elif unverified:")
    i_done = src.index('"*✅ Done — your pull request is ready for review.*"')
    assert i_unv < i_done, "unverified branch must precede the plain ✅ Done header"


def test_finalize_computes_and_passes_unverified():
    src = _read(_SPV2)
    assert "_will_be_unverified = bool(" in src
    # derived from the reproduce gate's gated_unverified signal
    assert 'gated_unverified' in src
    # and handed to the summary
    assert "_format_final_summary(all_ms_results, unverified=_will_be_unverified" in src


def test_unverified_computed_before_summary_send():
    src = _read(_SPV2)
    i_compute = src.index("_will_be_unverified = bool(")
    i_send = src.index("_format_final_summary(all_ms_results, unverified=_will_be_unverified")
    assert i_compute < i_send, "must compute the verdict before rendering the summary"
