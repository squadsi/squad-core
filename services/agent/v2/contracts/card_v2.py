"""v2/contracts/card_v2.py — the contract-problem block of the final result card,
readable in ONE post, proven problems first, the right side blamed, one valid link
.

Incident (Acme funnel builder, 04:22:59 UTC): the card had 2 contract problems.
  * shared.wa_send → message_split cut the card right after item #1, so #2 (the only
    PROVEN one, `wrong_service`) opened the next Slack post with no header;
  * the unproven item came first;
  * the finalize-gate row for #2 had no side, so drift_explain._row_side blamed the
    PRODUCER (acmeAI#40, step 2) — the wrong PR; the fix belongs in the consumer
    (acmeapp#100, step 9: it calls the AI endpoint on the V1 base URL);
  * the PR link was double-wrapped in Slack: [acmeapp#100](<https://…|PR …>).

Here (pure, never raises):
  * keep_together(lines) wraps the block in invisible KEEP sentinels; split() never
    cuts inside one — it cuts BEFORE the header, and a block that alone exceeds the
    channel limit is split by item with the header repeated as "(n/N)" on each part;
  * proven_first(items) — the proven reasons (verdict.explain_proven_reasons) first;
  * check_side(row) — a row with no side takes it from its check: wrong_service /
    request_body_mismatch are the consumer's (a side on the row always wins);
  * hold_ids / pr_ids — the "don't merge <PR>" line and the 🔗 review line name the
    PR of the side that has to change (all PRs of the contract only when no side is
    blamed);
  * card_block(lines) — the card's copy of the block: kept together, each PR link
    as the bare URL, which chat/links renders once per channel (Slack <url|PR repo#n>,
    Telegram <a href>, WhatsApp the clean URL); the PR comment keeps [repo#n](url).

Rollback: contract-card-v2 off (the previous rendering, byte for byte).
"""
from __future__ import annotations

import re
from typing import Callable, Optional

from observability.logging import get_logger

_log = get_logger("squadcode.contracts.card_v2")

_OFF = ("0", "off", "false", "no")
# invisible sentinels (U+2061/U+2062/U+2064 — never bidi / link / pre-localized marks)
KEEP_START = "\u2064\u2062\u2061\u2064"
KEEP_END = "\u2064\u2062\u2062\u2064"
_SENTINEL_CHARS = ("\u2061", "\u2062", "\u2064")
_BLOCK_RE = re.compile(re.escape(KEEP_START) + r"([\s\S]*?)" + re.escape(KEEP_END))
CONSUMER_CHECKS = frozenset({"wrong_service", "request_body_mismatch"})
_MD_LINK = re.compile(r"\[[^\[\]\n]+\]\((https?://[^\s)]+)\)")


def enabled() -> bool:
    return True


def strip(text):
    """Every card sentinel removed (KEEP + card_sentences slots). Idempotent."""
    if not isinstance(text, str) or not any(c in text for c in _SENTINEL_CHARS):
        return text
    return "".join(c for c in text if c not in _SENTINEL_CHARS)


# ── order / side / PRs ────────────────────────────────────────────────────

def proven_first(items: list) -> list:
    """Proven mismatches first, unproven after (stable). Flag off → unchanged."""
    items = list(items or [])
    return ([i for i in items if (i or {}).get("kind") == "mismatch"]
            + [i for i in items if (i or {}).get("kind") != "mismatch"])


def check_side(row: dict) -> Optional[str]:
    """The side a gate row belongs to: its own side, else its check's
    (wrong_service / request_body_mismatch → consumer); None = legacy rule."""
    if not isinstance(row, dict):
        return None
    if row.get("side") in ("producer", "consumer"):
        return row["side"]
    if str(row.get("reason") or "") in CONSUMER_CHECKS:
        return "consumer"
    return None


def hold_ids(prod: dict, conss: list, blamed: list) -> list:
    """Projects whose PR must wait: the blamed side(s) only."""
    out: list = []
    for s in [prod] + list(conss or []):
        pid = (s or {}).get("project_id")
        if pid and (s or {}).get("todo_id") in (blamed or []) and pid not in out:
            out.append(pid)
    return out


def pr_ids(item: dict) -> list:
    """Project ids whose PR the card tells to hold for this item."""
    item = item or {}
    if item.get("hold_project_ids"):
        return list(item["hold_project_ids"])
    return list(item.get("project_ids") or [])


def header_noun(items: list, nn: str, actionable: list) -> str:
    """The card header counts EVERY problem the block lists: "1 contract mismatch,
    plus 1 more to check by hand" (block: 2 problems)."""
    extra = len(items or []) - len(actionable or [])
    if extra <= 0:
        return nn
    return f"{nn}, plus {extra} more to check by hand"


# ── links ─────────────────────────────────────────────────────────────────

def bare_links(line: str) -> str:
    """Chat card: a Markdown link [repo#n](url) → the bare URL, which chat/links renders
    ONCE per channel (Slack <url|PR repo#n>, Telegram <a href>, WhatsApp the URL). An
    RTL-isolated label used to break the [t](u) → <u|t> conversion, and the bare-URL
    pass then wrapped the URL inside the Markdown link (the S-AKXQ8J double link)."""
    return _MD_LINK.sub(lambda m: m.group(1), line) if isinstance(line, str) else line


# ── one post ──────────────────────────────────────────────────────────────

def keep_together(lines: list) -> list:
    """The block's lines wrapped so the splitter never cuts inside it. The sentinels go
    INSIDE a leading pre-localized / sentence-slot marker, so they travel with the span
    (restored verbatim; never shown to a translator)."""
    if not lines:
        return lines
    from v2 import card_sentences as _cs  # noqa: PLC0415
    from v2 import prelocalized as _pl  # noqa: PLC0415
    out = list(lines)
    first, last = out[0], out[-1]
    lead = next((m for m in (_pl.START, _cs.SLOT_START) if first.startswith(m)), "")
    out[0] = lead + KEEP_START + first[len(lead):]
    if len(out) == 1:
        last = out[0]
    trail = next((m for m in (_pl.END, _cs.SLOT_END) if last.endswith(m)), "")
    out[-1] = last[:len(last) - len(trail)] + KEEP_END + trail
    return out


def card_block(lines: list) -> list:
    """The final card's contract block: kept in one post, links bare (one per channel)."""
    if not lines:
        return lines
    return keep_together([bare_links(x) for x in lines])


def _split_block(block: str, max_len: int, split_fn: Callable) -> list:
    """A block longer than one post: by item, the header repeated as "(n/N)"."""
    lines = block.split("\n")
    head, body = lines[0].rstrip(), "\n".join(lines[1:]).strip("\n")
    budget = max(200, max_len - len(head) - 12)
    groups: list = []
    for para in [p for p in re.split(r"\n\s*\n", body) if p.strip()]:
        for piece in ([para] if len(para) <= budget else split_fn(para, budget)):
            if groups and len(groups[-1]) + 2 + len(piece) <= budget:
                groups[-1] += "\n\n" + piece
            else:
                groups.append(piece)
    n = len(groups) or 1
    return [f"{head} ({k}/{n})\n{g}" for k, g in enumerate(groups or [""], 1)]


def split(text: str, max_len: int, split_fn: Callable) -> list:
    """split_fn(text, max_len) that never cuts inside a KEEP block. No block (or
    flag off) → split_fn on the sentinel-free text, unchanged."""
    if not isinstance(text, str) or KEEP_START not in text:
        return [strip(c) for c in split_fn(strip(text), max_len)]
    try:
        chunks: list = []
        cur, locked = "", False   # locked: cur holds a kept block — never re-split it
        for i, part in enumerate(_BLOCK_RE.split(text)):
            part = strip(part)
            if not part:
                continue
            if len(cur) + len(part) <= max_len:
                cur, locked = cur + part, locked or i % 2 == 1
                continue
            if i % 2 == 0:   # free text: split_fn may cut it anywhere it likes
                if locked:
                    chunks.append(cur)
                    cur, locked, part = "", False, part.lstrip("\n")
                joined = cur + part
                pieces = split_fn(joined, max_len) if len(joined) > max_len else [joined]
                chunks += pieces[:-1]
                cur = pieces[-1] if pieces else ""
                continue
            if cur.strip():
                chunks.append(cur)
            blk = part.strip("\n")
            parts = [blk] if len(blk) <= max_len else _split_block(blk, max_len, split_fn)
            chunks += parts[:-1]
            cur, locked = parts[-1] + ("\n" if part.endswith("\n") else ""), True
        if cur.strip():
            chunks.append(cur)
        out = [c.strip("\n").rstrip() for c in chunks if c.strip()]
        _log.info("card_v2.split", posts=len(out), kept_blocks=len(_BLOCK_RE.findall(text)))
        return out
    except Exception as e:  # noqa: BLE001 — never block a send
        _log.warning("card_v2.split_failed", error=str(e)[:160])
        return [strip(c) for c in split_fn(strip(text), max_len)]


__all__ = ["CONSUMER_CHECKS", "KEEP_END", "KEEP_START", "bare_links", "card_block", "check_side",
           "enabled", "header_noun", "hold_ids", "keep_together", "pr_ids", "proven_first", "split", "strip"]
