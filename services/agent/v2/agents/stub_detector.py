"""High-confidence STUB / no-op detector for EFFECT-requiring acceptance
criteria (2026-09-30, spec_3a0569 / spec_fb6330-adjacent).

The Stripe webhook-processor milestone shipped a signature-verifying LOGGING
STUB — `log(...) + return Task.CompletedTask`, zero DB write — yet the spec
reported `completed`, reproducing the exact bug the customer opened it for.
`acceptance_shadow` couldn't catch it: the stub DID change a file, so the
tier-1 `no_files_changed` net never fired, and there is no body-level no-op
check anywhere in the pipeline.

This module is the missing primitive: given a criterion that requires an
EFFECT (persist / notify / publish / charge) and the code the milestone
produced for it, decide — with HIGH CONFIDENCE — whether the implementation
is an unambiguous no-op (a handler body that only logs and returns, an empty
/ `TODO` / `NotImplementedException` / `pass`-only body, a method that never
calls any persistence or notification layer).

Design contract:
  * PURE — no I/O, no globals, fully unit-testable. `looks_like_stub(...)`
    returns a reason string (truthy) on a confident stub, or "" otherwise.
  * HIGH-CONFIDENCE ONLY — a real-but-imperfect implementation MUST pass
    (return ""). Every ambiguous case defaults to "not a stub". The cost of a
    false positive (blocking a real feature) is far higher than a false
    negative here (this is one net among several).
  * LANGUAGE-AGNOSTIC enough for the C# `log + return Task.CompletedTask`
    case + Python / TS equivalents, working off the unified DIFF text.
  * NEVER RAISES on normal string inputs.
"""
from __future__ import annotations

import re

from observability.logging import get_logger

_log = get_logger("squadcode.stub_detector")

# ── Effect classes: a criterion in one of these REQUIRES a side effect ──────
# Each verb family maps to the code tokens that PROVE the effect is wired.
# Ordered most-specific-first only for readability; membership is a set test.
_EFFECT_VERBS = {
    "persist": (
        "persist", "record", "save", "store", "write", "insert", "update",
        "upsert", "delete", "remove", "commit", "log to", "log the",
    ),
    "notify": (
        "send", "notify", "alert", "email", "e-mail", "sms", "push", "publish",
        "broadcast", "dispatch", "webhook", "message the",
    ),
    "charge": (
        "charge", "refund", "invoice", "bill", "capture payment", "debit",
        "credit the", "checkout",
    ),
}
# A criterion is EFFECT-requiring iff it names one of these verbs. The regex is
# built once from the verb families; word-bounded so "logged" ≠ "log to".
_EFFECT_RE = re.compile(
    r"\b(" + "|".join(
        re.escape(v) for fam in _EFFECT_VERBS.values() for v in fam
    ) + r")\b",
    re.IGNORECASE,
)

# ── No-op body shapes (HIGH CONFIDENCE) ─────────────────────────────────────
# A handler/method body that consists ONLY of a log call then an inert return
# is the canonical stub. Matched against the ADDED lines of the diff for the
# criterion's files. We look at what was ADDED (lines starting with "+") — a
# stub is defined by what shipped, not what was deleted.

# Inert returns that carry NO side effect, per language.
_INERT_RETURN_RE = re.compile(
    r"^\s*return\s*(?:"
    r"Task\.CompletedTask"           # C# async no-op
    r"|Task\.FromResult\([^)]*\)"     # C# wrapped constant
    r"|null|None|true|false|\{\s*\}|\[\s*\]|Ok\(\)|NoContent\(\)"
    r"|Promise\.resolve\([^)]*\)"     # TS/JS no-op promise
    r")?\s*;?\s*$",
    re.IGNORECASE,
)
# Lines that are pure logging (no persistence/notification piggy-backed on).
_LOG_ONLY_RE = re.compile(
    r"^\s*(?:_?log(?:ger)?|console|print|System\.out|Console)\b"
    r"[.\w]*\s*[.(]",
    re.IGNORECASE,
)
# Explicit "not implemented" markers — unambiguous stubs.
_NOT_IMPL_RE = re.compile(
    r"\b(NotImplementedException|NotImplementedError|raise\s+NotImplemented"
    r"|throw\s+new\s+NotImplementedException|TODO|FIXME|XXX:?\s|"
    r"not\s+implemented|stub(?:bed)?|placeholder)\b",
    re.IGNORECASE,
)
# Boilerplate lines that don't count as "real work" when deciding log-only.
_NOISE_RE = re.compile(
    r"^\s*(?:"
    r"//|#|/\*|\*|\*/"                # comments
    r"|\{|\}|\)|\(|=>|;"              # lone braces / punctuation
    r"|public|private|protected|internal|static|async|override|def |func "
    r"|var |const |let |return\s*await\b"
    r")",
    re.IGNORECASE,
)

# Tokens that PROVE a real side effect is wired — if ANY appears in the added
# code, we do NOT call it a stub (fail-open toward "real work"). Deliberately
# broad: a false negative (missing a stub) is cheaper than a false positive.
_EFFECT_EVIDENCE_RE = re.compile(
    r"\b("
    # persistence layers / ORMs / SQL
    r"SaveChanges|DbContext|\.Add\(|\.AddAsync\(|INSERT\s+INTO|UPDATE\s+\w+\s+SET"
    r"|\.save\(|\.create\(|\.insert\(|\.update\(|\.upsert\(|\.commit\("
    r"|session\.add|db\.|cursor\.execute|repository\.|repo\.|\.persist\("
    r"|await\s+\w+\.Insert|await\s+\w+\.Update|\.ExecuteAsync|\.ExecuteNonQuery"
    # notification / transport
    r"|SendAsync|\.Send\(|SendEmail|SendMail|Publish\(|\.publish\(|Enqueue"
    r"|\.emit\(|producer\.|sns\.|ses\.|sqs\.|\.sendMessage|NotificationService"
    # payments
    r"|Charge|PaymentIntent|stripe\.|\.charge\(|Refund|CaptureAsync"
    r")",
    re.IGNORECASE,
)


def criterion_requires_effect(criterion: str) -> bool:
    """True when the criterion names a side-effecting verb (persist / notify /
    charge). Pure; never raises. This is the GATE for whether the stub check
    even applies — a criterion with no effect verb is out of scope."""
    return bool(_EFFECT_RE.search(criterion or ""))


def _added_body_lines(diff: str) -> list[str]:
    """The ADDED source lines from a unified diff (strip the leading '+', drop
    the '+++' file headers). Empty list on a non-diff / empty string."""
    out: list[str] = []
    for ln in (diff or "").splitlines():
        if ln.startswith("+") and not ln.startswith("+++"):
            out.append(ln[1:])
    return out


def _deleted_body_lines(diff: str) -> list[str]:
    """The REMOVED source lines from a unified diff (strip the leading '-', drop
    the '---' file headers). Empty list on a non-diff / empty string."""
    out: list[str] = []
    for ln in (diff or "").splitlines():
        if ln.startswith("-") and not ln.startswith("---"):
            out.append(ln[1:])
    return out


# A line that OPENS a conditional/guard block — the canonical dedup/idempotency
# fix is `if <already-processed>: return` (or a bail-out on a guard). An inert
# return INSIDE such a guard is early-exit control flow, NOT an unconditional
# method-body no-op, so it must not be flagged as a stub.
_GUARD_OPEN_RE = re.compile(
    r"^\s*(?:"
    r"if\b|else\s+if\b|elif\b|when\b"          # conditionals
    r"|while\b|for\b|foreach\b"                # loops (early break/continue/return)
    r"|catch\b|except\b|rescue\b"              # error-path returns
    r")",
    re.IGNORECASE,
)


def _has_guarded_inert_return(lines: list[str]) -> bool:
    """True when an inert return in `lines` is REACHED THROUGH a guard —
    either a same-line guard (`if seen: return`) or an inert return that
    follows a guard-opening line. This is early-exit control flow (the standard
    idempotency / dedup bail-out), not an unconditional body no-op."""
    guard_seen = False
    for ln in lines:
        stripped = ln.strip()
        if not stripped:
            continue
        opens_guard = bool(_GUARD_OPEN_RE.match(ln))
        # Same-line guard: `if already_processed: return;` / `if x then return`.
        if opens_guard and _INERT_RETURN_RE.search(ln):
            return True
        if opens_guard:
            guard_seen = True
            continue
        # An inert return AFTER a guard opened is that guard's early-exit body.
        if guard_seen and _INERT_RETURN_RE.match(ln):
            return True
        # A non-guard, non-blank signal line between the guard and the return
        # means the return is no longer the guard's immediate body — reset so a
        # trailing unconditional `log + return` at the end is still caught.
        if not _NOISE_RE.match(ln):
            guard_seen = False
    return False


def looks_like_stub(criterion: str, impl: str) -> str:
    """HIGH-CONFIDENCE no-op detector for an EFFECT-requiring criterion.

    `criterion`: the acceptance-criterion text (decides if an effect is
      required — if not, this always returns "").
    `impl`: the produced implementation for that criterion — either a unified
      DIFF (added lines are used) or a raw code body.

    Returns a short, customer-readable reason string when the implementation
    is an UNAMBIGUOUS no-op for a required effect, else "" (not a stub / can't
    tell). Pure; never raises on string inputs. Bias: when in doubt, "".
    """
    try:
        if not criterion_requires_effect(criterion):
            return ""
        text = impl or ""
        if not text.strip():
            # A required-effect criterion with an EMPTY body is a stub only if
            # we were actually handed the body; an empty string here means "no
            # impl captured" → can't tell → not a stub (fail-open).
            return ""

        # Work off ADDED diff lines when it looks like a diff; else the raw body.
        looks_diffy = any(
            l.startswith(("+", "-", "@@", "diff --git"))
            for l in text.splitlines()[:40]
        )
        added = _added_body_lines(text) if looks_diffy else text.splitlines()

        # If the ADDED code contains ANY real effect evidence, it is NOT a stub.
        # This is the primary false-positive guard (a real impl always trips it).
        joined = "\n".join(added)
        if _EFFECT_EVIDENCE_RE.search(joined):
            return ""

        # 1) Explicit not-implemented markers → unambiguous stub.
        if _NOT_IMPL_RE.search(joined):
            return (
                "the implementation is an explicit placeholder / not-implemented "
                "stub, but this criterion requires a real effect "
                "(save/send/charge)"
            )

        # 2) log-only + inert-return shape. Look only at the SIGNAL lines
        #    (drop comments/braces/signatures); require that EVERY signal line
        #    is either a log call or an inert return, AND that at least one
        #    inert return is present — a body that logs and then returns a
        #    no-op is the canonical `log + return Task.CompletedTask` stub.
        #
        #    FALSE-POSITIVE SPARES (2026-09-30 fable review): the canonical
        #    CORRECT webhook / idempotency dedup fix has ADDED lines shaped like
        #    a stub — "if event already processed: log + return early", or
        #    "delete the duplicate charge + add a log" — with the real change in
        #    the DELETED / conditional lines. Spare it two ways:
        #      (a) substantive DELETED lines → a real edit, not a fresh no-op
        #          handler (the spec_3a0569 stub was a WHOLE NEW handler, all
        #          added, zero deletions);
        #      (b) the inert return is a GUARDED early-exit (`if seen: return`)
        #          rather than an unconditional method-body no-op.
        #    The spec_3a0569 case — a new handler with an UNCONDITIONAL
        #    `log + return Task.CompletedTask` and no deletions — trips neither
        #    spare, so it is still caught.
        signal = [
            l for l in added
            if l.strip() and not _NOISE_RE.match(l)
        ]
        if not signal:
            return ""  # nothing but boilerplate captured → can't tell.
        has_inert_return = any(_INERT_RETURN_RE.match(l) for l in signal)
        all_log_or_inert = all(
            _LOG_ONLY_RE.match(l) or _INERT_RETURN_RE.match(l)
            for l in signal
        )
        if has_inert_return and all_log_or_inert:
            # (a) A real change removed code — not a fresh log-and-return no-op.
            deleted = _deleted_body_lines(text) if looks_diffy else []
            if any(d.strip() and not _NOISE_RE.match(d) for d in deleted):
                return ""
            # (b) The inert return is a guard-clause early-exit, not an
            #     unconditional body no-op — this is the standard dedup bail-out.
            if _has_guarded_inert_return(added):
                return ""
            return (
                "the handler only logs and returns with no side effect, but "
                "this criterion requires a real effect (save/send/charge)"
            )
        return ""
    except Exception as e:  # noqa: BLE001
        # Detector error MUST fall back to today's behavior (fail-open): a
        # crashing detector may never block a spec. Log so the swallow leaves a
        # trace (never silent).
        _log.warning("stub_detector_error", error=str(e))
        return ""
