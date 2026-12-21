"""tests/db_safety.py - keep the test suite away from real databases.

Imported by tests/conftest.py before any test module is collected. A
DATABASE_URL whose database name does not end in `_test` (e.g. a dev or prod
DB in a developer's shell) is REMOVED from the environment, so every
DB-backed test skips instead of running INSERT/DELETE against it. CI's
integration job uses `squadcode_test` and keeps working.
"""
from __future__ import annotations

import os
from urllib.parse import unquote, urlsplit

TEST_DB_SUFFIX = "_test"


def database_name(url: str | None) -> str:
    """Database name from a postgres URL ('' when absent/unparsable)."""
    if not url:
        return ""
    try:
        path = urlsplit(url).path or ""
    except ValueError:
        return ""
    return unquote(path.lstrip("/").split("/", 1)[0])


def is_test_database_url(url: str | None) -> bool:
    name = database_name(url)
    return bool(name) and name.endswith(TEST_DB_SUFFIX)


# Env vars that point DB-backed tests at a database.
GUARDED_DSN_VARS = ("DATABASE_URL", "SQ_TEST_PG_DSN")


def enforce_test_database(environ=os.environ) -> str | None:
    """Remove every guarded DSN that is not a *_test database from `environ`
    (so module-level skipifs see it as unset). Returns the usable
    DATABASE_URL, or None."""
    for name in GUARDED_DSN_VARS:
        url = environ.get(name)
        if url and not is_test_database_url(url):
            environ.pop(name, None)
    return environ.get("DATABASE_URL") or None
