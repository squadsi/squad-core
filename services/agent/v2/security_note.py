"""v2/security_note.py — a separate "⚠️ Security note" line for TECHNICAL
readers when the (shadow) security critic is confident about a concrete defect
in the shipped diff.

Incident 2026-10-21 (Example, spec_2a27145c, v1API PR #381): critic_security
(shadow) found an input_validation defect — MAS.Services/Services/CourseService.cs
saveGeneratedContent runs `JObject.FromObject(item)` on each element of the
user-supplied `List<object> InfoItems` with no validation (a string / number /
null element throws → 500). It only reached the logs: shadow mode never messages
the customer, and `input_validation` is not a customer-surface lens even on "on".

This keeps the critic NON-BLOCKING (no state change, no merge hold — still
shadow for blocking) and only adds an advisory note when ALL hold:
  * the reader is technical (v2.audience) and ≥1 PR shipped;
  * the lens is a real security class (not N+1 / duplication quality lenses);
  * the finding is HIGH-CONFIDENCE: it names a concrete file AND a code
    identifier / construct, and is not hedged ("may", "might", "can't see"…).
Findings already sent by the "on"-mode advisory are not repeated. Never raises.
"""
from __future__ import annotations

import asyncio
import re
from typing import Callable, Optional

from observability.logging import get_logger

_log = get_logger("squadcode.security_note")

NOTE_LENSES = frozenset({"authorization", "data_exposure", "injection", "error_handling",
                         "input_validation"})
_LENS_LABEL = {"authorization": "Authorization", "data_exposure": "Data exposure",
               "injection": "Injection", "error_handling": "Error handling",
               "input_validation": "Input validation"}
_FILE_RE = re.compile(r"[\w./-]+\.(?:py|ts|tsx|js|jsx|cs|java|kt|go|rb|php|sql|vue|swift)\b")
_IDENT_RE = re.compile(r"`[^`\n]{2,}`|\b[a-z]+[A-Z]\w*\b|\b[A-Z]\w+\.[A-Z]\w+|\w+\(")
_HEDGE_RE = re.compile(
    r"\b(?:may|might|could potentially|possibly|perhaps|unclear|not sure|can(?:no|')t see|"
    r"not visible|not shown in the diff|if (?:the|this) [\w ]{0,30}(?:is|are) not)\b", re.I)


def enabled() -> bool:
    return True


def high_confidence(lens: str, reason: str) -> bool:
    """Concrete (file + identifier), unhedged, security-class finding. Pure."""
    r = (reason or "").strip()
    if lens not in NOTE_LENSES or len(r) < 40:
        return False
    return bool(_FILE_RE.search(r) and _IDENT_RE.search(r) and not _HEDGE_RE.search(r))


def select(panel: Optional[dict], *, skip_customer_lenses: bool = False) -> list[dict]:
    """High-confidence refuted lens verdicts worth a technical note. Pure."""
    if not isinstance(panel, dict) or panel.get("verdict") != "refuted":
        return []
    from v2.critic_security import _CUSTOMER_SURFACE_LENSES  # noqa: PLC0415
    out = []
    for lv in panel.get("lens_verdicts") or []:
        if not isinstance(lv, dict) or lv.get("verdict") != "refuted":
            continue
        lens = str(lv.get("lens") or "")
        if skip_customer_lenses and lens in _CUSTOMER_SURFACE_LENSES:
            continue
        if high_confidence(lens, str(lv.get("reason") or "")):
            out.append({"lens": lens, "reason": str(lv.get("reason") or "").strip()})
    return out


def render(findings: list[dict]) -> str:
    """One "⚠️ Security note" line per finding + the advisory framing."""
    if not findings:
        return ""
    lines = [f"⚠️ *Security note — {_LENS_LABEL.get(f['lens'], f['lens'])}:* {f['reason'].rstrip('.')}."
             for f in findings[:3]]
    lines.append("_Advisory from Squad's automated security review — nothing was blocked or changed; "
                 "please check it before merging._")
    return "\n".join(lines)


async def maybe_send(panel: Optional[dict], *, session: dict, wa_send: Callable, n_pr: int,
                     advisory_sent: bool = False) -> bool:
    """Send the note when enabled + technical reader + ≥1 PR + a high-confidence
    finding. Returns True when sent. Never raises."""
    try:
        if n_pr < 1 or not isinstance(session, dict):
            return False
        findings = select(panel, skip_customer_lenses=advisory_sent)
        if not findings:
            return False
        from v2 import audience as _aud  # noqa: PLC0415
        phone = str(session.get("phone") or "")
        level = await asyncio.to_thread(_aud.level_for, phone, session.get("tenant_id") or None)
        if level != _aud.TECHNICAL:
            _log.info("security_note.skip_non_technical", n=len(findings))
            return False
        channel = session.get("channel") or "web"
        chat_id = session.get("chat_id") or phone
        await wa_send(phone, render(findings), channel, chat_id)
        _log.info("security_note.sent", lenses=[f["lens"] for f in findings], channel=channel)
        return True
    except Exception as e:  # noqa: BLE001
        _log.warning("security_note.failed", error=str(e)[:160])
        return False


__all__ = ["NOTE_LENSES", "enabled", "high_confidence", "maybe_send", "render", "select"]
