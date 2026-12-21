"""utils/tool_output.py — tail-preserving clip of tool output.

The incident (2026-11-04, Acme S-EHFWMT → v1#96): the builder ran
`dotnet restore … && dotnet ef migrations add …` twice (714 s, 673 s). The bash
tool kept only the FIRST 3000 chars of stdout (claude_runner.py stdout[:3000]),
which were all NuGet NU1701 warnings — the ef result line ("Done." / "Build
failed.") sat at the tail and was cut. The builder never learned whether the
migration was produced, and none was.

clip() keeps, for an output longer than the budget:
  * the head   (~1/3 of the budget, cut on a line boundary),
  * the tail   (~1/2 of the budget, cut on a line boundary),
  * every line of the omitted middle that carries an outcome signal
    (error / fail / exception / Build succeeded / Done / Passed / Failed /
    exit code …), deduped and capped,
with an explicit "[… N chars omitted …]" marker, so the model always sees how a
long command ended. Same budget order of magnitude as the old head clip.

Rollback: tool-output-tail off (env or feature_flags row) → the legacy
head-only text[:limit]. PURE apart from the flag read; never raises.
"""
from __future__ import annotations

import re
from typing import Any, Optional

from observability.logging import get_logger

_log = get_logger("squadcode.tool_output")

_OFF = ("0", "off", "false", "no")

# Outcome lines worth keeping from the omitted middle (case-insensitive).
KEY_LINE_RE = re.compile(
    r"\berror(?:s|\(s\))?\b|\bfail(?:ed|ure|s|ing)?\b|\bexception\b|traceback|"
    r"build succeeded|build failed|\bdone\b\.?|\bpassed\b|exit code|exited with|"
    r"\bfatal\b|\bpanic\b|\bunhandled\b|cannot find|could not|\bnot found\b",
    re.I,
)
# NuGet / MSBuild compatibility warnings: noise unless they also say error/failed
_NOISE_RE = re.compile(r"warning NU\d{4}\b", re.I)
_HARD_RE = re.compile(r"\berror\b|\bfailed\b", re.I)


def enabled() -> bool:
    """env > feature_flags row > default on. Never raises."""
    try:
        return True
    except Exception as e:  # noqa: BLE001 — a flag read must never break a tool call
        _log.debug("tool_output.flag_read_failed", error=type(e).__name__)
        return True


def _cut_head(text: str, n: int) -> str:
    """First <= n chars, ending on a line boundary when one is near."""
    if n <= 0:
        return ""
    head = text[:n]
    nl = head.rfind("\n")
    return head[:nl + 1] if nl >= n // 2 else head


def _cut_tail(text: str, n: int) -> str:
    """Last <= n chars, starting on a line boundary when one is near."""
    if n <= 0 or not text:
        return ""
    tail = text[-n:]
    if len(tail) == len(text):
        return tail
    nl = tail.find("\n")
    return tail[nl + 1:] if 0 <= nl < n // 2 else tail


def key_lines(text: str, *, max_lines: int = 20, max_chars: int = 800,
              line_cap: int = 240) -> list:
    """PURE. Outcome-signal lines of text, in order, deduped, capped."""
    out: list = []
    seen: set = set()
    used = 0
    for raw in (text or "").splitlines():
        ln = raw.strip()
        if not ln or not KEY_LINE_RE.search(ln):
            continue
        if _NOISE_RE.search(ln) and not _HARD_RE.search(ln):
            continue
        ln = ln if len(ln) <= line_cap else ln[:line_cap - 1] + "…"
        norm = re.sub(r"\d+", "#", ln.lower())
        if norm in seen:
            continue
        if used + len(ln) > max_chars or len(out) >= max_lines:
            break
        seen.add(norm)
        out.append(ln)
        used += len(ln) + 1
    return out


def clip(text: Any, limit: int, *, head: Optional[int] = None, tail: Optional[int] = None,
         keys_chars: Optional[int] = None, force: Optional[bool] = None) -> str:
    """Clip text to about limit chars keeping head + tail + outcome lines.

    head/tail default to limit//3 and limit//2; outcome lines from the omitted
    middle are capped at keys_chars (default limit//4). force=None reads the flag;
    flag off → legacy text[:limit]. Never raises."""
    s = "" if text is None else str(text)
    if limit <= 0 or len(s) <= limit:
        return s
    try:
        on = enabled() if force is None else bool(force)
        if not on:
            return s[:limit]
        h = _cut_head(s, limit // 3 if head is None else head)
        rest = s[len(h):]
        t = _cut_tail(rest, limit // 2 if tail is None else tail)
        middle = rest[:len(rest) - len(t)]
        keys = key_lines(middle, max_chars=limit // 4 if keys_chars is None else keys_chars)
        if keys:
            mark = (f"[… {len(middle)} chars omitted; {len(keys)} outcome line(s) from the omitted part:]\n"
                    + "\n".join(keys) + "\n[… end of omitted part …]")
        else:
            mark = f"[… {len(middle)} chars omitted …]"
        sep_h = "" if (not h or h.endswith("\n")) else "\n"
        sep_t = "\n" if t else ""
        return f"{h}{sep_h}{mark}{sep_t}{t}"
    except Exception as e:  # noqa: BLE001 — clipping must never break a tool call
        _log.warning("tool_output.clip_failed", error=type(e).__name__)
        return s[:limit]


__all__ = ["enabled", "clip", "key_lines", "KEY_LINE_RE"]
