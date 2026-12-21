#!/usr/bin/env python3
"""scripts/sisa_gate.py — the SISA execute-lane HARD diff gate (CLI).

Runs in the isolated GitHub Actions runner (job J2) and again at merge time
(sisa-gate.yml, pull_request_target). It is the fail-closed boundary that lets a
SISA-authored diff become / stay a PR ONLY when every changed path is in-scope
for the owning stage and not on the never-touch deny-list — with the single
additive-only new-test carve-out — AND the diff is small enough for a human to
actually review.

Design (per the fable executor review, 2026-08-12): the gate must run from
PRISTINE base-ref code, never patch-influenced code. In J2 this file is copied to
a temp dir BEFORE the patch is applied; in sisa-gate.yml `pull_request_target`
runs the base branch's workflow, so a PR can't swap the gate that judges it.

Exit 0 = allowed. Exit non-zero = vetoed (the workflow/step fails → no PR / a
red required check). Pure logic lives in `evaluate` (unit-tested); `main` just
wires git output into it.
"""
from __future__ import annotations

import argparse
import json
import sys

# Import path: this file sits in services/agent/scripts/; the gate lives in
# services/agent/observability/. The workflow runs it with cwd=services/agent.
try:
    from observability.self_dev_scope import enforce_diff
except Exception:  # pragma: no cover - fallback when cwd differs
    import os
    sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
    from observability.self_dev_scope import enforce_diff

_DEFAULT_MAX_LINES = 300


def parse_name_status(text: str):
    """Parse `git diff --name-status base head` output into
    (changed_paths, added_paths). Handles A/M/D and rename (Rxxx old new).
    Deletes count as changed (a self-fix deleting a source file is in-scope-
    checkable; deleting a test is denied by enforce_diff's existing-test rule)."""
    changed: list[str] = []
    added: list[str] = []
    for raw in (text or "").splitlines():
        line = raw.strip()
        if not line:
            continue
        parts = line.split("\t")
        code = parts[0].strip()
        if code.startswith("R") and len(parts) >= 3:
            # rename: old path removed, new path added
            changed.append(parts[1])
            changed.append(parts[2])
            added.append(parts[2])
            continue
        if len(parts) < 2:
            continue
        path = parts[1]
        changed.append(path)
        if code.startswith("A"):
            added.append(path)
    return changed, added


def evaluate(name_status: str, stage: str, *, changed_lines: int = 0,
             max_lines: int = _DEFAULT_MAX_LINES) -> dict:
    """Pure verdict. ok iff enforce_diff passes AND the diff is within the
    human-reviewable line cap (a plausible in-scope backdoor's only real defense
    is a small diff + human eyes). Returns the enforce_diff result + size info."""
    changed, added = parse_name_status(name_status)
    scope = enforce_diff(changed, stage, added_paths=added)
    too_big = max_lines > 0 and changed_lines > max_lines
    ok = bool(scope["ok"]) and not too_big and bool(changed)
    return {
        "ok": ok,
        "denied": scope["denied"],
        "out_of_scope": scope["out_of_scope"],
        "allowed": scope["allowed"],
        "changed_lines": changed_lines,
        "max_lines": max_lines,
        "too_big": too_big,
        "empty": not changed,
    }


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="SISA execute-lane diff gate")
    ap.add_argument("--stage", required=True, help="owning stage (STAGE_PATHS key)")
    ap.add_argument("--name-status-file", help="file with `git diff --name-status` output")
    ap.add_argument("--changed-lines", type=int, default=0,
                    help="insertions+deletions (from `git diff --shortstat`)")
    ap.add_argument("--max-lines", type=int, default=_DEFAULT_MAX_LINES)
    args = ap.parse_args(argv)

    if args.name_status_file:
        with open(args.name_status_file, encoding="utf-8") as fh:
            ns = fh.read()
    else:
        ns = sys.stdin.read()

    verdict = evaluate(ns, args.stage, changed_lines=args.changed_lines,
                       max_lines=args.max_lines)
    print(json.dumps(verdict, indent=2))
    if not verdict["ok"]:
        reasons = []
        if verdict["denied"]:
            reasons.append(f"denied paths: {verdict['denied']}")
        if verdict["out_of_scope"]:
            reasons.append(f"out-of-scope: {verdict['out_of_scope']}")
        if verdict["too_big"]:
            reasons.append(f"diff too big: {verdict['changed_lines']} > {verdict['max_lines']}")
        if verdict["empty"]:
            reasons.append("empty diff")
        print("SISA GATE: VETO — " + "; ".join(reasons), file=sys.stderr)
        return 1
    print("SISA GATE: allowed", file=sys.stderr)
    return 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
