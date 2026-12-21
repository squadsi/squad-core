"""2026-10-16 — graphify grounding query engine (Slice 1).

Pilot proved graphify localizes the free-text failures discovery misses. This tests
the pure query layer over a graphify graph.json. Module is stdlib-only, so it loads
standalone via importlib — real behavioral coverage on py3.9.
"""
from __future__ import annotations

import importlib.util
import json
import os

_MOD = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                    "v2", "graphify_grounding.py")


def _load():
    spec = importlib.util.spec_from_file_location("graphify_grounding_standalone", _MOD)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


G = _load()

# A tiny graph in graphify's REAL shape: norm_label is the label lowercased +
# concatenated (NO word split) — exactly what graphify emits (fable verified against
# the real artifact). Matching must split camelCase itself.
_GRAPH = {
    "nodes": [
        {"id": "n1", "label": "CaseStudiesComponent", "norm_label": "casestudiescomponent",
         "_callable": False, "file_type": "code",
         "source_file": "src/app/views/casestudies/casestudies.component.ts", "source_location": "L43"},
        {"id": "n2", "label": "ResourceComponent", "norm_label": "resourcecomponent",
         "_callable": False, "file_type": "code",
         "source_file": "src/app/views/course/components/resource/resource.component.ts", "source_location": "L10"},
        {"id": "n3", "label": "ActivityType", "norm_label": "activitytype",
         "file_type": "code", "source_file": "src/app/core/_models/activities.ts", "source_location": "L3"},
        {"id": "n4", "label": "login", "norm_label": "login",
         "file_type": "code", "source_file": "src/app/auth/login.component.ts", "source_location": "L5"},
        {"id": "n5", "label": "CreditCard", "norm_label": "creditcard",
         "file_type": "code", "source_file": "src/app/billing/card.ts", "source_location": "L2"},
        # a file-less CONCEPT node (external symbol) — must NOT count as a localization
        {"id": "c1", "label": "case", "norm_label": "case", "file_type": "concept",
         "source_file": "", "source_location": ""},
    ],
    "links": [
        {"source": "n2", "target": "n3", "relation": "uses"},
        {"source": "n2", "target": "n1", "relation": "calls"},
        {"source": "n1", "target": "n3", "relation": "references"},
    ],
}


def test_localizes_case_study_to_the_right_file_line():
    hits = G.query_graph(_GRAPH, ["case", "studies"])
    assert hits, "should localize 'case studies'"
    top = hits[0]
    assert top["file"] == "src/app/views/casestudies/casestudies.component.ts"
    assert top["line"] == 43 and top["score"] >= 2
    assert G.is_grounded(hits) is True


def test_camelcase_and_substring_matching_real_graphify_shape():
    """fable R1: graphify norm_label is lowercased-concatenated, so matching MUST
    split camelCase (CaseStudiesComponent←'case'/'studies') and substring-match the
    norm (getCouponByCode←'coupon')."""
    g = {"nodes": [
        {"id": "a", "label": "getCouponByCode", "norm_label": "getcouponbycode",
         "_callable": True, "file_type": "code", "source_file": "services/coupon.ts", "source_location": "L12"},
    ], "links": []}
    hits = G.query_graph(g, ["coupon"])
    assert hits and hits[0]["file"] == "services/coupon.ts"   # substring of the concat norm
    # camelCase split on the fixture's CaseStudiesComponent
    assert G.query_graph(_GRAPH, ["case"])[0]["file"].endswith("casestudies.component.ts")


def test_fileless_concept_node_never_counts_as_localization():
    """fable R2: the file-less concept node 'case' matches the term but has no file —
    it must be dropped, not inflate the shadow hit-rate."""
    hits = G.query_graph(_GRAPH, ["case", "studies"])
    assert all(str(h["file"]).strip() for h in hits)  # no file-less hit survives


def test_localizes_activity_type_enum():
    hits = G.query_graph(_GRAPH, ["activity", "type"])
    assert hits[0]["file"] == "src/app/core/_models/activities.ts"
    assert hits[0]["line"] == 3


def test_symbol_match_beats_path_only_and_nonmatch_is_zero():
    # symbol hit scores 2/term, path-only 1/term, no hit 0
    assert G.score_node(_GRAPH["nodes"][2], {"activity", "type"})[0] == 4   # both in symbol
    # a node whose term only appears in the folder path, not the symbol
    path_node = {"label": "Foo", "norm_label": "foo", "source_file": "src/casestudies/foo.ts", "file_type": "code"}
    assert G.score_node(path_node, {"casestudies"})[0] == 1
    assert G.score_node(_GRAPH["nodes"][3], {"coupon"})[0] == 0


def test_is_grounded_needs_a_symbol_hit_not_just_a_folder():
    # a hit that matched only via the directory path (score 1) is NOT 'grounded'
    # path-only hit (score 1, no symbol) → not grounded
    assert G.is_grounded([{"file": "src/casestudies/x.ts", "score": 1, "sym": False}]) is False
    # two path-only hits summing to 2 but NO symbol hit → still not grounded (fable R-minor)
    assert G.is_grounded([{"file": "x.ts", "score": 2, "sym": False}]) is False
    # a real symbol hit with a file → grounded
    assert G.is_grounded([{"score": 2, "sym": True, "file": "x.ts"}]) is True
    assert G.is_grounded([{"score": 2, "sym": True, "file": ""}]) is False  # symbol hit, no file


def test_dedupe_by_file_and_limit():
    g = {"nodes": [
        {"id": "a", "label": "couponA", "norm_label": "coupon a", "file_type": "code",
         "source_file": "coupons.ts", "source_location": "L1"},
        {"id": "b", "label": "couponB", "norm_label": "coupon b", "file_type": "code",
         "source_file": "coupons.ts", "source_location": "L9"},
        {"id": "c", "label": "couponC", "norm_label": "coupon c", "file_type": "code",
         "source_file": "other.ts", "source_location": "L2"},
    ], "links": []}
    hits = G.query_graph(g, ["coupon"], dedupe_by_file=True)
    files = [h["file"] for h in hits]
    assert files.count("coupons.ts") == 1  # deduped to best-per-file
    assert G.query_graph(g, ["coupon"], limit=1).__len__() == 1


def test_never_raises_on_garbage():
    assert G.query_graph({}, ["x"]) == []
    assert G.query_graph({"nodes": "nope"}, ["x"]) == []
    assert G.query_graph(_GRAPH, []) == []
    assert G.localize("/no/such/graph.json", ["x"]) == []
    assert G.localize(_GRAPH, ["case"], limit=3)  # dict source works


def test_shadow_record_shape(tmp_path):
    hits = G.query_graph(_GRAPH, ["case", "study"])
    seen = {}
    p = G.shadow_record(request_terms=["case study"], graphify_hits=hits,
                        atlas_grounded=False, log=lambda x: seen.update(x))
    assert p["graphify_grounded"] is True and p["atlas_grounded"] is False
    assert p["graphify_top"][0]["file"].endswith("casestudies.component.ts")
    assert seen == p  # the log callback received the payload


def test_loads_from_a_real_json_file(tmp_path):
    p = tmp_path / "graph.json"
    p.write_text(json.dumps(_GRAPH), encoding="utf-8")
    hits = G.localize(str(p), ["activity", "type"])
    assert hits[0]["file"].endswith("activities.ts")
