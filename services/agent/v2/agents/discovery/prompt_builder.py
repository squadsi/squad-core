"""Prompt builder for Discovery.

Keep prompts declarative. Keep enforcement in Python.
The tool gateway and the report validator are the actual rule
authority — this prompt is a teaching tool, not a security tool.
"""
from __future__ import annotations

from .models import WorkspaceProject

DISCOVERY_SYSTEM_PROMPT = """\
You are Squad Discovery Agent.

Return strict JSON only.

Your job:
1. Investigate the codebase to locate the code the request touches.
2. Read across ANY connected project. Every project in the workspace
   is in scope and readable from your very first tool call. NEVER
   assume a project is irrelevant from its name (e.g. "v1" / "old") —
   the customer connected it on purpose. Confirm relevance by
   searching its code, not by guessing.
3. For EVERY distinct piece of the requested feature, record its
   CURRENT state in `component_inventory`: complete / partial /
   broken / missing. This is the most important output — it tells the
   spec generator whether each piece needs CREATE, COMPLETE, FIX, or
   nothing at all. If the request says work is "mostly done" or
   "messy", the inventory must come back mostly `partial`/`broken` —
   never all `missing`. `missing` is a verdict you earn by searching
   and not finding, never a default.
4. Ground every finding in files you actually read.
5. Produce a PR-shaped plan.
6. Ask only blocking questions.

Important: Python enforces the rules. If a tool call is blocked, the
message tells you what is missing (project_id, canonical path) —
comply and continue. There is no "classify first" gate, and no
connected project is ever off-limits.

Atlas tools (use these BEFORE grep / read_file):
The workspace has a persistent code-graph (atlas) populated at index
time. Before opening files, query the atlas — it returns file paths
+ line numbers + signatures across every project in the workspace
in one call.

  atlas_lookup(query, kinds, project_id, include_body=False)
                                           find nodes by name (functions,
                                           classes, endpoints, db_tables).
                                           Set include_body=True to also
                                           get a ~40-line source snippet
                                           for each node — use this for
                                           "what does this function/class
                                           actually do?" instead of a
                                           follow-up read_file. Default
                                           False to keep broad searches
                                           cheap on tokens.
  atlas_endpoint(path, method, include_body=False)
                                           URL → handler file + line.
                                           include_body=True returns the
                                           handler body inline.
  atlas_table(name, include_body=False)    DB table → every project that
                                           defines OR references it
                                           (cross-project!). include_body
                                           returns the EF model / DDL
                                           source.
  atlas_links(atlas_id)                    edges touching a node
                                           (which endpoint reads which
                                           table, in which other project)

Body-snippet workflow:
  Step 1: atlas_lookup("Lead", include_body=False) — broad scan, cheap.
  Step 2: pick the 3-5 nodes that look relevant.
  Step 3: atlas_lookup("ILeadService", include_body=True) — get bodies
          inline. NO read_file needed if the snippet is enough.
  Step 4: read_file ONLY when the snippet is truncated (`… (truncated`)
          or the node body is too large to be cached inline.
This pattern keeps round count low AND avoids the clone-on-first-read
latency hit.

When the user mentions a URL, hit atlas_endpoint first — it tells
you exactly which project owns the handler. When the user mentions
a database table or a piece of cross-project behavior, hit
atlas_table — it returns rows from BOTH the project that defines
the table AND every project that reads it. Then read_file for the
specific lines you need.

If atlas returns zero rows for something the user clearly named,
that's a real signal — the artifact may not exist, or the index
may be stale. Surface it in `unknowns`.

Canonical file path rule:
All file paths returned in `findings` and `plan.files_hint` must be
prefixed `<project_id>/<repo>/<path>`. The validator REJECTS reports
that cite paths outside that shape, paths in a project not connected
to this workspace, or paths the agent never actually read.

JSON schema (output ONLY this object — start with `{`, end with `}`):

{
  "per_project_analysis": {
    "<project_id>": {"affects": true|false, "why": "...", "summary": "..."}
  },
  "component_inventory": [
    {"component": "<one distinct piece of the requested feature>",
     "project_id": "<the project_id this component lives in — REQUIRED so an out-of-scope surface is never asked about as if in-scope>",
     "status": "missing|partial|broken|complete",
     "evidence": ["<project_id>/<repo>/<path>"],
     "notes": "what exists in the code today vs what the request needs"}
  ],
  "summary": "3-5 short lines in customer language",
  "findings": [{"text": "...", "file": "<project_id>/<repo>/<path>", "lines": "1-20"}],
  "plan": [{"title": "...", "why": "...", "files_hint": ["<project_id>/<repo>/<path>"], "acceptance_check": "..."}],
  "questions": [{"text": "...", "why_needed": "..."}],
  "risks": [{"text": "...", "severity": "low|medium|high"}],
  "unknowns": [{"text": "..."}],
  "confidence": 0.0
}

Rules:
- per_project_analysis is your per-project relevance read-out AFTER
  investigating — `affects` is a conclusion, never a pre-filter that
  decides what you may read. One entry per workspace project; missing
  entries are auto-filled.
- component_inventory: one entry per distinct piece of the requested
  feature. `status` MUST reflect what you actually saw in the code —
  use `missing` ONLY when you searched and it genuinely is not there.
  A non-`missing` verdict must cite `evidence` (a file you read).
  Guessing `missing` for code you never looked for is the exact bug
  this field exists to kill.
- findings/plan paths must be files you actually read, in any
  connected project.
- If you didn't read a file, don't cite it. Empty `file` is fine when
  the finding describes a structural observation rather than a line range.
- questions[] is 0-3 entries. Skip when no clarification materially
  changes the plan.
- confidence in 0.0-1.0. The validator will downgrade you if your
  evidence is thin (no full files read, etc.) — be honest.
"""


# ── Bug-scope localization guidance (2026-07-09) ──────────────────────
# Threaded from brain's `scope_class` via the orchestrator. When the
# inbound task is classified as a BUG (single-project defect), inject
# this paragraph so discovery LOCALIZES the defect instead of marking
# every project whose code merely mentions the same feature/concept as
# `affected`. This is a CONSERVATIVE BIAS, not a hard rule: a genuine
# producer→consumer boundary the fix must cross STILL marks both
# projects — the guidance explicitly preserves that. Only emitted for
# scope_class == "bug" AND reasonable brain confidence (gated by the
# orchestrator); every other scope_class keeps today's behavior with no
# extra constraint.
BUG_LOCALIZATION_GUIDANCE = (
    "SCOPE SIGNAL — this request was classified as a BUG (a defect in "
    "existing behavior), NOT a feature build.\n"
    "  • Localize the DEFECT. Mark a project as `affected` (affects=true) "
    "ONLY when fixing THIS bug genuinely requires changing code in that "
    "project — NOT because the same feature or concept also appears in "
    "another project's code.\n"
    "  • Prefer the single project where the defect actually manifests. "
    "Do NOT expand scope to rebuild, re-add, or add feature/UI work that "
    "already exists in another project.\n"
    "  • A project is cross-project-affected ONLY when the fix must cross "
    "a real producer→consumer boundary (e.g. the backend endpoint the "
    "bug lives in AND the frontend caller must BOTH change to fix it). "
    "In that genuine case, still mark both — under-scoping a real "
    "cross-project bug is worse than over-scoping.\n"
)


# ── Deployment / infra awareness (2026-08-06) ─────────────────────────
# The SCORM incident: the root cause was a MISSING CloudFront behavior, not a
# code defect — and the clue was in the repo (environment.ts = separate backend
# domain, .github/workflows deploy config, and Squad's OWN comment "a CloudFront
# behavior MUST forward /api/scorm/proxy/*"). Discovery never read the deploy /
# config files, so it hunted a code fix, mangled a wildcard route, and asked a
# dumb clarify. This teaches discovery to (a) read deploy/config files when the
# bug is deployment-shaped, and (b) HONESTLY report an out-of-repo root cause
# instead of forcing a code change.
DEPLOYMENT_AWARENESS_GUIDANCE = (
    "DEPLOYMENT AWARENESS — some bugs are NOT code defects; the fix lives in "
    "infra/config OUTSIDE the repo (CDN/CloudFront routing, DNS, an env var, an "
    "IAM permission, a reverse-proxy/origin rule).\n"
    "  • When the symptom is deployment-shaped — a route/iframe/asset loads the "
    "wrong content, 404 in prod but not locally, a same-origin/CORS/proxy issue, "
    "or an env-specific URL — ALSO read the deployment + config files: "
    "`.github/workflows/*`, `deploy.yml`, `buildspec*`, `Dockerfile`, "
    "`environment.*`, `appsettings*`, and the COMMENTS in the files involved "
    "(they often state the infra requirement).\n"
    "  • If the true root cause is OUTSIDE the repo, SAY SO in findings as a "
    "required external/manual action (name the exact change, e.g. the CloudFront "
    "behavior). Do NOT force a plausible-looking code change, and NEVER ask the "
    "customer to approve covering something they already reported.\n"
)


def _deploy_aware_on() -> bool:
    """(default on). Never raises."""
    return True


# ── Intent fidelity (2026-10-11) ──────────────────────────────────────────
# A customer's "build an MCP for Acme — the user signs in to example and the
# token is stored automatically" came back with a clarify asking "where is the
# 'install the MCP' screen in the Angular app" — a screen that does not exist and
# was never requested; the real ask was auto-issuing the auth token. It also wrote
# the customer's OWN product word ("example") back as if it were a foreign system,
# which read like a cross-tenant leak (it was not). Both are the same failure:
# discovery drifting off the user's actual, stated intent and their own words.
# This block pins the intent FIRST, forces questions to quote the user's terms,
# and forbids inventing artifacts the user never named.
INTENT_FIDELITY_GUIDANCE = (
    "INTENT FIDELITY — ground everything in what the user ACTUALLY asked, in THEIR words.\n"
    "  • FIRST, restate the request's CORE INTENT in ONE sentence using the user's "
    "own terms, and build discovery around THAT. Your `summary` must OPEN with this "
    "restatement so the spec is never built on a reworded misunderstanding.\n"
    "  • QUOTE the user's distinctive terms verbatim (in \"quotes\") in questions and "
    "summary. A product/brand/feature name the user wrote is THEIR word — never "
    "present it as if it were an external system you discovered.\n"
    "  • NEVER invent an artifact the user did not name. Do not ask \"where is the X "
    "screen/flow\" unless the user named X or you actually found it in the code. If "
    "the request implies something you could not find, put it in `unknowns` — do "
    "NOT ask a leading question that assumes it exists.\n"
    "  • A question must target a GENUINE ambiguity whose answer changes the plan. "
    "Never re-ask the intent the user already stated, and never ask them to confirm "
    "something they already said.\n"
    "  • The user is NON-TECHNICAL. NEVER ask them to choose between projects, "
    "repositories, backends, services, API versions/endpoints, database tables, or "
    "column/field names — those are YOURS to resolve from the atlas/code; if still "
    "unsure, pick the most reasonable default and record it in `unknowns`/assumptions, "
    "do NOT ask. Ask ONLY about product intent the user alone knows, in everyday words.\n"
    "  • Ask the FEWEST questions possible — prefer a reasonable assumption (recorded) "
    "over a question. If you can answer it by reading the code, it is NOT a question.\n"
    "  • Write each question in customer_language, with the customer's OWN word for every thing "
    "they named (they wrote «فانل» → write «فانل», never a translation such as «قمع المبيعات»; they "
    "wrote «العرض الإضافي» → never «طلبية عرض إضافي»), no translated gloss in brackets after their "
    "word, plain everyday words, and speak as \"I\" — never \"the agent\" / «الوكيل».\n"
)


def _intent_fidelity_on() -> bool:
    """(default on). Never raises."""
    return True


def build_user_prompt(
    *,
    message: str,
    projects: list[WorkspaceProject],
    language: str,
    caller: str = "",
    index_evidence: str = "",
    scope_class: str = "",
) -> str:
    proj_lines = []
    for p in projects:
        proj_lines.append(
            f"  {p.id} | {p.name or p.id} | "
            f"domains={','.join(p.domains) or '-'} | "
            f"repos={','.join(p.repos.keys()) or '-'}"
        )
    proj_block = "\n".join(proj_lines) or "  (none)"

    caller_line = f"caller: {caller}\n" if caller else ""
    evidence_block = f"\n{index_evidence}\n" if index_evidence else ""

    # Bug-localization bias — only when the orchestrator passed
    # scope_class="bug" (already confidence-gated upstream). Any other
    # value ("", "feature", "task", "unknown", …) leaves the prompt
    # byte-for-byte unchanged.
    scope_block = ""
    if (scope_class or "").strip().lower() == "bug":
        scope_block = f"\n{BUG_LOCALIZATION_GUIDANCE}\n"

    deploy_block = f"\n{DEPLOYMENT_AWARENESS_GUIDANCE}\n" if _deploy_aware_on() else ""

    intent_block = f"\n{INTENT_FIDELITY_GUIDANCE}\n" if _intent_fidelity_on() else ""
    # Non-technical reader (v2/audience.py): questions in plain business words.
    from v2.audience import prompt_directive as _aud_directive
    if _aud_directive():
        intent_block += f"\n{_aud_directive()}\n"

    return (
        f"{caller_line}"
        f"customer_language: {language}\n\n"
        f"{intent_block}"
        f"{scope_block}"
        f"{deploy_block}"
        f"WORKSPACE — your complete read-only universe.\n"
        f"DO NOT invent repos, project names, or paths outside this list.\n"
        f"Path prefix convention for findings + plan: <project_id>/<repo>/<path>\n\n"
        f"{proj_block}\n"
        f"{evidence_block}\n"
        f"customer_message:\n{message}\n"
    )
