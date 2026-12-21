"""Cross-spec Contract Registry store (Contract-Engine Tier 2).

The registry projects locked HTTP contracts into a queryable table so a later
spec can ask "does a producer exist for endpoint X?". These tests pin the PURE
projection core (`_build_registry_rows`, endpoint canonicalisation) — which runs
in any environment — plus the best-effort I/O contract: with no DATABASE_URL the
real cursor raises, so the public functions must degrade to empty/0, never raise.
"""
from __future__ import annotations

import pytest

pytestmark = pytest.mark.unit

from v2.contracts import contract_registry as CR  # noqa: E402


def _http(cid="bundle_select", method="post", path="/api/bundle/{orderId}/select",
          resp=None, producer="api", consumers=(("web", 1),)):
    c = {"id": cid, "type": "http_api",
         "endpoint": {"method": method, "path": path},
         "producer": {"project_id": producer, "todo_idx": 0},
         "consumers": [{"project_id": p, "todo_idx": i} for p, i in consumers]}
    if resp is not None:
        c["response_body"] = resp
    return c


# ── pure projection helpers ────────────────────────────────────────────────

def test_endpoint_key_is_canonical():
    # reads the RAW dict; method upper-cased, path folded to cmp-key (params → {p})
    assert CR._endpoint_key(_http()) == ("POST", "/api/bundle/{p}/select")


def test_endpoint_key_empty_for_no_endpoint():
    # a shared_dto carries no real endpoint — must NOT be read as GET / (the
    # Contract.from_dict default). endpoint_of on the raw dict returns None.
    assert CR._endpoint_key({"id": "d", "type": "shared_dto"}) == ("", "")


def test_schema_hash_is_stable_and_shape_sensitive():
    rf = ["a", "b"]
    h1 = CR._schema_hash("POST", "/api/x", rf)
    h2 = CR._schema_hash("POST", "/api/x", rf)
    assert h1 == h2 and h1.startswith("sha256:")
    # a different response field set → different hash
    assert CR._schema_hash("POST", "/api/x", rf + ["c"]) != h1
    # a different endpoint → different hash
    assert CR._schema_hash("GET", "/api/x", rf) != h1


# ── register: filtering + params ───────────────────────────────────────────

# ── register projection: the PURE core (no DB, runs anywhere) ──────────────

def test_build_rows_projects_a_canonical_row():
    rows = CR._build_registry_rows(
        spec_id="spec_77d21d", tenant_id="tnt", workspace_id="ws",
        contracts=[_http(resp={"type": "object",
                               "properties": {"orderId": {"type": "number"},
                                              "skippedCourses": {"type": "array"}}})])
    assert len(rows) == 1
    (tenant, ws, cid, spec, ctype, method, path, producer,
     consumers, resp, shash) = rows[0]
    assert (tenant, ws, cid, spec) == ("tnt", "ws", "bundle_select", "spec_77d21d")
    assert (method, path) == ("POST", "/api/bundle/{p}/select")   # canonical endpoint
    assert producer == "api"
    assert {"orderId", "skippedCourses"} <= set(resp)             # pinned treaty captured
    assert [c["project_id"] for c in consumers] == ["web"]
    assert shash.startswith("sha256:")


def test_build_rows_filters_and_early_outs():
    assert CR._build_registry_rows(spec_id="", tenant_id="t", workspace_id="",
                                   contracts=[_http()]) == []      # no spec id
    assert CR._build_registry_rows(spec_id="s", tenant_id="t", workspace_id="",
                                   contracts=[]) == []             # no contracts
    # non-HTTP (shared_dto) + id-less HTTP are dropped
    mixed = [{"id": "d", "type": "shared_dto",
              "producer": {"project_id": "x", "todo_idx": 0}},
             _http(cid="")]
    assert CR._build_registry_rows(spec_id="s", tenant_id="t", workspace_id="",
                                   contracts=mixed) == []
    assert CR._build_registry_rows(spec_id="s", tenant_id="t", workspace_id="",
                                   contracts=None) == []


def test_lookup_normalization_is_canonical():
    # the ghost-check folds differently-named params to the same cmp-key, so a
    # producer at /x/{orderId} is found by a consumer calling /x/{formId}.
    from v2.contracts.resolve import _cmp_key
    assert _cmp_key("/api/bundle/{orderId}/select") == _cmp_key("/api/bundle/{formId}/select")


# ── best-effort I/O contract: degrade to empty/0, never raise (I1) ─────────
# With no DATABASE_URL (unit env) the real get_cursor raises → these exercise
# the graceful path deterministically, no cursor mocking needed.

def test_register_never_raises_without_db():
    assert CR.register_spec_contracts(
        spec_id="s", tenant_id="t", contracts=[_http()]) == 0


def test_find_producers_empty_inputs_and_missing_db():
    assert CR.find_producers_for_endpoint("t", "", "/x") == []     # empty method
    assert CR.find_producers_for_endpoint("t", "GET", "") == []    # empty path
    assert CR.find_producers_for_endpoint("t", "GET", "/x") == []  # no DB → []


def test_find_consumers_empty_input_and_missing_db():
    assert CR.find_consumers_of_contract("tnt", "") == []          # empty id
    assert CR.find_consumers_of_contract("tnt", "bundle_select") == []  # no DB → []
