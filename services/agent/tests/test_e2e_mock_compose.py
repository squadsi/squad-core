"""The scripted end-to-end run (docker compose, mock model, local git host).

Opt-in: SQ_E2E_COMPOSE=1 (needs Docker). CI runs it in .github/workflows/e2e-mock.yml.
"""
from __future__ import annotations

import os
import pathlib
import subprocess

import pytest

pytestmark = pytest.mark.e2e
ROOT = pathlib.Path(__file__).resolve().parents[3]


@pytest.mark.skipif(os.getenv("SQ_E2E_COMPOSE") != "1", reason="set SQ_E2E_COMPOSE=1 (needs Docker)")
def test_request_to_local_pull_request():
    out = subprocess.run(["bash", str(ROOT / "scripts/ci/e2e_mock.sh")], capture_output=True, text=True,
                         timeout=2400, cwd=ROOT)
    print(out.stdout[-6000:])
    assert out.returncode == 0, out.stdout[-3000:] + out.stderr[-2000:]
    assert "RESULT pr=yes outcome_line=yes" in out.stdout
    assert "local://demo/api/pull/" in out.stdout
