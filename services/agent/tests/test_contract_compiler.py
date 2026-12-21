"""Contract compiler (Contract-Engine Tier 3): a locked contract's response
schema → producer C# DTO + consumer TS interface with IDENTICAL field names.
Prevent-by-construction for the spec_77d21d drift class.
"""
from __future__ import annotations

import pytest

pytestmark = pytest.mark.unit

from v2.contracts import compiler as C  # noqa: E402
from v2.contracts.schema import Contract  # noqa: E402


def _contract(resp=None, names=None, cid="bundle_select"):
    d = {"id": cid, "type": "http_api",
         "endpoint": {"method": "POST", "path": "/api/bundle/select"},
         "producer": {"project_id": "api", "todo_idx": 0},
         "consumers": [{"project_id": "web", "todo_idx": 1}]}
    if resp is not None:
        d["response_body"] = resp
    if names is not None:
        d["names"] = names
    return Contract.from_dict(d)


_RESP = {"type": "object", "required": ["orderId"], "properties": {
    "orderId": {"type": "integer"},
    "skippedCourses": {"type": "array", "items": {"type": "integer"}},
    "extendedCourses": {"type": "array", "items": {"type": "integer"}},
    "alreadyOwned": {"type": "boolean"}}}


def test_typescript_interface_uses_exact_wire_names():
    ts = C.compile_typescript_interface(_contract(resp=_RESP))
    assert "export interface BundleSelectResponse {" in ts
    assert "orderId: number;" in ts                 # required → no `?`
    assert "skippedCourses?: number[];" in ts       # optional array of number
    assert "alreadyOwned?: boolean;" in ts
    # the drift name must NEVER appear — that's the whole point
    assert "skippedCourseIds" not in ts


def test_csharp_dto_pins_wire_name_with_jsonpropertyname():
    cs = C.compile_csharp_dto(_contract(resp=_RESP))
    assert "public sealed class BundleSelectResponseDto" in cs
    assert '[JsonPropertyName("skippedCourses")]' in cs
    assert "public List<int> SkippedCourses { get; init; }" in cs
    assert "public int OrderId { get; init; }" in cs
    assert "public bool AlreadyOwned { get; init; }" in cs


def test_names_from_contract_when_present():
    c = _contract(resp=_RESP, names={"backend_response_dto": "BundleResult",
                                     "frontend_response_type": "BundleResp"})
    assert "class BundleResult" in C.compile_csharp_dto(c)
    assert "interface BundleResp {" in C.compile_typescript_interface(c)


def test_list_response_unwraps_to_item_fields():
    # a top-level array response carries the fields on its items
    arr = {"type": "array", "items": _RESP}
    ts = C.compile_typescript_interface(_contract(resp=arr))
    assert "orderId: number;" in ts and "skippedCourses?: number[];" in ts


def test_directive_pins_both_sides_and_field_list():
    d = C.contract_type_directive(_contract(resp=_RESP))
    assert "orderId, skippedCourses, extendedCourses, alreadyOwned" in d
    assert "```csharp" in d and "```typescript" in d
    assert "EXACT field names" in d


def test_regression_spec_77d21d_both_sides_agree():
    # the contract pins skippedCourses/extendedCourses → BOTH compiled types use
    # those exact names, so neither side can drift to *Ids.
    compiled = C.compile_contract_types(_contract(resp=_RESP))
    assert "skippedCourses" in compiled["typescript"]
    assert "skippedCourses" in compiled["csharp"]
    assert "skippedCourseIds" not in compiled["typescript"]
    assert "skippedCourseIds" not in compiled["csharp"]
    assert compiled["fields"] == ["orderId", "skippedCourses",
                                  "extendedCourses", "alreadyOwned"]


def test_no_typed_response_compiles_to_nothing():
    # untyped / absent response → no compiled RESPONSE TYPE …
    assert C.compile_contract_types(_contract()) == {}
    # … but P3.8: the ROUTE alone still yields a directive (prevent-by-
    # construction for the endpoint), so the full directive is the route only.
    _d = C.contract_type_directive(_contract())
    assert "POST /api/bundle/select" in _d
    assert "RESPONSE TYPE" not in _d
    assert C.compile_contract_types(_contract(resp={"type": "any"})) == {}
    # generic-wrapper-only body → no real fields → nothing
    assert C.compile_typescript_interface(
        _contract(resp={"type": "object", "properties": {"data": {"type": "any"}}})) is None


def test_never_raises_on_junk():
    assert C.compile_typescript_interface(_contract(resp={"type": "object"})) is None
    assert C.compile_contract_types(_contract(resp={"junk": True})) == {}


def test_compiler_is_wired_into_planner_contract_injection():
    # Tier 3 wiring: the planner's Phase-7 contract injection appends the
    # compiled response types so the executor fills in behind identical field
    # names. Source-pin — read the file directly (importing the pipeline pulls
    # heavy deps), the injector lives deep in a frozen builder.
    import pathlib

    src = (pathlib.Path(__file__).resolve().parent.parent
           / "v2" / "orchestration" / "spec_pipeline.py").read_text()
    assert "contract_type_directive" in src            # compiler consulted
    assert "COMPILED CONTRACT" in src                  # injected block header
    # appended AFTER the prose contract block, best-effort
    assert src.index("_planner_extra_parts.append(_ct_block)") < src.index(
        "COMPILED CONTRACT")
