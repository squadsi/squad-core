"""The worker container reuses the agent image, whose HEALTHCHECK curls the API on :8000.
The worker serves no HTTP, so without its own healthcheck it is reported "unhealthy"
forever (seen on a live stack, 2026-12-22). The compose file must give it arq's check."""
from pathlib import Path

import pytest

yaml = pytest.importorskip("yaml")

COMPOSE = Path(__file__).resolve().parents[3] / "docker-compose.yml"


@pytest.mark.skipif(not COMPOSE.exists(), reason="repo root not available")
def test_worker_has_its_own_healthcheck():
    svc = yaml.safe_load(COMPOSE.read_text())["services"]
    test = svc["worker"]["healthcheck"]["test"]
    assert "--check" in test and "job_queue.worker.WorkerSettings" in test
    assert not any("8000" in str(part) for part in test)
    # the check names the same settings class the worker runs
    assert svc["worker"]["command"][-1] == test[-1]
