"""test_weak_method_contracts — spec-gen must not emit method:ANY/blank HTTP
contracts (they pin nothing the two sides can converge on). This flags them so
the bounded enrichment repair re-prompts for a concrete verb.
"""
from v2.contracts.richness import weak_method_http_contracts as W


def _c(cid, method=None, typ="http_api", consumers=True, endpoint=True):
    d = {"id": cid, "type": typ}
    if endpoint and method is not None:
        d["endpoint"] = {"method": method, "path": "/x"}
    elif endpoint:
        d["endpoint"] = {"path": "/x"}
    if consumers:
        d["consumers"] = [{"project_id": "fe"}]
    return d


def test_any_and_blank_flagged():
    assert W([_c("c1", "ANY")]) == ["c1"]
    assert W([_c("c2", "any")]) == ["c2"]          # case-insensitive
    assert W([_c("c3", endpoint=False)]) == ["c3"]  # no endpoint at all


def test_concrete_verbs_clean():
    for verb in ("GET", "POST", "PUT", "PATCH", "DELETE"):
        assert W([_c("c", verb)]) == []


def test_derived_and_nonhttp_skipped():
    assert W([_c("d", typ="shared_dto")]) == []
    assert W([_c("e", "ANY", typ="event")]) == []


def test_mixed_returns_only_weak():
    cs = [_c("bad", "ANY"), _c("good", "POST"), _c("noep", endpoint=False)]
    assert W(cs) == ["bad", "noep"]


def test_boundary_fallback_not_falsely_flagged():
    # fable FP fix: a partial `endpoint` (path only) + a complete `boundary`
    # (method+path) must NOT read as weak — endpoint_of falls through to boundary
    c = {"id": "c", "type": "http_api", "endpoint": {"path": "/x"},
         "boundary": {"method": "POST", "path": "/x"},
         "consumers": [{"project_id": "fe"}]}
    assert W([c]) == []
