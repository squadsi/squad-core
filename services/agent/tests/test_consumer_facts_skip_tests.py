"""Consumer-fact extractors must SKIP test/spec files — an HTTP client call
inside a test is an ASSERTION, not a production consumer call.

Before this fix the python / go / java / ruby / php consumer walks scanned
test files (unlike their own producer walks and the TS/C# consumer walks, which
have skipped tests for a year). So Example `spec_048dedca` (2026-10-19) — whose
plan deliberately served NO delete route (models retire by disabling) and whose
executor wrote the PLANNED negative test asserting
`client.delete("/admin/models/{id}")` returns 405 — had that assertion read as
a real consumer call → false `route_not_served` → a sound feature flagged
VIOLATED. These tests lock the parity fix + its kill switch.
"""
import v2.contracts.go as go
import v2.contracts.java as java
import v2.contracts.php as php
import v2.contracts.python as py
import v2.contracts.ruby as rb


def _diff(path: str, lines: list[str]) -> dict[str, str]:
    body = ("--- a/%s\n+++ b/%s\n@@ -1,0 +1,%d @@\n" % (path, path, len(lines))
            + "".join("+" + ln + "\n" for ln in lines))
    return {path: body}


# ── the incident itself ──────────────────────────────────────────────
def test_incident_planned_delete_negative_test_is_not_a_consumer_fact(monkeypatch):
    diff = _diff("tests/test_admin_models.py", [
        "def test_delete_route_is_not_served(client):",
        '    response = client.delete("/admin/models/claude-sonnet-5-5", headers=_auth())',
        "    assert response.status_code == 405",
    ])
    assert py.extract_consumer_facts(diff) == []  # no fact → no false route_not_served


# ── per-language: test file skipped, production file still extracted ──
def test_python_test_skipped_prod_extracted(monkeypatch):
    call = '    return requests.get("/api/widgets")'
    assert py.extract_consumer_facts(_diff("tests/test_client.py", [call])) == []
    assert any(f.method == "GET" for f in
               py.extract_consumer_facts(_diff("app/api/client.py", [call])))


def test_go_test_skipped_prod_extracted(monkeypatch):
    call = '\tresp, _ := http.Get("/api/widgets")'
    assert go.extract_consumer_facts(_diff("client_test.go", [call])) == []
    assert any(f.method == "GET" for f in
               go.extract_consumer_facts(_diff("client.go", [call])))


def test_java_test_skipped_prod_extracted(monkeypatch):
    call = '        restTemplate.delete("/admin/models/x");'
    assert java.extract_consumer_facts(_diff("src/test/java/FooTest.java", [call])) == []
    assert any(f.method.upper() == "DELETE" for f in
               java.extract_consumer_facts(_diff("src/main/java/Foo.java", [call])))


def test_ruby_test_skipped_prod_extracted(monkeypatch):
    call = '    HTTParty.get("/api/widgets")'
    assert rb.extract_consumer_facts(_diff("spec/client_spec.rb", [call])) == []
    assert any(f.method.upper() == "GET" for f in
               rb.extract_consumer_facts(_diff("app/clients/api_client.rb", [call])))


def test_php_test_skipped_prod_extracted(monkeypatch):
    call = '        $client->get("/api/widgets");'
    assert php.extract_consumer_facts(_diff("tests/ClientTest.php", [call])) == []
    assert php.extract_consumer_facts(_diff("src/FooTest.php", [call])) == []
    assert any(f.method.upper() == "GET" for f in
               php.extract_consumer_facts(_diff("app/Clients/ApiClient.php", [call])))


def test_php_domain_model_named_test_is_not_dropped(monkeypatch):
    # education platform: `Test` is an EXAM entity, not a PHPUnit file — a real
    # production call in `app/Models/Test.php` must still be extracted.
    call = '        $client->get("/api/exams");'
    assert any(f.method.upper() == "GET" for f in
               php.extract_consumer_facts(_diff("app/Models/Test.php", [call])))
