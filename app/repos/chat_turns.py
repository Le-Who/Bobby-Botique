"""Commit only the active history, compaction and usage owned by a completed chat turn."""

from typing import Literal
from uuid import uuid4

from app.database import ChatState, clear_user_context, db_manager, reconnect_database, set_user_context
from app.repos.chats import PhotoAppendOrigin, SharedTurnState, _extract_message_content
from app.repos.research_input import DirectResearchInput
from app.repos.users import is_admin
from app.utils.logging_config import timed_operation

TurnWrite = Literal["saved", "kept_newer_summary", "stale", "stale_retry"]


_USAGE = "token_count=CASE WHEN $5::boolean THEN $6::integer ELSE COALESCE(token_count,0) END"
_APPEND = """
, appended AS (
    INSERT INTO public.active_chat_messages(user_id,role,content)
    SELECT a.user_id,m.role,m.content FROM accepted a CROSS JOIN
        unnest($2::text[],$3::text[]) WITH ORDINALITY AS m(role,content,ord)
    ORDER BY m.ord RETURNING id
)
SELECT (SELECT max(id) FROM appended) AS last_id,exact FROM accepted
"""
_SAVE_APPEND = (
    f"""
WITH accepted AS (
    UPDATE public.chats SET {_USAGE},
        context_summary=CASE WHEN $7::boolean THEN $8::text ELSE context_summary END
    WHERE user_id=$1 AND ($4::integer IS NULL OR EXISTS (
        SELECT 1 FROM public.active_chat_messages WHERE id=$4 AND user_id=$1
    )) RETURNING user_id,true AS exact
)
"""
    + _APPEND
)
_SAVE_REWRITE = (
    f"""
WITH source AS MATERIALIZED (
    SELECT id,row_number() OVER (ORDER BY id) AS pos
    FROM public.active_chat_messages WHERE user_id=$1 AND id<=$4::integer
), origin AS (
    SELECT max(id)=$4 AS present,count(*)=$9::int AS exact FROM source
), accepted AS (
    UPDATE public.chats SET {_USAGE},
        context_summary=CASE WHEN $7::boolean AND origin.exact THEN $8::text ELSE context_summary END
    FROM origin WHERE user_id=$1 AND origin.present AND ($11::int=0 OR (origin.exact AND NOT EXISTS (
        SELECT 1 FROM public.active_chat_messages newer WHERE newer.user_id=$1 AND newer.id>$4
    )))
    RETURNING user_id,origin.exact
), pruned AS (
    DELETE FROM public.active_chat_messages m USING source s,accepted a
    WHERE a.exact AND m.user_id=a.user_id AND m.id=s.id AND (s.pos<=$10::int OR s.pos>$9-$11)
)
"""
    + _APPEND
)


@timed_operation("save_chat_turn")
async def save_chat_turn(
    user_id: int,
    chat: ChatState,
    *,
    expected_epoch: int,
    previous_summary: str | None,
    input_length: int,
    dropped: int = 0,
    complete: bool = True,
) -> TurnWrite:
    """Keep concurrent appends intact and never persist settings from a provider's old read."""
    if isinstance(chat, SharedTurnState) or chat._history_owner_id != user_id:
        return "stale"
    n = chat._original_length
    end = min(n, input_length)
    prefix = min(end, dropped)
    additions = chat.history[end - prefix :]
    roles = [m.get("role", "user") for m in additions]
    contents = [_extract_message_content(m) for m in additions]
    receipt, last_id = await _write_turn(
        user_id,
        chat,
        expected_epoch,
        roles,
        contents,
        complete=complete,
        n=n,
        end=end,
        prefix=prefix,
        previous_summary=previous_summary,
        new_summary=chat.context_summary,
    )
    if receipt in ("saved", "kept_newer_summary"):
        chat._original_length = len(chat.history)
        if last_id is not None:
            chat._history_tail_id = last_id
        chat._default_model_pending = False
        chat._legacy_chat_origin = False
    return receipt


@timed_operation("append_voice_transcript")
async def append_voice_transcript(user_id: int, chat: ChatState, *, expected_epoch: int, content: str) -> TurnWrite:
    """Append one DM transcript only to the generation captured before ASR."""
    if chat._metadata_origin != (user_id, expected_epoch):
        return "stale"
    receipt, _ = await _write_turn(user_id, chat, expected_epoch, ["user"], [content])
    return receipt


@timed_operation("append_photo_turn")
async def append_photo_turn(origin: PhotoAppendOrigin, *, expected_epoch: int, prompt: str, answer: str) -> TurnWrite:
    if origin.observed_epoch is not None and origin.observed_epoch != expected_epoch:
        return "stale"
    receipt, _ = await _write_turn(origin.owner_id, origin, expected_epoch, ["user", "model"], [prompt, answer])
    return receipt


class _ResearchChanged(Exception):
    """Roll back even tentative legacy materialization or appended rows."""


@timed_operation("append_research_turn")
async def append_research_turn(
    user_id: int, chat: DirectResearchInput, *, expected_epoch: int, question: str, answer: str
) -> TurnWrite:
    if chat.owner_id != user_id or expected_epoch != chat.observed_epoch:
        return "stale"
    try:
        receipt, _ = await _write_turn(
            user_id, chat, expected_epoch, ["user", "model"], [question, answer], research=chat
        )
    except _ResearchChanged:
        return "stale"
    return receipt


async def _write_turn(
    user_id: int,
    chat: ChatState | PhotoAppendOrigin | DirectResearchInput,
    expected_epoch: int,
    roles: list[str],
    contents: list[str],
    *,
    research: DirectResearchInput | None = None,
    complete: bool = False,
    n: int = 0,
    end: int = 0,
    prefix: int = 0,
    previous_summary: str | None = None,
    new_summary: str | None = None,
) -> tuple[TurnWrite, int | None]:
    if not db_manager.is_connected:
        await reconnect_database()
    async with db_manager.pool.acquire() as conn, conn.transaction():
        await set_user_context(user_id, False, conn=conn)
        await conn.execute("SELECT pg_advisory_xact_lock($1)", user_id)
        search_guard = " AND search_enabled IS TRUE" if research and research.require_search_enabled else ""
        owner = await conn.fetchrow(
            f"""SELECT context_summary, token_count IS NULL AS legacy FROM public.chats
               WHERE user_id=$1 AND memory_epoch=$2 AND NOT private_data_blocked
               AND (branch_id IS NOT DISTINCT FROM $3::integer OR ($4::boolean AND token_count IS NULL))
               {search_guard} FOR UPDATE""",
            user_id,
            expected_epoch,
            chat.branch_id,
            research is None and chat._legacy_chat_origin,
        )
        if owner is None or not await conn.fetchval(
            """SELECT TRUE FROM public.users WHERE user_id=$1 AND (is_authorized=1 OR $2::boolean) FOR SHARE""",
            user_id,
            is_admin(user_id),
        ):
            await clear_user_context(conn=conn, raise_on_error=True)
            return "stale", None
        if owner["legacy"]:
            if not chat._legacy_chat_origin:
                await clear_user_context(conn=conn, raise_on_error=True)
                return "stale", None
            await conn.execute(
                """UPDATE public.chats SET model=$2,token_count=0,search_enabled=false,system_prompt=NULL,
                   context_summary=NULL,thinking_level=NULL,branch_id=NULL,temperature=NULL,voice_id=NULL,
                   tts_temperature=NULL WHERE user_id=$1 AND token_count IS NULL""",
                user_id,
                chat.model,
            )
        summary_changed = new_summary != previous_summary
        preserve_summary = (summary_changed or prefix > 0) and (
            None if owner["legacy"] else owner["context_summary"]
        ) != previous_summary
        last_id: int | None = None
        exact = True
        if complete or roles:
            args = (
                user_id,
                roles,
                contents,
                chat._history_tail_id,
                complete,
                chat.token_count if complete and isinstance(chat, ChatState) else 0,
                summary_changed and not preserve_summary,
                new_summary,
            )
            suffix = n - end
            to_prune = 0 if preserve_summary else prefix
            row = (
                await conn.fetchrow(_SAVE_REWRITE, *args, n, to_prune, suffix)
                if to_prune or suffix
                else await conn.fetchrow(_SAVE_APPEND, *args)
            )
            if row is None:
                if research is not None:
                    raise _ResearchChanged
                await clear_user_context(conn=conn, raise_on_error=True)
                return ("stale_retry" if end < n else "stale"), None
            last_id, exact = row["last_id"], row["exact"]
        if chat._default_model_pending and not owner["legacy"]:
            await conn.execute(
                "UPDATE public.chats SET model=$2 WHERE user_id=$1 AND NULLIF(model,'') IS NULL",
                user_id,
                chat.model,
            )
        if research is not None and not await conn.fetchval(
            """UPDATE public.users SET is_deep_dive=true,deep_dive_thread_id=$4 WHERE user_id=$1
               AND deep_dive_thread_id IS NOT DISTINCT FROM $2::text
               AND (NOT $3::boolean OR is_deep_dive IS TRUE) RETURNING true""",
            user_id,
            research.deep_dive_thread_id,
            research.is_deep_dive,
            research.deep_dive_thread_id or str(uuid4()),
        ):
            raise _ResearchChanged
        await clear_user_context(conn=conn, raise_on_error=True)
    return ("kept_newer_summary" if preserve_summary or not exact else "saved"), last_id
