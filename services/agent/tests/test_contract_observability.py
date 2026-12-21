"""Contract-Engine observability (2026-07-05): make the engine's effect
measurable per-spec. A finalize event records which mechanisms acted (treaty
catch / diff-vs-diff net / reconcile / registry write); the admin spec-detail
reads them back. Closes the "we shipped it but can't prove it fired" gap.

Source-pins — pipeline_events pulls structlog at import, and the emit lives deep
in a frozen finalize builder.
"""
from __future__ import annotations

import pathlib

import pytest

pytestmark = pytest.mark.unit

_ROOT = pathlib.Path(__file__).resolve().parent.parent


def _read(rel: str) -> str:
    return (_ROOT / rel).read_text()


def test_spine_exposes_contract_kind_and_emitter():
    src = _read("observability/pipeline_events.py")
    assert 'KIND_CONTRACT = "contract"' in src
    assert "def record_contract(" in src
    # rides the same best-effort record() path (never raises, flag-gated)
    assert "record(\n        KIND_CONTRACT," in src or "KIND_CONTRACT," in src


def test_finalize_emits_the_contract_receipt():
    src = _read("v2/orchestration/spec_pipeline_v2.py")
    assert "record_contract(" in src
    i = src.index("record_contract(")
    window = src[i:i + 1600]
    # the receipt captures each finalize mechanism, keyed by spec_id
    assert 'stage="finalize"' in window
    assert "spec_id=_spec_id_for_gate" in window
    for field in ("treaty_catches", "dto_net_catches", "reconciled",
                  "registry_recorded", "contracts_checked"):
        assert field in window, field


def test_admin_detail_returns_contract_events():
    src = _read("api/admin_specs_lifecycle.py")
    assert "contract_events" in src
    assert "kind = 'contract'" in src
    assert "WHERE spec_id = %s AND kind = 'contract'" in src
    # returned in the detail payload
    assert '"contract_events": contract_events' in src
