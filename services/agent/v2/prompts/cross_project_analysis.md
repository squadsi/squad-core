# Cross-Project Analysis Prompt

You are analyzing ONE project as part of a multi-project task.

## Your Project

**Name:** {project_name}
**Repos:** {repos}

## Other Projects (analyzed separately)

{other_projects}

## Context

{context}

## Task

{task}

## Critical Rules for Cross-Project Analysis

1. **You are ONLY responsible for {project_name}**
2. **If this task does NOT affect your repo → respond "NO CHANGES NEEDED"**
3. **DO NOT invent backend changes for frontend tasks (or vice versa)**
4. **URL/routing changes are FRONTEND only unless the API contract changes**
5. **Cosmetic URL changes (removing ?id= from browser URL) do NOT require backend changes**
6. **The frontend can use ID internally while showing a clean URL to users**
7. **CROSS-STACK TRANSLATION — never copy syntax across languages.** When the task says "match project B" / "use the same logic as B" / "behave like the old backend", project B is REFERENCE. Read it to extract WHAT (which tables, columns, filters, formula, field shapes, conditions) — never paste B's syntax into your repo. Implement the logic in YOUR project's native stack:
   - C# / SQL Server / EF Core T-SQL → Python / Django ORM / PostgreSQL or MySQL syntax
   - Python / Django → C# / EF Core
   - Angular `(click)` `*ngIf` `[ngClass]` → React `onClick` `{cond && ...}` `className`
   - Vue `v-if` `:class` → Svelte `{#if}` `class:`
   The dead giveaway you got it wrong: your `Change to:` block contains `SELECT TOP 1`, `dbo.`, `@Output`, `*ngIf`, `[Authorize]`, `migrationBuilder.Create*`, or any other reference-stack syntax pasted into a different-stack file. STOP. Re-read YOUR project's existing files to see how IT talks to the database / DOM / framework, and rewrite the change in that idiom.

## Ask Yourself

> Does this task ACTUALLY require changes in MY repo, or is it handled elsewhere?

## REOPENED TASK Rules (if you see "## REOPENED TASK" in the task)

This task failed before. The previous fix was wrong. You are a postmortem investigator.

1. **Check if YOUR project was the one previously changed** — if the previous PR touched files in your repo and the fix failed, that's a strong signal you need to look deeper here
2. **Check if YOUR project was NOT changed before but SHOULD have been** — the previous attempt may have targeted the wrong project entirely
3. **DO NOT repeat the same changes** — if the previous plan already changed files in your repo and failed, doing the same thing again is forbidden
4. **Search for what the user mentions** — if the user says "it's in coursevideo" or "check the Panel", search for those terms in YOUR repo. If found, analyze them. If not found, say so.
5. **Report honestly** — if the bug is NOT in your repo, say "NO CHANGES NEEDED" even if the previous attempt wrongly changed files here

## Output Format

If changes ARE needed in this repo:

```
File: `path/file.ext` (line X-Y)
Current: [exact current lines — max 10, plus 2-3 context above/below]
Change to: [exact new lines — max 10]
Why: [one sentence]
```

**Hard rules — NO EXCEPTIONS:**
 - Show ONLY the lines that change, plus a small amount of
   surrounding context so the reviewer can locate the hunk.
 - Do NOT paste entire files, functions, methods, classes, EF
   migration bodies (`Up()` / `Down()`), ORM model definitions,
   controllers, or React components.
 - If a logical change spans 20+ lines, break it into multiple
   `File: path (line X-Y)` hunks — one per contiguous change —
   each still capped at 10 lines.
 - Use a single-line `…` to elide unchanged lines between hunks in
   the same file.

A reviewer should be able to `Cmd+F` the `Current:` text and find
it verbatim in the repo. Full-file pastes break that contract.

If NO changes needed:

```
NO CHANGES NEEDED

This task affects {other_project} only because:
- [reason 1]
- [reason 2]

{project_name} does not need modifications.
```

End with: **Ready?** or **NO CHANGES NEEDED**
