"""Regression for 2026-05-24 (159M-token cost-tracking leak).

AWS invoice: 169M GLM-5 input tokens in 48h. `costs` table: 9.7M.
The other 159M (94%) were untracked because `cost.litellm_hook` was
only installed by the agent container's `main.py`, never by the
worker container's `job_queue/worker.py:startup()`.

The worker runs background LLM tasks:
  - run_analysis, run_execution, run_indexing (LLM-heavy)
  - atlas_recluster_and_narrate (cron, generates cluster narratives)
  - refresh_stale_atlas_projects (cron, triggers index_project →
    atlas extraction → one LLM description call per code node)

Every call from those tasks bypassed the cost hook, so the
`costs` table only saw the agent container's foreground spec
work — about 6% of total spend.

This test pins that the worker's startup() invokes install_hook().
A future refactor that drops the install brings the bug back.
"""
from __future__ import annotations


def test_worker_startup_installs_cost_hook():
    """The worker's startup() function must call install_hook so every
    background LLM call is tracked in the costs table the same way the
    agent container's main.py tracks it.

    Read the worker.py source as TEXT (not via import) because the
    `arq` dependency isn't always installed in local dev/test envs;
    the test cares about the source-level guarantee, not import
    success.
    """
    from pathlib import Path

    worker_path = Path(__file__).parent.parent / "job_queue" / "worker.py"
    src = worker_path.read_text()

    # Find startup() function body — everything from `async def startup(ctx):`
    # up to the next `async def` or top-level `def`.
    import re
    m = re.search(
        r"async def startup\(ctx\):.*?(?=\n(?:async )?def |\nclass )",
        src, re.DOTALL,
    )
    assert m, "startup(ctx) function not found in worker.py"
    body = m.group(0)
    assert "install_hook" in body or "install_cost_hook" in body, (
        "REGRESSION: job_queue/worker.py:startup() no longer calls "
        "install_hook() — every background LLM call (run_analysis, "
        "run_execution, run_indexing, atlas crons) will bypass the "
        "cost meter and your AWS invoice will diverge from the "
        "`costs` table. See 2026-05-24 incident: 94% of GLM-5 spend "
        "(159M tokens) was invisible because of this exact bug."
    )


def test_agent_main_installs_cost_hook():
    """Pin parity: main.py (agent container) also installs the hook.
    Catches a regression that would silently drop tracking from BOTH
    containers, which would zero out the costs table entirely."""
    from pathlib import Path

    main_path = Path(__file__).parent.parent / "main.py"
    src = main_path.read_text()
    assert "install_hook" in src or "install_cost_hook" in src
