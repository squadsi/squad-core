"""atlas.db.http_calls_for — the CONSUMER-side source of truth (P1 of the
self-healing-contracts plan).

A self-healing contract anchors its endpoint on the call the consumer
(frontend) ALREADY makes — read from `attrs.http_calls` on kind='file'
atlas nodes — NOT the producer's route (which may be the bug). These
tests pin the pure parser; the DB query is exercised by integration.
"""
from __future__ import annotations

from atlas.db import _http_calls_from_attrs


def test_parses_method_url_from_dict_attrs():
    out = _http_calls_from_attrs(
        {"http_calls": [{"method": "post", "url": "/v1/filterCourses"}]}
    )
    assert out == [{"method": "POST", "url": "/v1/filterCourses"}]  # method upper-cased


def test_parses_from_json_string_attrs():
    # psycopg can hand back a JSON string instead of a dict.
    out = _http_calls_from_attrs('{"http_calls":[{"method":"GET","url":"/a"}]}')
    assert out == [{"method": "GET", "url": "/a"}]


def test_skips_garbage_entries_keeps_good_ones():
    out = _http_calls_from_attrs(
        {"http_calls": [
            {"method": "POST", "url": "/v1/filterCourses"},
            {"url": "/x"},          # no method → method=""
            {"method": "GET"},      # no url → dropped
            "nope",                  # not a dict → dropped
        ]}
    )
    assert out == [
        {"method": "POST", "url": "/v1/filterCourses"},
        {"method": "", "url": "/x"},
    ]


def test_total_and_never_raises():
    assert _http_calls_from_attrs({"foo": 1}) == []          # no http_calls key
    assert _http_calls_from_attrs("{not json") == []          # malformed string
    assert _http_calls_from_attrs(None) == []                 # None
    assert _http_calls_from_attrs({"http_calls": "x"}) == []  # not a list
    assert _http_calls_from_attrs(42) == []                   # not dict/str
