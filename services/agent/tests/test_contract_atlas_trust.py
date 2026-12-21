"""spec_e9dbb034: absence from an incomplete atlas is never proof of "never built"."""
from __future__ import annotations

import pytest

from v2.contracts import atlas_trust as at
from v2.contracts.full_files import SCANNED_KEY, read_party_full_files

pytestmark = pytest.mark.unit

CONTRACT = {"id": "lecture_contents", "type": "http_api", "status": "locked", "version": 1,
            "endpoint": {"method": "POST", "path": "/v1/mylecturecontents"},
            "producer": {"project_id": "p_v1", "todo_id": "t_v1", "todo_idx": 0},
            "consumers": [{"project_id": "p_web", "todo_id": "t_web", "todo_idx": 1}]}
SVC = "namespace S\n{\n    public class APIService\n    {\n        public int X() { return 1; }\n    }\n}\n"
TS = ("import { HttpClient } from '@angular/common/http';\n"
      "const LECTURE = '/v1/mylecturecontents';\n"
      "export class A {\n  constructor(private http: HttpClient) {}\n"
      "  get(id: number) { return this.http.post<any>('https://api.x.com' + LECTURE, { id }); }\n}\n")
CTRL = ("using Microsoft.AspNetCore.Mvc;\nnamespace C\n{\n    [Route(\"v1\")]\n"
        "    public class APIController : Controller\n    {\n"
        "        [HttpPost(\"mylecturecontents\")]\n        public IActionResult M() { return Ok(); }\n    }\n}\n")
ATLAS = [{"method": "GET", "path": "v2/websites"}, {"method": "GET", "path": "/v1/courses"}]


def _checks(res):
    return {v.get("check") for v in res.verdicts if not v.get("passed")}


def _bench(case_id):
    import importlib.util
    import os
    root = os.path.join(os.path.dirname(__file__), "..")
    spec = importlib.util.spec_from_file_location("cb_at", os.path.join(root, "scripts", "contract_bench.py"))
    cb = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(cb)
    case = next(c for c in cb.load_cases(os.path.join(root, "tests", "contract_bench", "fixtures_ext"))
                if c["id"] == case_id)
    return cb.run_case(case)


def test_scan_sentinel_marks_a_scanned_checkout(tmp_path):
    (tmp_path / "C").mkdir()
    (tmp_path / "C" / "API.cs").write_text(CTRL.replace("mylecturecontents", "mylecturevideo"))
    (tmp_path / ".git").mkdir()
    full = read_party_full_files({"t_v1": {"S/APIService.cs": "x"}}, {"t_v1": {"project_id": "p_v1"}},
                                 lambda pid: str(tmp_path), contracts=[CONTRACT])
    assert full["t_v1"][SCANNED_KEY] == "" and not any(k.startswith("@repo/") for k in full["t_v1"])
    assert at.absence_proven([], full["t_v1"], files_given=True)[0] is True
    assert at.absence_proven([], {}, files_given=True)[0] is False
    assert at.absence_proven([], {}, files_given=False)[0] is True        # legacy callers


def test_truncated_atlas_never_proves_absence(monkeypatch):
    rows = [{"method": "GET", "path": f"/r{i}"} for i in range(6)]
    marked = at.mark(rows, cap=5)
    assert at.is_partial(marked) and len(marked) == 5 and not at.is_partial(at.mark(rows, cap=10))
    assert at.absence_proven(marked, {SCANNED_KEY: ""}, files_given=True) == (False, "atlas route list is truncated")


def test_atlas_lookup_reads_beyond_500_rows(monkeypatch):
    import sys
    import types
    seen = {}

    def _routes(tenant, workspace_id="", project_id="", limit=500):
        seen["limit"] = limit
        return [{"method": "POST", "path": f"/v1/r{i}"} for i in range(min(limit, 542))]
    monkeypatch.setitem(sys.modules, "atlas.db", types.SimpleNamespace(producer_routes_for=_routes))
    from v2.orchestration import finalize_contracts as fc
    out = fc.atlas_producer_routes_lookup("t")({"id": "p_v1", "workspace_id": "w"})
    assert seen["limit"] > 542 and len(out) == 542 and not at.is_partial(out)
