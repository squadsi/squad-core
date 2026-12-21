"""Enablement pins (2026-09-12) — the verification/quality GATES were built then
left dark (default OFF) for months, which is why wrong output reached customers.
These pins assert each was flipped ON by default so a silent revert to
`default=False` (re-blinding a gate) fails CI loudly. Source-read → runs anywhere.

All of these are log-only / prompt-suffix / shadow (never hard-block customer
flow); the flag store can still turn any of them off per-tenant.
"""
import os

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _src(rel):
    with open(os.path.join(_ROOT, rel), encoding="utf-8") as f:
        return f.read()


def _assert_on(rel, flag):
    s = _src(rel)
    needle = f'is_on("{flag}"'
    assert needle in s, f"{flag} call site not found in {rel}"
    # the default on that is_on(...) call must be True — look at the next ~160
    # chars (spans the arg list even across lines / inner parens).
    seg = s.split(needle, 1)[1][:160]
    assert "default=True" in seg, (
        f"{flag} ({rel}) must default ON — a revert to default=False re-blinds it"
    )


def test_coverage_honesty_on():
    _assert_on("v2/orchestration/coverage_honesty.py", "coverage_honesty")


def test_pr_evidence_on():
    _assert_on("pr_lifecycle/evidence.py", "pr_evidence")


def test_executor_honesty_on():
    _assert_on("v2/agents/unified.py", "executor_honesty")


def test_convergence_discipline_on():
    _assert_on("v2/orchestration/convergence_measure.py", "convergence_discipline")


def test_plan_completeness_on():
    _assert_on("v2/orchestration/plan_completeness_measure.py", "plan_completeness")


def test_route_existence_shadow_on():
    # the shadow wrapper (not the force-path) must default ON
    s = _src("v2/contracts/contract_registry.py")
    assert 'is_on("route_existence", tenant_id=(tenant_id or None),\n                     default=True)' in s


# ── batch 2: shadow-verification env defaults (getenv default flips) ──────────
def _assert_env_default(rel, flag, expected):
    s = _src(rel)
    needle = f'os.getenv("{flag}"'
    assert needle in s, f"{flag} getenv not found in {rel}"
    seg = s.split(needle, 1)[1][:40]
    assert f'"{expected}"' in seg, (
        f"{flag} ({rel}) must default to '{expected}' — a revert re-disables it"
    )


def test_per_todo_validate_default_true():
    _assert_env_default("v2/per_todo_validate.py", "SQ_PER_TODO_VALIDATE_ENABLED", "true")
