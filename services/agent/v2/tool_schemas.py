"""Tool schemas for forcing structured stage outputs.

Per the 2026-05-24 expert discussion: instead of the current
"prompt for JSON → parse + chain-walk on bad shape" pattern, define
the output as a real tool the LLM can call. The provider validates
the JSON shape server-side (when forced via tool_choice) or at
minimum recognizes the schema as the canonical termination call
(when offered as one of many tools with tool_choice="auto").

Phase 1 — Option A from the design review (soft enforcement):
  - Add `submit_plan` as an *available* tool with strict schema
  - Don't force tool_choice — DeepSeek + Kimi + GLM-4.6 reject forced
    tool_choice in thinking mode (verified live 2026-05-24)
  - Prompt strongly instructs the model to call it when ready
  - Parser fallback from commit 5333f0c remains the safety net

The SUBMIT_PLAN_SCHEMA dict here mirrors `machine_plan` in the
existing planner prompt (spec_pipeline.py:1993-2021) verbatim so
downstream code (`_extract_plan_file_paths`, `_empty_machine_plan`,
the executor's task_text assembly) accepts the reconstructed plan
without any change.

Field-for-field correspondence to the prompt:

  machine_plan.files_to_modify[*]:
    - path           (required) — repo-relative, no globs
    - line_start     (int|null)
    - line_end       (int|null)
    - reason         (one sentence)
    - change_intent  (one phrase)
  machine_plan.files_to_create[*]:    path, reason, purpose
  machine_plan.files_to_delete[*]:    path, reason
  machine_plan.tests_to_run[*]:       command, required, reason
  machine_plan.acceptance_criteria:   list[str]
  machine_plan.risk_level:            'LOW' | 'MEDIUM' | 'HIGH' | 'CRITICAL'
  executor_brief:                     str (━━━ FILE: blocks)
  customer_summary:                   str (3-5 short lines, user's language)
"""
from __future__ import annotations

import copy
from typing import Any

# Reusable atoms — keep at module scope so callers can introspect.
_FILE_MODIFY_ITEM = {
    "type": "object",
    "required": ["path", "reason"],
    "properties": {
        "path": {
            "type": "string",
            "description": "Repo-relative path. No globs, no placeholders, no leading slash.",
        },
        "line_start": {
            "type": ["integer", "null"],
            "description": "First line of the edit. null when unknown.",
        },
        "line_end": {
            "type": ["integer", "null"],
            "description": "Last line of the edit. null when unknown.",
        },
        "reason": {
            "type": "string",
            "description": "One sentence explaining WHY this file changes.",
        },
        "change_intent": {
            "type": "string",
            "description": "One phrase describing the change (e.g., 'add opt-in section', 'fix null-check').",
        },
    },
}

_FILE_CREATE_ITEM = {
    "type": "object",
    "required": ["path", "reason"],
    "properties": {
        "path": {"type": "string"},
        "reason": {"type": "string"},
        "purpose": {"type": "string"},
    },
}

_FILE_DELETE_ITEM = {
    "type": "object",
    "required": ["path", "reason"],
    "properties": {
        "path": {"type": "string"},
        "reason": {"type": "string"},
    },
}

_TEST_ITEM = {
    "type": "object",
    "required": ["command"],
    "properties": {
        "command": {"type": "string", "description": "Shell command to run."},
        "required": {"type": "boolean", "description": "true = fail the build if this test fails."},
        "reason": {"type": "string"},
    },
}


# The OpenAI/litellm-shape tool definition. Pass this in `tools=[...]`
# on the planner's litellm.completion call.
SUBMIT_PLAN_TOOL: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "submit_plan",
        "description": (
            "Submit the milestone plan. Call this EXACTLY ONCE when "
            "your planning is complete. The pipeline reads "
            "machine_plan.files_to_modify[*].path directly. The "
            "executor consumes executor_brief to apply the diffs. The "
            "customer sees customer_summary. Do not output any prose "
            "after calling this — the call is the answer."
        ),
        "parameters": {
            "type": "object",
            "required": ["machine_plan", "executor_brief", "customer_summary"],
            "properties": {
                "machine_plan": {
                    "type": "object",
                    "required": ["files_to_modify"],
                    "properties": {
                        "files_to_modify": {
                            "type": "array",
                            "description": (
                                "Files this milestone will edit. For "
                                "code-change tasks at least one of "
                                "files_to_modify/create/delete MUST be non-empty."
                            ),
                            "items": _FILE_MODIFY_ITEM,
                        },
                        "files_to_create": {
                            "type": "array",
                            "items": _FILE_CREATE_ITEM,
                        },
                        "files_to_delete": {
                            "type": "array",
                            "items": _FILE_DELETE_ITEM,
                        },
                        "tests_to_run": {
                            "type": "array",
                            "items": _TEST_ITEM,
                        },
                        "acceptance_criteria": {
                            "type": "array",
                            "items": {"type": "string"},
                            "description": "Checkable observations that confirm the change works.",
                        },
                        "risk_level": {
                            "type": "string",
                            "enum": ["LOW", "MEDIUM", "HIGH", "CRITICAL"],
                            "description": "Highest applicable risk level for the change.",
                        },
                        "contract_bindings": {
                            "type": "array",
                            "description": (
                                "REQUIRED when the CONTRACTS block gave you any "
                                "cross-repo contract: one entry per contract you "
                                "are party to, echoing the contract EXACTLY (copy "
                                "method/path/fields from the compiled contract, "
                                "do not adapt them to existing code). The pipeline "
                                "checks this against the compiled contract before "
                                "execution and re-plans on any drift."
                            ),
                            "items": {
                                "type": "object",
                                "required": ["contract_id", "role", "method", "path"],
                                "properties": {
                                    "contract_id": {"type": "string"},
                                    "role": {"type": "string",
                                             "enum": ["producer", "consumer"]},
                                    "method": {"type": "string"},
                                    "path": {"type": "string"},
                                    "fingerprint": {
                                        "type": "string",
                                        "description": (
                                            "Copy the CONTRACT FINGERPRINT value "
                                            "verbatim from the compiled contract "
                                            "block."),
                                    },
                                    "request_fields": {
                                        "type": "array", "items": {"type": "string"}},
                                    "response_fields": {
                                        "type": "array", "items": {"type": "string"}},
                                },
                            },
                        },
                    },
                },
                "executor_brief": {
                    "type": "string",
                    "description": (
                        "Detailed prose for the executor LLM. Include "
                        "EXACT current code and EXACT replacement code "
                        "per file using `━━━ FILE: <path> ━━━` blocks "
                        "with `--- CURRENT (line X-Y) ---` and "
                        "`+++ NEW ---` sub-headers. The executor "
                        "applies edits from this prose."
                    ),
                },
                "customer_summary": {
                    "type": "string",
                    "description": (
                        "3-5 short lines for the customer, in their "
                        "language. State what changes and what they "
                        "will see after the fix."
                    ),
                },
            },
        },
    },
}


def reconstruct_plan_json(submit_plan_args: dict[str, Any]) -> str:
    """Turn the captured submit_plan arguments into the JSON-string
    shape downstream pipeline code accepts (the same shape the planner
    would have produced as raw text).

    Why this exists: the rest of the pipeline reads `result.analysis`
    as a JSON string (`_parse_plan_json`, `_extract_plan_file_paths`,
    `_empty_machine_plan`, executor's `_parse_plan_json` etc.). Tool
    args arrive as a parsed dict. Re-serializing means zero downstream
    code changes — drop-in for the prompt+parse path.

    Best-effort: caller is responsible for handling None/empty (means
    submit_plan was never called and the engine fell back to text).
    """
    import json as _json
    # Pass through unchanged so the prompt's documented field semantics
    # apply exactly. ensure_ascii=False preserves Arabic / non-Latin
    # text in customer_summary verbatim.
    return _json.dumps(submit_plan_args or {}, ensure_ascii=False, indent=2)


# ────────────────────────────────────────────────────────────────────
# submit_spec — MVP shape (Phase 1 spec_gen migration, 2026-05-25)
# ────────────────────────────────────────────────────────────────────
#
# Intentionally minimal. The downstream validator
# (v2/agents/spec_generator.py:_validate_spec_json) back-fills:
#   - `projects` dict from each todo's edit_project_ids[]
#   - per-todo `title` (defaults to description[:80])
#   - per-todo `risk` (defaults to 'medium')
#   - per-todo `todo_type`, `reference_goal`, `sequence_notes` (optional)
#   - `per_project_analysis` (legacy) from projects (for back-compat)
#
# So the MVP schema only forces what the validator GENUINELY refuses
# to back-fill: intent + todos[].description + todos[].edit_project_ids.
# `todo_type` and `title` are exposed as optional schema fields because
# they have high downstream value (todo_type drives the no-deletion +
# research-only classifiers; title appears in customer messages).
#
# This is Option A from the 2026-05-24 design review — keep the schema
# small to avoid the "deeply nested schema rejected by reasoning models"
# class of failures the planner schema work surfaced. If a model under-
# fills, the validator back-fills; the customer still gets a complete
# spec.
SUBMIT_SPEC_TOOL: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "submit_spec",
        "description": (
            "Submit the structured spec. Call this EXACTLY ONCE when "
            "you have a complete spec. The pipeline reads "
            "todos[*].description + todos[*].edit_project_ids directly. "
            "Do not output any prose after calling this — the call is "
            "the answer."
        ),
        "parameters": {
            "type": "object",
            # 2026-06-10 (over-forcing audit F1): `confidence` promoted to
            # required. Pre-fix it was optional AND its description
            # threatened "values < 0.75 trigger a clarification retry, so
            # do NOT default to 0 ... you should report ≥ 0.75" — telling
            # the model the consequence of honesty and how to dodge it.
            # Confidence became a compliance token; the clarification gate
            # could never fire; ambiguous requests sailed through as
            # confident specs and died expensively at planning instead of
            # cheaply at intake.
            "required": ["intent", "todos", "confidence"],
            "properties": {
                "intent": {
                    "type": "string",
                    "description": (
                        "One sentence describing what the customer "
                        "asked for. Use the customer's own language "
                        "verbatim where possible — this becomes the "
                        "spec's stable header."
                    ),
                },
                "scope_hint": {
                    "type": "string",
                    "enum": ["single_project", "multi_project", "unknown"],
                    "description": "Coarse scope classification.",
                },
                "confidence": {
                    "type": "number",
                    "description": (
                        "0.0 to 1.0. Your HONEST estimate of how well you "
                        "understand the request given the projects + atlas "
                        "summaries + vibe shown above. Calibration guide: "
                        "0.9+ = request names the artifact and the change "
                        "unambiguously; 0.75-0.9 = solid understanding with "
                        "minor assumptions stated in `reasoning`; below "
                        "0.75 = real ambiguity — the customer gets asked "
                        "ONE clarifying question, which is a GOOD outcome "
                        "for an ambiguous request, NOT a failure. Do not "
                        "inflate to avoid the question; a wrong confident "
                        "spec costs the customer far more than a question."
                    ),
                },
                "reasoning": {
                    "type": "string",
                    "description": (
                        "If confidence < 0.75, ONE specific clarifying "
                        "question for the customer that would unblock you. "
                        "Otherwise leave empty."
                    ),
                },
                "acceptance_criteria": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": (
                        "Customer-facing checkable observations. Keep "
                        "to 2-5 items."
                    ),
                },
                "coverage": {
                    "type": "array",
                    "description": (
                        "LEGACY mapping: leave empty when your todos carry "
                        "`covers`. When a DISCOVERY COMPONENT INVENTORY is "
                        "listed in your context, set each todo's `covers` to "
                        "the inventory ids it delivers instead; the pipeline "
                        "derives these rows from `covers`. Either way the "
                        "validator rejects the spec when any partial/missing/"
                        "broken inventory item is left uncovered. This "
                        "prevents the 'aggressive same-project merge' failure "
                        "where 8 inventory items collapse into 4 todos."
                    ),
                    "items": {
                        "type": "object",
                        "required": ["component", "status"],
                        "properties": {
                            "component": {
                                "type": "string",
                                "description": (
                                    "Component name copied EXACTLY from "
                                    "the discovery component_inventory."
                                ),
                            },
                            "status": {
                                "type": "string",
                                "enum": ["partial", "missing", "broken",
                                         "complete"],
                                "description": (
                                    "Copied from inventory[i].status. "
                                    "partial/missing/broken REQUIRE "
                                    "addressed_by_todo; complete REQUIRES "
                                    "skip_reason instead."
                                ),
                            },
                            "addressed_by_todo_id": {
                                "type": "string",
                                "description": (
                                    "PREFERRED: the stable `id` of the todo "
                                    "(from todos[].id) that addresses this "
                                    "component. Typo-proof. Use this when you "
                                    "gave the todo an id."
                                ),
                            },
                            "addressed_by_todo": {
                                "type": "string",
                                "description": (
                                    "Title of the todo addressing this "
                                    "component. Fallback when no todo id was "
                                    "given — matched on exact title."
                                ),
                            },
                            "skip_reason": {
                                "type": "string",
                                "description": (
                                    "Short prose explaining why this "
                                    "component needs no todo. Only valid "
                                    "when status == 'complete'."
                                ),
                            },
                        },
                    },
                },
                "todos": {
                    "type": "array",
                    "description": (
                        "At least one todo. Each must have a description "
                        "and at least one edit_project_id. Research-only "
                        "todos (no edit_project_ids that match a known "
                        "project) will be silently dropped downstream."
                    ),
                    "items": {
                        "type": "object",
                        "required": ["description", "edit_project_ids"],
                        "properties": {
                            "id": {
                                "type": "string",
                                "description": (
                                    "OPTIONAL stable snake_case id for this "
                                    "todo (e.g. complete_opt_in_basic). If you "
                                    "give one, coverage.addressed_by_todo_id "
                                    "and contracts can reference it. If you "
                                    "omit it, the pipeline assigns one — never "
                                    "fabricate or guess."
                                ),
                            },
                            "title": {
                                "type": "string",
                                "description": "One-phrase headline (≤80 chars).",
                            },
                            "description": {
                                "type": "string",
                                "description": (
                                    "One paragraph in the customer's "
                                    "language describing what changes."
                                ),
                            },
                            "edit_project_ids": {
                                "type": "array",
                                "items": {"type": "string"},
                                "description": (
                                    "project_id list of projects whose "
                                    "files will be modified. MUST contain "
                                    "at least one ID from the provided "
                                    "project list."
                                ),
                            },
                            "todo_type": {
                                "type": "string",
                                "enum": [
                                    "code_change", "verification",
                                    "migration", "contract_update",
                                    "config_change", "test_update",
                                ],
                                "description": (
                                    "Drives downstream classifiers. "
                                    "code_change for most feature/bug work."
                                ),
                            },
                            "acceptance": {
                                "type": "string",
                                "description": (
                                    "What 'done' looks like for THIS todo, "
                                    "in customer-facing language."
                                ),
                            },
                            "covers": {
                                "type": "array",
                                "items": {"type": "string"},
                                "description": (
                                    "Inventory ids (e.g. inv_001) from the "
                                    "DISCOVERY COMPONENT INVENTORY that this "
                                    "todo delivers. One todo may cover several "
                                    "ids; every partial/broken/missing id must "
                                    "appear in at least one todo's covers. Use "
                                    "only listed ids; empty when no inventory "
                                    "was listed."
                                ),
                            },
                        },
                    },
                },
                # ── Phase 1 cross-todo contract enforcement ──
                # When two or more todos span DIFFERENT projects AND the
                # work crosses a network/API boundary between them, the
                # model MUST emit a contracts array describing every
                # endpoint that crosses todo boundaries. The pipeline
                # uses this to:
                #   (a) drive contract-aware PARALLEL execution —
                #       producer and consumer todos run AT THE SAME TIME,
                #       each coding against the locked contract. They do
                #       NOT wait on each other merely because a contract
                #       exists; that's the whole point of locking it. Use
                #       dag[] only for a REAL ordering dependency a
                #       contract can't express (migration before read).
                #   (b) enforce per-todo AST-level contract conformance
                #       at commit time (executor refuses non-conforming
                #       diffs)
                #   (c) cross-verify at finalize that producer's actual
                #       endpoint matches consumer's actual call — finalize
                #       blocks the merge if they diverge
                # See v2/contracts/ for the full schema.
                "contracts": {
                    "type": "array",
                    "description": (
                        "Cross-todo interface contracts. REQUIRED whenever "
                        "todos span different projects and one todo "
                        "implements an endpoint another todo calls. Empty "
                        "array is fine for single-project specs."
                    ),
                    "items": {
                        "type": "object",
                        "required": [
                            "id", "endpoint", "producer", "consumers",
                        ],
                        "properties": {
                            "id": {
                                "type": "string",
                                "description": (
                                    "Unique snake_case identifier "
                                    "(alphanumeric + underscore/hyphen). "
                                    "Used in audit logs + customer-facing "
                                    "divergence reports."
                                ),
                            },
                            "transport": {
                                "type": "string",
                                "enum": ["http"],
                                "description": (
                                    "Wire transport. Currently HTTP only; "
                                    "grpc/graphql/queue come later."
                                ),
                            },
                            # ── Contract v2 optional fields (2026-06-11) ──
                            # All OPTIONAL — required[] stays [id, endpoint,
                            # producer, consumers] so the LLM is never forced
                            # to emit richer structure (zero-rejected-calls
                            # rule). Fill them when known; the validator
                            # accepts the narrow shape unchanged.
                            # ── #3 Phase-1 lock (2026-06-11) ──
                            # The validator ALREADY supports the full
                            # type set (http_api/frontend_service/
                            # shared_dto/database_schema/event/...) and
                            # exempts non-HTTP types from the endpoint
                            # requirement. But the non-HTTP boundary
                            # SHAPES (table/columns, event payload,
                            # export signature) aren't wired into the AST
                            # verifiers yet, so we don't OFFER them at the
                            # emitter. Keep the hammer small: http_api
                            # only until each non-HTTP type has its own
                            # required boundary shape + verifier. Widening
                            # this enum is the only change needed to
                            # un-gate them — the validator won't need to.
                            "type": {
                                "type": "string",
                                "enum": ["http_api"],
                                "description": (
                                    "Contract surface. Phase 1: http_api "
                                    "only (HTTP endpoint a producer "
                                    "implements and a consumer calls)."
                                ),
                            },
                            "version": {
                                "type": "integer",
                                "description": "Starts at 1; bump on change.",
                            },
                            "status": {
                                "type": "string",
                                "enum": [
                                    "proposed", "locked", "changed",
                                    "deprecated",
                                ],
                                "description": (
                                    "Lifecycle. Emit `proposed` while "
                                    "drafting; the spec sets it to `locked` "
                                    "when final. Executor only builds against "
                                    "locked contracts."
                                ),
                            },
                            "boundary": {
                                "type": "object",
                                "description": (
                                    "Richer alternative to `endpoint` for "
                                    "http-ish contracts. If present, its "
                                    "method+path are used. Adds path_params, "
                                    "query_params, headers, and auth "
                                    "{required, roles[]}."
                                ),
                                "properties": {
                                    "method": {
                                        "type": "string",
                                        "enum": [
                                            "GET", "POST", "PUT", "PATCH",
                                            "DELETE", "HEAD", "OPTIONS",
                                        ],
                                    },
                                    "path": {"type": "string"},
                                    "path_params": {"type": "object"},
                                    "query_params": {"type": "object"},
                                    "headers": {"type": "object"},
                                    "auth": {
                                        "type": "object",
                                        "properties": {
                                            "required": {"type": "boolean"},
                                            "roles": {
                                                "type": "array",
                                                "items": {"type": "string"},
                                            },
                                        },
                                    },
                                },
                            },
                            "names": {
                                "type": "object",
                                "description": (
                                    "Agreed names so parallel producer/"
                                    "consumer todos don't diverge: "
                                    "backend_controller, backend_action, "
                                    "backend_request_dto, backend_response_dto, "
                                    "frontend_service, frontend_method, "
                                    "frontend_request_type, "
                                    "frontend_response_type, route_constant. "
                                    "All optional; fill what's known. If the "
                                    "codebase already has a convention, follow "
                                    "it — never invent alternatives."
                                ),
                            },
                            "schema": {
                                "type": "object",
                                "description": (
                                    "Nested shape block: request_body, "
                                    "success {status, body}, and errors[] "
                                    "{status, code, body}. JSON shapes may use "
                                    "additionalProperties, minLength, "
                                    "maxLength, minItems, and nullable via "
                                    "[\"string\", \"null\"]. When present, "
                                    "this supersedes the top-level "
                                    "request_body/response_body."
                                ),
                            },
                            "behavior": {
                                "type": "object",
                                "description": (
                                    "Optional semantics: idempotency, "
                                    "pagination, sorting, filtering, "
                                    "side_effects[]."
                                ),
                            },
                            "verification": {
                                "type": "object",
                                "description": (
                                    "Free-text obligations (audit + planner "
                                    "guidance, NOT executed): producer_must[], "
                                    "consumers_must[], forbidden[]."
                                ),
                            },
                            "endpoint": {
                                "type": "object",
                                "required": ["method", "path"],
                                "properties": {
                                    "method": {
                                        "type": "string",
                                        "enum": [
                                            "GET", "POST", "PUT", "PATCH",
                                            "DELETE", "HEAD", "OPTIONS",
                                        ],
                                    },
                                    "path": {
                                        "type": "string",
                                        "description": (
                                            "Path template with {name} "
                                            "for params. Example: "
                                            "/v1/users/{id}. NO colons, "
                                            "NO wildcards."
                                        ),
                                    },
                                },
                            },
                            "request_body": {
                                "type": "object",
                                "description": (
                                    "JSON shape of the request body. "
                                    "Subset of JSON Schema: type (object/"
                                    "array/string/number/integer/boolean/"
                                    "any), required[], properties{}, "
                                    "items, enum[], format."
                                ),
                            },
                            "response_status": {
                                "type": "integer",
                                "description": (
                                    "Expected success HTTP status. "
                                    "200/201/204 most common."
                                ),
                            },
                            "response_body": {
                                "type": "object",
                                "description": (
                                    "JSON shape of the success response."
                                ),
                            },
                            "error_statuses": {
                                "type": "array",
                                "items": {"type": "integer"},
                                "description": (
                                    "Expected error status codes (4xx/5xx). "
                                    "Used for consumer-side error handling "
                                    "verification."
                                ),
                            },
                            "producer": {
                                "type": "object",
                                "required": ["project_id", "todo_idx"],
                                "properties": {
                                    "project_id": {"type": "string"},
                                    "todo_idx": {
                                        "type": "integer",
                                        "description": (
                                            "0-based index into the todos "
                                            "array — which todo IMPLEMENTS "
                                            "this endpoint."
                                        ),
                                    },
                                },
                            },
                            "consumers": {
                                "type": "array",
                                "description": (
                                    "Todos that CALL this endpoint. At "
                                    "least one required (a contract with "
                                    "no consumer is unenforceable)."
                                ),
                                "items": {
                                    "type": "object",
                                    "required": ["project_id", "todo_idx"],
                                    "properties": {
                                        "project_id": {"type": "string"},
                                        "todo_idx": {"type": "integer"},
                                    },
                                },
                            },
                            "notes": {
                                "type": "string",
                                "description": (
                                    "Optional human-readable rationale. "
                                    "Never enforced — for audit only."
                                ),
                            },
                        },
                    },
                },
                "dag": {
                    "type": "array",
                    "description": (
                        "Optional explicit todo dependencies — escape "
                        "hatch for ordering that's NOT implied by "
                        "contracts or shared projects (e.g. a database "
                        "migration that other todos depend on but never "
                        "call). Each entry forces `dependent` to wait "
                        "for `prerequisite` to commit."
                    ),
                    "items": {
                        "type": "object",
                        "required": ["prerequisite", "dependent"],
                        "properties": {
                            "prerequisite": {
                                "type": "integer",
                                "description": (
                                    "todo_idx that must commit first."
                                ),
                            },
                            "dependent": {
                                "type": "integer",
                                "description": (
                                    "todo_idx that waits."
                                ),
                            },
                            "reason": {
                                "type": "string",
                                "description": (
                                    "One-line rationale for the audit log."
                                ),
                            },
                        },
                    },
                },
            },
        },
    },
}


def submit_spec_tool_for_inventory(inventory_ids: list[str]) -> dict[str, Any]:
    """SUBMIT_SPEC_TOOL with `todos[].covers` restricted to this session's system-owned inventory
    ids (coverage_graph, 2026-09-15). A deep copy: the module-level schema is never mutated. No
    ids → a plain copy in which covers stays a free string list."""
    from v2.orchestration.criteria_match import patch_ac_schema  # noqa: PLC0415 — coverage-map-repair
    tool = __import__("v2.spec_declined", fromlist=["_"]).add_declined(patch_ac_schema(copy.deepcopy(SUBMIT_SPEC_TOOL)))
    ids = [i for i in dict.fromkeys(inventory_ids or []) if isinstance(i, str) and i]
    if ids:
        props = tool["function"]["parameters"]["properties"]["todos"]["items"]["properties"]
        props["covers"]["items"]["enum"] = ids
    return tool


def reconstruct_spec_json(submit_spec_args: dict[str, Any]) -> dict[str, Any]:
    """Return the captured submit_spec args as a plain dict (the same
    shape the existing `_validate_spec_json` already accepts).

    Unlike `reconstruct_plan_json` (which returns a JSON STRING because
    the planner's downstream `_parse_plan_json` re-parses), the spec
    generator's downstream code consumes a parsed dict directly
    (`result['parsed']` from `_llm_structured_call`). So we return the
    dict as-is — caller can drop it into `result['parsed']` and the
    existing validator + back-fill pipeline runs unchanged.

    Best-effort: caller is responsible for checking the args dict is
    non-empty before calling this (empty means submit_spec wasn't
    called; the legacy prose-JSON path applies).
    """
    return dict(submit_spec_args or {})


def submit_spec_tool_enabled() -> bool:
    """Master kill switch for the spec_gen submit_spec tool. Default
    OFF until Phase 4 live-tests confirm Sonnet (the spec_gen primary)
    handles the schema cleanly across the actual prompt + chain
    fallbacks (GLM-5.1, DeepSeek-v4-pro).

    Independent from `SQ_PLANNER_SUBMIT_PLAN_TOOL` — they roll out on
    their own canary schedules.
    """
    # R3 (2026-06-18): default flipped to ON (proven in prod, durable default).
    import os
    return os.getenv("SQ_SPEC_GEN_SUBMIT_TOOL", "true").strip().lower() in {
        "1", "true", "yes", "on",
    }


def build_submit_spec_tool(capture: dict[str, Any]):
    """Return a LangChain StructuredTool for `submit_spec` whose
    invocation writes parsed args into `capture` (in-place).

    Same closure pattern as `build_submit_plan_tool`. Returns None
    when langchain isn't importable (tests can run without it).

    Schema deliberately leaves OPTIONAL fields as Optional[str] /
    Optional[list[str]] to mirror the validator's back-fill tolerance.
    Required fields enforced via Pydantic: intent + todos +
    todo.description + todo.edit_project_ids.
    """
    try:
        from langchain_core.tools import StructuredTool  # noqa: PLC0415
        from pydantic import BaseModel, Field  # noqa: PLC0415
    except Exception:
        return None

    # ── 2026-06-11 parity fix ─────────────────────────────────────────
    # This Pydantic builder previously carried ONLY intent/todos/
    # scope_hint/acceptance_criteria/confidence/reasoning — it silently
    # DROPPED coverage / contracts / dag. The live prod path uses the
    # OpenAI dict SUBMIT_SPEC_TOOL (which has all three) + raw-JSON
    # capture, so prod was unaffected — but the moment anyone wired THIS
    # builder, the entire contract + coverage layer would vanish. Bring
    # it to full parity with SUBMIT_SPEC_TOOL.
    #
    # Wire keys deliberately match the LIVE validator: contracts use
    # `todo_idx` (ContractParty reads todo_idx) and coverage uses
    # `addressed_by_todo` (the coverage gate reads that). The stable
    # `todo_id` migration is tracked separately — do NOT introduce
    # todo_id here or the captured spec won't validate.

    class _Todo(BaseModel):
        description: str = Field(
            description="One paragraph in the customer's language.",
        )
        edit_project_ids: list[str] = Field(
            description="At least one project_id from the provided project list.",
        )
        id: str | None = Field(
            default=None,
            description="OPTIONAL stable snake_case id; pipeline assigns one if omitted.",
        )
        title: str | None = Field(
            default=None, description="≤80 char headline.",
        )
        todo_type: str | None = Field(
            default=None,
            description="code_change | verification | migration | contract_update | config_change | test_update",
        )
        acceptance: str | None = Field(default=None)
        covers: list[str] | None = Field(
            default=None,
            description="Inventory ids (inv_###) this todo delivers.",
        )

    class _CoverageItem(BaseModel):
        component: str = Field(
            description="Component name copied EXACTLY from the discovery component_inventory.",
        )
        status: str = Field(description="partial | missing | broken | complete")
        addressed_by_todo_id: str | None = Field(
            default=None,
            description="PREFERRED: stable todo id addressing this component (typo-proof).",
        )
        addressed_by_todo: str | None = Field(
            default=None,
            description="Title fallback when no todo id given. Required (id OR title) for partial/missing/broken.",
        )
        skip_reason: str | None = Field(
            default=None,
            description="Why no todo is needed. Required when status == complete.",
        )

    class _Endpoint(BaseModel):
        method: str = Field(description="GET | POST | PUT | PATCH | DELETE | HEAD | OPTIONS")
        path: str = Field(description="Path template. Use {id}, not :id, no wildcards.")

    class _ContractParty(BaseModel):
        project_id: str
        todo_idx: int = Field(description="0-based index into the todos array.")

    class _Contract(BaseModel):
        id: str = Field(description="Unique snake_case contract id.")
        endpoint: _Endpoint
        producer: _ContractParty
        consumers: list[_ContractParty]
        # Phase 1 is HTTP-only at the emitter (#3 lock). The validator
        # exempts non-HTTP types from the endpoint requirement, but we do
        # not OFFER non-HTTP types until each has its own boundary shape.
        type: str = Field(default="http_api", description="Phase 1: http_api only.")
        version: int | None = Field(default=None)
        status: str | None = Field(
            default=None,
            description="Emit `proposed`; the pipeline locks it on validate.",
        )
        transport: str | None = Field(default=None)
        request_body: dict[str, Any] | None = None
        response_status: int | None = None
        response_body: dict[str, Any] | None = None
        error_statuses: list[int] | None = None
        notes: str | None = None

    class _DagEdge(BaseModel):
        prerequisite: int = Field(description="todo_idx that must commit first.")
        dependent: int = Field(description="todo_idx that waits.")
        reason: str | None = Field(default=None)

    class _SubmitSpecInput(BaseModel):
        intent: str = Field(description="One-sentence spec header.")
        todos: list[_Todo] = Field(
            description="At least one. Research-only todos (no editable projects) are dropped downstream.",
        )
        # #4: confidence is REQUIRED (Pydantic enforces presence) with an
        # honest description — no "report ≥0.75" exploit, no fabricated
        # fallback. Mirrors the de-coerced OpenAI-dict description.
        confidence: float = Field(
            description=(
                "0.0-1.0. Your HONEST estimate. Below 0.75 means real "
                "ambiguity — put ONE clarifying question in `reasoning`; "
                "that is a GOOD outcome, not a failure. Do not inflate to "
                "dodge the question."
            ),
        )
        scope_hint: str | None = Field(
            default=None,
            description="single_project | multi_project | unknown",
        )
        acceptance_criteria: list[str] | None = Field(
            default=None, description="2-5 customer-facing checks.",
        )
        coverage: list[_CoverageItem] | None = Field(
            default=None,
            description="REQUIRED when a discovery component_inventory was provided; one entry per item.",
        )
        contracts: list[_Contract] | None = Field(
            default=None,
            description="Cross-todo HTTP contracts. Required when todos span projects across an API boundary.",
        )
        dag: list[_DagEdge] | None = Field(
            default=None,
            description="Explicit ordering dependencies a contract can't express.",
        )
        reasoning: str | None = Field(
            default=None,
            description="One clarifying question if confidence < 0.75.",
        )

    def _submit_spec_impl(
        intent: str,
        todos: list[_Todo],
        confidence: float,
        scope_hint: str | None = None,
        acceptance_criteria: list[str] | None = None,
        coverage: list[_CoverageItem] | None = None,
        contracts: list[_Contract] | None = None,
        dag: list[_DagEdge] | None = None,
        reasoning: str | None = None,
    ) -> str:
        capture.clear()
        capture["intent"] = intent
        capture["todos"] = [t.model_dump(exclude_none=True) for t in todos]
        # Back-compat: validator looks for both `edit_project_ids` AND
        # legacy `project_ids`. Mirror both so older code paths
        # (revise routing, dual-write) see what they expect.
        for _t in capture["todos"]:
            if _t.get("edit_project_ids") and "project_ids" not in _t:
                _t["project_ids"] = list(_t["edit_project_ids"])
        if scope_hint is not None:
            capture["scope_hint"] = scope_hint
        if acceptance_criteria is not None:
            capture["acceptance_criteria"] = list(acceptance_criteria)
        # #1: capture coverage / contracts / dag — previously dropped.
        if coverage is not None:
            capture["coverage"] = [c.model_dump(exclude_none=True) for c in coverage]
        if contracts is not None:
            capture["contracts"] = [c.model_dump(exclude_none=True) for c in contracts]
        if dag is not None:
            capture["dag"] = [d.model_dump(exclude_none=True) for d in dag]
        # #4: confidence is required by Pydantic, so omission is
        # impossible here. Clamp to [0,1] rather than fabricate a value.
        capture["confidence"] = max(0.0, min(1.0, float(confidence)))
        if reasoning is not None:
            capture["reasoning"] = reasoning
        return (
            "✓ Spec submitted. The pipeline now has your structured "
            "output. Your job is done — respond with a single word "
            "'OK' to end."
        )

    return StructuredTool.from_function(
        func=_submit_spec_impl,
        name="submit_spec",
        description=SUBMIT_SPEC_TOOL["function"]["description"],
        args_schema=_SubmitSpecInput,
    )


# ────────────────────────────────────────────────────────────────────
# submit_discovery_report — discovery agent migration (2026-05-25)
# ────────────────────────────────────────────────────────────────────
#
# Same Option-A soft-enforcement pattern as submit_plan and
# submit_spec. The discovery agent currently emits a freeform JSON
# blob; when the model emits the wrong shape (e.g. spec-gen's
# `per_project_analysis` dict shape instead of discovery's list shape),
# `parse_discovery_report` rejects it and the orchestrator logs
# `discovery.empty_report` and proceeds to spec_gen with degraded
# grounding.
#
# Schema mirrors v2/agents/discovery/models.py::DiscoveryReport fields.
# Same back-fill tolerance as spec_gen: only `summary` is truly
# required; everything else has sensible defaults the downstream
# `validate_report` accepts.
SUBMIT_DISCOVERY_REPORT_TOOL: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "submit_discovery_report",
        "description": (
            "Submit the structured discovery report. Call this EXACTLY "
            "ONCE when your investigation is complete. The pipeline reads "
            "this report to ground spec generation. Do not output any "
            "prose after calling this — the call IS the answer."
        ),
        "parameters": {
            "type": "object",
            "required": ["summary"],
            "properties": {
                "summary": {
                    "type": "string",
                    "description": (
                        "One paragraph summarizing what you found: which "
                        "projects are affected, what already exists, what "
                        "needs building, key unknowns. The downstream "
                        "spec_generator reads this as the primary grounding "
                        "signal — without it the spec is built blind."
                    ),
                },
                "confidence": {
                    "type": "number",
                    "description": (
                        "0.0 to 1.0. Your honest estimate of how well you "
                        "understand the request given what you read."
                    ),
                },
                "per_project_analysis": {
                    "type": "array",
                    "description": (
                        "One entry PER PROJECT involved. Use the project_id "
                        "from the workspace project list — do NOT invent ids."
                    ),
                    "items": {
                        "type": "object",
                        "required": ["project_id"],
                        "properties": {
                            "project_id": {"type": "string"},
                            "affects": {
                                "type": "boolean",
                                "description": "true if this project needs code changes for this request.",
                            },
                            "why": {"type": "string"},
                            "summary": {"type": "string"},
                        },
                    },
                },
                "component_inventory": {
                    "type": "array",
                    "description": (
                        "Per-piece current-state verdict (missing | partial | "
                        "broken | complete). Drives the gap-diff in spec_gen."
                    ),
                    "items": {
                        "type": "object",
                        "required": ["component", "status"],
                        "properties": {
                            "component": {"type": "string"},
                            "status": {
                                "type": "string",
                                "enum": ["missing", "partial", "broken", "complete"],
                            },
                            "evidence": {
                                "type": "array",
                                "items": {"type": "string"},
                                "description": "File paths or atlas references proving the verdict.",
                            },
                            "notes": {"type": "string"},
                        },
                    },
                },
                "findings": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "required": ["text"],
                        "properties": {
                            "text": {"type": "string"},
                            "file": {"type": "string"},
                            "lines": {"type": "string"},
                        },
                    },
                },
                "plan": {
                    "type": "array",
                    "description": "High-level steps (informs spec_gen's todos).",
                    "items": {
                        "type": "object",
                        "required": ["title"],
                        "properties": {
                            "title": {"type": "string"},
                            "why": {"type": "string"},
                            "files_hint": {
                                "type": "array",
                                "items": {"type": "string"},
                            },
                            "acceptance_check": {"type": "string"},
                        },
                    },
                },
                "questions": {
                    "type": "array",
                    "description": (
                        "Open questions for the user. Use sparingly — "
                        "prefer to investigate via tools first."
                    ),
                    "items": {
                        "type": "object",
                        "required": ["text"],
                        "properties": {
                            "text": {"type": "string"},
                            "why_needed": {"type": "string"},
                        },
                    },
                },
                "risks": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "required": ["text"],
                        "properties": {
                            "text": {"type": "string"},
                            "severity": {
                                "type": "string",
                                "enum": ["low", "medium", "high"],
                            },
                        },
                    },
                },
                "unknowns": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "required": ["text"],
                        "properties": {"text": {"type": "string"}},
                    },
                },
            },
        },
    },
}


def reconstruct_discovery_report(submit_args: dict[str, Any]):
    """Build a DiscoveryReport dataclass from captured tool-call args.

    Returns the populated DiscoveryReport. Tolerates missing optional
    fields (mirrors the validator's back-fill behavior). Returns a
    report with `error=` set if the args are unusable (e.g. caller
    passed None).
    """
    try:
        from v2.agents.discovery.models import (  # noqa: PLC0415
            ComponentInventoryItem,
            DiscoveryFinding,
            DiscoveryQuestion,
            DiscoveryReport,
            DiscoveryRisk,
            DiscoveryStep,
            DiscoveryUnknown,
            ProjectInvolvement,
        )
    except Exception as imp_err:
        from v2.agents.discovery.models import DiscoveryReport  # noqa: PLC0415
        return DiscoveryReport(error=f"reconstruct import failed: {imp_err}")

    args = submit_args or {}

    def _safe(cls, **kw):
        try:
            return cls(**kw)
        except Exception:
            return None

    # `per_project_analysis` SHOULD arrive as a list of objects (schema
    # enforces this when the tool path is on). Defense-in-depth: handle
    # dict-shape (the original spec-gen drift the schema-tool migration
    # was supposed to fix) by walking the dict items.
    _ppa_raw = args.get("per_project_analysis") or []
    if isinstance(_ppa_raw, dict):
        _ppa_raw = [
            {"project_id": str(k), **(v if isinstance(v, dict) else {})}
            for k, v in _ppa_raw.items()
        ]
    ppa = [
        _safe(
            ProjectInvolvement,
            project_id=str((p or {}).get("project_id") or ""),
            affects=bool((p or {}).get("affects") or False),
            why=str((p or {}).get("why") or ""),
            summary=str((p or {}).get("summary") or ""),
        )
        for p in _ppa_raw
        if isinstance(p, dict)
    ]
    inventory = [
        _safe(
            ComponentInventoryItem,
            component=str((c or {}).get("component") or ""),
            status=(c or {}).get("status") or "missing",
            evidence=[str(e) for e in ((c or {}).get("evidence") or [])],
            notes=str((c or {}).get("notes") or ""),
        )
        for c in (args.get("component_inventory") or [])
    ]
    findings = [
        _safe(
            DiscoveryFinding,
            text=str((f or {}).get("text") or ""),
            file=str((f or {}).get("file") or ""),
            lines=str((f or {}).get("lines") or ""),
        )
        for f in (args.get("findings") or [])
    ]
    plan = [
        _safe(
            DiscoveryStep,
            title=str((s or {}).get("title") or ""),
            why=str((s or {}).get("why") or ""),
            files_hint=[str(x) for x in ((s or {}).get("files_hint") or [])],
            acceptance_check=str((s or {}).get("acceptance_check") or ""),
        )
        for s in (args.get("plan") or [])
    ]
    questions = [
        _safe(
            DiscoveryQuestion,
            text=str((q or {}).get("text") or ""),
            why_needed=str((q or {}).get("why_needed") or ""),
        )
        for q in (args.get("questions") or [])
    ]
    risks = [
        _safe(
            DiscoveryRisk,
            text=str((r or {}).get("text") or ""),
            severity=(r or {}).get("severity") or "medium",
        )
        for r in (args.get("risks") or [])
    ]
    unknowns = [
        _safe(DiscoveryUnknown, text=str((u or {}).get("text") or ""))
        for u in (args.get("unknowns") or [])
    ]

    return DiscoveryReport(
        summary=str(args.get("summary") or ""),
        confidence=float(args.get("confidence") or 0.0),
        per_project_analysis=[p for p in ppa if p is not None],
        component_inventory=[c for c in inventory if c is not None],
        findings=[f for f in findings if f is not None],
        plan=[s for s in plan if s is not None],
        questions=[q for q in questions if q is not None],
        risks=[r for r in risks if r is not None],
        unknowns=[u for u in unknowns if u is not None],
        raw_text="[submit_discovery_report tool call]",
    )


def build_submit_discovery_report_tool(capture: dict[str, Any]):
    """Return a LangChain StructuredTool whose invocation writes
    parsed args into `capture` (in-place). Same closure pattern as
    `build_submit_plan_tool` / `build_submit_spec_tool`.

    Returns None when langchain isn't importable.

    The tool body returns a short success message that signals the
    agent loop to terminate. The discovery agent's loop reads
    `capture` after `litellm.acompletion` returns — if populated, it
    bypasses `parse_discovery_report(content_text)` and reconstructs
    the report directly via `reconstruct_discovery_report(capture)`.
    """
    try:
        from langchain_core.tools import StructuredTool  # noqa: PLC0415
        from pydantic import BaseModel, Field  # noqa: PLC0415
    except Exception:
        return None

    class _ProjectInvolvement(BaseModel):
        project_id: str = Field(description="Project id from the workspace list.")
        affects: bool = Field(default=False)
        why: str | None = Field(default=None)
        summary: str | None = Field(default=None)

    class _ComponentInventory(BaseModel):
        component: str
        status: str = Field(description="missing | partial | broken | complete")
        evidence: list[str] | None = Field(default=None)
        notes: str | None = Field(default=None)

    class _Finding(BaseModel):
        text: str
        file: str | None = Field(default=None)
        lines: str | None = Field(default=None)

    class _PlanStep(BaseModel):
        title: str
        why: str | None = Field(default=None)
        files_hint: list[str] | None = Field(default=None)
        acceptance_check: str | None = Field(default=None)

    class _Question(BaseModel):
        text: str
        why_needed: str | None = Field(default=None)

    class _Risk(BaseModel):
        text: str
        severity: str | None = Field(default=None)

    class _Unknown(BaseModel):
        text: str

    class _SubmitDiscoveryReportInput(BaseModel):
        summary: str = Field(
            description=(
                "One paragraph: affected projects, what exists, what's "
                "missing, key unknowns."
            ),
        )
        confidence: float | None = Field(default=None)
        per_project_analysis: list[_ProjectInvolvement] | None = Field(default=None)
        component_inventory: list[_ComponentInventory] | None = Field(default=None)
        findings: list[_Finding] | None = Field(default=None)
        plan: list[_PlanStep] | None = Field(default=None)
        questions: list[_Question] | None = Field(default=None)
        risks: list[_Risk] | None = Field(default=None)
        unknowns: list[_Unknown] | None = Field(default=None)

    def _submit_impl(
        summary: str,
        confidence: float | None = None,
        per_project_analysis: list[_ProjectInvolvement] | None = None,
        component_inventory: list[_ComponentInventory] | None = None,
        findings: list[_Finding] | None = None,
        plan: list[_PlanStep] | None = None,
        questions: list[_Question] | None = None,
        risks: list[_Risk] | None = None,
        unknowns: list[_Unknown] | None = None,
    ) -> str:
        capture.clear()
        capture["summary"] = summary
        if confidence is not None:
            capture["confidence"] = float(confidence)
        if per_project_analysis is not None:
            capture["per_project_analysis"] = [
                p.model_dump(exclude_none=True) for p in per_project_analysis
            ]
        if component_inventory is not None:
            capture["component_inventory"] = [
                c.model_dump(exclude_none=True) for c in component_inventory
            ]
        if findings is not None:
            capture["findings"] = [f.model_dump(exclude_none=True) for f in findings]
        if plan is not None:
            capture["plan"] = [s.model_dump(exclude_none=True) for s in plan]
        if questions is not None:
            capture["questions"] = [q.model_dump(exclude_none=True) for q in questions]
        if risks is not None:
            capture["risks"] = [r.model_dump(exclude_none=True) for r in risks]
        if unknowns is not None:
            capture["unknowns"] = [u.model_dump(exclude_none=True) for u in unknowns]
        return "✓ Discovery report submitted. Your investigation is complete."

    return StructuredTool.from_function(
        func=_submit_impl,
        name="submit_discovery_report",
        description=SUBMIT_DISCOVERY_REPORT_TOOL["function"]["description"],
        args_schema=_SubmitDiscoveryReportInput,
    )


def submit_discovery_report_tool_enabled() -> bool:
    """Master kill switch for the discovery submit-tool. Default ON as of
    R6 (2026-06-18) — the canary proved the primary handles the schema
    cleanly without regressing the multi-round tool-use loop the discovery
    agent runs. Set SQ_DISCOVERY_SUBMIT_TOOL=false to roll back.
    """
    import os
    return os.getenv("SQ_DISCOVERY_SUBMIT_TOOL", "true").strip().lower() in {
        "1", "true", "yes", "on",
    }


def build_submit_plan_tool(capture: dict[str, Any]):
    """Return a LangChain `StructuredTool` for `submit_plan` whose
    invocation writes the parsed args into `capture` (in-place).

    Pattern: caller creates an empty dict, passes it as `capture`,
    appends the returned tool to the engine's tools list. When the
    LLM calls `submit_plan(machine_plan=..., executor_brief=...,
    customer_summary=...)`, the engine routes through the tool's
    invoke(); the tool body updates `capture` and returns a short
    success message. After the engine loop terminates, caller reads
    `capture` — if populated, `reconstruct_plan_json(capture)` becomes
    the result.analysis the rest of the pipeline already accepts.

    Why a closure: the engine doesn't have a "give me the tool_calls
    you made" surface. The closure is the simplest seam — no engine
    changes required.

    Returns None when langchain isn't importable in the current env
    (tests can run without it; callers must check).
    """
    try:
        from langchain_core.tools import StructuredTool  # noqa: PLC0415
        from pydantic import BaseModel, Field  # noqa: PLC0415
    except Exception:
        return None

    class _FileToModify(BaseModel):
        path: str = Field(description="Repo-relative path — no globs, no placeholders, no leading slash.")
        reason: str = Field(description="One sentence: why this file changes.")
        line_start: int | None = Field(default=None, description="First line of the edit (null if unknown).")
        line_end: int | None = Field(default=None, description="Last line of the edit (null if unknown).")
        change_intent: str | None = Field(default=None, description="One-phrase change description.")

    class _FileToCreate(BaseModel):
        path: str
        reason: str
        purpose: str | None = None

    class _FileToDelete(BaseModel):
        path: str
        reason: str

    class _Test(BaseModel):
        command: str
        required: bool = True
        reason: str | None = None

    class _MachinePlan(BaseModel):
        files_to_modify: list[_FileToModify] = Field(
            default_factory=list,
            description="Files this milestone edits. At least one of files_to_modify/create/delete must be non-empty for code-change tasks.",
        )
        files_to_create: list[_FileToCreate] = Field(default_factory=list)
        files_to_delete: list[_FileToDelete] = Field(default_factory=list)
        tests_to_run: list[_Test] = Field(default_factory=list)
        acceptance_criteria: list[str] = Field(default_factory=list)
        risk_level: str | None = Field(
            default=None,
            description="LOW | MEDIUM | HIGH | CRITICAL",
        )

    class _SubmitPlanInput(BaseModel):
        machine_plan: _MachinePlan
        executor_brief: str = Field(
            description="Prose for the executor LLM with `━━━ FILE: <path> ━━━` blocks containing exact current + new code.",
        )
        customer_summary: str = Field(
            description="3-5 short lines for the customer, in their language.",
        )

    def _submit_plan_impl(
        machine_plan: _MachinePlan,
        executor_brief: str,
        customer_summary: str,
    ) -> str:
        # Pydantic .model_dump() returns plain dicts/lists — the same
        # shape downstream `_parse_plan_json` / `_extract_plan_file_paths`
        # accepts. We overwrite (not merge) so a model that retries
        # submit_plan twice gets the latest call honored — matches
        # human intuition of "last word wins" and avoids stale merge
        # artifacts.
        capture.clear()
        capture.update({
            "machine_plan":     machine_plan.model_dump(exclude_none=False),
            "executor_brief":   executor_brief,
            "customer_summary": customer_summary,
        })
        return (
            "✓ Plan submitted. The pipeline now has your structured "
            "output. Your job is done — respond with a single word "
            "'OK' to end."
        )

    return StructuredTool.from_function(
        func=_submit_plan_impl,
        name="submit_plan",
        description=SUBMIT_PLAN_TOOL["function"]["description"],
        args_schema=_SubmitPlanInput,
    )


def submit_plan_tool_enabled() -> bool:
    """Master kill switch. Default OFF until Phase 3 live-tests prove
    the soft-enforcement pattern reliably triggers submit_plan calls
    across the planner chain (verified 2026-05-24 to fire on GLM-5 /
    GLM-5.1; soft-enforcement on reasoning models is what Phase 3 is
    about verifying).

    Ops can flip via `SQ_PLANNER_SUBMIT_PLAN_TOOL=true`. No code
    change required.
    """
    # R3 (2026-06-18): default flipped to ON. Proven in prod
    # (SQ_PLANNER_SUBMIT_PLAN_TOOL=true) — make it the durable default so the
    # robust structured-plan path survives an env reset. Set the env var to
    # "false" to fall back to the legacy prose-plan path.
    import os
    return os.getenv("SQ_PLANNER_SUBMIT_PLAN_TOOL", "true").strip().lower() in {
        "1", "true", "yes", "on",
    }


# ────────────────────────────────────────────────────────────────────
# submit_analysis — Phase 1 analyzer migration, 2026-05-25
# ────────────────────────────────────────────────────────────────────
#
# Analyzer output is consumed downstream as prose markdown — the
# planner reads it as context, `_extract_acceptance_check` greps for
# `## Acceptance check` headers, `result.has_changes` is computed from
# the literal phrase "no changes needed", and `[atlas.telemetry]` counts
# `ATLAS GAP:` markers. So the schema forces the *structured* form, and
# `reconstruct_analysis_markdown` re-emits the exact markdown layout the
# parsers already accept. Drop-in for the prompt+parse path.
#
# Schema is intentionally small (Option A from the 2026-05-24 review):
# `root_cause` + `proposed_changes[]` + `acceptance_check` are required;
# `atlas_gaps[]` + `no_changes` are optional. Avoids the "deeply nested
# schema rejected by reasoning models" failure mode the planner work
# surfaced. If the model under-fills, the reconstructor still emits a
# valid markdown skeleton — downstream parsers degrade gracefully.

_ANALYSIS_CHANGE_ITEM = {
    "type": "object",
    "required": ["file", "summary"],
    "properties": {
        "file": {
            "type": "string",
            "description": (
                "Repo-relative path of a file the planner should edit. "
                "No globs, no placeholders, no leading slash."
            ),
        },
        "summary": {
            "type": "string",
            "description": (
                "One sentence: what the change is + why it fixes the "
                "root cause. The planner uses this as the brief for "
                "diff generation."
            ),
        },
        "line_hint": {
            "type": "string",
            "description": (
                "Optional. Line range or anchor (e.g. 'lines 42-58' "
                "or 'inside ProcessLeadAsync method')."
            ),
        },
    },
}


SUBMIT_ANALYSIS_TOOL: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "submit_analysis",
        "description": (
            "Submit the structured analysis. Call this EXACTLY ONCE "
            "when your investigation is complete. The pipeline reads "
            "root_cause + proposed_changes[*].file + acceptance_check "
            "directly. The planner consumes this as grounding for diff "
            "generation. Do not output prose after calling this — the "
            "call IS the answer. For no-fix-needed cases, set "
            "no_changes=true and leave proposed_changes empty."
        ),
        "parameters": {
            "type": "object",
            "required": ["root_cause", "proposed_changes", "acceptance_check"],
            "properties": {
                "root_cause": {
                    "type": "string",
                    "description": (
                        "1-3 paragraphs explaining WHAT is wrong / "
                        "missing and WHY. The planner uses this to "
                        "frame its diffs. Cite specific symbols / "
                        "files / methods you read."
                    ),
                },
                "proposed_changes": {
                    "type": "array",
                    "items": _ANALYSIS_CHANGE_ITEM,
                    "description": (
                        "One entry per file the planner should edit. "
                        "Empty list is valid ONLY when no_changes=true."
                    ),
                },
                "acceptance_check": {
                    "type": "string",
                    "description": (
                        "Plain-prose verification the customer can "
                        "perform. No tool names, no CLI, no test names. "
                        "Before/after observations in their language."
                    ),
                },
                "atlas_gaps": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": (
                        "Optional. Each entry describes a data point "
                        "the Atlas graph should have surfaced but didn't "
                        "(emitted to telemetry as 'ATLAS GAP:' markers)."
                    ),
                },
                "no_changes": {
                    "type": "boolean",
                    "description": (
                        "Set true when the analysis concludes nothing "
                        "needs to change (already-correct code, "
                        "duplicate ask, etc.). proposed_changes must "
                        "be empty when this is true."
                    ),
                },
            },
        },
    },
}


def reconstruct_analysis_markdown(submit_args: dict[str, Any]) -> str:
    """Turn the captured submit_analysis arguments into the exact
    markdown shape the rest of the pipeline already parses.

    Output layout matches the parsers downstream:
      - `_extract_acceptance_check` finds `## Acceptance check`
      - `_PLAN_FILE_RE` matches `**File:**` markers
      - `has_changes` is computed from absence of "no changes needed"
      - `[atlas.telemetry]` counts `ATLAS GAP:` markers

    Best-effort: caller is responsible for the None/empty case (means
    submit_analysis was never called and the engine fell back to text).
    """
    if not submit_args:
        return ""

    root_cause = (submit_args.get("root_cause") or "").strip()
    changes = submit_args.get("proposed_changes") or []
    acceptance = (submit_args.get("acceptance_check") or "").strip()
    atlas_gaps = submit_args.get("atlas_gaps") or []
    no_changes = bool(submit_args.get("no_changes"))

    parts: list[str] = []

    if no_changes:
        # The literal phrase `result.has_changes` looks for. Anchored
        # in a header so the planner's no-diff fast path triggers.
        parts.append("## No changes needed")
        if root_cause:
            parts.append(root_cause)
    else:
        if root_cause:
            parts.append("## Root Cause")
            parts.append(root_cause)

        if changes:
            parts.append("## Changes")
            for c in changes:
                if not isinstance(c, dict):
                    continue
                file_ = (c.get("file") or "").strip()
                summary = (c.get("summary") or "").strip()
                hint = (c.get("line_hint") or "").strip()
                if not file_:
                    continue
                # Format matches `_PLAN_FILE_RE`: `**File:** path`
                # followed by `**Changes:** summary` on the next line.
                hint_suffix = f" ({hint})" if hint else ""
                parts.append(f"**File:** `{file_}`{hint_suffix}")
                if summary:
                    parts.append(f"**Changes:** {summary}")
                parts.append("")  # blank line between entries

    if acceptance:
        parts.append("## Acceptance check")
        parts.append(acceptance)

    # Atlas gaps go LAST so they don't trip the acceptance-check
    # stop-marker scan. Each on its own line — telemetry counts the
    # literal "ATLAS GAP:" prefix occurrences.
    for gap in atlas_gaps:
        if isinstance(gap, str) and gap.strip():
            parts.append(f"ATLAS GAP: {gap.strip()}")

    return "\n\n".join(p for p in parts if p is not None).strip()


def build_submit_analysis_tool(capture: dict[str, Any]):
    """Return a LangChain StructuredTool for `submit_analysis` whose
    invocation writes the parsed args into `capture` (in-place).

    Same closure pattern as `build_submit_plan_tool` — the engine's
    tool dispatch fills `capture`, caller reads it after the engine
    loop terminates, `reconstruct_analysis_markdown(capture)` becomes
    the result.analysis the rest of the pipeline accepts.

    Returns None when langchain isn't importable (tests can run
    without it; callers must check).
    """
    try:
        from langchain_core.tools import StructuredTool  # noqa: PLC0415
        from pydantic import BaseModel, Field  # noqa: PLC0415
    except Exception:
        return None

    class _Change(BaseModel):
        file: str = Field(description="Repo-relative path. No globs, no placeholders, no leading slash.")
        summary: str = Field(description="One sentence: what the change is + why.")
        line_hint: str | None = Field(default=None, description="Optional line range / anchor.")

    class _SubmitAnalysisInput(BaseModel):
        root_cause: str = Field(description="1-3 paragraphs explaining what's wrong + why.")
        proposed_changes: list[_Change] = Field(
            default_factory=list,
            description="One entry per file the planner should edit. Empty only when no_changes=true.",
        )
        acceptance_check: str = Field(description="Plain-prose verification the customer can perform.")
        atlas_gaps: list[str] = Field(default_factory=list, description="Optional. Data points Atlas missed.")
        no_changes: bool = Field(default=False, description="True when nothing needs to change.")

    def _submit_analysis_impl(
        root_cause: str,
        proposed_changes: list[_Change],
        acceptance_check: str,
        atlas_gaps: list[str] | None = None,
        no_changes: bool = False,
    ) -> str:
        # Last-write-wins on retry: clear then update.
        capture.clear()
        capture.update({
            "root_cause":       root_cause,
            "proposed_changes": [c.model_dump(exclude_none=False) for c in proposed_changes],
            "acceptance_check": acceptance_check,
            "atlas_gaps":       list(atlas_gaps or []),
            "no_changes":       bool(no_changes),
        })
        return (
            "✓ Analysis submitted. The pipeline now has your structured "
            "diagnosis. Your job is done — respond with a single word "
            "'OK' to end."
        )

    return StructuredTool.from_function(
        func=_submit_analysis_impl,
        name="submit_analysis",
        description=SUBMIT_ANALYSIS_TOOL["function"]["description"],
        args_schema=_SubmitAnalysisInput,
    )


def submit_analysis_tool_enabled() -> bool:
    """Master kill switch. Default OFF until live-tests prove
    soft-enforcement reliably triggers submit_analysis across the
    analyzer chain (Sonnet 4.6 / DeepSeek-v4-pro / GLM-5.1 / Kimi).

    Ops can flip via analyzer-submit-tool true`. Independent flag
    from the planner / spec_gen / discovery tools so each stage can
    roll out at its own pace.
    """
    return True


# ────────────────────────────────────────────────────────────────────
# submit_metadata — 2026-05-25 cleanup migration
# ────────────────────────────────────────────────────────────────────
#
# Pre-cleanup: claude_runner.metadata generation called the legacy
# `_LitellmAnthropicShim` (`_client.messages.create(...)`) with an
# inline Anthropic-shape tool definition. Functionally fine — the shim
# routes through litellm + stage_model_config — but the inline schema
# bypasses tool_schemas.py's discoverability + observability parity
# with the other four stages.
#
# Post-cleanup: the call site uses `litellm.completion(...)` directly
# with `SUBMIT_METADATA_TOOL` (OpenAI shape) + force tool_choice. No
# flag-gate is required because the function ALREADY uses tool_use
# (commit 47ff421); there is no legacy prompt-for-JSON path to fall
# back to. This is a pure refactor — behavior is identical.

SUBMIT_METADATA_TOOL: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "submit_metadata",
        "description": (
            "Submit the branch+commit+PR metadata for this task. "
            "Call this EXACTLY ONCE."
        ),
        "parameters": {
            "type": "object",
            "required": ["short_name", "title", "description"],
            "properties": {
                "short_name": {
                    "type": "string",
                    "description": "snake_case slug for the branch (max 30 chars).",
                },
                "title": {
                    "type": "string",
                    "description": "Clear one-line commit title (max 72 chars).",
                },
                "description": {
                    "type": "string",
                    "description": "Brief PR description (2-3 sentences max).",
                },
            },
        },
    },
}


def reconstruct_metadata(submit_args: dict[str, Any]) -> dict[str, str]:
    """Turn captured `submit_metadata` args into the {short_name,
    title, description} shape the caller already expects. Each field
    is length-capped exactly as the pre-cleanup code did so PR titles
    / branch names stay within GitHub's limits."""
    submit_args = submit_args or {}
    return {
        "short_name": str(submit_args.get("short_name") or "")[:30],
        "title":       str(submit_args.get("title") or "")[:72],
        "description": str(submit_args.get("description") or "")[:500],
    }


# ────────────────────────────────────────────────────────────────────
# submit_execution_done — Phase 1 executor termination, 2026-05-25
# ────────────────────────────────────────────────────────────────────
#
# Today the executor loop ends when the model stops emitting tool
# calls. The implicit "done" signal can't distinguish:
#   - model finished cleanly (success)
#   - model gave up silently (looks the same — empty diff = "nothing
#     to do" OR "could not figure it out")
#   - model edited the file but didn't finish the intent
#
# `submit_execution_done` adds an explicit terminator with a forced
# status field. When the model calls it, the executor loop exits and
# the captured args become the outcome — distinct from "loop ran out
# of rounds" or "model emitted text without tool calls".
#
# Soft enforcement (Option A): tool is OFFERED, not forced. If the
# model ignores it, the legacy terminator still works (loop ends when
# model stops emitting tool calls) — fully backwards-compatible.
# Flag-gated OFF .

_EXECUTION_FILE_ITEM = {
    "type": "object",
    "required": ["path", "intent"],
    "properties": {
        "path": {
            "type": "string",
            "description": "Repo-relative path of a file you edited / created / deleted.",
        },
        "intent": {
            "type": "string",
            "description": "One short phrase: what you did to this file + why.",
        },
    },
}


SUBMIT_EXECUTION_DONE_TOOL: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "submit_execution_done",
        "description": (
            "Call this EXACTLY ONCE when you are finished — whether "
            "the task is complete, partially done, or you are blocked. "
            "After calling, respond with a single word 'OK' to end. "
            "The pipeline uses your status + summary to decide what to "
            "ship and what to report. Do NOT call this until you have "
            "actually performed every edit you intend to make."
        ),
        "parameters": {
            "type": "object",
            "required": ["status", "files_modified", "customer_summary"],
            "properties": {
                "status": {
                    "type": "string",
                    "enum": ["complete", "partial", "blocked"],
                    "description": (
                        "complete = task fully done; partial = some "
                        "edits made but acceptance criteria not all "
                        "satisfied; blocked = cannot proceed (state "
                        "reason_if_blocked)."
                    ),
                },
                "files_modified": {
                    "type": "array",
                    "items": _EXECUTION_FILE_ITEM,
                    "description": (
                        "Every file you edited / created / deleted. "
                        "Empty list is valid ONLY when status='blocked'."
                    ),
                },
                "customer_summary": {
                    "type": "string",
                    "description": (
                        "3-5 short lines for the customer, in their "
                        "language. State what changes were made and "
                        "what they will see. No tool names, no CLI, "
                        "no error stack-trace prose."
                    ),
                },
                "incomplete_items": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": (
                        "Optional. When status='partial', list each "
                        "acceptance-criterion you did NOT satisfy."
                    ),
                },
                "reason_if_blocked": {
                    "type": "string",
                    "description": (
                        "Optional. When status='blocked', explain what "
                        "stopped you (missing file, ambiguous spec, "
                        "tooling failure). Operator-facing prose."
                    ),
                },
            },
        },
    },
}


def reconstruct_execution_outcome(submit_args: dict[str, Any]) -> dict[str, Any]:
    """Turn captured submit_execution_done args into the dict the
    executor's caller will read.

    Best-effort: caller is responsible for None/empty (means the model
    never called the tool and the loop terminated via the legacy path).
    """
    if not submit_args:
        return {}
    files = submit_args.get("files_modified") or []
    return {
        "status":            str(submit_args.get("status") or "complete"),
        "files_modified":    [
            f for f in files
            if isinstance(f, dict) and (f.get("path") or "").strip()
        ],
        "customer_summary":  str(submit_args.get("customer_summary") or "").strip(),
        "incomplete_items":  list(submit_args.get("incomplete_items") or []),
        "reason_if_blocked": str(submit_args.get("reason_if_blocked") or "").strip(),
    }


def build_submit_execution_done_tool(capture: dict[str, Any]):
    """Return a LangChain StructuredTool whose invocation writes the
    parsed args into `capture` (in-place).

    Same closure pattern as the other four. Caller appends the returned
    tool to the executor's tools list; reads `capture` after the engine
    loop terminates. If non-empty, `reconstruct_execution_outcome(capture)`
    becomes the structured outcome the pipeline reads.

    Returns None when langchain isn't importable (tests can run without
    it; callers must check).
    """
    try:
        from langchain_core.tools import StructuredTool  # noqa: PLC0415
        from pydantic import BaseModel, Field  # noqa: PLC0415
    except Exception:
        return None

    class _FileModified(BaseModel):
        path: str = Field(description="Repo-relative path.")
        intent: str = Field(description="One short phrase: what was done + why.")

    class _SubmitExecutionDoneInput(BaseModel):
        status: str = Field(description="complete | partial | blocked")
        files_modified: list[_FileModified] = Field(
            default_factory=list,
            description="Empty only when status='blocked'.",
        )
        customer_summary: str = Field(
            description="3-5 short lines for the customer, in their language.",
        )
        incomplete_items: list[str] = Field(
            default_factory=list,
            description="Acceptance criteria NOT satisfied (when status='partial').",
        )
        reason_if_blocked: str | None = Field(
            default=None,
            description="What stopped you (when status='blocked').",
        )

    def _submit_execution_done_impl(
        status: str,
        files_modified: list[_FileModified],
        customer_summary: str,
        incomplete_items: list[str] | None = None,
        reason_if_blocked: str | None = None,
    ) -> str:
        # Last-write-wins; matches the planner/spec_gen behavior.
        capture.clear()
        capture.update({
            "status":            status,
            "files_modified":    [f.model_dump(exclude_none=False) for f in files_modified],
            "customer_summary":  customer_summary,
            "incomplete_items":  list(incomplete_items or []),
            "reason_if_blocked": reason_if_blocked or "",
        })
        return (
            "✓ Execution done. The pipeline now has your structured "
            "outcome. Your job is done — respond with a single word "
            "'OK' to end."
        )

    return StructuredTool.from_function(
        func=_submit_execution_done_impl,
        name="submit_execution_done",
        description=SUBMIT_EXECUTION_DONE_TOOL["function"]["description"],
        args_schema=_SubmitExecutionDoneInput,
    )


def submit_execution_done_tool_enabled() -> bool:
    """Master kill switch. Default OFF until live-tests confirm soft
    enforcement on the executor's tool-use loop doesn't trigger
    premature termination (model calls submit_execution_done before
    finishing) or attention-competition with bash/write_file.

    Ops can flip via executor-submit-tool true`. Independent flag
    from the other four stages.
    """
    return True
