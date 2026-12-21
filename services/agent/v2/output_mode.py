"""
v2/output_mode.py — Controls analysis depth, plan detail, and output format.

Four modes that control the ENTIRE output chain:

  executive  — High-level summary: what's wrong, what will change, impact
  manager    — Root cause + impact, step-by-step plan, file names (no code)
  developer  — Full trace, exact diffs with line numbers, Current → Change to
  auditor    — Full trace + verification + test plan + risk assessment

Each mode produces different:
  1. Analysis prompt instructions (how deep to investigate)
  2. Output format instructions (what to include in the response)
  3. Plan format (how much detail in the execution plan)
  4. Change block format (how to show Current → Change to)
"""

OUTPUT_MODES = {
    "executive": {
        "label": "Executive",
        "description": "High-level summary for leadership",
        "log_level": 0,  # silent execution
    },
    "manager": {
        "label": "Manager",
        "description": "Root cause + impact, no code details",
        "log_level": 1,  # normal execution
    },
    "developer": {
        "label": "Developer",
        "description": "Full technical detail with exact diffs",
        "log_level": 2,  # verbose execution
    },
    "auditor": {
        "label": "Auditor",
        "description": "Maximum detail + verification + risk assessment",
        "log_level": 3,  # debug execution
    },
}

# Map old expertise values to new output modes
_EXPERTISE_MAP = {
    "business": "executive",
    "mixed": "manager",
    "technical": "developer",
}

ANALYSIS_INSTRUCTIONS = {
    "executive": """
## Output Mode: EXECUTIVE

This output goes to a non-technical executive. They need to understand IMPACT, not implementation.

Rules:
- Lead with what the user will see fixed: "After this fix, X will work correctly"
- Explain WHY it was broken in plain language (one sentence)
- Use analogies for technical concepts
- NO file paths, NO line numbers, NO code in the main text
- NO "Current → Change to" blocks
- End with: Impact, Timeline estimate, Risk level (Low/Medium/High)

Format:
1. **What's wrong** — one paragraph, plain language
2. **What will change** — bullet points of user-visible changes
3. **Impact** — who is affected, how critical
4. **Risk** — Low/Medium/High with one-line justification
""",

    "manager": """
## Output Mode: MANAGER

This output goes to a technical manager. They need the overview AND the exact code
changes — managers APPROVE diffs, so a plan without diffs cannot be reviewed.

Rules:
- Explain the root cause clearly (which component, what breaks, why)
- List affected files by name with line numbers
- Include a "Changes Summary" table: File | What Changes | Why
- REQUIRED: show the actual Current → Change to diffs for every file in the plan
- Every code block must contain REAL code read from the repo — never placeholders,
  never "..." abbreviations, never prose pretending to be code
- **Diffs must be surgical**: Current / Change to blocks show ONLY the lines
  that change plus 2-3 lines of context. Hard cap: 10 lines per block.
  NEVER paste entire files, entire functions, entire EF migration
  `Up()` / `Down()` bodies, entire `migrationBuilder.Create*` blocks,
  entire ORM model definitions, entire controllers, or entire React
  components. Split multi-region changes into multiple File / Current /
  Change to hunks, one per region.
- A plan that omits diffs is considered INCOMPLETE and must be rejected
- A plan that pastes whole files masquerading as diffs is also INCOMPLETE
- End with: Dependencies, Estimated complexity

Format:
1. **Root Cause** — what broke and why (2-3 sentences)
2. **Affected Components** — which parts of the system (file + line)
3. **Changes Summary** — table of File | Change | Reason
4. **Proposed Diffs** — for each file in the summary, in the same order:
   - File: `path/file.ext` (line X)
   - Why: one-line reason for this change
   - Current: exact code block from the file
   - Change to: exact new code block
5. **Dependencies** — what else could be affected
6. **Complexity** — Simple / Medium / Complex
""",

    "developer": """
## Output Mode: DEVELOPER

This output goes to a developer. They need exact code changes to review and approve.

Rules:
- Trace the full chain: endpoint → service → helper → external call
- Show exact file paths and line numbers
- Include Current → Change to blocks with real code from the files, showing
  ONLY the changed lines plus 2-3 lines of context. Hard cap: 10 lines per
  Current / Change to block.
- NEVER paste entire functions, classes, migrations (`Up()` / `Down()`,
  `migrationBuilder.Create*`), ORM model bodies, controllers, or React
  components. If the change touches a 200-line function and you're modifying
  5 lines, the Current block is 5 lines, not 200.
- If the diff spans multiple non-contiguous regions in the same file, emit
  multiple `File: path (line X-Y) / Current / Change to` hunks. Use a
  single-line `…` to elide unchanged lines between hunks.
- Explain WHY each change is needed (not just what)
- Verify the fix doesn't break callers

Format:
1. **Root cause** — what you traced, where it breaks
2. **Explanation** — why it breaks, the data flow
3. **Changes** — for each file:
   For MODIFIED files:
   - File: path/file.ext (line X)
   - Why: reason for this change
   - Current: exact code block from the file
   - Change to: exact new code block
   For NEW files:
   - File: path/file.ext (NEW)
   - Why: reason this file is needed
   - Content: the COMPLETE file content (not just a description)
4. **Verification** — what confirms the fix is correct
""",

    "auditor": """
## Output Mode: AUDITOR

This output goes to a security/compliance auditor. They need EVERYTHING — full trace, verification, risk, and test plan.

Rules:
- Document every file read and every decision made
- Show the complete investigation trail
- Include Current → Change to blocks with full context (10+ surrounding lines)
- Assess: security impact, data integrity impact, performance impact
- Include a test plan: what to test manually and what automated tests should cover
- Flag any risks: breaking changes, edge cases, migration needs
- Note any related code that WASN'T changed but should be reviewed

Format:
1. **Investigation Trail** — every file read, every hypothesis formed and tested
2. **Root Cause Analysis** — complete chain with evidence
3. **Changes** — full diffs with extended context
4. **Security Assessment** — any security implications
5. **Test Plan** — manual test steps + suggested automated tests
6. **Risk Assessment** — breaking changes, edge cases, rollback plan
7. **Related Code** — files that should be reviewed but weren't changed
""",
}

PLAN_INSTRUCTIONS = {
    "executive": (
        "Summarize what will be done in 2-3 bullet points. Then include a "
        "'Proposed Diffs' section with the exact Current → Change to blocks "
        "for every file — approvers need to see the actual changes even when "
        "the overview is high-level."
    ),
    "manager": (
        "Show a numbered plan with file names and dependencies between steps. "
        "Then include a 'Proposed Diffs' section with the exact Current → "
        "Change to blocks for every file in the plan. Diffs are REQUIRED — a "
        "plan without them cannot be reviewed or approved."
    ),
    "developer": (
        "Show exact diffs for each file. Include Current and Change to code "
        "blocks with real code read from the repo. Explain each change."
    ),
    "auditor": (
        "Show exact diffs with extended context (10+ surrounding lines). "
        "Include test plan, risk assessment, and rollback strategy for each "
        "change."
    ),
}


def get_analysis_instructions(mode: str) -> str:
    """Get analysis prompt instructions for the given output mode."""
    return ANALYSIS_INSTRUCTIONS.get(mode, ANALYSIS_INSTRUCTIONS["developer"])


def get_plan_instructions(mode: str) -> str:
    """Get plan format instructions for the given output mode."""
    return PLAN_INSTRUCTIONS.get(mode, PLAN_INSTRUCTIONS["developer"])


def resolve_output_mode(expertise: str = "technical") -> str:
    """Map old expertise value to output mode."""
    return _EXPERTISE_MAP.get(expertise, "developer")
