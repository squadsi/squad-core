"""Deep-analysis data models.

A CLONE-AND-EXTEND of discovery's report, NOT a replacement. The
discovery stage (v2/agents/discovery/*) is untouched and still powers
spec generation. This deep analyzer reuses discovery's tolerant parser +
runtime validator unchanged — both produce/operate on a `DiscoveryReport`
— and WRAPS that validated core with a richer `technical` block.

Why wrap instead of subclass DiscoveryReport: `report_parser.
parse_discovery_report` hardcodes `return DiscoveryReport(...)`, and
`report_validator.validate_report` is typed to DiscoveryReport. Wrapping
keeps both reused at ZERO edits while letting us add engineering-grade
fields the prompt also emits.

`dataclasses.asdict()` must serialize cleanly — v2/analysis_store.create_
analysis asdict's whatever report it's handed, so the deep report persists
into the existing `analyses` table with no migration.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from v2.agents.discovery.models import DiscoveryReport


@dataclass(slots=True)
class EditTarget:
    """An exact place a change would land — the engineering payoff."""
    path: str
    symbol: str = ""          # function/class/endpoint, if applicable
    why: str = ""             # what would change here and why
    lines: str = ""           # best-effort line range


@dataclass(slots=True)
class Contract:
    """A producer→consumer boundary (HTTP endpoint, shared DTO, event)."""
    producer: str = ""        # project/component that produces
    consumer: str = ""        # project/component that consumes
    kind: str = ""            # http_api | shared_dto | event | db | other
    detail: str = ""          # endpoint path / schema name / table, etc.


@dataclass(slots=True)
class CallPath:
    """A real execution path traced through the code (entry → … → sink)."""
    summary: str
    steps: list[str] = field(default_factory=list)   # ordered hops
    evidence: list[str] = field(default_factory=list)  # file:line citations


@dataclass(slots=True)
class TechnicalDetail:
    """The engineering-grade layer the deep analyzer adds on top of the
    discovery core. Every field optional/empty by default so a thin or
    failed parse never breaks — the discovery core always carries the
    minimum (summary, findings, etc.)."""
    architecture_notes: list[str] = field(default_factory=list)
    contracts: list[Contract] = field(default_factory=list)
    call_paths: list[CallPath] = field(default_factory=list)
    dead_or_legacy: list[str] = field(default_factory=list)   # live-vs-dead verdicts
    coupling_notes: list[str] = field(default_factory=list)
    security_surface: list[str] = field(default_factory=list)
    performance_notes: list[str] = field(default_factory=list)
    edit_targets: list[EditTarget] = field(default_factory=list)


@dataclass(slots=True)
class DeepAnalysisReport:
    """The validated discovery core + the technical layer.

    Passthroughs (`summary`, `affected_project_ids`, `ok`, `raw_text`,
    `error`) let the command handler + analysis_store treat this exactly
    like a DiscoveryReport — so /analyze's persistence + /build's
    grounding rehydration keep working unchanged."""
    core: DiscoveryReport
    technical: TechnicalDetail = field(default_factory=TechnicalDetail)

    # ── passthroughs so callers/stores treat it like DiscoveryReport ──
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
        """Storage shape: discovery-core fields at the TOP LEVEL (so the
        existing `/build` rehydration — which reads report['raw_text'],
        report['component_inventory'], … from the top level — keeps
        working unchanged) PLUS a `technical` block. `analysis_store`
        prefers this over `dataclasses.asdict` (which would nest the core
        under a `core` key and break /build)."""
        import dataclasses as _dc
        out = _dc.asdict(self.core)            # top-level discovery fields
        out["technical"] = _dc.asdict(self.technical)
        return out


def technical_from_json(obj: Any) -> TechnicalDetail:
    """Lift the `technical` object out of the model's emitted JSON into a
    TechnicalDetail. Tolerant: missing/garbage → empty fields, never
    raises (mirrors discovery's parser philosophy: model may propose,
    Python must not crash)."""
    if not isinstance(obj, dict):
        return TechnicalDetail()

    def _strs(v: Any) -> list[str]:
        if isinstance(v, list):
            return [str(x).strip() for x in v if str(x).strip()]
        return []

    contracts: list[Contract] = []
    for c in (obj.get("contracts") or []):
        if isinstance(c, dict):
            contracts.append(Contract(
                producer=str(c.get("producer") or "").strip(),
                consumer=str(c.get("consumer") or "").strip(),
                kind=str(c.get("kind") or "").strip(),
                detail=str(c.get("detail") or "").strip(),
            ))

    call_paths: list[CallPath] = []
    for p in (obj.get("call_paths") or []):
        if isinstance(p, dict) and str(p.get("summary") or "").strip():
            call_paths.append(CallPath(
                summary=str(p.get("summary")).strip(),
                steps=_strs(p.get("steps")),
                evidence=_strs(p.get("evidence")),
            ))

    edit_targets: list[EditTarget] = []
    for e in (obj.get("edit_targets") or []):
        if isinstance(e, dict) and str(e.get("path") or "").strip():
            edit_targets.append(EditTarget(
                path=str(e.get("path")).strip(),
                symbol=str(e.get("symbol") or "").strip(),
                why=str(e.get("why") or "").strip(),
                lines=str(e.get("lines") or "").strip(),
            ))

    return TechnicalDetail(
        architecture_notes=_strs(obj.get("architecture_notes")),
        contracts=contracts,
        call_paths=call_paths,
        dead_or_legacy=_strs(obj.get("dead_or_legacy")),
        coupling_notes=_strs(obj.get("coupling_notes")),
        security_surface=_strs(obj.get("security_surface")),
        performance_notes=_strs(obj.get("performance_notes")),
        edit_targets=edit_targets,
    )
