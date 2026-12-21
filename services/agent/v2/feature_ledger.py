"""P3: acceptance-criterion ledger — criterion -> todo -> PR traceability.

Each time the per-todo acceptance gate evaluates a todo, it records one row per
criterion here (verified / failed / unverifiable). That lets you answer the
question P3 was built for: "did the delivered PR actually fulfill the approved,
scored design?" — and renders a fulfillment summary into the PR body.

Self-contained + best-effort:
  * the table is created lazily (CREATE TABLE IF NOT EXISTS) on first write, so
    no migration list edit is needed;
  * every DB op is wrapped — a ledger failure NEVER breaks a build (the gate
    that calls this is itself flag-gated, default OFF).
"""
from __future__ import annotations

_CREATE_SQL = """
CREATE TABLE IF NOT EXISTS feature_criterion_results (
    id          BIGSERIAL PRIMARY KEY,
    spec_id     TEXT NOT NULL,
    todo_id     TEXT,
    todo_title  TEXT,
    criterion   TEXT NOT NULL,
    verdict     TEXT NOT NULL,     -- verified | failed | unverifiable
    tier        TEXT,              -- code_shape | test | semantic
    created_at  TIMESTAMPTZ DEFAULT now()
);
CREATE INDEX IF NOT EXISTS ix_fcr_spec ON feature_criterion_results(spec_id);
"""


def record_results(spec_id: str, todo_id: str, todo_title: str,
                   verdict: dict) -> None:
    """Best-effort: write one ledger row per criterion in an evaluate_acceptance
    verdict. No-op on empty spec_id or empty verdict. Never raises."""
    if not spec_id or not isinstance(verdict, dict):
        return
    rows: list[tuple[str, str]] = []
    for c in (verdict.get("verified") or []):
        rows.append((c, "verified"))
    for c in (verdict.get("failed") or []):
        rows.append((c, "failed"))
    for c in (verdict.get("unverifiable") or []):
        rows.append((c, "unverifiable"))
    if not rows:
        return
    try:
        import db
        from v2.feature_acceptance import classify_criterion
        with db.get_cursor() as cur:
            cur.execute(_CREATE_SQL)
            for crit, verd in rows:
                cur.execute(
                    "INSERT INTO feature_criterion_results "
                    "(spec_id, todo_id, todo_title, criterion, verdict, tier) "
                    "VALUES (%s, %s, %s, %s, %s, %s)",
                    (spec_id, todo_id or "", (todo_title or "")[:300],
                     crit[:1000], verd, classify_criterion(crit)),
                )
    except Exception as e:  # noqa: BLE001
        print(f"[feature][ledger] record failed (non-fatal): {e}", flush=True)


def _render_report(rows: list) -> str:
    """Pure: render ledger rows into a PR-body fulfillment section."""
    rows = [r for r in (rows or []) if r]
    if not rows:
        return ""
    total = len(rows)
    verified = sum(1 for r in rows if r.get("verdict") == "verified")
    failed = [r for r in rows if r.get("verdict") == "failed"]
    unver = [r for r in rows if r.get("verdict") == "unverifiable"]
    out = [f"### Acceptance fulfillment: {verified}/{total} criteria verified"]
    if failed:
        out.append("**Unmet:**")
        out += [f"- ❌ {r.get('criterion', '')}"
                + (f"  _(todo: {r.get('todo_title')})_" if r.get("todo_title") else "")
                for r in failed]
    if unver:
        out.append(f"_{len(unver)} criteria not machine-verifiable "
                   f"(test/semantic) — review manually._")
    return "\n".join(out)


def fulfillment_report(spec_id: str) -> str:
    """Render the criterion ledger for a spec as a PR-body section. Best-effort
    — returns "" on any DB error or when nothing was recorded."""
    if not spec_id:
        return ""
    try:
        import db
        with db.get_cursor() as cur:
            cur.execute(_CREATE_SQL)
            cur.execute(
                "SELECT criterion, verdict, todo_title FROM "
                "feature_criterion_results WHERE spec_id = %s ORDER BY id",
                (spec_id,),
            )
            rows = [dict(r) for r in (cur.fetchall() or [])]
    except Exception as e:  # noqa: BLE001
        print(f"[feature][ledger] report failed (non-fatal): {e}", flush=True)
        return ""
    return _render_report(rows)
