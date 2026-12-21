"""Contract-engine P2 unit tests: envelope / request body / service binding /
three-way stale contract + explicit relock / full-file fallback / one checker."""
from __future__ import annotations

from types import SimpleNamespace as NS

import pytest

from v2.contracts import checker, service_bind, shape_cs_ts, shape_model, shape_py
from v2.contracts.shape_model import RequestShape, ResponseShape


def _fact(path, line, method="GET", url="/api/x", base_url=""):
    return NS(file_path=path, line_no=line, method=method, url=url, base_url=base_url)


# -- shape model ------------------------------------------------------------------

def test_envelope_mismatch_needs_both_sides():
    lst, env = ResponseShape("list", where="c:1"), ResponseShape("object", frozenset({"success", "data"}), where="p:1")
    assert shape_model.envelope_mismatch(env, lst)
    assert shape_model.envelope_mismatch(None, lst) == ""
    assert shape_model.envelope_mismatch(env, None) == ""
    assert shape_model.envelope_mismatch(env, ResponseShape("object", frozenset({"data"}))) == ""
    # a consumer reading an envelope key the server never returns
    assert "items" in shape_model.envelope_mismatch(env, ResponseShape("object", frozenset({"items"})))
    # a spread on the server side proves nothing about missing keys
    assert shape_model.envelope_mismatch(ResponseShape("object", frozenset({"a"}), True),
                                         ResponseShape("object", frozenset({"data"}))) == ""


def test_contract_envelope_stale_only_when_code_agrees():
    env = ResponseShape("object", frozenset({"success", "data"}))
    cons = ResponseShape("object", frozenset({"data"}))
    arr = shape_model.contract_response({"type": "array", "items": {"type": "object"}})
    assert shape_model.contract_envelope_stale(arr, env, cons)
    assert shape_model.contract_envelope_stale(arr, env, ResponseShape("list")) == ""


def test_request_mismatch_and_case_insensitive_dotnet():
    prod = RequestShape(required={"Title"}, declared={"Title", "Body"}, case_insensitive=True)
    assert shape_model.request_mismatch(prod, RequestShape(keys={"title", "body"})) == ""
    assert "Title" in shape_model.request_mismatch(prod, RequestShape(keys={"name"}))
    py = RequestShape(required={"code"}, declared={"code"}, types={"code": "string"})
    assert "code" in shape_model.request_mismatch(py, RequestShape(keys={"code"}, types={"code": "number"}))
    num = RequestShape(required={"n"}, declared={"n"}, types={"n": "number"})
    assert shape_model.request_mismatch(num, RequestShape(keys={"n"}, types={"n": "string"})) == ""


# -- python extraction --------------------------------------------------------------

_DRF = {"v.py": '''from rest_framework.decorators import api_view
from helpers import api_response


@api_view(["GET"])
def short_courses(request):
    return api_response(success=True, data=[], message="ok")
''', "urls.py": '''from django.urls import path
from . import views
urlpatterns = [path("api/short-courses", views.short_courses)]
''', "@ctx/helpers.py": '''from rest_framework.response import Response


def api_response(success=True, data=None, message=""):
    return Response({"success": success, "data": data, "message": message})
'''}


def test_python_producer_envelope_via_helper_and_urls():
    mods = shape_py.parse_all(_DRF)
    s = shape_py.producer_response(mods, _fact("urls.py", 3))
    assert s.kind == "object" and {"success", "data"} <= set(s.keys)


def test_python_consumer_expectation_follows_helper_and_caller():
    src = {"c.py": '''import httpx


def parse(payload):
    if not isinstance(payload, list):
        raise ValueError("x")
    return payload


class C:
    async def go(self):
        async with httpx.AsyncClient() as client:
            resp = await client.get(self._base + "/api/x")
            return parse(resp.json())
'''}
    mods = shape_py.parse_all(src)
    assert shape_py.consumer_expectation(mods, _fact("c.py", 13)).kind == "list"


def test_python_tolerant_consumer_is_unknown():
    src = {"c.py": '''import requests


def f(base):
    p = requests.get(base + "/api/x").json()
    if isinstance(p, list):
        return p
    return p.get("data")
'''}
    assert shape_py.consumer_expectation(shape_py.parse_all(src), _fact("c.py", 5)) is None


def test_python_payload_and_base_through_constructor():
    src = {"c.py": '''import httpx


class Client:
    def __init__(self, base_url: str, timeout: float = 5.0):
        self._base = base_url.strip().rstrip("/")

    async def save(self, cid, text):
        async with httpx.AsyncClient() as c:
            return await c.post(f"{self._base}/api/x/{cid}", json={"description": text, "n": 3})
''', "deps.py": '''from c import Client
from settings import settings


def client():
    return Client(base_url=settings.b2b_api_base_url)
'''}
    mods = shape_py.parse_all(src)
    f = _fact("c.py", 10, "POST")
    pay = shape_py.consumer_payload(mods, f)
    assert pay.keys == {"description", "n"} and pay.types == {"n": "number"}
    assert shape_py.consumer_base(mods, f) == "b2b_api_base_url"


def test_python_pydantic_required_fields():
    src = {"a.py": '''from fastapi import APIRouter
from pydantic import BaseModel
router = APIRouter()


class Body(BaseModel):
    title: str
    note: str = ""


@router.post("/x")
async def h(body: Body):
    return {"ok": True}
'''}
    r = shape_py.producer_request(shape_py.parse_all(src), _fact("a.py", 12, "POST"))
    assert r.required == {"title"} and r.declared == {"title", "note"}


# -- C# / TS ---------------------------------------------------------------------------

def test_csharp_ok_envelope_and_frombody():
    cs = {"C.cs": '''public class Dto { [Required] public string Title { get; set; } public int N { get; set; } }
[Route("api/x")]
public class XController : ControllerBase
{
    [HttpPost]
    public IActionResult Create([FromBody] Dto dto)
    {
        if (dto == null) return BadRequest();
        return Ok(new { success = true, Data = items });
    }
}
'''}
    resp, req = shape_cs_ts.cs_producer(cs, _fact("C.cs", 5, "POST"))
    assert resp.kind == "object" and set(resp.keys) == {"success", "data"}
    assert req.required == {"Title"} and req.case_insensitive


def test_ts_generic_list_and_interface_envelope():
    ts = {"s.ts": '''export interface ApiResponse<T> { success: boolean; data: T; }
export class S {
  a() { return this.http.get<Course[]>('/api/a'); }
  b() { return this.http.get<ApiResponse<Course[]>>(`${environment.lmsApiUrl}/api/b`); }
  c() { return this.http.post('/api/c', { title, body: text }); }
}
'''}
    assert shape_cs_ts.ts_consumer(ts, _fact("s.ts", 3))[0].kind == "list"
    exp, _p, base = shape_cs_ts.ts_consumer(ts, _fact("s.ts", 4))
    assert exp.kind == "object" and {"success", "data"} <= set(exp.keys) and base == "lmsApiUrl"
    assert shape_cs_ts.ts_consumer(ts, _fact("s.ts", 5, "POST"))[1].keys == {"title", "body"}


# -- service binding ------------------------------------------------------------------------

CAT = [{"id": "p1", "name": "v1API"}, {"id": "p2", "name": "b2bService"}, {"id": "p3", "name": "superagent"}]


def test_service_bind_by_name_default_and_explicit():
    assert service_bind.bind("b2b_api_base_url", CAT, {})[0]["id"] == "p2"
    assert service_bind.bind("api_base_url", CAT, {})[0] is None            # generic: unbound
    texts = {"cfg.py": 'class S:\n    lms_url: str = "https://v1-api.internal:5000"\n'}
    assert service_bind.bind("lms_url", CAT, texts)[0]["id"] == "p1"
    cons = {"settings": {"service_bindings": {"api_base_url": "p3"}}}
    assert service_bind.bind("api_base_url", CAT, {}, cons)[0]["id"] == "p3"


def test_extractors_stay_linear_on_pathological_files():
    """Prod replay 2026-10-22: an overlapping \\s* pattern in default_url hung on a
    whitespace-heavy file. Every P2 regex must stay fast on adversarial input."""
    import time
    blob = ("\n" * 20000) + (" " * 20000) + "- " * 5000 + "b2b_api_base_url" + " " * 5000
    t = time.time()
    assert service_bind.default_url("b2b_api_base_url", {"x.yml": blob, "y.py": blob}) == ""
    cs = {"C.cs": "public " + " " * 30000 + "class X {" + "public " * 3000 + "}"}
    shape_cs_ts.cs_producer(cs, _fact("C.cs", 1))
    ts = {"s.ts": "interface AResponse {" + " " * 30000 + "}\n" + "x.get<AResponse>('/a')"}
    shape_cs_ts.ts_consumer(ts, _fact("s.ts", 2))
    assert time.time() - t < 3.0


def test_consumer_row_ignores_sibling_contract_calls_and_named_constants():
    from v2.contracts import treaty_support as ts
    sib = [{"endpoint": {"method": "GET", "path": "/admin/models"}},
           {"endpoint": {"method": "PATCH", "path": "/admin/models/{id}"}}]
    facts = [NS(method="GET", url="/admin/models")]
    row = ts.consumer_mismatch_row({}, "upd", None, facts, {}, "PATCH", "/admin/models/{id}",
                                   "GET", "/admin/models", set(), False, siblings=sib)
    assert row["reason"] == "unverifiable"            # the only call is the LIST contract's
    diff = {"a.ts": "+export const GRANTED = '/api/report/grantedcertificates';\n"}
    row = ts.consumer_mismatch_row({}, "g", None, [NS(method="GET", url="/api/report/totalcourses")], diff,
                                   "GET", "/api/report/grantedcertificates/{id}", "GET",
                                   "/api/report/totalcourses", set(), False, siblings=[])
    assert row["reason"] == "unverifiable"            # endpoint named via an unresolved constant
    row = ts.consumer_mismatch_row({}, "w", None, [NS(method="POST", url="/api/x")], {"a.ts": "+'/api/x'\n"},
                                   "GET", "/api/x", "POST", "/api/x", set(), False, siblings=[])
    assert row["reason"] == "wrong_endpoint"          # same path, wrong verb stays proven


# -- the one checker ------------------------------------------------------------------------------

def test_decide_is_the_single_verdict():
    assert checker.decide({}, [{"reason": "envelope_mismatch"}], False) == "violated"
    assert checker.decide({}, [{"reason": "unverifiable"}], False) == "unverified"
    assert checker.decide({"resolved": True}, [], False) == "holds"
    fg = [{"reason": "producer_unverifiable", "source": "finalize_gate"}]
    assert checker.decide({}, fg, True) == "unverified"
    for check in checker.P2_CHECKS:
        assert checker.reason_of_check(check) == check


def test_normalize_drops_stale_side_effects():
    rows = [{"contract_id": "c", "reason": "stale_contract"}, {"contract_id": "c", "reason": "no_producer_impl"},
            {"contract_id": "d", "reason": "no_producer_impl"}]
    assert [r["reason"] for r in checker.normalize(rows)] == ["stale_contract", "no_producer_impl"]


def test_apply_relock_is_explicit_and_versioned():
    c = {"id": "x", "version": 1, "status": "locked", "endpoint": {"method": "GET", "path": "/a"}}
    ev = checker.apply_relock(c, ("POST", "/b"), "producer_built_route_no_consumer_conflict")
    assert c["version"] == 2 and c["endpoint"] == {"method": "POST", "path": "/b"}
    assert ev["status"] == "applied" and c["relock_history"][0]["reason"].startswith("producer_built")
