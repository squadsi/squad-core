# FastAPI / Python best practices

For Django, see `python-django.md`. This file covers FastAPI projects.

## Project structure

- **Routers**: `app/routers/<domain>.py` — one router per domain. Mount in `main.py` via `app.include_router(...)`.
- **Models** (Pydantic): `app/models/<domain>.py` — request/response shapes. Suffix `In` for input (`UserIn`), `Out` for output (`UserOut`), no suffix for full entity.
- **Schemas / DB**: `app/db/models.py` (SQLAlchemy ORM) — separate from Pydantic models.
- **Services / business logic**: `app/services/<domain>.py` — pure functions or classes, no FastAPI types.
- **Dependencies**: `app/deps.py` — DB session, auth, current user, etc. Reused via `Depends(...)`.
- **Configuration**: `app/config.py` — Pydantic `BaseSettings` reading from env vars.
- **Tests**: `tests/<test_domain>.py` mirroring the source layout.

## Naming

- **Files**: snake_case (`user_service.py`).
- **Classes**: PascalCase (`UserService`, `UserOut`).
- **Functions / variables**: snake_case (`get_user`, `current_user`).
- **Constants**: SCREAMING_SNAKE_CASE (`MAX_PAGE_SIZE = 100`).
- **Async functions**: no required prefix/suffix — Python infers from `async def`.

## Async / await

- **`async def`** for every endpoint that does I/O (DB, HTTP, file). FastAPI handles sync endpoints fine but threadpool-dispatches them, costing perf.
- **Async DB**: SQLAlchemy 2.0+ with `async_engine` + `AsyncSession`. Or asyncpg / Tortoise / SQLModel — match the project's existing setup.
- **Never** `time.sleep` in async code — use `asyncio.sleep`. `requests` is sync — use `httpx.AsyncClient` instead.

## Dependency injection

- **`Depends`** for everything: DB sessions, auth, query parsers, feature flags. Never instantiate dependencies inside endpoints.
- **Per-request scope**: each request gets fresh dependencies (DB session per request, not per app).
- **Auth**: a single `get_current_user` dependency that raises `HTTPException(401)` on failure. Reuse everywhere.

## Pydantic

- **`BaseModel`** for every request and response shape. Never raw `dict` from an endpoint.
- **Field validators**: `@field_validator` (Pydantic v2) — NOT `@validator` (deprecated v1 style).
- **`model_config = ConfigDict(...)`** for v2 settings — not the old class-based `Config:`.
- **Optional fields**: `field: str | None = None` (PEP 604, Python 3.10+) — not `Optional[str]`.

## Database

- **Migrations** with Alembic — `alembic revision --autogenerate -m "..."` then review the generated file before merging.
- **Connection per request**, not per app: `Depends(get_db)` yields a session that's closed after the request.
- **Eager loading**: `selectinload` / `joinedload` when you know you'll access the relation. Lazy-loading in async code is a footgun.
- **Raw SQL** only for queries the ORM can't express; even then prefer `text()` with bound parameters, never f-string interpolation (SQL injection).

## Testing

- **`pytest`** + **`pytest-asyncio`** for async tests. Mark tests with `@pytest.mark.asyncio` (or auto-mode in `pytest.ini`).
- **`TestClient`** (FastAPI's wrapper around httpx) for endpoint integration tests.
- **DB tests**: SQLite in-memory for fast tests, or a Postgres test container for real-DB-fidelity. Match what the project does.
- **Fixtures** in `conftest.py` — DB session, test client, factory-boy / pydantic-factory for sample data.

## Logging & errors

- **`logging.getLogger(__name__)`** at module top — never `print` for diagnostics.
- **Structured logs** — JSON formatter in production. Include request ID, user ID, latency.
- **HTTPException** for client-visible errors (4xx). Internal errors propagate to a global exception handler that returns `500 Internal Server Error` with a tracking ID.
- **Don't catch `Exception`** broadly — let unexpected errors surface to the global handler.

## Security

- **Secrets via environment variables** — `pydantic.BaseSettings` reads them. Never commit secrets.
- **CORS**: explicit `allow_origins=[...]` list, not `["*"]`, for any non-public API.
- **Rate limiting** at the gateway layer (nginx, API Gateway) or via `slowapi` middleware.
- **Pydantic validation** is your input firewall — validate at the request boundary, never trust client input downstream.

## Common pitfalls — DO NOT do these

- ❌ `def` on an endpoint that does async I/O — block the event loop.
- ❌ `requests.get(...)` in async code — use `httpx.AsyncClient`.
- ❌ Returning ORM entities directly — Pydantic-serialize them through a response model.
- ❌ `@validator` (v1 syntax) in a Pydantic v2 project — silently broken or deprecation-warning-spammy.
- ❌ Catching `Exception` to log-and-swallow — masks real bugs.
- ❌ Lazy-loading SQLAlchemy relations in async code — `MissingGreenlet` error or session-detached error.
- ❌ Storing connection strings in `config.py` — use env vars + Pydantic Settings.
- ❌ Long-running tasks in endpoints — use Celery / RQ / BackgroundTasks, return 202 immediately.
