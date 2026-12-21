"""Honest-completion gate at finalize (2026-09-30, spec_3a0569 /
spec_fb6330-adjacent).

The Stripe subscription spec completed `completed` while its webhook-processor
milestone was a signature-verifying LOGGING STUB and the record-subscription +
alert milestones had NO work item planned at all — the PR's own acceptance
checklist literally rendered "no work item was planned for this" for them, and
the spec STILL completed. Two independent holes let this through:

  Piece 1 — a real acceptance criterion with NO work item planned
  (`coverage_honesty` verdict `NOT_PLANNED`) never affected the terminal
  state; the feature-acceptance gate only ever DOWNGRADES a clean `completed`
  to `partial_success` and only reads per-todo verdicts, never the plan-time
  coverage gaps.

  Piece 2 — a milestone whose implementation is a body-level no-op
  (`log + return Task.CompletedTask`, zero DB write) is invisible: the tier-1
  `no_files_changed` net can't fire (the stub DID change a file), and no
  body-level stub check existed. The per-todo `_shadow_acceptance` seam now
  persists a `stub_verdict` (see stub_detector); this gate reads it.

This module is the PURE decision primitive finalize calls. It returns a
verdict describing whether the spec must be an HONEST FAILURE (or, for the
non-critical/lower-confidence path, a downgrade) plus a customer-readable
cause naming the unaddressed criterion / stubbed milestone.

Flag-gated honest-completion-gate (str: off | shadow | apply, default
`shadow`). It ships SHADOW, not apply: Piece 1's `not_planned` signal is an
unvalidated spec-gen emission, so it must run log-only first — measuring the
real false-positive rate on live specs through the existing
`honest_completion spec=… mode=… block=…` telemetry line — BEFORE it may
convert a delivered spec's `completed` into `failed`/`partial`. `shadow` is
truly log-only (`block = mode == "apply" and …`). OFF = exactly today.
Fail-open: any error → today's behavior; low-confidence signals never block.
"""
from __future__ import annotations

import os
import re

from observability.logging import get_logger
from workspace.child_env import scrubbed_run as _scrubbed_run

_log = get_logger("squadcode.honest_completion_gate")

# The gate BLOCKS (honest-fail) only on high-confidence signals AND, by
# default, only on CRITICAL paths (payment / auth / security) to bound the
# blast radius — widen later by flipping `SQ_HONEST_COMPLETION_SCOPE=all`.
# `no_work_item` (Piece 1) is near-zero FP by construction (an explicit
# "no work item planned" marker), so it blocks fleet-wide; the `stub`
# signal (Piece 2) is scoped to critical paths first.
# WORD-BOUNDED (2026-09-30 fable review): raw substring containment over-
# classified specs as critical — "payload"→pay, "author"/"authored"→auth,
# "tokenizer"/"tokenise"→token, "billboard"→bill — which over-widened Piece 2
# blocking (a stub on a NON-critical criterion would block once the spec was
# mis-tagged critical). Each token now matches only as a whole word (or as the
# head of a longer word for the domain roots we DO want to catch, e.g.
# "payment"/"payments", "subscription(s)", "webhook(s)", "refund(ed)"), never
# mid-word. Compiled once; case-insensitive.
_CRITICAL_RE_TOKENS = (
    "pay", "payment", "payments", "stripe", "charge", "charges", "invoice",
    "invoices", "billing", "subscription", "subscriptions", "checkout",
    "refund", "refunds", "auth", "login", "password", "token", "tokens",
    "secret", "secrets", "webhook", "webhooks", "security", "permission",
    "permissions", "credential", "credentials", "oauth", "2fa", "mfa",
)
_CRITICAL_RE = re.compile(
    r"\b(" + "|".join(sorted(_CRITICAL_RE_TOKENS, key=len, reverse=True)) + r")\b",
    re.IGNORECASE,
)


def _scope_is_all() -> bool:
    """When true, the stub signal blocks on ANY path, not just critical ones."""
    return (os.getenv("SQ_HONEST_COMPLETION_SCOPE", "critical") or "").strip() \
        .lower() in {"all", "wide", "fleet"}


def _looks_critical(text: str) -> bool:
    return bool(_CRITICAL_RE.search(text or ""))


def evaluate(
    *,
    coverage_report: list,
    stub_hits: list,
    critical_spec: bool = False,
) -> dict:
    """PURE decision — no I/O, fully unit-testable.

    `coverage_report`: the `coverage_honesty.build_report` output — a list of
      `{criterion, verdict, detail, ...}`. `NOT_PLANNED` entries are the
      unaddressed-criterion signal for Piece 1.
    `stub_hits`: `[{title, criterion, reason}]` — milestones whose persisted
      per-todo `stub_verdict` flagged a high-confidence no-op (Piece 2).
    `critical_spec`: whether the spec as a whole is on a critical path
      (payment/auth/security) — set by the caller from the request text.

    Returns {block: bool, mode, cause, unaddressed[], stubs[], reasons[]}.
      `block` is True only when there is a high-confidence signal the mode +
      scope say to act on. The caller converts a block into an honest terminal
      state and surfaces `cause`. Never raises on normal inputs.
    """
    unaddressed: list[str] = []
    for item in coverage_report or []:
        if not isinstance(item, dict):
            continue
        if (item.get("verdict") or "") == "not_planned":
            crit = (item.get("criterion") or "").strip()
            if crit:
                unaddressed.append(crit)

    stubs: list[dict] = []
    for h in stub_hits or []:
        if not isinstance(h, dict):
            continue
        crit = (h.get("criterion") or "").strip()
        reason = (h.get("reason") or "").strip()
        if crit or reason:
            stubs.append({
                "title": (h.get("title") or "").strip(),
                "criterion": crit,
                "reason": reason,
            })

    scope_all = _scope_is_all()
    # Piece 1 fires fleet-wide (near-zero FP). Piece 2 fires on critical specs
    # first, or fleet-wide once scope is widened — and only on a criterion that
    # itself looks critical, so a stubbed logging helper on a non-critical path
    # never blocks until explicitly widened.
    block_unaddressed = bool(unaddressed)
    stub_blockers = [
        s for s in stubs
        if scope_all or critical_spec or _looks_critical(s["criterion"] or s["title"])
    ]
    block_stub = bool(stub_blockers)

    block = block_unaddressed or block_stub

    reasons: list[str] = []
    if block_unaddressed:
        reasons.append("no_work_item")
    if block_stub:
        reasons.append("effect_stub")

    cause = _build_cause(unaddressed, stub_blockers)
    return {
        "block": block,
        "mode": "apply",
        "cause": cause,
        "unaddressed": unaddressed,
        "stubs": stubs,
        "stub_blockers": stub_blockers,
        "reasons": reasons,
    }


def honest_state_from_verdict(current_state: str, verdict: dict) -> str:
    """Map a gate verdict onto the terminal state transition. Pure; the finalize
    state-machine calls this so the transition is unit-testable in isolation.

    Only ever adjusts a still-clean `completed`; never upgrades, never touches
    failed/partial/no_changes. An UNADDRESSED criterion (Piece 1) is an HONEST
    FAIL — the request was not built. An effect-STUB alone (Piece 2) is at least
    a `partial_success` — code shipped but a required effect is a no-op. Not a
    block (or a non-`completed` input) → unchanged."""
    if current_state != "completed":
        return current_state
    if not isinstance(verdict, dict) or not verdict.get("block"):
        return current_state
    if verdict.get("unaddressed"):
        return "failed"
    if verdict.get("stub_blockers"):
        return "partial_success"
    return current_state


def _build_cause(unaddressed: list, stub_blockers: list) -> str:
    """A single customer-readable cause naming the unmet criterion / stub."""
    parts: list[str] = []
    if unaddressed:
        names = "; ".join(c[:80] for c in unaddressed[:3])
        # Softened (2026-09-30 fable review): the signal is "no work item was
        # PLANNED for this criterion" — an unvalidated spec-gen emission — not a
        # proven "never built" (the work may already be covered elsewhere / by
        # existing code). Ask the customer to confirm rather than over-assert,
        # since the wording ships even in shadow and matters when it flips apply.
        parts.append(
            f"{len(unaddressed)} acceptance criterion(s) had no work item "
            f"planned; please confirm these were intended / not already "
            f"covered: {names}"
        )
    if stub_blockers:
        names = "; ".join(
            (s.get("criterion") or s.get("title") or "?")[:80]
            for s in stub_blockers[:3]
        )
        parts.append(
            f"{len(stub_blockers)} milestone(s) shipped a no-op stub for a "
            f"criterion requiring a real effect (save/send/charge): {names}"
        )
    return " | ".join(parts)


def collect_stub_hits(spec_id: str) -> list:
    """Read the per-todo `stub_verdict`s persisted by `_shadow_acceptance` and
    return the high-confidence hits. Never raises → [] on any error (fail-open;
    a DB hiccup must not fabricate a stub block)."""
    if not spec_id:
        return []
    try:
        import json as _json  # noqa: PLC0415

        import db as _db  # noqa: PLC0415
        hits: list[dict] = []
        with _db.get_cursor() as cur:
            cur.execute(
                "SELECT data->'title' AS t, data->'stub_verdict' AS v "
                "FROM todos WHERE spec_id = %s "
                "  AND (data->'stub_verdict'->>'is_stub') = 'true'",
                (spec_id,),
            )
            for row in cur.fetchall():
                v = row.get("v") if isinstance(row, dict) else row[1]
                t = row.get("t") if isinstance(row, dict) else row[0]
                if isinstance(v, str):
                    v = _json.loads(v)
                if isinstance(t, str) and t.startswith('"'):
                    t = _json.loads(t)
                if isinstance(v, dict) and v.get("is_stub"):
                    hits.append({
                        "title": str(t or ""),
                        "criterion": str(v.get("criterion") or ""),
                        "reason": str(v.get("reason") or ""),
                    })
        return hits
    except Exception as e:  # noqa: BLE001
        _log.warning("honest_completion_collect_stub_failed",
                     spec_id=str(spec_id)[:12], error=str(e))
        return []


def _final_diff_for_project(spec_id: str, project_id: str) -> str:
    """Base→FINAL-HEAD unified diff for one (spec, project) at FINALIZE, using
    the same workspace resolution + pre-spec base anchor as the per-todo probe.
    Returns "" on any skip (a missing diff must never confirm a stale stub).
    Never raises."""
    try:

        from v2 import workspace_pool  # noqa: PLC0415
        if not (spec_id and project_id):
            return ""
        path = workspace_pool.workspace_path(spec_id, project_id)
        if not workspace_pool.has_existing_checkout(path):
            return ""

        def _git(*args):
            return _scrubbed_run(["git", *args], cwd=path,
                                  capture_output=True, text=True, timeout=30)
        head = _git("rev-parse", "HEAD")
        if head.returncode != 0:
            return ""
        from v2.orchestration.spec_pipeline_v2 import (  # noqa: PLC0415
            _redgreen_parent_sha,
        )
        parent = _redgreen_parent_sha(_git)
        if not parent:
            return ""
        return _git("diff", parent, head.stdout.strip()).stdout or ""
    except Exception as e:  # noqa: BLE001
        _log.warning("honest_completion_final_diff_failed",
                     spec_id=str(spec_id)[:12], error=str(e))
        return ""


def _projects_for_hit(spec_id: str, hit: dict) -> list:
    """The project id(s) whose FINAL diff the hit's stub must be re-checked
    against: the covering todo's own `project_ids` when the title matches, else
    the union of every project touched by the spec's todos (so a cross-project
    effect is never missed). Never raises → [] on any error."""
    try:
        from v2 import spec as _spec  # noqa: PLC0415
        todos = _spec.list_todos_for_spec(spec_id) or []
        title = (hit.get("title") or "").strip().lower()
        matched: list[str] = []
        every: list[str] = []
        for t in todos:
            pids = [p for p in (t.get("project_ids") or [])
                    if isinstance(p, str) and p]
            for p in pids:
                if p not in every:
                    every.append(p)
            t_title = ((t.get("data") or {}).get("title") or "").strip().lower()
            if title and t_title == title:
                for p in pids:
                    if p not in matched:
                        matched.append(p)
        return matched or every
    except Exception as e:  # noqa: BLE001
        _log.warning("honest_completion_projects_for_hit_failed",
                     spec_id=str(spec_id)[:12], error=str(e))
        return []


def recompute_stub_hits(spec_id: str, hits: list) -> list:
    """FINALIZE recompute (2026-09-30 fable review): the per-todo `stub_verdict`
    is frozen off the diff AT THAT TODO'S completion — so a legit decomposition
    (todo A = a by-design skeleton, todo B = the real write) leaves A flagged
    `is_stub`, and a stale `is_stub` from a failed first attempt can survive a
    successful redo (shallow jsonb merge). Before a hit may BLOCK, re-run the
    detector against the spec's FINAL diff (base→final HEAD for the hit's
    project[s]); keep the hit only if it is STILL a stub in the final state.

    Fail-OPEN toward "still a stub": when the final diff can't be resolved
    (no workspace at finalize / git skip), we can't clear the hit here, so the
    original snapshot stands — but note blocking is `apply`-gated and default
    shadow, so an unclearable stale hit is still measured before it can act.
    Never raises → returns `hits` unchanged on any error."""
    if not spec_id or not hits:
        return hits or []
    try:
        from v2.agents.stub_detector import looks_like_stub  # noqa: PLC0415
        # Cache the final diff per project (one git op per project, not per hit).
        diff_cache: dict[str, str] = {}
        kept: list[dict] = []
        for h in hits:
            if not isinstance(h, dict):
                continue
            crit = (h.get("criterion") or "").strip()
            if not crit:
                kept.append(h)
                continue
            projects = _projects_for_hit(spec_id, h)
            if not projects:
                # Can't resolve a project → can't clear it → keep the snapshot.
                kept.append(h)
                continue
            still_stub = False
            saw_diff = False
            for pid in projects:
                if pid not in diff_cache:
                    diff_cache[pid] = _final_diff_for_project(spec_id, pid)
                final_diff = diff_cache[pid]
                if not final_diff.strip():
                    continue
                saw_diff = True
                if looks_like_stub(crit, final_diff):
                    still_stub = True
                    break
            if not saw_diff:
                # No usable final diff anywhere → can't clear → keep snapshot.
                kept.append(h)
            elif still_stub:
                kept.append(h)
            # else: delivered in the final state → drop the stale hit.
        return kept
    except Exception as e:  # noqa: BLE001
        _log.warning("honest_completion_recompute_failed",
                     spec_id=str(spec_id)[:12], error=str(e))
        return hits


def decide_for_spec(spec_id: str, *, request_text: str = "") -> dict:
    """Finalize entry: build the coverage report + stub hits for `spec_id` and
    return the `evaluate` verdict. Never raises → a non-blocking verdict on any
    error (fail-open). The caller only acts when `block` is True and `mode` is
    `apply`; `shadow` returns the verdict for telemetry without blocking."""
    try:
        from v2.orchestration import coverage_honesty as _ch  # noqa: PLC0415
        report = _ch.build_report(spec_id) if spec_id else []
        # The per-todo snapshots are TELEMETRY; recompute against the FINAL diff
        # before any of them may block (kills stale skeleton-then-write + redo
        # verdicts). Fail-open leaves the snapshot in place.
        stub_hits = recompute_stub_hits(spec_id, collect_stub_hits(spec_id))
        return evaluate(
            coverage_report=report,
            stub_hits=stub_hits,
            critical_spec=_looks_critical(request_text),
        )
    except Exception as e:  # noqa: BLE001
        _log.warning("honest_completion_decide_failed",
                     spec_id=str(spec_id)[:12], error=str(e))
        return {"block": False, "mode": "error", "cause": "", "reasons": [],
                "unaddressed": [], "stubs": [], "stub_blockers": []}
