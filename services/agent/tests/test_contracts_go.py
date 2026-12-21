"""Tests for the Go contract adapter (Phase 8)."""
from __future__ import annotations

from v2.contracts.go import (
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


def test_detect_gin():
    assert detect_framework(['import "github.com/gin-gonic/gin"']) == "gin"


def test_detect_echo():
    assert detect_framework(["labstack/echo"]) == "echo"


def test_detect_chi():
    assert detect_framework(["go-chi/chi"]) == "chi"


def test_detect_fiber():
    assert detect_framework(["gofiber/fiber"]) == "fiber"


def test_detect_gorilla_mux():
    assert detect_framework(["gorilla/mux"]) == "gorilla_mux"


def test_detect_net_http():
    assert detect_framework(["import net/http"]) == "net_http"


# ── Producer ─────────────────────────────────────────────────────────

def test_extract_gin_post_with_param():
    df = _diff("main.go", 'r.POST("/v1/users/:id", updateUser)')
    facts = extract_producer_facts(df)
    assert any(f.method == "POST" and f.url == "/v1/users/{id}" for f in facts), facts


def test_extract_echo_get():
    df = _diff("server.go", 'e.GET("/v1/health", healthHandler)')
    facts = extract_producer_facts(df)
    assert any(f.method == "GET" and f.url == "/v1/health" for f in facts)


def test_extract_chi_explicit_method():
    df = _diff(
        "router.go",
        'r.Method("PATCH", "/v1/users/{id}", patchUser)',
    )
    facts = extract_producer_facts(df)
    assert any(f.method == "PATCH" and f.url == "/v1/users/{id}" for f in facts)


def test_extract_fiber_post():
    df = _diff("main.go", 'app.Post("/v1/templates", createTpl)')
    facts = extract_producer_facts(df)
    assert any(f.method == "POST" and f.url == "/v1/templates" for f in facts)


def test_extract_gorilla_methods():
    df = _diff(
        "routes.go",
        'r.HandleFunc("/v1/users", usersHandler).Methods("GET", "POST")',
    )
    facts = extract_producer_facts(df)
    methods = {f.method for f in facts}
    assert {"GET", "POST"}.issubset(methods)


def test_chi_regex_param_normalized():
    df = _diff("r.go", 'r.Get("/v1/users/{id:[0-9]+}", h)')
    facts = extract_producer_facts(df)
    assert any(f.url == "/v1/users/{id}" for f in facts), [f.url for f in facts]


# ── Consumer ─────────────────────────────────────────────────────────

def test_extract_net_http_post():
    df = _diff("client.go", 'resp, err := http.Post("/v1/templates", "application/json", body)')
    facts = extract_consumer_facts(df)
    assert facts and facts[0].method == "POST"


def test_extract_new_request():
    df = _diff(
        "client.go",
        'req, _ := http.NewRequest("PATCH", "/v1/users/{id}", body)',
    )
    facts = extract_consumer_facts(df)
    assert facts and facts[0].method == "PATCH"


def test_extract_resty():
    df = _diff(
        "client.go",
        'resp, _ := client.R().SetBody(b).Post("/v1/templates")',
    )
    facts = extract_consumer_facts(df)
    assert facts and facts[0].method == "POST"


# ── Verdicts ─────────────────────────────────────────────────────────

def test_verify_producer_happy():
    df = _diff("main.go", 'r.POST("/v1/templates", createTpl)')
    assert verify_producer(_c("POST", "/v1/templates"), df)[0].passed


def test_verify_consumer_mismatch():
    df = _diff("client.go", 'http.Post("/v1/wrong", "application/json", body)')
    assert not verify_consumer(_c("POST", "/v1/templates"), df)[0].passed


def test_non_go_files_skipped():
    df = _diff("README.md", 'r.POST("/v1/x", h)')
    assert extract_producer_facts(df) == []
