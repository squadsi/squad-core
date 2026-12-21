"""test_epics_merge_watch — M3.0 PR-merge detection (v2/epics/merge_watch.py).

A spec opens one PR per project → merged only when ALL its PRs merge. Proves URL
parsing, the all-merged (fail-closed) rule, phase completion, and the REST check
against a fake transport (merged/open/error).
"""
from v2.epics.merge_watch import (
    all_merged,
    check_pr_merged,
    parse_pr_url,
    phase_complete,
    spec_merge_status,
)


class _Resp:
    def __init__(self, status=200, payload=None):
        self.status_code = status
        self._payload = payload or {}

    def json(self):
        return self._payload


class _FakeGH:
    def __init__(self, by_number):
        self.by_number = by_number  # number -> {"merged": bool} or status int

    def get(self, url, headers=None):
        num = int(url.rstrip("/").split("/")[-1])
        v = self.by_number.get(num)
        if isinstance(v, int):
            return _Resp(status=v)
        return _Resp(payload=v or {})

    def close(self):
        pass


def test_parse_pr_url():
    assert parse_pr_url("https://github.com/acme-org/squad-core/pull/390") == \
        ("acme-org/squad-core", 390)
    assert parse_pr_url("https://github.com/o/r/pull/7?diff=split") == ("o/r", 7)
    assert parse_pr_url("not a pr") is None


def test_all_merged_is_fail_closed():
    assert all_merged([True, True]) is True
    assert all_merged([True, False]) is False
    assert all_merged([True, None]) is False   # unknown ≠ merged
    assert all_merged([]) is False             # no PRs ≠ merged


def test_check_pr_merged_true_false_error():
    gh = _FakeGH({1: {"merged": True}, 2: {"merged": False}, 3: 404})
    assert check_pr_merged("o/r", 1, http=gh) is True
    assert check_pr_merged("o/r", 2, http=gh) is False
    assert check_pr_merged("o/r", 3, http=gh) is None   # http error → unknown


def test_spec_merge_status_all_merged():
    gh = _FakeGH({10: {"merged": True}, 11: {"merged": True}})
    st = spec_merge_status(
        ["https://github.com/o/r/pull/10", "https://github.com/o/r/pull/11"],
        token="T", http=gh)
    assert st == {"total": 2, "merged": 2, "all_merged": True, "pending": []}


def test_spec_merge_status_one_pending():
    gh = _FakeGH({10: {"merged": True}, 11: {"merged": False}})
    st = spec_merge_status(
        ["https://github.com/o/r/pull/10", "https://github.com/o/r/pull/11"],
        token="T", http=gh)
    assert st["all_merged"] is False
    assert st["merged"] == 1
    assert "https://github.com/o/r/pull/11" in st["pending"]


def test_spec_merge_status_no_prs():
    assert spec_merge_status([], token="T")["all_merged"] is False


def test_phase_complete():
    assert phase_complete(["merged", "merged"]) is True
    assert phase_complete(["merged", "pr_open"]) is False
    assert phase_complete([]) is False
