"""
evidence.py — Evidence model for structured analysis output.
Parses, validates, and enforces evidence-based execution.

The agent outputs an EVIDENCE_JSON block at the end of analysis.
This module parses it and gates execution based on evidence quality.
"""
import json
import re
from dataclasses import dataclass, field
from typing import List, Optional


@dataclass
class EvidenceFact:
    name: str
    value: str
    source_file: str
    line_start: int = 0
    line_end: int = 0
    tool_used: str = ""
    confidence: float = 1.0

    @property
    def quality(self) -> float:
        """Evidence quality based on how it was obtained."""
        quality_map = {
            "read_full_file": 1.0,
            "read_file_preview": 1.0,
            "read_file": 1.0,
            "read_file_chunk": 1.0,
            "search_codebase": 0.8,
            "find_usages": 0.75,
            "search_code": 0.6,
            "list_files": 0.5,
            "guess": 0.2,
            "": 0.5,
        }
        return quality_map.get(self.tool_used, 0.5) * self.confidence


@dataclass
class ProposedEdit:
    file: str
    line: int = 0
    old_value: str = ""
    new_value: str = ""
    reason: str = ""


@dataclass
class EvidenceReport:
    facts: List[EvidenceFact] = field(default_factory=list)
    unknowns: List[str] = field(default_factory=list)
    derived_values: List[str] = field(default_factory=list)
    proposed_edits: List[ProposedEdit] = field(default_factory=list)
    execution_ready: bool = False
    missing_reads: List[str] = field(default_factory=list)
    raw_analysis: str = ""

    @property
    def avg_evidence_quality(self) -> float:
        if not self.facts:
            return 0.0
        return sum(f.quality for f in self.facts) / len(self.facts)

    def validate_for_execution(self):
        """Returns (can_execute, list_of_blocking_reasons)."""
        blocks = []

        if self.derived_values:
            blocks.append(
                f"Derived values detected (inferred, not from file reads): {self.derived_values}"
            )

        if self.unknowns:
            blocks.append(
                f"Missing facts required for execution: {self.unknowns}"
            )

        if not self.facts:
            blocks.append(
                "No evidence collected — agent did not read any source files"
            )

        if self.facts and self.avg_evidence_quality < 0.6:
            blocks.append(
                f"Evidence quality too low: {self.avg_evidence_quality:.2f} (minimum 0.6)"
            )

        if self.missing_reads:
            blocks.append(
                f"Files truncated and not fully read: {self.missing_reads}"
            )

        # Verify proposed edits are backed by evidence
        fact_values = {f.value for f in self.facts}
        for edit in self.proposed_edits:
            if edit.old_value and edit.old_value not in fact_values:
                blocks.append(
                    f"Proposed edit to '{edit.file}': old_value '{edit.old_value}' "
                    f"was never found in any file read"
                )

        return len(blocks) == 0, blocks


def parse_evidence_from_analysis(analysis_text: str) -> Optional[EvidenceReport]:
    """
    Extract <!-- EVIDENCE_JSON ... --> block from analysis text.
    Returns None if no valid block found.
    """
    if not analysis_text:
        return None

    pattern = r'<!--\s*EVIDENCE_JSON\s*(.*?)\s*-->'
    match = re.search(pattern, analysis_text, re.DOTALL)
    if not match:
        return None

    try:
        data = json.loads(match.group(1))
    except json.JSONDecodeError as e:
        print(f"[evidence] JSON parse error: {e}")
        # Try to fix common issues
        raw = match.group(1).strip()
        # Remove trailing commas
        raw = re.sub(r',\s*([}\]])', r'\1', raw)
        try:
            data = json.loads(raw)
        except Exception:
            return None

    facts = [
        EvidenceFact(
            name=f.get("name", ""),
            value=str(f.get("value", "")),
            source_file=f.get("source_file", ""),
            line_start=int(f.get("line_start", 0)),
            line_end=int(f.get("line_end", 0)),
            tool_used=f.get("tool_used", ""),
            confidence=float(f.get("confidence", 1.0)),
        )
        for f in data.get("facts", [])
        if isinstance(f, dict)
    ]

    edits = [
        ProposedEdit(
            file=e.get("file", ""),
            line=int(e.get("line", 0)),
            old_value=str(e.get("old_value", "")),
            new_value=str(e.get("new_value", "")),
            reason=e.get("reason", ""),
        )
        for e in data.get("proposed_edits", [])
        if isinstance(e, dict)
    ]

    return EvidenceReport(
        facts=facts,
        unknowns=data.get("unknowns", []),
        derived_values=data.get("derived_values", []),
        proposed_edits=edits,
        execution_ready=bool(data.get("execution_ready", False)),
        missing_reads=data.get("missing_reads", []),
        raw_analysis=analysis_text,
    )


class ExecutionGate:
    """
    Hard programmatic gate before execution.
    NOT a prompt rule — this is enforced in code.
    """

    @staticmethod
    def check(evidence: Optional[EvidenceReport]):
        """Returns (allowed: bool, blocking_message: str)."""
        if evidence is None:
            # No structured evidence — allow with warning (backwards compat)
            return True, ""

        can_exec, reasons = evidence.validate_for_execution()
        if not can_exec:
            msg = (
                "⚠️ *Execution blocked — evidence incomplete:*\n\n" +
                "\n".join(f"• {r}" for r in reasons) +
                "\n\nPlease resend the task with additional clarification."
            )
            return False, msg

        return True, ""


def strip_evidence_json(text: str) -> str:
    """
    Remove EVIDENCE_JSON block from text for user-facing output.
    Keeps the human-readable analysis, strips the machine-readable JSON.
    """
    if not text:
        return text

    # Remove <!-- EVIDENCE_JSON ... --> block
    pattern = r'\s*<!--\s*EVIDENCE_JSON\s*.*?\s*-->\s*'
    cleaned = re.sub(pattern, '\n\n', text, flags=re.DOTALL)

    # Remove "Should I continue execution?" prompts (anywhere in text)
    cleaned = re.sub(r'\n*\**Should I continue execution\??\**\s*[✅❌/\s]*', '', cleaned, flags=re.IGNORECASE)

    # Remove "Should I continue? ✅ / ❌" variations
    cleaned = re.sub(r'\n*\*+Should I continue\??\*+\s*[✅❌/\s]*', '', cleaned, flags=re.IGNORECASE)

    # Clean up multiple newlines
    cleaned = re.sub(r'\n{3,}', '\n\n', cleaned)

    return cleaned.strip()
