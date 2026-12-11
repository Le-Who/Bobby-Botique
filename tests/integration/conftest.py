"""Integration fixtures for an explicitly isolated, migrated PostgreSQL target.

Uses TEST_DATABASE_URL from the environment or local test configuration.
The connection fixture owns a transaction and rolls it back on exit.
"""

import os

import pytest
from dotenv import dotenv_values

from tests.database_fixtures import (
    TEST_USER_ID,
    bind_transactional_pool,
    db_conn,
    db_conn_with_key,
    db_conn_with_user,
    test_user_id,
)
from tests.database_safety import database_identity as _database_identity
from tests.database_safety import database_target_is_forbidden as _database_target_is_forbidden

__all__ = ["db_conn", "db_conn_with_user", "db_conn_with_key", "test_user_id"]

_ENV_PATH = os.path.join(os.path.dirname(__file__), "..", "..", ".env")
_FILE_ENV = dotenv_values(_ENV_PATH)
TEST_DATABASE_URL = os.getenv("TEST_DATABASE_URL") or _FILE_ENV.get("TEST_DATABASE_URL")
_PRODUCTION_DATABASE_URL = os.getenv("GEMAIBOT_TEST_ORIGINAL_DATABASE_URL") or _FILE_ENV.get("DATABASE_URL")


if _database_target_is_forbidden(TEST_DATABASE_URL, _PRODUCTION_DATABASE_URL):
    raise RuntimeError("Unsafe database target: use an explicit disposable test database with a distinct name")


def pytest_collection_modifyitems(config, items):
    """Skip integration tests if TEST_DATABASE_URL is not set."""
    if TEST_DATABASE_URL:
        return
    skip_marker = pytest.mark.skip(reason="TEST_DATABASE_URL not set")
    for item in items:
        if item.get_closest_marker("integration") is not None:
            item.add_marker(skip_marker)


@pytest.fixture(scope="session")
def test_db_url():
    """Return the test database URL or skip."""
    if not TEST_DATABASE_URL:
        pytest.skip("TEST_DATABASE_URL not set")
    return TEST_DATABASE_URL


@pytest.fixture(autouse=True)
def force_test_db_conn(db_conn, monkeypatch):
    bind_transactional_pool(db_conn, monkeypatch)


@pytest.fixture
async def db_conn_with_metrics(db_conn_with_user):
    """Provide a DB connection with a pre-inserted user_metrics row for today.

    Useful for testing stats queries that need existing metric data.
    """
    await db_conn_with_user.execute(
        """INSERT INTO user_metrics (user_id, metric_date, request_count, model_usage)
           VALUES ($1, (CURRENT_TIMESTAMP AT TIME ZONE 'Europe/Kyiv')::date, 10, '{"gemini-2.5-flash": 7, "gemini-3.1-flash-lite": 3}'::jsonb)""",
        TEST_USER_ID,
    )
    return db_conn_with_user
