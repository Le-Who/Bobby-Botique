"""Dispatch real Telegram /start commands without sending network messages."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from telegram import Update
from telegram.ext import Application, CommandHandler
from telegram.request import BaseRequest

from app.handlers.commands import start_command

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


class CommandWire(BaseRequest):
    read_timeout = 1

    def __init__(self):
        self.sent = []

    async def initialize(self):
        pass

    async def shutdown(self):
        pass

    async def do_request(self, url, method, request_data=None, *args, **kwargs):
        action = url.rsplit("/", 1)[-1]
        if action == "getMe":
            result = {"id": 1, "is_bot": True, "first_name": "Fixture", "username": "fixture_bot"}
        elif action == "deleteMessage":
            result = True
        else:
            assert action == "sendMessage" and request_data is not None
            data = request_data.parameters
            self.sent.append(data["text"])
            result = {
                "message_id": len(self.sent) + 90,
                "date": 1,
                "chat": {"id": data["chat_id"], "type": "private"},
                "text": data["text"],
            }
        return 200, json.dumps({"ok": True, "result": result}).encode()


@pytest.fixture
async def start_app(monkeypatch, db_conn):
    query, answer = "A synthetic question?", "A synthetic answer."
    context = json.dumps({"q": query, "a": answer}, ensure_ascii=False)
    monkeypatch.setattr("app.cache.redis_client", SimpleNamespace(get=AsyncMock(return_value=context)))
    monkeypatch.setattr("app.providers.get_provider_router", lambda: object())
    ai = AsyncMock(return_value=(answer, None))
    monkeypatch.setattr("app.process_policies.execute_text_process", ai)
    await db_conn.execute(
        """INSERT INTO daily_trivia_puzzles(puzzle_date, questions, status)
           VALUES ('2030-05-01', $1::jsonb, 'ready')""",
        [
            {
                "id": 1,
                "question": query,
                "options": ["a", "b", "c", "d"],
                "correct_index": 0,
                "explanation": "Synthetic fact",
            }
        ],
    )
    wire = CommandWire()
    app = (
        Application.builder()
        .token("123:synthetic")
        .request(wire)
        .get_updates_request(wire)
        .updater(None)
        .job_queue(None)
        .build()
    )
    app.add_handler(CommandHandler("start", start_command))

    async def follow(uid, kind):
        payload = "ctx_synthetic" if kind == "inline" else "trivia_q_20300501_0"
        update = Update.de_json(
            {
                "update_id": uid,
                "message": {
                    "message_id": 7,
                    "date": 1,
                    "chat": {"id": uid, "type": "private"},
                    "from": {"id": uid, "is_bot": False, "first_name": "Fixture"},
                    "text": f"/start {payload}",
                    "entities": [{"offset": 0, "length": 6, "type": "bot_command"}],
                },
            },
            app.bot,
        )
        await app.process_update(update)

    async with app:
        yield follow, wire, ai, query, answer


@pytest.mark.parametrize("kind", ["inline", "trivia"])
async def test_each_follow_appends_exactly_its_own_pair_without_rewriting_old_messages(db_conn, start_app, kind):
    follow, wire, ai, query, answer = start_app
    mismatches = []
    for count in (0, 1, 19, 20, 21, 30):
        uid = 87500 + count
        await db_conn.execute("INSERT INTO users(user_id,is_authorized) VALUES($1,1)", uid)
        await db_conn.execute("INSERT INTO chats(user_id) VALUES($1)", uid)
        await db_conn.execute(
            """INSERT INTO active_chat_messages(user_id,role,content)
               SELECT $1, 'user', 'old-' || n FROM generate_series(1, $2::int)n""",
            uid,
            count,
        )
        sql = "SELECT id, role, content FROM active_chat_messages WHERE user_id=$1 ORDER BY id"
        old = await db_conn.fetch(sql, uid)
        for visit in (1, 2):
            await follow(uid, kind)
            if kind == "trivia":
                assert ai.await_args.args[0] == "trivia.explain" and ai.await_args.kwargs["user_id"] == uid
                query = ai.await_args.args[2][0]["parts"][0]
                assert answer in wire.sent[-1]
            else:
                assert "Контекст загружен" in wire.sent[-1]
            current = await db_conn.fetch(sql, uid)
            appended = [(r["role"], r["content"]) for r in current[len(old) :]]
            if current[: len(old)] != old or appended != [("user", query), ("model", answer)]:
                mismatches.append((count, visit, len(old), len(current), len(appended)))
            old = current
    assert not mismatches, mismatches


@pytest.mark.parametrize("kind", ["inline", "trivia"])
async def test_rejected_history_append_does_not_confirm_inline_context_or_hide_trivia_answer(db_conn, start_app, kind):
    follow, wire, _, _, answer = start_app
    uid = 87599
    await db_conn.execute("INSERT INTO users(user_id,is_authorized) VALUES($1,1)", uid)
    await db_conn.execute("INSERT INTO chats(user_id,private_data_blocked) VALUES($1,true)", uid)
    await follow(uid, kind)
    assert await db_conn.fetchval("SELECT count(*) FROM active_chat_messages WHERE user_id=$1", uid) == 0
    if kind == "inline":
        assert "Контекст загружен" not in wire.sent[-1] and "повтор" in wire.sent[-1].lower()
    else:
        assert answer in wire.sent[-1]
