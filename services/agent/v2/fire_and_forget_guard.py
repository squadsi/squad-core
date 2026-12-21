"""v2/fire_and_forget_guard.py — review lens: background work that hides failures.

Squad shipped a fix (prod spec_963d4224 / v1 PR #239) that moved SCORM upload
processing to a fire-and-forget `Task.Run` — the client gets "success" the moment
the last chunk lands, but if the background extraction FAILS the error only goes
to the server log: the user is told it worked while the course silently never
appears. That is the "no-change / silent-failure rendered as success" class.

This guard scans a DELIVERED diff for that shape: newly-added fire-and-forget /
detached background work whose failure path is ONLY logged (no user-visible
status write, notification, or durable failure record). It is a REVIEW LENS —
pure, provider-agnostic, shadow-first, never raises. A finding does not block;
it surfaces "this background work hides its failures — add a status/notification
so the user learns when it fails" so the fix ships with failure visibility.

Not a linter for style — only the specific hide-the-failure pattern.
"""
from __future__ import annotations

import re
from dataclasses import dataclass

# Detached / fire-and-forget background work (C#, JS/TS, Python).
_FIRE_AND_FORGET = re.compile(
    r"(\b_\s*=\s*Task\.Run\b|\bTask\.Run\s*\(\s*async\b|\bTask\.Factory\.StartNew\b"
    r"|\bThreadPool\.QueueUserWorkItem\b|\bnew\s+Thread\s*\(|\.Forget\s*\(\)"
    r"|\bBackgroundJob\.Enqueue\b|\bfireAndForget\b|\bvoid\s+async\b"
    r"|\basyncio\.create_task\b|\bthreading\.Thread\s*\()", re.I)

# A user-VISIBLE failure signal (not just a log): a status/state write, a
# notification, a durable failure record the customer's flow can observe.
_FAILURE_VISIBLE = re.compile(
    r"(status\s*[=:]|\.status\b|setstatus|markfailed|mark_failed|updatestatus"
    r"|=\s*\w*Failed\b|\bnotif|notify|\balert\b|savechanges|\.save\(|insert\s+into"
    r"|update\s+\w+\s+set|record.*fail|fail.*record|report.*error|emit\b"
    r"|webhook|toast|errormessage|error_message)", re.I)

# A log-only failure sink — necessary but NOT sufficient (ops sees it, the user
# does not).
_LOG_ONLY = re.compile(r"(LogError|LogWarning|logger\.(error|warn)|console\.(error|warn)"
                       r"|log\.(error|warning|exception)|print\()", re.I)


@dataclass(frozen=True)
class FireForgetFinding:
    file: str
    line: str            # the fire-and-forget line (trimmed)
    reason: str

    def as_dict(self) -> dict:
        return {"file": self.file, "line": self.line[:200], "reason": self.reason}


def scan(diff_per_file: dict) -> list[FireForgetFinding]:
    """Return findings for files whose added code introduces fire-and-forget
    background work with NO user-visible failure path (only logging, or nothing).
    Pure; never raises. Per-file granularity: the fire-and-forget and its failure
    handling almost always live in the same changed file."""
    out: list[FireForgetFinding] = []
    if not isinstance(diff_per_file, dict):
        return out
    for path, diff in diff_per_file.items():
        if not isinstance(diff, str) or not diff:
            continue
        added = [ln[1:] for ln in diff.splitlines()
                 if ln.startswith("+") and not ln.startswith("+++")]
        if not added:
            continue
        blob = "\n".join(added)
        ff_line = _first_match_line(added, _FIRE_AND_FORGET)
        if ff_line is None:
            continue
        if _FAILURE_VISIBLE.search(blob):
            continue  # background work DOES surface failures — fine
        reason = ("background work's failure is only logged"
                  if _LOG_ONLY.search(blob)
                  else "background work has no failure handling")
        out.append(FireForgetFinding(
            file=path, line=ff_line.strip(),
            reason=f"detached background work + {reason} — the caller is told "
                   f"success immediately, so a failure is invisible to the user. "
                   f"Add a user-visible status / notification / durable failure "
                   f"record (e.g. a processing→ready/failed state the UI can poll)."))
    return out


def _first_match_line(lines: list, rx: "re.Pattern") -> "str | None":
    for ln in lines:
        if rx.search(ln):
            return ln
    return None


def customer_block(findings: list) -> str:
    """A short reviewer note (ops/PR-facing, not the end customer). "" when clean."""
    if not findings:
        return ""
    head = ("⚠️ Background work that hides its failures — add failure visibility:")
    lines = [f"• {f.file}: {f.reason.split('—')[0].strip()}" for f in findings[:5]]
    return head + "\n" + "\n".join(lines)


__all__ = ["FireForgetFinding", "scan", "customer_block"]
