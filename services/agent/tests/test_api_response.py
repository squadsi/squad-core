"""Tests for api/response.py — Response envelope helpers."""
import pytest

from api.response import ErrorCode, fail, ok, ok_list


class TestOk:
    def test_ok_with_data(self):
        r = ok({"id": "ws_123"})
        assert r["ok"] is True
        assert r["data"]["id"] == "ws_123"

    def test_ok_without_data(self):
        r = ok()
        assert r["ok"] is True
        assert "data" not in r

    def test_ok_with_extra(self):
        r = ok({"id": 1}, job_id="j_123")
        assert r["job_id"] == "j_123"


class TestOkList:
    def test_ok_list(self):
        r = ok_list([1, 2, 3])
        assert r["ok"] is True
        assert r["data"] == [1, 2, 3]
        assert r["count"] == 3

    def test_ok_list_custom_count(self):
        r = ok_list([1], count=100)
        assert r["count"] == 100

    def test_ok_list_empty(self):
        r = ok_list([])
        assert r["count"] == 0


class TestFail:
    def test_fail_returns_json_response(self):
        r = fail("Not found", ErrorCode.NOT_FOUND, 404)
        assert r.status_code == 404
        import json
        body = json.loads(r.body)
        assert body["ok"] is False
        assert body["error"] == "Not found"
        assert body["code"] == "NOT_FOUND"

    def test_fail_default_status(self):
        r = fail("Bad request")
        assert r.status_code == 400


class TestErrorCodes:
    def test_codes_are_strings(self):
        for attr in dir(ErrorCode):
            if not attr.startswith("_"):
                assert isinstance(getattr(ErrorCode, attr), str)
