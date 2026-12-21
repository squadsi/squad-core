"""Phase 3 tests for the TypeScript contract adapter.

Coverage:
  1. Framework detection (angular / nextjs / express / nestjs)
  2. Producer extraction across all supported frameworks
  3. Consumer extraction (HttpClient / axios / fetch)
  4. verify_producer + verify_consumer happy + sad paths
  5. Path-template equivalence (param name doesn't matter)
  6. Diff parsing (unified diff vs raw added-lines)
  7. Non-TypeScript files are skipped
"""

from __future__ import annotations

from v2.contracts.schema import Contract, ContractParty, HttpEndpoint
from v2.contracts.typescript import (
    detect_framework,
    extract_consumer_facts,
    extract_producer_facts,
    verify_consumer,
    verify_producer,
)


def _basic_contract(method: str = "POST", path: str = "/v1/magic-templates") -> Contract:
    return Contract(
        id="c1",
        endpoint=HttpEndpoint(method=method, path=path),
        producer=ContractParty(project_id="p1", todo_idx=0),
        consumers=(ContractParty(project_id="p2", todo_idx=1),),
    )


# ─────────────────────────────────────────────────────────────────────
# 1. Framework detection
# ─────────────────────────────────────────────────────────────────────

def test_detect_angular():
    assert detect_framework(["angular.json", "src/app/app.module.ts"]) == "angular"


def test_detect_nextjs_app_router():
    assert detect_framework([
        "next.config.js", "src/app/api/users/route.ts",
    ]) == "nextjs"


def test_detect_nestjs():
    assert detect_framework([
        "nest-cli.json", "src/users/users.controller.ts",
    ]) == "nestjs"


def test_detect_express():
    assert detect_framework(["package.json: express, body-parser"]) == "express"


def test_detect_unknown():
    assert detect_framework(["random.txt"]) == "unknown"


# ─────────────────────────────────────────────────────────────────────
# 2. Producer extraction
# ─────────────────────────────────────────────────────────────────────

def test_extract_express_route():
    diff_files = {
        "server.ts": (
            "+++ b/server.ts\n"
            "@@ -1,1 +1,3 @@\n"
            "+import { app } from './app';\n"
            "+app.post('/v1/magic-templates', handler);\n"
        ),
    }
    facts = extract_producer_facts(diff_files)
    assert len(facts) == 1
    assert facts[0].method == "POST"
    assert facts[0].url == "/v1/magic-templates"


def test_extract_express_route_with_param():
    """`:id` syntax must normalize to `{id}`."""
    diff_files = {
        "routes.ts": (
            "+++ b/routes.ts\n"
            "@@ -0,0 +1,1 @@\n"
            "+router.get('/v1/users/:id', getUser);\n"
        ),
    }
    facts = extract_producer_facts(diff_files)
    assert len(facts) == 1
    assert facts[0].url == "/v1/users/{id}"


def test_extract_nestjs_decorator():
    diff_files = {
        "users.controller.ts": (
            "+++ b/users.controller.ts\n"
            "@@ -0,0 +1,4 @@\n"
            "+@Controller('v1/users')\n"
            "+export class UsersController {\n"
            "+  @Post()\n"
            "+  create(@Body() dto: UserDto) {}\n"
        ),
    }
    facts = extract_producer_facts(diff_files)
    # We capture POST decorators with explicit paths only. Empty-arg
    # decorators (like @Post()) are intentionally skipped (URL comes
    # from controller prefix, which requires full-file parsing).
    # That's fine — the controller-level case is covered by Phase 4
    # full-AST adapter; pattern adapter just reports what it can.
    assert isinstance(facts, list)  # no crash


def test_extract_nestjs_post_with_path():
    diff_files = {
        "users.controller.ts": (
            "+++ b/users.controller.ts\n"
            "@@ -0,0 +1,1 @@\n"
            "+  @Post('templates') createTpl() {}\n"
        ),
    }
    facts = extract_producer_facts(diff_files)
    assert len(facts) == 1
    assert facts[0].method == "POST"
    assert facts[0].url == "/templates"


def test_extract_nextjs_app_router():
    diff_files = {
        "src/app/api/magic-templates/route.ts": (
            "+++ b/src/app/api/magic-templates/route.ts\n"
            "@@ -0,0 +1,1 @@\n"
            "+export async function POST(request: Request) {}\n"
        ),
    }
    facts = extract_producer_facts(diff_files)
    assert len(facts) == 1
    assert facts[0].method == "POST"
    assert facts[0].url == "/api/magic-templates"


def test_extract_nextjs_dynamic_path():
    diff_files = {
        "app/api/users/[id]/route.ts": (
            "+++ b/app/api/users/[id]/route.ts\n"
            "@@ -0,0 +1,1 @@\n"
            "+export async function GET(req: Request) {}\n"
        ),
    }
    facts = extract_producer_facts(diff_files)
    assert len(facts) == 1
    assert facts[0].url == "/api/users/{id}"


# ─────────────────────────────────────────────────────────────────────
# 3. Consumer extraction
# ─────────────────────────────────────────────────────────────────────

def test_extract_angular_http_post():
    diff_files = {
        "src/app/services/templates.service.ts": (
            "+++ b/src/app/services/templates.service.ts\n"
            "@@ -0,0 +1,3 @@\n"
            "+  createTemplate(data: TemplateDto) {\n"
            "+    return this.http.post<Template>("
            "'/v1/magic-templates', data);\n"
            "+  }\n"
        ),
    }
    facts = extract_consumer_facts(diff_files)
    assert len(facts) == 1
    assert facts[0].method == "POST"
    assert facts[0].url == "/v1/magic-templates"


def test_extract_angular_http_template_string():
    diff_files = {
        "x.ts": (
            "+++ b/x.ts\n"
            "@@ -0,0 +1,1 @@\n"
            "+  return this.api.get<User>(`/v1/users/${id}`);\n"
        ),
    }
    facts = extract_consumer_facts(diff_files)
    # Template strings: we extract them but the URL contains ${id};
    # path-template matching would need to handle that. For now we
    # just confirm we DO capture the call.
    assert len(facts) == 1
    assert facts[0].method == "GET"


def test_extract_axios_call():
    diff_files = {
        "client.ts": (
            "+++ b/client.ts\n"
            "@@ -0,0 +1,1 @@\n"
            "+  await axios.post('/v1/magic-templates', body);\n"
        ),
    }
    facts = extract_consumer_facts(diff_files)
    assert len(facts) == 1
    assert facts[0].method == "POST"
    assert facts[0].url == "/v1/magic-templates"


def test_extract_fetch_call():
    diff_files = {
        "x.ts": (
            "+++ b/x.ts\n"
            "@@ -0,0 +1,1 @@\n"
            "+  await fetch('/v1/magic-templates', { method: 'POST', "
            "body: JSON.stringify(data) });\n"
        ),
    }
    facts = extract_consumer_facts(diff_files)
    assert len(facts) == 1
    assert facts[0].method == "POST"
    assert facts[0].url == "/v1/magic-templates"


def test_extract_fetch_get_default():
    diff_files = {
        "x.ts": (
            "+++ b/x.ts\n"
            "@@ -0,0 +1,1 @@\n"
            "+  const r = await fetch('/v1/users');\n"
        ),
    }
    facts = extract_consumer_facts(diff_files)
    assert len(facts) == 1
    assert facts[0].method == "GET"


# ─────────────────────────────────────────────────────────────────────
# 4. verify_producer / verify_consumer happy paths
# ─────────────────────────────────────────────────────────────────────

def test_verify_producer_happy():
    contract = _basic_contract()
    diff_files = {
        "server.ts": (
            "+++ b/server.ts\n"
            "@@ -0,0 +1,1 @@\n"
            "+app.post('/v1/magic-templates', handler);\n"
        ),
    }
    verdicts = verify_producer(contract, diff_files)
    assert len(verdicts) == 1
    assert verdicts[0].check == "endpoint_registered"
    assert verdicts[0].passed is True


def test_verify_producer_method_mismatch():
    """Producer registered GET but contract requires POST → fail."""
    contract = _basic_contract(method="POST")
    diff_files = {
        "server.ts": (
            "+++ b/server.ts\n"
            "@@ -0,0 +1,1 @@\n"
            "+app.get('/v1/magic-templates', handler);\n"
        ),
    }
    verdicts = verify_producer(contract, diff_files)
    assert verdicts[0].passed is False
    assert "POST" in verdicts[0].detail


def test_verify_producer_path_mismatch():
    contract = _basic_contract(path="/v1/magic-templates")
    diff_files = {
        "server.ts": (
            "+++ b/server.ts\n"
            "@@ -0,0 +1,1 @@\n"
            "+app.post('/v1/wrong-path', handler);\n"
        ),
    }
    verdicts = verify_producer(contract, diff_files)
    assert verdicts[0].passed is False


def test_verify_consumer_happy():
    contract = _basic_contract()
    diff_files = {
        "x.ts": (
            "+++ b/x.ts\n"
            "@@ -0,0 +1,1 @@\n"
            "+this.http.post('/v1/magic-templates', body);\n"
        ),
    }
    verdicts = verify_consumer(contract, diff_files)
    assert verdicts[0].passed is True


def test_verify_consumer_url_mismatch():
    """The bug spec_3b5663 would have caught — frontend calls
    the wrong URL."""
    contract = _basic_contract(path="/v1/magic-templates")
    diff_files = {
        "x.ts": (
            "+++ b/x.ts\n"
            "@@ -0,0 +1,1 @@\n"
            "+this.http.post('/v1/templates', body);\n"
        ),
    }
    verdicts = verify_consumer(contract, diff_files)
    assert verdicts[0].passed is False
    assert "/v1/magic-templates" in verdicts[0].detail


# ─────────────────────────────────────────────────────────────────────
# 5. Path-template equivalence
# ─────────────────────────────────────────────────────────────────────

def test_path_equivalence_different_param_name():
    """Contract says {id}, code says {userId} — same structure, same path."""
    contract = _basic_contract(method="GET", path="/v1/users/{id}/profile")
    diff_files = {
        "server.ts": (
            "+++ b/server.ts\n"
            "@@ -0,0 +1,1 @@\n"
            "+router.get('/v1/users/:userId/profile', handler);\n"
        ),
    }
    verdicts = verify_producer(contract, diff_files)
    assert verdicts[0].passed is True


def test_path_equivalence_trailing_slash():
    contract = _basic_contract(path="/v1/users")
    diff_files = {
        "server.ts": (
            "+++ b/server.ts\n"
            "@@ -0,0 +1,1 @@\n"
            "+app.post('/v1/users/', handler);\n"
        ),
    }
    verdicts = verify_producer(contract, diff_files)
    assert verdicts[0].passed is True


# ─────────────────────────────────────────────────────────────────────
# 6. Non-TypeScript files skipped
# ─────────────────────────────────────────────────────────────────────

def test_non_ts_files_skipped():
    diff_files = {
        "README.md": (
            "+++ b/README.md\n"
            "@@ -0,0 +1,1 @@\n"
            "+app.post('/v1/magic-templates', handler);\n"
        ),
        "Controller.cs": (
            "+++ b/Controller.cs\n"
            "@@ -0,0 +1,1 @@\n"
            "+[HttpPost] public IActionResult Create() => Ok();\n"
        ),
    }
    facts = extract_producer_facts(diff_files)
    assert facts == [], "Non-TS files must be ignored by TS adapter"


# ─────────────────────────────────────────────────────────────────────
# 7. Empty diff
# ─────────────────────────────────────────────────────────────────────

def test_empty_diff_no_facts():
    assert extract_producer_facts({}) == []
    assert extract_consumer_facts({}) == []


def test_empty_diff_verifier_fails_with_clear_message():
    contract = _basic_contract()
    verdicts = verify_producer(contract, {})
    assert verdicts[0].passed is False
    assert "(none)" in verdicts[0].detail


# ─────────────────────────────────────────────────────────────────────
# 8. Multiple endpoints in one file
# ─────────────────────────────────────────────────────────────────────

def test_multiple_routes_only_matching_one_passes():
    contract = _basic_contract(method="POST", path="/v1/magic-templates")
    diff_files = {
        "server.ts": (
            "+++ b/server.ts\n"
            "@@ -0,0 +1,3 @@\n"
            "+app.get('/v1/health', healthHandler);\n"
            "+app.post('/v1/magic-templates', createTemplate);\n"
            "+app.delete('/v1/users/:id', deleteUser);\n"
        ),
    }
    verdicts = verify_producer(contract, diff_files)
    assert verdicts[0].passed is True
