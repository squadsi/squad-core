"""Unit tests for v2.observability.gate_events — Phase 7."""
from __future__ import annotations

import io
import json
import sys
from contextlib import redirect_stdout

from v2.observability.gate_events import (
    GATE_IDS,
    GATE_VERDICTS,
    log_gate_decision,
)


def _capture_log(**kwargs) -> dict:
    """Run log_gate_decision and parse the structured JSON line."""
    buf = io.StringIO()
    with redirect_stdout(buf):
        log_gate_decision(**kwargs)
    line = buf.getvalue().strip()
    assert line.startswith("[GATE_EVENT] "), f"missing prefix in {line!r}"
    payload = line[len("[GATE_EVENT] "):]
    return json.loads(payload)


class TestLogGateDecision:
    def test_emits_structured_line(self):
        rec = _capture_log(
            gate="phase_2_1_hex_literal",
            verdict="blocked",
            reason_short="invented #ec5252",
            session_id="sess_abc",
            milestone_id="ms_xyz",
            tenant_id="t_1",
            project_id="P-STUDY",
        )
        assert rec["gate"] == "phase_2_1_hex_literal"
        assert rec["verdict"] == "blocked"
        assert rec["reason_short"] == "invented #ec5252"
        assert rec["session_id"] == "sess_abc"
        assert rec["milestone_id"] == "ms_xyz"
        assert rec["tenant_id"] == "t_1"
        assert rec["project_id"] == "P-STUDY"
        assert "timestamp_iso" in rec
        # Known gate + known verdict — no `_unknown` flags
        assert "gate_unknown" not in rec
        assert "verdict_unknown" not in rec

    def test_unknown_gate_flag(self):
        rec = _capture_log(
            gate="phase_99_unknown",
            verdict="blocked",
            reason_short="x",
        )
        assert rec.get("gate_unknown") is True

    def test_unknown_verdict_flag(self):
        rec = _capture_log(
            gate="phase_2_1_hex_literal",
            verdict="vibes",
            reason_short="x",
        )
        assert rec.get("verdict_unknown") is True

    def test_extra_fields_prefixed(self):
        rec = _capture_log(
            gate="phase_2_1_hex_literal",
            verdict="blocked",
            reason_short="x",
            extra={"invented_hex": ["#ec5252"], "count": 1},
        )
        assert rec["x_invented_hex"] == ["#ec5252"]
        assert rec["x_count"] == 1

    def test_extra_non_serialisable_coerced(self):
        class Weird:
            def __repr__(self):
                return "<weird>"
        rec = _capture_log(
            gate="phase_2_1_hex_literal",
            verdict="blocked",
            reason_short="x",
            extra={"obj": Weird()},
        )
        assert rec["x_obj"] == "<weird>"

    def test_pass_verdict(self):
        rec = _capture_log(
            gate="phase_2_1_hex_literal",
            verdict="pass",
            reason_short="ok",
        )
        assert rec["verdict"] == "pass"

    def test_skipped_verdict(self):
        rec = _capture_log(
            gate="phase_3_2_brand_source_verify",
            verdict="skipped",
            reason_short="no claim",
        )
        assert rec["verdict"] == "skipped"

    def test_truncates_long_reason(self):
        long = "x" * 500
        rec = _capture_log(
            gate="phase_2_1_hex_literal",
            verdict="blocked",
            reason_short=long,
        )
        assert len(rec["reason_short"]) <= 200

    def test_arabic_reason_preserved(self):
        rec = _capture_log(
            gate="phase_2_3_i18n",
            verdict="blocked",
            reason_short="منتهي literal in patch",
        )
        assert "منتهي" in rec["reason_short"]


class TestGateIdRegistry:
    def test_known_gate_ids_complete(self):
        # Each shipped gate has its ID registered
        expected = {
            "phase_2_1_hex_literal", "phase_2_2_tw_default",
            "phase_2_3_i18n", "phase_2_4_wrapper_removal",
            "phase_3_1_prereq", "phase_3_2_brand_source_verify",
        }
        for g in expected:
            assert g in GATE_IDS, f"{g} missing from GATE_IDS"

    def test_verdicts_finite(self):
        assert "pass" in GATE_VERDICTS
        assert "blocked" in GATE_VERDICTS
        assert "skipped" in GATE_VERDICTS
        assert "error" in GATE_VERDICTS
