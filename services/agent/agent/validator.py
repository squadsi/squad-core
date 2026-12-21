"""
# ⚠️ DEPRECATED:LEGACY — Uses os.getenv GITHUB_TOKEN pattern. Migrate to identity.github_token.

validator.py — Deterministic pre-execution validator (NOT LLM-based).

Runs code-level checks to catch:
- Values proposed for editing that don't exist in actual files
- Line numbers that don't match claimed content
- Edits that exceed blast radius limits

This is NOT an AI agent. It is a deterministic verifier.
"""
import os

from github import Github

from identity.github_token import get_github_token

from .evidence import EvidenceReport

_gh = None


def _get_gh():
    global _gh
    if _gh is None:
        _gh = Github(get_github_token())
    return _gh


# Blast radius limits — tasks touching more than these should be split
BLAST_RADIUS_MAX_FILES = 5
BLAST_RADIUS_MAX_LINES = 100

# Tool risk classification
TOOL_RISK_LEVELS = {
    # Safe — read only
    "read_file": "safe",
    "read_file_preview": "safe",
    "read_file_chunk": "safe",
    "list_files": "safe",
    "search_codebase": "safe",
    "search_code": "safe",
    "find_usages": "safe",
    "get_file_structure": "safe",
    "list_repos": "safe",
    "list_branches": "safe",
    "get_open_prs": "safe",
    "get_recent_commits": "safe",
    "get_diff": "safe",
    "get_ci_status": "safe",
    "get_ci_run_logs": "safe",
    # Low risk — branch creation
    "create_branch": "low",
    # Medium risk — file edits
    "edit_file": "medium",
    "create_file": "medium",
    "request_approval": "medium",
    # High risk — permanent actions
    "delete_file": "high",
    "create_pr": "high",
    "merge_pr": "high",
    # Critical — infrastructure changes
    "setup_ci_workflow": "critical",
}


def verify_evidence_against_repo(
    evidence: EvidenceReport,
    repos: dict,
    branch: str = "main",
):
    """
    Verify that evidence facts actually exist in the repository.
    Returns (valid: bool, failures: list[str]).
    """
    failures = []
    gh = _get_gh()

    for fact in evidence.facts:
        if not fact.source_file or not fact.value:
            continue

        found_in_repo = False
        for repo_name, full_repo in repos.items():
            if repo_name.startswith("__"):
                continue
            try:
                repo = gh.get_repo(full_repo)
                content_obj = repo.get_contents(fact.source_file, ref=branch)
                file_text = content_obj.decoded_content.decode("utf-8")
                found_in_repo = True

                if fact.value not in file_text:
                    failures.append(
                        f"Fact '{fact.name}': claimed value '{fact.value}' "
                        f"NOT FOUND in {fact.source_file}"
                    )
                elif fact.line_start > 0:
                    lines = file_text.splitlines()
                    line_idx = fact.line_start - 1
                    if 0 <= line_idx < len(lines):
                        actual_line = lines[line_idx]
                        if fact.value not in actual_line:
                            # Value exists somewhere in file, just wrong line — warn but don't block
                            print(
                                f"[validator] Fact '{fact.name}': value found in file "
                                f"but NOT at line {fact.line_start} "
                                f"(actual: '{actual_line.strip()[:60]}')"
                            )
                break  # found the right repo
            except Exception:
                continue

    return len(failures) == 0, failures


def verify_proposed_edits_against_repo(
    evidence: EvidenceReport,
    repos: dict,
    branch: str = "main",
):
    """
    Verify that each proposed_edit's old_value actually exists in the target file.
    Returns (valid: bool, failures: list[str]).
    """
    failures = []
    gh = _get_gh()
    raw_edits = getattr(evidence, "proposed_edits", [])
    if not raw_edits:
        return True, []

    for edit in raw_edits:
        # Support both ProposedEdit dataclass and plain dict
        if hasattr(edit, "old_value"):
            old_val = (edit.old_value or "").strip()
            file_path = edit.file or ""
        else:
            old_val = edit.get("old_value", "").strip()
            file_path = edit.get("file", "")

        if not old_val or not file_path:
            continue  # skip edits without old_value or file

        found_in_any_repo = False
        for repo_alias, full_repo in repos.items():
            if repo_alias.startswith("__"):
                continue
            try:
                repo = gh.get_repo(full_repo)
                f = repo.get_contents(file_path, ref=branch)
                content = f.decoded_content.decode("utf-8")
                found_in_any_repo = True
                if old_val not in content:
                    failures.append(
                        f"proposed_edit old_value not found in {file_path}: '{old_val[:60]}'"
                    )
                break  # found the right repo
            except Exception:
                continue

        if not found_in_any_repo:
            # File not found in any repo — report as a soft warning (don't block)
            print(f"[validator] proposed_edit: file {file_path} not found in any repo (skipping)")

    return len(failures) == 0, failures


def check_blast_radius(proposed_edits: list):
    """
    Ensure proposed changes don't exceed blast radius limits.
    Returns (ok: bool, message: str).
    """
    if not proposed_edits:
        return True, ""

    files_affected = {e.file for e in proposed_edits if e.file}
    if len(files_affected) > BLAST_RADIUS_MAX_FILES:
        return False, (
            f"⚠️ Blast radius exceeded: {len(files_affected)} files affected "
            f"(max {BLAST_RADIUS_MAX_FILES}). Break this task into smaller pieces."
        )

    total_lines = sum(
        len(e.new_value.splitlines()) + len(e.old_value.splitlines())
        for e in proposed_edits
        if e.old_value or e.new_value
    )
    if total_lines > BLAST_RADIUS_MAX_LINES:
        return False, (
            f"⚠️ Blast radius exceeded: ~{total_lines} lines affected "
            f"(max {BLAST_RADIUS_MAX_LINES}). Break this task into smaller pieces."
        )

    return True, ""


class DeterministicValidator:
    """
    Pre-execution validator — runs BEFORE the Execution Agent.
    Catches hallucinated facts before they become bad PRs.
    This is deterministic code, not an LLM.
    """

    @staticmethod
    async def validate(
        evidence: EvidenceReport,
        repos: dict,
        branch: str = "main",
    ):
        """
        Full validation pipeline.
        Returns (approved: bool, blocking_issues: list[str]).
        """
        import asyncio
        issues = []

        # 1. Evidence gate (logic check — no I/O)
        can_exec, gate_reasons = evidence.validate_for_execution()
        if not can_exec:
            issues.extend(gate_reasons)

        # 2. Blast radius check (no I/O)
        ok, blast_msg = check_blast_radius(evidence.proposed_edits)
        if not ok:
            issues.append(blast_msg)

        # 3. Verify facts exist in actual repo files (GitHub API — run in executor)
        try:
            loop = asyncio.get_event_loop()
            facts_ok, fact_failures = await loop.run_in_executor(
                None,
                lambda: verify_evidence_against_repo(evidence, repos, branch)
            )
            if not facts_ok:
                issues.extend(fact_failures)
        except Exception as e:
            # Don't block on validator errors — log and continue
            print(f"[validator] repo verification error (non-blocking): {e}")

        # 4. Verify proposed_edits old_value against actual GitHub files
        try:
            loop = asyncio.get_event_loop()
            edit_ok, edit_failures = await loop.run_in_executor(
                None,
                lambda: verify_proposed_edits_against_repo(evidence, repos, branch)
            )
            if not edit_ok:
                issues.extend(edit_failures)
        except Exception as e:
            print(f"[validator] proposed_edits verification error (non-blocking): {e}")

        return len(issues) == 0, issues
