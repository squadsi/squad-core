"""Tests for the PHP contract adapter (Phase 8)."""
from __future__ import annotations

from v2.contracts.php import (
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


def test_detect_laravel():
    assert detect_framework(["artisan", "laravel/framework"]) == "laravel"


def test_detect_symfony():
    assert detect_framework(["symfony/framework-bundle"]) == "symfony"


def test_detect_slim():
    assert detect_framework(["slim/slim"]) == "slim"


# ── Producer ─────────────────────────────────────────────────────────

def test_laravel_get_route():
    df = _diff("routes/web.php", "Route::get('/v1/users', [UserController::class, 'index']);")
    facts = extract_producer_facts(df)
    assert any(f.method == "GET" and f.url == "/v1/users" for f in facts), facts


def test_laravel_post_with_param():
    df = _diff(
        "routes/api.php",
        "Route::post('/v1/users/{id}/activate', [UserController::class, 'activate']);",
    )
    facts = extract_producer_facts(df)
    assert any(f.method == "POST" and f.url == "/v1/users/{id}/activate" for f in facts)


def test_laravel_match_multi_verb():
    df = _diff(
        "routes/api.php",
        "Route::match(['GET', 'POST'], '/v1/multi', $handler);",
    )
    facts = extract_producer_facts(df)
    methods = {f.method for f in facts}
    assert {"GET", "POST"}.issubset(methods)


def test_laravel_optional_param():
    df = _diff(
        "routes/web.php",
        "Route::get('/v1/users/{id?}', $handler);",
    )
    facts = extract_producer_facts(df)
    assert any(f.url == "/v1/users/{id}" for f in facts), facts


def test_symfony_attribute_route():
    df = _diff(
        "src/Controller/UserController.php",
        "#[Route('/v1/users', methods: ['GET'])]",
    )
    facts = extract_producer_facts(df)
    assert any(f.method == "GET" and f.url == "/v1/users" for f in facts), facts


def test_symfony_attribute_default_get():
    df = _diff(
        "src/Controller/HealthController.php",
        "#[Route('/v1/health')]",
    )
    facts = extract_producer_facts(df)
    assert any(f.method == "GET" and f.url == "/v1/health" for f in facts)


def test_slim_get():
    df = _diff(
        "public/index.php",
        "$app->get('/v1/health', $handler);",
    )
    facts = extract_producer_facts(df)
    assert any(f.method == "GET" and f.url == "/v1/health" for f in facts)


def test_slim_map_multi_verb():
    df = _diff(
        "public/index.php",
        "$app->map(['GET', 'POST'], '/v1/multi', $handler);",
    )
    facts = extract_producer_facts(df)
    methods = {f.method for f in facts}
    assert {"GET", "POST"}.issubset(methods)


# ── Consumer ─────────────────────────────────────────────────────────

def test_guzzle_get():
    df = _diff("src/Client.php", "$client->get('/v1/users');")
    facts = extract_consumer_facts(df)
    assert any(f.method == "GET" and f.url == "/v1/users" for f in facts)


def test_guzzle_post():
    df = _diff("src/Client.php", "$client->post('/v1/templates', ['json' => $payload]);")
    facts = extract_consumer_facts(df)
    assert any(f.method == "POST" and f.url == "/v1/templates" for f in facts)


def test_guzzle_request_form():
    df = _diff("src/Client.php", "$client->request('POST', '/v1/templates', $opts);")
    facts = extract_consumer_facts(df)
    assert any(f.method == "POST" and f.url == "/v1/templates" for f in facts)


# ── Verdicts ─────────────────────────────────────────────────────────

def test_verify_producer_happy():
    df = _diff("routes/api.php", "Route::post('/v1/templates', $h);")
    assert verify_producer(_c("POST", "/v1/templates"), df)[0].passed


def test_verify_producer_method_mismatch():
    df = _diff("routes/api.php", "Route::get('/v1/templates', $h);")
    assert not verify_producer(_c("POST", "/v1/templates"), df)[0].passed


def test_verify_consumer_wrong_path():
    df = _diff("src/Client.php", "$client->post('/v1/wrong', []);")
    assert not verify_consumer(_c("POST", "/v1/templates"), df)[0].passed


def test_verify_consumer_happy():
    df = _diff("src/Client.php", "$client->post('/v1/templates', []);")
    assert verify_consumer(_c("POST", "/v1/templates"), df)[0].passed


def test_non_php_files_skipped():
    df = _diff("README.md", "Route::post('/v1/x', $h);")
    assert extract_producer_facts(df) == []
    assert extract_consumer_facts(df) == []
