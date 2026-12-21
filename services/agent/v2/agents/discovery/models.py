"""Discovery data models.

God-mode principle:
    The LLM may propose.
    Python must verify.

These dataclasses are intentionally boring. Boring models survive
production. The interesting work happens in tool_gateway.py and
report_validator.py — those enforce the rules at runtime instead of
hoping the prompt convinced the model to behave.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal

Intent = Literal["confirm", "refine", "redirect", "abort", "question", "answer", "ambiguous"]


@dataclass(slots=True, frozen=True)
class WorkspaceProject:
    id: str
    name: str = ""
    repos: dict[str, Any] = field(default_factory=dict)
    domains: list[str] = field(default_factory=list)
    # Phase 5 (atlas wiring): the discovery agent needs both ids to
    # build tenant-scoped atlas tools. Carried alongside the existing
    # repo/domain payload so callers don't need a second DB lookup.
    tenant_id: str = ""
    workspace_id: str = ""

    @classmethod
    def from_raw(cls, raw: dict[str, Any]) -> "WorkspaceProject":
        pid = str(raw.get("id") or "").strip()
        return cls(
            id=pid,
            name=str(raw.get("name") or pid).strip(),
            repos=dict(raw.get("repos") or {}),
            domains=[str(x).strip() for x in (raw.get("domain_urls") or []) if str(x).strip()],
            tenant_id=str(raw.get("tenant_id") or "").strip(),
            workspace_id=str(raw.get("workspace_id") or "").strip(),
        )


@dataclass(slots=True)
class ProjectInvolvement:
    project_id: str
    affects: bool = False
    why: str = ""
    summary: str = ""


@dataclass(slots=True)
class DiscoveryFinding:
    text: str
    file: str = ""
    lines: str = ""


@dataclass(slots=True)
class DiscoveryStep:
    title: str
    why: str = ""
    files_hint: list[str] = field(default_factory=list)
    acceptance_check: str = ""


@dataclass(slots=True)
class DiscoveryQuestion:
    text: str
    why_needed: str = ""


@dataclass(slots=True)
class DiscoveryRisk:
    text: str
    severity: Literal["low", "medium", "high"] = "medium"


@dataclass(slots=True)
class DiscoveryUnknown:
    text: str


# Current state of one piece of the requested feature. The spec
# generator diffs the desired feature against these verdicts:
#   missing  → a CREATE todo
#   partial  → a COMPLETE todo (what's there + what's missing)
#   broken   → a FIX todo (what it does vs what it should)
#   complete → no todo (already done — record it so nothing rebuilds it)
ComponentStatus = Literal["missing", "partial", "broken", "complete"]


@dataclass(slots=True)
class ComponentInventoryItem:
    component: str
    status: ComponentStatus = "missing"
    evidence: list[str] = field(default_factory=list)  # files proving the verdict
    notes: str = ""
    # The project this component lives in. Populated by the model, else derived
    # from the first evidence path (`<project_id>/<repo>/<path>`). Lets the
    # coverage validator tell IN-SCOPE gaps from gaps in projects the request
    # never touched — a `missing` component in an out-of-scope project must NOT
    # be turned into a "should I build this too?" question (spec_0e908e6f: the
    # panel-tickets request was asked about New-Panel + Student-Portal UIs it
    # never requested).
    project_id: str = ""


@dataclass(slots=True)
class DiscoveryReport:
    summary: str = ""
    per_project_analysis: list[ProjectInvolvement] = field(default_factory=list)
    # Per-piece current-state verdicts — the input to gap-diff spec
    # generation. Without this the generator cannot tell CREATE from
    # FIX and treats everything as a from-scratch build.
    component_inventory: list[ComponentInventoryItem] = field(default_factory=list)
    findings: list[DiscoveryFinding] = field(default_factory=list)
    plan: list[DiscoveryStep] = field(default_factory=list)
    questions: list[DiscoveryQuestion] = field(default_factory=list)
    risks: list[DiscoveryRisk] = field(default_factory=list)
    unknowns: list[DiscoveryUnknown] = field(default_factory=list)
    confidence: float = 0.0
    raw_text: str = ""
    error: str = ""
    # True when the report is empty because every model in the chain failed
    # for PROVIDER reasons (billing / quota / auth / rate / outage) — not a
    # localisation miss. The orchestrator must then send the honest
    # "temporary problem on our side" message, never a clarification
    # question (2026-10-20 DeepSeek Insufficient-Balance incident).
    provider_failure: bool = False
    # routefix: the model's own LAST
    # confidence-check number (0-100, None = it never ran one), the threshold it
    # was measured against, and the evidence-based (empirical) score — kept side
    # by side so routing can see the doubt the empirical score used to launder.
    self_check_confidence: int | None = None
    self_check_threshold: int | None = None
    empirical_confidence: float | None = None

    @property
    def ok(self) -> bool:
        return not self.error and bool(self.summary)

    @property
    def affected_project_ids(self) -> set[str]:
        return {p.project_id for p in self.per_project_analysis if p.affects}


@dataclass(slots=True)
class DiscoverySessionState:
    """Mutable per-run state. The agent and the gateway both read +
    write it; the validator reads it to verify the report's claims
    against what actually happened."""
    workspace_projects: list[WorkspaceProject]
    language: str = "en"
    tool_budget: int = 30
    tool_calls_made: int = 0
    # The LLM's final affects=true set, stashed once the report is
    # parsed. Informational only — used by the confidence calc as a
    # soft signal ("a project the report calls affected should have
    # at least one read"). It is NOT a tool gate.
    affected_project_ids: set[str] = field(default_factory=set)
    read_files: set[str] = field(default_factory=set)
    previewed_files: set[str] = field(default_factory=set)
    searched_projects: set[str] = field(default_factory=set)
    searched_terms: list[str] = field(default_factory=list)
    tool_errors: list[str] = field(default_factory=list)
    # File paths that the model learned about via atlas tools (not
    # necessarily read on disk). Atlas is a structured index — when it
    # returns a node citing a file, that file's existence + the cited
    # symbol's location is authoritative grounding even without a
    # subsequent read_file call. The validator accepts these alongside
    # read_files / previewed_files when checking findings.
    atlas_file_paths: set[str] = field(default_factory=set)
    # Repo-relative file paths that appeared in a search_codebase / find_files
    # / list_directory RESULT. The model genuinely SAW these paths exist (and a
    # matching snippet), so a finding citing one is grounded — not a
    # hallucination. The validator accepts a finding whose path tail matches one
    # of these, fixing the "finding cites unread file" hard-fail that rejected
    # whole reports over a grep-surfaced (but not full-read) file (2026-06-21).
    searched_file_paths: set[str] = field(default_factory=set)
    # routefix: the model's last confidence-check reply (0-100) and the threshold
    # in force — set by the agent's confidence handler, read by the validator.
    self_check_confidence: int | None = None
    self_check_threshold: int | None = None

    @property
    def project_ids(self) -> set[str]:
        return {p.id for p in self.workspace_projects if p.id}

    @property
    def remaining_tool_calls(self) -> int:
        return max(0, self.tool_budget - self.tool_calls_made)


@dataclass(frozen=True, slots=True)
class DialogueDecision:
    intent: Intent
    feedback_text: str = ""
    answers: tuple[str, ...] = ()
    confidence: float = 0.0
    safe_to_proceed: bool = False
