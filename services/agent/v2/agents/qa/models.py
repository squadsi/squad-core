"""Q&A data models for the /ask command.

A CLONE-AND-EXTEND of the deep-analysis report (which itself wraps the
discovery core). The discovery stage AND the deep-analysis engine are
untouched — /ask reuses discovery's tolerant parser + runtime validator
(both operate on a DiscoveryReport) and wraps that validated core with:
  • the deep-analysis `technical` block (so the same investigation depth
    is available if the answer is later turned into a spec/plan), and
  • a small `qa` block: the guardrail verdict (`answerable`) + the
    natural-language `answer` + a `refusal_reason` when not answerable.

Why wrap, not subclass DiscoveryReport: the reused parser hardcodes
`return DiscoveryReport(...)` and the validator is typed to it. Wrapping
keeps both reused at ZERO edits.

`to_dict()` flattens the discovery core to the TOP LEVEL (so /build's
rehydration — which reads top-level raw_text / component_inventory — works
unchanged) and adds `technical` + `qa`. The store persists this into the
existing `analyses` table with no migration; the ASK-XXXX ref makes /build
replay it as grounding just like an AN-XXXX analysis.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from v2.agents.deep_analysis.models import TechnicalDetail, technical_from_json
from v2.agents.discovery.models import DiscoveryReport


@dataclass(slots=True)
class QAAnswer:
    """The guardrail verdict + the human-facing answer.

    answerable=False is the 'No Comment' path: the question is off-
    workspace, asks to reveal secrets/credentials, or is high-risk. In
    that case `answer` is empty and `refusal_reason` records WHY (for ops,
    never shown verbatim to the user — the user sees a fixed 'No Comment').
    """
    answerable: bool = True
    answer: str = ""              # natural-language prose, in the asker's language
    refusal_reason: str = ""      # ops-only; why it was refused (off_topic/secret/high_risk)


@dataclass(slots=True)
class QAReport:
    """Validated discovery core + technical block + the Q&A answer."""
    core: DiscoveryReport
    technical: TechnicalDetail = field(default_factory=TechnicalDetail)
    qa: QAAnswer = field(default_factory=QAAnswer)

    # ── passthroughs so callers/stores treat it like a DiscoveryReport ──
    @property
    def ok(self) -> bool:
        return self.core.ok

    @property
    def summary(self) -> str:
        return self.core.summary

    @property
    def raw_text(self) -> str:
        return self.core.raw_text

    @property
    def error(self) -> str:
        return self.core.error

    @property
    def confidence(self) -> float:
        return self.core.confidence

    @property
    def affected_project_ids(self) -> set[str]:
        return self.core.affected_project_ids

    def to_dict(self) -> dict[str, Any]:
        """Storage shape: discovery-core fields at the TOP LEVEL (so /build
        rehydration keeps working) PLUS `technical` and `qa` blocks. The
        store prefers this over dataclasses.asdict."""
        import dataclasses as _dc
        out = _dc.asdict(self.core)
        out["technical"] = _dc.asdict(self.technical)
        out["qa"] = _dc.asdict(self.qa)
        return out


def qa_from_json(obj: Any) -> QAAnswer:
    """Lift the `qa` object out of the model's emitted JSON. Tolerant:
    missing/garbage → a safe default. CRITICAL: when the shape is missing
    or unparseable we default to answerable=False ('No Comment') — failing
    CLOSED is the safe direction for a guardrail (never accidentally answer
    a question the model meant to refuse)."""
    if not isinstance(obj, dict):
        return QAAnswer(answerable=False, refusal_reason="missing_qa_block")
    # answerable must be an explicit boolean True to answer; anything else
    # → refuse. Don't coerce truthy strings.
    answerable = obj.get("answerable")
    is_ans = answerable is True or (isinstance(answerable, str) and answerable.strip().lower() == "true")
    answer = str(obj.get("answer") or "").strip()
    reason = str(obj.get("refusal_reason") or obj.get("reason") or "").strip()
    if is_ans and not answer:
        # claims answerable but gave no answer → treat as a failed answer,
        # not a refusal, so the renderer shows a soft "couldn't answer".
        return QAAnswer(answerable=True, answer="", refusal_reason="empty_answer")
    return QAAnswer(answerable=is_ans, answer=answer, refusal_reason=reason)


# Re-export for the agent's convenience.
__all__ = ["QAReport", "QAAnswer", "qa_from_json", "technical_from_json"]
