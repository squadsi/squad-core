"""topology lens (S3.2) — the deterministic, class-conditional cross-origin
verdict + compare_origins. PURE. The SCORM substrate (frontend=study, api=v1)
must read as cross-origin FOR the api-discovery class; a same-origin app must
not; CORS must stay None (a split is normal until the S3.3 probe)."""
from v2.agents.diagnosis.cause_class import CORS, CROSS_ORIGIN_API
from v2.agents.diagnosis.topology_lens import (
    build_topology_hint,
    compare_origins,
    topology_verdict,
)

_SCORM_TOPO = {"version": 1, "origins": [
    {"url": "https://study.example-academy.app", "role": "frontend"},
    {"url": "https://v1.example-academy.app", "role": "api"},
]}
_SAME_ORIGIN_TOPO = {"version": 1, "origins": [
    {"url": "https://app.example.com", "role": "frontend"},
    {"url": "https://app.example.com", "role": "api"},
]}


def test_scorm_reads_as_cross_origin_for_api_discovery():
    v = topology_verdict(_SCORM_TOPO, CROSS_ORIGIN_API)
    assert v["is_cross_origin"] is True
    assert "https://study.example-academy.app" in v["frontend"]
    assert "https://v1.example-academy.app" in v["api"]


def test_same_origin_app_is_not_flagged():
    v = topology_verdict(_SAME_ORIGIN_TOPO, CROSS_ORIGIN_API)
    assert v["is_cross_origin"] is False


def test_cors_class_stays_none_split_is_normal():
    # cross-origin is the NORMAL architecture — CORS needs the probe, not a split
    assert topology_verdict(_SCORM_TOPO, CORS)["is_cross_origin"] is None


def test_insufficient_topology_is_none():
    only_fe = {"origins": [{"url": "https://study.x", "role": "frontend"}]}
    assert topology_verdict(only_fe, CROSS_ORIGIN_API)["is_cross_origin"] is None
    assert topology_verdict({}, CROSS_ORIGIN_API)["is_cross_origin"] is None


def test_compare_origins():
    c = compare_origins("https://study.example-academy.app/x",
                        "https://v1.example-academy.app/api/scorm/proxy/1",
                        _SCORM_TOPO)
    assert c["comparable"] and c["same_origin"] is False
    assert c["role_a"] == "frontend" and c["role_b"] == "api"
    same = compare_origins("https://a.com/1", "https://a.com/2")
    assert same["same_origin"] is True
    assert compare_origins("garbage", "https://a.com")["comparable"] is False


def test_hint_steers_to_frontend_not_backend():
    # S3.2b: a confirmed SCORM cross-origin verdict → a hint that says fix the
    # FRONTEND same-origin, explicitly NOT the backend (the 10-spec mistake)
    v = topology_verdict(_SCORM_TOPO, CROSS_ORIGIN_API)
    h = build_topology_hint(v)
    assert "FRONTEND" in h and "same-origin" in h.lower()
    assert "NOT" in h and "backend" in h.lower()
    assert "study.example-academy.app" in h and "v1.example-academy.app" in h


def test_hint_empty_unless_confirmed_cross_origin():
    assert build_topology_hint(topology_verdict(_SAME_ORIGIN_TOPO, CROSS_ORIGIN_API)) == ""
    assert build_topology_hint(topology_verdict(_SCORM_TOPO, CORS)) == ""   # None verdict
    assert build_topology_hint(None) == "" and build_topology_hint({}) == ""
