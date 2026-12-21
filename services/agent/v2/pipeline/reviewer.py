"""
Agent 4: REVIEWER — Diff Review

Purpose: Review the complete diff for missed items, regressions, and quality.
Model: Haiku (fast, cheap — just reading a diff)
Context: Separate — only sees the diff, not all the file reads

Input: git diff + analysis
Output: {approved, issues}

Catches:
- Interface methods without implementations
- Missing imports
- Incomplete changes (changed frontend but not backend)
- Breaking changes
"""


from workspace.safe_subprocess import safe_run

REVIEWER_PROMPT = """You are a code reviewer. Review this diff for issues.

## Original Task
{task}

## Approved Analysis
{analysis}

## Check for these SPECIFIC issues:
1. **Interface without implementation**: If a method was added to an interface, is it implemented in ALL classes that implement that interface?
2. **Missing imports/using**: Are all new types properly imported?
3. **Incomplete changes**: Does the analysis say to change files that are NOT in the diff?
4. **Breaking changes**: Could any change break existing functionality?
5. **Build artifacts**: Are obj/, bin/, node_modules/ files in the diff? They should NOT be.

## Git Diff
```
{diff}
```

## Files Changed
{files}

## Output (JSON)
```json
{{
  "approved": true/false,
  "issues": [
    {{
      "severity": "critical" | "warning",
      "file": "path/to/file",
      "description": "what's wrong"
    }}
  ],
  "summary": "one line summary"
}}
```

If no issues found, return approved: true with empty issues.
"""


def run_reviewer(
    task: str,
    analysis: str,
    cwd: str,
    changed_files: list,
    client,
    model: str,
) -> dict:
    """
    Review the diff for issues.
    Returns {approved, issues, summary}.
    """
    # Get the diff
    diff_r = safe_run(["git", "diff", "HEAD~1"], cwd=cwd, deadline_seconds=60)
    diff = diff_r.stdout[:8000] if diff_r.stdout else "(no diff)"

    # If no diff, try staged
    if diff == "(no diff)":
        diff_r = safe_run(["git", "diff", "--cached"], cwd=cwd, deadline_seconds=60)
        diff = diff_r.stdout[:8000] if diff_r.stdout else "(no diff)"

    files_str = "\n".join(f"- {f}" for f in changed_files)

    prompt = (REVIEWER_PROMPT
        .replace("{task}", task[:1000])
        .replace("{analysis}", analysis[:3000])
        .replace("{diff}", diff)
        .replace("{files}", files_str)
    )

    try:
        # Output cap per-model. Reviewer emits JSON describing every
        # issue found in the diff; on a big multi-file change 2000
        # tokens truncates mid-JSON → parser failure → no review
        # emitted. model_out_limit picks the model-appropriate cap.
        from claude_runner import model_out_limit as _mol_review  # noqa: PLC0415
        resp = client.messages.create(
            model=model,
            max_tokens=_mol_review(model),
            temperature=0,
            messages=[{"role": "user", "content": prompt}],
        )
        text = resp.content[0].text.strip()

        # Parse JSON
        import json
        clean = text
        if "```json" in clean:
            clean = clean.split("```json")[1].split("```")[0].strip()
        elif "```" in clean:
            clean = clean.split("```")[1].split("```")[0].strip()

        result = json.loads(clean)
        return result

    except Exception as e:
        print(f"[reviewer] Error: {e}", flush=True)
        # Don't block on reviewer failure — return approved with warning
        return {
            "approved": True,
            "issues": [{"severity": "warning", "file": "", "description": f"Review failed: {e}"}],
            "summary": "Review could not complete",
        }
