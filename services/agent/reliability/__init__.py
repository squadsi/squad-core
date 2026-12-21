"""
reliability/ — Circuit breakers, retry logic, and resilience primitives.

Usage:
    from reliability.circuit_breaker import github_circuit, jira_circuit
    from reliability.retry import retry_transient, retry_http
    from reliability.resilient_client import get_resilient_client
"""
