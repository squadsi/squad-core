"""tools.embeddings — embedding dimension status and re-index.

    python -m tools.embeddings status
    python -m tools.embeddings reindex [--dim N] [--project P] [--limit N] [--dry-run]

After you switch the embedding model (SQ_EMBEDDINGS_PROVIDER / _MODEL) to one
with a different vector size, set SQ_EMBEDDINGS_DIM to that size (in .env, so
the API and the worker agree) and run `reindex`:

1. every vector column is resized to the configured dimension (values of a
   resized column are cleared — they cannot be compared across sizes);
2. atlas nodes (project_atlas.embedding + description_embedding) are
   re-embedded with the current model;
3. code_embeddings rows without a vector are removed with their file markers so
   the next repo index re-embeds those files; topic centroids are rebuilt by
   the next clustering run.

Exit code 1 when the configured model returns vectors of another size.
"""
from __future__ import annotations

import argparse
import json
import sys


def _cursor():
    import db  # noqa: PLC0415
    return db.get_cursor()


def _vec(v: list[float]) -> str:
    return "[" + ",".join(repr(float(x)) for x in v) + "]"


def status() -> dict:
    from atlas import embeddings, vector_schema  # noqa: PLC0415
    out: dict = {"configured_dim": vector_schema.configured_dim(), "provider": embeddings.embeddings_provider()}
    with _cursor() as cur:
        out["pgvector"] = vector_schema.has_pgvector(cur)
        dims = vector_schema.current_dims(cur) if out["pgvector"] else {}
        out["columns"] = {f"{t}.{c}": d for (t, c), d in dims.items()}
        out["mismatched"] = [k for k, d in out["columns"].items() if d is not None and d != out["configured_dim"]]
        counts = {}
        for table, col in vector_schema.VECTOR_COLUMNS:
            if dims.get((table, col)) is None:
                continue
            cur.execute(f"SELECT count(*) AS n, count({col}) AS e FROM {table}")
            r = cur.fetchone()
            r = dict(r) if not isinstance(r, (tuple, list)) else {"n": r[0], "e": r[1]}
            counts[f"{table}.{col}"] = {"rows": int(r["n"]), "embedded": int(r["e"])}
        out["rows"] = counts
    return out


def probe_model_dim() -> int | None:
    """Size of the vectors the configured model returns now (None = embeddings off / failed)."""
    from atlas import embeddings  # noqa: PLC0415
    if embeddings.embeddings_provider() == "off":
        return None
    v = embeddings.embed_text("dimension probe")
    return len(v) if isinstance(v, list) else None


def reindex(*, dim: int | None = None, project: str = "", limit: int = 0, dry_run: bool = False,
            embed=None) -> dict:
    from atlas import embeddings, vector_schema  # noqa: PLC0415
    dim = int(dim or vector_schema.configured_dim())
    embed = embed or embeddings.embed_text
    report: dict = {"dim": dim, "resized": [], "atlas_embedded": 0, "atlas_failed": 0,
                    "descriptions_embedded": 0, "code_rows_dropped": 0, "dry_run": dry_run}
    with _cursor() as cur:
        if not vector_schema.has_pgvector(cur):
            report["note"] = "pgvector not installed: nothing to do"
            return report
        report["resized"] = vector_schema.resize(cur, dim, apply=not dry_run)
        if dry_run:
            return report
        where, params = ("WHERE embedding IS NULL", [])
        if project:
            where += " AND project_id = %s"
            params.append(project)
        cur.execute(f"SELECT id, tenant_id, project_id, kind, name, file_path, signature, description, "
                    f"description_embedding IS NULL AS need_desc FROM project_atlas {where} ORDER BY id"
                    + (" LIMIT %s" if limit else ""), tuple(params + ([limit] if limit else [])))
        rows = [dict(r) for r in cur.fetchall() or []]
    compose = getattr(embeddings, "_compose_node_text", None) or (
        lambda **k: " ".join(str(v) for v in k.values() if v))
    for r in rows:
        text = compose(kind=r["kind"] or "", name=r["name"] or "", file_path=r["file_path"] or "",
                       signature=r.get("signature"))
        v = embed(text, tenant_id=r.get("tenant_id"), project_id=r.get("project_id"))
        if not isinstance(v, list) or len(v) != dim:
            report["atlas_failed"] += 1
            continue
        dv = None
        if r.get("description") and r.get("need_desc"):
            dv = embed(r["description"], tenant_id=r.get("tenant_id"), project_id=r.get("project_id"))
            dv = dv if isinstance(dv, list) and len(dv) == dim else None
        with _cursor() as cur:
            if dv is not None:
                cur.execute("UPDATE project_atlas SET embedding = %s::vector, description_embedding = %s::vector "
                            "WHERE id = %s", (_vec(v), _vec(dv), r["id"]))
                report["descriptions_embedded"] += 1
            else:
                cur.execute("UPDATE project_atlas SET embedding = %s::vector WHERE id = %s", (_vec(v), r["id"]))
        report["atlas_embedded"] += 1
    with _cursor() as cur:   # code chunks without a vector: drop them + their file markers -> re-embedded on next index
        q = "DELETE FROM code_embeddings WHERE embedding IS NULL" + (" AND project_id = %s" if project else "")
        cur.execute("SELECT to_regclass('code_embeddings') IS NOT NULL AS ok")
        ok = cur.fetchone()
        if (ok[0] if isinstance(ok, (tuple, list)) else (ok or {}).get("ok")):
            cur.execute(q, (project,) if project else ())
            report["code_rows_dropped"] = cur.rowcount or 0
            cur.execute("SELECT to_regclass('code_embedding_files') IS NOT NULL AS ok")
            ok2 = cur.fetchone()
            if report["code_rows_dropped"] and (ok2[0] if isinstance(ok2, (tuple, list)) else (ok2 or {}).get("ok")):
                cur.execute("DELETE FROM code_embedding_files" + (" WHERE project_id = %s" if project else ""),
                            (project,) if project else ())
    return report


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m tools.embeddings")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("status")
    r = sub.add_parser("reindex")
    r.add_argument("--dim", type=int, default=0, help="target size (default: SQ_EMBEDDINGS_DIM)")
    r.add_argument("--project", default="")
    r.add_argument("--limit", type=int, default=0)
    r.add_argument("--dry-run", action="store_true")
    a = ap.parse_args(argv)
    if a.cmd == "status":
        st = status()
        got = probe_model_dim()
        st["model_dim"] = got
        print(json.dumps(st, indent=1))
        if got is not None and got != st["configured_dim"]:
            print(f"the model returns {got}-dim vectors but SQ_EMBEDDINGS_DIM={st['configured_dim']}: "
                  f"set SQ_EMBEDDINGS_DIM={got} and run: python -m tools.embeddings reindex", file=sys.stderr)
            return 1
        return 0
    got = probe_model_dim()
    target = a.dim or None
    from atlas import vector_schema  # noqa: PLC0415
    if got is not None and got != (target or vector_schema.configured_dim()):
        print(f"refusing: the model returns {got}-dim vectors, target is {target or vector_schema.configured_dim()}",
              file=sys.stderr)
        return 1
    print(json.dumps(reindex(dim=target, project=a.project, limit=a.limit, dry_run=a.dry_run), indent=1,
                     default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
