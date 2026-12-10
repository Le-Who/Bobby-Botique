"""
Database schema validation — verifies all expected tables exist after migrations.

Previously this module held CREATE TABLE IF NOT EXISTS statements, but all DDL
is now managed exclusively via SQL migration files in scripts/migrations/.
This module runs on startup to catch drift between expected and actual schema.
"""

import logging

EXPECTED_TABLES = frozenset(
    {
        "users",
        "chats",
        "roles",
        "user_roles",
        "conversations",
        "conversation_messages",
        "api_keys",
        "key_usage",
        "metrics",
        "traffic_daily",
        "traffic_accounting_epoch",
        "crocodile_daily_days",
        "crocodile_daily_puzzles",
        "crocodile_daily_preferences",
        "crocodile_daily_results",
        "crocodile_daily_result_messages",
        "crocodile_daily_prompt_messages",
        "crocodile_player_activity",
        "daily_2048_puzzles",
        "daily_2048_prompt_messages",
        "daily_2048_results",
        "daily_trivia_puzzles",
        "daily_trivia_facts",
        "daily_trivia_question_variants",
        "daily_trivia_puzzle_revisions",
        "daily_trivia_question_occurrences",
        "daily_trivia_results",
        "daily_trivia_super_results",
        "daily_trivia_prompt_messages",
        "daily_trivia_preferences",
        "daily_trivia_used_keys",
        "error_logs",
        "tarot_daily_readings",
        "tarot_daily_generation",
        "broadcast_journal_coverage",
        "broadcast_batches",
        "broadcast_recipients",
        "broadcast_delivery_attempts",
        "scheduled_deliveries",
        "scheduled_delivery_attempts",
        "tavily_api_keys",
        "tavily_key_usage",
        "openrouter_api_keys",
        "openrouter_key_usage",
        "key_model_status",
        "user_documents",
        "user_state",
        "feedback",
        "horoscope_subscriptions",
        "inline_boards",
        "natal_reports",
        "tarot_daily_subscriptions",
        "user_achievements",
        "user_metrics",
        "model_configuration",
        "active_chat_messages",
        "long_term_memory",
        "group_chats",
        "group_members",
        "group_messages",
        "memory_nodes",
        "memory_edges",
        "memory_edge_sources",
        "memory_node_sources",
        "memory_derivation_sources",
        "private_data_leases",
        "brief_subscriptions",
        "conversation_branches",
        "user_reminders",
        "schema_migrations",
        "global_settings",
    }
)

EXPECTED_COLUMNS = {
    "conversations": frozenset({"role_snapshot"}),
    "broadcast_batches": frozenset({"batch_id", "operation_id", "task_id", "mode", "state", "unknown_delivery"}),
    "broadcast_recipients": frozenset({"batch_id", "recipient_id", "privacy_epoch", "state", "owner_token"}),
    "broadcast_delivery_attempts": frozenset({"attempt_id", "batch_id", "operation_id", "outcome", "message_id"}),
    "scheduled_deliveries": frozenset(
        {
            "delivery_id",
            "kind",
            "source_id",
            "source_revision",
            "slot_date",
            "user_id",
            "privacy_epoch",
            "owner_token",
            "state",
            "expires_at",
            "retryable",
            "retry_at",
        }
    ),
    "scheduled_delivery_attempts": frozenset(
        {"attempt_id", "delivery_id", "owner_token", "sequence", "outcome", "message_id"}
    ),
    "brief_subscriptions": frozenset({"id", "user_id", "is_active", "delivery_revision"}),
    "user_reminders": frozenset({"id", "user_id", "is_delivered", "delivery_attempted"}),
    "tarot_daily_generation": frozenset({"reading_date", "language", "revision", "token", "updated_at"}),
    "crocodile_daily_puzzles": frozenset({"puzzle_date", "difficulty", "content_revision", "generation_token"}),
    "daily_2048_puzzles": frozenset({"puzzle_date", "revision"}),
    "traffic_daily": frozenset({"metric_date", "source_id", "api_attempts"}),
    "traffic_accounting_epoch": frozenset({"singleton", "started_at"}),
    "crocodile_daily_preferences": frozenset({"user_id", "daily_game"}),
    "chats": frozenset(
        {
            "user_id",
            "model",
            "token_count",
            "search_enabled",
            "system_prompt",
            "context_summary",
            "thinking_level",
            "ltm_enabled",
            "memory_epoch",
            "private_data_blocked",
            "branch_id",
            "temperature",
            "voice_id",
            "tts_temperature",
            "live_voice_name",
            "live_thinking_level",
            "live_connection_mode",
        }
    ),
}


class SchemaValidationError(RuntimeError):
    """Raised when the migrated public schema is incomplete or unreadable."""


async def validate_schema(db_query):
    """Validate that all expected application tables exist.

    Table creation is handled by SQL migration files.  This function only
    checks that every table the code depends on is present, and logs
    raises if any are missing so the process cannot start on partial DDL.
    """
    try:
        rows = await db_query("SELECT tablename FROM pg_tables WHERE schemaname = 'public'")
        existing = {row["tablename"] for row in rows}
        missing = EXPECTED_TABLES - existing

        if missing:
            missing_tables = ", ".join(sorted(missing))
            raise SchemaValidationError(
                f"Schema validation failed: {len(missing)} expected table(s) missing "
                f"from public schema: {missing_tables}"
            )

        column_rows = await db_query(
            """
            SELECT table_name, column_name
            FROM information_schema.columns
            WHERE table_schema = 'public'
              AND table_name = ANY($1::text[])
            """,
            (list(EXPECTED_COLUMNS),),
        )
        existing_columns: dict[str, set[str]] = {table: set() for table in EXPECTED_COLUMNS}
        for row in column_rows:
            existing_columns[row["table_name"]].add(row["column_name"])

        missing_columns = {
            table: expected - existing_columns[table]
            for table, expected in EXPECTED_COLUMNS.items()
            if expected - existing_columns[table]
        }
        if missing_columns:
            details = "; ".join(
                f"{table}: {', '.join(sorted(columns))}" for table, columns in sorted(missing_columns.items())
            )
            raise SchemaValidationError(f"Schema validation failed: required column(s) missing: {details}")

        logging.info(
            "Schema validation passed: all %d expected tables and critical columns present.",
            len(EXPECTED_TABLES),
        )
    except SchemaValidationError:
        raise
    except Exception as e:
        raise SchemaValidationError(f"Schema validation query failed: {e}") from e


create_tables = validate_schema
