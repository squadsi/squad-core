"""test_atlas_freshness_event_driven_only — 2026-05-27 (revised).

Per founder directive: "the refreshness must occur only after the
default branch is updated."

Atlas re-index is event-driven:

  - Push to main/master  → webhooks/github.py:handle_push enqueues
                           via `enqueue_indexing` (ARQ delta job)
  - PR merged            → webhooks/github.py:handle_pull_request
                           also enqueues via `enqueue_indexing`

The freshness gate at `v2.atlas_freshness.ensure_projects_fresh` is
STILL invoked by the spec orchestrator/pipeline, but it is NON-
BLOCKING — it enqueues a background delta re-index, writes
`session.data.atlas_staleness[project_id]` so analyzer/planner
grounding can warn the LLM, and returns immediately. The customer's
spec proceeds with current atlas + a staleness warning.

What these tests pin (source-level):

1. The gate code MUST NOT call `asyncio.to_thread(index_project)` or
   spin a "still indexing… elapsed" customer-message pinger.
2. The gate MUST route re-indexes through `enqueue_indexing`.
3. The gate MUST expose `build_staleness_warning` so grounding
   helpers can prepend a "atlas may be out of date" block.
4. The push webhook MUST use `enqueue_indexing` (no in-process
   `index_repo` clone running in the API container).
5. The PR-merge webhook MUST use `enqueue_indexing`.
6. Both atlas grounding call sites in spec_pipeline.py MUST
   consult `build_staleness_warning` and prepend the warning when
   the project is flagged stale.

A future "simplification" that re-introduces synchronous reindex in
the spec hot path will trip these tests with the directive right in
the failure message.
"""
from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FRESH = ROOT / "v2" / "atlas_freshness.py"
PIPELINE = ROOT / "v2" / "orchestration" / "spec_pipeline.py"
GITHUB_HOOK = ROOT / "webhooks" / "github.py"


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


# ── 1) Gate is non-blocking ───────────────────────────────────────────


def test_gate_does_not_block_on_synchronous_reindex():
    """The synchronous `await asyncio.to_thread(index_project, ...)`
    call is REMOVED. Per founder directive, the gate never blocks
    the spec on a re-index."""
    src = _read(FRESH)
    assert "asyncio.to_thread(_index_project" not in src, (
        "atlas_freshness still blocks on `asyncio.to_thread(_index_project)`. "
        "Founder directive: 'refreshness must occur only after the default "
        "branch is updated' — the gate must enqueue and return immediately."
    )
    assert "asyncio.to_thread(index_project" not in src, (
        "atlas_freshness still blocks on `asyncio.to_thread(index_project)`"
    )
    # No customer-facing "still indexing… (Xs elapsed)" pinger.
    assert "_ping_while_indexing" not in src, (
        "atlas_freshness still spawns a 60s indexing-progress pinger — "
        "this only makes sense when the gate blocks. Should be gone."
    )
    assert "SQ_" + "ATLAS_REFRESH_PING_S" not in src, (
        "the pinger interval env var lingers — remove with the pinger"
    )


def test_gate_routes_reindex_via_enqueue_indexing():
    """The gate MUST trigger background re-index through ARQ's
    `enqueue_indexing` (idempotent via `indexing:{pid[:12]}` job id),
    same surface PR-merge and push webhooks use. Direct `index_project`
    or `index_repo` calls bypass the queue, run in the API container,
    and aren't visible to ARQ dashboards.
    """
    src = _read(FRESH)
    assert "from job_queue.enqueue import enqueue_indexing" in src, (
        "atlas_freshness must import enqueue_indexing to route re-indexes "
        "through ARQ"
    )
    assert "enqueue_indexing(" in src, (
        "atlas_freshness must call enqueue_indexing(...) — gate doesn't "
        "actually trigger any re-index"
    )


def test_gate_writes_staleness_for_grounding():
    """The gate MUST persist a staleness payload to session.data so
    analyzer/planner grounding helpers can fetch + format it into a
    warning block."""
    src = _read(FRESH)
    assert "atlas_staleness" in src, (
        "gate doesn't write atlas_staleness — grounding helpers will "
        "never know the atlas is stale"
    )
    assert "def _persist_staleness(" in src, "writer helper missing"
    assert "def get_atlas_staleness(" in src, "reader helper missing"
    assert "def build_staleness_warning(" in src, (
        "formatter helper missing — analyzer/planner grounding has "
        "nothing to call"
    )


# ── 2) Push webhook still wired, via ARQ ──────────────────────────────


def test_webhook_push_to_default_branch_enqueues_via_arq():
    """Push to main/master must enqueue a delta re-index through
    `enqueue_indexing`. The old in-process `index_repo` + asyncio.to_thread
    path is gone — runs in worker container, dashboard-visible, idempotent."""
    src = _read(GITHUB_HOOK)
    # Branch gate stays — never reindex on every-branch push.
    assert 'branch in ("main", "master")' in src, (
        "push webhook no longer gates on default branch — would reindex "
        "on every branch push"
    )
    # ARQ path is the canonical one.
    assert "enqueue_indexing" in src, (
        "push webhook doesn't enqueue indexing — re-index path broken"
    )


def test_webhook_push_no_longer_runs_index_repo_in_process():
    """The old in-process `index_repo` call (with `_get_index_lock` +
    `asyncio.to_thread(index_repo, ...)`) is gone. Push webhook
    delegates to ARQ like PR merge does."""
    src = _read(GITHUB_HOOK)
    # The `_locked_reindex` async helper from the old path must be gone.
    assert "_locked_reindex" not in src, (
        "push webhook still defines _locked_reindex — old in-process "
        "indexing path lingers"
    )
    assert "asyncio.to_thread(index_repo" not in src, (
        "push webhook still calls asyncio.to_thread(index_repo) — should "
        "be enqueue_indexing instead"
    )


def test_webhook_pr_merge_still_wired():
    """PR merge must still enqueue re-index of the affected project."""
    src = _read(GITHUB_HOOK)
    assert 'action == "closed" and pr.get("merged")' in src, (
        "PR merge gate missing — re-index won't fire on merge"
    )
    assert "enqueue_indexing" in src, (
        "PR merge handler doesn't enqueue indexing — re-index broken"
    )


# ── 3) Grounding consumes the staleness warning ───────────────────────


def test_spec_pipeline_prepends_staleness_warning_at_analyzer_site():
    """The analyzer grounding builder must consult `build_staleness_warning`
    and prepend its output to the brief when the project is stale.
    Without this, the analyzer treats stale atlas facts as authoritative."""
    src = _read(PIPELINE)
    assert "build_staleness_warning" in src, (
        "spec_pipeline never calls build_staleness_warning — the analyzer "
        "won't be warned about stale atlas"
    )
    # Anchor: import is from v2.atlas_freshness (single source of truth)
    assert "from v2.atlas_freshness import build_staleness_warning" in src, (
        "spec_pipeline must import build_staleness_warning from "
        "v2.atlas_freshness — that's where the staleness payload is "
        "written"
    )
