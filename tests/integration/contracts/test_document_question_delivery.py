"""Selected-document streaming must create one editable response in its originating chat."""

import asyncio
import json
from unittest.mock import AsyncMock

import asyncpg
import httpx
import pytest
from telegram import Update
from telegram.error import TimedOut
from telegram.ext import Application

from app import database, state
from app.database import db_manager
from app.handlers import callbacks, messages
from app.i18n import t
from app.middleware import dedup
from app.providers.stream_types import (
    FinishReason,
    GroundingReport,
    ProviderKind,
    RouteUsed,
    StreamCompleted,
    TextDelta,
    TokenUsage,
)
from app.response_delivery.delivery import TelegramResponseDelivery
from app.utils import heartbeat
from tests.integration.contracts.test_telegram_settings_reads import MenuWire

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]
UID, INCOMING, TOPIC = 884995, 72, 133
DOC, STAGE = "The pilot is in Hangar 9.", "📄 Читаю документ..."


class DocumentWire(MenuWire):
    def __init__(self, chat, mode):
        super().__init__()
        self.chat, self.mode = chat, mode
        self.owned, self.sent = {71}, []
        self.applied = {}
        self.answer = None

    async def do_request(self, url, method, request_data=None, *args, **kwargs):
        op = url.rsplit("/", 1)[-1]
        if op == "getMe":
            return await super().do_request(url, method, request_data, *args, **kwargs)
        if op not in ("editMessageText", "sendMessage"):
            assert op in {"answerCallbackQuery", "sendChatAction", "setMessageReaction"}
            return 200, b'{"ok":true,"result":true}'
        p = request_data.parameters
        self.calls.append((op, p))
        if op == "editMessageText" and p["message_id"] not in self.owned:
            return 403, b'{"ok":false,"error_code":403,"description":"Message is not owned by bot"}'
        if op == "sendMessage" and p["text"] == STAGE:
            if self.mode.startswith("flood"):
                return (
                    429,
                    b'{"ok":false,"error_code":429,"description":"Too Many Requests","parameters":{"retry_after":1}}',
                )
            if self.mode == "presend-initial":
                raise TimedOut() from httpx.PoolTimeout("no connection acquired")
            if self.mode == "cancel":
                raise asyncio.CancelledError
        final = p["text"] == self.answer
        if final:
            if op == "editMessageText" and self.mode == "edit-final-pool":
                raise TimedOut() from httpx.PoolTimeout("no connection acquired")
            if (op == "editMessageText" and self.mode == "edit-final-rejected") or self.mode == "flood-final-rejected":
                return (
                    400,
                    b'{"ok":false,"error_code":400,"description":"Bad Request: wrong markup"}',
                )
        mid = p.get("message_id", 90 + len(self.owned))
        self.owned.add(mid)
        if op == "sendMessage":
            self.sent.append(mid)
        self.applied[mid] = p["text"]
        if (final and self.mode in {"edit-final-ack", "flood-final-ack"}) or (
            self.mode == "split-ack" and op == "sendMessage" and p["text"] != STAGE
        ):
            raise TimedOut() from httpx.ReadTimeout("response lost")
        if self.mode == "ambiguous" and p["text"] == STAGE:
            raise TimedOut("Accepted on the server; acknowledgement lost")
        m = {"message_id": mid, "date": 1, "chat": self.chat, "text": p["text"]}
        if self.chat["type"] == "supergroup":
            m.update(message_thread_id=TOPIC, is_topic_message=True)
        return 200, json.dumps({"ok": True, "result": m}).encode()


async def _recover_selected_lookup(app, wire, question, did, db, monkeypatch):
    async with asyncio.timeout(4):
        while not await db.fetchval(
            "SELECT document_mode AND selected_document_id=$2 FROM user_state WHERE user_id=$1", UID, did
        ):
            await asyncio.sleep(0.01)
    wire.calls.clear()
    retry = Update.de_json({"update_id": 9, "message": {**question, "message_id": INCOMING - 2}}, app.bot)
    with monkeypatch.context() as boundary:
        exhausted = AsyncMock(side_effect=asyncpg.LockNotAvailableError("metadata busy"))
        boundary.setattr(database, "db_query_for_owner", exhausted)
        await app.process_update(retry)
        await app.stop()
        await app.start()
    exhausted.assert_awaited_once()
    assert len(wire.calls) == 1
    op, payload = wire.calls[0]
    assert (op, payload["text"]) == ("sendMessage", t("doc.lookup_unavailable"))
    assert payload["reply_markup"]["inline_keyboard"][0][0]["callback_data"] == "open_documents"
    assert state.is_in_document_mode(UID) and state.get_selected_document_id(UID) == did
    state.purge_user_runtime_state(UID)
    wire.sent.clear()


@pytest.mark.parametrize(
    "mode",
    [
        "stream",
        "forum",
        "long",
        "flood",
        "ambiguous",
        "cancel",
        "deleted",
        "lookup-outage",
        "flood-final-ack",
        "edit-final-ack",
        "edit-final-rejected",
        "edit-final-pool",
        "presend-initial",
        "flood-final-rejected",
        "split-ack",
    ],
)
async def test_question_targets_its_bot_message(db_conn, monkeypatch, mode):
    chat = {"id": -10018749, "type": "supergroup"} if mode in {"forum", "flood"} else {"id": UID, "type": "private"}
    scope = {"message_thread_id": TOPIC, "is_topic_message": True} if chat["type"] == "supergroup" else {}
    user = {"id": UID, "first_name": "Fixture", "is_bot": False}
    await db_conn.execute("INSERT INTO users(user_id,is_authorized) VALUES($1,1)", UID)
    await db_conn.execute("INSERT INTO chats(user_id,token_count,ltm_enabled) VALUES($1,7,false)", UID)
    did = await db_conn.fetchval(
        "INSERT INTO user_documents(user_id,filename,content,file_hash) VALUES($1,'chosen.pdf',$2,'synthetic') RETURNING id",
        UID,
        DOC,
    )
    monkeypatch.setenv("PTB_TIMEDELTA", "1")
    monkeypatch.setattr(db_manager, "_user_auth_cache", {})
    dedup.clear_user_dedup(UID)
    wire = DocumentWire(chat, mode)
    app = (
        Application.builder()
        .token("123:synthetic")
        .request(wire)
        .get_updates_request(wire)
        .updater(None)
        .job_queue(None)
        .build()
    )
    messages.register(app)
    callbacks.register(app)
    requests, errors = [], []
    parts = [f"part{i:03d}|" * (10 if mode in {"long", "split-ack"} else 1) for i in range(64)]
    answer = wire.answer = "".join(parts)
    record = AsyncMock()
    monkeypatch.setattr("app.handlers.ai_document.metrics_collector.record_model_response", record)

    class Router:
        async def stream(self, request):
            assert (request.scope.user_id, request.scope.chat_id, request.allow_deferred) == (UID, chat["id"], False)
            assert DOC in request.turns[0].parts[0].text and "Where is the pilot?" in request.turns[0].parts[0].text
            assert await db_conn.fetchval("SELECT count(*) FROM private_data_leases WHERE user_id=$1", UID) == 1
            requests.append(request)
            for part in parts:
                yield TextDelta(part)
            yield StreamCompleted(
                FinishReason.from_raw("stop"),
                TokenUsage(),
                GroundingReport(),
                RouteUsed(ProviderKind.GEMINI, request.models[0], request.models[0]),
            )

    delivery = TelegramResponseDelivery(Router())
    monkeypatch.setattr("app.response_delivery.delivery.get_telegram_response_delivery", lambda: delivery)

    async def error(_, ctx):
        errors.append(ctx.error)

    app.add_error_handler(error)
    msg = {"date": 1, "chat": chat, **scope}
    menu = {**msg, "message_id": 71, "from": {"id": 1, "first_name": "Bot", "is_bot": True}, "text": "Choose"}
    select = {"id": "select", "chat_instance": "fixture", "from": user, "message": menu, "data": f"doc:select:{did}"}
    question = {**msg, "message_id": INCOMING, "from": user, "text": "Where is the pilot?"}
    event = asyncio.Event()
    heartbeat.register_heartbeat(INCOMING, event)
    try:
        async with app:
            await app.start()
            try:
                await app.process_update(Update.de_json({"update_id": 1, "callback_query": select}, app.bot))
                async with asyncio.timeout(4):
                    while not any(op == "editMessageText" and "chosen.pdf" in p["text"] for op, p in wire.calls):
                        await asyncio.sleep(0.002)
                assert state.get_selected_document_id(UID) == did
                if mode == "lookup-outage":
                    await _recover_selected_lookup(app, wire, question, did, db_conn, monkeypatch)
                    assert requests == []
                if mode == "deleted":
                    await db_conn.execute("DELETE FROM user_documents WHERE id=$1", did)
                wire.calls.clear()
                wire.applied.clear()
                await app.process_update(Update.de_json({"update_id": 2, "message": question}, app.bot))
            finally:
                await app.stop()
        assert not errors and not event.is_set()
        assert not any(op == "editMessageText" and p["message_id"] == INCOMING for op, p in wire.calls)
        assert all(p["chat_id"] == chat["id"] for _, p in wire.calls)
        assert all(
            p.get("message_thread_id") == scope.get("message_thread_id") for op, p in wire.calls if op == "sendMessage"
        )
        if mode in {"cancel", "ambiguous", "deleted"}:
            assert not requests and len(wire.calls) == 1 and len(wire.sent) == int(mode != "cancel")
            if mode == "deleted":
                assert not state.is_in_document_mode(UID) and wire.calls[0][1]["reply_markup"]
        elif mode in {"flood-final-ack", "presend-initial", "flood-final-rejected"}:
            assert len(requests) == 1
            if mode == "flood-final-rejected":
                assert [p["text"] for _, p in wire.calls] == [
                    STAGE,
                    answer,
                    t("doc.error_question"),
                ]
                assert list(wire.applied.values()) == [t("doc.error_question")]
            else:
                assert [p["text"] for _, p in wire.calls] == [STAGE, answer]
                assert list(wire.applied.values()) == [answer]
            assert all(op == "sendMessage" for op, _ in wire.calls)
        elif mode in {"edit-final-ack", "edit-final-rejected", "edit-final-pool"}:
            assert len(requests) == 1
            final_writes = [(op, p) for op, p in wire.calls if p["text"] == answer]
            assert [op for op, _ in final_writes] == (
                ["editMessageText"] if mode == "edit-final-ack" else ["editMessageText", "sendMessage"]
            )
            assert all(p["text"] in {STAGE, answer} or p["text"].endswith(" ▌") for _, p in wire.calls)
            assert list(wire.applied.values()).count(answer) == 1
            assert len(wire.sent) == (1 if mode == "edit-final-ack" else 2)
        elif mode == "split-ack":
            assert len(requests) == 1 and len(wire.sent) == 2
            assert "".join(wire.applied.values()) == answer
            assert all(p["text"] != t("doc.error_question") for _, p in wire.calls)
        else:
            assert len(requests) == 1 and len(wire.sent) == (2 if mode == "long" else 1)
            if mode == "flood":
                assert [op for op, _ in wire.calls] == ["sendMessage", "sendMessage"]
            else:
                assert wire.calls[0][0] == "sendMessage" and wire.calls[0][1]["text"] == STAGE
                assert any(op == "editMessageText" and p["text"].endswith(" ▌") for op, p in wire.calls)
            if mode == "long":
                assert all("https://" not in p["text"] for _, p in wire.calls)
                data_edits = [p["text"] for op, p in wire.calls if op == "editMessageText" and " ▌" not in p["text"]]
                assert data_edits[-1] + wire.calls[-1][1]["text"] == answer
            else:
                assert wire.calls[-1][1]["text"] == answer
            assert wire.calls[-1][1]["reply_markup"]["inline_keyboard"][-1][0]["callback_data"] == "new_topic"
        assert record.await_count == int(
            mode
            in {
                "stream",
                "lookup-outage",
                "forum",
                "long",
                "flood",
                "edit-final-rejected",
                "edit-final-pool",
                "presend-initial",
            }
        )
        assert await db_conn.fetchval("SELECT count(*) FROM private_data_leases WHERE user_id=$1", UID) == 0
    finally:
        heartbeat.unregister_heartbeat(INCOMING, event=event)
        state.purge_user_runtime_state(UID)
        dedup.clear_user_dedup(UID)
