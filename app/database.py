import asyncio
import contextlib
import hashlib
import logging
import time
import uuid
from dataclasses import dataclass, field
from typing import Any

import asyncpg
from cachetools import TTLCache

from app.config import settings
from app.errors import (
    ConfigurationError,
    DatabaseConnectionError,
    DatabasePoolError,
    DatabaseRateLimitError,
)
from app.observability.events import emit, record_exception

_background_tasks: set[asyncio.Task[None]] = set()


@dataclass
class ChatState:
    history: list[dict[str, Any]]
    model: str
    token_count: int
    search_enabled: bool
    system_prompt: str | None
    is_deep_dive: bool = False
    deep_dive_thread_id: str | None = None
    context_summary: str | None = None
    thinking_level: str | None = None
    ltm_enabled: bool = True
    memory_epoch: int = 0
    private_data_blocked: bool = False
    branch_id: int | None = None
    temperature: float | None = None
    voice_id: str | None = None
    tts_temperature: float | None = None
    live_voice_name: str | None = None
    live_thinking_level: str | None = None
    live_connection_mode: str | None = None
    _original_length: int = 0
    _has_persisted_chat: bool = True
    _history_owner_id: int | None = None
    _history_tail_id: int | None = None
    _default_model_pending: bool = False
    _legacy_chat_origin: bool = False
    _metadata_origin: tuple[int, int] | None = field(default=None, init=False, repr=False, compare=False)


class DatabaseManager:
    _instance = None

    pool: Any
    _active_keys_cache: Any
    _user_auth_cache: Any
    _model_config_cache: Any
    _active_chats_cache: Any
    _monitor_task: Any

    def __new__(cls):
        if cls._instance is None:
            cls._instance = super().__new__(cls)
            cls._instance._initialized = False
        return cls._instance

    def __init__(self):
        if self._initialized:
            return
        self._initialized = True
        self.pool = None
        self._pool_lock = asyncio.Lock()
        self._close_epoch = 0
        self._opening: asyncio.Task[Any] | None = None

        self._active_keys_cache = TTLCache(maxsize=100, ttl=300)
        self._user_auth_cache = TTLCache(maxsize=1000, ttl=300)
        self._model_config_cache = TTLCache(maxsize=50, ttl=3600)

        self._monitor_task = None

    def _is_pool_closed(self) -> bool:
        """Check if the connection pool is closed, wrapping asyncpg internals."""
        try:
            return self.pool._closed
        except AttributeError:
            return True

    @property
    def is_connected(self):
        return bool(self.pool and not self._is_pool_closed())

    async def create_pool(self):
        return await self._connect(replace=False)

    async def _connect(self, *, replace: bool):
        epoch = self._close_epoch
        previous = self.pool
        pending = self._opening
        if pending is not None:
            await asyncio.wait((pending,))
            if epoch != self._close_epoch:
                raise DatabasePoolError("Database closed while waiting to open a pool")
            if not pending.cancelled():
                return pending.result()
        async with self._pool_lock:
            if epoch != self._close_epoch:
                raise DatabasePoolError("Database closed while waiting to open a pool")
            if self.is_connected and (not replace or self.pool is not previous):
                return self.pool
            self._opening = asyncio.create_task(self._open_pool())
            try:
                return await self._opening
            finally:
                self._opening = None

    async def _open_pool(self):
        """Создает пул соединений с базой данных"""
        import os

        if self.pool is not None:
            await self._close_pool()
        pool_min = int(os.getenv("DB_POOL_MIN_SIZE", "2"))
        pool_max = int(os.getenv("DB_POOL_MAX_SIZE", "10"))

        try:

            async def _init_connection(conn):
                """Apply session-level settings to every new connection."""
                from app.utils.json_compat import json as _json

                await conn.execute(
                    "SET statement_timeout = '60s'; "
                    "SET idle_in_transaction_session_timeout = '30s'; "
                    "SET lock_timeout = '30s';"
                )
                await conn.set_type_codec(
                    "jsonb",
                    encoder=_json.dumps,
                    decoder=_json.loads,
                    schema="pg_catalog",
                )

            self.pool = await asyncpg.create_pool(
                dsn=settings.DATABASE_URL,
                min_size=pool_min,
                max_size=pool_max,
                max_inactive_connection_lifetime=300,
                command_timeout=30,
                init=_init_connection,
                statement_cache_size=0,
                server_settings={
                    "application_name": "gemaibotv2",
                    "tcp_keepalives_idle": "30",
                    "tcp_keepalives_interval": "10",
                    "tcp_keepalives_count": "5",
                    "jit": "off",
                },
            )

            if self.pool and not self.pool._closed:
                logging.info(
                    "Database pool created: min=%d, max=%d, idle_eviction=300s",
                    pool_min,
                    pool_max,
                )
                self._monitor_task = self._start_background_task(
                    self._monitor_task,
                    self.monitor_connection_pool,
                    "database pool monitor",
                )
                logging.info("Database pool monitoring started")
                return self.pool
        except Exception as e:
            if "rate limit" in str(e).lower() or "quota" in str(e).lower():
                logging.critical("Supabase.com rate limit exceeded. Please upgrade your plan or wait for quota reset.")
                raise DatabaseRateLimitError(f"Database rate limit exceeded: {e}") from e
            elif "connection" in str(e).lower() or "timeout" in str(e).lower():
                logging.warning("Database connection issue: %s. This might be temporary.", e)
                raise DatabaseConnectionError(f"Database connection failed: {e}") from e
            else:
                logging.error("Unexpected database error: %s", e)
                raise DatabasePoolError(f"Database initialization failed: {e}") from e

    async def close(self):
        async with self._pool_lock:
            await self._close_pool()
            self._close_epoch += 1

    async def _close_pool(self):
        await self._cancel_background_task("_monitor_task")

        if self.pool:
            await self.pool.close()
            self.pool = None
            logging.info("Database pool closed")

    async def reconnect(self):
        await self._connect(replace=True)
        return self.is_connected

    def _start_background_task(self, task_ref, coro_factory, task_name: str):
        """Запускает фоновую задачу с защитой от повторного старта."""
        from app.utils.background_tasks import start_background_task

        return start_background_task(task_ref, coro_factory, task_name)

    async def _cancel_background_task(self, attr_name: str):
        """Отменяет и ожидает завершение фоновой задачи по имени атрибута."""
        from app.utils.background_tasks import cancel_background_task

        await cancel_background_task(self, attr_name)

    async def monitor_connection_pool(self):
        while True:
            try:
                if not self.pool or self._is_pool_closed():
                    logging.info("Pool is closed or invalid, stopping monitoring")
                    break

                pool_stats = {}
                utilization = 0.0
                try:
                    pool_stats["min_size"] = self.pool.get_min_size()
                    pool_stats["max_size"] = self.pool.get_max_size()
                    pool_stats["size"] = self.pool.get_size()
                    pool_stats["free_size"] = self.pool.get_idle_size()
                    pool_stats["in_use"] = pool_stats["size"] - pool_stats["free_size"]
                    utilization = (
                        pool_stats["in_use"] / pool_stats["max_size"] * 100 if pool_stats["max_size"] > 0 else 0
                    )
                    pool_stats["utilization"] = utilization
                except AttributeError as e:
                    pool_stats["error"] = str(e)

                logging.debug("Database pool stats: %s", pool_stats)

                if utilization > 80:
                    logging.warning(
                        "Database pool high utilization: %.1f%%",
                        utilization,
                    )

                await asyncio.sleep(30)
            except asyncio.CancelledError:
                break
            except Exception as e:
                logging.warning("Connection pool monitoring error: %s", e)
                await asyncio.sleep(60)

    async def _execute_with_retry(self, operation_name: str, operation, query_str: str, retries: int = 3):
        """Shared retry/reconnect/backoff loop for all pooled database operations.

        Args:
            operation_name: Human-readable name for logging (e.g. "query", "executemany").
            operation: An async callable(connection) -> result that performs the actual DB work.
            query_str: The SQL query (used for timeout error messages).
            retries: Number of retry attempts.
        """
        epoch = self._close_epoch
        last_exception = None
        attempts = 0
        failure_reason = {}
        operation_id = uuid.uuid4().hex
        statement_fingerprint = hashlib.sha256(query_str.encode()).hexdigest()[:16]
        statement_kind = query_str.lstrip().partition(" ")[0].upper()[:16] or "UNKNOWN"
        started_ns = time.monotonic_ns()
        emit(
            "database.operation_started",
            operation=operation_name,
            operation_id=operation_id,
            statement_kind=statement_kind,
            statement_fingerprint=statement_fingerprint,
            max_attempts=retries + 1,
        )
        for attempt in range(retries + 1):
            attempts = attempt + 1
            pool = self.pool
            try:
                if not self.is_connected:
                    pool = await self.create_pool()
                    if not self.is_connected:
                        raise DatabasePoolError("Database pool is closed")

                acquire_started_ns = time.monotonic_ns()
                async with pool.acquire() as connection:
                    pool_wait_ms = (time.monotonic_ns() - acquire_started_ns) / 1_000_000
                    query_started_ns = time.monotonic_ns()
                    result = await asyncio.wait_for(operation(connection), timeout=30.0)
                    query_duration_ms = (time.monotonic_ns() - query_started_ns) / 1_000_000
                emit(
                    "database.operation_finished",
                    operation=operation_name,
                    operation_id=operation_id,
                    outcome="succeeded",
                    attempt=attempt + 1,
                    pool_wait_ms=round(pool_wait_ms, 2),
                    query_duration_ms=round(query_duration_ms, 2),
                    duration_ms=round((time.monotonic_ns() - started_ns) / 1_000_000, 2),
                    row_count=len(result) if isinstance(result, (list, tuple)) else None,
                    statement_kind=statement_kind,
                    statement_fingerprint=statement_fingerprint,
                )
                return result

            except TimeoutError:
                last_exception = TimeoutError(f"Database {operation_name} timed out")
                logging.warning("Database %s timeout (attempt %s)", operation_name, attempt + 1)

            except (asyncpg.InterfaceError, asyncpg.PostgresConnectionError) as e:
                last_exception = e
                logging.warning("Database connection issue (attempt %s): %s", attempt + 1, e)
                if attempt < retries and self.pool is pool and epoch == self._close_epoch:
                    with contextlib.suppress(Exception):
                        await self.reconnect()

            except asyncpg.PostgresError as e:
                last_exception = e
                if "rate limit" in str(e).lower():
                    failure_reason = {"reason_code": "rate_limited"}
                    break
                logging.error("Database %s error (attempt %s): %s", operation_name, attempts, e)

            if attempt < retries and epoch == self._close_epoch:
                emit(
                    "database.retry_scheduled",
                    level="warning",
                    operation=operation_name,
                    operation_id=operation_id,
                    attempt=attempt + 1,
                    next_attempt=attempt + 2,
                    error_type=type(last_exception).__name__,
                    statement_fingerprint=statement_fingerprint,
                )
                await asyncio.sleep(min(2**attempt, 10))
            if epoch != self._close_epoch:
                break

        final_error = last_exception or Exception(f"Database {operation_name} failed")
        error_id = record_exception(
            "database.operation_failed",
            final_error,
            operation=operation_name,
            fields={
                "operation_id": operation_id,
                "attempts": attempts,
                **failure_reason,
                "statement_kind": statement_kind,
                "statement_fingerprint": statement_fingerprint,
            },
        )
        emit(
            "database.operation_finished",
            level="error",
            operation=operation_name,
            operation_id=operation_id,
            outcome="failed",
            error_id=error_id,
            attempts=attempts,
            **failure_reason,
            duration_ms=round((time.monotonic_ns() - started_ns) / 1_000_000, 2),
            statement_kind=statement_kind,
            statement_fingerprint=statement_fingerprint,
        )
        raise final_error

    async def query(
        self,
        query_str: str,
        params: tuple = (),
        retries: int = 3,
        conn=None,
        operation_name: str | None = None,
    ):
        if not isinstance(query_str, str) or not query_str.strip():
            raise ValueError("Query must be a non-empty string")

        if conn:
            try:
                result = await conn.fetch(query_str, *params)
                return [dict(record) for record in result]
            except (asyncpg.PostgresError, asyncpg.InterfaceError) as e:
                logging.error("Error in provided connection query: %s", e, exc_info=True)
                raise e

        async def _do_fetch(connection):
            result = await connection.fetch(query_str, *params)
            return [dict(record) for record in result]

        return await self._execute_with_retry(operation_name or "database.query", _do_fetch, query_str, retries)

    async def execute_many(self, query_str: str, params_list: list[tuple], retries: int = 3, conn=None):
        if not isinstance(query_str, str) or not query_str.strip():
            raise ValueError("Query must be a non-empty string")

        if not params_list:
            return

        if conn:
            try:
                await conn.executemany(query_str, params_list)
                return
            except (asyncpg.PostgresError, asyncpg.InterfaceError) as e:
                logging.error("Error in provided connection executemany: %s", e, exc_info=True)
                raise e

        async def _do_executemany(connection):
            await connection.executemany(query_str, params_list)

        await self._execute_with_retry("executemany", _do_executemany, query_str, retries)


db_manager = DatabaseManager()


async def reconnect_database():
    return await db_manager.reconnect()


async def db_query(
    query: str,
    params: tuple = (),
    retries: int = 3,
    conn=None,
    *,
    operation: str | None = None,
):
    return await db_manager.query(query, params, retries, conn, operation)


async def db_query_for_owner(user_id: int, query: str, params: tuple):
    """Run a retryable owner-only statement with transaction-local row security."""

    async def fetch_owned(conn):
        async with conn.transaction():
            await set_user_context(user_id, False, conn=conn)
            rows = await db_query(query, params, conn=conn)
            await clear_user_context(conn=conn, raise_on_error=True)
            return rows

    return await db_manager._execute_with_retry("database.query", fetch_owned, query)


async def db_execute_many(query: str, params_list: list[tuple], retries: int = 3, conn=None):
    return await db_manager.execute_many(query, params_list, retries, conn)


async def check_database_health():
    if not db_manager.pool:
        return False
    if db_manager._is_pool_closed():
        return False
    try:
        async with db_manager.pool.acquire() as conn:
            await conn.execute("SELECT 1")
            return True
    except Exception:
        return False


def is_database_connected() -> bool:
    """Synchronous database connectivity check for web/status endpoints."""
    return db_manager.is_connected


async def ensure_database_connection():
    pool = db_manager.pool
    epoch = db_manager._close_epoch
    healthy = await check_database_health()
    if epoch != db_manager._close_epoch:
        return False
    if healthy or (db_manager.pool is not pool and db_manager.is_connected):
        return True
    try:
        return await db_manager.reconnect()
    except Exception:
        return False


async def init_db():
    if not settings.DATABASE_URL:
        raise ConfigurationError("DATABASE_URL not set")

    await db_manager.create_pool()
    if not db_manager.pool:
        raise DatabasePoolError("Critical: Failed to create database connection pool")

    await _init_schema()


async def _init_schema():
    """Migrate, validate the final schema, enforce RLS, and seed data."""
    from app.db.migrations import run_migrations
    from app.db.schema import validate_schema
    from app.db.seed import insert_initial_data

    migration_result = await run_migrations(db_query, db_manager)
    if not migration_result.success:
        failed_versions = ", ".join(version for version, _ in migration_result.failed)
        raise DatabasePoolError(
            f"Schema migration failed ({failed_versions or 'unknown'}); refusing to start with an inconsistent schema"
        )

    await validate_schema(db_query)

    await setup_row_level_security()
    await insert_initial_data(db_query, db_execute_many, settings)

    if migration_result.pending_at_start > 0:

        async def _send_migration_alert():

            await asyncio.sleep(15)
            try:
                from app.admin_alerts import AlertSeverity, alert_admin_raw

                msg = (
                    f"🟡 *Schema drift auto-resolved at startup*\n"
                    f"Pending at boot: {migration_result.pending_at_start}\n"
                    f"Applied: `{', '.join(migration_result.applied)}`"
                )
                severity = AlertSeverity.WARNING
                await alert_admin_raw(msg, severity=severity)
            except Exception as _alert_err:
                logging.warning("Migration alert failed (non-critical): %s", _alert_err)

        _task = asyncio.create_task(_send_migration_alert())
        _background_tasks.add(_task)
        _task.add_done_callback(_background_tasks.discard)


from app.db.rls import (  # noqa: F401, E402
    RLS_CONFIG,
    VALID_TABLES,
)
from app.db.rls import (
    create_rls_policies as _create_rls_policies,
)
from app.db.rls import (
    setup_row_level_security as _setup_rls,
)


async def setup_row_level_security():
    """Backward-compatible wrapper."""
    await _setup_rls(db_query)


async def create_rls_policies(table_name: str):
    """Backward-compatible wrapper."""
    await _create_rls_policies(table_name, db_query)


async def set_user_context(user_id: int, is_admin: bool = False, conn=None):
    try:
        await db_query(
            """
            SELECT
                set_config('app.user_id', $1, true),
                set_config('app.is_admin', $2, true)
        """,
            (str(user_id), str(is_admin).lower()),
            conn=conn,
        )
    except (asyncpg.PostgresError, asyncpg.InterfaceError) as e:
        logging.error("Failed to set user context for user %s: %s", user_id, e, exc_info=True)
        raise


async def clear_user_context(conn=None, *, raise_on_error: bool = False):
    try:
        await db_query(
            """
            SELECT
                set_config('app.user_id', '', true),
                set_config('app.is_admin', 'false', true)
        """,
            conn=conn,
        )
    except (asyncpg.PostgresError, asyncpg.InterfaceError) as e:
        logging.warning("Failed to clear user context: %s", e)
        if raise_on_error:
            raise
