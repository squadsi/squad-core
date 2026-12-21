"""Zero-edit 'complete' after a killed attempt → corrective retry (2026-07-19).

Incident spec_9d7ece67 (scorm/certificates): a deploy killed an execution
attempt mid-todo; its uncommitted edits were rolled back, but the persistent
conversation still said "I made the edits". All 3 retries loaded that
conversation, believed it ("Do NOT re-read files"), submitted
complete-with-0-files in ONE round each, and GATE 3 blocked them → todo
EXHAUSTED with no real work attempted.

Two fixes pinned by source inspection (the surrounding functions need a live
LLM/db to execute):
  1. spec_pipeline_v2 retry feedback: a "0 file changes" failure gets a
     CORRECTIVE message that names the false-memory problem, demands fresh
     disk verification, and offers the honest NO_CHANGES_NEEDED path.
  2. claude_runner persistent-conversation marker: no longer asserts prior
     edits are preserved / forbids re-reading; instructs trusting the
     working tree over the conversation.
"""
import inspect


def test_zero_edit_retry_feedback_is_corrective():
    from v2.orchestration import spec_pipeline_v2 as sp
    src = inspect.getsource(sp)
    assert '"0 file changes" in _retry_err.lower()' in src
    assert "ROLLED BACK" in src
    assert "Do not trust remembered" in src
    assert "NO_CHANGES_NEEDED" in src


def test_conversation_marker_no_longer_claims_preserved_edits():
    import claude_runner as cr
    src = inspect.getsource(cr)
    # The poisonous claims are gone…
    assert "edits you've made, and the state of the working tree are all preserved" not in src
    assert "Do NOT re-read files you already have in context" not in src
    # …replaced by trust-the-disk instructions.
    assert "Trust the working tree over the conversation" in src
    assert "rolled back" in src
