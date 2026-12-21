"""v2/epics/decompose.py — M2: Epic Understanding → validated, approvable plan.

Turns the M1 `suggested_phases` into the real decomposition and enforces the
design's HARD law before anything is persisted or approved:

  • phases are ordered; a spec may depend ONLY on an EARLIER phase — never on a
    sibling in the same phase, never forward (siblings build as parallel PRs off
    main, so an intra-phase dependency cannot be honored — fable's silent killer).
  • every dependency must resolve to a real earlier phase/spec (no dangling deps).
  • spec titles are unique (dependencies are resolved by title).

`validate_decomposition` is PURE (unit-tested). `persist_decomposition` writes the
epic/phases/specs rows (status=planned) + stores the understanding; it's thin and
guarded. `approval_text` renders the plan the founder approves (the ONE gate).
Nothing executes here — M3 (the headless driver) runs approved specs.
"""
from __future__ import annotations

from typing import Any

from observability.logging import get_logger

_log = get_logger("squadcode.epics.decompose")


def _norm(s: str) -> str:
    return (s or "").strip().lower()


def validate_decomposition(understanding: dict) -> dict[str, Any]:
    """Check the dependency law + structural integrity. Returns
    {ok, violations:[...], stats:{phases,specs}}. PURE — no DB."""
    phases = understanding.get("suggested_phases") or []
    violations: list[str] = []

    # Map every spec title and phase title → the phase index it belongs to.
    idx_of: dict[str, int] = {}
    dup: set[str] = set()
    for i, ph in enumerate(phases):
        pt = _norm(ph.get("title"))
        if pt:
            idx_of.setdefault(pt, i)
        for sp in ph.get("specs") or []:
            st = _norm(sp.get("title"))
            if not st:
                violations.append(f"phase {i+1}: a spec has no title")
                continue
            if st in idx_of and idx_of[st] != i:
                dup.add(st)
            idx_of[st] = i

    for d in sorted(dup):
        violations.append(f"duplicate spec/phase title '{d}' — deps resolve by title")

    n_specs = 0
    for i, ph in enumerate(phases):
        specs = ph.get("specs") or []
        if not specs:
            violations.append(f"phase {i+1} '{ph.get('title')}' has no specs")
        for sp in specs:
            n_specs += 1
            for dep in sp.get("depends_on") or []:
                dn = _norm(dep)
                if not dn:
                    continue
                if dn not in idx_of:
                    violations.append(
                        f"phase {i+1} spec '{sp.get('title')}' depends on unknown "
                        f"'{dep}'")
                elif idx_of[dn] == i:
                    violations.append(
                        f"phase {i+1} spec '{sp.get('title')}' depends on a SIBLING "
                        f"in the same phase ('{dep}') — must cross a phase boundary")
                elif idx_of[dn] > i:
                    violations.append(
                        f"phase {i+1} spec '{sp.get('title')}' depends FORWARD on "
                        f"'{dep}' (phase {idx_of[dn]+1})")

    return {"ok": not violations, "violations": violations,
            "stats": {"phases": len(phases), "specs": n_specs}}


def approval_text(understanding: dict) -> str:
    """The human-readable plan the founder approves (the ONE gate)."""
    phases = understanding.get("suggested_phases") or []
    v = validate_decomposition(understanding)
    lines = [f"📋 Epic plan — {understanding.get('title', 'Epic')}",
             f"{v['stats']['phases']} phases · {v['stats']['specs']} specs"]
    if not v["ok"]:
        lines.append(f"⚠️ {len(v['violations'])} issue(s) to resolve before approve")
    for i, ph in enumerate(phases, 1):
        specs = ph.get("specs") or []
        lines.append(f"\nPhase {i}: {ph.get('title')} — {len(specs)} spec(s)")
        for sp in specs:
            dep = sp.get("depends_on") or []
            tag = f"  (after: {', '.join(dep)})" if dep else ""
            lines.append(f"  • {sp.get('title')}{tag}")
    return "\n".join(lines)


def persist_decomposition(epic_id: int, understanding: dict) -> dict[str, Any]:
    """Write phases + specs (status=planned) and store the understanding on the
    epic; move it to awaiting_approval. Best-effort; {ok:False} on error. Refuses
    to persist an invalid decomposition (dependency-law violations)."""
    v = validate_decomposition(understanding)
    if not v["ok"]:
        return {"ok": False, "reason": "invalid", "violations": v["violations"]}
    try:
        import json

        import db
        phases = understanding.get("suggested_phases") or []
        with db.get_cursor() as cur:
            cur.execute(
                "UPDATE epics SET understanding_json=%s, acceptance_json=%s, "
                "status='awaiting_approval', updated_at=now() WHERE id=%s",
                (json.dumps(understanding),
                 json.dumps(understanding.get("acceptance") or []), epic_id))
            for pi, ph in enumerate(phases):
                cur.execute(
                    "INSERT INTO epic_phases (epic_id, order_idx, title, goal, "
                    "status) VALUES (%s,%s,%s,%s,'planned') RETURNING id",
                    (epic_id, pi, (ph.get("title") or f"Phase {pi+1}")[:200],
                     ph.get("goal") or ""))
                phase_id = cur.fetchone()["id"]
                for si, sp in enumerate(ph.get("specs") or []):
                    cur.execute(
                        "INSERT INTO epic_specs (epic_id, phase_id, order_idx, "
                        "title, brief, depends_on, status) "
                        "VALUES (%s,%s,%s,%s,%s,%s,'planned')",
                        (epic_id, phase_id, si, (sp.get("title") or "spec")[:200],
                         sp.get("brief") or "",
                         json.dumps(sp.get("depends_on") or [])))
        _log.info("epics: persisted decomposition epic=%s phases=%s specs=%s",
                  epic_id, v["stats"]["phases"], v["stats"]["specs"])
        return {"ok": True, "stats": v["stats"]}
    except Exception as e:  # noqa: BLE001
        _log.warning("epics persist decomposition failed: %s", type(e).__name__)
        return {"ok": False, "reason": type(e).__name__}


__all__ = ["validate_decomposition", "approval_text", "persist_decomposition"]
