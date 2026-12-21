"""Phase 4 tests for the C# / ASP.NET contract adapter.

Coverage:
  1. Framework detection (controllers / minimal API / Carter)
  2. Producer extraction: classic controllers (class-level Route +
     method-level HttpVerb), minimal API
  3. Consumer extraction (HttpClient calls)
  4. verify_producer + verify_consumer
  5. Path-template equivalence + param name agnostic
  6. Non-C# files skipped
"""

from __future__ import annotations

from v2.contracts.csharp import (
    detect_framework,
    extract_consumer_facts,
    extract_producer_facts,
    verify_consumer,
    verify_producer,
)
from v2.contracts.schema import Contract, ContractParty, HttpEndpoint


def _contract(method: str, path: str) -> Contract:
    return Contract(
        id="c1",
        endpoint=HttpEndpoint(method=method, path=path),
        producer=ContractParty(project_id="p1", todo_idx=0),
        consumers=(ContractParty(project_id="p2", todo_idx=1),),
    )


# ─────────────────────────────────────────────────────────────────────
# 1. Framework detection
# ─────────────────────────────────────────────────────────────────────

def test_detect_aspnet_controllers():
    assert detect_framework([
        "MyApi.csproj",
        "Controllers/UsersController.cs",
    ]) == "aspnet_controllers"


def test_detect_minimal_api():
    # No .csproj or controllers/, but Program.cs present
    assert detect_framework(["Program.cs"]) == "aspnet_minimal_api"


def test_detect_carter():
    assert detect_framework([
        "MyApi.csproj",
        "Carter/UsersModule.cs",
    ]) == "carter"


def test_detect_unknown_csharp():
    # Random C# project without ASP.NET signals — still unknown.
    assert detect_framework(["lib.cs"]) == "unknown"


# ─────────────────────────────────────────────────────────────────────
# 2. Producer extraction — classic controllers
# ─────────────────────────────────────────────────────────────────────

def test_extract_controller_class_prefix_plus_method():
    diff_files = {
        "Controllers/MagicTemplatesController.cs": (
            "+++ b/Controllers/MagicTemplatesController.cs\n"
            "@@ -0,0 +1,6 @@\n"
            "+[Route(\"v1/magic-templates\")]\n"
            "+public class MagicTemplatesController : ControllerBase\n"
            "+{\n"
            "+    [HttpPost]\n"
            "+    public IActionResult Create([FromBody] MagicTemplateDto dto)\n"
            "+        => Ok();\n"
        ),
    }
    facts = extract_producer_facts(diff_files)
    # We should find at least one POST /v1/magic-templates.
    posts = [f for f in facts if f.method == "POST" and "magic-templates" in f.url]
    assert posts, f"expected POST /v1/magic-templates, got {[f.url for f in facts]}"


def test_extract_method_path_combined_with_class_prefix():
    """[Route('v1/users')] + [HttpGet('{id}')] → GET /v1/users/{id}"""
    diff_files = {
        "Controllers/UsersController.cs": (
            "+++ b/Controllers/UsersController.cs\n"
            "@@ -0,0 +1,4 @@\n"
            "+[Route(\"v1/users\")]\n"
            "+public class UsersController : ControllerBase\n"
            "+{\n"
            "+    [HttpGet(\"{id}\")] public IActionResult Get(int id) => Ok();\n"
        ),
    }
    facts = extract_producer_facts(diff_files)
    gets = [f for f in facts if f.method == "GET"]
    assert gets
    assert gets[0].url == "/v1/users/{id}"


def test_extract_minimal_api_route():
    diff_files = {
        "Program.cs": (
            "+++ b/Program.cs\n"
            "@@ -0,0 +1,2 @@\n"
            "+var app = builder.Build();\n"
            "+app.MapPost(\"/v1/magic-templates\", "
            "(MagicTemplateDto dto) => Results.Ok());\n"
        ),
    }
    facts = extract_producer_facts(diff_files)
    assert any(
        f.method == "POST" and f.url == "/v1/magic-templates"
        for f in facts
    ), [f"{f.method} {f.url}" for f in facts]


def test_extract_multiple_method_decorators():
    diff_files = {
        "Controllers/Mixed.cs": (
            "+++ b/Controllers/Mixed.cs\n"
            "@@ -0,0 +1,8 @@\n"
            "+[Route(\"v1/x\")]\n"
            "+public class XController : ControllerBase\n"
            "+{\n"
            "+    [HttpGet] public IActionResult List() => Ok();\n"
            "+    [HttpPost(\"create\")]\n"
            "+    public IActionResult Create() => Ok();\n"
            "+    [HttpDelete(\"{id}\")]\n"
            "+    public IActionResult Delete(int id) => Ok();\n"
        ),
    }
    facts = extract_producer_facts(diff_files)
    methods = {f.method for f in facts}
    assert {"GET", "POST", "DELETE"}.issubset(methods)
    # GET combines to /v1/x; POST to /v1/x/create; DELETE to /v1/x/{id}
    by_method = {f.method: f.url for f in facts}
    assert by_method["GET"] == "/v1/x"
    assert by_method["POST"] == "/v1/x/create"
    assert by_method["DELETE"] == "/v1/x/{id}"


# ─────────────────────────────────────────────────────────────────────
# 3. Consumer extraction
# ─────────────────────────────────────────────────────────────────────

def test_extract_httpclient_postasjsonasync():
    diff_files = {
        "Services/TemplatesClient.cs": (
            "+++ b/Services/TemplatesClient.cs\n"
            "@@ -0,0 +1,2 @@\n"
            "+await _http.PostAsJsonAsync("
            "\"/v1/magic-templates\", payload);\n"
        ),
    }
    facts = extract_consumer_facts(diff_files)
    assert len(facts) == 1
    assert facts[0].method == "POST"
    assert facts[0].url == "/v1/magic-templates"


def test_extract_httpclient_getfromjsonasync():
    diff_files = {
        "Services/x.cs": (
            "+++ b/Services/x.cs\n"
            "@@ -0,0 +1,1 @@\n"
            "+var result = await _http.GetFromJsonAsync<UserDto>"
            "(\"/v1/users/{id}\");\n"
        ),
    }
    facts = extract_consumer_facts(diff_files)
    assert facts and facts[0].method == "GET"
    assert facts[0].url == "/v1/users/{id}"


# ─────────────────────────────────────────────────────────────────────
# 4. verify_producer + verify_consumer
# ─────────────────────────────────────────────────────────────────────

def test_verify_producer_happy():
    contract = _contract("POST", "/v1/magic-templates")
    diff_files = {
        "Controllers/M.cs": (
            "+++ b/Controllers/M.cs\n"
            "@@ -0,0 +1,3 @@\n"
            "+[Route(\"v1/magic-templates\")]\n"
            "+public class C : ControllerBase {\n"
            "+    [HttpPost] public IActionResult Create() => Ok();\n"
        ),
    }
    verdicts = verify_producer(contract, diff_files)
    assert verdicts[0].passed is True


def test_verify_producer_path_mismatch():
    """Producer registered the WRONG path — must fail."""
    contract = _contract("POST", "/v1/magic-templates")
    diff_files = {
        "Controllers/M.cs": (
            "+++ b/Controllers/M.cs\n"
            "@@ -0,0 +1,3 @@\n"
            "+[Route(\"v1/templates\")]\n"
            "+public class C : ControllerBase {\n"
            "+    [HttpPost] public IActionResult Create() => Ok();\n"
        ),
    }
    verdicts = verify_producer(contract, diff_files)
    assert verdicts[0].passed is False
    assert "/v1/magic-templates" in verdicts[0].detail


def test_verify_producer_method_mismatch():
    contract = _contract("POST", "/v1/templates")
    diff_files = {
        "Controllers/M.cs": (
            "+++ b/Controllers/M.cs\n"
            "@@ -0,0 +1,3 @@\n"
            "+[Route(\"v1/templates\")]\n"
            "+public class C : ControllerBase {\n"
            "+    [HttpGet] public IActionResult List() => Ok();\n"
        ),
    }
    verdicts = verify_producer(contract, diff_files)
    assert verdicts[0].passed is False


def test_verify_consumer_happy():
    contract = _contract("POST", "/v1/magic-templates")
    diff_files = {
        "Services/x.cs": (
            "+++ b/Services/x.cs\n"
            "@@ -0,0 +1,1 @@\n"
            "+await _http.PostAsJsonAsync(\"/v1/magic-templates\", body);\n"
        ),
    }
    verdicts = verify_consumer(contract, diff_files)
    assert verdicts[0].passed is True


def test_verify_consumer_wrong_url():
    contract = _contract("POST", "/v1/magic-templates")
    diff_files = {
        "Services/x.cs": (
            "+++ b/Services/x.cs\n"
            "@@ -0,0 +1,1 @@\n"
            "+await _http.PostAsJsonAsync(\"/v1/template\", body);\n"
        ),
    }
    verdicts = verify_consumer(contract, diff_files)
    assert verdicts[0].passed is False


# ─────────────────────────────────────────────────────────────────────
# 5. Path-template equivalence
# ─────────────────────────────────────────────────────────────────────

def test_path_param_name_agnostic():
    """Contract says {id}; code says {userId}. Structurally same."""
    contract = _contract("GET", "/v1/users/{id}")
    diff_files = {
        "Controllers/U.cs": (
            "+++ b/Controllers/U.cs\n"
            "@@ -0,0 +1,2 @@\n"
            "+[Route(\"v1/users\")]\n"
            "+    [HttpGet(\"{userId}\")] public IActionResult Get() => Ok();\n"
        ),
    }
    verdicts = verify_producer(contract, diff_files)
    assert verdicts[0].passed is True


# ─────────────────────────────────────────────────────────────────────
# 6. Non-C# files skipped
# ─────────────────────────────────────────────────────────────────────

def test_non_cs_files_skipped():
    diff_files = {
        "Service.ts": (
            "+++ b/Service.ts\n"
            "@@ -0,0 +1,1 @@\n"
            "+app.post('/v1/templates', handler);\n"
        ),
    }
    assert extract_producer_facts(diff_files) == []
    assert extract_consumer_facts(diff_files) == []


# ─────────────────────────────────────────────────────────────────────
# 7. Empty / no match
# ─────────────────────────────────────────────────────────────────────

def test_empty_diff():
    assert extract_producer_facts({}) == []
    assert extract_consumer_facts({}) == []
    verdicts = verify_producer(_contract("POST", "/x"), {})
    assert verdicts[0].passed is False
    assert "(none)" in verdicts[0].detail
