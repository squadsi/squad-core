"""squad-core speaks in a neutral voice — never as «we / our / us».

squad-core is built by one person; its own user-facing text (chat cards, PR text, failure copy, i18n)
names Squad / squad-core, uses the passive voice, or «I» where the string already is the agent's own
voice. Judges saw «⚠️ Our security review of the changes flagged issues…», «ℹ️ We didn't need to change
X», «…this is on our side… logged for our team» and «فحصنا / فريقنا» — this test pins the neutral wording.

It parses each module (ast), skips docstrings and comments (not strings at all), skips the pattern
argument of re.compile / re.search / re.sub … (those match USER input or stored text, e.g. «where are we»),
and fails on any other string constant that says we / our / us / ours (case-sensitive «us», so «US» /
«us-east-1» are not hits) or the Arabic «نحن / لدينا / فريقنا / فحصنا / فحوصاتنا / جهتنا / عنّا».
"""
from __future__ import annotations

import ast
import pathlib
import re

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]

# «us» followed by «.x» / «-x» is a model id / region (us.anthropic.*, us-east-1), not the pronoun
_EN = re.compile(r"\b([Ww]e|[Oo]ur|us(?![.-][a-z0-9])|[Oo]urs)\b")
_AR = re.compile(r"نحن|لدينا|فريقنا|فحصنا|فحوصاتنا|جهتنا|عنّا")
_RE_FUNCS = {"compile", "search", "match", "fullmatch", "sub", "subn", "findall", "finditer", "split"}

USER_FACING_FILES = sorted({str(p.relative_to(ROOT)) for p in (ROOT / "i18n").glob("*.py")} | {
    "agent/ci/ci_presence.py",
    "chat/card_layout.py",
    "chat/cards.py",
    "chat/guide_cards.py",
    "chat/router.py",
    "commands/handlers/analysis.py",
    "commands/handlers/project.py",
    "commands/handlers/project_exec.py",
    "commands/handlers/project_kind.py",
    "commands/handlers/project_redraft.py",
    "identity/reviewer_assignment.py",
    "initiatives/approvals.py",
    "initiatives/assumption_check.py",
    "initiatives/dead_review.py",
    "initiatives/decision_change.py",
    "initiatives/design_check.py",
    "initiatives/design_sources.py",
    "initiatives/discovery_flow.py",
    "initiatives/gates.py",
    "initiatives/goal_run.py",
    "initiatives/greenfield.py",
    "initiatives/guide.py",
    "initiatives/inventory_report.py",
    "initiatives/kickoff.py",
    "initiatives/memory.py",
    "initiatives/ops_pr.py",
    "initiatives/plan.py",
    "initiatives/pr_triage.py",
    "initiatives/progress.py",
    "initiatives/review.py",
    "initiatives/step_bounds_held.py",
    "initiatives/timeline.py",
    "initiatives/transient.py",
    "integrations/build_log_summary.py",
    "integrations/builder_client.py",
    "job_queue/worker.py",
    "security/error_sanitizer.py",
    "v2/agents/qa/renderer.py",
    "v2/approval_reply_handler.py",
    "v2/contracts/drift_explain.py",
    "v2/contracts/drift_i18n.py",
    "v2/contracts/finalize_gate.py",
    "v2/done_honesty.py",
    "v2/feature_design.py",
    "v2/fixed_sentences.py",
    "v2/intake_qrouter.py",
    "v2/intake_recovery.py",
    "v2/journey/self_repair.py",
    "v2/journey/verdict.py",
    "v2/llm_provider_errors.py",
    "v2/migration_check.py",
    "v2/owner_internals.py",
    "v2/owner_no_chores.py",
    "v2/preflight_spec.py",
    "v2/progress_i18n.py",
    "v2/runtime_diag/report.py",
    "v2/security_note.py",
    "v2/streaming/curate.py",
    "v2/supervision.py",
    "v2/todo_delivery.py",
    "v2/tool_refusal.py",
    "v2/orchestration/card_truth.py",
    "v2/orchestration/confirm_prompts.py",
    "v2/orchestration/coverage_honesty.py",
    "v2/orchestration/failure_copy.py",
    "v2/orchestration/final_no_wait.py",
    "v2/orchestration/final_ready.py",
    "v2/orchestration/graph_ops.py",
    "v2/orchestration/hold_build_state.py",
    "v2/orchestration/hold_no_chores.py",
    "v2/orchestration/honest_internal_fail.py",
    "v2/orchestration/pr_ready_gate.py",
    "v2/orchestration/pr_review_notify.py",
    "v2/orchestration/repair_brief.py",
    "v2/orchestration/result_card.py",
    "v2/orchestration/result_settle.py",
    "v2/orchestration/session_ux.py",
    "v2/orchestration/spec_gen_reject.py",
    "v2/orchestration/success_gate.py",
    "v2/orchestration/verified_step.py",
    "v2/orchestration/weighted_acceptance_scorer.py",
    "v2/orchestration/zero_change_replan.py",
})

# Exact strings that may keep the old wording, with why. Keep this tiny.
ALLOWED = {
    # LEGACY keys: card rows written before the neutral wording still carry this text in the DB;
    # card_truth swaps them for NEXT_COMMITTED (the new wording is matched first).
    ("v2/orchestration/card_truth.py",
     "Nothing was changed for it — you can make this change by hand, and it's logged for our team."),
    ("v2/orchestration/card_truth.py", "Nothing was changed for this step, and it's logged for our team."),
}


def _skipped_nodes(tree: ast.AST) -> set:
    """ids of docstring constants and of every node inside a re.* pattern argument."""
    skip: set = set()
    for n in ast.walk(tree):
        if isinstance(n, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and n.body:
            first = n.body[0]
            if isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant) \
                    and isinstance(first.value.value, str):
                skip.add(id(first.value))
        if (isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr in _RE_FUNCS
                and isinstance(n.func.value, ast.Name) and n.func.value.id == "re" and n.args):
            skip.update(id(m) for m in ast.walk(n.args[0]))
    return skip


def we_our_hits(rel: str, source: str) -> list:
    tree = ast.parse(source)
    skip = _skipped_nodes(tree)
    hits = []
    for n in ast.walk(tree):
        if not (isinstance(n, ast.Constant) and isinstance(n.value, str)) or id(n) in skip:
            continue
        if (rel, n.value) in ALLOWED:
            continue
        m = _EN.search(n.value) or _AR.search(n.value)
        if m:
            hits.append(f"{rel}:{n.lineno}: «{m.group(0)}» in {n.value[:100]!r}")
    return hits


@pytest.mark.parametrize("rel", USER_FACING_FILES)
def test_no_we_our_in_user_facing_strings(rel):
    src = (ROOT / rel).read_text(encoding="utf-8")
    hits = we_our_hits(rel, src)
    assert not hits, "user-facing text speaks as we/our/us — name Squad or use a neutral voice:\n" + "\n".join(hits)


@pytest.mark.parametrize("old", [
    'X = ("⚠️ Our security review of the changes flagged issues to verify before "\n'
    '     "merge (we did NOT change your code — these are for you):\\n")\n',
    "def f(p):\n    return f\"ℹ️ We didn't need to change *{p}* — it already does this.\"\n",
    'NEXT = "Nothing was changed for this step, and it\'s logged for our team."\n',
    'R = "this is on our side, not your request"\n',
    'AR = "ما تغيّر شي بهالخطوة، وهي مسجّلة عند فريقنا."\n',
    'AR = "فحصنا ما قدر يتأكد إن التعديل بيحل المشكلة"\n',
    'L = "Feel free to let us know if anything else comes up!"\n',
])
def test_detector_flags_the_old_wording(old):
    assert we_our_hits("x.py", old)


@pytest.mark.parametrize("ok", [
    '"""We / our in a docstring is fine."""\n',
    "# we in a comment\nX = 1\n",
    'import re\nRX = re.compile(r"where\\s+are\\s+we|عندنا")\n',
    'M = "us.anthropic.claude-sonnet-4-6"\nR = "us-east-1"\nC = "US"\n',
    'X = "⚠️ Squad\'s security review flagged issues (your code was NOT changed)"\n',
    'Y = "ما تغيّر شي بهالخطوة، وهي مسجّلة للمراجعة."\n',
])
def test_detector_ignores_non_user_text(ok):
    assert not we_our_hits("x.py", ok)


def test_judge_seen_strings_are_neutral():
    from v2 import owner_internals
    from v2.orchestration import failure_copy, spec_pipeline_v2

    assert owner_internals.no_change_line("Shop") == "ℹ️ No change was needed in *Shop* — it already does this."
    for s in (failure_copy.NEXT_DEFAULT, failure_copy.NEXT_PLAIN, failure_copy.HONEST_NEXT,
              *failure_copy.CLEAR_REASON.values(), *failure_copy.HONEST_REASON.values()):
        assert not _EN.search(s), s
    for s in (failure_copy.NEXT_DEFAULT_AR, failure_copy.NEXT_PLAIN_AR, failure_copy.HONEST_NEXT_AR,
              *failure_copy.HONEST_REASON_AR.values()):
        assert not _AR.search(s), s
    en = spec_pipeline_v2.security_advisory_text("• x", "en")
    ar = spec_pipeline_v2.security_advisory_text("• x", "ar")
    assert en.startswith("⚠️ Squad's security review of the changes flagged issues") and not _EN.search(en)
    assert "مراجعة Squad الأمنية" in ar and not _AR.search(ar) and "عدّلنا" not in ar
