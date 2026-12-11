"""An actual manually entered Telegram role is created and applied exactly once per accepted preview."""

import asyncio
from itertools import count
from uuid import uuid4

import asyncpg
import pytest
from telegram import Update
from telegram.ext import Application

from app import state
from app.database import db_manager, set_user_context
from app.handlers import callbacks, cb_roles, commands, messages
from app.metrics import role_conv_metrics
from app.update_processor import UserScopedUpdateProcessor
from tests.integration.contracts.test_group_regular_context import Wire, until
from tests.integration.contracts.test_role_change_receipts import wait_for_lock

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]
UID = 796710
TITLE = "Смотритель № 7"
PROMPT = "Назови дату и номер экспоната. " * 8 + "Задай один вопрос."


@pytest.fixture
async def bot(db_conn, contract_database_url, monkeypatch, request):
    role = "manual_role_" + uuid4().hex
    await db_conn.execute(f'CREATE ROLE "{role}" NOSUPERUSER NOBYPASSRLS NOLOGIN')
    try:
        await db_conn.execute(
            f'GRANT USAGE ON SCHEMA public TO "{role}"; '
            f'GRANT SELECT,INSERT,UPDATE,DELETE ON users,chats,user_roles,user_state,private_data_leases TO "{role}"; '
            f'GRANT INSERT ON active_chat_messages TO "{role}"; GRANT USAGE ON ALL SEQUENCES IN SCHEMA public TO "{role}"'
        )

        async def assume(conn):
            await conn.execute(f'SET ROLE "{role}"')

        async with asyncpg.create_pool(contract_database_url, min_size=1, max_size=5, setup=assume) as pool:
            assert not await pool.fetchval(
                "SELECT rolsuper OR rolbypassrls OR has_table_privilege(current_user,'active_chat_messages','SELECT') "
                "FROM pg_roles WHERE rolname=current_user"
            )
            ordinary = getattr(request, "param", None) == "ordinary"
            if ordinary:
                monkeypatch.setitem(globals(), "UID", uuid4().int >> 80)
                await db_conn.execute(f'GRANT SELECT,DELETE ON active_chat_messages TO "{role}"')
            monkeypatch.setattr(db_manager, "pool", pool)
            monkeypatch.setattr(db_manager, "_user_auth_cache", {})
            monkeypatch.setattr(state, "_schedule_persist", lambda _: None)

            class ManualWire(Wire):
                reject_next_receipt = False
                hold_next_ack = False

                async def do_request(self, url, method, request_data=None, *args, **kwargs):
                    fields = request_data.parameters if request_data else {}
                    if self.hold_next_ack and url.endswith("/answerCallbackQuery"):
                        self.hold_next_ack = False
                        self.ack_held.set()
                        await self.release_ack.wait()
                    if (
                        self.reject_next_receipt
                        and url.endswith("/editMessageText")
                        and "сохранена и применена" in fields.get("text", "")
                    ):
                        self.reject_next_receipt = False
                        return (
                            400,
                            b'{"ok":false,"error_code":400,"description":"Bad Request: message to edit not found"}',
                        )
                    return await super().do_request(url, method, request_data, *args, **kwargs)

            wire = ManualWire()
            wire.ack_held, wire.release_ack = asyncio.Event(), asyncio.Event()
            builder = (
                Application.builder()
                .token("123:local")
                .request(wire)
                .get_updates_request(wire)
                .job_queue(None)
                .updater(None)
            )
            if ordinary:
                builder = builder.concurrent_updates(UserScopedUpdateProcessor(8))
            app = builder.build()

            async def dispatch(payload):
                update = Update.de_json(payload, app.bot)
                operation = app.process_update(update)
                if ordinary:
                    await app.update_processor.process_update(update, operation)
                else:
                    await operation

            commands.register(app)
            callbacks.register(app)
            messages.register(app)
            n = count(10)
            user = {"id": UID, "is_bot": False, "first_name": "Fixture", "language_code": "ru"}

            async def send(value, *, cmd=False):
                i = next(n)
                old = len(wire.out)
                msg = {"message_id": i, "date": 1, "chat": {"id": UID, "type": "private"}, "from": user, "text": value}
                if cmd:
                    msg["entities"] = [{"type": "bot_command", "offset": 0, "length": len(value)}]
                await dispatch({"update_id": i, "message": msg})
                await until(lambda: len(wire.out) > old)
                return max(mid for uid, mid in wire.out if uid == UID)

            def issued(mid, prefix):
                keys = [k for k in wire.keyboards[UID, mid] if k == prefix or k.startswith(prefix + ":")]
                assert len(keys) == 1
                return wire.out[UID, mid].copy(), keys[0]

            async def click(button):
                msg, key = button
                i = next(n)
                event = {"id": str(i), "from": user, "chat_instance": "fixture", "message": msg, "data": key}
                await dispatch({"update_id": i, "callback_query": event})
                await until(lambda: any(cb == str(i) for cb, _ in wire.acks))
                return next(t for cb, t in wire.acks if cb == str(i))

            async def draft(text):
                hub = await send("/roles", cmd=True)
                await click(issued(hub, "role_create_manual"))
                await until(lambda: any(k.startswith("role_manual_cancel:") for k in wire.keyboards[UID, hub]))
                title = await send(TITLE)
                assert TITLE in wire.out[UID, title]["text"]
                preview = await send(text)
                assert text[:200] in wire.out[UID, preview]["text"]
                return preview, issued(preview, "role_manual_save"), issued(preview, "role_manual_cancel")

            async with app:
                await app.start()
                try:
                    yield wire, draft, click, send, issued
                finally:
                    await app.stop()
    finally:
        await db_conn.execute(f'DROP OWNED BY "{role}"; DROP ROLE "{role}"')


@pytest.mark.parametrize(
    "case",
    [
        "ordinary",
        "new-chat",
        "legacy",
        "repeat",
        "two-drafts",
        "cancel",
        "peer",
        "rollback",
        "unknown",
        "old-card",
        "cancel-during-ack",
        "save-during-ack",
    ],
)
async def test_manual_role_commit_agrees_with_real_preview_and_settings(db_conn, bot, monkeypatch, case):
    wire, draft, click, _, _ = bot
    await db_conn.execute("INSERT INTO users(user_id,is_authorized) VALUES($1,1)", UID)
    if case != "new-chat":
        await db_conn.execute(
            "INSERT INTO chats(user_id,token_count,system_prompt,thinking_level,context_summary,ltm_enabled) "
            "VALUES($1,$2,'prior','low','summary',false)",
            UID,
            None if case == "legacy" else 31,
        )
        await db_conn.execute("INSERT INTO active_chat_messages(user_id,role,content) VALUES($1,'user','older')", UID)
    if case == "rollback":
        await db_conn.execute("""CREATE FUNCTION reject_manual() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN RAISE EXCEPTION 'synthetic deferred failure'; END $$;
            CREATE CONSTRAINT TRIGGER reject_manual_role AFTER INSERT ON user_roles DEFERRABLE INITIALLY DEFERRED
            FOR EACH ROW EXECUTE FUNCTION reject_manual()""")
    sent = []
    if case == "unknown":
        save = cb_roles.save_telegram_manual_role

        async def lose_ack(*a, **kw):
            assert await save(*a, **kw)
            assert await db_conn.fetchval("SELECT system_prompt FROM chats WHERE user_id=$1", UID) == PROMPT
            assert await db_conn.fetchval("SELECT count(*) FROM user_roles WHERE user_id=$1", UID) == 1
            sent.append("committed")
            raise OSError("synthetic lost acknowledgement")

        monkeypatch.setattr(cb_roles, "save_telegram_manual_role", lose_ack)
    before = role_conv_metrics.role_metrics.custom_roles_created
    preview, button, cancel = await draft(PROMPT)
    assert PROMPT not in wire.out[UID, preview]["text"]
    if case == "old-card":
        wire.reject_next_receipt = True
    if case in ("cancel-during-ack", "save-during-ack"):
        wire.hold_next_ack = True
        paused = asyncio.create_task(click(button))
        try:
            await asyncio.wait_for(wire.ack_held.wait(), 5)
            if case == "cancel-during-ack":
                assert "отменено" in await click(cancel)
                await until(lambda: "role_create_manual" in wire.keyboards[UID, preview])
            else:
                await click(button)
            confirmed_card = wire.out[UID, preview]["text"]
        finally:
            wire.release_ack.set()
        await asyncio.wait_for(paused, 5)
        assert wire.out[UID, preview]["text"] == confirmed_card
        assert "данные роли не найдены" not in confirmed_card.lower()
    elif case == "cancel":
        assert "отменено" in await click(cancel)
        assert "устарел" in await click(button)
    else:
        if case == "peer":
            async with db_manager.pool.acquire() as peer:
                async with peer.transaction():
                    await set_user_context(UID, False, conn=peer)
                    pid = await peer.fetchval("SELECT pg_backend_pid()")
                    await peer.execute(
                        "UPDATE chats SET thinking_level='high',context_summary='later' WHERE user_id=$1", UID
                    )
                    await peer.execute(
                        "INSERT INTO active_chat_messages(user_id,role,content) VALUES($1,'user','later')", UID
                    )
                    work = asyncio.create_task(click(button))
                    await until(lambda: bool(state.get_user_state(UID)._interaction_tasks))
                    assert await wait_for_lock(db_conn, pid)
                await work
        else:
            await click(button)
        await until(lambda: not state.get_user_state(UID)._interaction_tasks)
        received = wire.out[UID, preview]["text"]
        if case == "old-card":
            assert "сохранена и применена" not in received
            complete = [
                text
                for kind, chat, _, text in wire.ledger
                if kind == "sendMessage" and chat == UID and "сохранена и применена" in text
            ]
            assert len(complete) == 1 and not wire.reject_next_receipt
            received = complete[0]
            assert "устарел" in await click(button)
        assert ("сохранена и применена" in received) == (case not in ("rollback", "unknown"))
        assert ("подтвердить" in received) == (case in ("rollback", "unknown"))
        if case in ("repeat", "rollback", "unknown"):
            assert "устарел" in await click(button)
            assert wire.out[UID, preview]["text"] == received
        elif case == "two-drafts":
            _, again, _ = await draft("Независимая инструкция.")
            await click(again)
            await until(lambda: not state.get_user_state(UID)._interaction_tasks)
    rows = await db_conn.fetch("SELECT title,prompt FROM user_roles WHERE user_id=$1 ORDER BY id", UID)
    expected = [] if case in ("cancel", "cancel-during-ack", "rollback") else [[TITLE, PROMPT]]
    if case == "two-drafts":
        expected.append([TITLE, "Независимая инструкция."])
    assert [list(row) for row in rows] == expected
    assert await db_conn.fetchval("SELECT system_prompt FROM chats WHERE user_id=$1", UID) == (
        expected[-1][1] if expected else "prior"
    )
    assert role_conv_metrics.role_metrics.custom_roles_created - before == len(expected) - (case == "unknown")
    assert sent == (["committed"] if case == "unknown" else [])
    if case != "new-chat":
        fields = await db_conn.fetchrow(
            "SELECT token_count,thinking_level,context_summary,ltm_enabled FROM chats WHERE user_id=$1", UID
        )
        assert tuple(fields) == (
            0 if case == "legacy" else 31,
            "high" if case == "peer" else "low",
            "later" if case == "peer" else "summary",
            False,
        )
    assert [
        r[0] for r in await db_conn.fetch("SELECT content FROM active_chat_messages WHERE user_id=$1 ORDER BY id", UID)
    ] == ([] if case == "new-chat" else ["older", "later"] if case == "peer" else ["older"])


async def test_generated_role_preview_and_its_retry_do_not_need_prior_chat_messages(db_conn, bot, monkeypatch):
    from app.prompt_registry import get_registry
    from app.runtime_settings import lifecycle
    from app.runtime_settings.store import SettingsSnapshot

    wire, _, click, send, issued = bot
    model = "gemini-2.5-flash"
    new_instruction = "Задай вопрос о номере экспоната."
    old_text = "Эта реплика принадлежит старому чату."
    await db_conn.execute("INSERT INTO users(user_id,is_authorized) VALUES($1,1)", UID)
    await db_conn.execute("INSERT INTO chats(user_id,model,token_count) VALUES($1,$2,31)", UID, model)
    await db_conn.execute("INSERT INTO active_chat_messages(user_id,role,content) VALUES($1,'user',$2)", UID, old_text)
    requests = []

    async def resolve(preferred):
        assert preferred == model
        return {"api_key": "fixture"}, model, None

    async def complete(credential, history, chosen, *, system_instruction, user_id, chat_id):
        requests.append((chosen, history, system_instruction, user_id, chat_id))
        return '{"title":"Смотритель","purpose":"Найти экспонат","prompt":"Спроси номер."}', 7

    monkeypatch.setattr("app.handlers.ai_core._resolve_ai_request", resolve)
    monkeypatch.setattr("app.handlers.ai_core._get_ai_response", complete)
    snapshot = lifecycle._operation_snapshot.set(SettingsSnapshot(1, {}))
    try:
        hub = await send("/roles", cmd=True)
        await click(issued(hub, "role_create"))
        await until(lambda: any(k.startswith("role_create_cancel:") for k in wire.keyboards[UID, hub]))
        first = await send(new_instruction)
        await until(lambda: any(k.startswith("role_custom_retry:") for k in wire.keyboards.get((UID, first), ())))
        retry = issued(first, "role_custom_retry")
        await click(retry)
        await until(
            lambda: any(
                mid > first and any(k.startswith("role_custom_retry:") for k in keys)
                for (_, mid), keys in wire.keyboards.items()
            )
        )
        last = max(mid for (uid, mid) in wire.keyboards if uid == UID)
        assert wire.out[UID, first]["text"] == wire.out[UID, last]["text"]
        assert "Смотритель" in wire.out[UID, first]["text"] and issued(last, "role_custom_retry")[1] != retry[1]
        prompt = get_registry().get("prompt_engineer")
        assert prompt is not None
        assert requests == [(model, [{"role": "user", "parts": [new_instruction]}], prompt.text, UID, UID)] * 2
        assert await db_conn.fetchval("SELECT content FROM active_chat_messages WHERE user_id=$1", UID) == old_text
    finally:
        lifecycle._operation_snapshot.reset(snapshot)


@pytest.mark.parametrize("bot", ["ordinary"], indirect=True)
@pytest.mark.parametrize(
    "case",
    [
        "early-retry",
        "early-apply",
        "early-save",
        "early-cancel",
        "lost-apply",
        "lost-held-notice",
        "rejected",
        "unseen",
        "unseen-failed-notice",
    ],
)
async def test_generated_role_buttons_follow_the_displayed_preview(db_conn, bot, monkeypatch, case):
    from unittest.mock import AsyncMock

    from telegram.error import TimedOut

    from app.i18n import t
    from app.runtime_settings import lifecycle
    from app.runtime_settings.store import SettingsSnapshot

    wire, _, click, send, issued = bot
    await db_conn.execute("INSERT INTO users(user_id,is_authorized) VALUES($1,1)", UID)
    await db_conn.execute("INSERT INTO chats(user_id,system_prompt,token_count) VALUES($1,'prior',21)", UID)
    await db_conn.execute("INSERT INTO active_chat_messages(user_id,role,content) VALUES($1,'user','older')", UID)
    response = '{"title":"Смотритель","purpose":"Найти экспонат","prompt":"Спроси номер."}'
    provider = AsyncMock(return_value=(response, 7))
    monkeypatch.setattr(
        "app.handlers.ai_core._resolve_ai_request",
        AsyncMock(return_value=({"api_key": "fixture"}, "gemini-2.5-flash", None)),
    )
    monkeypatch.setattr("app.handlers.ai_core._get_ai_response", provider)
    apply = AsyncMock(wraps=cb_roles.update_user_chat)
    save = AsyncMock(wraps=cb_roles.save_telegram_manual_role)
    monkeypatch.setattr(cb_roles, "update_user_chat", apply)
    monkeypatch.setattr(cb_roles, "save_telegram_manual_role", save)
    transport = wire.do_request
    publishing, release = asyncio.Event(), asyncio.Event()
    attempts = 0
    notice_attempts = 0
    first = None
    notice_received = asyncio.Event()
    notice_release = asyncio.Event()

    async def receive(url, method, request_data=None, *args, **kwargs):
        nonlocal attempts, first, notice_attempts
        fields = request_data.parameters if request_data else {}
        markup = fields.get("reply_markup") or {}
        is_preview = url.endswith("/editMessageText") and any(
            b.get("callback_data", "").startswith("role_custom_retry:")
            for row in markup.get("inline_keyboard", ())
            for b in row
        )
        if is_preview:
            attempts += 1
            if attempts == 1:
                first = fields["message_id"]
        is_notice = url.endswith("/sendMessage") and fields["text"] == t("role.preview_unconfirmed")
        if is_notice:
            notice_attempts += 1
            if case == "unseen-failed-notice":
                notice_received.set()
                raise TimedOut("fixture, optional notice also unconfirmed")
        if is_preview and attempts == 1 and (case == "rejected" or case.startswith("unseen")):
            publishing.set()
            if case.startswith("unseen"):
                raise TimedOut("fixture, no visible message")
            return 400, b'{"ok":false,"error_code":400,"description":"Bad Request: cannot edit message"}'
        result = await transport(url, method, request_data, *args, **kwargs)
        if is_notice:
            notice_received.set()
            if case == "lost-held-notice":
                await notice_release.wait()
        if url.endswith("/editMessageText") and not markup:
            wire.keyboards.pop((UID, fields["message_id"]), None)
        if is_preview and attempts == 1:
            publishing.set()
            if case.startswith("lost-"):
                raise TimedOut("fixture, Telegram already accepted this edit")
            await release.wait()
        return result

    monkeypatch.setattr(wire, "do_request", receive)
    snapshot = lifecycle._operation_snapshot.set(SettingsSnapshot(1, {}))
    try:
        hub = await send("/roles", cmd=True)
        await click(issued(hub, "role_create"))
        await until(lambda: any(k.startswith("role_create_cancel:") for k in wire.keyboards[UID, hub]))
        await send("Создай смотрителя музея.")
        await asyncio.wait_for(publishing.wait(), 3)
        assert first is not None
        uncertain = case.startswith(("lost-", "unseen"))
        if uncertain:
            await asyncio.wait_for(notice_received.wait(), 3)
        if case == "rejected" or case.startswith("unseen"):
            await until(lambda: not state.get_user_state(UID)._interaction_tasks)
            assert not wire.keyboards.get((UID, first))
            assert wire.out[UID, first]["text"] == t(
                "role.generation_error" if case == "rejected" else "role.generating"
            )
            if case == "unseen":
                assert wire.out[UID, max(mid for uid, mid in wire.out if uid == UID)]["text"] == t(
                    "role.preview_unconfirmed"
                )
        else:
            action = "apply" if case == "lost-held-notice" else case.split("-")[1]
            button = issued(first, "role_create_cancel" if action == "cancel" else "role_custom_" + action)
            await asyncio.wait_for(click(button), 5)
            receipt = wire.out[UID, first]["text"]
            if action == "retry":
                await until(lambda: any(mid > first and keys for (_, mid), keys in wire.keyboards.items()))
                last = max(mid for uid, mid in wire.keyboards if uid == UID)
                assert issued(last, "role_custom_retry")[1] != button[1]
                assert wire.out[UID, last]["text"] == receipt
            elif action == "apply":
                assert "применена" in receipt
            elif action == "save":
                assert receipt == "💾 Роль сохранена и применена."
            else:
                assert issued(first, "role_create") and "Роли" in receipt
            if action in ("retry", "apply", "save"):
                assert "устарел" in await click(button)
                assert wire.out[UID, first]["text"] == receipt
        assert notice_attempts == int(uncertain)
        assert (attempts, provider.await_count) == ((2, 2) if case == "early-retry" else (1, 1))
        assert apply.await_count == int(case in ("early-apply", "lost-apply", "lost-held-notice"))
        assert save.await_count == int(case == "early-save")
        assert await db_conn.fetchval("SELECT count(*) FROM user_roles WHERE user_id=$1", UID) == save.await_count
        assert await db_conn.fetchval("SELECT system_prompt FROM chats WHERE user_id=$1", UID) == (
            "Спроси номер." if apply.await_count or save.await_count else "prior"
        )
        assert await db_conn.fetchval("SELECT content FROM active_chat_messages WHERE user_id=$1", UID) == "older"
    finally:
        release.set()
        notice_release.set()
        lifecycle._operation_snapshot.reset(snapshot)


@pytest.mark.parametrize("bot", ["ordinary"], indirect=True)
@pytest.mark.parametrize("case", ["pending-edit", "pending-notice", "no-preview", "cancel-during-generation"])
async def test_retry_owns_generation_until_its_next_visible_preview(db_conn, bot, monkeypatch, case):
    from unittest.mock import AsyncMock

    from telegram.error import TimedOut

    from app.i18n import t
    from app.runtime_settings import lifecycle
    from app.runtime_settings.store import SettingsSnapshot

    wire, _, click, send, issued = bot
    await db_conn.execute("INSERT INTO users(user_id,is_authorized) VALUES($1,1)", UID)
    await db_conn.execute("INSERT INTO chats(user_id,system_prompt,token_count) VALUES($1,'prior',21)", UID)
    await db_conn.execute("INSERT INTO active_chat_messages(user_id,role,content) VALUES($1,'user','older')", UID)
    entered, cleanup, barrier, release = (asyncio.Event() for _ in range(4))
    calls = 0

    async def model(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 2:
            entered.set()
            if case == "no-preview":
                return "unparseable fixture", 7
            if case == "cancel-during-generation":
                try:
                    await asyncio.Future()
                finally:
                    cleanup.set()
                    await release.wait()
        return '{"title":"Смотритель","purpose":"Музей","prompt":"Спроси номер."}', 7

    monkeypatch.setattr(
        "app.handlers.ai_core._resolve_ai_request",
        AsyncMock(return_value=({"api_key": "fixture"}, "gemini-2.5-flash", None)),
    )
    monkeypatch.setattr("app.handlers.ai_core._get_ai_response", model)
    write = AsyncMock(wraps=cb_roles.update_user_chat)
    monkeypatch.setattr(cb_roles, "update_user_chat", write)
    real_request = wire.do_request
    cards = []

    async def telegram_request(url, method, request_data=None, *args, **kwargs):
        fields = request_data.parameters if request_data else {}
        result = await real_request(url, method, request_data, *args, **kwargs)
        if url.endswith("/editMessageText") and any(
            b.get("callback_data", "").startswith("role_custom_retry:")
            for row in (fields.get("reply_markup") or {}).get("inline_keyboard", ())
            for b in row
        ):
            cards.append(fields["message_id"])
            if len(cards) == 2:
                if case == "pending-notice":
                    raise TimedOut("fixture, second edit accepted")
                if case == "pending-edit":
                    barrier.set()
                    await release.wait()
        elif url.endswith("/sendMessage") and fields["text"] == t("role.preview_unconfirmed"):
            barrier.set()
            await release.wait()
        return result

    monkeypatch.setattr(wire, "do_request", telegram_request)
    pinned = lifecycle._operation_snapshot.set(SettingsSnapshot(1, {}))
    operation = None
    try:
        hub = await send("/roles", cmd=True)
        await click(issued(hub, "role_create"))
        await until(lambda: any(k.startswith("role_create_cancel:") for k in wire.keyboards[UID, hub]))
        await send("Придумай музейного смотрителя.")
        await until(lambda: bool(cards))
        retry = issued(cards[0], "role_custom_retry")
        operation = asyncio.create_task(click(retry))
        await asyncio.wait_for(entered.wait(), 5)
        if case == "cancel-during-generation":
            operation.cancel()
            await asyncio.wait_for(cleanup.wait(), 5)
            assert not operation.done()
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(operation, 5)
            assert state.get_user_state(UID).interaction is None
        elif case == "no-preview":
            await asyncio.wait_for(operation, 5)
            assert any(m["text"] == t("role.generation_failed") for m in wire.out.values())
        else:
            await asyncio.wait_for(barrier.wait(), 5)
            apply = issued(cards[1], "role_custom_apply")
            await asyncio.wait_for(click(apply), 3)
            shown = wire.out[UID, cards[1]]["text"]
            assert "применена" in shown and not release.is_set()
            assert "устарел" in await click(apply)
            assert wire.out[UID, cards[1]]["text"] == shown
        succeeded = case.startswith("pending")
        assert (calls, len(cards), write.await_count) == (2, 2 if succeeded else 1, int(succeeded))
        assert await db_conn.fetchval("SELECT system_prompt FROM chats WHERE user_id=$1", UID) == (
            "Спроси номер." if succeeded else "prior"
        )
        assert await db_conn.fetchval("SELECT content FROM active_chat_messages WHERE user_id=$1", UID) == "older"
        assert await db_conn.fetchval("SELECT count(*) FROM private_data_leases WHERE user_id=$1", UID) == 0
    finally:
        release.set()
        if operation is not None:
            await asyncio.gather(operation, return_exceptions=True)
        lifecycle._operation_snapshot.reset(pinned)


@pytest.mark.parametrize("bot", ["ordinary"], indirect=True)
@pytest.mark.parametrize(
    "case",
    [
        "ordinary",
        "zero-epoch",
        "legacy",
        "no-history",
        "second-same-title",
        "peer-branch",
        "retired",
        "denied-save",
        "rollback",
        "unknown-commit",
        "rejected-receipt",
        "lost-receipt",
    ],
)
async def test_save_the_issued_generated_role_atomically(db_conn, bot, monkeypatch, case):
    from unittest.mock import AsyncMock

    from telegram.error import TimedOut

    from app.errors import DatabaseConnectionError
    from app.repos.chats import set_ltm_enabled
    from app.runtime_settings import lifecycle
    from app.runtime_settings.store import SettingsSnapshot

    wire, _, click, send, issued = bot
    await db_conn.execute("INSERT INTO users(user_id,is_authorized) VALUES($1,1)", UID)
    epoch = 0 if case == "zero-epoch" else 27
    await db_conn.execute(
        "INSERT INTO chats(user_id,token_count,memory_epoch,system_prompt,thinking_level,context_summary,ltm_enabled) "
        "VALUES($1,$2,$3,'previous','low','old summary',true)",
        UID,
        None if case == "legacy" else 17,
        epoch,
    )
    await db_conn.execute("INSERT INTO active_chat_messages(user_id,role,content) VALUES($1,'user','older')", UID)
    provider = AsyncMock(return_value=('{"title":"Смотритель","purpose":"Музей","prompt":"Спроси номер."}', 7))
    monkeypatch.setattr(
        "app.handlers.ai_core._resolve_ai_request",
        AsyncMock(return_value=({"api_key": "fixture"}, "gemini-2.5-flash", None)),
    )
    monkeypatch.setattr("app.handlers.ai_core._get_ai_response", provider)
    raw_save = cb_roles.save_telegram_manual_role
    saved = AsyncMock(wraps=raw_save)
    monkeypatch.setattr(cb_roles, "save_telegram_manual_role", saved)
    broad = AsyncMock(wraps=cb_roles.update_user_chat)
    monkeypatch.setattr(cb_roles, "update_user_chat", broad)
    before_metric = role_conv_metrics.role_metrics.custom_roles_created

    async def draft():
        hub = await send("/roles", cmd=True)
        await click(issued(hub, "role_create"))
        await until(lambda: any(k.startswith("role_create_cancel:") for k in wire.keyboards[UID, hub]))
        mid = await send("Придумай музейного смотрителя.")
        await until(lambda: any(k.startswith("role_custom_save:") for k in wire.keyboards.get((UID, mid), ())))
        return mid, issued(mid, "role_custom_save")

    pinned = lifecycle._operation_snapshot.set(SettingsSnapshot(1, {}))
    try:
        mid, choice = await draft()
        branch = None
        if case == "retired":
            await set_ltm_enabled(UID, False)
        elif case in ("denied-save", "no-history"):
            db_role = await db_manager.pool.fetchval("SELECT current_user")
            assert db_role.startswith("manual_role_")
            target = "INSERT ON user_roles" if case == "denied-save" else "SELECT ON active_chat_messages"
            await db_conn.execute(f'REVOKE {target} FROM "{db_role}"')
        elif case == "rollback":
            await db_conn.execute("""CREATE FUNCTION reject_generated() RETURNS trigger LANGUAGE plpgsql AS $$
                BEGIN RAISE EXCEPTION 'synthetic deferred rejection'; END $$;
                CREATE CONSTRAINT TRIGGER reject_generated_role AFTER INSERT ON user_roles DEFERRABLE INITIALLY DEFERRED
                FOR EACH ROW EXECUTE FUNCTION reject_generated()""")
        elif case == "unknown-commit":

            async def lose_receipt(*args, **kwargs):
                assert await raw_save(*args, **kwargs)
                assert await db_conn.fetchval("SELECT count(*) FROM user_roles WHERE user_id=$1", UID) == 1
                assert (
                    await db_conn.fetchval("SELECT system_prompt FROM chats WHERE user_id=$1", UID) == "Спроси номер."
                )
                raise DatabaseConnectionError("fixture, committed result not acknowledged")

            saved.side_effect = lose_receipt
        elif case == "rejected-receipt":
            wire.reject_next_receipt = True
        elif case == "lost-receipt":
            real = wire.do_request

            async def lose_edit(url, method, request_data=None, *args, **kwargs):
                result = await real(url, method, request_data, *args, **kwargs)
                if (
                    url.endswith("/editMessageText")
                    and request_data.parameters.get("text") == "💾 Роль сохранена и применена."
                ):
                    raise TimedOut("fixture, edit accepted")
                return result

            monkeypatch.setattr(wire, "do_request", lose_edit)

        if case == "peer-branch":
            branch = await db_conn.fetchval(
                "INSERT INTO conversation_branches(user_id,label,snapshot_history) VALUES($1,'own','[]') RETURNING id",
                UID,
            )
            async with db_manager.pool.acquire() as other:
                async with other.transaction():
                    await set_user_context(UID, False, conn=other)
                    pid = await other.fetchval("SELECT pg_backend_pid()")
                    await other.execute(
                        "UPDATE chats SET branch_id=$2,thinking_level='high',context_summary='new summary',"
                        "token_count=91,system_prompt='newer preference' WHERE user_id=$1",
                        UID,
                        branch,
                    )
                    await other.execute(
                        "INSERT INTO active_chat_messages(user_id,role,content) VALUES($1,'model','later')", UID
                    )
                    work = asyncio.create_task(click(choice))
                    assert await wait_for_lock(db_conn, pid)
                await work
        else:
            await click(choice)
        if case != "retired":
            previous = wire.out[UID, mid]["text"]
            assert "устарел" in await click(choice)
            assert wire.out[UID, mid]["text"] == previous
        if case == "second-same-title":
            _, another = await draft()
            assert another[1] != choice[1]
            await click(another)

        count = 0 if case in ("denied-save", "rollback", "retired") else 2 if case == "second-same-title" else 1
        asset = await db_conn.fetch("SELECT id,title,prompt FROM user_roles WHERE user_id=$1 ORDER BY id", UID)
        assert [(r["title"], r["prompt"]) for r in asset] == [("Смотритель", "Спроси номер.")] * count
        assert len({r["id"] for r in asset}) == count
        fields = await db_conn.fetchrow(
            "SELECT system_prompt, token_count, thinking_level, context_summary, branch_id FROM chats WHERE user_id=$1",
            UID,
        )
        assert tuple(fields) == (
            "Спроси номер." if count else "previous",
            91 if branch else 0 if case == "legacy" else 17,
            "high" if branch else "low",
            "new summary" if branch else "old summary",
            branch,
        )
        assert [
            r[0]
            for r in await db_conn.fetch("SELECT content FROM active_chat_messages WHERE user_id=$1 ORDER BY id", UID)
        ] == (["older", "later"] if branch else ["older"])
        current_epoch = await db_conn.fetchval("SELECT memory_epoch FROM chats WHERE user_id=$1", UID)
        assert (current_epoch != epoch) if case == "retired" else current_epoch == epoch
        assert saved.await_count == (0 if case == "retired" else 2 if case == "second-same-title" else 1)
        broad.assert_not_awaited()
        assert provider.await_count == (2 if case == "second-same-title" else 1)
        assert role_conv_metrics.role_metrics.custom_roles_created - before_metric == (
            0 if case == "unknown-commit" else count
        )
        receipts = [(k, text) for k, _, _, text in wire.ledger if text == "💾 Роль сохранена и применена."]
        if case == "rejected-receipt":
            assert receipts == [("sendMessage", "💾 Роль сохранена и применена.")] and not wire.reject_next_receipt
        elif case in ("denied-save", "rollback", "unknown-commit"):
            assert not receipts and "Не удалось подтвердить" in wire.out[UID, mid]["text"]
        else:
            assert [kind for kind, _ in receipts] == ["editMessageText"] * count
        assert await db_conn.fetchval("SELECT count(*) FROM private_data_leases WHERE user_id=$1", UID) == 0
    finally:
        lifecycle._operation_snapshot.reset(pinned)
