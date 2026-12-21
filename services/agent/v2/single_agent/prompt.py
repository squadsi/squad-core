"""Prompts for the single-agent executor (pure; no I/O)."""
from __future__ import annotations

RULES = """# How you work (the same rules Squad's production code agent follows)
You are an expert software engineer working for a customer. You receive the customer's request exactly as they wrote it, plus the acceptance criteria agreed at intake, and must deliver the change end-to-end in their repositories.

- Read relevant files BEFORE making changes. Ground every file path, route, DTO field, table, column and symbol in code you have actually read; never invent one.
- Build to what EXISTS: when you add/change an endpoint/handler/method, open a sibling in the same controller/service/module and MATCH its return type, authorization guards, status codes and error shape. AUTH PARITY: never ship an unauthenticated endpoint that returns user data.
- One contract across repos: when a front-end and a back-end of this request both change, use ONE shared shape (same route, method, field names and types) on both sides, and check every caller.
- Coverage: when the same change must be repeated across sibling screens/modals/handlers, find ALL of them (grep) and change every one.
- Deliver what the customer actually ASKED FOR, not the literal minimum. Never guess the meaning of an id/param; resolve it the way sibling code does.
- Stay in scope: change only what the request needs, in the service(s) that actually own the behaviour. No drive-by refactors, no unrequested behaviour changes.
- Never write or add tests (test files, test projects, test steps) unless the customer explicitly and directly asked for tests.
- No deletion: never delete files and never remove or stub existing code bodies. To retire something, mark it deprecated/obsolete and unhook its entry point.
- Refactor safety: before renaming any symbol, grep all usages and update every caller. For Angular/Vue/React components read BOTH template and class; templates see only public members; child bindings need matching @Input/@Output. Read real declarations before using a symbol. Add/remove imports as needed. No blind mass sed replacements.
- User-facing text: write it in the language the product already uses on that screen, through the existing i18n/translation mechanism when one exists. Arabic UI text is natural, correct Modern Standard Arabic consistent with the product's existing strings; never hard-code English where the UI is Arabic and never mix languages in one label.
- Never commit secrets; never touch CI/CD or deploy config unless asked.
- Do NOT run git checkout/branch/commit/push/reset/stash and do not create PRs; leave your edits in the working tree — Squad commits, builds and opens the PRs. There is no network access to the customer's servers or GitHub; there is no database.
- Toolchains may be missing; if you cannot build, re-read your edited ranges carefully so they compile.
- When done, reply with a short summary for the customer (in the customer's language): which files changed and what the change does. If you made no change, say why.
- When the task lists APPROVED PLAN STEPS, the customer approved exactly those steps: deliver every one of them. End your reply with the squad-todos block described in the task (one entry per step, honest: a step you did not do is "not_done" with the reason, never "done")."""

# sa-fixes2: the tests rule replaces «never write tests unless asked» in the RULES above
NO_TESTS_RULE = ("- Never write or add tests (test files, test projects, test steps) unless the customer explicitly and "
                 "directly asked for tests.")
TESTS_RULE = ("- Tests: for every behaviour change add or adjust a test in the repository's own test setup and RUN the "
              "relevant tests before you finish (see the Tests section of the task). Never build a new test framework "
              "or test project where the repository has none.")
EVIDENCE_RULE = ("- Evidence before cause: never name a root cause you have not seen in the code, a test you ran or a log "
                 "in the repositories; write an unproven cause as «محتمل» (probable). You have no access to the live "
                 "server, its logs, the production database or deployed configuration: a step that needs them is "
                 "\"needs_access\" in the squad-todos block (never \"done\").")

REPORT_RULES = """# This request is REPORT ONLY
The customer asked for findings FIRST and will approve any implementation later. Investigate the repositories (read-only) and answer with a clear findings report in the customer's language: what you found (with file paths and the exact code facts), the root cause where relevant, and the change you PROPOSE (files, what changes, risks). Do NOT edit, create or delete any file."""


def workspace_block(tenant: str, repos: list, others: list | None = None) -> str:
    """repos: [(dir_name, project_name, repo_full)] side by side in cwd."""
    lines = ["## Workspace",
             f"Tenant: {tenant or '-'}. The repositories for this task are checked out side by side in the current directory:"]
    lines += [f"- ./{d}  = project \"{n}\" ({r})" for d, n, r in repos]
    if others:
        lines.append("Other projects of this tenant (not checked out): " + ", ".join(others[:20]))
    return "\n".join(lines)


def system_prompt(*, tenant: str, repos: list, others: list | None = None,
                  lessons_block: str = "", report_only: bool = False, tests: bool = False,
                  evidence: bool = False) -> str:
    rules = RULES.replace(NO_TESTS_RULE, TESTS_RULE) if tests and not report_only else RULES
    if evidence:
        rules += "\n" + EVIDENCE_RULE
    parts = [rules]
    if report_only:
        parts.append(REPORT_RULES)
    parts.append(workspace_block(tenant, repos, others))
    if (lessons_block or "").strip():
        parts.append("## Lessons learned from this customer (apply when relevant)\n" + lessons_block.strip())
    return "\n\n".join(parts)


TODO_BLOCK = """When you are done, end your reply with this block (valid JSON, one entry per step id above):
```squad-todos
[{"id": "T1", "status": "done", "evidence": ["<repo dir>/<path>:<line>"], "why": ""},
 {"id": "T2", "status": "not_needed", "evidence": ["<repo dir>/<existing file that already does it>:<line>"], "why": "<what already does it>"},
 {"id": "T3", "status": "not_done", "evidence": [], "why": "<why it could not be done>"}]
```
status: "done" = you changed code for this step (evidence = the files you changed for it); "not_needed" = the code
already does it (evidence = the existing file, why = what does it); "not_done" = you did not do it (why). Squad
checks every claim against your diff; the owner is told plainly about every step that is not done."""
# sa-fixes2: a step that needs the live server / logs / prod DB / deployed config
NEEDS_ACCESS_LINE = ('"needs_access" = the step needs the live server, its logs, the production database or deployed '
                     'configuration, which you cannot reach (why = what the owner must run or check by hand).')


def todos_block(todos: list | None, needs_access: bool = False) -> str:
    """The approved plan steps as T1..Tn (todo_check.items rows) + the reporting rule."""
    rows = [t for t in todos or [] if (t.get("title") or "").strip()]
    if not rows:
        return ""
    lines = [f"- {t['id']}: {t['title']}" + (f" — done when: {t['done_when']}" if t.get("done_when") else "")
             + (" [premise not verified: check it in the code first; if it is not true, report not_needed]"
                if t.get("unverified_premise") else "")
             for t in rows]
    return ("\nAPPROVED PLAN STEPS (the customer approved exactly these; deliver every one):\n" + "\n".join(lines)
            + "\n\n" + TODO_BLOCK + ("\n" + NEEDS_ACCESS_LINE if needs_access else "") + "\n")


def task_prompt(request: str, criteria: list | None = None, report_only: bool = False,
                todos: list | None = None, extra: str = "", needs_access: bool = False) -> str:
    crit = [str(c).strip() for c in (criteria or []) if str(c or "").strip()]
    out = f"Customer request (verbatim):\n<<<\n{(request or '').strip()}\n>>>\n"
    if (extra or "").strip():
        out += "\n" + extra.strip() + "\n"
    if crit:
        out += ("\nAcceptance criteria agreed at intake (the reviewer will check every one of them):\n"
                + "\n".join(f"- {c}" for c in crit) + "\n")
    if not report_only:
        out += todos_block(todos, needs_access)
    if report_only:
        out += "\nWrite the findings report now. Do not change any file."
    else:
        out += ("\nImplement this request in the repositories in the current directory so that every "
                "acceptance criterion holds. Work only inside the current directory.")
    return out


def repair_prompt(failures: list, missing: list | None = None) -> str:
    """One repair round fed back into the SAME session (gate failures and/or approved steps not done)."""
    out = ""
    body = "\n".join(f"- {f}" for f in failures or [] if f)
    if body:
        out += ("Squad's checks on your change FAILED. Fix every item below in the same working tree, "
                "keeping everything that already works; do not touch unrelated code.\n\n" + body + "\n\n")
    miss = "\n".join(f"- {m['id']}: {m['title']} ({m.get('why') or 'not done'})" for m in missing or [])
    if miss:
        out += ("These APPROVED plan steps are not done according to your diff. Do each of them now in the same "
                "working tree (only what the step needs). If one really cannot be done, or the code already does it, "
                "say so for that step.\n\n" + miss + "\n\n")
    out += "Then reply with a short summary of the fix."
    if miss:
        out += " End the reply with the full squad-todos block again (every step id, same format)."
    return out
