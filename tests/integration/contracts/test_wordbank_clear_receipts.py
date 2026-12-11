"""The real /wordbank button must only confirm a completed clear of the selected generated bank."""

import json
import os
from contextlib import asynccontextmanager
from itertools import count
from pathlib import Path
from uuid import uuid4

import pytest
from redis.exceptions import ConnectionError as RedisConnectionError
from telegram import Update
from telegram.ext import Application

from app import cache
from app.config import settings
from app.games import judgement_cache, word_bank
from app.handlers import commands
from app.handlers.cmd_admin import _wb_cat_key
from tests.integration.contracts.test_group_regular_context import Wire

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


@asynccontextmanager
async def open_category(category):
    wire = Wire()
    app = (
        Application.builder()
        .token("123:fixture")
        .request(wire)
        .get_updates_request(wire)
        .updater(None)
        .job_queue(None)
        .build()
    )
    commands.register(app)
    user = {"id": settings.ADMIN_ID, "is_bot": False, "first_name": "Fixture"}
    uid = user["id"]
    numbers = count(1)

    async def dispatch(data):
        await app.process_update(Update.de_json({"update_id": next(numbers), **data}, app.bot))

    async with app:
        await dispatch(
            {
                "message": {
                    "message_id": 1,
                    "date": 1,
                    "chat": {"id": uid, "type": "private"},
                    "from": user,
                    "text": "/wordbank",
                    "entities": [{"type": "bot_command", "offset": 0, "length": 9}],
                }
            }
        )
        mid = next(n for owner, n in wire.out if owner == uid)

        async def click(button):
            assert button in wire.keyboards[uid, mid]
            q = str(next(numbers))
            await dispatch(
                {
                    "callback_query": {
                        "id": q,
                        "chat_instance": "fixture",
                        "from": user,
                        "data": button,
                        "message": wire.out[uid, mid],
                    }
                }
            )
            assert [ack for ack, _ in wire.acks].count(q) == 1
            return wire.out[uid, mid]["text"]

        await click("wb:cats:0")
        await click("wb:cat:" + _wb_cat_key(category))
        yield click


@pytest.mark.parametrize("backend", ["disk", "redis"])
async def test_clear_acknowledges_only_a_confirmed_storage_operation(backend, tmp_path, monkeypatch):
    bank = judgement_cache
    category, neighbor = list(word_bank.WORD_BANK["ru"])[:2]
    words = ["камыш", "кран", "киви", "колокол", "корзина"]
    key = bank._generated_words_key("ru", category)
    path = tmp_path / "generated_words_cache.json"
    monkeypatch.setattr(bank, "_DATA_DIR", tmp_path)
    monkeypatch.setattr(bank, "_GEN_WORDS_CACHE_PATH", path)
    client = None
    if backend == "redis":
        url = os.getenv("TEST_REDIS_URL")
        if not url:
            pytest.skip("TEST_REDIS_URL must point to a disposable Redis")
        client = cache.create_redis_client(url)
        monkeypatch.setattr(bank, "_REDIS_HASH_PREFIX", f"test:wordbank:{uuid4().hex}:")
    monkeypatch.setattr(bank, "redis_client", client)
    namespace = bank._redis_hash_name("generated_words")

    async def persisted():
        if client is not None:
            return await client.hget(namespace, key)
        return json.loads(path.read_text(encoding="utf-8")).get(key)

    try:
        await bank.cache_generated_words("ru", neighbor, ["сосед"])
        async with open_category(category) as click:
            for outcome in ("ok", "absent", "rejected", "retry_rejected", "lost_ack", "retry_lost_ack"):
                if outcome in {"ok", "rejected", "lost_ack"}:
                    await bank.cache_generated_words("ru", category, words)
                attempts = []
                with monkeypatch.context() as faults:
                    if client is None:
                        original = Path.replace

                        def replace(source, destination):
                            assert destination == path
                            attempts.append(outcome)
                            if outcome == "rejected":
                                source.unlink()  # Force the actual atomic rename to fail before committing.
                            result = original(source, destination)
                            if outcome == "lost_ack":
                                raise OSError("fixture: interrupted after atomic rename")
                            return result

                        faults.setattr(Path, "replace", replace)
                    else:
                        original_script = client.register_script

                        def register_script(text):
                            script = original_script(text)

                            async def execute(*, keys, args):
                                assert args[0] == "delete" and keys == [namespace]
                                attempts.append(outcome)
                                if outcome == "rejected":
                                    raise RedisConnectionError("fixture: disconnected before command")
                                result = await script(keys=keys, args=args)
                                if outcome == "lost_ack":
                                    raise RedisConnectionError("fixture: lost response after real Lua commit")
                                return result  # The script returns nil even for a successful clear.

                            return execute

                        faults.setattr(client, "register_script", register_script)
                    text = await click("wb:clr:" + _wb_cat_key(category))
                assert attempts == [outcome]
                assert text.startswith("⚠️ Не удалось подтвердить" if outcome in {"rejected", "lost_ack"} else "✅")
                assert category in text
                if outcome.startswith("retry"):
                    assert "Текущий набор сгенерированных слов очищен" in text
                if outcome == "rejected":
                    assert json.loads(await persisted()) == words
                else:
                    assert await persisted() is None
                if client is not None:
                    assert not path.exists()
                bank._generated_words_store.clear()
                if client is None:
                    bank._load_generated_words_from_disk()
                assert await bank.get_cached_generated_words("ru", category) == (
                    words if outcome == "rejected" else None
                )
                assert await bank.get_cached_generated_words("ru", neighbor) == ["сосед"]
                await click("wb:cat:" + _wb_cat_key(category))
    finally:
        if client is not None:
            try:
                await client.delete(namespace)
            finally:
                await client.aclose()
