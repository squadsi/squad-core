"""Tests for the Java / Kotlin contract adapter (Phase 8)."""
from __future__ import annotations

from v2.contracts.java import (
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


def test_detect_spring():
    assert detect_framework(["spring-boot-starter-web", "@SpringBootApplication"]) == "spring"


def test_detect_quarkus():
    assert detect_framework(["quarkus"]) == "quarkus"


def test_detect_ktor():
    assert detect_framework(["Application.kt", "ktor-server-netty"]) == "ktor"


# ── Spring ───────────────────────────────────────────────────────────

def test_spring_get_mapping():
    df = _diff(
        "UsersController.java",
        '@GetMapping("/v1/users")\npublic List<User> list() { return list; }',
    )
    facts = extract_producer_facts(df)
    assert any(f.method == "GET" and f.url == "/v1/users" for f in facts), facts


def test_spring_class_prefix_plus_method():
    df = _diff(
        "UsersController.java",
        '@RequestMapping("/v1/users")\npublic class UsersController {\n'
        '    @PostMapping("")\n    public User create() { return null; }\n}',
    )
    facts = extract_producer_facts(df)
    assert any(f.method == "POST" and f.url == "/v1/users" for f in facts), [
        (f.method, f.url) for f in facts
    ]


def test_spring_request_mapping_with_method():
    df = _diff(
        "X.java",
        '@RequestMapping(value="/v1/x", method=RequestMethod.DELETE)\n'
        'public void delete() {}',
    )
    facts = extract_producer_facts(df)
    assert any(f.method == "DELETE" and f.url == "/v1/x" for f in facts), facts


def test_spring_path_param_canonical():
    df = _diff(
        "X.java",
        '@GetMapping("/v1/users/{id}")\npublic User get(@PathVariable Long id) { return null; }',
    )
    facts = extract_producer_facts(df)
    assert any(f.url == "/v1/users/{id}" for f in facts)


# ── Ktor ─────────────────────────────────────────────────────────────

def test_ktor_get():
    df = _diff(
        "routes.kt",
        'routing {\n    get("/v1/templates") {\n        call.respond(list)\n    }\n}',
    )
    facts = extract_producer_facts(df)
    assert any(f.method == "GET" and f.url == "/v1/templates" for f in facts), facts


def test_ktor_post():
    df = _diff(
        "routes.kt",
        'routing {\n    post("/v1/templates") {\n        call.respond(create())\n    }\n}',
    )
    facts = extract_producer_facts(df)
    assert any(f.method == "POST" and f.url == "/v1/templates" for f in facts)


# ── Micronaut ────────────────────────────────────────────────────────

def test_micronaut_get():
    df = _diff(
        "UserController.java",
        '@Get("/v1/users")\npublic List<User> list() { return list; }',
    )
    facts = extract_producer_facts(df)
    assert any(f.method == "GET" and f.url == "/v1/users" for f in facts)


# ── Consumer ─────────────────────────────────────────────────────────

def test_rest_template_post_for_entity():
    df = _diff(
        "Client.java",
        'restTemplate.postForObject("/v1/templates", req, Template.class);',
    )
    facts = extract_consumer_facts(df)
    assert any(f.method == "POST" and f.url == "/v1/templates" for f in facts)


def test_web_client():
    df = _diff(
        "Client.java",
        'webClient.post().uri("/v1/templates").bodyValue(b).retrieve().bodyToMono(T.class);',
    )
    facts = extract_consumer_facts(df)
    assert any(f.method == "POST" and f.url == "/v1/templates" for f in facts)


def test_ktor_client():
    df = _diff(
        "Client.kt",
        'val response = client.post("/v1/templates") { setBody(payload) }',
    )
    facts = extract_consumer_facts(df)
    assert any(f.method == "POST" for f in facts)


# ── Verdicts ─────────────────────────────────────────────────────────

def test_verify_producer_happy():
    df = _diff("X.java", '@PostMapping("/v1/templates") public T create() { return null; }')
    assert verify_producer(_c("POST", "/v1/templates"), df)[0].passed


def test_verify_consumer_wrong_url():
    df = _diff("C.java", 'restTemplate.postForObject("/v1/wrong", b, T.class);')
    assert not verify_consumer(_c("POST", "/v1/templates"), df)[0].passed


def test_non_jvm_files_skipped():
    df = _diff("README.md", '@PostMapping("/v1/x")')
    assert extract_producer_facts(df) == []
