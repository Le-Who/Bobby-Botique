"""Connection ownership shared by isolated PostgreSQL test fixtures."""

import asyncio
import hashlib
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import asyncpg
import pytest


@asynccontextmanager
async def transactional_connection(
    database_url: str, *, isolation: str | None = None
) -> AsyncIterator[asyncpg.Connection]:
    connection = await asyncpg.connect(database_url, statement_cache_size=0)
    try:
        await connection.set_type_codec("jsonb", encoder=json.dumps, decoder=json.loads, schema="pg_catalog")
        transaction = connection.transaction(isolation=isolation) if isolation else connection.transaction()
        await transaction.start()
        try:
            yield connection
        finally:
            await asyncio.wait_for(transaction.rollback(), timeout=5.0)
    finally:
        await connection.close(timeout=5.0)


TEST_USER_ID = 999999


@pytest.fixture
def test_user_id():
    return TEST_USER_ID


@pytest.fixture
async def db_conn(test_db_url):
    async with transactional_connection(test_db_url) as conn:
        yield conn


def bind_transactional_pool(db_conn, monkeypatch):
    from app.database import db_manager

    class TransactionalPool:
        _closed = False

        @asynccontextmanager
        async def acquire(self, *, timeout=None):
            yield db_conn

        async def close(self):
            pass

    monkeypatch.setattr(db_manager, "pool", TransactionalPool())


@pytest.fixture
async def db_conn_with_user(db_conn):
    await db_conn.execute("INSERT INTO users (user_id, is_authorized) VALUES ($1, $2)", TEST_USER_ID, 1)
    return db_conn


@pytest.fixture
async def db_conn_with_key(db_conn_with_user):
    test_key = "test-gemini-key-12345"
    key_hash = hashlib.sha256(test_key.encode("utf-8")).hexdigest()
    await db_conn_with_user.execute("INSERT INTO api_keys (api_key, key_hash) VALUES ($1, $2)", test_key, key_hash)
    return db_conn_with_user, key_hash
