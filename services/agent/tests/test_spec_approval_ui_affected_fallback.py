"""Regression for 2026-06-05 spec card showing "Projects affected: 0"
while the todo rows underneath name 3 real projects.

Live reproducer (Acme Magic Block sprint): spec_gen produced a
4-todo spec where each todo had `edit_project_ids` populated with a
concrete project (Acme AI Project / Backend V1 / Main App), but
the analysis blob had neither `analysis.projects` (god-mode form) nor
`analysis.per_project_analysis` (legacy form) — both empty dicts. The
card header reported "Projects affected: 0" while the rows below
listed 3 distinct projects.

Fix: final fallback unions the per-todo edit_project_ids when both
analysis-level sources are empty. That's the ground truth — every
todo's edit_project_ids drives the actual pipeline.
"""

from __future__ import annotations

import pytest

from v2.orchestration.spec_approval_ui import format_spec_approval_message


@pytest.fixture(autouse=True)
def _flag_cleanup_2026_11_09(monkeypatch):
    pass



def _spec_with_empty_analysis() -> dict:
    """The exact shape the 2026-06-05 reproducer landed in DB:
    analysis blob present but `projects` + `per_project_analysis`
    are absent (or empty)."""
    return {
        "id": "spec_acme_magic_block",
        "scope_hint": "sprint",
        "user_message": "إعادة بناء احترافية لخطوات الفانلز",
        "acceptance_criteria": [
            "خطوات الفانل تتبع أفضل ممارسات فانل المبيعات",
            "جميع القوالب محدّثة بمعايير UI/UX حديثة",
        ],
        "analysis": {
            "intent": "إعادة بناء احترافية لخطوات الفانلز عبر Magic Block",
            "confidence": 0.82,
            # NOTE: neither `projects` nor `per_project_analysis`
            # populated — this is the exact prod shape from
            # session_acme_magic_block.
        },
    }


def _todos_with_real_pids() -> list[dict]:
    """4 todos, each with edit_project_ids set on the row.
    data column carries the structured fields the renderer reads."""
    return [
        {
            "description": "ترقية قوالب FunnelBlockTemplates",
            "data": {
                "title": "ترقية قوالب FunnelBlockTemplates",
                "edit_project_ids": ["proj_acme_ai"],
                "risk": "medium",
            },
        },
        {
            "description": "تحسين محرك توليد الخطوات",
            "data": {
                "title": "تحسين محرك توليد الخطوات",
                "edit_project_ids": ["proj_acme_ai"],
                "risk": "medium",
            },
        },
        {
            "description": "تحديث جسر ربط خطوات الفانل",
            "data": {
                "title": "تحديث جسر ربط خطوات الفانل",
                "edit_project_ids": ["proj_acme_backend_v1"],
                "risk": "medium",
            },
        },
        {
            "description": "تحديث عرض Magic Block",
            "data": {
                "title": "تحديث عرض Magic Block",
                "edit_project_ids": ["proj_acme_main"],
                "risk": "medium",
            },
        },
    ]


def _projects_dict() -> dict:
    return {
        "proj_acme_ai": {"name": "Acme AI Project"},
        "proj_acme_backend_v1": {"name": "Acme Backend V1"},
        "proj_acme_main": {"name": "Acme Main App"},
    }
