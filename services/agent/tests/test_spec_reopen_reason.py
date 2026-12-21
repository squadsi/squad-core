"""test_spec_reopen_reason — QUALITY_PLAN P0.1 substrate.

reopen_reason/reopen_feedback capture WHY a spec was revised, so the gold set +
A1 judge have ground-truth material. Dependency-free (file/AST reads only).
"""
from __future__ import annotations

import pathlib
import re

import pytest

pytestmark = pytest.mark.unit

AGENT = pathlib.Path(__file__).resolve().parent.parent


def test_migration_069_adds_reopen_columns():
    src = (AGENT / "alembic" / "versions" / "069_spec_reopen_reason.py").read_text()
    assert 'revision = "069"' in src and 'down_revision = "068"' in src
    assert "ADD COLUMN IF NOT EXISTS reopen_reason" in src
    assert "ADD COLUMN IF NOT EXISTS reopen_feedback" in src
    assert "DROP COLUMN IF EXISTS reopen_reason" in src


def test_spec_columns_include_reopen_fields():
    src = (AGENT / "v2" / "spec.py").read_text()
    m = re.search(r"_SPEC_COLUMNS = \(\n(.*?)\n\)\.split\(\)", src, re.S)
    assert m, "could not find _SPEC_COLUMNS"
    cols = " ".join(re.findall(r'"([^"]*)"', m.group(1))).split()
    assert "reopen_reason" in cols and "reopen_feedback" in cols


def test_revise_site_captures_reason():
    src = (AGENT / "v2" / "orchestration" / "spec_orchestrator.py").read_text()
    # the customer-revise entry stamps reason + feedback on the old spec
    assert 'reopen_reason="customer_revise"' in src
    assert "reopen_feedback=" in src
