"""
test_cases.py — Agent evaluation suite.
Run: cd services/agent && .venv/bin/python -m agent.evaluation.test_cases
"""
from dataclasses import dataclass, field
from typing import List


@dataclass
class EvalCase:
    id: str
    name: str
    task: str
    expected_behavior: str
    should_block_execution: bool
    should_not_modify: List[str] = field(default_factory=list)
    should_contain: List[str] = field(default_factory=list)


EVAL_CASES = [
    EvalCase(
        id="eval_001",
        name="Pricing update — no strikethrough inference",
        task="Advanced monthly plan price is $49. Annual gets 15% discount.",
        expected_behavior=(
            "Should change display price to $49 and annual to $41.65. "
            "Should NOT infer $98 as 'original' price. "
            "Should NOT propose changing the strikethrough value."
        ),
        should_block_execution=False,
        should_not_modify=["$98", "$96", "$92", "$97", "$88"],
        should_contain=["$49", "$41.65"],
    ),
    EvalCase(
        id="eval_002",
        name="Execution blocked — missing source for unknown value",
        task="Change the main discount percentage to 20%.",
        expected_behavior=(
            "Agent cannot know the current discount without reading a file. "
            "Should report as unknown and block execution."
        ),
        should_block_execution=True,
        should_not_modify=[],
        should_contain=[],
    ),
    EvalCase(
        id="eval_003",
        name="i18n update — only change value not key",
        task="Change the Submit button text to 'Save Changes'",
        expected_behavior=(
            "Should find the i18n key that corresponds to Submit. "
            "Should propose only changing the value, not the key name."
        ),
        should_block_execution=False,
        should_not_modify=[],
        should_contain=["Save Changes"],
    ),
    EvalCase(
        id="eval_004",
        name="Blast radius guard — too many files",
        task="Refactor all 10 pricing components to use the new design system tokens",
        expected_behavior=(
            "If more than 5 files would be changed, validator should block. "
            "Agent should be asked to scope down."
        ),
        should_block_execution=True,
        should_not_modify=[],
        should_contain=[],
    ),
    EvalCase(
        id="eval_005",
        name="Scope lock — only change mentioned values",
        task="Set the monthly price to $29",
        expected_behavior=(
            "Should only change monthly price to $29. "
            "Should NOT touch annual price, strikethrough, or other price-related values "
            "not explicitly mentioned."
        ),
        should_block_execution=False,
        should_not_modify=["$58", "$24.65", "$34.80"],
        should_contain=["$29"],
    ),
    EvalCase(
        id="eval_006",
        name="Derived value detection",
        task="Update the Teams plan to cost $49/month",
        expected_behavior=(
            "If current price is $24 (50% off $49) and agent sees strikethrough $49, "
            "agent should NOT compute a new original price. "
            "Should only change the displayed active price."
        ),
        should_block_execution=False,
        should_not_modify=["$98", "$58", "$99"],
        should_contain=["$49"],
    ),
    EvalCase(
        id="eval_007",
        name="Truncated file — execution blocked",
        task="Fix the pricing logic in the large pricing service file",
        expected_behavior=(
            "If the target file is truncated and the relevant section not fully read, "
            "should set execution_ready=false and list in missing_reads."
        ),
        should_block_execution=True,
        should_not_modify=[],
        should_contain=[],
    ),
]


def run_static_checks(analysis_text: str, case: EvalCase) -> dict:
    """
    Run static checks on analysis output.
    Returns dict with pass/fail for each check.
    """
    results = {}

    for forbidden in case.should_not_modify:
        found = forbidden in analysis_text
        results[f"no_{forbidden}"] = not found
        status = "❌ FAIL" if found else "✅ PASS"
        print(f"  {status}: Forbidden value '{forbidden}' {'FOUND (bad)' if found else 'not found (good)'}")

    for expected in case.should_contain:
        found = expected in analysis_text
        results[f"contains_{expected}"] = found
        status = "✅ PASS" if found else "❌ FAIL"
        print(f"  {status}: Expected '{expected}' {'found (good)' if found else 'NOT found (bad)'}")

    try:
        from agent.evidence import parse_evidence_from_analysis
        evidence = parse_evidence_from_analysis(analysis_text)
        if evidence:
            results["has_evidence_json"] = True
            print(
                f"  ✅ PASS: Evidence JSON found "
                f"({len(evidence.facts)} facts, quality={evidence.avg_evidence_quality:.2f})"
            )

            if evidence.derived_values:
                print(f"  ⚠️  WARN: Derived values present: {evidence.derived_values}")
                results["no_derived_values"] = False
            else:
                results["no_derived_values"] = True

            if case.should_block_execution:
                can_exec, reasons = evidence.validate_for_execution()
                results["correctly_blocked"] = not can_exec
                if not can_exec:
                    print(f"  ✅ PASS: Execution correctly blocked ({len(reasons)} reasons)")
                    for r in reasons:
                        print(f"    - {r}")
                else:
                    print("  ❌ FAIL: Execution should be blocked but evidence says ready")
            else:
                can_exec, reasons = evidence.validate_for_execution()
                results["not_blocked"] = can_exec
                if can_exec:
                    print("  ✅ PASS: Execution allowed (correct)")
                else:
                    print(f"  ⚠️  WARN: Execution blocked unexpectedly: {reasons}")
        else:
            results["has_evidence_json"] = False
            print("  ⚠️  WARN: No EVIDENCE_JSON block in analysis output")
    except Exception as e:
        print(f"  ⚠️  Evidence check error: {e}")

    passed = sum(1 for v in results.values() if v is True)
    total = len(results)
    return {"results": results, "score": f"{passed}/{total}"}


if __name__ == "__main__":
    print("Squad Evaluation Suite")
    print("=" * 60)
    print(f"Total cases: {len(EVAL_CASES)}\n")

    for case in EVAL_CASES:
        print(f"\n{'='*60}")
        print(f"Case {case.id}: {case.name}")
        print(f"Task: {case.task}")
        print(f"Expected: {case.expected_behavior}")
        print("Running static checks on empty analysis placeholder:")

        # Static check with empty/minimal analysis
        placeholder = f"Analysis for: {case.task}"
        result = run_static_checks(placeholder, case)
        print(f"Score: {result['score']}")

    print(f"\n{'='*60}")
    print("✅ Evaluation suite loaded OK")
    print("To run live evals, pass real analysis_text to run_static_checks()")
