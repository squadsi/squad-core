"""W1 small-items #8 - the suite never reads the repo .env and never touches a
non-test database."""
from __future__ import annotations

import os
import pathlib

import pytest

from tests.db_safety import database_name, enforce_test_database, is_test_database_url

pytestmark = pytest.mark.unit


@pytest.mark.parametrize("url,name,ok", [
    ("postgresql://u:p@localhost:5432/squadcode_test", "squadcode_test", True),
    ("postgresql://u:p@db/squadcode_test?sslmode=require", "squadcode_test", True),
    ("postgresql://u:p@prod.rds.amazonaws.com:5432/squadcode", "squadcode", False),
    ("postgresql://u:p@localhost/squadcode_test_copy", "squadcode_test_copy", False),
    ("postgresql://u:p@localhost/", "", False),
    ("postgresql://u:p@localhost", "", False),
    ("", "", False),
    (None, "", False),
])
def test_database_name_and_guard(url, name, ok):
    assert database_name(url) == name
    assert is_test_database_url(url) is ok


def test_non_test_url_is_removed_from_the_environment():
    env = {"DATABASE_URL": "postgresql://u:p@prod/squadcode", "OTHER": "1"}
    assert enforce_test_database(env) is None
    assert "DATABASE_URL" not in env and env["OTHER"] == "1"


def test_throwaway_pg_dsn_is_guarded_too():
    env = {"SQ_TEST_PG_DSN": "postgresql://u:p@prod/squadcode", "DATABASE_URL": "postgresql://h/x_test"}
    assert enforce_test_database(env) == "postgresql://h/x_test"
    assert "SQ_TEST_PG_DSN" not in env


def test_test_url_is_kept():
    env = {"DATABASE_URL": "postgresql://u:p@localhost/squadcode_test"}
    assert enforce_test_database(env) == env["DATABASE_URL"]


def test_running_suite_only_sees_a_test_database():
    # What the DB fixtures use (later tests may set throwaway env values).
    from tests import conftest
    assert conftest.DATABASE_URL is None or is_test_database_url(conftest.DATABASE_URL)


def test_conftest_does_not_load_dotenv():
    src = (pathlib.Path(__file__).parent / "conftest.py").read_text(encoding="utf-8")
    assert '".env"' not in src and "load_dotenv" not in src
