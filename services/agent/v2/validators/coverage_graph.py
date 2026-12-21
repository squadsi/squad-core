"""coverage_graph — system-owned inventory ids and coverage as an id graph.

2026-09-15 root cause: the coverage gate (INVENTORY_GAPS_PARTIALLY_COVERED,
strict) reconnected discovery's component inventory to the spec's todos through
strings written by two different model calls — component names, todo titles,
and todo ids the pipeline slugifies after output — and the live spec-gen prompt
never showed the model the inventory at all. Valid specs were rejected (a todo id
`T1` stored as `t1`, `SalesReportDetailsTable` vs `sales_report_details_table`, a
trailing period) and a duplicated id could credit the wrong todo.

The contract here: the SYSTEM owns identity, the model chooses relationships.
  • Every inventory item gets a positional id (inv_001 …) when the inventory is
    saved; every reader re-applies the same rule, so ids never disagree.
  • The model sees those ids and sets `todos[].covers` to the ids each todo
    delivers. One todo may cover several ids.
  • Coverage rows are DERIVED from `covers`. The gate requires every in-scope
    partial / broken / missing id to have at least one covering todo, so a
    genuinely missing item still blocks however convincing the prose looks.
  • Specs without `covers` keep coverage[] row matching, with unique-match
    normalization (case, Unicode, separators, punctuation) as a compatibility
    fallback. Anything ambiguous fails closed.

`resolve_inventory_coverage` is the ONE implementation of the decision, used by
the validator (spec_contract) and the production logger (coverage_explain).
"""
from __future__ import annotations

import re
import unicodedata
from collections import Counter
from dataclasses import dataclass, field
from typing import Any, Iterable, Optional

INV_ID_PREFIX = "inv_"
_INV_ID_RE = re.compile(r"^inv_\d{3,}$")


# ── identity ──────────────────────────────────────────────────────────────

def norm_key(value: Any) -> str:
    """Case-, Unicode- and separator-insensitive key: NFKC, casefold, letters
    and digits only (any script). '' when nothing survives."""
    text = unicodedata.normalize("NFKC", str(value or "")).casefold()
    return "".join(ch for ch in text if ch.isalnum())


def ensure_inventory_ids(inventory: Optional[Iterable]) -> list[dict]:
    """A copy of `inventory` in which every item carries a unique `id`.

    When every item already has a valid unique id (`inv_###`) the ids are kept.
    Otherwise every item gets `inv_{position:03d}` (1-based, over the dict items
    of the list), so the same saved list always yields the same ids. Non-dict
    entries are dropped. The input is never mutated."""
    items = [dict(c) for c in (inventory or []) if isinstance(c, dict)]
    ids = [str(c.get("id") or "") for c in items]
    if items and all(_INV_ID_RE.match(i) for i in ids) and len(set(ids)) == len(ids):
        return items
    for pos, item in enumerate(items, start=1):
        item["id"] = f"{INV_ID_PREFIX}{pos:03d}"
    return items


def inventory_ids(inventory: Optional[Iterable]) -> list[str]:
    return [c["id"] for c in ensure_inventory_ids(inventory)]


def todo_covers(todo: Any) -> list[str]:
    """Inventory ids a todo claims to deliver: top-level `covers`, else
    `data.covers` (hardened shape). Trimmed strings, de-duplicated, order kept."""
    if not isinstance(todo, dict):
        return []
    raw = todo.get("covers")
    if not isinstance(raw, list):
        data = todo.get("data") if isinstance(todo.get("data"), dict) else {}
        raw = data.get("covers")
    out: list[str] = []
    for value in raw if isinstance(raw, list) else []:
        text = str(value).strip() if isinstance(value, str) else ""
        if text and text not in out:
            out.append(text)
    return out


def spec_uses_covers(spec_parsed: Any) -> bool:
    todos = spec_parsed.get("todos") if isinstance(spec_parsed, dict) else None
    return any(todo_covers(t) for t in (todos or []))


def _todo_ref(todo: dict) -> tuple[str, str]:
    data = todo.get("data") if isinstance(todo.get("data"), dict) else {}
    tid = str(todo.get("id") or data.get("stable_id") or todo.get("todo_id") or "").strip()
    title = str(todo.get("title") or data.get("title") or "").strip()
    return tid, title


def _raw_id(todo: dict) -> str:
    """The id as the MODEL wrote it (hardening stores it in data.raw_id before
    slugifying); falls back to the todo's id for un-hardened specs."""
    data = todo.get("data") if isinstance(todo.get("data"), dict) else {}
    return str(data.get("raw_id") or todo.get("id") or "").strip()


def derive_coverage_rows(todos: Optional[list], inventory: Optional[Iterable]) -> list[dict]:
    """coverage[] rows built from `todos[].covers`: one row per inventory item
    that at least one todo covers. Ids outside the inventory are ignored. The row
    names the first covering todo (id, else title) and lists every covering todo
    id in `covered_by_todo_ids`."""
    inv = ensure_inventory_ids(inventory)
    known = {c["id"] for c in inv}
    covering: dict[str, list[tuple[str, str]]] = {}
    for todo in todos or []:
        if not isinstance(todo, dict):
            continue
        ref = _todo_ref(todo)
        for iid in todo_covers(todo):
            if iid in known:
                covering.setdefault(iid, []).append(ref)
    rows: list[dict] = []
    for item in inv:
        refs = covering.get(item["id"])
        if not refs:
            continue
        tid, title = refs[0]
        row: dict[str, Any] = {
            "inventory_id": item["id"],
            "component": str(item.get("component") or ""),
            "status": str(item.get("status") or ""),
            "source": "covers",
            "covered_by_todo_ids": [r[0] for r in refs if r[0]],
        }
        if tid:
            row["addressed_by_todo_id"] = tid
        elif title:
            row["addressed_by_todo"] = title
        rows.append(row)
    return rows


def unknown_cover_ids(todos: Optional[list], inventory: Optional[Iterable]) -> list[str]:
    known = set(inventory_ids(inventory))
    return sorted({i for t in (todos or []) for i in todo_covers(t) if i not in known})


def apply_covers_to_coverage(spec: Any, inventory: Optional[Iterable]) -> bool:
    """When the spec's todos carry `covers`, replace its coverage[] with rows
    derived from them — model-written rows are ignored. True when applied."""
    if not isinstance(spec, dict) or not spec_uses_covers(spec):
        return False
    spec["coverage"] = derive_coverage_rows(spec.get("todos") or [], inventory)
    return True


# ── the decision ──────────────────────────────────────────────────────────

@dataclass
class GapResolution:
    component: str
    status: str
    inventory_id: str = ""
    # covered | no_row | empty_ref | bad_ref | ambiguous_ref | no_token_match |
    # skipped_generic | credited_by_evidence
    result: str = ""
    # covers | todo_id | todo_id_normalized | todo_title | todo_title_normalized | token
    via: str = ""
    ref: str = ""
    tokens: tuple[str, ...] = ()


@dataclass
class CoverageResolution:
    detection_path: str            # covers_graph | coverage_field | token_heuristic
    items: list[GapResolution] = field(default_factory=list)
    uncovered: list[str] = field(default_factory=list)   # validator display strings
    credited: dict[str, str] = field(default_factory=dict)
    credit_enforced: bool = False
    unknown_cover_ids: list[str] = field(default_factory=list)
    # routefix: target-level missing systems a todo
    # "covered" in a GUESSED project — not credited (S-Q45HCN inv_001 "mcp").
    unconfirmed: list[str] = field(default_factory=list)


def resolve_inventory_coverage(
    *,
    gaps: list[dict],
    todos: list,
    coverage_entries: Any,
    inventory: Optional[Iterable],
) -> CoverageResolution:
    """Decide, per in-scope gap, whether the spec covers it. Pure.

    `gaps` must be items taken from `inventory` (same dict objects), so their
    system ids can be looked up by position without mutating anything."""
    originals = [c for c in (inventory or []) if isinstance(c, dict)]
    ensured = ensure_inventory_ids(originals)
    ids_by_obj = {id(o): e["id"] for o, e in zip(originals, ensured)}

    if spec_uses_covers({"todos": todos}):
        res = CoverageResolution(
            detection_path="covers_graph",
            unknown_cover_ids=unknown_cover_ids(todos, ensured),
        )
        rows = derive_coverage_rows(todos, ensured)
        _resolve_rows(res, gaps, todos, rows, ids_by_obj, graph=True)
    elif isinstance(coverage_entries, list) and any(isinstance(e, dict) for e in coverage_entries):
        res = CoverageResolution(detection_path="coverage_field")
        _resolve_rows(res, gaps, todos, coverage_entries, ids_by_obj, graph=False)
    else:
        res = CoverageResolution(detection_path="token_heuristic")
        _resolve_tokens(res, gaps, todos, ids_by_obj)
    _withhold_guessed_target_credit(res, gaps)
    return res


def _withhold_guessed_target_credit(res: CoverageResolution, gaps: list[dict]) -> None:
    """routefix point 7 (owner 2026-11-10): a target-level missing system
    (the request named it, no project has it — flagged `target_unregistered` by
    v2/route_target while the target is still a guess) is never "covered" by a todo
    in the guessed project: the item becomes `guessed_project` and is listed in
    `unconfirmed` (the plan card says the target is a guess). Flag off = legacy."""
    flagged = {str(g.get("component") or "").strip() for g in gaps
               if isinstance(g, dict) and g.get("target_unregistered")}
    if not flagged:
        return
    from v2.route_target import enabled  # noqa: PLC0415 — env > feature_flags > on
    if not enabled():
        return
    for item in res.items:
        if item.component in flagged and item.result in ("covered", "credited_by_evidence"):
            item.result = "guessed_project"
            res.credited.pop(item.component, None)
            if item.component not in res.unconfirmed:
                res.unconfirmed.append(item.component)


def _unique_match(value: str, candidates: Iterable[str]) -> str:
    """The single candidate whose norm_key equals value's; '' if none or many."""
    key = norm_key(value)
    if not key:
        return ""
    hits = [c for c in candidates if norm_key(c) == key]
    return hits[0] if len(hits) == 1 else ""


def _resolve_rows(
    res: CoverageResolution, gaps: list[dict], todos: list, entries: list,
    ids_by_obj: dict[int, str], *, graph: bool,
) -> None:
    titles: set[str] = set()
    todo_ids: set[str] = set()
    raw_counts: Counter[str] = Counter()
    for todo in todos:
        if not isinstance(todo, dict):
            continue
        data = todo.get("data") if isinstance(todo.get("data"), dict) else {}
        for title in (todo.get("title"), data.get("title")):
            if str(title or "").strip():
                titles.add(str(title).strip().lower())
        tid = str(todo.get("id") or todo.get("todo_id") or "").strip()
        if tid:
            todo_ids.add(tid)
        if _raw_id(todo):
            raw_counts[norm_key(_raw_id(todo))] += 1

    rows = [e for e in entries if isinstance(e, dict)]
    by_comp = {str(e.get("component") or "").strip(): e for e in rows}
    by_inv = {str(e.get("inventory_id")): e for e in rows if e.get("inventory_id")}
    gap_keys = Counter(norm_key(g.get("component")) for g in gaps)

    covered_to_todo: list[tuple[dict, str]] = []
    uncovered_dicts: list[dict] = []
    for gap in gaps:
        comp = str(gap.get("component") or "").strip()
        if not comp:
            continue
        item = GapResolution(component=comp, status=str(gap.get("status") or ""),
                             inventory_id=ids_by_obj.get(id(gap), ""))
        if graph:
            entry = by_inv.get(item.inventory_id)
        else:
            entry = by_comp.get(comp)
            if entry is None and gap_keys[norm_key(comp)] == 1:
                match = _unique_match(comp, by_comp)
                entry = by_comp[match] if match else None
        addressed_id = str((entry or {}).get("addressed_by_todo_id") or "").strip()
        addressed = str((entry or {}).get("addressed_by_todo") or "").strip()
        ambiguous = (not graph and bool(addressed_id)
                     and raw_counts[norm_key(addressed_id)] >= 2)

        via, key = "", ""
        if addressed_id and not ambiguous:
            if addressed_id in todo_ids:
                via, key = "todo_id", addressed_id
            elif not graph and _unique_match(addressed_id, todo_ids):
                via, key = "todo_id_normalized", _unique_match(addressed_id, todo_ids)
        if not key and addressed:
            if addressed.lower() in titles:
                via, key = "todo_title", addressed.lower()
            elif not graph and _unique_match(addressed, titles):
                via, key = "todo_title_normalized", _unique_match(addressed, titles)

        if key:
            covered_to_todo.append((gap, key))
            item.result, item.via, item.ref = "covered", "covers" if graph else via, key
        elif not addressed_id and not addressed:
            res.uncovered.append(comp)
            uncovered_dicts.append(gap)
            item.result = "no_row" if entry is None else "empty_ref"
        elif ambiguous:
            shared = raw_counts[norm_key(addressed_id)]
            res.uncovered.append(
                f"{comp} (addressed_by_todo_id='{addressed_id}' is ambiguous: "
                f"{shared} todos share it)")
            uncovered_dicts.append(gap)
            item.result, item.ref = "ambiguous_ref", addressed_id
        else:
            what = (f"addressed_by_todo_id='{addressed_id}'" if addressed_id
                    else f"addressed_by_todo='{addressed}'")
            res.uncovered.append(f"{comp} ({what} does not match any todo)")
            uncovered_dicts.append(gap)
            item.result, item.ref = "bad_ref", addressed_id or addressed
        res.items.append(item)

    _apply_evidence_credit(res, uncovered_dicts, covered_to_todo)


def _apply_evidence_credit(
    res: CoverageResolution, uncovered_dicts: list[dict],
    covered_to_todo: list[tuple[dict, str]],
) -> None:
    from v2.validators.spec_contract import _evidence_auto_credit  # noqa: PLC0415 — cycle

    credited = _evidence_auto_credit(uncovered_dicts, covered_to_todo)
    if not credited:
        return
    res.credited = credited
    res.credit_enforced = True
    if res.credit_enforced:
        res.uncovered = [u for u in res.uncovered if u.split(" (", 1)[0] not in credited]
        for item in res.items:
            if item.component in credited and item.result != "covered":
                item.result = "credited_by_evidence"


def _resolve_tokens(
    res: CoverageResolution, gaps: list[dict], todos: list, ids_by_obj: dict[int, str],
) -> None:
    """No covers and no coverage rows: distinctive-token overlap (legacy)."""
    from v2.validators.spec_contract import (  # noqa: PLC0415 — cycle
        _component_distinctive_tokens,
        _todo_description_tokens,
    )

    all_todo_tokens: set[str] = set()
    for todo in todos:
        if isinstance(todo, dict):
            desc = (todo.get("description") or "") + " " + (todo.get("title") or "")
            all_todo_tokens |= _todo_description_tokens(desc)
    token_counts: Counter[str] = Counter()
    for gap in gaps:
        token_counts.update(_component_distinctive_tokens(gap))
    shared_filler = {tok for tok, n in token_counts.items() if n >= 2}
    for gap in gaps:
        discriminating = _component_distinctive_tokens(gap) - shared_filler
        item = GapResolution(component=str(gap.get("component") or ""),
                             status=str(gap.get("status") or ""),
                             inventory_id=ids_by_obj.get(id(gap), ""),
                             tokens=tuple(sorted(discriminating)[:5]))
        if len(discriminating) < 1:
            item.result = "skipped_generic"
        elif not (discriminating & all_todo_tokens):
            res.uncovered.append(gap.get("component", "") or "?")
            item.result = "no_token_match"
        else:
            item.result, item.via = "covered", "token"
        res.items.append(item)
