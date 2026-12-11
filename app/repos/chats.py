"""
Chat state management: loading, saving, and history extraction.

Extracted from app/database.py to isolate chat-domain business logic.
The ChatState dataclass remains in app/database.py for backward compatibility
and is re-exported here for convenience.
"""

import logging
from dataclasses import dataclass
from typing import Literal

import asyncpg
from pydantic import ValidationError

from app.config import settings
from app.core.entities import ChatStateRow, UserInfoRow
from app.database import (
    ChatState,
    clear_user_context,
    db_manager,
    db_query,
    reconnect_database,
    set_user_context,
)
from app.errors import DatabaseError
from app.providers.base import is_freetheai_model, is_opencode_model, is_openrouter_model
from app.utils.logging_config import timed_operation


def _extract_message_content(msg: dict) -> str:
    """Extract content string from a message dict that may use 'content' or 'parts' key."""
    if "content" in msg:
        content = msg["content"]
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            return " ".join(str(p) for p in content)
        return str(content)
    if "parts" in msg:
        parts = msg["parts"]
        if isinstance(parts, list):
            return " ".join(str(p.get("text", p)) if isinstance(p, dict) else str(p) for p in parts)
        return str(parts)
    return ""


_CHAT_READ = """
SELECT
    u.is_deep_dive,
    u.deep_dive_thread_id,
    c.model,
    c.token_count,
    c.search_enabled,
    c.system_prompt,
    c.context_summary,
    c.thinking_level,
    c.ltm_enabled,
    c.memory_epoch,
    c.private_data_blocked,
    c.branch_id,
    c.temperature,
    c.voice_id,
    c.tts_temperature,
    c.live_voice_name,
    c.live_thinking_level,
    c.live_connection_mode{history}
FROM public.users u
LEFT JOIN public.chats c ON u.user_id = c.user_id{join}
WHERE u.user_id = $1
"""
_CHAT_METADATA_READ = _CHAT_READ.format(history="", join="")
_FULL_HISTORY = _CHAT_READ.format(
    history=", h.tail_id, COALESCE(h.messages, ARRAY[]::text[]) AS messages{origin}",
    join="""
LEFT JOIN LATERAL (
    SELECT array_agg(ARRAY[role,content] ORDER BY id) AS messages, max(id) AS tail_id
    FROM public.active_chat_messages WHERE user_id = u.user_id AND c.token_count IS NOT NULL
) h ON true""",
)

_CHAT_HISTORY_READ = _FULL_HISTORY.format(origin="")
_DIRECT_RESEARCH_READ = _FULL_HISTORY.format(
    origin=""", CASE WHEN c.user_id IS NULL THEN u.xmin::text END AS first_owner,
    CASE WHEN c.token_count IS NULL THEN (SELECT max(owned.id) FROM (
        SELECT id FROM public.active_chat_messages WHERE user_id=u.user_id OFFSET 0
    ) owned) END AS hidden_tail"""
)


@dataclass(frozen=True, slots=True)
class PhotoAppendOrigin:
    """One private photo, its model settings and the owner's historical append boundary."""

    owner_id: int
    observed_epoch: int | None
    branch_id: int | None
    _history_tail_id: int | None
    _legacy_chat_origin: bool
    _default_model_pending: bool
    model: str
    thinking_level: str | None
    is_deep_dive: bool
    ltm_enabled: bool
    private_data_blocked: bool


_PHOTO_ORIGIN = """
SELECT u.user_id, u.is_deep_dive, c.memory_epoch, c.token_count IS NULL AS legacy,
       c.model, c.thinking_level, c.branch_id, c.ltm_enabled, c.private_data_blocked,
       CASE WHEN c.token_count IS NOT NULL THEN (
           SELECT max(owned.id) FROM (
               SELECT id FROM public.active_chat_messages WHERE user_id=u.user_id OFFSET 0
           ) owned
       ) END AS tail_id
FROM public.users u LEFT JOIN public.chats c ON c.user_id=u.user_id
WHERE u.user_id=$1
"""


@timed_operation("get_photo_append_origin")
async def get_photo_append_origin(user_id: int) -> PhotoAppendOrigin | None:
    if not db_manager.is_connected:
        await reconnect_database()
    async with db_manager.pool.acquire() as conn, conn.transaction():
        await set_user_context(user_id, False, conn=conn)
        try:
            rows = await db_query(_PHOTO_ORIGIN, (user_id,), conn=conn)
            if not rows:
                return None
            row = rows[0]
            legacy = row["legacy"]
            model = None if legacy else row["model"]
            return PhotoAppendOrigin(
                owner_id=row["user_id"],
                observed_epoch=row["memory_epoch"],
                branch_id=None if legacy else row["branch_id"],
                _history_tail_id=row["tail_id"],
                _legacy_chat_origin=legacy,
                _default_model_pending=not model,
                model=model or _default_model(),
                thinking_level=None if legacy else row["thinking_level"],
                is_deep_dive=bool(row["is_deep_dive"]),
                ltm_enabled=True if legacy else bool(row["ltm_enabled"]),
                private_data_blocked=bool(row["private_data_blocked"]),
            )
        finally:
            await clear_user_context(conn=conn)


@dataclass
class DirectResearchState(ChatState):
    """Full snapshot for one actual private ?? message; only append its new exchange."""

    first_owner: str | None = None
    observed_branch: int | None = None


@dataclass
class SharedTurnState(ChatState):
    """A transient, room-bound regular request. Never save it as the owner's DM."""

    audience: tuple[int | None, int | None] | None = None
    participant_id: int | None = None


async def get_shared_turn_state(user_id: int, audience: tuple[int | None, int | None]) -> SharedTurnState:
    """Read generation and presentation preferences, never personal conversation content."""
    if not db_manager.is_connected:
        await reconnect_database()
    async with db_manager.pool.acquire() as conn, conn.transaction():
        await set_user_context(user_id, False, conn=conn)
        row = await conn.fetchrow(
            """SELECT c.model, c.thinking_level, c.voice_id, c.tts_temperature,
                      c.memory_epoch, c.private_data_blocked
               FROM public.users u LEFT JOIN public.chats c USING (user_id)
               WHERE u.user_id=$1""",
            user_id,
        )
        await clear_user_context(conn=conn, raise_on_error=True)
    prefs = dict(row) if row else {}
    epoch = prefs.get("memory_epoch")
    return SharedTurnState(
        history=[],
        token_count=0,
        search_enabled=False,
        system_prompt=None,
        ltm_enabled=False,
        model=prefs.get("model") or _default_model(),
        thinking_level=prefs.get("thinking_level"),
        voice_id=prefs.get("voice_id"),
        tts_temperature=prefs.get("tts_temperature"),
        memory_epoch=epoch or 0,
        private_data_blocked=row is None or bool(prefs.get("private_data_blocked")),
        _has_persisted_chat=epoch is not None,
        audience=audience,
        participant_id=user_id,
    )


@timed_operation("get_user_chat")
async def get_user_chat(
    user_id: int, *, include_history: bool = True, direct_research: bool = False
) -> ChatState | None:
    """Load a chat snapshot, omitting history only for metadata-only operations."""
    if direct_research and not include_history:
        raise ValueError("A direct research snapshot requires its real history origin")
    state_type = DirectResearchState if direct_research else ChatState
    if not db_manager.is_connected:
        await reconnect_database()

    async with db_manager.pool.acquire() as conn, conn.transaction():
        await set_user_context(user_id, False, conn=conn)
        try:
            query = _CHAT_HISTORY_READ if include_history else _CHAT_METADATA_READ
            if direct_research:
                query = _DIRECT_RESEARCH_READ
            result = await db_query(query, (user_id,), conn=conn)

            if not result:
                return None if direct_research else _default_chat_state()

            row = result[0]
            row_dict = dict(row)

            has_chat = row_dict.get("token_count") is not None

            if not has_chat:
                chat_state = _default_chat_state(state_type)
            else:
                history = [{"role": role, "parts": [content]} for role, content in row_dict.get("messages") or ()]
                try:
                    validated = ChatStateRow.model_validate(row_dict)
                except ValidationError as ve:
                    logging.warning(
                        "ChatStateRow validation failed for user %s; using stored field values: %s", user_id, ve
                    )
                    validated = ChatStateRow.model_construct(**row_dict)
                fields = dict(validated)
                fields["model"] = fields["model"] or _default_model()
                chat_state = state_type(history=history, **fields)

            try:
                u = UserInfoRow.model_validate(row_dict)
                chat_state.is_deep_dive = u.is_deep_dive
                chat_state.deep_dive_thread_id = u.deep_dive_thread_id
            except ValidationError:
                chat_state.is_deep_dive = bool(row_dict.get("is_deep_dive", False))
                chat_state.deep_dive_thread_id = row_dict.get("deep_dive_thread_id")

            chat_state._original_length = len(chat_state.history)
            chat_state._has_persisted_chat = has_chat
            if isinstance(chat_state, DirectResearchState):
                chat_state._has_persisted_chat = row_dict["memory_epoch"] is not None
                chat_state.memory_epoch = row_dict["memory_epoch"] or 0
                chat_state.first_owner = row_dict["first_owner"]
                chat_state.observed_branch = row_dict["branch_id"]
            if include_history:
                chat_state._history_owner_id = user_id
                chat_state._history_tail_id = row_dict.get(
                    "hidden_tail" if direct_research and not has_chat else "tail_id"
                )
                chat_state._default_model_pending = not has_chat or not row_dict.get("model")
                chat_state._legacy_chat_origin = not has_chat

            return chat_state
        finally:
            await clear_user_context(conn=conn)


@timed_operation("append_chat_exchange")
async def append_chat_exchange(user_id: int, question: str, answer: str) -> bool:
    """Append one exchange to the owner's current generation without saving a chat snapshot."""
    if not db_manager.is_connected:
        await reconnect_database()
    async with db_manager.pool.acquire() as conn, conn.transaction():
        await set_user_context(user_id, False, conn=conn)
        written = await _insert_exchange(conn, user_id, question, answer)
        await clear_user_context(conn=conn, raise_on_error=True)
    return written


async def _insert_exchange(conn, user_id: int, question: str, answer: str) -> bool:
    await conn.execute("SELECT pg_advisory_xact_lock($1)", user_id)
    chat = await conn.fetchrow(
        """SELECT c.memory_epoch, c.private_data_blocked, c.token_count IS NULL AS legacy
           FROM public.users u LEFT JOIN public.chats c USING (user_id)
           WHERE u.user_id = $1 FOR KEY SHARE OF u""",
        user_id,
    )
    if chat is None or chat["private_data_blocked"]:
        return False
    if chat["memory_epoch"] is None:
        await conn.execute(
            "INSERT INTO public.chats (user_id, model) VALUES ($1,$2) ON CONFLICT (user_id) DO NOTHING",
            user_id,
            _default_model(),
        )
        chat = await conn.fetchrow(
            """SELECT memory_epoch, token_count IS NULL AS legacy FROM public.chats
               WHERE user_id = $1 AND NOT private_data_blocked FOR UPDATE""",
            user_id,
        )
        if chat is None:
            return False
    epoch = chat["memory_epoch"]
    if chat["legacy"]:
        await conn.execute(
            """UPDATE public.chats SET token_count = 0, model = COALESCE(NULLIF(model, ''), $3)
               WHERE user_id = $1 AND memory_epoch = $2 AND NOT private_data_blocked AND token_count IS NULL""",
            user_id,
            epoch,
            _default_model(),
        )
    inserted = await conn.fetch(
        """WITH owner AS (
               SELECT user_id FROM public.chats
               WHERE user_id = $1 AND memory_epoch = $2 AND NOT private_data_blocked FOR UPDATE
           )
           INSERT INTO public.active_chat_messages (user_id, role, content)
           SELECT user_id, role, content FROM owner
           CROSS JOIN (VALUES (1,'user',$3::text), (2,'model',$4::text)) AS pair(n,role,content)
           ORDER BY n RETURNING 1""",
        user_id,
        epoch,
        question,
        answer,
    )
    if len(inserted) == 1:
        raise RuntimeError("Incomplete chat exchange")
    return len(inserted) == 2


async def toggle_search_preference(user_id: int, *, menu: bool = False) -> ChatStateRow | None:
    """Flip only the current owner's search flag. Do not repeat a toggle after an uncertain commit."""
    from app.repos.users import is_admin

    allowed = "u.user_id=$1 AND (u.is_authorized=1 OR $2::boolean)"
    flip = "search_enabled = NOT COALESCE(c.search_enabled,false)"
    fields = "c.search_enabled, c.model, c.system_prompt" if menu else "c.search_enabled"
    args = user_id, is_admin(user_id)
    try:
        if not db_manager.is_connected:
            await reconnect_database()
        async with db_manager.pool.acquire() as conn, conn.transaction():
            await set_user_context(user_id, False, conn=conn)
            origin = await conn.fetchrow(
                f"""SELECT c.memory_epoch, c.token_count IS NULL AS legacy, c.private_data_blocked FROM public.users u
                    LEFT JOIN public.chats c USING (user_id) WHERE {allowed}""",
                *args,
            )
            row = None
            if origin is not None and not origin["private_data_blocked"]:
                if origin["memory_epoch"] is None:
                    row = await conn.fetchrow(
                        f"""INSERT INTO public.chats AS c (user_id, model, search_enabled)
                            SELECT u.user_id,$3,true FROM public.users u WHERE {allowed}
                            ON CONFLICT (user_id) DO UPDATE SET {flip}
                            WHERE NOT c.private_data_blocked AND c.token_count IS NOT NULL RETURNING {fields}""",
                        *args,
                        _default_model(),
                    )
                else:
                    params = [*args, origin["memory_epoch"]]
                    assignment, only_active = flip, "AND c.token_count IS NOT NULL"
                    if origin["legacy"]:
                        assignment = """search_enabled=CASE WHEN c.token_count IS NULL THEN true
                                            ELSE NOT COALESCE(c.search_enabled,false) END,
                                        token_count=COALESCE(c.token_count,0),
                                        model=CASE WHEN c.token_count IS NULL THEN COALESCE(NULLIF(c.model,''),$4)
                                            ELSE c.model END"""
                        only_active = ""
                        params.append(_default_model())
                    row = await conn.fetchrow(
                        f"""UPDATE public.chats c SET {assignment} FROM public.users u WHERE {allowed}
                            AND c.user_id=u.user_id AND c.memory_epoch=$3 AND NOT c.private_data_blocked
                            {only_active} RETURNING {fields}""",
                        *params,
                    )
            await clear_user_context(conn=conn, raise_on_error=True)
    except (DatabaseError, asyncpg.PostgresError, asyncpg.InterfaceError, OSError) as exc:
        logging.warning("Could not confirm search preference: %s", type(exc).__name__)
        return None
    if row is None:
        return None
    result = dict(row)
    if menu:
        result["model"] = result["model"] or _default_model()
    return ChatStateRow.model_validate(result)


RoleChange = Literal["changed", "unchanged", "refused", "not_found", "invalid_prompt"]


async def set_chat_role(user_id: int, role_key: str | None) -> tuple[RoleChange, str]:
    """Return a decision only after commit. The same owner transaction resolves the role and stores its prompt."""
    if not db_manager.is_connected:
        await reconnect_database()
    async with db_manager.pool.acquire() as conn, conn.transaction():
        await set_user_context(user_id, False, conn=conn)
        result = await _set_chat_role(conn, user_id, role_key)
        await clear_user_context(conn=conn, raise_on_error=True)
    return result


async def _set_chat_role(conn, user_id: int, key: str | None) -> tuple[RoleChange, str]:
    from app.repos.conversations import get_role_data
    from app.repos.users import is_admin

    await conn.execute("SELECT pg_advisory_xact_lock($1)", user_id)
    admin = is_admin(user_id)
    authorized = await conn.fetchval(
        "SELECT TRUE FROM public.users WHERE user_id=$1 AND (is_authorized=1 OR $2::boolean) FOR KEY SHARE",
        user_id,
        admin,
    )
    if not authorized:
        return "refused", ""
    title, prompt = "", None
    if key is not None:
        role = await get_role_data(key, user_id, conn=conn)
        if not role:
            return "not_found", ""
        if not role["prompt"]:
            return "invalid_prompt", ""
        title, prompt = role["title"], role["prompt"]

    await conn.execute(
        """INSERT INTO public.chats (user_id, model) SELECT $1, $2
           WHERE NOT EXISTS (SELECT 1 FROM public.chats WHERE user_id=$1)
           ON CONFLICT (user_id) DO NOTHING""",
        user_id,
        _default_model(),
    )
    row = await conn.fetchrow(
        """SELECT system_prompt, token_count IS NULL AS legacy, private_data_blocked
           FROM public.chats WHERE user_id=$1 FOR UPDATE""",
        user_id,
    )
    if not row or row["private_data_blocked"]:
        return "refused", ""
    if not row["legacy"] and row["system_prompt"] == prompt:
        return "unchanged", title
    saved = await conn.fetchval(
        """UPDATE public.chats SET system_prompt=$2,
           model=CASE WHEN token_count IS NULL THEN COALESCE(NULLIF(model, ''), $3) ELSE model END,
           token_count=COALESCE(token_count, 0) WHERE user_id=$1 AND EXISTS (
               SELECT 1 FROM public.users WHERE user_id=$1 AND (is_authorized=1 OR $4::boolean)
           ) RETURNING TRUE""",
        user_id,
        prompt,
        _default_model(),
        admin,
    )
    if not saved:
        return "refused", ""
    return ("unchanged" if row["legacy"] and prompt is None else "changed"), title


@timed_operation("get_chat_settings")
async def get_chat_settings(user_id: int, *, live_only: bool = False) -> ChatStateRow:
    """Read the ordinary or Live Mini App settings without loading history."""
    columns = (
        "c.live_voice_name, c.live_thinking_level, c.live_connection_mode"
        if live_only
        else "c.model, c.system_prompt, c.thinking_level, c.search_enabled, "
        "c.ltm_enabled, c.temperature, c.voice_id, c.tts_temperature"
    )
    return await _read_chat_settings(user_id, columns)


@timed_operation("get_thinking_settings")
async def get_thinking_settings(user_id: int, *, menu: bool = False) -> ChatStateRow:
    """Read the observed reasoning choice and, only for a keyboard redraw, the visible menu fields."""
    columns = "c.model, c.thinking_level, c.memory_epoch"
    if menu:
        columns += ", c.search_enabled, c.ltm_enabled, c.system_prompt"
    return await _read_chat_settings(user_id, columns)


@timed_operation("get_voice_reply_settings")
async def get_voice_reply_settings(user_id: int) -> ChatStateRow:
    """Read only the owner's playback preferences for a text already chosen for speech."""
    return await _read_chat_settings(user_id, "c.voice_id, c.tts_temperature")


@timed_operation("get_direct_speech_settings")
async def get_direct_speech_settings(user_id: int) -> ChatStateRow:
    return await _read_chat_settings(user_id, "c.voice_id, c.tts_temperature, c.memory_epoch")


@timed_operation("get_live_session_settings")
async def get_live_session_settings(user_id: int) -> ChatStateRow:
    """Read the microphone session's instruction and preferences, not its text transcript."""
    return await _read_chat_settings(user_id, "c.system_prompt, c.live_voice_name, c.live_thinking_level")


async def _read_chat_settings(user_id: int, columns: str) -> ChatStateRow:
    if not db_manager.is_connected:
        await reconnect_database()
    async with db_manager.pool.acquire() as conn, conn.transaction():
        await set_user_context(user_id, False, conn=conn)
        try:
            rows = await db_query(
                f"""
                SELECT {columns}
                FROM public.users u
                JOIN public.chats c ON c.user_id = u.user_id
                WHERE u.user_id = $1 AND c.token_count IS NOT NULL
                """,
                (user_id,),
                conn=conn,
            )
        finally:
            await clear_user_context(conn=conn)

    fields = dict(rows[0]) if rows else {}
    fields["model"] = fields.get("model") or _default_model()
    try:
        return ChatStateRow.model_validate(fields)
    except ValidationError:
        return ChatStateRow.model_construct(**fields)


@dataclass(slots=True)
class OrdinaryPreferencesRow:
    user_id: int
    epoch: int | None
    model: str
    thinking_level: str | None
    legacy: bool


async def get_ordinary_preferences_row(user_id: int) -> OrdinaryPreferencesRow | None:
    """Capture the exact physical row after local admission; zero is a real epoch."""
    if not db_manager.is_connected:
        await reconnect_database()
    async with db_manager.pool.acquire() as conn, conn.transaction():
        await set_user_context(user_id, False, conn=conn)
        rows = await db_query(
            """SELECT c.memory_epoch, c.model, c.thinking_level, c.token_count IS NULL AS legacy
               FROM public.users u LEFT JOIN public.chats c USING (user_id) WHERE u.user_id = $1""",
            (user_id,),
            conn=conn,
        )
        await clear_user_context(conn=conn, raise_on_error=True)
    if not rows:
        return None
    row = rows[0]
    return OrdinaryPreferencesRow(
        user_id, row["memory_epoch"], row["model"] or _default_model(), row["thinking_level"], row["legacy"]
    )


_ORDINARY_PREFERENCE_FIELDS = frozenset(
    {"system_prompt", "model", "thinking_level", "search_enabled", "temperature", "voice_id", "tts_temperature"}
)


async def update_ordinary_preferences(
    row: OrdinaryPreferencesRow, changes: dict[str, object], *, require_authorization: bool = False
) -> bool:
    """Commit the caller's named fields, not a copy of any other owner's state."""
    if not changes or changes.keys() - _ORDINARY_PREFERENCE_FIELDS:
        raise ValueError("Unknown or empty ordinary preference update")
    if not db_manager.is_connected:
        await reconnect_database()
    params: list[object] = [row.user_id]

    def bind(value: object) -> str:
        params.append(value)
        return f"${len(params)}"

    authorization = ""
    if require_authorization:
        from app.repos.users import is_admin

        authorization = f""" AND EXISTS (SELECT FROM public.users u WHERE u.user_id=$1
                                          AND (u.is_authorized=1 OR {bind(is_admin(row.user_id))}::boolean))"""
    if row.epoch is None:
        initial = {"model": _default_model(), **changes}
        sql = f"""INSERT INTO public.chats (user_id, {", ".join(initial)})
                  SELECT user_id, {", ".join(bind(v) for v in initial.values())}
                  FROM public.users WHERE user_id = $1{authorization} ON CONFLICT (user_id) DO NOTHING"""
    else:
        where = f"user_id = $1 AND memory_epoch = {bind(row.epoch)} AND NOT private_data_blocked"
        assignments = [f"{key} = {bind(value)}" for key, value in changes.items()]
        if row.legacy:
            where += " AND token_count IS NULL"
            assignments.append("token_count = 0")
            if "model" not in changes:
                assignments.append(f"model = COALESCE(NULLIF(model, ''), {bind(_default_model())})")
        else:
            where += " AND token_count IS NOT NULL"
        if "thinking_level" in changes and "model" not in changes:
            where += f" AND COALESCE(NULLIF(model, ''), {bind(_default_model())}) = {bind(row.model)}"
        sql = f"UPDATE public.chats SET {', '.join(assignments)} WHERE {where}{authorization}"
    async with db_manager.pool.acquire() as conn, conn.transaction():
        await set_user_context(row.user_id, False, conn=conn)
        if row.epoch is None:
            await conn.execute("SELECT pg_advisory_xact_lock($1)", row.user_id)
        written = await conn.fetchval(sql + " RETURNING TRUE", *params)
        await clear_user_context(conn=conn, raise_on_error=True)
    return bool(written)


async def read_telegram_prompt(user_id: int) -> tuple[bool, str | None]:
    """Keep a failed lookup distinct from a valid unset prompt. Never include the instruction in logs."""
    try:
        return True, (await _read_chat_settings(user_id, "c.system_prompt")).system_prompt
    except (DatabaseError, asyncpg.PostgresError, asyncpg.InterfaceError, OSError) as exc:
        logging.warning("Could not read Telegram prompt: %s", type(exc).__name__)
        return False, None


async def write_telegram_prompt(user_id: int, prompt: str | None) -> bool:
    """Observe after the caller's interaction drain; do not replay an uncertain commit."""
    try:
        row = await get_ordinary_preferences_row(user_id)
        return row is not None and await update_ordinary_preferences(
            row, {"system_prompt": prompt}, require_authorization=True
        )
    except (DatabaseError, asyncpg.PostgresError, asyncpg.InterfaceError, OSError) as exc:
        logging.warning("Could not confirm Telegram prompt: %s", type(exc).__name__)
        return False


_LIVE_PREFERENCE_FIELDS = ("live_voice_name", "live_thinking_level", "live_connection_mode")


@timed_operation("update_live_preferences")
async def update_live_preferences(user_id: int, changes: dict[str, str]) -> ChatStateRow | None:
    """Update named Live fields within one exact generation; a concurrent first insert must retry."""
    fields = [name for name in _LIVE_PREFERENCE_FIELDS if name in changes]
    if not fields or len(fields) != len(changes):
        raise ValueError("Unknown or empty Live preference update")
    if not db_manager.is_connected:
        await reconnect_database()
    binds = [f"${index}" for index in range(3, 3 + len(fields))]
    returning = " RETURNING live_voice_name, live_thinking_level, live_connection_mode"
    async with db_manager.pool.acquire() as conn, conn.transaction():
        await set_user_context(user_id, False, conn=conn)
        try:
            current = await db_query(
                "SELECT memory_epoch, token_count IS NULL AS legacy FROM public.chats WHERE user_id = $1",
                (user_id,),
                conn=conn,
            )
            if not current:
                await conn.execute("SELECT pg_advisory_xact_lock($1)", user_id)
                sql = f"""
                    INSERT INTO public.chats (user_id, model, {", ".join(fields)})
                    SELECT user_id, $2, {", ".join(binds)} FROM public.users WHERE user_id = $1
                    ON CONFLICT (user_id) DO NOTHING
                """
                stamp = _default_model()
            else:
                stamp = current[0]["memory_epoch"]
                if current[0]["legacy"]:
                    await conn.execute(
                        """UPDATE public.chats SET token_count = 0, model = COALESCE(model, $3)
                           WHERE user_id = $1 AND memory_epoch = $2 AND token_count IS NULL AND NOT private_data_blocked""",
                        user_id,
                        stamp,
                        _default_model(),
                    )
                assignments = ", ".join(f"{name} = {bind}" for name, bind in zip(fields, binds, strict=True))
                sql = f"""UPDATE public.chats SET {assignments}
                          WHERE user_id = $1 AND memory_epoch = $2 AND NOT private_data_blocked AND token_count IS NOT NULL"""
            rows = await db_query(sql + returning, (user_id, stamp, *(changes[name] for name in fields)), conn=conn)
        finally:
            await clear_user_context(conn=conn)
    return ChatStateRow.model_validate(dict(rows[0])) if rows else None


def _default_model() -> str:
    return settings.DEFAULT_MODEL if settings else "gemini-3.1-flash-lite"


def _default_chat_state(state_type: type[ChatState] = ChatState) -> ChatState:
    return state_type(
        history=[],
        model=_default_model(),
        token_count=0,
        search_enabled=False,
        system_prompt=None,
    )


_VOICE_CAPTURE_STATE = """
SELECT c.memory_epoch, c.ltm_enabled, c.private_data_blocked
FROM public.users u LEFT JOIN public.chats c USING (user_id)
WHERE u.user_id = $1
"""


async def get_voice_capture_origin(user_id: int) -> tuple[int, bool] | None:
    """Capture physical consent and account generation together before voice processing."""
    if not db_manager.is_connected:
        await reconnect_database()
    async with db_manager.pool.acquire() as conn, conn.transaction():
        await set_user_context(user_id, False, conn=conn)
        await conn.execute("SELECT pg_advisory_xact_lock($1)", user_id)
        row = await conn.fetchrow(_VOICE_CAPTURE_STATE, user_id)
        if row is not None and row["memory_epoch"] is None:
            await conn.execute(
                """INSERT INTO public.chats (user_id)
                   SELECT user_id FROM public.users WHERE user_id=$1 ON CONFLICT (user_id) DO NOTHING""",
                user_id,
            )
            row = await conn.fetchrow(_VOICE_CAPTURE_STATE, user_id)
        await clear_user_context(conn=conn, raise_on_error=True)
    if row is None or row["memory_epoch"] is None or row["private_data_blocked"] is not False:
        return None
    return int(row["memory_epoch"]), row["ltm_enabled"] is True


_SUBMISSION_ORIGIN = """
SELECT c.memory_epoch, c.private_data_blocked
FROM public.users u LEFT JOIN public.chats c USING (user_id)
WHERE u.user_id = $1
"""


async def capture_submission_epoch(user_id: int) -> int | None:
    """Capture origin before any wait; never retry initialization on a newer account.

    A NULL token_count is legacy metadata, not an absent chat. If two submissions
    race to create the very first physical generation, only the winner may use it:
    the loser has no prior stamp to prove that a replay still belongs to its account.
    """
    if not db_manager.is_connected:
        await reconnect_database()
    async with db_manager.pool.acquire() as conn:
        try:
            async with conn.transaction(isolation="repeatable_read"):
                await set_user_context(user_id, False, conn=conn)
                row = await conn.fetchrow(_SUBMISSION_ORIGIN, user_id)
                epoch = None
                if row is not None and row["memory_epoch"] is None:
                    await conn.execute("SELECT pg_advisory_xact_lock($1)", user_id)
                    epoch = await conn.fetchval(
                        """INSERT INTO public.chats (user_id) SELECT user_id FROM public.users WHERE user_id=$1
                           ON CONFLICT (user_id) DO NOTHING RETURNING memory_epoch""",
                        user_id,
                    )
                elif row is not None and row["private_data_blocked"] is False:
                    epoch = row["memory_epoch"]
                await clear_user_context(conn=conn, raise_on_error=True)
        except asyncpg.SerializationError, asyncpg.ForeignKeyViolationError:
            return None
    return await ensure_chat_generation(user_id, expected_epoch=epoch) if epoch is not None else None


@timed_operation("ensure_chat_generation")
async def ensure_chat_generation(
    user_id: int,
    *,
    expected_epoch: int | None,
    first_owner: str | None = None,
) -> int | None:
    """Return an exact live chat generation, creating only a known-missing row.

    ``expected_epoch=None`` is an explicit first-chat signal from
    :func:`get_user_chat`; it is never inferred from the numeric value zero,
    which remains a valid legacy generation.  The advisory lock linearizes the
    initial INSERT with account erasure and lease acquisition.
    """
    if not db_manager.is_connected:
        await reconnect_database()

    async with db_manager.pool.acquire() as conn, conn.transaction():
        await set_user_context(user_id, False, conn=conn)
        try:
            await conn.execute("SELECT pg_advisory_xact_lock($1)", user_id)
            if expected_epoch is None and first_owner is not None:
                from app.repos.users import is_admin

                return await conn.fetchval(
                    """INSERT INTO public.chats(user_id) SELECT user_id FROM public.users
                       WHERE user_id=$1 AND xmin::text=$2 AND (is_authorized=1 OR $3::boolean) FOR KEY SHARE
                       ON CONFLICT(user_id) DO NOTHING RETURNING memory_epoch""",
                    user_id,
                    first_owner,
                    is_admin(user_id),
                )
            if expected_epoch is None:
                await db_query(
                    """
                    INSERT INTO public.chats (user_id)
                    SELECT account.user_id
                    FROM public.users AS account
                    WHERE account.user_id = $1
                    ON CONFLICT (user_id) DO NOTHING
                    """,
                    (user_id,),
                    conn=conn,
                )
            rows = await db_query(
                """
                SELECT chat.memory_epoch
                FROM public.chats AS chat
                JOIN public.users AS account ON account.user_id = chat.user_id
                WHERE chat.user_id = $1
                  AND chat.private_data_blocked IS FALSE
                  AND ($2::bigint IS NULL OR chat.memory_epoch = $2)
                """,
                (user_id, expected_epoch),
                conn=conn,
            )
            return int(rows[0]["memory_epoch"]) if rows else None
        finally:
            await clear_user_context(conn=conn)


@timed_operation("set_ltm_enabled")
async def set_ltm_enabled(user_id: int, enabled: bool) -> int:
    """Atomically update consent without a stale full-state chat overwrite.

    Migration 067 owns ``memory_epoch`` changes through its trigger.  Returning
    the trigger-managed value lets handlers keep their local ChatState coherent.
    """
    if not db_manager.is_connected:
        await reconnect_database()

    async with db_manager.pool.acquire() as conn, conn.transaction():
        await set_user_context(user_id, False, conn=conn)
        try:
            await conn.execute("SELECT pg_advisory_xact_lock($1)", user_id)
            rows = await db_query(
                """
                INSERT INTO public.chats (user_id, ltm_enabled)
                VALUES ($1, $2)
                ON CONFLICT (user_id)
                DO UPDATE SET ltm_enabled = EXCLUDED.ltm_enabled
                WHERE public.chats.private_data_blocked IS FALSE
                RETURNING memory_epoch
                """,
                (user_id, enabled),
                conn=conn,
            )
            if not rows:
                raise RuntimeError("LTM consent update returned no row")
            memory_epoch = int(rows[0]["memory_epoch"] or 0)
        finally:
            await clear_user_context(conn=conn)

    if not enabled:
        from app.repos.memory_consent import wait_for_private_data_leases

        await wait_for_private_data_leases(
            user_id,
            before_epoch=memory_epoch,
            ltm_only=True,
        )
        from app.repos.memory_autosave import cancel_user_memory_tasks
        from app.voice_engine import get_voice_reply_manager

        await get_voice_reply_manager().purge_user_jobs(user_id, ltm_only=True, before_epoch=memory_epoch)
        await cancel_user_memory_tasks(user_id, before_epoch=memory_epoch)
    return memory_epoch


@timed_operation("replace_context_summary")
async def replace_context_summary(
    user_id: int,
    *,
    expected_summary: str | None,
    new_summary: str,
    expected_epoch: int,
) -> bool:
    """CAS-update only the summary, rejecting a stale background result."""
    if not db_manager.is_connected:
        await reconnect_database()

    async with db_manager.pool.acquire() as conn, conn.transaction():
        await set_user_context(user_id, False, conn=conn)
        try:
            rows = await db_query(
                """
                UPDATE public.chats
                SET context_summary = $3
                WHERE user_id = $1
                  AND context_summary IS NOT DISTINCT FROM $2
                  AND memory_epoch = $4
                  AND private_data_blocked IS FALSE
                RETURNING user_id
                """,
                (user_id, expected_summary, new_summary, expected_epoch),
                conn=conn,
            )
            return bool(rows)
        finally:
            await clear_user_context(conn=conn)


@timed_operation("update_user_chat")
async def update_user_chat(
    user_id: int,
    chat_state: ChatState,
    *,
    rewrite_history: bool = False,
    expected_epoch: int | None = None,
) -> bool:
    """Save chat state, optionally replacing the canonical message sequence.

    ``rewrite_history`` is required when context compaction removes a prefix.
    Length comparison alone cannot distinguish that rewrite from ordinary
    append-only growth when one or two new turns are added in the same request.
    Existing Live preferences belong to update_live_preferences, not a chat snapshot.
    """
    if not db_manager.is_connected:
        await reconnect_database()

    async with db_manager.pool.acquire() as conn, conn.transaction():
        await set_user_context(user_id, False, conn=conn)
        try:
            effective_expected_epoch = expected_epoch
            if effective_expected_epoch is None and getattr(chat_state, "_has_persisted_chat", False) is True:
                effective_expected_epoch = int(chat_state.memory_epoch)
            current_length = len(chat_state.history)
            original_length = getattr(chat_state, "_original_length", 0)

            should_delete = False
            roles_to_insert = []
            contents_to_insert = []

            if rewrite_history:
                should_delete = True
                for msg in chat_state.history:
                    roles_to_insert.append(msg.get("role", "user"))
                    contents_to_insert.append(_extract_message_content(msg))
            elif current_length == 0 and original_length > 0:
                should_delete = True
            elif current_length > original_length:
                new_msgs = chat_state.history[original_length:]
                for msg in new_msgs:
                    roles_to_insert.append(msg.get("role", "user"))
                    contents_to_insert.append(_extract_message_content(msg))
            elif current_length < original_length:
                should_delete = True
                for msg in chat_state.history:
                    roles_to_insert.append(msg.get("role", "user"))
                    contents_to_insert.append(_extract_message_content(msg))

            query = """
            WITH update_chats AS (
                INSERT INTO public.chats (
                    user_id, model, token_count, search_enabled, system_prompt, context_summary,
                    thinking_level, ltm_enabled, branch_id, temperature, voice_id, tts_temperature,
                    live_voice_name, live_thinking_level, live_connection_mode
                )
                SELECT $1, $2, $3, $4, $5, $6, $7, $8, $14, $15, $16, $17, $18, $19, $20
                WHERE $21::bigint IS NULL
                   OR EXISTS (
                       SELECT 1 FROM public.chats AS current_chat
                       WHERE current_chat.user_id = $1
                         AND current_chat.memory_epoch = $21
                         AND current_chat.private_data_blocked IS FALSE
                   )
                ON CONFLICT (user_id)
                DO UPDATE SET
                    model = EXCLUDED.model, token_count = EXCLUDED.token_count,
                    search_enabled = EXCLUDED.search_enabled, system_prompt = EXCLUDED.system_prompt,
                    context_summary = EXCLUDED.context_summary, thinking_level = EXCLUDED.thinking_level,
                    branch_id = EXCLUDED.branch_id,
                    temperature = EXCLUDED.temperature, voice_id = EXCLUDED.voice_id,
                    tts_temperature = EXCLUDED.tts_temperature
                WHERE $21::bigint IS NULL
                   OR (
                       public.chats.memory_epoch = $21
                       AND public.chats.private_data_blocked IS FALSE
                   )
                RETURNING memory_epoch
            ),
            update_users AS (
                UPDATE public.users SET is_deep_dive = $9, deep_dive_thread_id = $10
                WHERE user_id = $1 AND EXISTS (SELECT 1 FROM update_chats)
            ),
            delete_messages AS (
                DELETE FROM public.active_chat_messages
                WHERE user_id = $1 AND $11 AND EXISTS (SELECT 1 FROM update_chats)
            ),
            insert_messages AS (
                INSERT INTO public.active_chat_messages (user_id, role, content)
                SELECT $1, role, content FROM unnest($12::text[], $13::text[]) AS x(role, content)
                WHERE array_length($12::text[], 1) > 0
                  AND EXISTS (SELECT 1 FROM update_chats)
                RETURNING user_id
            )
            SELECT memory_epoch FROM update_chats;
            """

            rows = await db_query(
                query,
                (
                    user_id,
                    chat_state.model,
                    chat_state.token_count,
                    chat_state.search_enabled,
                    chat_state.system_prompt,
                    chat_state.context_summary,
                    chat_state.thinking_level,
                    chat_state.ltm_enabled,
                    chat_state.is_deep_dive,
                    chat_state.deep_dive_thread_id,
                    should_delete,
                    roles_to_insert,
                    contents_to_insert,
                    chat_state.branch_id,
                    chat_state.temperature,
                    chat_state.voice_id,
                    chat_state.tts_temperature,
                    chat_state.live_voice_name,
                    chat_state.live_thinking_level,
                    chat_state.live_connection_mode,
                    effective_expected_epoch,
                ),
                conn=conn,
            )
        finally:
            await clear_user_context(conn=conn)

    if not rows:
        return False
    chat_state._original_length = current_length
    chat_state.memory_epoch = int(rows[0]["memory_epoch"])
    chat_state._has_persisted_chat = True
    return True


async def migrate_invalid_models(
    available_models: set[str] | list[str],
    default_gemini_model: str,
    default_openrouter_model: str,
    default_opencode_model: str = "",
    default_freetheai_model: str = "",
) -> int:
    """Migrate users whose active model is no longer in the available set.

    Returns the number of migrated users.
    """
    if not available_models or not db_manager.is_connected:
        return 0

    available_order = sorted(available_models) if isinstance(available_models, set) else list(available_models)
    available_order = list(dict.fromkeys(available_order))
    available_set = set(available_order)

    def migration_target(default_model: str, predicate) -> str:
        if default_model in available_set:
            return default_model
        return next((model for model in available_order if predicate(model)), available_order[0])

    gemini_target = migration_target(
        default_gemini_model,
        lambda model: not is_opencode_model(model) and not is_freetheai_model(model) and not is_openrouter_model(model),
    )
    openrouter_target = migration_target(default_openrouter_model, is_openrouter_model)
    opencode_target = migration_target(default_opencode_model, is_opencode_model)
    freetheai_target = migration_target(default_freetheai_model, is_freetheai_model)

    placeholders = ",".join([f"${i + 1}" for i in range(len(available_order))])
    invalid_chats = await db_query(
        f"""
        SELECT user_id, model
        FROM public.chats
        WHERE model IS NOT NULL
        AND model NOT IN ({placeholders})
        """,
        tuple(available_order),
    )

    migrated = 0
    gemini_users = []
    openrouter_users = []
    opencode_users = []
    freetheai_users = []
    for chat in invalid_chats:
        user_id = chat["user_id"]
        old_model = chat["model"]
        if is_opencode_model(old_model):
            opencode_users.append(user_id)
        elif is_freetheai_model(old_model):
            freetheai_users.append(user_id)
        elif is_openrouter_model(old_model):
            openrouter_users.append(user_id)
        else:
            gemini_users.append(user_id)
        logging.info("Migrating user %s from %s", user_id, old_model)

    if gemini_users:
        await db_query(
            "UPDATE public.chats SET model = $1 WHERE user_id = ANY($2)",
            (gemini_target, gemini_users),
        )
        migrated += len(gemini_users)

    if openrouter_users:
        await db_query(
            "UPDATE public.chats SET model = $1 WHERE user_id = ANY($2)",
            (openrouter_target, openrouter_users),
        )
        migrated += len(openrouter_users)

    if opencode_users:
        await db_query(
            "UPDATE public.chats SET model = $1 WHERE user_id = ANY($2)",
            (opencode_target, opencode_users),
        )
        migrated += len(opencode_users)

    if freetheai_users:
        await db_query(
            "UPDATE public.chats SET model = $1 WHERE user_id = ANY($2)",
            (freetheai_target, freetheai_users),
        )
        migrated += len(freetheai_users)

    if migrated:
        logging.warning("Migrated %d users to default models after config reload", migrated)
    return migrated


async def model_migration_watcher(old_settings, new_settings) -> None:
    """Config watcher: migrates users whose model is no longer available.

    Registered via ``config_manager.add_watcher()`` at startup so that config.py
    never imports from the DB/repos layer directly (AR-4).
    """
    try:
        from app.repos.models_repo import sync_models_from_db

        await sync_models_from_db(new_settings)
        all_available = list(
            dict.fromkeys(
                [
                    *new_settings.AVAILABLE_MODELS,
                    *new_settings.OPENROUTER_AVAILABLE_MODELS,
                    *new_settings.OPENCODE_AVAILABLE_MODELS,
                    *new_settings.FREETHEAI_AVAILABLE_MODELS,
                ]
            )
        )

        await migrate_invalid_models(
            available_models=all_available,
            default_gemini_model=new_settings.DEFAULT_MODEL,
            default_openrouter_model=new_settings.OPENROUTER_DEFAULT_MODEL,
            default_opencode_model=new_settings.OPENCODE_DEFAULT_MODEL,
            default_freetheai_model=new_settings.FREETHEAI_DEFAULT_MODEL,
        )
    except Exception as e:
        logging.error("Model migration watcher error: %s", e)


async def update_thinking_level(user_id: int, level: str | None, *, observed: ChatStateRow) -> bool:
    """Confirm an owner-scoped change to the observed generation/model, without retrying an uncertain commit."""
    from app.repos.users import is_admin

    admin = is_admin(user_id)
    params: tuple[object, ...]
    if "memory_epoch" in observed.model_fields_set:
        sql = """UPDATE public.chats c SET thinking_level=$2
                 WHERE c.user_id=$1 AND c.memory_epoch=$3 AND NOT c.private_data_blocked AND c.token_count IS NOT NULL
                   AND COALESCE(NULLIF(c.model,''),$4)=$5 AND c.thinking_level IS NOT DISTINCT FROM $6
                   AND EXISTS (SELECT FROM public.users u WHERE u.user_id=$1 AND (u.is_authorized=1 OR $7::boolean))
                 RETURNING TRUE"""
        params = (
            user_id,
            level,
            observed.memory_epoch,
            _default_model(),
            observed.model,
            observed.thinking_level,
            admin,
        )
    else:
        sql = """INSERT INTO public.chats (user_id, thinking_level, model)
                 SELECT u.user_id, $2, $3 FROM public.users u WHERE u.user_id=$1 AND (u.is_authorized=1 OR $4::boolean)
                 ON CONFLICT (user_id) DO NOTHING RETURNING TRUE"""
        params = (user_id, level, _default_model(), admin)
    try:
        if not db_manager.is_connected:
            await reconnect_database()
        async with db_manager.pool.acquire() as conn, conn.transaction():
            await set_user_context(user_id, False, conn=conn)
            confirmed = await conn.fetchval(sql, *params)
            await clear_user_context(conn=conn, raise_on_error=True)
    except (DatabaseError, asyncpg.PostgresError, asyncpg.InterfaceError, OSError) as exc:
        logging.warning("Could not confirm reasoning preference: %s", type(exc).__name__)
        return False
    return bool(confirmed)
