"""Integration tests for the real chat-state repository APIs."""

import json
from types import SimpleNamespace

import pytest

from app.repos import chats

pytestmark = [pytest.mark.integration, pytest.mark.asyncio, pytest.mark.usefixtures("force_test_db_conn")]


@pytest.fixture(autouse=True)
def default_chat_model(monkeypatch):
    monkeypatch.setattr(chats, "settings", SimpleNamespace(DEFAULT_MODEL="gemini-3.1-flash-lite"))


class TestChatStateLifecycle:
    async def test_get_user_chat_returns_defaults_without_creating_row(self, db_conn_with_user, test_user_id):
        state = await chats.get_user_chat(test_user_id)

        assert state is not None
        assert state.model == "gemini-3.1-flash-lite"
        assert state.history == []
        assert state.token_count == 0
        assert state.search_enabled is False
        assert state._has_persisted_chat is False
        assert await db_conn_with_user.fetchval("SELECT COUNT(*) FROM chats WHERE user_id = $1", test_user_id) == 0

    @pytest.mark.parametrize("search", [False, None])
    async def test_settings_types_and_user_flags_survive_both_read_shapes(
        self, db_conn_with_user, test_user_id, search
    ):
        await db_conn_with_user.execute(
            """INSERT INTO chats(user_id,model,token_count,search_enabled,context_summary,temperature,voice_id)
               VALUES($1,'',21,$2,'context',0.625,'voice')""",
            test_user_id,
            search,
        )
        await db_conn_with_user.execute("UPDATE users SET is_deep_dive=true WHERE user_id=$1", test_user_id)
        await db_conn_with_user.execute(
            "INSERT INTO active_chat_messages(user_id,role,content) VALUES($1,'model','reply')", test_user_id
        )
        for full in (True, False):
            loaded = await chats.get_user_chat(test_user_id, include_history=full)
            assert loaded is not None and loaded.is_deep_dive and loaded.search_enabled is search
            assert (loaded.model, loaded.token_count, loaded.context_summary, loaded.temperature, loaded.voice_id) == (
                "gemini-3.1-flash-lite",
                21,
                "context",
                0.625,
                "voice",
            )
            assert loaded.history == ([{"role": "model", "parts": ["reply"]}] if full else [])

    async def test_ensure_chat_generation_creates_missing_row(self, db_conn_with_user, test_user_id):
        epoch = await chats.ensure_chat_generation(test_user_id, expected_epoch=None)

        assert epoch is not None
        assert (
            await db_conn_with_user.fetchval("SELECT memory_epoch FROM chats WHERE user_id = $1", test_user_id) == epoch
        )
        assert await chats.ensure_chat_generation(test_user_id, expected_epoch=epoch) == epoch
        assert await chats.ensure_chat_generation(test_user_id, expected_epoch=epoch + 1) is None

    async def test_update_chat_model_and_history(self, db_conn_with_user, test_user_id):
        state = await chats.get_user_chat(test_user_id)
        assert state is not None
        state.model = "gemini-3.1-pro-preview"
        state.token_count = 150
        state.history = [{"role": "user", "parts": ["Hello"]}, {"role": "model", "content": "Hi!"}]

        assert await chats.update_user_chat(test_user_id, state) is True

        row = await db_conn_with_user.fetchrow("SELECT model, token_count FROM chats WHERE user_id = $1", test_user_id)
        assert dict(row) == {"model": "gemini-3.1-pro-preview", "token_count": 150}
        loaded = await chats.get_user_chat(test_user_id)
        assert loaded is not None
        assert loaded.history == [{"role": "user", "parts": ["Hello"]}, {"role": "model", "parts": ["Hi!"]}]
        assert loaded._has_persisted_chat is True

    async def test_clear_chat_resets_state(self, db_conn_with_user, test_user_id):
        state = await chats.get_user_chat(test_user_id)
        assert state is not None
        state.history = [{"role": "user", "parts": ["old"]}]
        state.token_count = 500
        state.context_summary = "Previous summary"
        assert await chats.update_user_chat(test_user_id, state)

        loaded = await chats.get_user_chat(test_user_id)
        assert loaded is not None
        loaded.history = []
        loaded.token_count = 0
        loaded.context_summary = None
        assert await chats.update_user_chat(test_user_id, loaded)

        row = await db_conn_with_user.fetchrow(
            "SELECT token_count, context_summary FROM chats WHERE user_id = $1", test_user_id
        )
        assert dict(row) == {"token_count": 0, "context_summary": None}
        assert (
            await db_conn_with_user.fetchval(
                "SELECT COUNT(*) FROM active_chat_messages WHERE user_id = $1", test_user_id
            )
            == 0
        )

    async def test_update_thinking_level(self, db_conn_with_user, test_user_id):
        assert await chats.ensure_chat_generation(test_user_id, expected_epoch=None) is not None

        assert await chats.update_thinking_level(
            test_user_id, "high", observed=await chats.get_thinking_settings(test_user_id)
        )
        assert (
            await db_conn_with_user.fetchval("SELECT thinking_level FROM chats WHERE user_id = $1", test_user_id)
            == "high"
        )

        assert await chats.update_thinking_level(
            test_user_id, None, observed=await chats.get_thinking_settings(test_user_id)
        )
        assert (
            await db_conn_with_user.fetchval("SELECT thinking_level FROM chats WHERE user_id = $1", test_user_id)
            is None
        )

    async def test_stale_epoch_cannot_overwrite_chat_or_messages(self, db_conn_with_user, test_user_id):
        state = await chats.get_user_chat(test_user_id)
        assert state is not None
        state.history = [{"role": "user", "parts": ["Current message"]}]
        state.token_count = 25
        assert await chats.update_user_chat(test_user_id, state)
        stale_epoch = state.memory_epoch + 1
        state.history = [{"role": "user", "parts": ["Stale replacement"]}]
        state.token_count = 999

        assert (
            await chats.update_user_chat(test_user_id, state, rewrite_history=True, expected_epoch=stale_epoch) is False
        )

        loaded = await chats.get_user_chat(test_user_id)
        assert loaded is not None
        assert loaded.token_count == 25
        assert loaded.history == [{"role": "user", "parts": ["Current message"]}]


class TestChatSettingsProjection:
    fields = (
        "model",
        "system_prompt",
        "thinking_level",
        "search_enabled",
        "ltm_enabled",
        "temperature",
        "voice_id",
        "tts_temperature",
    )

    live_fields = ("live_voice_name", "live_thinking_level", "live_connection_mode")

    @pytest.mark.parametrize("kind", ["missing_user", "missing_chat", "null_count", "legacy_null", "custom"])
    async def test_matches_full_chat_without_touching_history(self, kind, db_conn_with_user, test_user_id, monkeypatch):
        conn = db_conn_with_user
        user_id = test_user_id + 1 if kind == "missing_user" else test_user_id
        if kind not in {"missing_user", "missing_chat"}:
            await conn.execute(
                """
                INSERT INTO chats(user_id, model, system_prompt, thinking_level, search_enabled,
                                  ltm_enabled, temperature, voice_id, tts_temperature, token_count,
                                  live_voice_name, live_thinking_level, live_connection_mode)
                VALUES($1, $2, 'Привет 🌿', 'high', $3, false, 0.7, 'Kore', 0.3, $4, $5, 'medium', 'vertex_internet')
                """,
                user_id,
                None if kind == "legacy_null" else "custom-model",
                None if kind == "legacy_null" else True,
                None if kind == "null_count" else 42,
                None if kind == "legacy_null" else "Aoede",
            )
            await conn.execute(
                "INSERT INTO active_chat_messages(user_id, role, content) VALUES ($1, 'user', 'synthetic')",
                user_id,
            )
        original = await chats.get_user_chat(user_id)
        assert original is not None
        relations = set()
        columns = []
        original_query = chats.db_query

        async def inspect_query(sql, params, *, conn):
            stmt = await conn.prepare(sql)
            columns.append(tuple(attr.name for attr in stmt.get_attributes()))
            plan = json.loads(await conn.fetchval("EXPLAIN (FORMAT JSON) " + sql, *params))
            pending = [plan[0]["Plan"]]
            while pending:
                node = pending.pop()
                if relation := node.get("Relation Name"):
                    relations.add(relation)
                pending.extend(node.get("Plans", []))
            return await original_query(sql, params, conn=conn)

        monkeypatch.setattr(chats, "db_query", inspect_query)
        settings = await chats.get_chat_settings(user_id)
        assert {name: getattr(settings, name) for name in self.fields} == {
            name: getattr(original, name) for name in self.fields
        }
        live = await chats.get_chat_settings(user_id, live_only=True)
        assert [getattr(live, name) for name in self.live_fields] == [
            getattr(original, name) for name in self.live_fields
        ]
        assert not hasattr(settings, "history") and not hasattr(live, "history")
        assert columns == [self.fields, self.live_fields]
        assert relations == {"users", "chats"}
        count = int(kind not in {"missing_user", "missing_chat"})
        assert await conn.fetchval("SELECT COUNT(*) FROM chats WHERE user_id = $1", user_id) == count
        assert await conn.fetchval("SELECT COUNT(*) FROM active_chat_messages WHERE user_id = $1", user_id) == count

    async def test_live_get_rereads_preferences_and_runtime_mode(self, db_conn_with_user, test_user_id, monkeypatch):
        from app import web_miniapp
        from app.web import quart_app
        from tests.factories import make_valid_init_data

        await db_conn_with_user.execute(
            """INSERT INTO chats(user_id, token_count, live_voice_name, live_connection_mode)
               VALUES ($1, 0, 'Kore', 'vertex_internet')""",
            test_user_id,
        )
        client = quart_app.test_client()
        init_data = make_valid_init_data(web_miniapp.settings.TELEGRAM_BOT_TOKEN, user_id=test_user_id)
        headers = {"Authorization": f"tma {init_data}"}

        async def get_live():
            response = await client.get("/webapp/api/live-settings", headers=headers)
            assert response.status_code == 200
            return await response.get_json()

        monkeypatch.setattr(web_miniapp.settings, "VERTEX_LIVE_ENABLED", False)
        first = await get_live()
        assert first["live_settings"]["live_voice_name"] == "Kore"
        assert first["live_settings"]["live_connection_mode"] == "standard"
        assert [mode["id"] for mode in first["connection_modes"]] == ["standard"]
        await db_conn_with_user.execute("UPDATE chats SET live_voice_name = 'Aoede' WHERE user_id = $1", test_user_id)
        monkeypatch.setattr(web_miniapp.settings, "VERTEX_LIVE_ENABLED", True)
        second = await get_live()
        assert second["live_settings"]["live_voice_name"] == "Aoede"
        assert second["live_settings"]["live_connection_mode"] == "vertex_internet"
        assert [mode["id"] for mode in second["connection_modes"]] == ["standard", "vertex_internet"]


class TestActiveChatMessages:
    async def test_append_history_does_not_duplicate_saved_messages(self, db_conn_with_user, test_user_id):
        state = await chats.get_user_chat(test_user_id)
        assert state is not None
        state.history = [
            {"role": "user", "parts": ["What is Python?"]},
            {"role": "model", "parts": ["Python is a programming language."]},
            {"role": "user", "parts": ["Tell me more"]},
        ]
        assert await chats.update_user_chat(test_user_id, state)
        loaded = await chats.get_user_chat(test_user_id)
        assert loaded is not None
        loaded.history.append({"role": "model", "parts": ["It supports async code."]})

        assert await chats.update_user_chat(test_user_id, loaded)
        assert await chats.update_user_chat(test_user_id, loaded)

        rows = await db_conn_with_user.fetch(
            "SELECT role, content FROM active_chat_messages WHERE user_id = $1 ORDER BY id", test_user_id
        )
        assert [(row["role"], row["content"]) for row in rows] == [
            ("user", "What is Python?"),
            ("model", "Python is a programming language."),
            ("user", "Tell me more"),
            ("model", "It supports async code."),
        ]

    async def test_rewrite_and_clear_do_not_modify_other_user(self, db_conn_with_user, test_user_id):
        other_user_id = 888888
        await db_conn_with_user.execute("INSERT INTO users (user_id) VALUES ($1)", other_user_id)
        for user_id, content in ((test_user_id, "Own message"), (other_user_id, "Other user's message")):
            state = await chats.get_user_chat(user_id)
            assert state is not None
            state.history = [{"role": "user", "parts": [content]}]
            state.token_count = 50
            assert await chats.update_user_chat(user_id, state)

        own = await chats.get_user_chat(test_user_id)
        assert own is not None
        own.history = [{"role": "model", "parts": ["Replacement"]}]
        assert await chats.update_user_chat(test_user_id, own, rewrite_history=True)
        own.history = []
        assert await chats.update_user_chat(test_user_id, own)

        assert (
            await db_conn_with_user.fetchval(
                "SELECT COUNT(*) FROM active_chat_messages WHERE user_id = $1", test_user_id
            )
            == 0
        )
        other = await chats.get_user_chat(other_user_id)
        assert other is not None
        assert other.token_count == 50
        assert other.history == [{"role": "user", "parts": ["Other user's message"]}]
