"""initiatives/step_bounds_extend.py — a step that EXTENDS an existing endpoint (2026-11-02,
owner, Acme Funnels card: «Expose the ordered step sequence in the existing funnel
read endpoint» was flagged "its PR adds no endpoint"). Such a step is satisfied when its PR
changes that endpoint's code — handler / DTO / response / query — read from the PR diff
Squad already fetches. Split from step_bounds.py (god-module ratchet). PURE."""
from __future__ import annotations

import re

# 2026-11-02 (owner, card on Acme Funnels): a step that EXTENDS an existing endpoint
# («Expose the ordered step sequence in the existing funnel read endpoint») adds no new
# route — its PR changes the endpoint's handler / DTO / response / query. Demanding a
# new route there was a false positive.
_EP_NOUN = r"(endpoints?|routes?|apis?|controllers?|handlers?|quer(?:y|ies)|responses?|dtos?)"
_EXTEND_RX = re.compile(
    r"\b(existing|current)\s+(?:[\w-]+\s+){0,4}" + _EP_NOUN + r"\b"
    r"|\b(extend|modify|update|change|enrich|amend|adjust)\s+(?:the\s+|its\s+)?(?:[\w-]+\s+){0,4}"
    + _EP_NOUN + r"\b"
    r"|\b(expose|return|include|add)\b[^.\n]{0,80}\b(in|to|from)\s+(the\s+)?(existing|current)\b"
    r"|(endpoint|api|نقطة)\s+(ال)?موجود", re.I)
_NEW_EP_RX = re.compile(r"\bnew\s+(?:[\w-]+\s+){0,2}(endpoint|route)s?\b|"
                        r"^\s*(add|create|implement)\s+an?\s+(?:[\w-]+\s+){0,3}(endpoint|route)\b",
                        re.I)


def _lead(brief: str, n: int = 2) -> str:
    parts = re.split(r"(?<=[.!?؟])\s|\n", (brief or "").strip())
    return " ".join(p for p in parts[:n] if p)


def extends_existing(es: dict) -> bool:
    """PURE. The step changes an EXISTING endpoint (modify / extend / expose-in) rather
    than adding a new route."""
    title = es.get("title") or ""
    if _NEW_EP_RX.search(title):
        return False
    return bool(_EXTEND_RX.search(title) or _EXTEND_RX.search(_lead(es.get("brief") or "")))


_EP_FILE_RX = re.compile(r"(controller|handler|endpoint|routes?\b|router|api|dto|response|request|"
                         r"quer(y|ies)|resolver|serializer|views?\b|feature|mapping|contract|"
                         r"model|schema|presenter|projection)", re.I)
_EP_CODE_RX = re.compile(r"\b(Results\.|TypedResults\.|Ok\(|IActionResult|ActionResult|JsonResult|"
                         r"res\.(json|send)|response_model|Response\b|Dto\b|Query\b|Handler\b|"
                         r"OrderBy|ThenBy|Select\(|Include\()")


def endpoint_changes(changes: list) -> list:
    """PURE. Where a PR changes EXISTING endpoint code — handler / controller / DTO /
    response / query files, or route registrations / result code added or removed
    (non-test source files only): [{file, why}]. Read from the PR diff Squad already
    fetches (constraints.pr_changes) — never from the repo itself."""
    from initiatives import step_bounds as sb  # noqa: PLC0415
    out = []
    for f in changes or []:
        fn = f.get("filename") or ""
        if sb.is_test(fn) or not fn.endswith(sb._SRC_EXT) or sb._UI_FILE_RX.search(fn):
            continue
        lines = [ln[1:] for ln in (f.get("patch") or "").splitlines()
                 if ln[:1] in "+-" and not ln.startswith(("+++", "---"))]
        if not lines and f.get("status") not in ("added", "modified", "renamed"):
            continue
        why = ""
        if any(rx.search(ln) for ln in lines for rx in sb._EP_RXS):
            why = "route"
        elif _EP_FILE_RX.search(fn.rsplit("/", 1)[-1]) or re.search(
                r"(^|/)(controllers?|handlers?|endpoints?|features?|api|routes?|dtos?|queries)/",
                fn, re.I):
            why = "file"
        elif any(_EP_CODE_RX.search(ln) for ln in lines):
            why = "code"
        if why:
            out.append({"file": fn, "why": why})
    return out
