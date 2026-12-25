"""Customer streaming — the curation reducer + jargon scrubber (P1 core).

The SINGLE place that turns Squad's internal progress events into
customer-safe `CustomerEvent`s. It is the chokepoint the whole design hangs
on: redaction is STRUCTURAL — every label passes `_PROGRESS_FORBIDDEN_RE`,
and anything carrying an HTTP route/verb, file path, or engineering jargon
is dropped to a generic template, NEVER echoed to the customer.

Pure + total by construction:
  * a reducer `curate(prev, event) -> (new_state, CustomerEvent | None)`;
  * NO IO, NO send, NO `seq` allocation (the persister assigns `seq`
    atomically — see the plan: parallel todos + multi-worker make an
    in-memory counter race);
  * never raises.

Why the scrubber and not the existing redaction: `mask_secrets` /
`strip_project_ids` catch SECRETS + `proj_/spec_/…` ids only — they do NOT
strip `GET /v1/...`, `/api/...`, `Foo.cs`, or words like "endpoint". The
live spec intent `"Add the auth-gated GET /v1/bundle-user-order endpoint"`
sails straight through them. So this module carries its OWN deterministic
route/jargon scrubber, and the same compiled set is meant to be reused by
the generation-time `customer_label` validator (single source of truth).
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Optional

# ── The taxonomy: the stable, customer-facing vocabulary (9 phases) ────
PHASES = (
    "understanding", "planning", "paused", "building", "reviewing",
    "finalizing", "done", "hiccup", "stopped",
)

# Fixed, route-free templates for phases whose label is NOT derived from a
# per-todo customer_label. (`building` uses the todo's customer_label, with
# this generic as the fallback when it's missing or fails the scrub.)
_PHASE_TEMPLATE = {
    "understanding": "Looking at your project",
    "planning": "Planning the change",
    "paused": "Ready for your go-ahead",
    "building": "Working on the next change",   # generic fallback only
    "reviewing": "Checking it works",
    "finalizing": "Wrapping up and opening the pull request",
    "done": "Done — your pull request is ready",
    "hiccup": "Still working on it",            # NEVER narrate the retry/failure
    "stopped": "That didn't go through inside Squad — nothing was changed",
}

# Level per phase (UI styling + chat verbosity).
_PHASE_LEVEL = {
    "understanding": "info", "planning": "info", "paused": "attention",
    "building": "milestone", "reviewing": "info", "finalizing": "milestone",
    "done": "milestone", "hiccup": "info", "stopped": "error",
}

# ── The single source of truth for "this text leaks engineering detail" ──
# HTTP verb+slash, bare API routes, file paths, dotted namespaces, and the
# literal banned jargon. The SAME compiled object is meant to back the
# generation-time customer_label validator so the two can never diverge.
_PROGRESS_FORBIDDEN_RE = re.compile(
    r"\b(?:GET|POST|PUT|PATCH|DELETE|HEAD|OPTIONS)\b\s*/"          # verb + path
    r"|/(?:v\d+|api|admin|graphql|rest|oauth)\b[\w/{}.:%-]*"       # bare route
    r"|\b[\w./-]+\.(?:cs|ts|tsx|js|jsx|py|cshtml|razor|sql|json|ya?ml|csproj)\b"  # files
    r"|\bsrc/[\w./-]+"                                             # src/... paths
    r"|\b(?:ACA|MAS|EF|Identity)[._][\w.]+"                        # dotted namespaces
    r"|\b(?:endpoint|migration|schema|DbContext|DbSet|controller|handler|"
    r"repository|middleware|DTO|interceptor|guard\s+clause)\b",     # banned jargon
    re.IGNORECASE,
)


def scrub_label(text: Optional[str]) -> Optional[str]:
    """Return the trimmed label if it is customer-safe, else None (the
    caller falls back to the generic phase template). We REJECT-to-generic
    rather than partially redact — a half-scrubbed label reads worse than a
    clean generic one. Total."""
    try:
        t = (text or "").strip()
        if not t:
            return None
        if _PROGRESS_FORBIDDEN_RE.search(t):
            return None
        return t
    except Exception:
        return None


@dataclass(frozen=True)
class CustomerEvent:
    spec_ref: str
    phase: str
    label: str
    level: str
    pct: Optional[int] = None
    step: Optional[dict] = None       # {"i": 2, "n": 5} during `building`
    seq: int = 0                      # assigned by the persister, NOT here
    at: str = ""                      # stamped by the persister (no clock here)

    def as_dict(self) -> dict:
        return {
            "spec_ref": self.spec_ref, "seq": self.seq, "phase": self.phase,
            "label": self.label, "level": self.level, "pct": self.pct,
            "step": self.step, "at": self.at,
        }


@dataclass
class StreamState:
    """Reducer state — small, serializable (persisted one row per spec so it
    survives parallel todos + multi-worker; the pure reducer just threads
    it)."""
    last_phase: str = ""
    last_step: Optional[tuple] = None   # (i, n)
    fields: dict = field(default_factory=dict)


# Internal event type → curated phase. Types not present here are either
# SUPPRESSED (tool churn) or handled specially below.
_TYPE_PHASE = {
    "clone_start": "understanding",
    "analysis_start": "understanding",
    "spec_gen_progress": "planning",
    "planning": "planning",
    "awaiting_approval": "paused",
    "clarify": "paused",
    "milestone_start": "building",
    "preflight_status": "reviewing",
    "preview_phase": "reviewing",
    "commit_local": "finalizing",
    "branch_pushed": "finalizing",
    "pr": "finalizing",
    "done": "done",
    "stuck_detected": "hiccup",
    "push_retry": "hiccup",
    "no_progress_stop": "stopped",
    "plan_incomplete_block": "stopped",
    "preview_blocked": "stopped",
    "error": "stopped",
}

# Tool-level churn: increments internal progress but emits NOTHING.
_SUPPRESSED_TYPES = frozenset({
    "tool_start", "tool_done", "clone_done", "plan_incomplete_warning",
})


def curate(prev: StreamState, event: dict) -> tuple[StreamState, Optional[CustomerEvent]]:
    """Reduce one internal event into (new_state, CustomerEvent | None).

    Drops tool churn, collapses to phase/milestone boundaries, dedups by
    (phase, step), and scrubs every label. Never raises; on any oddity it
    returns (prev, None) — silence is safe, a leak is not.
    """
    try:
        if not isinstance(event, dict):
            return prev, None
        etype = str(event.get("type") or "")
        if etype in _SUPPRESSED_TYPES:
            return prev, None

        phase = _TYPE_PHASE.get(etype)
        if phase is None or phase not in PHASES:
            return prev, None  # unknown/internal-only → emit nothing

        data = event.get("data") if isinstance(event.get("data"), dict) else {}
        spec_ref = str(event.get("spec_ref") or data.get("spec_ref") or "")

        # step + label for `building`; label from the per-todo customer_label.
        step = None
        label = _PHASE_TEMPLATE.get(phase, "Working on it")
        if phase == "building":
            i, n = data.get("i"), data.get("n")
            if isinstance(i, int) and isinstance(n, int) and n > 0:
                step = {"i": i, "n": n}
            safe = scrub_label(data.get("customer_label"))
            label = safe or _PHASE_TEMPLATE["building"]
        elif phase == "paused":
            # a clarifying question is customer-authored already, but still
            # gets scrubbed (defense in depth) — else the generic prompt.
            label = scrub_label(data.get("question")) or _PHASE_TEMPLATE["paused"]
        elif phase == "done":
            n_pr = data.get("pr_count")
            if isinstance(n_pr, int) and n_pr > 0:
                label = f"Done — {n_pr} pull request{'s' if n_pr != 1 else ''} ready"

        # belt-and-suspenders: the FINAL label must always be clean.
        if scrub_label(label) is None and label not in _PHASE_TEMPLATE.values():
            label = _PHASE_TEMPLATE.get(phase, "Working on it")

        step_tuple = (step["i"], step["n"]) if step else None
        # dedup: same (phase, step) as last emitted → suppress.
        if phase == prev.last_phase and step_tuple == prev.last_step:
            return prev, None

        pct = None
        if step:
            pct = max(0, min(100, round((step["i"] - 1) / step["n"] * 100)))

        ev = CustomerEvent(
            spec_ref=spec_ref, phase=phase, label=label,
            level=_PHASE_LEVEL.get(phase, "info"), pct=pct, step=step,
        )
        new_state = StreamState(
            last_phase=phase, last_step=step_tuple, fields=dict(prev.fields),
        )
        return new_state, ev
    except Exception:
        return prev, None


__all__ = [
    "PHASES", "CustomerEvent", "StreamState", "curate", "scrub_label",
    "_PROGRESS_FORBIDDEN_RE",
]
