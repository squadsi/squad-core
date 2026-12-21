"""v2/agents/diagnosis/models.py — dataclasses for the bug-diagnosis pass.

Two structured artifacts flow through the diagnosis pipeline:

  * FailureSignal — the anchor. What the customer actually reported went
    wrong: the error string, endpoint, method, payload, expected/actual,
    HTTP status, stack frames. Extracted deterministically where the
    message carries a machine-recognisable shape (URL / status / quoted
    error), lightly LLM-assisted otherwise. This is the thing a human
    reaches for FIRST — "what does the failure literally say?" — before
    reading any code.

  * RootCause — the localized defect. The exact code point where actual
    behaviour diverges from expected: file, line, symbol, a one-line
    `divergence` describing what's wrong, and the `minimal_fix_target`.
    This rides the `discovery_root_cause` session channel to spec_gen so
    the spec is authored as the MINIMAL fix at that location — not a
    breadth-first rebuild.

Both are best-effort. An empty/low-confidence result is a first-class
outcome: the pipeline then behaves exactly as it does today (no bias).
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Optional

from observability.logging import get_logger

_log = get_logger("squadcode.diagnosis.models")


def _coerce_int(value: Any, default: int = 0) -> int:
    """Tolerant int coercion — a bad value degrades to `default` without a
    bare swallow (the ratchet reads a bare except-return as a silent
    error-hide; this keeps the intent explicit and testable)."""
    if value is None:
        return default
    if isinstance(value, bool):
        return default
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    s = str(value).strip()
    return int(s) if s.lstrip("-").isdigit() else default


def _coerce_float(value: Any, default: float = 0.0) -> float:
    """Tolerant float coercion (see `_coerce_int`)."""
    if value is None:
        return default
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    s = str(value).strip()
    try:
        return float(s)
    except ValueError as e:
        _log.debug("diagnosis.coerce_float_miss", value=s[:40], error=f"{type(e).__name__}")
        return default


@dataclass(slots=True)
class FailureSignal:
    """The customer-provided evidence of the failure, structured.

    Every field is optional — a bug report may carry only an error
    string, only an endpoint, or a full HTTP trace. `is_actionable`
    tells the caller whether there's enough of an anchor to bother
    running a localization loop.
    """
    error_message: str = ""          # e.g. "No Details"
    endpoint: str = ""               # e.g. "/v1/coupon/MC26"
    http_method: str = ""            # e.g. "POST"
    http_status: str = ""            # e.g. "400"
    payload: str = ""                # request body / params as given
    expected: str = ""               # expected value/behaviour (if stated)
    actual: str = ""                 # actual value/behaviour (if stated)
    stack_frames: list[str] = field(default_factory=list)
    # How the signal was assembled — "deterministic" (regex only),
    # "llm" (LLM-assisted), or "deterministic+llm".
    source: str = ""

    def is_actionable(self) -> bool:
        """True when there's at least one concrete anchor to trace from.

        A bare "it's broken" with no error text, endpoint, status, or
        stack has nothing to localize against → not actionable, so the
        loop is skipped and no root_cause is emitted (today's behaviour).
        """
        return bool(
            self.error_message
            or self.endpoint
            or self.http_status
            or self.stack_frames
            or (self.expected and self.actual)
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "error_message": self.error_message,
            "endpoint": self.endpoint,
            "http_method": self.http_method,
            "http_status": self.http_status,
            "payload": self.payload,
            "expected": self.expected,
            "actual": self.actual,
            "stack_frames": list(self.stack_frames),
            "source": self.source,
        }

    def anchor_summary(self) -> str:
        """A compact one-liner naming the anchors, for the loop prompt."""
        parts: list[str] = []
        if self.http_method or self.endpoint:
            parts.append(
                f"{(self.http_method or '').upper()} {self.endpoint}".strip()
            )
        if self.error_message:
            parts.append(f'error="{self.error_message}"')
        if self.http_status:
            parts.append(f"status={self.http_status}")
        if self.expected and self.actual:
            parts.append(f"expected={self.expected!r} actual={self.actual!r}")
        if self.stack_frames:
            parts.append(f"{len(self.stack_frames)} stack frame(s)")
        return " | ".join(parts)


@dataclass(slots=True)
class RootCause:
    """A localized defect. Emitted ONLY when the loop identifies the
    divergence point with sufficient confidence.

    `divergence` is the human-legible heart of it — one line naming what
    is wrong (e.g. "reads coupon.reason but the type is stored in
    coupon.category — write-field vs read-field mismatch").
    """
    file: str = ""
    line: int = 0
    symbol: str = ""
    divergence: str = ""
    minimal_fix_target: str = ""
    confidence: float = 0.0
    project_id: str = ""
    # Extension point for a future "actually run it" layer. v1 is always
    # "static" (localized from the provided signal, no execution). A later
    # reproduce()-backed layer sets this to "reproduced" when a live probe
    # confirmed the divergence.
    source: str = "static"
    evidence: list[str] = field(default_factory=list)
    # Who reaches this location (entry_trace.py): routes, client call sites, kind of user, fields sent.
    # Empty when not traced (flag off / no checkout) → downstream unchanged.
    entry_trace: dict = field(default_factory=dict)

    def is_confident(self, floor: float) -> bool:
        """A root_cause is only threaded to spec_gen when it names a real
        location AND clears the confidence floor. A location-less or
        low-confidence hypothesis is discarded → no bias downstream."""
        return bool(self.file) and float(self.confidence or 0.0) >= floor

    def to_dict(self) -> dict[str, Any]:
        return {
            "file": self.file,
            "line": int(self.line or 0),
            "symbol": self.symbol,
            "divergence": self.divergence,
            "minimal_fix_target": self.minimal_fix_target,
            "confidence": round(float(self.confidence or 0.0), 2),
            "project_id": self.project_id,
            "source": self.source,
            "evidence": list(self.evidence),
            **({"entry_trace": self.entry_trace} if self.entry_trace else {}),
        }

    @classmethod
    def from_dict(cls, d: Optional[dict]) -> Optional["RootCause"]:
        """Parse the LLM's proposed root_cause JSON into a RootCause.
        Returns None for junk (missing file, unparseable). Never raises."""
        if not isinstance(d, dict) or not d:
            return None
        try:
            file = str(d.get("file") or "").strip()
            if not file:
                return None
            line = _coerce_int(d.get("line"), 0)
            conf = max(0.0, min(1.0, _coerce_float(d.get("confidence"), 0.0)))
            ev = d.get("evidence") or []
            evidence = [str(e)[:240] for e in ev][:8] if isinstance(ev, list) else []
            return cls(
                file=file[:400],
                line=line,
                symbol=str(d.get("symbol") or "").strip()[:200],
                divergence=str(d.get("divergence") or "").strip()[:600],
                minimal_fix_target=str(
                    d.get("minimal_fix_target") or ""
                ).strip()[:600],
                confidence=conf,
                project_id=str(d.get("project_id") or "").strip()[:120],
                source="static",
                evidence=evidence,
                entry_trace=d.get("entry_trace") if isinstance(d.get("entry_trace"), dict) else {},
            )
        except Exception as e:  # noqa: BLE001
            _log.warning(
                "diagnosis.root_cause.parse_failed",
                error=f"{type(e).__name__}: {str(e)[:120]}",
            )
            return None
