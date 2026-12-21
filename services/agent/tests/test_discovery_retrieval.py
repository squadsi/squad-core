"""test_discovery_retrieval — the workspace-evidence seed (PR2).

Before discovery's agentic loop, the index is queried across EVERY
connected project for the request's terms; the per-project hit map
is injected into the prompt so discovery starts where the code
actually is — instead of guessing relevance from a project's name.
"""
from __future__ import annotations

from v2.agents.discovery import retrieval
from v2.agents.discovery.models import WorkspaceProject


def test_extract_terms_drops_stopwords_and_catches_compounds():
    terms = retrieval._extract_terms(
        "in the funnel module, Opt-In Basic Advanced Lead Qualification"
    )
    assert "funnel" in terms
    assert "optin" in terms            # folded from the "Opt-In" compound
    assert "qualification" in terms
    assert "lead" in terms
    assert "module" not in terms       # stopword
    assert "basic" not in terms        # stopword
    assert "the" not in terms          # too short


def test_extract_terms_caps_and_dedups():
    terms = retrieval._extract_terms("alpha alpha beta gamma delta " * 6)
    assert len(terms) <= retrieval._MAX_TERMS
    assert len(terms) == len(set(terms))


def _fake_lookup_factory(hits: dict):
    """hits: {term: {project_id: count}}."""
    def _fake(tenant_id, *, workspace_id, name=None, kinds=None,
              project_id=None, limit=50):
        per = hits.get((name or "").lower(), {})
        out: list = []
        for pid, n in per.items():
            out.extend(type("N", (), {"project_id": pid})() for _ in range(n))
        return out[:limit]
    return _fake


def test_workspace_term_evidence_ranks_projects(monkeypatch):
    monkeypatch.setattr(
        "atlas.db.lookup",
        _fake_lookup_factory({
            "funnel": {"p_v1": 30},
            "lead":   {"p_v1": 8, "p_v2": 1},
        }),
    )
    projects = [
        WorkspaceProject(id="p_v1", name="Backend V1"),
        WorkspaceProject(id="p_v2", name="Backend V2"),
    ]
    out = retrieval.workspace_term_evidence(
        tenant_id="t1", workspace_id="w1",
        message="fix the funnel lead capture", projects=projects,
    )
    assert "INDEX EVIDENCE" in out
    # p_v1 (38 hits) must rank above p_v2 (1 hit)
    assert out.index("p_v1") < out.index("p_v2")
    assert "funnel(30)" in out


def test_workspace_term_evidence_names_zero_hit_projects(monkeypatch):
    monkeypatch.setattr(
        "atlas.db.lookup",
        _fake_lookup_factory({"funnel": {"p_v1": 12}}),
    )
    projects = [
        WorkspaceProject(id="p_v1", name="V1"),
        WorkspaceProject(id="p_v2", name="V2"),
    ]
    out = retrieval.workspace_term_evidence(
        tenant_id="t1", workspace_id="w1",
        message="the funnel bug", projects=projects,
    )
    assert "0 matches" in out
    assert "p_v2" in out.split("0 matches")[1]


def test_workspace_term_evidence_empty_without_ids():
    assert retrieval.workspace_term_evidence(
        tenant_id="", workspace_id="", message="funnel", projects=[],
    ) == ""


def test_workspace_term_evidence_empty_on_no_terms():
    assert retrieval.workspace_term_evidence(
        tenant_id="t1", workspace_id="w1",
        message="the and a to", projects=[WorkspaceProject(id="p1")],
    ) == ""
