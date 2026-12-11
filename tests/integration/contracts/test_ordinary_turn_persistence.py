"""A synthetic Telegram/provider wire, actual registered handler and two independent local PostgreSQL clients."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from telegram import Update
from telegram.ext import Application
from telegram.request import BaseRequest

from app import state
from app.errors import ErrorCode
from app.handlers import ai_chat, messages
from app.providers.stream_types import (
    FailurePhase,
    FinishReason,
    GroundingReport,
    KeyDisposition,
    ProviderKind,
    RetryDisposition,
    RouteUsed,
    StreamCompleted,
    StreamFailed,
    TextDelta,
    TokenUsage,
)
from app.repos import chats
from app.response_delivery.delivery import TelegramResponseDelivery
from app.runtime_settings import lifecycle
from app.runtime_settings.store import SettingsSnapshot

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


class Wire(BaseRequest):
    read_timeout = 1

    def __init__(self):
        self.actions = []
        self.serial = 90

    async def initialize(self):
        pass

    async def shutdown(self):
        pass

    async def do_request(self, url, method, request_data=None, *args, **kwargs):
        action = url.rsplit("/", 1)[-1]
        d = request_data.parameters if request_data else {}
        self.actions.append((action, d.get("text", "")))
        if action == "getMe":
            result = {"id": 1, "is_bot": True, "first_name": "Fixture", "username": "fixture_bot"}
        elif action in ("sendMessage", "editMessageText", "editMessageReplyMarkup"):
            if action == "sendMessage":
                self.serial += 1
            result = {
                "message_id": d.get("message_id", self.serial),
                "date": 1,
                "chat": {"id": d["chat_id"], "type": "private"},
                "text": d.get("text", ""),
            }
        elif action in ("sendChatAction", "setMessageReaction", "deleteMessage"):
            result = True
        else:
            raise AssertionError(action)
        return 200, json.dumps({"ok": True, "result": result}).encode()


@pytest.mark.parametrize("scenario", ["ordinary", "failed", "compacted", "changed_summary", "reset"])
async def test_regular_turn_does_not_restore_an_old_chat_snapshot(
    db_conn, contract_pool, monkeypatch, scenario, single_text_windows
):
    single_text_windows()
    uid = 917043
    model = "gemini-2.5-flash"
    question, answer = "Как сыграть вдвоём?", "Раздайте карты каждому."
    size = 24 if scenario in ("compacted", "changed_summary") else 6
    state.purge_user_runtime_state(uid)
    await db_conn.execute("INSERT INTO users(user_id,is_authorized) VALUES($1,1)", uid)
    await db_conn.execute(
        "INSERT INTO chats(user_id,model,ltm_enabled,search_enabled,token_count,context_summary) VALUES($1,$2,false,false,43,'old summary')",
        uid,
        model,
    )
    await db_conn.execute(
        """INSERT INTO active_chat_messages(user_id,role,content) SELECT $1,CASE WHEN i%2=0 THEN 'user' ELSE 'model' END, 'prior-'||i FROM generate_series(1,$2::int) i""",
        uid,
        size,
    )
    original = [
        tuple(r)
        for r in await db_conn.fetch(
            "SELECT id,role,content FROM active_chat_messages WHERE user_id=$1 ORDER BY id", uid
        )
    ]
    monkeypatch.setattr(
        ai_chat,
        "_resolve_ai_request",
        AsyncMock(return_value=({"api_key": "fixture", "key_hash": "fixture"}, model, "direct")),
    )
    monkeypatch.setattr(
        ai_chat,
        "settings",
        SimpleNamespace(DEFAULT_CONTEXT_BUDGET=12000 if size == 24 else 128000, MODEL_CONTEXT_BUDGETS={}),
    )
    invocations = []
    expected_role = []
    extra = []

    class Provider:
        async def stream(self, request):
            invocations.append(request)
            if scenario == "reset":
                cleared = await chats.get_user_chat(uid)
                cleared.history = []
                cleared.token_count = 0
                cleared.context_summary = None
                assert await chats.update_user_chat(uid, cleared, rewrite_history=True)
            else:
                assert (await chats.set_chat_role(uid, "teacher"))[0] == "changed"
                async with contract_pool.acquire() as client:
                    await client.execute(
                        """UPDATE chats SET search_enabled=true,model='new preference',temperature=0.55,thinking_level='high',voice_id='current voice',tts_temperature=0.75 WHERE user_id=$1""",
                        uid,
                    )
                    await client.execute(
                        "UPDATE users SET is_deep_dive=true, deep_dive_thread_id='current research' WHERE user_id=$1",
                        uid,
                    )
                    expected_role.append(await client.fetchval("SELECT system_prompt FROM chats WHERE user_id=$1", uid))
                    if scenario == "changed_summary":
                        assert await chats.replace_context_summary(
                            uid,
                            expected_summary="old summary",
                            new_summary="Concurrent refinement",
                            expected_epoch=await client.fetchval(
                                "SELECT memory_epoch FROM chats WHERE user_id=$1", uid
                            ),
                        )
                if scenario in ("compacted", "changed_summary"):
                    assert await chats.append_chat_exchange(uid, "independent question", "independent answer")
                    extra.extend(
                        [
                            tuple(r)
                            for r in await db_conn.fetch(
                                "SELECT id,role,content FROM active_chat_messages WHERE user_id=$1 AND content LIKE 'independent%' ORDER BY id",
                                uid,
                            )
                        ]
                    )
            if scenario == "failed":
                yield StreamFailed(
                    ErrorCode.TIMEOUT,
                    FailurePhase.BEFORE_TEXT,
                    RetryDisposition.DO_NOT_RETRY,
                    KeyDisposition.UNCHANGED,
                    "synthetic timeout",
                )
            else:
                yield TextDelta(answer)
                yield StreamCompleted(
                    FinishReason.from_raw("STOP"),
                    TokenUsage(total=87),
                    GroundingReport(),
                    RouteUsed(ProviderKind.GEMINI, model, model),
                )

    monkeypatch.setattr(
        "app.response_delivery.delivery.get_telegram_response_delivery", lambda: TelegramResponseDelivery(Provider())
    )
    wire = Wire()
    app = (
        Application.builder()
        .token("123:test")
        .request(wire)
        .get_updates_request(wire)
        .job_queue(None)
        .updater(None)
        .build()
    )
    messages.register(app)
    token = lifecycle._operation_snapshot.set(SettingsSnapshot(42, {}))
    try:
        async with app:
            await app.start()
            update = Update.de_json(
                {
                    "update_id": 24,
                    "message": {
                        "message_id": 14,
                        "date": 1,
                        "chat": {"id": uid, "type": "private"},
                        "from": {"id": uid, "is_bot": False, "first_name": "Fixture"},
                        "text": question,
                    },
                },
                app.bot,
            )
            await app.process_update(update)
            await app.stop()
            if task := state.get_active_task(uid):
                await asyncio.wait_for(task, 8)
        assert len(invocations) == 1, wire.actions
        final = [
            tuple(r)
            for r in await db_conn.fetch(
                "SELECT id,role,content FROM active_chat_messages WHERE user_id=$1 ORDER BY id", uid
            )
        ]
        header = dict(
            await db_conn.fetchrow(
                "SELECT token_count,context_summary,model,search_enabled,temperature,thinking_level,voice_id,tts_temperature,system_prompt FROM chats WHERE user_id=$1",
                uid,
            )
        )
        if scenario == "reset":
            assert not final and header["token_count"] == 0 and header["context_summary"] is None
            return
        assert (
            header["model"],
            header["search_enabled"],
            header["temperature"],
            header["thinking_level"],
            header["voice_id"],
            header["tts_temperature"],
            header["system_prompt"],
        ) == ("new preference", True, 0.55, "high", "current voice", 0.75, expected_role[0])
        assert tuple(
            await db_conn.fetchrow("SELECT is_deep_dive, deep_dive_thread_id FROM users WHERE user_id=$1", uid)
        ) == (True, "current research")
        if scenario == "failed":
            assert final == original and header["token_count"] == 43 and header["context_summary"] == "old summary"
        else:
            assert header["token_count"] == 87 and [r[1:] for r in final[-2:]] == [
                ("user", question),
                ("model", answer),
            ]
            assert any(cmd == "editMessageText" and answer in text for cmd, text in wire.actions)
            assert final[:-2] == (original[-4:] if scenario == "compacted" else original) + extra
            from app.handlers.retry_requests import StaleRetryRequest, current_request, retry_history

            logical = current_request(uid)
            state_at_retry = await chats.get_user_chat(uid)
            assert retry_history(logical, state_at_retry) == state_at_retry.history[:-2]
            await chats.append_chat_exchange(uid, question, answer)
            with pytest.raises(StaleRetryRequest):
                retry_history(logical, await chats.get_user_chat(uid))
            if scenario == "changed_summary":
                assert header["context_summary"] == "Concurrent refinement"
            if scenario == "compacted":
                assert header["context_summary"] != "old summary" and "prior-" in header["context_summary"]
    finally:
        lifecycle._operation_snapshot.reset(token)
        state.purge_user_runtime_state(uid)


@pytest.mark.parametrize("first", [True, False])
async def test_first_materialization_and_a_valid_epoch_zero_do_not_reset_new_preferences(db_conn, first):
    from app.repos.chat_turns import save_chat_turn

    uid = 917044
    await db_conn.execute("INSERT INTO users(user_id,is_authorized) VALUES($1,1)", uid)
    if not first:
        await db_conn.execute("INSERT INTO chats(user_id,token_count,memory_epoch,model) VALUES($1,0,0,NULL)", uid)
    loaded = await chats.get_user_chat(uid)
    epoch = await chats.ensure_chat_generation(uid, expected_epoch=None if first else 0)
    assert epoch is not None
    if not first:
        assert epoch == 0
        await db_conn.execute(
            "UPDATE chats SET model='concurrent model',system_prompt='concurrent prompt' WHERE user_id=$1", uid
        )
    loaded.history = [{"role": "user", "parts": ["A"]}, {"role": "model", "parts": ["B"]}]
    loaded.token_count = 3
    assert await save_chat_turn(uid, loaded, input_length=0, previous_summary=None, expected_epoch=epoch) == "saved"
    header = await db_conn.fetchrow(
        "SELECT memory_epoch,model,system_prompt,token_count FROM chats WHERE user_id=$1", uid
    )
    assert tuple(header) == (
        epoch,
        loaded.model if first else "concurrent model",
        None if first else "concurrent prompt",
        3,
    )
    assert [
        r["content"]
        for r in await db_conn.fetch("SELECT content FROM active_chat_messages WHERE user_id=$1 ORDER BY id", uid)
    ] == ["A", "B"]


async def test_recovery_append_replacement_and_commit_failure_are_scoped(db_conn):
    import asyncpg

    from app.repos.chat_turns import save_chat_turn

    uid = 917045
    await db_conn.execute("INSERT INTO users(user_id,is_authorized) VALUES($1,1)", uid)
    await db_conn.execute(
        "INSERT INTO chats(user_id,token_count,ltm_enabled,context_summary) VALUES($1,5,true,'summary')", uid
    )
    await db_conn.execute("INSERT INTO active_chat_messages(user_id,role,content) VALUES($1,'user','earlier')", uid)

    async def rows():
        return [
            tuple(r)
            for r in await db_conn.fetch(
                "SELECT id,role,content FROM active_chat_messages WHERE user_id=$1 ORDER BY id", uid
            )
        ]

    original = await rows()
    before = await chats.get_user_chat(uid)
    before.history.append({"role": "model", "parts": ["recover partial"]})
    assert (
        await save_chat_turn(
            uid, before, expected_epoch=before.memory_epoch, previous_summary="summary", input_length=2, complete=False
        )
        == "saved"
    )
    recovered = await rows()
    assert recovered[:1] == original and recovered[1][1:] == ("model", "recover partial")
    assert await db_conn.fetchval("SELECT token_count FROM chats WHERE user_id=$1", uid) == 5
    snapshot = await chats.get_user_chat(uid)
    snapshot.history = [{"role": "user", "parts": ["replacement"]}, {"role": "model", "parts": ["new reply"]}]
    snapshot.token_count = 12
    await chats.append_chat_exchange(uid, "someone else's turn", "do not delete")
    committed = await rows()
    assert committed[:2] == recovered and [r[2] for r in committed[2:]] == ["someone else's turn", "do not delete"]
    assert (
        await save_chat_turn(
            uid, snapshot, expected_epoch=snapshot.memory_epoch, previous_summary="summary", input_length=0
        )
        == "stale_retry"
    )
    assert await rows() == committed
    assert tuple(await db_conn.fetchrow("SELECT token_count,context_summary FROM chats WHERE user_id=$1", uid)) == (
        5,
        "summary",
    )
    current = await chats.get_user_chat(uid)
    current.history = current.history[:-2] + snapshot.history
    current.token_count = 12
    assert (
        await save_chat_turn(
            uid, current, expected_epoch=current.memory_epoch, previous_summary="summary", input_length=2
        )
        == "saved"
    )
    replaced = await rows()
    assert replaced[:2] == recovered and [r[2] for r in replaced[2:]] == ["replacement", "new reply"]
    assert replaced[-1][0] != committed[-1][0]
    await chats.append_chat_exchange(uid, "next question", "next reply")
    latest = await rows()
    assert latest[:-2] == replaced and [r[2] for r in latest[-2:]] == ["next question", "next reply"]
    state_before = await chats.get_user_chat(uid)
    old_mark = (state_before._original_length, state_before._history_tail_id)
    state_before.history = [
        {"role": "user", "parts": ["not committed"]},
        {"role": "model", "parts": ["deferred failure"]},
    ]
    state_before.token_count = 99
    await db_conn.execute("""CREATE FUNCTION reject_deferred_turn() RETURNS trigger LANGUAGE plpgsql AS $fn$ BEGIN RAISE EXCEPTION 'synthetic deferred error'; END $fn$;
        CREATE CONSTRAINT TRIGGER reject_deferred_turn AFTER INSERT ON active_chat_messages DEFERRABLE INITIALLY DEFERRED
        FOR EACH ROW WHEN (NEW.content='deferred failure') EXECUTE FUNCTION reject_deferred_turn()""")
    with pytest.raises(asyncpg.RaiseError, match="synthetic deferred error"):
        await save_chat_turn(
            uid, state_before, expected_epoch=state_before.memory_epoch, previous_summary="summary", input_length=0
        )
    assert await rows() == latest and (state_before._original_length, state_before._history_tail_id) == old_mark
    assert await db_conn.fetchval("SELECT token_count FROM chats WHERE user_id=$1", uid) == 12
    assert await chats.set_ltm_enabled(uid, False) != state_before.memory_epoch
    assert (
        await save_chat_turn(
            uid, state_before, expected_epoch=state_before.memory_epoch, previous_summary="summary", input_length=0
        )
        == "stale"
    )
    assert await rows() == latest


async def test_overlapping_compactions_preserve_both_legitimate_pairs_without_resurrecting_old_rows(db_conn):
    from app.repos.chat_turns import save_chat_turn

    uid = 917049
    await db_conn.execute("INSERT INTO users(user_id,is_authorized) VALUES($1,1)", uid)
    await db_conn.execute("INSERT INTO chats(user_id,context_summary,token_count) VALUES($1,'same summary',4)", uid)
    await db_conn.execute(
        """INSERT INTO active_chat_messages(user_id,role,content) SELECT $1,'user','old '||i FROM generate_series(1,8) i""",
        uid,
    )
    first = await chats.get_user_chat(uid)
    second = await chats.get_user_chat(uid)
    for chat, part in [(first, "A"), (second, "B")]:
        chat.history = chat.history[-4:] + [
            {"role": "user", "parts": [part]},
            {"role": "model", "parts": [part + " reply"]},
        ]

    async def write(c):
        return await save_chat_turn(
            uid, c, input_length=8, dropped=4, previous_summary="same summary", expected_epoch=c.memory_epoch
        )

    assert await write(first) == "saved"
    assert await write(second) == "kept_newer_summary"
    assert [
        r["content"]
        for r in await db_conn.fetch("SELECT content FROM active_chat_messages WHERE user_id=$1 ORDER BY id", uid)
    ] == ["old 5", "old 6", "old 7", "old 8", "A", "A reply", "B", "B reply"]


@pytest.mark.parametrize("right", ["revoked", "blocked", "other_owner", "metadata", "shared"])
async def test_late_turn_uses_current_actor_and_never_saves_a_metadata_only_projection(db_conn, right):
    from app.repos.chat_turns import save_chat_turn

    uid, peer = 917091, 917092
    await db_conn.execute("INSERT INTO users(user_id,is_authorized) VALUES($1,1),($2,1)", uid, peer)
    await db_conn.execute(
        "INSERT INTO chats(user_id,token_count,model,memory_epoch) VALUES($1,1,'old',7),($2,2,'other',7)", uid, peer
    )
    state = await chats.get_user_chat(uid, include_history=right != "metadata")
    if right == "shared":
        state = await chats.get_shared_turn_state(uid, (-42000, 8))
        state._history_owner_id = uid
    if right == "revoked":
        await db_conn.execute("UPDATE users SET is_authorized=0 WHERE user_id=$1", uid)
    if right == "blocked":
        await db_conn.execute("UPDATE chats SET private_data_blocked=true WHERE user_id=$1", uid)
    state.history += [{"role": "user", "parts": ["question"]}, {"role": "model", "parts": ["late"]}]
    state.token_count = 73
    assert (
        await save_chat_turn(
            peer if right == "other_owner" else uid, state, expected_epoch=7, previous_summary=None, input_length=0
        )
        == "stale"
    )
    assert not await db_conn.fetchval(
        "SELECT count(*) FROM active_chat_messages WHERE user_id=ANY($1::bigint[])", [uid, peer]
    )
    assert [
        r[0]
        for r in await db_conn.fetch(
            "SELECT token_count FROM chats WHERE user_id=ANY($1::bigint[]) ORDER BY user_id", [uid, peer]
        )
    ] == [1, 2]


@pytest.mark.parametrize("peer_initialized", [False, True])
async def test_failed_first_regular_turn_normalizes_legacy_defaults_only_if_still_unclaimed(db_conn, peer_initialized):
    from app.repos.chat_turns import save_chat_turn

    uid = 917093
    await db_conn.execute("INSERT INTO users(user_id,is_authorized,is_deep_dive) VALUES($1,1,true)", uid)
    await db_conn.execute(
        "INSERT INTO chats(user_id,token_count,model,system_prompt,search_enabled,temperature,ltm_enabled,live_voice_name) VALUES($1,NULL,'obsolete','obsolete prompt',true,0.91,false,'worth keeping')",
        uid,
    )
    old = await chats.get_user_chat(uid)
    epoch = await chats.ensure_chat_generation(uid, expected_epoch=None)
    assert epoch is not None and old.history == []
    if peer_initialized:
        result, _ = await chats.set_chat_role(uid, "teacher")
        assert result == "changed"
    before = await db_conn.fetchrow(
        "SELECT model,system_prompt,search_enabled,temperature FROM chats WHERE user_id=$1", uid
    )
    assert (
        await save_chat_turn(uid, old, expected_epoch=epoch, previous_summary=None, input_length=0, complete=False)
        == "saved"
    )
    after = await db_conn.fetchrow(
        "SELECT model,system_prompt,search_enabled,temperature FROM chats WHERE user_id=$1", uid
    )
    assert tuple(after) == (tuple(before) if peer_initialized else (old.model, None, False, None))
    assert tuple(
        await db_conn.fetchrow("SELECT token_count,ltm_enabled,live_voice_name FROM chats WHERE user_id=$1", uid)
    ) == (0, False, "worth keeping")
    assert await db_conn.fetchval("SELECT is_deep_dive FROM users WHERE user_id=$1", uid)


async def test_standard_turn_needs_no_permission_to_set_preferences_or_delete_transcript(
    db_conn, contract_database_url, monkeypatch
):
    from uuid import uuid4

    import asyncpg

    from app.database import db_manager
    from app.repos.chat_turns import save_chat_turn

    uid = 917094
    await db_conn.execute("INSERT INTO users(user_id,is_authorized) VALUES($1,1)", uid)
    await db_conn.execute(
        "INSERT INTO chats(user_id,model,token_count,search_enabled) VALUES($1,'registered',9,true)", uid
    )
    await db_conn.execute("INSERT INTO active_chat_messages(user_id,role,content) VALUES($1,'user','first')", uid)
    chat = await chats.get_user_chat(uid)
    chat.history += [{"role": "user", "parts": ["keep preference"]}, {"role": "model", "parts": ["answer"]}]
    chat.token_count = 35
    role = "turn_bounds_" + uuid4().hex
    await db_conn.execute(f'CREATE ROLE "{role}" NOLOGIN NOSUPERUSER NOBYPASSRLS')
    try:
        await db_conn.execute(
            f'GRANT USAGE ON SCHEMA public TO "{role}"; GRANT SELECT ON users,chats,active_chat_messages TO "{role}"; GRANT UPDATE(deep_dive_thread_id) ON users TO "{role}"; GRANT UPDATE(token_count,context_summary) ON chats TO "{role}"; GRANT USAGE ON SEQUENCE active_chat_messages_id_seq TO "{role}"'
        )

        async def assume(conn):
            await conn.execute(f'SET ROLE "{role}"')

        async with asyncpg.create_pool(contract_database_url, min_size=1, max_size=1, setup=assume) as pool:
            monkeypatch.setattr(db_manager, "pool", pool)
            assert not await pool.fetchval(
                "SELECT has_column_privilege(current_user,'public.chats','system_prompt','UPDATE') OR has_column_privilege(current_user,'public.chats','model','UPDATE') OR has_table_privilege(current_user,'public.active_chat_messages','DELETE')"
            )
            with pytest.raises(asyncpg.InsufficientPrivilegeError):
                await save_chat_turn(uid, chat, expected_epoch=chat.memory_epoch, previous_summary=None, input_length=1)
            assert await db_conn.fetchval("SELECT token_count FROM chats WHERE user_id=$1", uid) == 9
            assert await db_conn.fetchval("SELECT count(*) FROM active_chat_messages WHERE user_id=$1", uid) == 1
            await db_conn.execute(f'GRANT INSERT ON active_chat_messages TO "{role}"')
            assert (
                await save_chat_turn(uid, chat, expected_epoch=chat.memory_epoch, previous_summary=None, input_length=1)
                == "saved"
            )
        assert tuple(
            await db_conn.fetchrow("SELECT model,token_count,search_enabled FROM chats WHERE user_id=$1", uid)
        ) == ("registered", 35, True)
        assert [
            r["content"]
            for r in await db_conn.fetch("SELECT content FROM active_chat_messages WHERE user_id=$1 ORDER BY id", uid)
        ] == ["first", "keep preference", "answer"]
    finally:
        await db_conn.execute(f'DROP OWNED BY "{role}"; DROP ROLE "{role}"')
