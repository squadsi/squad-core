"""
reliability/circuit_breaker.py — Per-service circuit breakers.

Each external service gets its own circuit.
Open threshold: 5 failures → circuit opens for 60s.
After 60s the circuit goes HALF_OPEN and probes with one request.

Usage:
    from reliability.circuit_breaker import github_circuit, jira_circuit

    @github_circuit
    async def call_github(...): ...
"""
from __future__ import annotations

import pybreaker


def _make_circuit(name: str, fail_max: int = 5, reset_timeout: int = 60) -> pybreaker.CircuitBreaker:
    return pybreaker.CircuitBreaker(
        fail_max=fail_max,
        reset_timeout=reset_timeout,
        name=name,
    )


# One circuit per external service
github_circuit  = _make_circuit("github",  fail_max=5, reset_timeout=60)
jira_circuit    = _make_circuit("jira",    fail_max=5, reset_timeout=60)
linear_circuit  = _make_circuit("linear",  fail_max=5, reset_timeout=60)
sentry_circuit  = _make_circuit("sentry",  fail_max=5, reset_timeout=60)
claude_circuit  = _make_circuit("claude",  fail_max=3, reset_timeout=30)


def circuit_status() -> dict:
    """Returns current state of all circuits — used in /health endpoint."""
    circuits = [
        github_circuit, jira_circuit, linear_circuit,
        sentry_circuit, claude_circuit,
    ]
    return {c.name: c.current_state for c in circuits}
