"""v2/validators/repair.py — the repair-first spec-validation funnel.

WHY THIS EXISTS (the root cause it fixes)
=========================================
Across June 2026, every customer-facing spec failure was the SAME disease:
the model produced a substantially-correct spec, ONE validator found a
mechanical/cosmetic flaw (format='binary', a single-todo "decomposition"
false-positive, a coverage gap actually covered by a sibling todo, a
required field under-declared in a contract's properties), and the gate
HARD-FAILED and dumped the raw internal validator string on the customer —
who often hadn't even asked about the field in the error.

The ~70 validators had no shared answer to the question that matters:
"before we ever fail the customer, can this be repaired inside Squad?"
Every gate's default was reject → customer sees it.

THE INVARIANT THIS ENFORCES
===========================
A validator failure must pass through a single funnel that, in order:
  1. AUTO-REPAIR — deterministic fixers (zero LLM): stub an under-declared
     required field, credit an evidence-covered gap, treat an informational
     hint as non-blocking, etc. Most slips die here.
  2. LLM RE-PASS — if blocking violations remain, hand the model structured
     evidence (the violation + the discovery files proving it) and let it
     revise; re-validate; bounded loop. (Runs in the worker — see the
     llm_repass callback; this module stays LLM-agnostic + pure.)
  3. CLARIFY — only a genuinely unrepairable issue surfaces, and only as ONE
     plain-language question. A RAW VALIDATOR STRING NEVER REACHES THE
     CUSTOMER.

`repair_spec()` is that funnel. Callers (the orchestrator / worker) run a
spec result through it and act on RepairOutcome.action — never on a raw
validator error again.

(default OFF) so it ships dark and is proven before
it owns the customer path.
"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Optional

from v2.validators.gate import decide, summarize
from v2.validators.spec_contract import Violation, validate_spec_contract


def is_enabled() -> bool:
    """Direct activation (no-shadow-during-core, 2026-07-05): the spec-repair
    funnel — validate → regenerate on blocking violations → clarify if still
    unresolved — runs ALWAYS. This IS the founder's block→internal-redo model
    (a blocking violation re-executes spec-gen, never returns an error to the
    customer), and it runs EARLY (spec-gen — the cheapest stage to redo). Was
    dark ; direct now."""
    return True


# ── Outcome contract ─────────────────────────────────────────────────

# action values:
#   "ship"    → the spec is good (possibly after auto-repair); persist + send.
#   "clarify" → unrepairable after the loop; ASK the customer ONE question.
#               The caller emits `question` via the clarification path.
#               NEVER a raw validator string — `question` is plain language.
#   (there is deliberately NO "fail" action: a raw failure must never be
#    the funnel's verdict. A truly broken spec-gen result — ok=False from
#    the generator itself, e.g. an LLM/parse error — is handled by the
#    caller BEFORE the funnel; the funnel only sees parseable specs.)

@dataclass
class RepairOutcome:
    action: str                          # "ship" | "clarify"
    spec_parsed: dict                    # the (possibly repaired) parsed spec
    question: str = ""                   # set when action=="clarify"
    attempts: int = 0                    # LLM re-passes used
    repairs_applied: tuple[str, ...] = ()  # deterministic fixer names that fired
    residual: tuple[Violation, ...] = ()   # blocking violations still unresolved
    log: dict = field(default_factory=dict)  # summarize() rollup for telemetry


# ── Deterministic repairers ──────────────────────────────────────────
# Each takes (spec_parsed, discovery) and returns (changed: bool, name: str)
# after mutating spec_parsed in place if it could fix something. They must
# be SAFE (never make a spec worse) and CHEAP (no LLM, no IO). Most of the
# real repair logic already lives in the validators/parsers (contract field
# stubbing in JsonShape.from_dict, evidence-credit in validate_spec_contract,
# format no-op in schema) — those run automatically. This registry is for
# repairs that must happen at the SPEC level, between validation rounds.

def _repair_noop(spec_parsed: dict, discovery: dict) -> tuple[bool, str]:
    """Placeholder so the registry is never empty; real spec-level repairers
    are added here as we identify deterministic ones. The big two
    (contract-field stub, evidence-credit) already auto-apply inside parsing
    / validation, so the funnel benefits from them without an entry here."""
    return (False, "noop")


_DETERMINISTIC_REPAIRERS: tuple[Callable[[dict, dict], tuple[bool, str]], ...] = (
    _repair_noop,
)


def _run_deterministic_repairers(
    spec_parsed: dict, discovery: dict,
) -> tuple[str, ...]:
    applied: list[str] = []
    for fixer in _DETERMINISTIC_REPAIRERS:
        try:
            changed, name = fixer(spec_parsed, discovery)
            if changed:
                applied.append(name)
        except Exception:
            # A repairer must never break the funnel — skip on error.
            continue
    return tuple(applied)


def _blocking(spec_parsed: dict, discovery: dict) -> list[Violation]:
    """Run the validator + the gate; return only the violations that would
    actually BLOCK shipping (severity+enforcement reconciled by decide())."""
    viol = validate_spec_contract(
        spec_parsed=spec_parsed,
        inventory=(discovery.get("discovery_component_inventory") or []),
        affected_project_ids=(discovery.get("discovery_affected_project_ids") or []),
    )
    return list(decide(viol).blocking)


def _contract_enrich_message(cid: str, weak: set, xproj: set) -> str:
    """The enrichment re-prompt for a thin contract. A weak-METHOD contract gets
    a COMBINED ask (concrete verb + typed response) so it's fixed in one pass, not
    re-flagged for the response next pass."""
    if cid in weak:
        return (
            "Cross-todo contract «" + cid + "» uses method ANY/blank — set a "
            "CONCRETE HTTP verb (GET/POST/PUT/PATCH/DELETE) AND pin a typed "
            "response body (named fields + types, NOT type:any). A non-verb "
            "method and an untyped response both pin nothing the producer and "
            "consumer can converge on.")
    return (
        ("MANDATORY cross-project contract «" + cid + "»"
         if cid in xproj else "Cross-todo contract «" + cid + "»")
        + " has a consumer but no typed response shape. Pin its response body "
        "— concrete field names + types, NOT type:any — so the producer and "
        "consumer agree on ONE set of response field names.")


def build_repair_feedback(
    violations: list[Violation], discovery: dict,
    richness_violations: Optional[list[Violation]] = None,
) -> str:
    """Build the EVIDENCE-RICH correction prompt the LLM re-pass appends to
    its message. For each blocking violation, name the exact gap, the
    discovery files proving it (evidence), its notes, and the precise legal
    fix — so the model can repair instead of guessing.

    This is the "with evidence and contracts" requirement: the model gets
    the same proof the validator used, not just a verdict.

    `richness_violations` (P3-T3, optional, WARN-severity) lets a repair
    pass ALSO nudge the model to enrich cross-todo contracts that are too
    thin for the AST verifier to check (hollow type:any / no error shapes
    / no schema). These never block on their own — they only piggyback on
    a repair pass that's already happening, so a spec that's looping for a
    coverage fix also comes back with verifiable contracts.
    """
    inv = {
        (c.get("component") or "").strip(): c
        for c in (discovery.get("discovery_component_inventory") or [])
        if isinstance(c, dict)
    }

    def _gap_evidence(component_name: str) -> str:
        c = inv.get(component_name)
        if not isinstance(c, dict):
            return ""
        ev = [str(e) for e in (c.get("evidence") or [])][:4]
        notes = (c.get("notes") or "").strip()[:160]
        bits = []
        if notes:
            bits.append(f"notes: {notes}")
        if ev:
            bits.append("evidence files: " + ", ".join(ev))
        return ("; ".join(bits)) if bits else ""

    lines: list[str] = [
        "\n\n⛔ Your spec was ALMOST right but the validator found issues "
        "below. FIX them and re-emit the full spec. Each issue lists the "
        "evidence discovery found, so you can map it correctly:",
    ]
    # System-owned inventory ids (coverage_graph) — the model fixes coverage by
    # id, never by re-spelling a name or title.
    from v2.validators.coverage_graph import ensure_inventory_ids  # noqa: PLC0415
    inv_ids = {
        str(c.get("component") or "").strip(): c["id"]
        for c in ensure_inventory_ids(discovery.get("discovery_component_inventory") or [])
    }
    for v in violations[:8]:
        comps = (v.details or {}).get("uncovered_components") \
            or (v.details or {}).get("gap_components") or []
        if comps:
            for raw in comps[:6]:
                # uncovered entries may be "comp (addressed... )" — take name
                name = str(raw).split(" (", 1)[0].strip()
                ev = _gap_evidence(name)
                lines.append(
                    f"  - GAP «{name}»"
                    + (f" [{inv_ids[name]}]" if name in inv_ids else "")
                    + (f" — {ev}" if ev else "")
                )
            lines.append(
                "    FIX each gap: put its inventory id in the `covers` list of "
                "the todo that delivers it, or add a todo whose `covers` "
                "includes it. ONE todo MAY cover SEVERAL ids — do not invent a "
                "redundant todo. (Legacy specs without `covers`: a `coverage[]` "
                "entry whose `addressed_by_todo` is that todo's title.)"
            )
        else:
            lines.append(f"  - {(v.message or v.code)[:200]}")

    if richness_violations:
        lines.append(
            "\n📐 Some cross-todo contracts are too THIN for the integration "
            "verifier to check — enrich each so producer/consumer can be "
            "proven to match:"
        )
        for rv in richness_violations[:6]:
            cid = (rv.details or {}).get("contract_id", "?")
            lines.append(f"  - contract «{cid}»: {(rv.message or rv.code)[:160]}")
        lines.append(
            "    FIX: give HTTP contracts a concrete request/response schema "
            "(NOT type:\"any\") and declare their error statuses. Keep the "
            "endpoint + producer/consumer todos exactly as-is."
        )

    lines.append(
        "Do NOT drop any flagged item. Do NOT invent redundant todos for "
        "work an existing todo already does. Re-emit the COMPLETE spec."
    )
    return "\n".join(lines)


# ── Drop-tier verification (detector → decider) ───────────────────────
# The validator DETECTS suspected-redundant todos via weak heuristics
# (token overlap with a `complete` component, out-of-scope routing).
# Deleting a todo is irreversible, so before acting we ask the model that
# wrote the spec — with full context — to CONFIRM each one. These two
# pure helpers build that prompt and parse the answer; the LLM call itself
# lives in the worker (which owns the model + heartbeat), keeping this
# module LLM-agnostic and unit-testable.

DROP_VERIFY_SYSTEM_PROMPT = (
    "You are auditing a software-change spec. A cheap validator flagged "
    "some todos as possibly REDUNDANT with functionality the codebase "
    "ALREADY has (marked `complete` in discovery). The validator uses only "
    "shallow token overlap and can be wrong — e.g. a FRONTEND todo can look "
    "like a BACKEND component because they share words, yet they are "
    "different work in different projects.\n\n"
    "For EACH flagged todo, decide: is it TRULY redundant (the described "
    "work already fully exists and building it would duplicate an "
    "already-complete component), or is it GENUINE work (a different "
    "project/layer, an extension, or not actually the same thing)?\n\n"
    "Default to KEEP when unsure — dropping real work is far worse than "
    "keeping a possible duplicate (a duplicate surfaces as a visible no-op "
    "PR; a wrong drop silently loses the feature).\n\n"
    'Output ONLY this JSON: {"redundant_todo_idxs": [<idx>, ...]} — the '
    "indexes you CONFIRM are truly redundant and safe to remove. Empty "
    "list means keep them all."
)


def build_drop_verification_prompt(
    spec_parsed: dict, dropped: list[Violation], discovery: dict,
) -> str:
    """Compose the user-side prompt listing each suspected-redundant todo
    (full description) alongside the `complete` component + evidence the
    validator matched it to, so the model can judge same-work-or-not."""
    inv = {
        (c.get("component") or "").strip(): c
        for c in (discovery.get("discovery_component_inventory") or [])
        if isinstance(c, dict)
    }
    todos = list(spec_parsed.get("todos") or [])
    lines: list[str] = ["Flagged todos:\n"]
    for v in dropped:
        idx = v.todo_idx
        if idx is None or not (0 <= idx < len(todos)):
            continue
        todo = todos[idx] if isinstance(todos[idx], dict) else {}
        desc = (todo.get("description") or "").strip()
        try:
            from v2.validators.spec_contract import _todo_project_ids
            pids = sorted(_todo_project_ids(todo))
        except Exception:
            pids = []
        comp_name = (v.details or {}).get("duplicates_component", "") \
            or (v.message or "")
        comp = inv.get(comp_name)
        ev = ", ".join(str(e) for e in (comp.get("evidence") or [])[:4]) \
            if isinstance(comp, dict) else ""
        notes = (comp.get("notes") or "").strip()[:200] \
            if isinstance(comp, dict) else ""
        lines.append(f"[todo idx {idx}]"
                     + (f" (project {pids})" if pids else ""))
        lines.append(f"  todo: {desc[:400]}")
        lines.append(f"  validator thinks it duplicates COMPLETE component "
                     f"«{comp_name}»")
        if notes:
            lines.append(f"    component notes: {notes}")
        if ev:
            lines.append(f"    component evidence: {ev}")
        lines.append("")
    lines.append(
        "Return the indexes that are TRULY redundant. When in doubt, KEEP "
        "(omit the index)."
    )
    return "\n".join(lines)


def parse_drop_verification(result: Any, candidate_idxs: set) -> set:
    """Parse the model's confirmation into the set of todo_idxs to actually
    drop. Robust to junk: only idxs the model returned AND that were in the
    candidate set survive. On unparseable output, returns the full candidate
    set (fail-safe = trust the heuristic, the pre-split behavior)."""
    try:
        data = result
        if isinstance(result, str):
            import json as _json
            s = result.strip()
            lo, hi = s.find("{"), s.rfind("}")
            data = _json.loads(s[lo:hi + 1]) if lo != -1 and hi != -1 else {}
        if not isinstance(data, dict):
            return set(candidate_idxs)
        raw = data.get("redundant_todo_idxs")
        if not isinstance(raw, list):
            return set(candidate_idxs)
        confirmed = {int(i) for i in raw if isinstance(i, (int, float))}
        # Only confirm within the candidates — the model can't invent drops.
        return confirmed & set(candidate_idxs)
    except Exception:
        return set(candidate_idxs)


def _truncate_on_boundary(text: str, limit: int) -> str:
    """Trim `text` to at most `limit` chars WITHOUT cutting mid-word.

    A blind `text[:limit]` slice (the old behaviour) chopped sentences in
    half — e.g. "...Emit a todo per inventory item. Use the " — leaking a
    half-thought AND, worse, sometimes severing a trailing `code` backtick
    so the downstream customer-safe sanitizer no longer recognised the
    leak. We prefer to cut at the last sentence end within the budget; if
    there is none, the last word boundary; only as a last resort a hard
    slice. A trailing ellipsis signals the trim."""
    s = (text or "").strip()
    if len(s) <= limit:
        return s
    window = s[:limit]
    # Prefer a sentence end (. ! ? including Arabic full stop ؟) — keeps the
    # message a complete thought.
    for sep in (". ", "! ", "? ", "؟ ", ".", "!", "?", "؟"):
        cut = window.rfind(sep)
        if cut >= limit // 2:  # don't collapse to a stub
            return window[: cut + len(sep)].strip()
    # Else fall back to the last whitespace, then hard slice.
    cut = window.rfind(" ")
    if cut >= limit // 2:
        return window[:cut].rstrip() + " …"
    return window.rstrip() + " …"


# Human-prose rewrites of LLM-facing validator messages. The validator's
# `message` is written FOR the repair LLM (it names internal fields like
# `coverage[]`, todo_type, edit_project_ids). When repair fails to converge
# and we must ask the CUSTOMER, we must NOT echo that text — we translate
# the violation's INTENT into a plain question. Unknown codes fall back to a
# generic, leak-free ask (NOT the raw message).
#
# 2026-07-02 founder escalation ("وين الأسئلة؟"): these templates said
# "a couple of areas still aren't accounted for" WITHOUT NAMING THE AREAS
# — a question about invisible items that no customer can answer. The
# violation's `details` carry the concrete component names (discovery
# inventory names, written in product language), so the question now
# LISTS them — each item gated by the streaming scrubber (same single
# source of truth; reject-to-drop, never rewrite). The templates below
# remain the no-safe-specifics fallback.
_QUESTION_BY_CODE: dict[str, str] = {
    "INVENTORY_GAPS_WITH_ZERO_TODOS": (
        "I found some areas that look incomplete but couldn't turn them into "
        "concrete steps. Could you tell me which part you want me to focus on "
        "first?"
    ),
    "INVENTORY_GAPS_PARTIALLY_COVERED": (
        "My plan covers most of what I found, but a couple of areas still "
        "aren't accounted for. Could you confirm whether those should be part "
        "of this change too, or left for later?"
    ),
}

# violation.details key that names the concrete gap items, per code.
_DETAILS_ITEMS_KEY: dict[str, str] = {
    "INVENTORY_GAPS_WITH_ZERO_TODOS": "gap_components",
    "INVENTORY_GAPS_PARTIALLY_COVERED": "uncovered_components",
}

_MAX_QUESTION_ITEMS = 4
_MAX_ITEM_CHARS = 70
# the grounded-clarification emit gate (spec_orchestrator._customer_safe_question)
# drops any question over 300 chars — a listed question must fit, or it is never sent
_MAX_LISTED_QUESTION_CHARS = 295
_PATHISH = re.compile(r"[\w.-]*[\\/][\w./\\-]*[\w-]|\b[\w-]+\.(?:cs|ts|tsx|js|jsx|py|pyi|cshtml|razor|sql|json|ya?ml|csproj|rst|md|toml|go|rb|java|kt|php)\b")
_ROUTEISH = re.compile(r"\b(?:GET|POST|PUT|PATCH|DELETE|HEAD|OPTIONS)\b\s*/\S*|(?:^|\s)/[\w{}:.-]+(?:/[\w{}:.-]+)*")

_GENERIC_QUESTION = (
    "I drafted a plan but need one detail to finalize it — could you confirm "
    "exactly what should change?"
)


def _safe_items_from(violation: Violation) -> list[str]:
    """Customer-safe gap names from a violation's details. Each item must
    pass the streaming scrubber (single source of truth) — an unsafe item
    is DROPPED, never rewritten. Empty result ⇒ caller uses the template."""
    key = _DETAILS_ITEMS_KEY.get((violation.code or "").strip())
    if not key:
        return []
    raw = (violation.details or {}).get(key) or []
    if not isinstance(raw, list):
        return []
    try:
        from v2.streaming.curate import scrub_label
    except Exception:  # noqa: BLE001
        return []  # no scrubber ⇒ no specifics — fail toward the template
    out: list[str] = []
    for item in raw:
        s = scrub_label(str(item or "")) or _area_label(str(item or ""), scrub_label)
        if not s or s in out:
            continue
        out.append(_truncate_on_boundary(s, _MAX_ITEM_CHARS))
        if len(out) >= _MAX_QUESTION_ITEMS:
            break
    return out


def _area_label(item: str, scrub) -> str:
    """2026-12-22 (pytest #14853 trial): an uncovered item that names a file
    ("Extend testing/typing_checks.py with assert_type checks …") failed the scrubber,
    so the customer got "a couple of areas still aren't accounted for" with nothing
    named. Name the AREA instead: every file path becomes its stem (no folder, no
    extension — the emit gate drops paths), backticks go; an HTTP route still drops
    the item (never rewritten into something else). Re-checked by the scrubber; if
    the prose still is not safe, the file stems alone are the label. '' = drop."""
    s = str(item or "").strip()
    if not s or _ROUTEISH.search(s):
        return ""
    stems = []

    def _stem(m) -> str:
        base = re.split(r"[\\/]", m.group(0))[-1].rsplit(".", 1)[0]
        stems.append(base)
        return base
    s = _PATHISH.sub(_stem, s).replace("`", "")
    s = re.sub(r"\s{2,}", " ", s).strip(" ,;:-")
    if s and scrub(s):
        return s
    names = [x for x in dict.fromkeys(stems) if x and scrub(x)]
    return ", ".join(names[:3])


# Every todo in the plan re-creates work discovery marked complete —
# usually an open PR nobody merged yet. Plain language, no validator
# vocabulary, and it tells the customer the ONE useful next step.
_ALREADY_COMPLETE_QUESTION = (
    "It looks like this was already built — there's a finished change "
    "waiting to be merged and deployed. Want me to point you to it, or "
    "is something still broken even after deploying it?"
)


def _question_from(violations: list[Violation]) -> str:
    """Turn residual blocking violations into ONE plain-language question.

    NEVER echoes a raw validator message: those are LLM-facing repair
    instructions that name internal fields. When the violation carries
    concrete gap names (discovery component names — product language),
    the question LISTS them so the customer knows exactly what they're
    being asked about; each item is scrubber-gated. Unknown codes / no
    safe items ⇒ the code template / generic ask. The caller still runs
    its own customer-safe sanitizer as a final backstop.
    """
    if not violations:
        return _GENERIC_QUESTION
    # Take the first blocking violation we have a human rewrite for; else
    # the first one's generic fallback. One question, never two stitched.
    chosen: Optional[str] = None
    for v in violations:
        mapped = _QUESTION_BY_CODE.get((v.code or "").strip())
        if mapped:
            items = _safe_items_from(v)
            if items:
                _key = _DETAILS_ITEMS_KEY[(v.code or "").strip()]
                _total = len((v.details or {}).get(_key) or [])
                return _listed_question(items, _total)
            chosen = mapped
            break
    if chosen is None:
        chosen = _GENERIC_QUESTION
    return _truncate_on_boundary(chosen, 240)


def _listed_question(items: list[str], total: int) -> str:
    """The named list + the choices, sized to pass the emit gate (<= 295 chars):
    items are shortened, then dropped from the end (counted in "+N more")."""
    head = "My plan doesn't cover these yet{more}:\n"
    tail = ("\nReply \"include\" to add them to this change, \"later\" to leave them out, "
            "or name the ones you want.")
    for per_item in (_MAX_ITEM_CHARS, 55, 40, 30):
        for n in range(len(items), 0, -1):
            shown = [_truncate_on_boundary(i, per_item) for i in items[:n]]
            more = f" (+{total - n} more)" if total > n else ""
            q = head.format(more=more) + "\n".join(f"• {i}" for i in shown) + tail
            if len(q) <= _MAX_LISTED_QUESTION_CHARS:
                return q
    return _truncate_on_boundary(head.format(more="") + f"• {items[0]}" + tail, _MAX_LISTED_QUESTION_CHARS)


def _veto_contract_producer_drops(spec_parsed: dict, drop_idxs: set, repairs: list) -> set:
    """Never strand a consumer (spec_ba1c98a5e, 2026-09-05): a todo that
    PRODUCES a contract endpoint for a surviving consumer is not dropped —
    dropping it ships a UI wired to a route nobody builds. If the endpoint
    truly pre-exists the executor concludes NO_CHANGES cheaply."""
    from v2.contracts.rebind import veto_producer_drops  # noqa: PLC0415
    kept, vetoes = veto_producer_drops(spec_parsed.get("contracts"), drop_idxs)
    if vetoes:
        repairs.append(f"drops_vetoed_contract_producer:{len(vetoes)}")
    return kept


def _drop_todos_and_rebind(spec_parsed: dict, todos: list, drop_idxs: set) -> dict:
    """Remove the dropped todos AND re-bind every contract party, every
    `dag[]` edge and every `coverage[]` addressee to the NEW indices through
    the SAME old→new map (`rebind_after_compaction` for contracts + dag — the
    contracts-only `rebind_after_drop` left dag[] at the old positions,
    2026-09-06 refutation; `rebind_coverage_after_drop` for coverage, audit
    item 5); a contract whose producer/last consumer was dropped binds nobody
    and is removed, a dag edge touching a dropped todo is removed, a coverage
    row naming a dropped todo loses its addressee. Returns a shallow copy;
    never mutates the input."""
    from v2.contracts.rebind import (  # noqa: PLC0415
        REJECTION_KEY,
        rebind_after_compaction,
        rebind_coverage_after_drop,
    )
    out = dict(spec_parsed)
    kept_old = [i for i in range(len(todos)) if i not in drop_idxs]
    out["todos"] = [t for i, t in enumerate(todos) if i not in drop_idxs]
    rebind_after_compaction(out, [i for i in range(len(todos)) if i not in drop_idxs], len(todos))
    out.pop(REJECTION_KEY, None)   # producer drops are vetoed upstream (_veto_contract_producer_drops)
    if isinstance(out.get("coverage"), list):
        out["coverage"] = rebind_coverage_after_drop(out.get("coverage"), todos, kept_old)
    return out


async def repair_spec(
    *,
    spec_parsed: dict,
    discovery: dict,
    llm_repass: Optional[Callable[[dict, list[Violation], dict], Awaitable[dict]]] = None,
    verify_drops: Optional[Callable[[dict, list[Violation], dict], Awaitable[set]]] = None,
    intent_judge: Optional[Callable[[dict], Awaitable[list]]] = None,
    explicit_classifier: Optional[Callable[[list], dict]] = None,
    max_attempts: Optional[int] = None,
) -> RepairOutcome:
    """The funnel. Returns a RepairOutcome the caller obeys — never a raw
    validator error.

    Flow:
      1. deterministic repairers (+ the auto-repairs already baked into
         validation/parsing) → re-check blocking.
      2. while blocking and attempts < N and llm_repass given:
           feed (spec, blocking violations, discovery) to llm_repass → it
           returns a revised parsed spec; re-run deterministic + re-check.
      3. blocking gone → confirm+actuate drops (see below) → action="ship".
         still blocking → action="clarify" with ONE question.

    `llm_repass(spec_parsed, blocking, discovery) -> revised_spec_parsed` is
    supplied by the worker (it owns the LLM call + heartbeat); this module
    stays pure/LLM-agnostic so it's unit-testable. When llm_repass is None
    (e.g. deterministic-only contexts/tests), step 2 is skipped.

    `verify_drops(spec_parsed, dropped, discovery) -> set[int]` is the
    detector/decider split for the DROP tier (2026-07-04 signup incident,
    spec_0c9e3279). A drop is a strict, silent, irreversible deletion of a
    customer's todo, driven by weak heuristics (token overlap, routing).
    Those heuristics are DETECTORS, not deciders: before a todo is removed,
    the LLM that wrote the spec — with full context the heuristic lacks —
    confirms whether it is truly redundant. verify_drops receives the
    suspected-drop violations and returns the set of todo_idxs it CONFIRMS
    should be dropped; unconfirmed suspects survive. Fail-safe: when
    verify_drops is None (tests / deterministic contexts) OR it raises, we
    fall back to trusting the heuristic — the pre-split behavior — so this
    can only ever SAVE a wrongly-flagged todo, never delete an extra one.
    """
    cap = max_attempts if max_attempts is not None else _max_attempts()
    cap = max(0, cap)

    repairs = list(_run_deterministic_repairers(spec_parsed, discovery))
    blocking = _blocking(spec_parsed, discovery)

    attempts = 0
    while blocking and llm_repass is not None and attempts < cap:
        attempts += 1
        try:
            revised = await llm_repass(spec_parsed, blocking, discovery)
        except Exception:
            break  # a failed re-pass must not crash the funnel
        if not isinstance(revised, dict) or not revised:
            break
        spec_parsed = revised
        repairs += list(_run_deterministic_repairers(spec_parsed, discovery))
        blocking = _blocking(spec_parsed, discovery)

    # ── Intent-coverage re-do (QUALITY v3, axis 1: understand the ask) ──
    # Structural blocking may be gone, but did the spec actually COVER the
    # customer's every ask? A confident MISS (intent_judge, already floored) is
    # a blocking-EQUIVALENT: regenerate with the missed asks as feedback. Same
    # bounded budget, same never-return-error contract (block → internal redo).
    # The synthetic Violations only carry the message into the re-pass's
    # feedback; they never pass through decide(), so no code-enforcement risk.
    if intent_judge is not None and llm_repass is not None:
        try:
            _misses = await intent_judge(spec_parsed)
        except Exception:
            _misses = []
        _i_attempts = 0
        while _misses and _i_attempts < cap:
            _i_attempts += 1
            attempts += 1
            _synth = [
                Violation(code="INTENT_MISSING", severity="block",
                          message=("The customer asked for this but NO todo "
                                   f"covers it — add a todo for: {m}"))
                for m in list(_misses)[:8]
            ]
            try:
                revised = await llm_repass(spec_parsed, _synth, discovery)
            except Exception:
                break
            if not isinstance(revised, dict) or not revised:
                break
            spec_parsed = revised
            repairs += list(_run_deterministic_repairers(spec_parsed, discovery))
            try:
                _misses = await intent_judge(spec_parsed)
            except Exception:
                _misses = []
        blocking = _blocking(spec_parsed, discovery)  # re-check structural after regen

    # ── Contract-enrichment re-do (QUALITY v3 Tier 1b: pin the treaty EARLY) ──
    # A consumer-facing HTTP contract with an untyped response can't be
    # response-verified — producer/consumer are free to invent different field
    # names (prod spec_77d21d). Rather than ship it and catch the drift at
    # finalize (expensive) or REJECT the customer (violates I1), redo spec-gen
    # to PIN the response shape. Pure richness trigger; the enrichment feedback
    # already rides inside llm_repass (contract_richness_violations). Bounded to
    # 2 passes — if the model still can't type it (genuinely-unknown shape),
    # ship and let the finalize-time treaty/net (Tier 1a) backstop the drift.
    # Serial+enrich, never reject.
    if llm_repass is not None:
        try:
            from v2.contracts.richness import (
                cross_project_untyped_http_contracts,
                response_untyped_consumer_contracts,
                weak_method_http_contracts,
            )
            # A contract whose METHOD is ANY/blank pins nothing either — fold it
            # into the same bounded enrichment re-prompt as an untyped response
            # (2026-08-16: prod contracts came out method:"ANY" + 0 fields, so the
            # live enforcement had nothing concrete to enforce).
            _weak_m = weak_method_http_contracts(spec_parsed.get("contracts") or [])
            _thin = list(dict.fromkeys(
                response_untyped_consumer_contracts(
                    spec_parsed.get("contracts") or []) + _weak_m))
            # STEP A (2026-07-08, cross-project enforce): a cross-project HTTP
            # endpoint's response is MANDATORY to pin — two repos + two
            # independent executions have nothing but the treaty to agree on,
            # so shipping it loose is the spec_9b1888 drift class. Give those a
            # firmer pin budget (3 vs 2) so the treaty is far likelier to exist
            # by finalize; still bounded + ship-loose (I1) — if the model truly
            # can't type it, finalize enforce-repair (Phase C) still catches +
            # repairs on the real code, never a customer reject.
            _xproj_thin = cross_project_untyped_http_contracts(
                spec_parsed.get("contracts") or [])
        except Exception:
            _thin = []
            _xproj_thin = []
        _c_cap = min(cap, 3 if _xproj_thin else 2)
        _c_attempts = 0
        while _thin and _c_attempts < _c_cap:
            _c_attempts += 1
            attempts += 1
            # Order the redo so cross-project endpoints (mandatory pin) come
            # first — they carry the higher correctness stakes.
            _xset = set(_xproj_thin)
            _wset = set(_weak_m)
            _ordered = ([c for c in _thin if c in _xset]
                        + [c for c in _thin if c not in _xset])
            _synth = [
                Violation(code="CONTRACT_THIN", severity="block",
                          message=_contract_enrich_message(cid, _wset, _xset))
                for cid in _ordered[:6]
            ]
            try:
                revised = await llm_repass(spec_parsed, _synth, discovery)
            except Exception:
                break
            if not isinstance(revised, dict) or not revised:
                break
            spec_parsed = revised
            repairs += list(_run_deterministic_repairers(spec_parsed, discovery))
            try:
                _weak_m = weak_method_http_contracts(
                    spec_parsed.get("contracts") or [])
                _thin = list(dict.fromkeys(
                    response_untyped_consumer_contracts(
                        spec_parsed.get("contracts") or []) + _weak_m))
                _xproj_thin = cross_project_untyped_http_contracts(
                    spec_parsed.get("contracts") or [])
            except Exception:
                _thin = []
                _xproj_thin = []
                _weak_m = []
        blocking = _blocking(spec_parsed, discovery)  # re-check structural after regen

    all_viol = validate_spec_contract(
        spec_parsed=spec_parsed,
        inventory=(discovery.get("discovery_component_inventory") or []),
        affected_project_ids=(discovery.get("discovery_affected_project_ids") or []),
    )

    if not blocking:
        # ── Actuate the drop tier (2026-07-03) ─────────────────────
        # decide() has ALWAYS returned dropped-todo verdicts, and no
        # caller ever acted on them — which is how a spec whose 5 todos
        # all duplicated already-merged PRs shipped as a full do-over
        # plan. Strict-enforced drop violations now remove their todos
        # here; if NOTHING survives, the honest outcome is "this is
        # already built" — one clarify, not duplicate work.
        decision = decide(all_viol)
        todos = list(spec_parsed.get("todos") or [])
        drop_idxs = {i for i in decision.dropped_todo_idxs
                     if isinstance(i, int) and 0 <= i < len(todos)}
        # ── Detector → decider: confirm drops with the LLM before we act.
        # The heuristics that flagged these todos (token overlap, routing)
        # are DETECTORS. An irreversible deletion needs the spec-author LLM
        # to confirm the todo is genuinely redundant. Only confirmed idxs
        # are dropped; the rest survive. Fail-safe: no verifier or an error
        # ⇒ trust the heuristic (pre-split behavior) — never delete more.
        if drop_idxs and verify_drops is not None:
            try:
                confirmed = await verify_drops(
                    spec_parsed, list(decision.dropped), discovery,
                )
                confirmed_idxs = {
                    i for i in (confirmed or set())
                    if isinstance(i, int) and 0 <= i < len(todos)
                }
                saved = drop_idxs - confirmed_idxs
                if saved:
                    repairs.append(f"drops_saved_by_verify:{len(saved)}")
                drop_idxs = drop_idxs & confirmed_idxs
            except Exception:
                # Verifier failed — keep the heuristic's verdict unchanged.
                repairs.append("drop_verify_failed_kept_heuristic")
        drop_idxs = _veto_contract_producer_drops(spec_parsed, drop_idxs, repairs)
        if todos and drop_idxs and len(drop_idxs) >= len(todos):
            return RepairOutcome(
                action="clarify", spec_parsed=spec_parsed, attempts=attempts,
                repairs_applied=tuple(repairs),
                residual=tuple(decision.dropped),
                question=_ALREADY_COMPLETE_QUESTION,
                log=summarize(all_viol),
            )
        if drop_idxs:
            spec_parsed = _drop_todos_and_rebind(spec_parsed, todos, drop_idxs)
            repairs.append(f"dropped_todos:{len(drop_idxs)}")
        return RepairOutcome(
            action="ship", spec_parsed=spec_parsed, attempts=attempts,
            repairs_applied=tuple(repairs), log=summarize(all_viol),
        )

    # ── Explicit-requirement coverage: NEVER defer what the customer stated ──
    # (2026-07-17 dumb-clarify incident, spec_fc60c92e). When the ONLY residual
    # block is under-coverage of discovery gaps that map to the customer's
    # EXPLICIT request, we must not ask them to approve including their own
    # numbered points — that is exactly the move spec_generator's prompt forbids
    # ("NEVER ask 'should these be part of this change, or left for later?'
    # about items they themselves reported"). Escalation (upstream) already
    # tried the strong model; a residual here is most often the coverage
    # NAME-MATCH missing a todo that actually exists. `explicit_classifier`
    # (supplied by the caller, closes over the request text) splits the
    # uncovered components; flag-gating lives at the call site (None ⇒ legacy).
    if explicit_classifier is not None:
        _inv = [v for v in blocking if v.code == "INVENTORY_GAPS_PARTIALLY_COVERED"]
        _other = [v for v in blocking if v.code != "INVENTORY_GAPS_PARTIALLY_COVERED"]
        if _inv and not _other:
            _uncov = list((_inv[0].details or {}).get("uncovered_components") or [])
            try:
                _split = explicit_classifier(_uncov) or {}
            except Exception:
                _split = {}
            _explicit = list(_split.get("explicit") or [])
            _adjacent = list(_split.get("adjacent") or [])
            if _explicit and not _adjacent:
                # Every uncovered item is an explicit ask → ship the best plan,
                # never defer. The acceptance criteria already encode all points
                # and the red→green / execution gates hold the line downstream.
                return RepairOutcome(
                    action="ship", spec_parsed=spec_parsed, attempts=attempts,
                    repairs_applied=tuple(repairs)
                    + (f"explicit_coverage_shipped_not_deferred:{len(_explicit)}",),
                    log=summarize(all_viol),
                )
            if _explicit and _adjacent:
                # Mixed → clarify ONLY about genuinely-adjacent discovered scope;
                # the explicit asks stay in scope, never offered for deferral.
                _adj_viol = Violation(
                    code=_inv[0].code, severity=_inv[0].severity,
                    message=_inv[0].message, todo_idx=_inv[0].todo_idx,
                    details={**(_inv[0].details or {}),
                             "uncovered_components": _adjacent,
                             "uncovered_count": len(_adjacent)},
                )
                return RepairOutcome(
                    action="clarify", spec_parsed=spec_parsed, attempts=attempts,
                    repairs_applied=tuple(repairs)
                    + (f"explicit_kept_adjacent_clarified:{len(_explicit)}/{len(_adjacent)}",),
                    residual=(_adj_viol,),
                    question=_question_from([_adj_viol]), log=summarize(all_viol),
                )
            # all-adjacent (or classifier empty) ⇒ fall through to legacy clarify

    return RepairOutcome(
        action="clarify", spec_parsed=spec_parsed, attempts=attempts,
        repairs_applied=tuple(repairs), residual=tuple(blocking),
        question=_question_from(blocking), log=summarize(all_viol),
    )


def _max_attempts() -> int:
    try:
        return max(0, int(os.getenv("SQ_SPEC_REPAIR_MAX_ATTEMPTS", "3")))
    except (TypeError, ValueError):
        return 3
