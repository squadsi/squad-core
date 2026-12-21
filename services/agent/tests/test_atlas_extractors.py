"""test_atlas_extractors — language extractors produce correct nodes.

Pure unit tests on the extractor modules — no DB, no network. The
extractors return iterables of dicts; we assert what they yield given
synthetic source text. The dispatcher's DB write path is exercised
in test_atlas_tenancy.py.

These run on every CI pass (no integration marker, no DB required).
"""
from __future__ import annotations

import textwrap


def _by_kind(specs, kind):
    return [s for s in specs if s["kind"] == kind]


def _by_name(specs, name):
    return [s for s in specs if s["name"] == name]


# ─────────────────────────────────────────────────────────────────────
# Python extractor — Django + FastAPI + Flask + raw SQL
# ─────────────────────────────────────────────────────────────────────

def test_python_extracts_function_and_class():
    from atlas.extractors.python import extract

    src = textwrap.dedent("""
        def foo(x: int) -> str:
            return str(x)

        class Bar:
            def baz(self) -> None:
                pass
    """).strip()
    specs = list(extract("module.py", src))

    fns = _by_kind(specs, "function")
    classes = _by_kind(specs, "class")
    assert any(f["name"] == "foo" for f in fns)
    assert any(c["name"] == "Bar" for c in classes)
    foo = next(f for f in fns if f["name"] == "foo")
    assert "x: int" in foo["signature"]
    assert "-> str" in foo["signature"]


def test_python_django_model_emits_db_table():
    from atlas.extractors.python import extract

    src = textwrap.dedent("""
        from django.db import models

        class Learner(models.Model):
            user_id = models.IntegerField()
            name = models.CharField(max_length=100)
            email = models.EmailField()
    """).strip()
    specs = list(extract("dashboard/models.py", src))
    tables = _by_kind(specs, "db_table")
    assert len(tables) == 1
    assert tables[0]["name"] == "Learner"
    assert tables[0]["attrs"]["orm"] == "django"
    # Phase 4D: columns is a list of dicts ({name, type, nullable?, is_pk?,
    # fk_to?}) — richer than the old list-of-strings shape. The "name" key
    # is always present; downstream consumers iterate dicts.
    col_names = {c["name"] for c in tables[0]["attrs"]["columns"]}
    assert "user_id" in col_names
    assert "name" in col_names
    assert "email" in col_names


def test_python_fastapi_endpoint():
    from atlas.extractors.python import extract

    src = textwrap.dedent("""
        @router.get("/reports/learners")
        def get_learners():
            return []

        @app.post("/learners")
        async def create_learner(body: dict):
            return body
    """).strip()
    specs = list(extract("api.py", src))
    endpoints = _by_kind(specs, "endpoint")
    assert {e["name"] for e in endpoints} == {
        "GET /reports/learners",
        "POST /learners",
    }
    get_ep = next(e for e in endpoints if e["name"] == "GET /reports/learners")
    assert get_ep["attrs"]["method"] == "GET"
    assert get_ep["attrs"]["handler"] == "get_learners"


def test_python_flask_route_with_methods():
    from atlas.extractors.python import extract

    src = textwrap.dedent("""
        @app.route("/users", methods=["GET", "POST"])
        def users():
            return "x"
    """).strip()
    specs = list(extract("flask_app.py", src))
    eps = _by_kind(specs, "endpoint")
    assert len(eps) == 1
    assert eps[0]["attrs"]["path"] == "/users"
    assert "GET" in eps[0]["attrs"]["method"]
    assert "POST" in eps[0]["attrs"]["method"]


def test_python_django_urlpatterns():
    from atlas.extractors.python import extract

    src = textwrap.dedent("""
        from django.urls import path
        from . import views

        urlpatterns = [
            path("learners/", views.learners_view),
            path("courses/<int:id>/", views.course_detail),
        ]
    """).strip()
    specs = list(extract("urls.py", src))
    routes = _by_kind(specs, "route")
    paths = {r["attrs"]["path"] for r in routes}
    assert "learners/" in paths
    assert "courses/<int:id>/" in paths


def test_python_db_query_detection_and_table_extraction():
    from atlas.extractors.python import extract

    src = textwrap.dedent("""
        def get_learners():
            sql = '''
                SELECT u.id, qa.totalDegree, qa.quizzDegree
                FROM users u
                JOIN MAS_QUI_Attendance qa ON qa.userId = u.id
                WHERE qa.finished = 1
            '''
            return execute(sql)
    """).strip()
    specs = list(extract("services.py", src))
    queries = _by_kind(specs, "db_query")
    assert len(queries) == 1
    tables = queries[0]["attrs"]["tables_referenced"]
    assert "users" in tables
    assert "MAS_QUI_Attendance" in tables


def test_python_extractor_silent_on_syntax_error():
    """Broken source → zero nodes, never an exception."""
    from atlas.extractors.python import extract

    bad = "def foo(:::"  # syntax garbage
    specs = list(extract("broken.py", bad))
    assert specs == []


# ─────────────────────────────────────────────────────────────────────
# C# extractor — ASP.NET conventions
# ─────────────────────────────────────────────────────────────────────

def test_csharp_class_with_base():
    from atlas.extractors.csharp import extract

    src = textwrap.dedent("""
        namespace MAS.APII.Controllers
        {
            public class B2BController : ControllerBase
            {
                public B2BController() { }
            }
        }
    """).strip()
    specs = list(extract("Controllers/B2BController.cs", src))
    classes = _by_kind(specs, "class")
    names = {c["name"] for c in classes}
    assert "B2BController" in names


def test_csharp_combined_http_attribute_is_indexed():
    # 2026-09-18 (live v1API UsersController.activatet): the HTTP verb combined
    # with other attributes in ONE bracket — [AllowAnonymous, HttpGet("...")] or
    # [HttpGet("..."), Authorize] — was never indexed, so grounding went blind and
    # a contract locked POST on a real GET. All shapes must yield the endpoint.
    from atlas.extractors.csharp import extract

    src = textwrap.dedent("""
        [Route("api/users")]
        public class UsersController : Controller
        {
            [AllowAnonymous, HttpGet("activatet/{userId}")]
            public async Task<IActionResult> activateTraineeForUserManagement(int userId) { }

            [HttpPost("reconcile"), Authorize]
            public async Task<IActionResult> Reconcile() { }

            [HttpGet("plain/{id}")]
            public IActionResult Plain(int id) { }
        }
    """).strip()
    eps = {e["name"] for e in _by_kind(list(extract("Controllers/UsersController.cs", src)), "endpoint")}
    assert "GET api/users/activatet/{userId}" in eps    # leading attr (the live bug)
    assert "POST api/users/reconcile" in eps            # trailing attr
    assert "GET api/users/plain/{id}" in eps            # plain still works


def test_csharp_dbcontext_dbset_emits_tables():
    from atlas.extractors.csharp import extract

    src = textwrap.dedent("""
        public class MAS_DbContext : DbContext
        {
            public DbSet<MAS_QUI_Attendance> Attendances { get; set; }
            public DbSet<MAS_COU_Quizz> Quizzes { get; set; }
        }
    """).strip()
    specs = list(extract("MAS.Data/MAS_DbContext.cs", src))
    tables = _by_kind(specs, "db_table")
    table_names = {t["name"] for t in tables}
    assert "MAS_QUI_Attendance" in table_names
    assert "MAS_COU_Quizz" in table_names
    for t in tables:
        assert t["attrs"]["orm"] == "ef"
        assert t["attrs"]["context"] == "MAS_DbContext"


def test_csharp_multiline_class_inheritance():
    """Real-world DataContext from Example v1API is declared with
    the base-list on a SEPARATE LINE — the extractor must still
    parse the class + base + emit one db_table per DbSet inside.

    Regression: pre-fix, the class regex terminated on the newline
    after the class name, never reached the base list, so DbContext
    inheritance went undetected and zero tables were emitted from
    the entire prod codebase."""
    from atlas.extractors.csharp import extract

    src = textwrap.dedent("""
        namespace MAS.Data
        {
            public class DataContext
                : IdentityDbContext<MAS_DEF_User>
            {
                public DbSet<MAS_QUI_Attendance> Attendances { get; set; }
                public DbSet<MAS_NOT_Notification> Notifications { get; set; }
            }
        }
    """).strip()
    specs = list(extract("MAS.Data/Data/DataContext.cs", src))

    classes = _by_kind(specs, "class")
    ctx = next((c for c in classes if c["name"] == "DataContext"), None)
    assert ctx is not None, "multi-line class declaration must still be detected"
    assert any("IdentityDbContext" in b for b in ctx["attrs"]["bases"]), (
        "multi-line base must be captured"
    )

    tables = _by_kind(specs, "db_table")
    names = {t["name"] for t in tables}
    assert "MAS_QUI_Attendance" in names
    assert "MAS_NOT_Notification" in names


def test_csharp_http_endpoint_with_route_prefix():
    from atlas.extractors.csharp import extract

    src = textwrap.dedent("""
        [Route("api/v1/reports")]
        public class ReportsController : ControllerBase
        {
            [HttpGet("learners/{id}")]
            public IActionResult GetLearners(int id)
            {
                return Ok();
            }

            [HttpPost("learners")]
            public IActionResult CreateLearner()
            {
                return Ok();
            }
        }
    """).strip()
    specs = list(extract("Controllers/ReportsController.cs", src))
    eps = _by_kind(specs, "endpoint")
    names = {e["name"] for e in eps}
    # Verify the controller-level [Route] prefix is composed with the
    # action-level [HttpGet/Post] path.
    assert "GET api/v1/reports/learners/{id}" in names
    assert "POST api/v1/reports/learners" in names

    get_ep = next(e for e in eps if e["name"] == "GET api/v1/reports/learners/{id}")
    assert get_ep["attrs"]["controller"] == "ReportsController"
    assert get_ep["attrs"]["handler"] == "GetLearners"


def test_csharp_extractor_handles_empty_source():
    from atlas.extractors.csharp import extract
    assert list(extract("empty.cs", "")) == []
    assert list(extract("ws.cs", "   \n  ")) == []


# ─────────────────────────────────────────────────────────────────────
# TypeScript extractor (Phase 8) — Angular / NestJS / Express / TypeORM
# ─────────────────────────────────────────────────────────────────────


def test_typescript_class_with_extends_and_implements():
    from atlas.extractors.typescript import extract
    src = textwrap.dedent("""
        export class HomeComponent extends BaseComponent implements OnInit, AfterViewInit {
            constructor() { super(); }
        }
    """).strip()
    specs = list(extract("home.component.ts", src))
    classes = _by_kind(specs, "class")
    assert len(classes) == 1
    c = classes[0]
    assert c["name"] == "HomeComponent"
    assert "BaseComponent" in c["attrs"]["extends"]
    assert "OnInit" in c["attrs"]["implements"]
    assert "AfterViewInit" in c["attrs"]["implements"]


def test_typescript_express_routes():
    from atlas.extractors.typescript import extract
    src = textwrap.dedent("""
        const app = express();
        app.get('/users', (req, res) => res.json([]));
        app.post('/users', (req, res) => res.status(201).end());
        router.put('/users/:id', updateHandler);
    """).strip()
    specs = list(extract("server.ts", src))
    eps = _by_kind(specs, "endpoint")
    names = {e["name"] for e in eps}
    assert "GET /users" in names
    assert "POST /users" in names
    assert "PUT /users/:id" in names


def test_typescript_nestjs_controller_with_prefix():
    from atlas.extractors.typescript import extract
    src = textwrap.dedent("""
        @Controller('reports')
        export class ReportsController {
            @Get('learners/:id')
            getLearners(@Param('id') id: number) {}

            @Post('learners')
            createLearner() {}
        }
    """).strip()
    specs = list(extract("reports.controller.ts", src))
    eps = _by_kind(specs, "endpoint")
    names = {e["name"] for e in eps}
    assert "GET reports/learners/:id" in names
    assert "POST reports/learners" in names


def test_typescript_typeorm_entity():
    from atlas.extractors.typescript import extract
    src = textwrap.dedent("""
        @Entity('users')
        export class User {
            @PrimaryGeneratedColumn() id: number;
            @Column() name: string;
        }
    """).strip()
    specs = list(extract("user.entity.ts", src))
    tables = _by_kind(specs, "db_table")
    assert len(tables) == 1
    assert tables[0]["name"] == "users"
    assert tables[0]["attrs"]["orm"] == "typeorm"
    assert tables[0]["attrs"]["class"] == "User"


def test_typescript_angular_routing():
    from atlas.extractors.typescript import extract
    src = textwrap.dedent("""
        const routes: Routes = [
            { path: 'home', component: HomeComponent },
            { path: 'reports', component: ReportsComponent },
        ];
    """).strip()
    specs = list(extract("app-routing.module.ts", src))
    routes = _by_kind(specs, "route")
    paths = {r["attrs"]["path"] for r in routes}
    assert "home" in paths
    assert "reports" in paths


def test_typescript_function_styles():
    from atlas.extractors.typescript import extract
    src = textwrap.dedent("""
        export function handleRequest(req: Request) { return req; }
        export const handleArrow = async (x: number) => x * 2;
    """).strip()
    specs = list(extract("util.ts", src))
    fns = _by_kind(specs, "function")
    names = {f["name"] for f in fns}
    assert "handleRequest" in names
    assert "handleArrow" in names


def test_typescript_extractor_handles_empty_and_minified():
    from atlas.extractors import _extract_one
    assert list(_extract_one("empty.ts", "")) == []
    # .d.ts files should be skipped at dispatcher level
    assert list(_extract_one("types.d.ts", "export interface X { x: number; }")) == []
    # .min.js should be skipped
    assert list(_extract_one("bundle.min.js", "var a=1;function b(){return a}")) == []
