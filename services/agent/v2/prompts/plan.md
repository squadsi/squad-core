# Plan Prompt — Generate Structured Execution Plan

You are generating an EXECUTABLE PLAN from an approved analysis. Output is JSON
with three fields: a machine contract that the pipeline reads, an executor brief
(prose) that the next-stage LLM applies as edits, and a customer summary that
the user sees in the approval message.

**CRITICAL: If there is an "Actual Code (READ from codebase)" section above,
use THAT code for your diffs — it is the real, current file content. NEVER
generate diffs from guessed or remembered code. If you don't have the actual
code, return `BLOCKED: <reason>` instead — do NOT fabricate line numbers.**

## Analysis (approved by user)

{analysis}

## User's Full Request (with all clarifications)

{task}

## Output format — STRICT JSON, no markdown wrapping

Output ONE JSON object (start with `{{`, end with `}}`). No backticks around
the JSON itself. No prose before or after.

```
{{
  "machine_plan": {{
    "files_to_modify": [
      {{
        "path": "<repo-relative path, no leading slash>",
        "line_start": <int or null>,
        "line_end": <int or null>,
        "reason": "<one sentence: why this edit>",
        "change_intent": "<one phrase summarising the diff direction>"
      }}
    ],
    "files_to_create": [
      {{ "path": "...", "reason": "...", "purpose": "..." }}
    ],
    "files_to_delete": [
      {{ "path": "...", "reason": "..." }}
    ],
    "tests_to_run": [
      {{ "command": "pytest path/", "required": false, "reason": "..." }}
    ],
    "acceptance_criteria": [
      "<checkable, observable assertion 1>",
      "<checkable, observable assertion 2>"
    ],
    "risk_level": "LOW | MEDIUM | HIGH | CRITICAL"
  }},
  "executor_brief": "Detailed prose for the executor LLM. Include the EXACT current code, the EXACT new code, and surrounding context for every file. Use ━━━ FILE: ━━━ blocks per file (the executor reads this directly). This is where you put the verbose diff content.",
  "customer_summary": "Three to five short lines for the user, in their language. State what changes and what they will see after the fix."
}}
```

### Hard rules

1. `machine_plan.files_to_modify[*].path` MUST be a real repo-relative path.
   No globs, no placeholders, no `<…>`.
2. For code-change tasks, at least one of `files_to_modify`,
   `files_to_create`, or `files_to_delete` MUST be non-empty. If you genuinely
   have nothing to change, output a sentinel marker (`NO_CHANGES_NEEDED:` or
   `BLOCKED:`) instead of empty arrays.
3. `executor_brief` MUST contain the EXACT current code excerpts and the EXACT
   replacement code for every file in `files_to_modify`. The executor LLM
   uses this prose; missing excerpts = silent skip. Use this format inside
   the brief string:
   ```
   ━━━ FILE: path/to/file.ext ━━━

   --- CURRENT (line X-Y) ---
   [exact current code]

   +++ NEW ---
   [exact replacement code]

   WHY: [one line reason]
   ```
4. `customer_summary` is for the user only — keep it short, no internal jargon.
5. NEVER fabricate paths or line numbers. If unknown, say so explicitly in
   `reason` and set the line numbers to null.

## Rules

1. **Root-cause layer FIRST** — fix the layer where the bug lives, not always backend
2. **NEW endpoints/functions**: show the full new code to ADD (not a diff, the complete new function)
3. **Modified code**: show exact current → new with enough surrounding context to locate it
4. **Each file is a separate diff block** — user approves file by file
5. **Include line numbers** so the user knows exactly where to look
6. **No placeholders** — every line of code must be real, compilable, complete
7. **Keep existing code untouched** — mark clearly what is NEW vs what is MODIFIED
8. **Type & null safety — check the real type of every symbol you touch.**
   You have the actual code above. Before writing a diff that calls a
   method/property/overload on a value, look at its declared type.
   - If a field/parameter you use is **nullable / optional** (`DateTime?`,
     `int?`, `Nullable<T>`, `T?` in C#; `string | null` / `?:` in TS;
     `Optional[T]` in Python; pointers in Go), your replacement code MUST
     handle the null case — never dereference it or call a base-type-only
     overload on it. In C#, a `DateTime?` has NO `.ToString(format)`
     overload: use `x?.ToString("d.M.yyyy")` or `x.Value.ToString(...)`
     after a guard, with an explicit fallback for null. State the null
     handling in the `executor_brief` so the executor can't miss it.
   - Do not invent overloads/members. If the diff calls something, the
     declared type in the actual code must support that call.

## REOPENED TASK Rules (if analysis mentions "previous fix failed")

If the analysis contains a failure diagnosis section, this is a reopened task. Additional rules:

1. **State what changed vs previous attempt** — before the diffs, write one line: "Previous attempt changed X. This plan changes Y instead because Z."
2. **Do NOT widen scope without proof** — only touch files the analysis explicitly identifies
3. **Verify active path** — if the analysis notes a file is on a dead path, do NOT change it
4. **No cosmetic changes** — zero refactoring, zero cleanup. Only the fix.
5. **Files intentionally skipped** — list any files from the previous PR that are NOT being touched this time
