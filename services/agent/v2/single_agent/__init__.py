"""v2/single_agent — the hybrid executor (spike 2026-12-13, Alex approved 06:20).

Squad keeps its OUTER shell (intake + acceptance criteria, owner-chat todos and
progress, one branch per repo, guards, build, PR, merge notices) and replaces
the staged plan → per-todo execute inside with ONE Claude Code headless session
that covers every repo of the request. A guard/build failure goes back into the
SAME session (`--resume`) for one repair round.

Flag single-agent-exec off | shadow | on (default **off** for every
tenant; a feature_flags row per tenant turns it on).
  * off    — byte-for-byte the staged pipeline.
  * shadow — the staged pipeline runs as today; the single agent runs in the
             background on a throwaway copy and only RECORDS (diff, gates, cost)
             in pipeline_events. It never pushes, opens a PR or posts.
  * on     — the single agent replaces planner + per-todo execution; Squad's
             finalize (build, gates, PR, cards) runs unchanged afterwards.
"""
from __future__ import annotations

MODES = ("off", "shadow", "on")


