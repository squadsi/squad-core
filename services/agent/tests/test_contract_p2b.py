"""Contract-engine P2b (reduce GREY on real-world shapes) - unit tests.

Every P2b capability only adds evidence that an endpoint IS served / IS called
as declared; these tests pin both the new GREEN evidence and the precision
guards (nothing guessed, nothing that can turn into a RED).
"""
from __future__ import annotations

import os

from v2.contracts import full_files as ff
from v2.contracts import repo_evidence as rx
from v2.contracts import ts_dynamic as tsd
from v2.contracts import typescript as ts
from v2.contracts.registry import consumer_facts_for_diff

P2B = ()


# -- dynamic-but-resolvable paths ------------------------------------------------------

_TS = {"src/app/a.service.ts": """export const GRANTED = '/api/report/granted/{certificateId}';
export const UPD = '/admin/models/{id}';
export const NEXT = '/v1/nextlecture/{lectureId}';
export const EP = {
  nextLecture: (lectureId: number) =>
    `${BASE_URL}${NEXT.replace('{lectureId}', String(lectureId))}`,
};
export class S {
  a(certificateId) {
    const url = this.apiUrl + GRANTED.replace('{certificateId}', certificateId);
    return this.http.get(url, this.jwt());
  }
  b(id, p) { return this.http.patch(`${this.base}${withModelId(UPD, id)}`, p); }
  c(id) { return this.http.get(EP.nextLecture(id)); }
  d(section, id) { return this.http.get(`${this.base}${buildUrl(section, id)}`); }
}
"""}


def test_ts_dynamic_paths_resolve():
    got = {(f.method, f.url) for f in ts.extract_consumer_facts(_TS)}
    assert ("GET", "/api/report/granted/{certificateId}") in got       # local url = base + CONST.replace()
    assert ("PATCH", "/admin/models/{id}") in got                      # helper(CONST, id)
    assert ("GET", "/v1/nextlecture/{lectureId}") in got               # endpoints-map URL builder
    assert not any(u.endswith("/section") or "buildUrl" in u for _m, u in got)


def test_ts_helper_with_non_constant_first_arg_stays_unresolved():
    assert tsd.helper_path_arg("buildUrl(section, id)", {}, {}) == ""
    assert tsd.helper_path_arg("encodeURIComponent(UPD)", {"export:UPD": "/a/b"}, {}) == ""


_PY = '''import requests
from django.conf import settings

TOKEN_ISSUE = "/api/Authentication/service-token"


def _core_url(path):
    return settings.CORE_API_BASE_URL.rstrip("/") + path


def mint(tok):
    a = requests.post(_core_url(TOKEN_ISSUE), timeout=20)
    b = requests.get(quote(TOKEN_ISSUE), timeout=20)
    return a, b
'''


# -- repo context ------------------------------------------------------------------------

def _tree(root, files):
    for rel, body in files.items():
        p = os.path.join(root, rel)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w", encoding="utf-8") as fh:
            fh.write(body)


def test_scan_checkout_reads_config_imports_and_token_files(tmp_path):
    _tree(tmp_path, {
        ".env.example": "API=https://core.example.com\n",
        "src/app/x.component.ts": "import { Api } from './api.service';\nthis.api.load();\n",
        "src/app/api.service.ts": "import { P } from './api.endpoints';\nexport class Api {}\n",
        "src/app/api.endpoints.ts": "export const P = '/v1/things';\n",
        "Controllers/ThingsController.cs": "[HttpGet(\"mythings\")]\n",
        "node_modules/lib/mythings.js": "mythings\n",
    })
    out = ff.scan_checkout(str(tmp_path), {"mythings"}, {"src/app/x.component.ts"},
                           {"src/app/x.component.ts": "import { Api } from './api.service';\n"})
    keys = set(out)
    assert {"@repo/.env.example", "@repo/src/app/api.service.ts", "@repo/src/app/api.endpoints.ts",
            "@repo/Controllers/ThingsController.cs"} <= keys
    assert not any("node_modules" in k for k in keys)
    assert "@repo/src/app/x.component.ts" not in keys                 # changed files are not @repo


def test_strip_repo_keeps_extractors_on_the_p2_file_set():
    files = {"a.py": "x", "@ctx/b.py": "y", "@repo/c.py": "z"}
    assert ff.strip_repo(files) == {"a.py": "x", "@ctx/b.py": "y"}
    assert ff.repo_files(files) == {"c.py": "z"}


_CTRL = """using Microsoft.AspNetCore.Mvc;
[ApiController]
[Route("v1")]
public class ApiController : ControllerBase
{
    [HttpPost("mylecturecards")]
    public IActionResult Cards() { return Ok(); }
}
"""


_SVC = """export class ReportsService {
  getGranted(id) {
    return this.http.get(this.apiUrl + '/api/report/granted/' + id);
  }
  exportReport() {
    return this.http.get(this.apiUrl + '/api/reports/export');
  }
}
"""


def test_reachable_calls_need_a_caller_in_the_diff():
    full = {"@repo/src/reports.service.ts": _SVC}
    called = {"src/c.component.ts": "+++ b/src/c.component.ts\n@@ -0,0 +1 @@\n+this.reports.getGranted(this.id).subscribe();\n"}
    got = {(f.method, f.url) for f in rx.reachable_consumer_facts(called, full)}
    assert ("GET", "/api/report/granted/{p}") in got
    assert ("GET", "/api/reports/export") not in got                    # exportReport() is never called
    other = {"src/c.component.ts": "+++ b/src/c.component.ts\n@@ -0,0 +1 @@\n+this.reports.refreshDashboard();\n"}
    assert rx.reachable_consumer_facts(other, full) == []


def test_config_url_binds_by_service_subdomain_only():
    cat = [{"id": "p_auth", "name": "auth-server"}, {"id": "p_api", "name": "learning-api"}]
    diff = {".env.example": "+++ b/.env.example\n@@ -0,0 +1 @@\n+JWKS_URL=https://auth.example.com/.well-known/jwks.json\n"}
    assert rx.config_url_match("GET", "/.well-known/jwks.json", diff, {}, cat, cat[0], cat[1])
    other = {".env.example": "+++ b/.env.example\n@@ -0,0 +1 @@\n+JWKS_URL=https://keys.example.com/.well-known/jwks.json\n"}
    assert rx.config_url_match("GET", "/.well-known/jwks.json", other, {}, cat, cat[0], cat[1]) is None
    assert rx.config_url_match("POST", "/.well-known/jwks.json", diff, {}, cat, cat[0], cat[1]) is None


def test_discharge_never_touches_proven_rows():
    out = {"drift": [{"contract_id": "c", "side": "consumer", "party_key": "t1", "reason": "wrong_endpoint",
                      "unverifiable": False, "treaty_endpoint": ("GET", "/a")}]}
    res = rx.discharge_unknown_rows(out, [{"id": "c"}], {}, {}, {"t1": {"@repo/x.ts": "x"}})
    assert [r["reason"] for r in res["drift"]] == ["wrong_endpoint"]


def test_enclosing_function_python_and_ts():
    assert rx.enclosing_function("def fetch_summary(uid):\n    return get(uid)\n", 2) == "fetch_summary"
    assert rx.enclosing_function("class A {\n  getAll(): Observable<X> {\n    return this.http.get(u);\n", 3) == "getAll"
    assert rx.enclosing_function("if (x) {\n  return this.http.get(u);\n", 2) == ""
