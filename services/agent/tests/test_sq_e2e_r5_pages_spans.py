"""sq-e2e r5 (acmeapp#135 reruns f9/f10): touched pages that need a record id still count as touched;
API calls / PR refs in the draft-hold sentences are inline code."""
from v2.journey import run
from v2.journey import spec as js
from v2.journey import visual as vis
from v2.orchestration import pr_ready_gate as prg


def _aff(monkeypatch):
    monkeypatch.setattr(vis, "affected_routes", lambda root, changed: {
        "routes": [], "skipped": [{"path": "/f/:slug", "why": "needs a record id the local copy did not visit"},
                                  {"path": "/f/:slug/:order", "why": "needs a record id the local copy did not visit"},
                                  {"path": "/x", "why": "other"}]})


def test_changed_pages_keep_record_id_pages(monkeypatch):
    _aff(monkeypatch)
    v = {"front_root": "/r", "changed": ["a.ts"]}
    assert run.changed_pages_of(v, {}) == ["/f/:slug", "/f/:slug/:order"]
    assert run.changed_pages_of(v, {}, patterns=False) == []


def test_setup_as_api_then_drops_untouched_admin_ui(monkeypatch):
    _aff(monkeypatch)
    pages = run.changed_pages_of({"front_root": "/r", "changed": ["a.ts"]}, {})
    sp = {"journeys": [{"id": "o", "actor": "owner", "steps": [
        {"id": "open", "kind": "ui", "page": "/admin/funnels/new", "fields": {"productId": ["product"]}},
        {"id": "c", "kind": "api", "method": "PUT", "path": "/v1/funnels", "ui": {"page": "/admin/funnels/new",
                                                                                 "fields": {"productId": ["p"]}}}]},
        {"id": "v", "actor": "visitor", "after": "o", "steps": [
            {"id": "see", "kind": "ui", "page": "/f/{slug}/{order}", "fields": {"back": ["رجوع للأكاديمية"]}}]}]}
    o, v = js.setup_as_api(sp, pages)["journeys"]
    assert [s["id"] for s in o["steps"]] == ["c"] and "ui" not in o["steps"][0]
    assert [s["id"] for s in v["steps"]] == ["see"]


def test_code_spans_wrap_calls_and_refs():
    s = ("Pull request acmeapp#135 stays a draft because a user journey failed (2 of 2 — first: x: "
         "GET /v1/funnels/{funnelId:int}/structure → HTTP 404); branch `review`.")
    out = prg.code_spans(s)
    assert "`acmeapp#135`" in out
    assert "`GET /v1/funnels/{funnelId:int}/structure`" in out
    assert "`review`" in out and "``" not in out
    assert prg.code_spans(out) == out          # idempotent


def test_code_spans_trailing_punctuation_stays_outside():
    assert prg.code_spans("see POST /v1/x.") == "see `POST /v1/x`."


def test_sentences_flag_off_unchanged(monkeypatch):
    monkeypatch.setattr(prg, "code_spans_on", lambda: False)
    rs = [{"kind": "journey_failed", "detail": "GET /v1/a → HTTP 404"}]
    s = prg.sentences("https://github.com/o/app/pull/7", rs)
    assert s[0].startswith("Pull request app#7 stays a draft") and "`" not in s[0]


def test_sentences_flag_on_wraps(monkeypatch):
    monkeypatch.setattr(prg, "code_spans_on", lambda: True)
    rs = [{"kind": "journey_failed", "detail": "GET /v1/a → HTTP 404"}]
    s = prg.sentences("https://github.com/o/app/pull/7", rs)
    assert s[0].startswith("Pull request `app#7` stays a draft") and "`GET /v1/a`" in s[0]
