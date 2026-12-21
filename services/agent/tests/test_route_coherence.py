"""route_coherence — a backend route rename/removal that a sibling still calls
must be caught. Regression for spec_1577c23a: the executor renamed
`bundle-offer-purchases` → `BundleOfferPurchases` while adding report columns;
the frontend (different repo) still called the old path → the report 404s.

Locked here:
  * a route literal removed (on `-`) and not re-added (on `+`) is detected
  * a distinctive route (bundle-offer-purchases) is flagged; a bare generic
    verb (export/get) is not
  * a violation fires ONLY when a sibling actually references the removed route
  * corrective_directive names the route + the consumer
"""
from __future__ import annotations

from v2.route_coherence import (
    corrective_directive,
    detect_removed_routes,
    find_violations,
)

# The real spec_1577c23a controller diff (add columns → also renamed the route).
_RENAME_DIFF = """+++ b/MAS.APII/Controllers/ReportsController.cs
-        [HttpGet("bundle-offer-purchases")]
+        [HttpGet("BundleOfferPurchases")]
-        [HttpGet("bundle-offer-purchases/export")]
+        [HttpGet("BundleOfferPurchases/Excel")]
         public async Task<IActionResult> GetBundleOfferPurchases()
"""

# Additive-only diff: a new column, no route touched.
_ADDITIVE_DIFF = """+++ b/MAS.APII/Controllers/ReportsController.cs
         [HttpGet("bundle-offer-purchases")]
+                ws.Cells[row, 3].Value = o.phone;
"""


def test_detects_renamed_route():
    got = detect_removed_routes(_RENAME_DIFF)
    routes = {r["route"] for r in got}
    assert "bundle-offer-purchases" in routes
    assert "bundle-offer-purchases/export" in routes


def test_additive_change_removes_no_route():
    assert detect_removed_routes(_ADDITIVE_DIFF) == []


def test_generic_segment_not_distinctive():
    # a route whose only segment is a generic verb must NOT be flagged
    diff = '+++ b/X.cs\n-        [HttpGet("export")]\n+        [HttpGet("excel")]\n'
    assert detect_removed_routes(diff) == []


def test_non_dotnet_diff_skipped():
    diff = '+++ b/src/app.ts\n-  this.http.get("/api/report/bundle-offer-purchases")\n'
    assert detect_removed_routes(diff) == []


def test_violation_only_when_sibling_references_it():
    # sibling DOES call the old route → violation
    def hit(route):
        return [{"project_id": "proj_fe", "repo_name": "Panel",
                 "file_path": "src/app/core/services/reports.service.ts"}]
    v = find_violations(_RENAME_DIFF, hit)
    assert any(x["route"] == "bundle-offer-purchases" for x in v)

    # no sibling reference → no violation (a genuinely-unused route rename)
    def miss(_route):
        return []
    assert find_violations(_RENAME_DIFF, miss) == []


def test_directive_names_route_and_consumer():
    def hit(route):
        return [{"project_id": "proj_fe", "repo_name": "Panel",
                 "file_path": "reports.service.ts"}]
    v = find_violations(_RENAME_DIFF, hit)
    msg = corrective_directive(v)
    assert "bundle-offer-purchases" in msg
    assert "Panel" in msg or "reports.service.ts" in msg
    assert "RESTORE" in msg
