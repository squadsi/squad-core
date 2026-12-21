"""v2/validators/spec_contract — canonical spec-vs-inventory validator.

The 2026-05-27 incident roadmap (see project_atlas_architecture_doctrine
and the duplicate-work bug post-mortem): spec_gen has accumulated THREE
ad-hoc post-hoc backstops in spec_orchestrator (inventory-contradiction,
duplicate-work, routing-contradiction) — each detecting a different way
the LLM ignored prose-only instructions, each with its own regenerate
+ judge LLM call. That's firefighting, not architecture.

This module is the canonical replacement. One pure function inspects
the spec against discovery's inventory + affected_pids and returns a
list of `Violation` objects. No LLM calls. No side effects. No DB
writes. The caller decides what to do — currently:

  Phase 3 (now): shadow mode — log violations, enforce nothing.
                 Gather data on how often each violation fires
                 alongside the existing backstops' decisions.
  Phase 4 (later): enforce — once shadow shows parity, validator
                 violations trigger the regenerate-then-drop path
                 and the three backstops get deleted.

## Violation taxonomy

Severity tiers (advisory only in shadow mode):

  block   — spec must not execute (e.g. zero todos despite real gaps)
  drop    — specific todo must be removed (e.g. duplicates `complete`)
  warn    — soft signal worth surfacing (e.g. acceptance missing)

Codes:

  INVENTORY_GAPS_WITH_ZERO_TODOS  block
    Discovery's inventory has partial/broken/missing items but spec
    emitted 0 todos. Caught today by the inventory-contradiction
    backstop.

  INVENTORY_GAPS_PARTIALLY_COVERED  block
    Discovery's inventory has N partial/broken/missing items but the
    spec only addresses M of them where M < N. Detected via the new
    `coverage[]` field on submit_spec (each gap component MUST have
    a `coverage` entry with `addressed_by_todo` non-empty). When
    `coverage` is omitted, falls back to a heuristic: if any
    `partial`/`missing`/`broken` component's distinctive tokens don't
    appear in ANY todo description, that component is dropped.

    Catches the "aggressive same-project merge" failure pattern
    (2026-06-09 incident — Magic Block spec spec_a054f34d75364d7e):
    discovery flagged 8 incomplete components, spec coalesced to 4
    todos by merging same-project items. The dropped step types
    (Upsell, Downsell) became invisible to the customer.

  TODO_DUPLICATES_COMPLETE        drop
    Todo description appears to re-create a component the inventory
    marked `complete`. Caught today by the duplicate-work backstop.
    Detection is heuristic (deterministic keyword overlap) here —
    intentionally imperfect, so we can compare against the LLM
    judge's calls in shadow mode.

  TODO_ROUTING_OUT_OF_SCOPE       drop
    Todo's edit_project_ids contains a pid not in
    discovery.affected_project_ids. Caught today by the
    routing-contradiction backstop.

  TODO_MISSING_REQUIRED_FIELD     drop
    Todo has empty description or no project_ids. Schema check.

  AFFECTED_PROJECT_DROPPED        warn
    A pid in discovery.affected_project_ids is touched by ZERO todos.
    Partially caught by routing-contradiction.

## Detection notes

The duplicate-of-complete check here uses keyword overlap, not an LLM
judge. Why:

  - The LLM judge in spec_orchestrator._judge_duplicate_todos costs
    ~$0.005 and ~3s per spec; this validator is meant to run on
    EVERY spec (shadow mode) — keeping it free + fast matters.
  - Determinism beats accuracy for the shadow-vs-LLM comparison: we
    want to see WHERE the two disagree, which is impossible if both
    are LLMs with different prompts.
  - When a `complete` component's name + notes share a distinctive
    technical token with a todo description (e.g. "Lead Engine",
    "LeadEvent", "Rate System"), that IS strong signal. We
    deliberately keep false-positive rate higher than false-negative
    here — shadow mode means we're just reporting, not blocking.
"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from typing import Any, Optional

# ── Public types ─────────────────────────────────────────────────────

@dataclass(frozen=True)
class Violation:
    """One contract violation. Frozen so callers can safely use these
    in sets / as dict keys when comparing shadow vs enforcement."""
    code: str
    severity: str         # 'block' | 'drop' | 'warn'
    message: str
    todo_idx: Optional[int] = None
    details: dict[str, Any] = field(default_factory=dict)


# ── Detection helpers ────────────────────────────────────────────────

# Generic English filler words that match too many things to be
# distinctive. Skipping them prevents "Status System" → "system" from
# matching every todo that mentions "system".
_STOPWORDS = frozenset({
    "a", "an", "and", "or", "of", "the", "for", "to", "in", "on",
    "with", "by", "from", "as", "at", "is", "are", "be", "was", "were",
    "system", "module", "feature", "support", "logic", "data",
    "service", "method", "function", "endpoint", "table", "field",
    "value", "list", "info", "type", "flow", "tracking", "storage",
})

# Token = run of [A-Za-z0-9_]. Matches English / camelCase / snake_case
# words; deliberately won't match Arabic / Turkish characters (which
# we treat as language-specific noise — distinctive code tokens are
# almost always English in this codebase).
_TOKEN_RE = re.compile(r"[A-Za-z][A-Za-z0-9_]+")


def _component_distinctive_tokens(component: dict) -> set[str]:
    """Build the set of distinctive tokens for one `complete`
    component. Pulled from component_name + notes, lowercased,
    stopwords removed, length >= 4 (to avoid "id", "set", etc.).
    """
    if not isinstance(component, dict):
        return set()
    name = component.get("component", "") or ""
    notes = component.get("notes", "") or ""
    tokens = set()
    for blob in (name, notes[:200]):
        for m in _TOKEN_RE.finditer(blob):
            tok = m.group(0).lower()
            if len(tok) >= 4 and tok not in _STOPWORDS:
                tokens.add(tok)
    return tokens


# ── Evidence-based deterministic coverage credit (2026-06-18) ─────────
# A gap the model didn't write a coverage[] entry for is still genuinely
# COVERED when one todo implements it AND a sibling gap (same code path)
# IS credited to that todo. We detect this deterministically from the
# discovery `evidence` files — zero LLM. Guarded hard against over-credit
# (file-level evidence can't, alone, prove same-change). Shadow-first via
# coverage-evidence-credit (default OFF → log, don't change the verdict).
# See the full rule in _evidence_auto_credit.

# Infra/structural filename tokens that two UNRELATED gaps routinely share
# (e.g. SignupController + RateLimitController both → "controller"). Token
# affinity must NOT trigger on these — only on a real feature token like
# "nationalid". Distinct from _STOPWORDS (which is for prose) and from
# Path-2's _shared_filler (which would wrongly eat "nationalid" because it
# appears in both create+update gaps — exactly the token we need).
_INFRA_FILLER = frozenset({
    "controller", "service", "endpoint", "model", "handler",
    "repository", "field", "component", "view", "route", "page",
})

_WORK_STATUSES = frozenset({"missing", "partial", "broken"})


def _norm_evidence(paths) -> frozenset[str]:
    """Normalize a list of evidence file paths for subset comparison:
    trim, collapse repeated slashes, strip leading/trailing '/'. Case is
    PRESERVED (paths are case-sensitive on real filesystems — User.cs is
    not user.cs). Non-str / empty entries dropped."""
    out = set()
    for p in (paths or []):
        if not isinstance(p, str):
            continue
        q = re.sub(r"/{2,}", "/", p.strip()).strip("/")
        if q:
            out.add(q)
    return frozenset(out)


def _evidence_auto_credit(
    uncovered: list[dict],
    covered_to_todo: list[tuple[dict, str]],
) -> dict[str, str]:
    """Deterministically credit uncovered gaps whose evidence + tokens prove
    they're implemented by a todo that already covers a sibling gap.

    `uncovered`: gap dicts (component/status/notes/evidence) with NO valid
        coverage entry.
    `covered_to_todo`: (gap dict, todo_key) for every gap that DID resolve
        to a todo — todo_key is the matched title or id.

    Returns {uncovered_component_name: covering_todo_key} for each gap that
    earns credit under ALL three guards:
      1. evidence ⊆ : the gap's (non-empty) evidence files are a subset of
         the union of evidence of covered gaps mapped to that todo.
      2. token affinity : the gap shares ≥1 distinctive token (raw
         _component_distinctive_tokens, minus _INFRA_FILLER) with a covered
         sibling on that todo — so "create/update nationalId" credit each
         other but "rate-limiting" can't piggyback on a shared file.
      3. status compatibility : both gap and sibling are needs-work
         (missing/partial/broken); a `complete` component never credits.

    Pure + side-effect-free. Caller decides shadow-vs-enforce.
    """
    if not uncovered or not covered_to_todo:
        return {}

    # Per covering todo: union of covered-sibling evidence + the siblings.
    todo_ev: dict[str, set[str]] = {}
    todo_siblings: dict[str, list[dict]] = {}
    for g, tkey in covered_to_todo:
        if not isinstance(g, dict) or not tkey:
            continue
        if (g.get("status") or "") not in _WORK_STATUSES:
            continue  # a complete sibling can't lend coverage
        todo_ev.setdefault(tkey, set()).update(_norm_evidence(g.get("evidence")))
        todo_siblings.setdefault(tkey, []).append(g)

    credited: dict[str, str] = {}
    for g in uncovered:
        if not isinstance(g, dict):
            continue
        name = (g.get("component") or "").strip()
        if not name:
            continue
        if (g.get("status") or "") not in _WORK_STATUSES:
            continue  # guard 3
        g_ev = _norm_evidence(g.get("evidence"))
        if not g_ev:
            continue  # guard 1: empty evidence NEVER credits (∅⊆X is vacuous)
        g_tokens = _component_distinctive_tokens(g) - _INFRA_FILLER
        for tkey, ev_union in todo_ev.items():
            if not g_ev <= ev_union:
                continue  # guard 1: subset
            # guard 2: distinctive-token affinity with a covered sibling
            if not any(
                g_tokens & (_component_distinctive_tokens(s) - _INFRA_FILLER)
                for s in todo_siblings.get(tkey, [])
            ):
                continue
            credited[name] = tkey
            break
    return credited


def _todo_description_tokens(desc: str) -> set[str]:
    """Same tokenization as components — let us compare apples to
    apples even when the todo is in Arabic with English technical
    terms (the actual production pattern)."""
    if not desc:
        return set()
    return {
        m.group(0).lower()
        for m in _TOKEN_RE.finditer(desc)
        if len(m.group(0)) >= 4 and m.group(0).lower() not in _STOPWORDS
    }


def _todo_project_ids(todo: dict) -> set[str]:
    """The set of project ids a todo edits, read from the same keys the
    routing check uses (`edit_project_ids` / `project_ids`, on the todo or
    its `data`). Empty set = the todo didn't declare a project."""
    pids: set[str] = set()
    data = todo.get("data") if isinstance(todo.get("data"), dict) else {}
    for src in (todo, data):
        for key in ("edit_project_ids", "project_ids"):
            for p in (src.get(key) or []):
                if p:
                    pids.add(str(p).strip())
    return pids


def _component_project_ids(component: dict) -> set[str]:
    """The projects a `complete` component lives in, inferred from its
    discovery `evidence` file paths (formatted `proj_<id>/...`). Empty
    set = discovery gave no path-level evidence, so the project is
    unknown."""
    pids: set[str] = set()
    for path in (component.get("evidence") or []):
        head = str(path or "").strip().lstrip("/").split("/", 1)[0]
        if head.startswith("proj_"):
            pids.add(head)
    return pids


def _corpus_filler_tokens(components: list[dict]) -> frozenset[str]:
    """Tokens that recur across ≥2 of the complete components — boilerplate
    in THIS spec's vocabulary (e.g. 'register', 'account' when many
    components are auth-related). Corpus-derived, not a hand-maintained
    denylist: distinctiveness is measured against the data at hand, so it
    self-calibrates per spec instead of chasing new false-positive words.
    Mirrors the `_shared_filler` technique used by the coverage detector.
    """
    counts: dict[str, int] = {}
    for comp in components:
        for tok in _component_distinctive_tokens(comp):
            counts[tok] = counts.get(tok, 0) + 1
    return frozenset(tok for tok, n in counts.items() if n >= 2)


# Source extensions we reduce an evidence path to a distinctive file STEM for.
_SRC_EXT = (".ts", ".tsx", ".js", ".jsx", ".cs", ".py", ".html", ".vue",
            ".java", ".php", ".rb", ".go", ".kt", ".swift", ".scss", ".razor")
# First path-segment prefixes too generic to be an identity signal.
_GENERIC_STEM_PREFIXES = frozenset({"index", "app", "main", "root", "base"})


def _component_evidence_stems(component: dict) -> set[str]:
    """Normalized file STEMS from a `complete` component's evidence paths — a
    high-precision identity signal. A todo that writes out the same file name
    (`cart.service`, `shopping-basket.component`) is editing that exact
    already-complete code. Token overlap on component *names* is weak and
    Arabic-diluted; a literal filename match is not, and it cannot cross the
    frontend↔backend boundary that broke spec_0c9e3279. Generic roots
    (index/app/main) are excluded so a common filename can't fake a duplicate."""
    out: set[str] = set()
    for path in (component.get("evidence") or []):
        base = str(path or "").strip().rstrip("/").split("/")[-1]
        low = base.lower()
        for ext in _SRC_EXT:
            if low.endswith(ext):
                low = low[: -len(ext)]
                break
        norm = re.sub(r"[^a-z0-9]", "", low)
        first = re.split(r"[.\-_]", low)[0] if low else ""
        if len(norm) >= 8 and first not in _GENERIC_STEM_PREFIXES:
            out.add(norm)
    return out


def _todo_names_evidence_stem(desc: str, stems: set[str]) -> set[str]:
    """Which evidence stems the todo description literally names, matched on a
    normalized (alnum-only) form so `CartService.applyCoupon()` matches
    `cart.service` and `shopping-basket.component` matches its file."""
    if not stems or not desc:
        return set()
    norm = re.sub(r"[^a-z0-9]", "", desc.lower())
    return {s for s in stems if s and s in norm}


def _todo_duplicates_complete(
    todo: dict, complete_components: list[dict], *, min_overlap: int = 2,
    corpus_filler: frozenset[str] = frozenset(),
) -> Optional[dict]:
    """Does this todo genuinely duplicate an already-`complete` component?

    Returns the matched component dict (with extra '_overlap_tokens'
    key) when the match is corroborated, else None.

    ── Why this is more than raw token overlap ──────────────────────────
    Dropping a todo is a strict, silent, irreversible action (repair.py
    removes it from the spec). The underlying signal — shared ASCII
    tokens between a todo description and a component name/notes — is
    weak and has failed in BOTH directions:
      • 2026-07-03 (spec_2038811e): too weak → 5 real duplicates shipped
        as a full do-over of already-open PRs.
      • 2026-07-04 (spec_0c9e3279): too strong → a *frontend* signup todo
        was dropped as a duplicate of a *backend* "phone OTP" component,
        shipping a backend-only spec that silently lost the UI.
    The lesson isn't "pick a softer severity" (that just re-opens the
    other incident). It's that a weak signal must be CORROBORATED before
    it takes a hard action. We require two independent forms of evidence
    that the todo and the component are the same work:

      1. SAME PROJECT (deterministic fact, not a guess). A todo scoped to
         project B cannot duplicate a component whose evidence lives in
         project A — different codebases. Only enforced when both sides
         declare a project; unknown-on-either-side falls through so we
         never *introduce* a missed drop on legacy specs without evidence
         paths.
      2. DISTINCTIVE overlap. The shared tokens must include at least one
         real feature token — not generic infra filler ('controller',
         'service', 'page', …) NOR a token that recurs across this spec's
         other complete components (corpus filler, e.g. 'register' when
         many components are auth-related). Production descriptions are
         usually Arabic with a few leaked English tokens (`_TOKEN_RE` is
         ASCII-only), so an overlap of just {'controller', 'register'} is
         exactly the coincidence that dropped the signup UI. `corpus_filler`
         is derived from the components themselves (see _corpus_filler_tokens)
         so distinctiveness self-calibrates per spec, not via a denylist.
    """
    weak = _INFRA_FILLER | corpus_filler
    desc = (todo.get("description") or "").strip()
    if not desc:
        return None
    desc_tokens = _todo_description_tokens(desc)
    if not desc_tokens:
        return None
    todo_pids = _todo_project_ids(todo)
    best_match: Optional[dict] = None
    best_overlap: set[str] = set()
    for comp in complete_components:
        # Corroboration 1 — same project. Skip only when BOTH sides name a
        # project and they don't intersect (a proven cross-project pair).
        comp_pids = _component_project_ids(comp)
        if todo_pids and comp_pids and not (todo_pids & comp_pids):
            continue
        comp_tokens = _component_distinctive_tokens(comp)
        overlap = desc_tokens & comp_tokens
        # Corroboration 1b — the todo literally NAMES this complete component's
        # evidence file (writes out `cart.service` / `shopping-basket.component`).
        # A high-precision identity match: with same-project already proven it
        # stands on its own, so a `complete` component is respected even when the
        # description is mostly Arabic and token overlap is diluted (the miss on
        # spec_90624b — 3 todos re-edited complete cart/basket/payment code).
        stem_hits = _todo_names_evidence_stem(desc, _component_evidence_stems(comp))
        if stem_hits:
            best_match = dict(comp)
            best_match["_overlap_tokens"] = sorted(overlap)
            best_match["_evidence_files"] = sorted(stem_hits)
            return best_match  # decisive file-identity match — stop scanning
        if not comp_tokens:
            continue
        if len(overlap) < min_overlap:
            continue
        # Corroboration 2 — distinctive, not filler-only. An overlap made
        # entirely of structural nouns or this-spec boilerplate is not
        # evidence of the same work; require a real feature token to remain.
        if not (overlap - weak):
            continue
        if len(overlap) > len(best_overlap):
            best_overlap = overlap
            best_match = dict(comp)
            best_match["_overlap_tokens"] = sorted(overlap)
    return best_match


# ── The validator ────────────────────────────────────────────────────

def _component_project(c: dict) -> str:
    """The project a component lives in: explicit `project_id`, else derived
    from the first evidence path `<project_id>/<repo>/<path>`. '' = unknown."""
    pid = str(c.get("project_id") or "").strip()
    if pid:
        return pid
    for ev in (c.get("evidence") or []):
        first = str(ev or "").strip().lstrip("/")
        if "/" in first:
            return first.split("/", 1)[0]
    return ""


def _gaps_in_scope(
    all_gaps: list[dict], affected: set[str],
) -> tuple[list[dict], list[str]]:
    """Drop gaps in a project the request never touched (spec_0e908e6f,
    2026-07-13): counting them makes the coverage check ask the customer
    "should I build this too?" about a surface they never requested (New-Panel /
    Student-Portal UIs for a panel-tickets request). Only drop when we can PROVE
    out-of-scope — the gap's project is KNOWN and not among the affected
    projects. Unknown-project gaps are KEPT (positive-evidence: never hide a
    possibly-in-scope drop — the Magic-Block under-coverage guard stays intact).
    When `affected` is empty (discovery didn't decide scope) nothing is dropped.
    Returns (kept_gaps, dropped_component_names)."""
    if not affected:
        return all_gaps, []
    kept: list[dict] = []
    dropped: list[str] = []
    for c in all_gaps:
        pid = _component_project(c)
        if pid and pid not in affected:
            dropped.append(c.get("component", "") or "?")
        else:
            kept.append(c)
    return kept, dropped


def validate_spec_contract(
    *,
    spec_parsed: dict,
    inventory: list[dict],
    affected_project_ids: list[str],
) -> list[Violation]:
    """Return all contract violations between the spec and discovery.

    Args:
      spec_parsed: the dict returned by spec_generator.generate_spec()
        in result["parsed"] — at minimum `todos`, `acceptance_criteria`.
      inventory: discovery's component_inventory (list of dicts with
        `component`, `status`, `notes`). May be empty if discovery
        was skipped / failed.
      affected_project_ids: discovery's authoritative project routing.
        May be empty if discovery didn't decide.

    Returns:
      List of Violation. Empty list = no contract violations detected.
      Order is stable: block first, then drop (in todo_idx order),
      then warn — so log lines are diff-friendly across reruns.
    """
    out: list[Violation] = []

    todos = list(spec_parsed.get("todos") or [])
    completes = [
        c for c in (inventory or [])
        if isinstance(c, dict) and c.get("status") == "complete"
        and c.get("component")
    ]
    affected = {str(p).strip() for p in (affected_project_ids or []) if p}
    _all_gaps = [
        c for c in (inventory or [])
        if isinstance(c, dict)
        and c.get("status") in ("partial", "broken", "missing")
    ]
    gaps, _dropped_out_of_scope = _gaps_in_scope(_all_gaps, affected)

    # ── block-severity ──────────────────────────────────────────────
    if gaps and not todos:
        out.append(Violation(
            code="INVENTORY_GAPS_WITH_ZERO_TODOS",
            severity="block",
            message=(
                f"Discovery flagged {len(gaps)} inventory gaps "
                f"(partial/broken/missing) but spec emitted 0 todos. "
                f"Incomplete components ARE work."
            ),
            details={
                "gap_count": len(gaps),
                "gap_components": [
                    g.get("component", "") for g in gaps if g.get("component")
                ][:20],
            },
        ))

    # 2026-06-09 — partial-coverage detector
    #
    # The "aggressive same-project merge" failure pattern: discovery
    # flags 8 incomplete components, spec coalesces to 4 todos by
    # merging same-project items. The dropped components become
    # invisible to the customer. See Magic Block incident
    # spec_a054f34d75364d7e (8 step types asked → 4 todos shipped,
    # Upsell and Downsell dropped silently).
    #
    # Two-stage detection:
    #
    #   (1) PREFERRED — spec emitted the new `coverage[]` field.
    #       Each gap component MUST have a coverage entry with
    #       addressed_by_todo non-empty AND addressed_by_todo MUST
    #       match an existing todo title. This is the strict, accurate
    #       path — no false positives because the LLM did the mapping.
    #
    #   (2) FALLBACK — coverage[] is absent. We heuristically check
    #       whether each gap's distinctive tokens appear in ANY todo
    #       description. If a gap has 2+ distinctive tokens AND none
    #       overlap any todo, that gap is considered uncovered. The
    #       same tokenization as TODO_DUPLICATES_COMPLETE so behavior
    #       is consistent.
    if gaps and todos:
        # 2026-09-15: the decision lives in coverage_graph.resolve_inventory_coverage,
        # shared with the production logger (coverage_explain) so the verdict and
        # the log cannot drift. Preferred: todos[].covers names system-owned
        # inventory ids (an id graph, no string matching). Legacy: coverage[] rows,
        # exact then unique-normalized matching; ambiguity fails closed. Neither:
        # the distinctive-token heuristic. Evidence credit stays shadow unless
        # coverage-evidence-credit is on.
        from v2.validators.coverage_graph import resolve_inventory_coverage  # noqa: PLC0415 — cycle
        _res = resolve_inventory_coverage(
            gaps=gaps, todos=todos,
            coverage_entries=spec_parsed.get("coverage") or [], inventory=inventory,
        )
        uncovered_gaps = _res.uncovered
        if _res.unconfirmed:   # routefix point 7: covered only in a GUESSED project
            out.append(Violation(
                code="INVENTORY_GAP_IN_GUESSED_PROJECT", severity="warn",
                message=(f"Not credited — the request names {_res.unconfirmed[:3]}, which no connected "
                         f"project has; the todo for it sits in a guessed project (target unconfirmed)."),
                details={"unconfirmed_components": _res.unconfirmed[:10]},
            ))
        details: dict[str, Any] = {"detection_path": _res.detection_path,
                                   "gap_count": len(gaps)}
        if _res.credited:
            details["auto_credited_by_evidence"] = _res.credited

        if uncovered_gaps:
            details["uncovered_count"] = len(uncovered_gaps)
            details["uncovered_components"] = uncovered_gaps[:20]
            out.append(Violation(
                code="INVENTORY_GAPS_PARTIALLY_COVERED",
                severity="block",
                message=(
                    f"Discovery flagged {len(gaps)} inventory gaps "
                    f"but the spec only addresses "
                    f"{len(gaps) - len(uncovered_gaps)} of them. "
                    f"Uncovered: {uncovered_gaps[:5]}"
                    f"{' …' if len(uncovered_gaps) > 5 else ''}. "
                    f"Put every partial/broken/missing inventory id in some "
                    f"todo's `covers` (legacy specs: one `coverage[]` row per gap)."
                ),
                details=details,
            ))

    # ── drop-severity: per-todo checks ──────────────────────────────
    # Corpus filler for the duplicate check: tokens recurring across the
    # complete components are boilerplate, not distinctive evidence.
    _dup_corpus_filler = _corpus_filler_tokens(completes)
    drop_violations: list[Violation] = []
    for idx, todo in enumerate(todos):
        if not isinstance(todo, dict):
            drop_violations.append(Violation(
                code="TODO_MISSING_REQUIRED_FIELD",
                severity="drop",
                message="Todo is not a dict",
                todo_idx=idx,
            ))
            continue
        # Schema
        if not (todo.get("description") or "").strip():
            drop_violations.append(Violation(
                code="TODO_MISSING_REQUIRED_FIELD",
                severity="drop",
                message="Todo has empty description",
                todo_idx=idx,
                details={"field": "description"},
            ))
        # Routing — only check if discovery decided who is affected.
        if affected:
            todo_pids: set[str] = set()
            for src in (todo, todo.get("data") if isinstance(todo.get("data"), dict) else {}):
                for key in ("edit_project_ids", "project_ids"):
                    for p in (src.get(key) or []):
                        if p:
                            todo_pids.add(str(p).strip())
            out_of_scope = todo_pids - affected
            if out_of_scope:
                drop_violations.append(Violation(
                    code="TODO_ROUTING_OUT_OF_SCOPE",
                    severity="drop",
                    message=(
                        f"Todo routed to projects discovery marked NOT affected: "
                        f"{sorted(out_of_scope)}"
                    ),
                    todo_idx=idx,
                    details={
                        "todo_project_ids": sorted(todo_pids),
                        "out_of_scope": sorted(out_of_scope),
                        "discovery_affected": sorted(affected),
                    },
                ))
        # Duplicate of complete component
        if completes:
            match = _todo_duplicates_complete(
                todo, completes, corpus_filler=_dup_corpus_filler,
            )
            if match is not None:
                _ev_files = match.get("_evidence_files") or []
                _why = (
                    f"edits the same file(s) {_ev_files} as"
                    if _ev_files else
                    f"overlaps on tokens {match.get('_overlap_tokens', [])} with"
                )
                drop_violations.append(Violation(
                    code="TODO_DUPLICATES_COMPLETE",
                    severity="drop",
                    message=(
                        f"Todo {_why} `complete` component "
                        f"'{match.get('component', '')}'"
                    ),
                    todo_idx=idx,
                    details={
                        "duplicates_component": match.get("component", ""),
                        "overlap_tokens": match.get("_overlap_tokens", []),
                        "evidence_files": _ev_files,
                        "description_head": (todo.get("description") or "")[:120],
                    },
                ))
    out.extend(sorted(drop_violations, key=lambda v: (v.todo_idx or 0, v.code)))

    # ── warn-severity ───────────────────────────────────────────────
    if affected:
        touched_pids: set[str] = set()
        for todo in todos:
            if not isinstance(todo, dict):
                continue
            for src in (todo, todo.get("data") if isinstance(todo.get("data"), dict) else {}):
                for key in ("edit_project_ids", "project_ids"):
                    for p in (src.get(key) or []):
                        if p:
                            touched_pids.add(str(p).strip())
        dropped = affected - touched_pids
        if dropped:
            out.append(Violation(
                code="AFFECTED_PROJECT_DROPPED",
                # 2026-06-17: promoted warn→block. A discovery-affected
                # project that NO todo touches is real under-coverage —
                # scope the customer asked for silently vanishes (observed:
                # sid d68e14c9 dropped 4 of 5 affected projects; sid
                # 137e5287 routed 2 of 3 then degraded to 1 todo). The
                # post-specgen coverage gate now blocks on this, and the
                # regen backstops must improve coverage to be accepted.
                severity="block",
                message=(
                    f"Discovery's affected_project_ids include "
                    f"{sorted(dropped)} but no todo touches them. "
                    f"Spec may be incomplete."
                ),
                details={
                    "dropped_pids": sorted(dropped),
                    "discovery_affected": sorted(affected),
                    "spec_touched": sorted(touched_pids),
                },
            ))

    return out


def contract_richness_violations(spec_parsed: dict) -> list[Violation]:
    """Warn-severity richness signal for a spec's contracts (P3-T2).

    Deliberately SEPARATE from validate_spec_contract: the blocking
    validator + coverage gate stay byte-for-byte unchanged, while the
    repair funnel (P3-T3) can call this to cite WHY a contract is too
    thin to verify — hollow `type:any`, no declared errors, or no schema
    at all. Every emitted violation is severity='warn': richness never
    blocks a customer; it only feeds repair feedback + the richness
    metric. Derived `shared_dto` floor links are excluded (they are
    exempt from AST verification by design — see contracts/richness.py).

    Pure; never raises (a measurement helper must not fail a spec).
    """
    if not isinstance(spec_parsed, dict):
        return []
    contracts = spec_parsed.get("contracts")
    if not isinstance(contracts, (list, tuple)) or not contracts:
        return []
    try:
        from v2.contracts.richness import summarize
        summary = summarize(list(contracts))
    except Exception:  # noqa: BLE001
        return []
    return [
        Violation(
            code=rv.code,
            severity="warn",
            message=rv.detail,
            details={"contract_id": rv.contract_id},
        )
        for rv in summary.violations
    ]
