"""v2/owner_words.py — the owner's words reach the model WHOLE and FIRST
.

Live case 2026-11-03 19:56 (funnels, S-BJ9008 → S-BVMWX8): the owner wrote
«غلط! الفانل الحقيقي لا يوجد فيه زر "التالي"». The revise path appended that
correction at the END of «original request + CURRENT DRAFT (5 todos)», and
spec_generator._build_user_prompt then cut `message[:2000]` — the correction
started at char 2,034, so Sonnet never saw it, kept every draft todo («keep
every todo the feedback does not mention») and the Next button shipped.
Replay: the SAME model removed the button once the words were visible.

Now:
  * revise_prompt() puts the owner's latest words FIRST, in a dedicated
    «OWNER CORRECTION — highest priority» block, verbatim and complete; the
    original request and the draft follow as context.
  * fit() replaces every message[:N] on the way to spec_gen: protected spans
    (owner words, standing requirements) are NEVER cut; when the whole is over
    budget the unprotected parts (old draft / history / wrappers) are shortened
    instead, and the shortening is logged.
  * keep() replaces the other [:N] slices of owner text that feed spec_gen /
    the planner / thread follow-ups (one helper, one rule).

Flag off → exact legacy behaviour (append-last + [:2000], legacy slices).
Pure; never raises.
"""
from __future__ import annotations

import os
import re
from typing import Optional

from observability.logging import get_logger

_log = get_logger("squadcode.owner_words")

_OFF = {"0", "false", "no", "off"}

OPEN = "<<<OWNER_WORDS"
CLOSE = "OWNER_WORDS>>>"
REQ_OPEN = "<<<STANDING_REQUIREMENTS"
REQ_CLOSE = "STANDING_REQUIREMENTS>>>"
_SPAN_RE = re.compile(
    re.escape(OPEN) + r".*?" + re.escape(CLOSE) + r"|" + re.escape(REQ_OPEN) + r".*?" + re.escape(REQ_CLOSE),
    re.S)

CORRECTION_HEAD = (
    "OWNER CORRECTION — highest priority. These are the owner's LATEST words about this spec, "
    "verbatim and complete. They override the original request, the current draft, history, "
    "memory and every other block in this prompt. Every todo and every acceptance criterion "
    "must obey them. Anything they reject or say does not exist must NOT appear in the new "
    "spec — not as a todo, not as a default, not as a fallback.")
_TAIL_REMINDER = (
    "REMINDER: apply the OWNER CORRECTION at the top of this message. \"Keep every todo the "
    "feedback does not mention\" never keeps something the correction rejects.")


_SEE_TOP = "(OWNER CORRECTION: see the very top of this prompt — it wins.)"
_ORIG_LABEL = "ORIGINAL REQUEST (context"
_ORIG_STOPS = ("\n\nRevise ONLY this todo:", "CURRENT DRAFT SPEC —", _TAIL_REMINDER)


def enabled() -> bool:
    return True


def _orig_label(t: str, start: int = 0) -> tuple:
    """(start, end) of the next «ORIGINAL REQUEST (context …):» label (+ its newline) at or after start; (-1, -1) when
    none. Plain string search — the text is the owner's (no regex on user input)."""
    i = t.find(_ORIG_LABEL, start)
    if i == -1:
        return -1, -1
    j = t.find("):", i + len(_ORIG_LABEL), i + len(_ORIG_LABEL) + 120)
    if j == -1:
        return -1, -1
    end = j + 2
    return i, end + 1 if t[end:end + 1] == "\n" else end


def _drop_head(t: str) -> str:
    """The CORRECTION_HEAD (or a cut-off prefix of it, ≥ 24 chars) removed wherever it starts."""
    start = t.find(CORRECTION_HEAD[:24])
    while start != -1:
        n = 0
        while n < len(CORRECTION_HEAD) and start + n < len(t) and t[start + n] == CORRECTION_HEAD[n]:
            n += 1
        t = t[:start] + t[start + n:]
        start = t.find(CORRECTION_HEAD[:24])
    return t


def strip_internal(text: str) -> str:
    """PURE. User-visible text without Squad's internal prompt directives: the «OWNER CORRECTION — highest
    priority …» head (whole or cut off), the reminder, the OWNER_WORDS / STANDING_REQUIREMENTS markers and the
    «ORIGINAL REQUEST (context …):» label (pytest #14853 run 3: the head leaked into a PR's acceptance list)."""
    src = str(text or "")
    t = _drop_head(src)
    for s in (_TAIL_REMINDER, _SEE_TOP, OPEN, CLOSE, REQ_OPEN, REQ_CLOSE):
        t = t.replace(s, " ")
    a, b = _orig_label(t)
    while a != -1:
        t = t[:a] + " " + t[b:]
        a, b = _orig_label(t, a)
    if t == src:
        return src
    lines = [" ".join(ln.split()) for ln in t.split("\n")]
    out: list = []
    for ln in lines:                 # at most one blank line in a row
        if ln or (out and out[-1]):
            out.append(ln)
    return "\n".join(out).strip(" \t\n,.;:—-")


def request_of(text: str) -> str:
    """PURE. The requester's own request inside a (possibly nested) revise prompt — revise_prompt /
    scoped_revise_prompt put the owner's tweak first and the ORIGINAL REQUEST after it; a plan revised twice nests
    them. Other text is returned unchanged."""
    t = str(text or "")
    for _ in range(10):
        if CORRECTION_HEAD[:24] not in t:
            return t
        _a, end = _orig_label(t)
        if end == -1:
            return strip_internal(t)
        rest = t[end:]
        cut = min([j for j in (rest.find(s) for s in _ORIG_STOPS) if j != -1] or [len(rest)])
        t = rest[:cut].strip()
    return strip_internal(t)


def _int_env(name: str, default: int) -> int:
    try:
        return max(1000, int(os.getenv(name, str(default)) or default))
    except ValueError as e:
        _log.warning("owner_words.bad_env", name=name, error=type(e).__name__)
        return default


def prompt_cap() -> int:
    """Budget of the message: field of the spec_gen user prompt (chars)."""
    return _int_env("SQ_OWNER_WORDS_PROMPT_CAP", 16000)


def hard_cap() -> int:
    """A message made ONLY of owner words is never cut below this (safety for pastes)."""
    return _int_env("SQ_OWNER_WORDS_HARD_CAP", 40000)


def wrap(text: str) -> str:
    return f"{OPEN}\n{(text or '').strip()}\n{CLOSE}"


def correction_block(feedback: str) -> str:
    return f"{CORRECTION_HEAD}\n{wrap(feedback)}"


def revise_prompt(original: str, draft_ctx: str, feedback: str, *, legacy: Optional[str] = None) -> str:
    """The full-revise text for generate_spec. legacy = what the old code built
    (returned unchanged when the flag is off)."""
    return (f"{correction_block(feedback)}\n\n"
            f"ORIGINAL REQUEST (context — the correction above wins where they differ):\n{original}\n\n"
            f"{draft_ctx}\n{_TAIL_REMINDER}")


def scoped_revise_prompt(original: str, todo_desc: str, feedback: str, *, legacy: str) -> str:
    return (f"{correction_block(feedback)}\n\n"
            f"ORIGINAL REQUEST (context):\n{original}\n\n"
            f"Revise ONLY this todo:\n- {todo_desc}\n\n"
            "Keep all other todos in the spec unchanged. Return the full spec; I'll swap in the "
            f"revised todo and keep the rest.\n{_TAIL_REMINDER}")


def _shorten(seg: str, budget: int) -> str:
    if len(seg) <= budget:
        return seg
    if budget < 120:
        return f"\n[… {len(seg)} chars of older context shortened by Squad …]\n"
    head = int(budget * 0.6)
    tail = budget - head - 80
    cut = len(seg) - head - max(0, tail)
    return (seg[:head] + f"\n[… {cut} chars of older context shortened by Squad …]\n"
            + (seg[-tail:] if tail > 0 else ""))


def _gaps(spans: list, n: int) -> list:
    out, pos = [], 0
    for s, e in spans:
        if pos < s:
            out.append((pos, s))
        pos = e
    if pos < n:
        out.append((pos, n))
    return out


def fit(message: str, legacy_limit: int = 2000, *, where: str = "spec_gen") -> str:
    """Replacement for message[:legacy_limit] on the way to the model."""
    message = message or ""
    cap = prompt_cap()
    if len(message) <= cap:
        return message
    spans = [(m.start(), m.end()) for m in _SPAN_RE.finditer(message)]
    if not spans:
        # the whole message is the owner's own text — never cut below the hard cap
        if len(message) <= hard_cap():
            return message
        _log.warning("owner_words.hard_cap", where=where, chars=len(message), cap=hard_cap())
        return _shorten(message, hard_cap())
    protected = sum(e - s for s, e in spans)
    free_len = sum(b - a for a, b in _gaps(spans, len(message))) or 1
    budget = max(0, cap - protected)
    out, pos = [], 0
    for s, e in spans:
        if pos < s:
            seg = message[pos:s]
            out.append(_shorten(seg, int(budget * len(seg) / free_len)))
        out.append(message[s:e])
        pos = e
    if pos < len(message):
        seg = message[pos:]
        out.append(_shorten(seg, int(budget * len(seg) / free_len)))
    res = "".join(out)
    _log.info("owner_words.fit_shortened", where=where, chars=len(message), out=len(res),
              protected=protected)
    return res


def keep(text: Optional[str], legacy_n: int, *, where: str = "") -> str:
    """Replacement for (owner_text or '')[:legacy_n] on the spec_gen / planner /
    follow-up paths: the full text (up to the hard cap) when on."""
    t = text or ""
    if len(t) > hard_cap():
        _log.warning("owner_words.keep_hard_cap", where=where, chars=len(t))
        return _shorten(t, hard_cap())
    return t


def present_at_top(prompt: str, feedback: str, *, within: int = 1500) -> bool:
    """Replay / test helper: the owner's words are in the prompt, whole, and the
    correction block starts within the first within chars of the message: field."""
    if not prompt or not feedback:
        return False
    i = prompt.find("message: ")
    body = prompt[i + 9:] if i >= 0 else prompt
    j = body.find(CORRECTION_HEAD)
    return 0 <= j <= within and feedback.strip() in body


def hoist(prompt: str) -> str:
    """Move the OWNER CORRECTION block to the very top of the final spec_gen user
    prompt (above projects, history and every prepended hint). Flag off / no
    block → unchanged."""
    if not prompt:
        return prompt
    i = prompt.find(CORRECTION_HEAD)
    if i <= 0:
        return prompt
    j = prompt.find(CLOSE, i)
    if j < 0:
        return prompt
    j += len(CLOSE)
    block = prompt[i:j]
    rest = prompt[:i] + "(OWNER CORRECTION: see the very top of this prompt — it wins.)" + prompt[j:]
    return block + "\n\n" + rest
