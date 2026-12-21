# Atlas route bench (synthetic)

Product-level bench for `atlas/routes.py` (the repo-level HTTP route resolver).
Each `<stack>/<case>/` directory is a tiny synthetic repo plus `expected.json`:

    {"routes": [["GET", "api/products/{id}"], ["ANY", "/blog/"], ...]}

Comparison normalises paths (case, leading/trailing slash, every path parameter
-> `{}`) and treats `ANY` as matching any verb on the same path.

Gate (CI, `tests/test_atlas_route_resolver.py`): per stack, aggregated over its
cases, recall >= 0.95 and precision >= 0.98. Run locally:

    python scripts/atlas_route_bench.py --verbose

Rules: fixtures are hand-written and generic - one case per pattern (controller
route far above the class, base-class / partial controllers, const templates,
conventional + area routes, minimal APIs + MapGroup, Django include(), DRF
routers/@action, FastAPI include_router prefixes, Flask blueprints, Express
mounts, Next.js app/pages routes, NestJS, frontend negatives). Never copy a
customer repository into this directory; customer checkouts are only MEASURED
(`scripts/atlas_route_coverage.py`).
