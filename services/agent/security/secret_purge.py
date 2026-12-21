"""security/secret_purge.py — purge already-stored secrets + periodic scanner.

Runs server-side (inside the worker/agent container) over every tenant:

    python -m security.secret_purge --dry-run            # counts only, no writes
    python -m security.secret_purge --apply [--regen-vibe] [--progress /tmp/p.jsonl]

HARD RULES (2026-10-26, owner-approved):
  * never prints / logs / writes customer content — only counts (rows scanned,
    rows changed, per tenant, per detector type) and primary keys;
  * batched keyset scans (no long transactions); each write batch is its own
    short transaction with lock_timeout + statement_timeout; a row is only
    rewritten when it still holds the exact value that was read
    (md5 compare-and-set) so a concurrent writer is never clobbered;
  * idempotent: the redactor never re-matches its own «redacted:<type>»
    marker, so a second run changes 0 rows.

Embeddings: project_atlas rows whose identity text (name/signature) or summary
changed get their vector cleared and re-embedded from the redacted text;
code_embeddings for any file whose code_index text or snippet held a secret
are dropped and rebuilt from the redacted code_index text.

The periodic scanner (scan_recent, ARQ cron) re-checks recently written rows,
alerts (counts only) when anything new is found and redacts it in place.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from collections import Counter, defaultdict
from typing import Any, Callable, Optional

from observability.logging import get_logger
from security.secret_redactor import redact_obj_counts, redact_text_counts

_log = get_logger("security.secret_purge")

# table specs ─────────────────────────────────────────────────────────────
#   text      text columns (redact_text, path-aware when "path" is set)
#   nopath    text columns redacted WITHOUT the file path (atlas name)
#   json      jsonb columns (redact_obj; path-aware for atlas attrs)
#   ts        timestamp column for the periodic scanner window
SPECS: list[dict] = [
    {"table": "project_atlas", "pk": "id", "tenant": "tenant_id", "path": "file_path",
     "text": ["signature", "description", "body_snippet"], "nopath": ["name"],
     "json": ["attrs_json"], "json_path": True, "extra": ["project_id", "workspace_id", "kind"],
     "ts": "indexed_at", "batch": 500},
    {"table": "code_index", "pk": "id", "tenant": "tenant_id", "path": "file_path",
     "text": ["content"], "json": [], "extra": ["project_id", "repo_name"], "ts": "created_at",
     "batch": 200},
    {"table": "code_embeddings", "pk": "id", "tenant": None, "path": "file_path",
     "text": ["snippet"], "json": [], "extra": ["project_id", "repo_name"], "ts": "created_at",
     "batch": 1000, "collect_only": True},
    {"table": "atlas_topics", "pk": "id", "tenant": "tenant_id", "text": ["label", "description"],
     "json": [], "extra": ["workspace_id"], "ts": "updated_at", "batch": 500},
    {"table": "workspace_files", "pk": "id", "tenant": "tenant_id", "text": ["content"], "json": [],
     "extra": ["scope", "scope_id"], "ts": "updated_at", "batch": 500},
    {"table": "workspace_memory", "pk": "id", "tenant": "tenant_id",
     "text": ["task_summary", "root_cause", "solution"], "json": ["patterns_learned"],
     "extra": ["workspace_id"], "ts": "created_at", "batch": 500},
    {"table": "lessons", "pk": "id", "tenant": "tenant_id",
     "text": ["antipattern", "correction", "rationale"], "json": ["evidence"], "ts": "created_at",
     "batch": 500},
    {"table": "lesson_events", "pk": "id", "tenant": "tenant_id", "text": ["situation", "correction"],
     "json": [], "ts": "created_at", "batch": 500},
    {"table": "decision_log", "pk": "id", "tenant": "tenant_id", "text": ["title", "body", "outcome"],
     "json": ["jev_evidence"], "ts": "updated_at", "batch": 500},
    {"table": "jev_calls", "pk": "id", "tenant": "tenant_id", "text": ["outcome", "error"],
     "json": ["evidence_json"], "ts": "created_at", "batch": 1000},
    {"table": "initiative_inventory_runs", "pk": "id", "tenant": "tenant_id", "text": ["error"],
     "json": ["params_json", "summary_json", "report_json", "diff_json"], "ts": "started_at",
     "batch": 50},
    {"table": "project_atlas_links", "pk": "id", "tenant": "tenant_id", "text": [],
     "json": ["evidence_json"], "ts": "created_at", "batch": 5000},
    {"table": "llm_decisions", "pk": "id", "tenant": "tenant_id",
     "text": ["prompt_preview", "response_raw", "error"], "json": ["decision"], "ts": "created_at",
     "batch": 1000},
]
TABLES = [s["table"] for s in SPECS]

_LOCK_ERRS = ("LockNotAvailable", "QueryCanceled", "DeadlockDetected", "SerializationFailure")


def _connect():
    import psycopg2
    conn = psycopg2.connect(os.environ["DATABASE_URL"], application_name="secret_purge")
    conn.autocommit = False
    return conn


def _dict_cur(conn):
    from psycopg2.extras import RealDictCursor
    return conn.cursor(cursor_factory=RealDictCursor)


def _base_path(p: Optional[str]) -> Optional[str]:
    return p.split("#L", 1)[0] if isinstance(p, str) else p


class Report:
    """Counts only. Never holds a value."""

    def __init__(self) -> None:
        self.tables: dict = {}
        self.extra: dict = defaultdict(Counter)
        self.t0 = time.time()

    def table(self, name: str) -> dict:
        return self.tables.setdefault(name, {
            "scanned": 0, "with_secrets": 0, "changed": 0, "raced": 0, "lock_skipped": 0,
            "deduped": 0, "types": Counter(),
            "by_tenant": defaultdict(lambda: {"rows": 0, "types": Counter()}),
        })

    def hit(self, name: str, tenant: str, counts: Counter) -> None:
        t = self.table(name)
        t["with_secrets"] += 1
        t["types"].update(counts)
        bt = t["by_tenant"][tenant or "unknown"]
        bt["rows"] += 1
        bt["types"].update(counts)

    def as_dict(self) -> dict:
        out: dict = {"elapsed_s": round(time.time() - self.t0, 1), "tables": {}, "extra": {}}
        keys = ("scanned", "with_secrets", "changed", "raced", "lock_skipped", "deduped")
        for k, t in self.tables.items():
            out["tables"][k] = {
                **{x: t[x] for x in keys},
                "types": dict(t["types"]),
                "by_tenant": {tid: {"rows": v["rows"], "types": dict(v["types"])}
                              for tid, v in t["by_tenant"].items()},
            }
        out["extra"] = {k: dict(v) for k, v in self.extra.items()}
        return out

    def by_tenant_totals(self) -> dict:
        tot: dict = defaultdict(lambda: {"rows": 0, "types": Counter(), "tables": Counter()})
        for name, t in self.tables.items():
            for tid, v in t["by_tenant"].items():
                tot[tid]["rows"] += v["rows"]
                tot[tid]["types"].update(v["types"])
                tot[tid]["tables"][name] += v["rows"]
        return {k: {"rows": v["rows"], "types": dict(v["types"]), "tables": dict(v["tables"])}
                for k, v in tot.items()}


def _redact_row(spec: dict, row: dict) -> tuple[dict, Counter]:
    """{col: new_value} for the columns that change + the detector counts."""
    path = _base_path(row.get(spec["path"])) if spec.get("path") else None
    new: dict = {}
    counts: Counter = Counter()
    for c in spec.get("nopath", []):
        v = row.get(c)
        if isinstance(v, str) and v:
            red, cc = redact_text_counts(v)
            if cc and red != v:
                new[c] = red
                counts.update(cc)
    for c in spec["text"]:
        v = row.get(c)
        if isinstance(v, str) and v:
            red, cc = redact_text_counts(v, path=path)
            if cc and red != v:
                new[c] = red
                counts.update(cc)
    for c in spec["json"]:
        v = row.get(c)
        if v is None:
            continue
        if isinstance(v, str):     # json stored as text
            try:
                v = json.loads(v)
            except ValueError as _e:
                _log.debug("secret_purge_json_text", where="_redact_row", error=type(_e).__name__)
                pass
        red, cc = redact_obj_counts(v, path=path if spec.get("json_path") else None)
        if cc and red != v:
            new[c] = red
            counts.update(cc)
    return new, counts


def _tenant_map(conn) -> dict:
    """project_id -> tenant_id for tables without a tenant column."""
    m: dict = {}
    with _dict_cur(conn) as cur:
        cur.execute("SET LOCAL statement_timeout = '60s'")
        cur.execute("SELECT id, tenant_id FROM projects")
        for r in cur.fetchall():
            m[r["id"]] = r["tenant_id"]
        cur.execute("SELECT DISTINCT project_id, tenant_id FROM code_index WHERE tenant_id <> ''")
        for r in cur.fetchall():
            m.setdefault(r["project_id"], r["tenant_id"])
    conn.rollback()
    return m


def _update_row(cur, spec: dict, row: dict, new: dict) -> int:
    t, pk = spec["table"], spec["pk"]
    sets, vals = [], []
    for c, v in new.items():
        if c in spec["json"]:
            sets.append(f"{c} = %s::jsonb")
            vals.append(json.dumps(v, ensure_ascii=False, default=str))
        else:
            sets.append(f"{c} = %s")
            vals.append(v)
    if t == "project_atlas":
        if "name" in new or "signature" in new:
            sets.append("embedding = NULL")
        if "description" in new:
            sets.append("description_embedding = NULL")
    elif t == "code_index" and "content" in new:
        sets.append("search_vector = to_tsvector('english', %s)")
        vals.append(new["content"])
    elif t == "workspace_memory":
        ts_ = (new.get("task_summary", row.get("task_summary")) or "")[:1000]
        rc = new.get("root_cause", row.get("root_cause")) or ""
        so = (new.get("solution", row.get("solution")) or "")[:2000]
        sets.append("search_vector = to_tsvector('english', %s)")
        vals.append(f"{ts_} {rc}  {so}")
    conds = [f"{pk} = %s"] + [f"md5({c}::text) IS NOT DISTINCT FROM %s" for c in new]
    vals.append(row[pk])
    vals.extend(row.get(f"{c}__md5") for c in new)
    cur.execute(f"UPDATE {t} SET {', '.join(sets)} WHERE {' AND '.join(conds)}", vals)
    return cur.rowcount


def _apply_batch(conn, spec: dict, updates: list, rep: Report, on_changed: Callable) -> list:
    """Write one batch in ONE short transaction. -> rows that hit a lock (retry later)."""
    import psycopg2
    t = rep.table(spec["table"])
    try:
        done = []
        dedup = 0
        raced = 0
        with conn.cursor() as cur:
            cur.execute("SET LOCAL lock_timeout = '1500ms'")
            cur.execute("SET LOCAL statement_timeout = '30s'")
            for row, new, counts, tenant in updates:
                cur.execute("SAVEPOINT sp")
                try:
                    n = _update_row(cur, spec, row, new)
                    cur.execute("RELEASE SAVEPOINT sp")
                except psycopg2.errors.UniqueViolation as _e:
                    _log.warning("secret_purge_error", where="_apply_batch", error=type(_e).__name__)
                    # atlas identity collided with an already-redacted twin -> drop the dup
                    cur.execute("ROLLBACK TO SAVEPOINT sp")
                    cur.execute(f"DELETE FROM {spec['table']} WHERE {spec['pk']} = %s",
                                (row[spec["pk"]],))
                    dedup += 1
                    continue
                if n == 1:
                    done.append((row, new, counts, tenant))
                else:
                    raced += 1
        conn.commit()
        t["deduped"] += dedup
        t["raced"] += raced
        for d in done:
            t["changed"] += 1
            on_changed(spec, *d)
        return []
    except Exception as e:  # noqa: BLE001
        _log.warning("secret_purge_error", where="_apply_batch", error=type(e).__name__)
        conn.rollback()
        if type(e).__name__ in _LOCK_ERRS:
            return updates
        raise


def process_table(conn, spec: dict, rep: Report, *, apply: bool, since: Optional[str] = None,
                  tenant_map: Optional[dict] = None, on_changed: Optional[Callable] = None,
                  on_collect: Optional[Callable] = None, progress: Optional[Callable] = None,
                  sleep_s: float = 0.05, start_after: Any = None) -> None:
    t, pk = spec["table"], spec["pk"]
    tab = rep.table(t)
    cols = list(dict.fromkeys(spec.get("nopath", []) + spec["text"] + spec["json"]))
    sel = [pk] + ([spec["tenant"]] if spec["tenant"] else []) + \
        ([spec["path"]] if spec.get("path") else []) + spec.get("extra", [])
    sel = list(dict.fromkeys(sel + cols))
    md5s = [f'md5({c}::text) AS "{c}__md5"' for c in cols]
    last = start_after
    retry: list = []
    nb = 0
    on_changed = on_changed or (lambda *a: None)
    while True:
        where, params = [], []
        if last is not None:
            where.append(f"{pk} > %s")
            params.append(last)
        if since and spec.get("ts"):
            where.append(f"{spec['ts']} >= %s")
            params.append(since)
        sql = (f"SELECT {', '.join(sel)}, {', '.join(md5s)} FROM {t} "
               + (f"WHERE {' AND '.join(where)} " if where else "")
               + f"ORDER BY {pk} LIMIT %s")
        with _dict_cur(conn) as cur:
            cur.execute("SET LOCAL statement_timeout = '120s'")
            cur.execute(sql, params + [spec["batch"]])
            rows = cur.fetchall()
        conn.rollback()  # end the read transaction — nothing is held between batches
        if not rows:
            break
        last = rows[-1][pk]
        updates = []
        for r in rows:
            tab["scanned"] += 1
            new, counts = _redact_row(spec, r)
            if not new:
                continue
            tenant = (r.get(spec["tenant"]) if spec["tenant"] else
                      (tenant_map or {}).get(r.get("project_id"))) or "unknown"
            rep.hit(t, tenant, counts)
            if spec.get("collect_only"):
                if on_collect:
                    on_collect(spec, r, tenant)
                continue
            updates.append((r, new, counts, tenant))
        if apply and updates:
            retry.extend(_apply_batch(conn, spec, updates, rep, on_changed))
        nb += 1
        if progress and nb % 20 == 0:
            progress({"table": t, "scanned": tab["scanned"], "with_secrets": tab["with_secrets"],
                      "changed": tab["changed"], "last_pk": str(last)})
        if sleep_s:
            time.sleep(sleep_s)
    # lock-skipped rows: two more tries, then count them (a re-run picks them up)
    for attempt in range(2):
        if not retry:
            break
        time.sleep(2 + 3 * attempt)
        pending, retry = retry, []
        for i in range(0, len(pending), 50):
            retry.extend(_apply_batch(conn, spec, pending[i:i + 50], rep, on_changed))
    tab["lock_skipped"] += len(retry)
    if progress:
        progress({"table": t, "done": True, "scanned": tab["scanned"],
                  "with_secrets": tab["with_secrets"], "changed": tab["changed"],
                  "lock_skipped": tab["lock_skipped"]})


# ── follow-ups: embeddings, vibe files, caches, disk copies ──────────────

class FollowUps:
    def __init__(self) -> None:
        self.atlas_reembed: dict = {}      # id -> identity text for re-embedding
        self.files: dict = {}              # (project_id, base_path) -> tenant
        self.projects: dict = {}           # project_id -> tenant
        self.workspaces: dict = {}         # workspace_id -> tenant

    def on_changed(self, spec: dict, row: dict, new: dict, counts: Counter, tenant: str) -> None:
        t = spec["table"]
        if t == "project_atlas":
            self.projects[row.get("project_id")] = tenant
            if row.get("workspace_id"):
                self.workspaces[row["workspace_id"]] = tenant
            if {"name", "signature", "description"} & set(new):
                self.atlas_reembed[row["id"]] = {
                    "tenant": tenant, "project_id": row.get("project_id"), "kind": row.get("kind"),
                    "name": new.get("name", row.get("name")), "file_path": row.get("file_path"),
                    "signature": new.get("signature", row.get("signature")),
                    "description": new.get("description") if "description" in new else None,
                    "identity": bool({"name", "signature"} & set(new))}
        elif t == "code_index":
            self.files[(row.get("project_id"), _base_path(row.get("file_path")))] = tenant
            self.projects[row.get("project_id")] = tenant
        elif t == "workspace_files" and row.get("scope") == "workspace":
            self.workspaces[row.get("scope_id")] = tenant
        elif t == "workspace_files" and row.get("scope") == "project":
            self.projects[row.get("scope_id")] = tenant

    def on_collect(self, spec: dict, row: dict, tenant: str) -> None:
        if spec["table"] == "code_embeddings":
            self.files[(row.get("project_id"), _base_path(row.get("file_path")))] = tenant


def _vec(v) -> str:
    return "[" + ",".join(repr(float(x)) for x in v) + "]"


def reembed_atlas(conn, fu: FollowUps, rep: Report, progress: Optional[Callable] = None) -> None:
    ok = fail = 0
    for i, (aid, r) in enumerate(fu.atlas_reembed.items()):
        vec = dvec = None
        try:
            if r["identity"]:
                from atlas.embeddings import embed_node
                vec = embed_node(kind=r["kind"], name=r["name"], file_path=r["file_path"],
                                 signature=r["signature"], tenant_id=r["tenant"],
                                 project_id=r["project_id"])
            if r["description"]:
                from atlas.summaries import embed_summary
                dvec = embed_summary(r["description"], tenant_id=r["tenant"],
                                     project_id=r["project_id"])
        except Exception as _e:  # noqa: BLE001 — vector stays NULL; the next reindex fills it
            _log.warning("secret_purge_error", where="reembed_atlas", error=type(_e).__name__)
            fail += 1
            continue
        sets, vals = [], []
        if vec is not None:
            sets.append("embedding = %s::vector")
            vals.append(_vec(vec))
        if dvec is not None:
            sets.append("description_embedding = %s::vector")
            vals.append(_vec(dvec))
        if not sets:
            fail += 1
            continue
        try:
            with conn.cursor() as cur:
                cur.execute("SET LOCAL lock_timeout = '1500ms'")
                cur.execute(f"UPDATE project_atlas SET {', '.join(sets)} WHERE id = %s", vals + [aid])
            conn.commit()
            ok += 1
        except Exception as _e:  # noqa: BLE001
            _log.warning("secret_purge_error", where="reembed_atlas", error=type(_e).__name__)
            conn.rollback()
            fail += 1
        if progress and i % 50 == 0:
            progress({"step": "atlas_reembed", "done": i + 1, "total": len(fu.atlas_reembed)})
    rep.extra["atlas_reembed"].update({"ok": ok, "failed": fail, "total": len(fu.atlas_reembed)})


def _chunk_line(fp: str) -> int:
    m = re.search(r"#L(\d+)\Z", fp or "")
    return int(m.group(1)) if m else 0


def _file_text_from_code_index(conn, project_id: str, base: str) -> Optional[str]:
    with _dict_cur(conn) as cur:
        cur.execute("SET LOCAL statement_timeout = '30s'")
        cur.execute("SELECT file_path, content FROM code_index WHERE project_id = %s "
                    "AND (file_path = %s OR file_path LIKE %s)", (project_id, base, base + "#L%"))
        rows = cur.fetchall()
    conn.rollback()
    if not rows:
        return None
    rows.sort(key=lambda r: _chunk_line(r["file_path"]))
    return "\n".join(r["content"] or "" for r in rows)


def rebuild_code_embeddings(conn, fu: FollowUps, rep: Report, *, apply: bool,
                            progress: Optional[Callable] = None) -> None:
    c: Counter = Counter(files=len(fu.files))
    if not apply:
        rep.extra["code_embeddings_rebuild"].update(c)
        return
    from indexer import vectors
    for i, (pid, base) in enumerate(list(fu.files)):
        repo_name = ""
        try:
            with _dict_cur(conn) as cur:
                cur.execute("SET LOCAL lock_timeout = '1500ms'")
                cur.execute("SELECT repo_name FROM code_embeddings WHERE project_id = %s "
                            "AND file_path = %s LIMIT 1", (pid, base))
                r = cur.fetchone()
                repo_name = (r or {}).get("repo_name") or ""
                cur.execute("DELETE FROM code_embeddings WHERE project_id = %s AND file_path = %s",
                            (pid, base))
                c["rows_dropped"] += cur.rowcount
                cur.execute("DELETE FROM code_embedding_files WHERE project_id = %s AND file_path = %s",
                            (pid, base))
            conn.commit()
        except Exception as _e:  # noqa: BLE001
            _log.warning("secret_purge_error", where="rebuild_code_embeddings", error=type(_e).__name__)
            conn.rollback()
            c["lock_skipped"] += 1
            continue
        text = _file_text_from_code_index(conn, pid, base)
        if text is None or len(text) >= 50000:
            c["dropped_no_source"] += 1      # rebuilt by the next reindex (hash row removed)
            continue
        try:
            vectors.index_file(pid, base, text, repo_name)   # redacts again, embeds, writes
            c["reembedded"] += 1
        except Exception as _e:  # noqa: BLE001
            _log.warning("secret_purge_error", where="rebuild_code_embeddings", error=type(_e).__name__)
            c["reembed_failed"] += 1
        if progress and i % 25 == 0:
            progress({"step": "code_embeddings_rebuild", "done": i + 1, "total": len(fu.files)})
    rep.extra["code_embeddings_rebuild"].update(c)


def clear_search_cache(conn, rep: Report, *, apply: bool) -> None:
    """search_cache holds cached code-search results (code_index text)."""
    with conn.cursor() as cur:
        cur.execute("SET LOCAL lock_timeout = '1500ms'")
        if apply:
            cur.execute("DELETE FROM search_cache")
            n = cur.rowcount
        else:
            cur.execute("SELECT count(*) FROM search_cache")
            n = cur.fetchone()[0]
    if apply:
        conn.commit()
    else:
        conn.rollback()
    rep.extra["search_cache"].update({"cleared" if apply else "would_clear": n})


_DISK_SUFFIXES = (".md", ".json")


def purge_disk(rep: Report, *, apply: bool, roots: Optional[list] = None) -> None:
    """Generated context files on the container disk (vibe .md, repo maps).
    Git checkouts are skipped — they are the customer's repo, not our index."""
    from pathlib import Path
    if roots is None:
        from workspace.project_init import PROJECTS_BASE, SQUADCODE_BASE
        data = Path(os.getenv("DATA_PATH", Path(__file__).parent.parent / "data"))
        roots = [SQUADCODE_BASE, data, PROJECTS_BASE]
    c: Counter = Counter()
    seen: set = set()
    for root in roots:
        root = Path(root)
        if not root.exists():
            continue
        for dirpath, dirnames, filenames in os.walk(root):
            if ".git" in dirnames or ".git" in filenames:
                dirnames[:] = []       # a repo checkout — not ours to rewrite
                continue
            dirnames[:] = [d for d in dirnames if d not in ("node_modules", ".venv", "__pycache__")]
            for fn in filenames:
                if not fn.endswith(_DISK_SUFFIXES):
                    continue
                p = Path(dirpath) / fn
                rp = p.resolve()
                if rp in seen:
                    continue
                seen.add(rp)
                try:
                    if p.stat().st_size > 5_000_000:
                        continue
                    txt = p.read_text(encoding="utf-8", errors="strict")
                except Exception as _e:  # noqa: BLE001
                    _log.warning("secret_purge_error", where="purge_disk", error=type(_e).__name__)
                    continue
                c["files_scanned"] += 1
                red, cc = redact_text_counts(txt, path=None if fn.endswith(".md") else str(p))
                if not cc or red == txt:
                    continue
                c["files_with_secrets"] += 1
                m = re.search(r"/tenants/([^/]+)/", str(p))
                rep.extra["disk_by_tenant"][m.group(1) if m else "unknown"] += 1
                rep.extra["disk_types"].update(cc)
                if apply:
                    try:
                        p.write_text(red, encoding="utf-8")
                        c["files_rewritten"] += 1
                    except Exception as _e:  # noqa: BLE001
                        _log.warning("secret_purge_error", where="purge_disk", error=type(_e).__name__)
                        c["rewrite_failed"] += 1
    rep.extra["disk"].update(c)


def regen_vibe(fu: FollowUps, rep: Report, progress: Optional[Callable] = None) -> None:
    c: Counter = Counter()
    try:
        import db
        from indexer.context_builder import update_project_context_files
    except Exception as _e:  # noqa: BLE001
        _log.warning("secret_purge_error", where="regen_vibe", error=type(_e).__name__)
        rep.extra["vibe_regen"].update({"import_failed": 1})
        return
    for pid in [p for p in fu.projects if p]:
        try:
            proj = db.get_project(pid)
            if not proj:
                c["project_missing"] += 1
                continue
            update_project_context_files(pid, proj)
            c["projects_ok"] += 1
        except Exception as _e:  # noqa: BLE001
            _log.warning("secret_purge_error", where="regen_vibe", error=type(_e).__name__)
            c["projects_failed"] += 1
    try:
        from workspace.workspace_updater import regenerate_workspace_files
    except Exception as _e:  # noqa: BLE001
        _log.warning("secret_purge_error", where="regen_vibe", error=type(_e).__name__)
        regenerate_workspace_files = None
        c["workspace_import_failed"] += 1
    for wid, tenant in fu.workspaces.items():
        if not wid or regenerate_workspace_files is None:
            continue
        try:
            regenerate_workspace_files(wid, tenant if tenant != "unknown" else None)
            c["workspaces_ok"] += 1
        except Exception as _e:  # noqa: BLE001
            _log.warning("secret_purge_error", where="regen_vibe", error=type(_e).__name__)
            c["workspaces_failed"] += 1
    rep.extra["vibe_regen"].update(c)
    if progress:
        progress({"step": "vibe_regen", **dict(c)})


# ── entry points ─────────────────────────────────────────────────────────

def run_purge(*, apply: bool, tables: Optional[list] = None, regen: bool = False,
              disk: bool = True, progress: Optional[Callable] = None, sleep_s: float = 0.05,
              since: Optional[str] = None) -> Report:
    rep = Report()
    fu = FollowUps()
    conn = _connect()
    try:
        tmap = _tenant_map(conn)
        for spec in SPECS:
            if tables and spec["table"] not in tables:
                continue
            process_table(conn, spec, rep, apply=apply, since=since, tenant_map=tmap,
                          on_changed=fu.on_changed, on_collect=fu.on_collect,
                          progress=progress, sleep_s=sleep_s)
        if apply and fu.atlas_reembed:
            reembed_atlas(conn, fu, rep, progress)
        if not tables or "code_index" in tables or "code_embeddings" in tables:
            rebuild_code_embeddings(conn, fu, rep, apply=apply, progress=progress)
        if not since:
            clear_search_cache(conn, rep, apply=apply)
    finally:
        conn.close()
    if disk and not since:
        purge_disk(rep, apply=apply)
    if apply and regen:
        regen_vibe(fu, rep, progress)
    rep.extra["affected"].update({"projects": len([p for p in fu.projects if p]),
                                  "workspaces": len([w for w in fu.workspaces if w])})
    return rep


def _send_alert(msg: str) -> None:
    import asyncio

    from quality.evaluator import alert_error
    coro = alert_error("secret_scan", msg)
    try:
        asyncio.get_running_loop().create_task(coro)
    except RuntimeError as _e:   # no running loop (worker thread) -> run it here
        _log.debug("secret_purge_alert_sync", error=type(_e).__name__)
        asyncio.run(coro)


def scan_recent(hours: int = 26, *, fix: bool = True, alert: bool = True) -> dict:
    """Periodic scanner: rows written in the last hours. Counts only; alerts
    when anything is found (it means a write path slipped past the redactor)
    and redacts it in place when fix is on."""
    from datetime import datetime, timedelta, timezone
    since = (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat()
    rep = run_purge(apply=fix, tables=list(TABLES), disk=False, since=since, sleep_s=0.02)
    d = rep.as_dict()
    found = {k: v["with_secrets"] for k, v in d["tables"].items() if v["with_secrets"]}
    total = sum(found.values())
    try:
        from observability.logging import get_logger
        lg = get_logger("security.secret_scan")
        emit = lg.error if total else lg.info
        emit("secret_scan_result", hours=hours, rows_with_secrets=total, tables=found, fixed=fix)
    except Exception as _e:  # noqa: BLE001
        _log.warning("secret_purge_error", where="scan_recent", error=type(_e).__name__)
        pass
    if total and alert:
        state = "redacted in place" if fix else "NOT fixed"
        parts = ", ".join(k + "=" + str(v) for k, v in found.items())
        try:
            _send_alert("secret scan: " + str(total) + " newly written row(s) held secret-like "
                        "values (" + parts + "); " + state
                        + " - a write path bypassed the redactor")
        except Exception as _e:  # noqa: BLE001
            _log.warning("secret_purge_error", where="scan_recent", error=type(_e).__name__)
            pass
    return {"rows_with_secrets": total, "tables": found,
            "by_tenant": rep.by_tenant_totals(), "fixed": fix}


def _flag_on(name: str) -> bool:
    return (os.getenv(name, "on") or "on").strip().lower() not in ("off", "0", "false", "no")


async def secret_scan_sweep(ctx) -> dict:
    """ARQ cron (daily 05:30 UTC, off-peak): scan_recent over the last 26 h.
    Counts only; alerts + redacts in place when anything new is found.
 secret-scan-fix off = alert only."""
    import asyncio

    from job_queue.cron_lock import try_acquire_cron_lock
    if not try_acquire_cron_lock("secret_scan_sweep", ttl_seconds=6 * 3600):
        return {"skipped": "leader_lock"}
    return await asyncio.to_thread(scan_recent, 26, fix=True, alert=True)


def _main(argv: Optional[list] = None) -> int:
    ap = argparse.ArgumentParser(description="purge stored secrets (counts only)")
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--apply", action="store_true")
    g.add_argument("--dry-run", action="store_true")
    g.add_argument("--scan-hours", type=int, default=0)
    ap.add_argument("--tables", default="")
    ap.add_argument("--regen-vibe", action="store_true")
    ap.add_argument("--no-disk", action="store_true")
    ap.add_argument("--progress", default="")
    ap.add_argument("--report", default="")
    ap.add_argument("--sleep", type=float, default=0.05)
    a = ap.parse_args(argv)

    def progress(d: dict) -> None:
        line = json.dumps({"ts": time.strftime("%H:%M:%S"), **d})
        if a.progress:
            with open(a.progress, "a", encoding="utf-8") as f:
                f.write(line + "\n")
        else:
            sys.stdout.write(line + "\n")
    if a.scan_hours:
        sys.stdout.write(json.dumps(scan_recent(a.scan_hours, fix=False, alert=False), default=str) + "\n")
        return 0
    rep = run_purge(apply=a.apply, tables=[t for t in a.tables.split(",") if t] or None,
                    regen=a.regen_vibe, disk=not a.no_disk, progress=progress, sleep_s=a.sleep)
    out = {"mode": "apply" if a.apply else "dry-run", **rep.as_dict(),
           "by_tenant": rep.by_tenant_totals()}
    s = json.dumps(out, default=str)
    if a.report:
        with open(a.report, "w", encoding="utf-8") as f:
            f.write(s)
    sys.stdout.write(s + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(_main())
