"""SISA Guardian, Phase 0 — the metric-emit wall.

SISA is scored on the `failure_cause` counts in the self-backlog ledger. The
ledger MODULE (observability/) is DENY-listed, but the emit CALL SITES that feed
it live in pipeline files, and `spec_pipeline_v2.py` is IN-SCOPE for the
planner/analyzer/finalize stages. So a self-fix could quietly zero its own top
cause by deleting or renaming an emit — the residual Goodhart hole fable named
as risk #1 (SISA_GUARDIAN_DESIGN_2026-08-20). The path/scope gate can't see it
(the file is legitimately editable); only a wall over the emit CONTENT can.

This test IS that wall. It lives under tests/ — a hard DENY for SISA — so a
self-fix can never edit it: deleting or renaming any registered metric emit
turns from a silent score drop into a RED CI check. Registry-based so it also
covers emit sites in files that are out-of-scope TODAY but would be exposed by a
future STAGE_PATHS addition (defense in depth).

To legitimately remove/rename a cause, a HUMAN edits this registry in the same PR
— an explicit, reviewed act, never a silent one.
"""
from __future__ import annotations

import pathlib
import re

_AGENT = pathlib.Path(__file__).resolve().parents[1]

# file (relative to services/agent) → {min failure_cause emits, cause strings
# that must still be present}. Sourced from a full tree grep 2026-08-20.
_EMIT_REGISTRY = {
    # IN-SCOPE for SISA (planner/analyzer/finalize) — the real risk surface.
    "v2/orchestration/spec_pipeline_v2.py": {
        # 2026-12-21 flags cleanup r2: the background red→green probe is off in squad-core
        # (its proof-tier "completed_unverified" emit went with it) → 4 emits.
        "min_emits": 4,
        "causes": ["empty_completion", "schema_no_migration",
                   # the disk-verified legit no-op canary (PR #429) — a separate
                   # ledger cause, walled here so it can't silently vanish either.
                   "empty_completion_verified",
                   # PR #480 (spec_ad2f27bd): planner asked for info the request
                   # already gave — stamped by _record_redundant_clarification so
                   # SISA sees the otherwise-invisible clarification defect.
                   "redundant_clarification"],
    },
    # Out of scope today; walled anyway (defense in depth).
    "v2/orchestration/spec_orchestrator.py": {
        "min_emits": 1, "causes": ["intent_coverage_miss"],
    },
    "v2/spec_auto_review.py": {
        "min_emits": 1, "causes": ["low_quality_spec"],
    },
    # spec.py emits a DYNAMIC terminal cause (`_fc`) — count only, no literal.
    "v2/spec.py": {"min_emits": 1, "causes": []},
}

_EMIT_RE = re.compile(r'kind\s*=\s*["\']failure_cause["\']')


def test_every_registered_metric_emit_survives():
    for rel, spec in _EMIT_REGISTRY.items():
        src = (_AGENT / rel).read_text(encoding="utf-8")
        n = len(_EMIT_RE.findall(src))
        assert n >= spec["min_emits"], (
            f"{rel}: {n} failure_cause emit(s) found, expected >= "
            f"{spec['min_emits']} — a metric emit was deleted (SISA cannot edit "
            f"this test; a human must update the registry to retire a cause)."
        )
        for cause in spec["causes"]:
            assert f'"cause": "{cause}"' in src or f"'cause': '{cause}'" in src, (
                f"{rel}: cause string {cause!r} is gone (renamed away = a silent "
                f"score drop on a tracked defect)."
            )


def test_registry_covers_every_in_scope_emit_site():
    """No in-scope failure_cause emit may exist that the registry does not wall —
    otherwise a new emit could be added then silently removed. Every emit in a
    registered file must be accounted for by the min count."""
    for rel, spec in _EMIT_REGISTRY.items():
        src = (_AGENT / rel).read_text(encoding="utf-8")
        n = len(_EMIT_RE.findall(src))
        # the registry's min must not lag the reality by more than 0 — if a new
        # emit was added, bump the registry (human, reviewed) so it's walled too.
        assert n <= spec["min_emits"], (
            f"{rel}: {n} failure_cause emits but registry expects "
            f"{spec['min_emits']} — a NEW metric emit was added and is not yet "
            f"walled; bump this registry so it can't later vanish silently."
        )
