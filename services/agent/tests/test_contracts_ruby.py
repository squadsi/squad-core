"""Tests for the Ruby contract adapter (Phase 8)."""
from __future__ import annotations

from v2.contracts.ruby import (
    detect_framework,
    extract_consumer_facts,
    extract_producer_facts,
    verify_consumer,
    verify_producer,
)
from v2.contracts.schema import Contract, ContractParty, HttpEndpoint


def _c(method: str, path: str) -> Contract:
    return Contract(
        id="c", endpoint=HttpEndpoint(method=method, path=path),
        producer=ContractParty(project_id="p1", todo_idx=0),
        consumers=(ContractParty(project_id="p2", todo_idx=1),),
    )


def _diff(file_path: str, body: str) -> dict:
    return {file_path: (
        f"+++ b/{file_path}\n@@ -0,0 +1,1 @@\n"
        + "\n".join(f"+{ln}" for ln in body.splitlines())
    )}


def test_detect_rails():
    assert detect_framework(["config/routes.rb", "rails"]) == "rails"


def test_detect_sinatra():
    assert detect_framework(["sinatra"]) == "sinatra"


# ── Producer ─────────────────────────────────────────────────────────

def test_rails_get_route():
    df = _diff("config/routes.rb", 'get "/v1/users"')
    facts = extract_producer_facts(df)
    assert any(f.method == "GET" and f.url == "/v1/users" for f in facts), facts


def test_rails_post_with_param():
    df = _diff("config/routes.rb", 'post "/v1/users/:id/activate"')
    facts = extract_producer_facts(df)
    assert any(f.method == "POST" and f.url == "/v1/users/{id}/activate" for f in facts)


def test_rails_match_via():
    df = _diff(
        "config/routes.rb",
        'match "/v1/multi", via: [:get, :post]',
    )
    facts = extract_producer_facts(df)
    methods = {f.method for f in facts}
    assert {"GET", "POST"}.issubset(methods)


def test_sinatra_get():
    df = _diff(
        "app.rb",
        'get "/v1/health" do\n  "ok"\nend',
    )
    facts = extract_producer_facts(df)
    assert any(f.method == "GET" and f.url == "/v1/health" for f in facts)


# ── Consumer ─────────────────────────────────────────────────────────

def test_httparty_post():
    df = _diff("client.rb", 'HTTParty.post("/v1/templates", body: payload)')
    facts = extract_consumer_facts(df)
    assert any(f.method == "POST" and f.url == "/v1/templates" for f in facts)


def test_rest_client_get():
    df = _diff("c.rb", 'RestClient.get("/v1/users")')
    facts = extract_consumer_facts(df)
    assert any(f.method == "GET" for f in facts)


def test_faraday_post():
    df = _diff("c.rb", 'conn.post("/v1/templates", json_body)')
    facts = extract_consumer_facts(df)
    assert any(f.method == "POST" and f.url == "/v1/templates" for f in facts)


# ── Verdicts ─────────────────────────────────────────────────────────

def test_verify_producer_happy():
    df = _diff("routes.rb", 'post "/v1/templates"')
    assert verify_producer(_c("POST", "/v1/templates"), df)[0].passed


def test_verify_consumer_wrong_path():
    df = _diff("c.rb", 'HTTParty.post("/v1/wrong", body: b)')
    assert not verify_consumer(_c("POST", "/v1/templates"), df)[0].passed


def test_non_ruby_files_skipped():
    df = _diff("README.md", 'post "/v1/x"')
    assert extract_producer_facts(df) == []
