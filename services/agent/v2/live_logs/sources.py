"""v2/live_logs/sources.py — the provider-agnostic core: types, the LogSource
protocol, and the PURE signal-extraction engine.

The engine is the value: it turns raw log lines from ANY provider into the
handful of signals a diagnosis needs — the dominant errors around a failure,
and whether a symptom is INTERMITTENT (the same endpoint sometimes errors,
sometimes succeeds → a state/race/load-balancing tell, exactly the SCORM class).
Pure, provider-independent, unit-tested without AWS/DB/network.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Optional, Protocol

# ── Types ────────────────────────────────────────────────────────────────
_ERROR_LEVELS = {"error", "err", "fatal", "critical", "crit", "warn", "warning"}


@dataclass(frozen=True)
class LogLine:
    """One normalized log line from any provider."""
    message: str = ""
    level: str = ""              # error|warn|info|… (lowercased); "" if unknown
    timestamp_ms: int = 0        # epoch millis; 0 if unknown
    source: str = ""             # log group / service / project that emitted it

    @property
    def is_error(self) -> bool:
        lvl = (self.level or "").lower()
        if lvl in _ERROR_LEVELS:
            return True
        # Level-less providers: fall back to the message shape.
        return bool(_ERRORish.search(self.message or ""))


@dataclass(frozen=True)
class LogQuery:
    """A read-only, bounded query. `filter_text` is a provider-agnostic
    substring/keyword filter; adapters translate it to their query dialect."""
    filter_text: str = ""
    since_ms: int = 0
    until_ms: int = 0
    limit: int = 200
    level_floor: str = ""        # "" = all; "warn"/"error" to restrict

    def bounded_limit(self) -> int:
        n = self.limit if isinstance(self.limit, int) else 200
        return max(1, min(1000, n))


@dataclass(frozen=True)
class LogSignal:
    """One extracted signal — a class of log line that matters, with evidence."""
    pattern: str                 # the normalized message (ids/numbers masked)
    count: int
    level: str
    first_ms: int
    last_ms: int
    sample: str                  # one raw exemplar line
    intermittent: bool = False   # same class co-occurs with success / is sporadic

    def as_dict(self) -> dict:
        return {"pattern": self.pattern, "count": self.count, "level": self.level,
                "first_ms": self.first_ms, "last_ms": self.last_ms,
                "sample": self.sample[:400], "intermittent": self.intermittent}


class LogSource(Protocol):
    """A connected, read-only log provider. Adapters (CloudWatch, GCP, …)
    implement this. Both methods NEVER raise — they return empty/failed results."""

    def test(self) -> dict:  # {"ok": bool, "sample": [str], "error": str}
        ...

    def query(self, q: LogQuery) -> list["LogLine"]:
        ...


# ── Signal-extraction engine (PURE) ──────────────────────────────────────
_ERRORish = re.compile(
    r"\b(error|exception|traceback|fail(ed|ure)?|not found|unauthor|forbidden|"
    r"tim(e ?out|ed out)|refused|panic|fatal|null ?reference|undefined|"
    r"5\d\d\b|invalid|denied|cannot|could ?not)\b", re.I)

# Mask the volatile bits so "Session not found for RuntimeId=258" and "…=917"
# collapse into ONE class we can count.
_NUM = re.compile(r"\b\d[\d.,:_-]*\b")
_HEXID = re.compile(r"\b[0-9a-f]{8,}\b", re.I)
_UUID = re.compile(
    r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b", re.I)
_QUOTED = re.compile(r"([\"'])(?:\\.|[^\\])*?\1")
_WS = re.compile(r"\s+")


def normalize_message(msg: str) -> str:
    """Collapse a log line to its stable CLASS — mask ids, numbers, uuids, quoted
    literals — so repeated instances of the same failure count together. Pure."""
    s = msg or ""
    s = _UUID.sub("<id>", s)
    s = _HEXID.sub("<id>", s)
    s = _QUOTED.sub("<v>", s)
    s = _NUM.sub("<n>", s)
    s = _WS.sub(" ", s).strip()
    return s[:200]


def extract_signals(
    lines: list[LogLine], *, top: int = 5,
    endpoint: str = "",
) -> list[LogSignal]:
    """Rank the error/warn classes in `lines` by frequency, newest-first on ties,
    and mark a class INTERMITTENT when a similar class ALSO appears as non-error
    (the symptom sometimes succeeds → state/race/load-balancing). Pure; never
    raises. `endpoint`, if given, boosts classes mentioning it.

    Returns at most `top` signals — the compact evidence a diagnosis cites."""
    if not lines:
        return []
    ep = (endpoint or "").strip().lower()
    err_groups: dict[str, dict] = {}
    ok_patterns: set[str] = set()

    for ln in lines:
        if not isinstance(ln, LogLine) or not (ln.message or "").strip():
            continue
        pat = normalize_message(ln.message)
        if not ln.is_error:
            ok_patterns.add(pat)
            continue
        g = err_groups.get(pat)
        if g is None:
            g = {"count": 0, "level": (ln.level or "error").lower(),
                  "first": ln.timestamp_ms or 0, "last": ln.timestamp_ms or 0,
                  "sample": ln.message}
            err_groups[pat] = g
        g["count"] += 1
        if ln.timestamp_ms:
            g["first"] = min(g["first"] or ln.timestamp_ms, ln.timestamp_ms)
            g["last"] = max(g["last"], ln.timestamp_ms)

    signals: list[LogSignal] = []
    for pat, g in err_groups.items():
        # Intermittent if a NON-error line shares the same class, or an obvious
        # success twin exists (same class minus the error verb seen succeeding).
        intermittent = pat in ok_patterns or _has_success_twin(pat, ok_patterns)
        boost = 1 if (ep and ep in pat.lower()) else 0
        signals.append((boost, LogSignal(
            pattern=pat, count=g["count"], level=g["level"],
            first_ms=g["first"], last_ms=g["last"], sample=g["sample"],
            intermittent=intermittent)))

    signals.sort(key=lambda bs: (bs[0], bs[1].count, bs[1].last_ms), reverse=True)
    return [s for _boost, s in signals[:max(1, top)]]


def _has_success_twin(pattern: str, ok_patterns: set) -> bool:
    """A weak heuristic: the same endpoint/noun appears in a non-error line →
    the operation is not uniformly broken → intermittent. Pure."""
    toks = {t for t in re.split(r"[^a-z0-9/]+", pattern.lower()) if len(t) > 3}
    if not toks:
        return False
    for ok in ok_patterns:
        ok_toks = {t for t in re.split(r"[^a-z0-9/]+", ok.lower()) if len(t) > 3}
        # substantial noun overlap ⇒ same operation seen succeeding
        if len(toks & ok_toks) >= max(2, len(toks) // 3):
            return True
    return False


__all__ = [
    "LogLine", "LogQuery", "LogSignal", "LogSource",
    "extract_signals", "normalize_message",
]
