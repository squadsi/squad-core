"""Stage-model presets — named snapshots of stage_model_config.

Operator workflow: tune the per-stage model order once, `save_preset("deep")`,
then later `apply_preset("deep")` to flip EVERY stage back in one shot instead
of editing each (stage, priority) by hand.

apply is ATOMIC (one transaction), auto-backs-up the current config to the
`__previous` preset first (one-click revert), auto-derives any missing
provider_id (so a preset can't reintroduce the empty-provider_id routing bug),
and invalidates the resolver cache. Operator-global (no tenant scope), same as
stage_model_config. DB ops are best-effort + never raise.
"""
from __future__ import annotations

# Mirror the CHECK constraint on stage_model_config (migration 030).
ALLOWED_STAGES = (
    "spec_generation", "design_analysis", "ask",
    "analysis", "planning", "execution", "exploration",
    "classification", "metadata", "routing", "validation", "escalation",
)

BACKUP_PRESET = "__previous"

_CREATE_SQL = """
CREATE TABLE IF NOT EXISTS stage_model_presets (
    id          SERIAL PRIMARY KEY,
    preset_name TEXT NOT NULL,
    stage       TEXT NOT NULL,
    priority    INTEGER NOT NULL,
    model_id    TEXT NOT NULL,
    provider    TEXT NOT NULL,
    provider_id TEXT,
    enabled     BOOLEAN NOT NULL DEFAULT TRUE,
    notes       TEXT,
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (preset_name, stage, priority)
);
CREATE INDEX IF NOT EXISTS ix_stage_model_presets_name
    ON stage_model_presets (preset_name, stage, priority);
"""


# ── pure cores ───────────────────────────────────────────────────────
def validate_rows(rows) -> list[str]:
    """Pure: structural validation of preset rows. Returns error strings
    (empty = valid). Catches a broken preset BEFORE it's applied."""
    errs: list[str] = []
    seen: set[tuple[str, int]] = set()
    for i, r in enumerate(rows or []):
        stage = (r.get("stage") or "").strip()
        pri = r.get("priority")
        model = (r.get("model_id") or "").strip()
        if stage not in ALLOWED_STAGES:
            errs.append(f"row {i}: invalid stage {stage!r}")
        if not isinstance(pri, int) or not (1 <= pri <= 10):
            errs.append(f"row {i}: priority must be 1..10, got {pri!r}")
        if not model:
            errs.append(f"row {i}: empty model_id")
        key = (stage, pri if isinstance(pri, int) else -1)
        if key in seen:
            errs.append(f"row {i}: duplicate (stage={stage}, priority={pri})")
        seen.add(key)
    if not rows:
        errs.append("preset is empty")
    return errs


def summarize(rows) -> dict:
    """Pure: {stage: {priority: model_id}} — for display / diffing."""
    out: dict[str, dict[int, str]] = {}
    for r in (rows or []):
        stage = (r.get("stage") or "").strip()
        pri = r.get("priority")
        if not stage or not isinstance(pri, int):
            continue
        out.setdefault(stage, {})[pri] = (r.get("model_id") or "").strip()
    return out


def diff(current_rows, preset_rows) -> dict:
    """Pure: what `apply` would change. {changed:[...], added:[...], removed:[...]}
    keyed by 'stage:priority' with from→to model ids."""
    cur = summarize(current_rows)
    new = summarize(preset_rows)
    changed, added, removed = [], [], []
    for stage, pris in new.items():
        for pri, model in pris.items():
            old = cur.get(stage, {}).get(pri)
            if old is None:
                added.append(f"{stage}:{pri} → {model}")
            elif old != model:
                changed.append(f"{stage}:{pri} {old} → {model}")
    for stage, pris in cur.items():
        for pri, model in pris.items():
            if new.get(stage, {}).get(pri) is None:
                removed.append(f"{stage}:{pri} ({model})")
    return {"changed": changed, "added": added, "removed": removed}


# ── DB layer (best-effort; never raises) ─────────────────────────────
def save_preset(name: str, notes: str = "") -> dict:
    """Snapshot the CURRENT stage_model_config into preset `name` (replacing any
    existing rows for that name). Returns a summary."""
    name = (name or "").strip()
    if not name:
        return {"error": "preset name required"}
    try:
        import db
        from v2 import stage_models
        rows = stage_models.list_all()
        if not rows:
            return {"error": "stage_model_config is empty — nothing to snapshot"}
        with db.get_cursor() as cur:
            cur.execute(_CREATE_SQL)
            cur.execute("DELETE FROM stage_model_presets WHERE preset_name=%s",
                        (name,))
            for r in rows:
                cur.execute(
                    "INSERT INTO stage_model_presets (preset_name, stage, "
                    "priority, model_id, provider, provider_id, enabled, notes) "
                    "VALUES (%s,%s,%s,%s,%s,%s,%s,%s)",
                    (name, r["stage"], r["priority"], r["model_id"],
                     r.get("provider", "bedrock"), r.get("provider_id"),
                     r.get("enabled", True), notes or r.get("notes")),
                )
        return {"saved": name, "rows": len(rows),
                "stages": sorted(summarize(rows).keys())}
    except Exception as e:  # noqa: BLE001
        print(f"[stage_presets] save_preset failed: {e}", flush=True)
        return {"error": str(e)[:160]}


def set_preset_rows(name: str, rows, notes: str = "") -> dict:
    """Author a preset DIRECTLY from operator-supplied rows — build "deep" by
    hand WITHOUT first changing the live config. Validates shape, auto-derives
    missing provider_id, replaces the named preset. Returns a summary."""
    name = (name or "").strip()
    if not name:
        return {"error": "preset name required"}
    errs = validate_rows(rows)
    errs += [f"row {i}: provider is required (no default provider)"
             for i, r in enumerate(rows or []) if not (r.get("provider") or "").strip()]
    if errs:
        return {"error": "invalid rows", "details": errs[:8]}
    try:
        import db
        from v2 import stage_models
        with db.get_cursor() as cur:
            cur.execute(_CREATE_SQL)
            cur.execute("DELETE FROM stage_model_presets WHERE preset_name=%s",
                        (name,))
            for r in rows:
                pid = (r.get("provider_id") or "").strip() or \
                    stage_models.provider_id_for_model(r["model_id"])
                cur.execute(
                    "INSERT INTO stage_model_presets (preset_name, stage, "
                    "priority, model_id, provider, provider_id, enabled, notes) "
                    "VALUES (%s,%s,%s,%s,%s,%s,%s,%s)",
                    (name, r["stage"].strip(), int(r["priority"]),
                     r["model_id"].strip(), r["provider"].strip(),
                     pid or None, bool(r.get("enabled", True)),
                     notes or r.get("notes")),
                )
        return {"saved": name, "rows": len(rows),
                "stages": sorted(summarize(rows).keys())}
    except Exception as e:  # noqa: BLE001
        print(f"[stage_presets] set_preset_rows failed: {e}", flush=True)
        return {"error": str(e)[:160]}


def get_preset(name: str) -> list[dict]:
    """All rows of a preset (ordered)."""
    name = (name or "").strip()
    if not name:
        return []
    try:
        import db
        with db.get_cursor() as cur:
            cur.execute(_CREATE_SQL)
            cur.execute(
                "SELECT stage, priority, model_id, provider, provider_id, "
                "enabled, notes FROM stage_model_presets WHERE preset_name=%s "
                "ORDER BY stage, priority", (name,))
            return [dict(r) for r in (cur.fetchall() or [])]
    except Exception as e:  # noqa: BLE001
        print(f"[stage_presets] get_preset failed: {e}", flush=True)
        return []


def list_presets() -> list[dict]:
    """All presets with a count + stage list."""
    try:
        import db
        with db.get_cursor() as cur:
            cur.execute(_CREATE_SQL)
            cur.execute(
                "SELECT preset_name, COUNT(*) AS rows, "
                "COUNT(DISTINCT stage) AS stages, MAX(updated_at) AS updated "
                "FROM stage_model_presets GROUP BY preset_name "
                "ORDER BY preset_name")
            return [dict(r) for r in (cur.fetchall() or [])]
    except Exception as e:  # noqa: BLE001
        print(f"[stage_presets] list_presets failed: {e}", flush=True)
        return []


def delete_preset(name: str) -> dict:
    name = (name or "").strip()
    if not name:
        return {"error": "preset name required"}
    try:
        import db
        with db.get_cursor() as cur:
            cur.execute(_CREATE_SQL)
            cur.execute("DELETE FROM stage_model_presets WHERE preset_name=%s "
                        "RETURNING id", (name,))
            n = len(cur.fetchall() or [])
        return {"deleted": name, "rows": n}
    except Exception as e:  # noqa: BLE001
        print(f"[stage_presets] delete_preset failed: {e}", flush=True)
        return {"error": str(e)[:160]}


def apply_preset(name: str) -> dict:
    """Atomically replace stage_model_config with preset `name`. Backs up the
    current config to `__previous` first, auto-derives missing provider_id, and
    invalidates the resolver cache. Returns a diff summary or an error."""
    name = (name or "").strip()
    if not name:
        return {"error": "preset name required"}
    try:
        import db
        from v2 import stage_models
        rows = get_preset(name)
        errs = validate_rows(rows)
        if errs:
            return {"error": "preset invalid", "details": errs[:8]}

        # auto-derive any missing provider_id (avoid the empty-provider routing
        # bug — every model_id maps to exactly one provider in model_pricing).
        for r in rows:
            if not (r.get("provider_id") or "").strip():
                r["provider_id"] = stage_models.provider_id_for_model(
                    r["model_id"]) or None

        current = stage_models.list_all()
        before = diff(current, rows)

        # backup current BEFORE we overwrite it (one-click revert).
        save_preset(BACKUP_PRESET, notes=f"auto-backup before applying {name}")

        # atomic swap.
        with db.get_cursor() as cur:
            cur.execute("DELETE FROM stage_model_config")
            for r in rows:
                cur.execute(
                    "INSERT INTO stage_model_config (stage, priority, model_id, "
                    "provider, provider_id, enabled, notes, updated_at) "
                    "VALUES (%s,%s,%s,%s,%s,%s,%s,NOW())",
                    (r["stage"], r["priority"], r["model_id"],
                     r.get("provider", "bedrock"), r.get("provider_id"),
                     r.get("enabled", True), r.get("notes")),
                )
        stage_models.invalidate_cache()
        return {"applied": name, "rows": len(rows),
                "changed": len(before["changed"]),
                "added": len(before["added"]),
                "removed": len(before["removed"]),
                "revert_with": f"apply_preset('{BACKUP_PRESET}')"}
    except Exception as e:  # noqa: BLE001
        print(f"[stage_presets] apply_preset failed: {e}", flush=True)
        return {"error": str(e)[:160]}
