"""Measure atlas route coverage for one checkout (read-only).

    python scripts/atlas_route_coverage.py <checkout_dir> [--project-id proj_x]

Ground truth = atlas.routes.resolve_repo over the checkout. With --project-id and
DATABASE_URL set, the stored atlas endpoints for that project are compared
(read-only session, 5 s statement timeout) and recall / precision / missing
patterns are printed. Customer checkouts are MEASURED only - never fixtures.
"""
from __future__ import annotations

import collections
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from atlas.routes import compare, resolve_repo, route_key  # noqa: E402

_SKIP = {"node_modules", ".git", "bin", "obj", "dist", "build", ".next", "bower_components",
         ".venv", "venv", "__pycache__", ".angular"}
_EXTS = (".cs", ".py", ".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs")


def load_checkout(base: str) -> tuple[dict, dict]:
    files, sizes = {}, {}
    for dp, dn, fn in os.walk(base):
        dn[:] = [d for d in dn if d not in _SKIP]
        for f in fn:
            if not f.endswith(_EXTS) or f.endswith(".d.ts") or ".min." in f:
                continue
            fp = os.path.join(dp, f)
            rel = os.path.relpath(fp, base).replace(os.sep, "/")
            try:
                sz = os.path.getsize(fp)
                if sz > 5_000_000:
                    continue
                with open(fp, encoding="utf-8", errors="replace") as fh:
                    files[rel] = fh.read()
                sizes[rel] = sz
            except OSError:
                continue
    return files, sizes


def atlas_keys(project_id: str) -> set:
    import psycopg2  # noqa: PLC0415
    conn = psycopg2.connect(os.environ["DATABASE_URL"], options="-c statement_timeout=5000")
    conn.set_session(readonly=True, autocommit=True)
    try:
        cur = conn.cursor()
        cur.execute("SELECT kind, name FROM project_atlas WHERE project_id = %s AND "
                    "(kind = 'endpoint' OR (kind = 'route' AND file_path LIKE '%%.py'))", (project_id,))
        out = set()
        for kind, name in cur.fetchall():
            parts = (name or "").split(None, 1)
            if kind == "route":
                out.add(route_key("ANY", name))
            elif len(parts) == 2 and parts[0].isalpha():
                out.add(route_key(parts[0], parts[1]))
        return out
    finally:
        conn.close()


def main(argv: list[str]) -> int:
    if not argv:
        print(__doc__)
        return 2
    base = argv[0]
    pid = argv[argv.index("--project-id") + 1] if "--project-id" in argv else None
    files, sizes = load_checkout(base)
    routes = resolve_repo(files)
    truth = {route_key(r.method, r.path) for r in routes}
    report = {"files": len(files), "truth_routes": len(truth),
              "styles": dict(collections.Counter(r.style for r in routes)),
              "files_over_100kb": sum(1 for s in sizes.values() if s > 100_000)}
    if pid and os.getenv("DATABASE_URL"):
        res = compare(truth, atlas_keys(pid))
        report.update({k: res[k] for k in ("got", "recall", "precision")})
        report["sample_missing"] = [" ".join(x) for x in res["missing"][:10]]
        report["sample_extra"] = [" ".join(x) for x in res["extra"][:10]]
    print(json.dumps(report, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
