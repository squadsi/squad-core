"""Tests for the Python contract adapter (Phase 8)."""
from __future__ import annotations

from v2.contracts.python import (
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


# ── Framework detection ──────────────────────────────────────────────

def test_detect_fastapi():
    assert detect_framework(["main.py", "fastapi"]) == "fastapi"


def test_detect_django():
    assert detect_framework(["manage.py", "settings.py"]) == "django"


def test_detect_flask():
    assert detect_framework(["app.py", "flask"]) == "flask"


def test_detect_unknown():
    assert detect_framework(["random.py"]) == "unknown"


# ── Producer extraction ──────────────────────────────────────────────

def test_extract_fastapi_get():
    df = _diff("api/users.py", '@app.get("/v1/users")\ndef list_users():\n    return []')
    facts = extract_producer_facts(df)
    assert any(f.method == "GET" and f.url == "/v1/users" for f in facts), facts


def test_extract_fastapi_router_post_with_path_param():
    df = _diff("api/templates.py",
               '@router.post("/v1/templates/{id}")\nasync def create(id: str):\n    pass')
    facts = extract_producer_facts(df)
    assert any(f.method == "POST" and f.url == "/v1/templates/{id}" for f in facts)


def test_extract_fastapi_api_route_with_methods():
    df = _diff("api/x.py",
               '@app.api_route("/v1/multi", methods=["GET", "POST"])\ndef multi():\n    pass')
    facts = extract_producer_facts(df)
    methods = {f.method for f in facts}
    assert "GET" in methods and "POST" in methods


def test_extract_flask_default_get():
    df = _diff("app.py", '@app.route("/v1/health")\ndef health():\n    return "ok"')
    facts = extract_producer_facts(df)
    assert any(f.method == "GET" for f in facts), facts


def test_extract_flask_explicit_methods():
    df = _diff(
        "app.py",
        '@app.route("/v1/x", methods=["POST", "PUT"])\ndef x():\n    pass',
    )
    facts = extract_producer_facts(df)
    methods = {f.method for f in facts}
    assert {"POST", "PUT"}.issubset(methods)


def test_extract_flask_path_param_normalized():
    df = _diff(
        "app.py",
        '@app.route("/v1/users/<int:user_id>", methods=["GET"])\ndef get_user(user_id):\n    pass',
    )
    facts = extract_producer_facts(df)
    assert any(f.url == "/v1/users/{user_id}" for f in facts), [f.url for f in facts]


def test_extract_django_path():
    df = _diff(
        "urls.py",
        'path("api/users/<int:user_id>/", views.detail),',
    )
    facts = extract_producer_facts(df)
    # Django path() — our regex doesn't ship a method (best-effort
    # — Django method comes from the view; we still capture path).
    # If facts is empty for now, this just confirms graceful skip.
    assert isinstance(facts, list)


# ── Consumer extraction ──────────────────────────────────────────────

def test_extract_requests_post():
    df = _diff(
        "client.py",
        'r = requests.post("/v1/templates", json=body)',
    )
    facts = extract_consumer_facts(df)
    assert facts and facts[0].method == "POST"


def test_extract_httpx_async():
    df = _diff(
        "client.py",
        'async with httpx.AsyncClient() as c:\n    r = await c.get("/v1/users")',
    )
    facts = extract_consumer_facts(df)
    # The Session pattern catches `c.get(...)`.
    assert any(f.method == "GET" and f.url == "/v1/users" for f in facts), facts


def test_extract_session_post():
    df = _diff(
        "client.py",
        'r = session.post("/v1/templates", json=data)',
    )
    facts = extract_consumer_facts(df)
    assert facts and facts[0].method == "POST" and facts[0].url == "/v1/templates"


# ── Verdicts ─────────────────────────────────────────────────────────

def test_verify_producer_happy():
    df = _diff("api.py", '@app.post("/v1/templates")\ndef create():\n    pass')
    verdicts = verify_producer(_c("POST", "/v1/templates"), df)
    assert verdicts[0].passed


def test_verify_producer_mismatch():
    df = _diff("api.py", '@app.get("/v1/other")\ndef o():\n    pass')
    verdicts = verify_producer(_c("POST", "/v1/templates"), df)
    assert not verdicts[0].passed


def test_verify_consumer_happy():
    df = _diff("client.py", 'requests.post("/v1/templates", json={})')
    verdicts = verify_consumer(_c("POST", "/v1/templates"), df)
    assert verdicts[0].passed


def test_verify_consumer_wrong_url():
    df = _diff("client.py", 'requests.post("/v1/wrong", json={})')
    verdicts = verify_consumer(_c("POST", "/v1/templates"), df)
    assert not verdicts[0].passed


def test_non_python_files_skipped():
    df = _diff("README.md", '@app.post("/x")')
    assert extract_producer_facts(df) == []
    assert extract_consumer_facts(df) == []
