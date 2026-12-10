from __future__ import annotations

import json
import urllib.parse
from unittest.mock import AsyncMock, patch

import pytest

from app.observability.context import current_context
from app.web import quart_app
from tests.asgi_websocket import websocket_close_event
from tests.factories import make_crocodile_game, make_valid_init_data


@pytest.fixture
def test_client():
    return quart_app.test_client()


@pytest.fixture
def mock_bot_token(monkeypatch):
    monkeypatch.setattr("app.config.settings.TELEGRAM_BOT_TOKEN", "test-token")
    return "test-token"


@pytest.fixture
def authorized_websocket_user():
    with patch(
        "app.repos.users.is_authorized",
        new_callable=AsyncMock,
        return_value=True,
    ) as authorized:
        yield authorized


pytestmark = pytest.mark.usefixtures("authorized_websocket_user")


@pytest.mark.asyncio
class TestWebSocketAuth:
    """WS-01: Authentication testing."""

    @pytest.mark.parametrize("init_data", ["", "invalid"], ids=["missing", "invalid"])
    async def test_rejects_missing_or_invalid_init_data(
        self, test_client, mock_bot_token, authorized_websocket_user, init_data
    ):
        url = f"/webapp/game/ws?initData={urllib.parse.quote(init_data)}&game_id=123"
        with patch("app.games.crocodile.load_game", new_callable=AsyncMock) as load_mock:
            closed = await websocket_close_event(quart_app, url)

        assert closed["code"] == 4003
        load_mock.assert_not_awaited()
        authorized_websocket_user.assert_not_awaited()

    async def test_invalid_game_id(self, test_client, mock_bot_token):
        init_data = make_valid_init_data(mock_bot_token, user_id=111)
        url = f"/webapp/game/ws?initData={urllib.parse.quote(init_data)}&game_id=nonexistent"
        with patch("app.games.crocodile.load_game", new_callable=AsyncMock) as load_mock:
            load_mock.return_value = None
            closed = await websocket_close_event(quart_app, url)

        assert closed["code"] == 4008
        load_mock.assert_awaited_once_with("nonexistent")

    async def test_missing_game_id(self, test_client, mock_bot_token):
        init_data = make_valid_init_data(mock_bot_token, user_id=111)
        url = f"/webapp/game/ws?initData={urllib.parse.quote(init_data)}"
        with patch("app.games.crocodile.load_game", new_callable=AsyncMock) as load_mock:
            closed = await websocket_close_event(quart_app, url)

        assert closed["code"] == 4400
        load_mock.assert_not_awaited()


@pytest.mark.asyncio
class TestWebSocketEvents:
    """WS-02 through WS-05."""

    async def test_history_sync_on_connect(
        self,
        test_client,
        mock_bot_token,
        authorized_websocket_user,
    ):
        """WS-02: Connect and verify history sync occurs before main loop."""
        init_data = make_valid_init_data(mock_bot_token, user_id=222)
        url = f"/webapp/game/ws?initData={urllib.parse.quote(init_data)}&game_id=game1"

        game = make_crocodile_game(game_id="game1", creator_id=111, guesser_id=222)
        observed_contexts = []

        async def load_with_context(_game_id):
            observed_contexts.append(current_context())
            return game

        with (
            patch("app.games.crocodile.load_game", new_callable=AsyncMock, side_effect=load_with_context) as load_mock,
            patch("app.games.crocodile.get_game_history") as hist_mock,
        ):
            load_mock.return_value = game
            hist_mock.return_value = [{"event": "guess", "guess": "кот", "result": "cold"}]

            async with test_client.websocket(url) as ws:
                state_raw = await ws.receive()
                state = json.loads(state_raw)
                assert state["event"] == "game_state"
                assert state["is_creator"] is False

                hist_raw = await ws.receive()
                hist = json.loads(hist_raw)
                assert hist["event"] == "history_sync"
                assert len(hist["items"]) == 1
                assert hist["items"][0]["guess"] == "кот"
                assert "seq" in state
                assert "seq" in hist

        authorized_websocket_user.assert_awaited_once_with(222)
        assert load_mock.await_count == 1
        assert observed_contexts[0].user_id == 222
        assert observed_contexts[0].chat_id == 222
        assert observed_contexts[0].request_id
        assert observed_contexts[0].trace_id == observed_contexts[0].request_id
        assert current_context().request_id is None
        assert current_context().user_id is None

    async def test_hint_messaging(self, test_client, mock_bot_token):
        """WS-03: Hint request loop."""
        init_data = make_valid_init_data(mock_bot_token, user_id=222)
        url = f"/webapp/game/ws?initData={urllib.parse.quote(init_data)}&game_id=game2"
        game = make_crocodile_game(game_id="game2", creator_id=111, guesser_id=222)

        with (
            patch("app.games.crocodile.load_game", new_callable=AsyncMock) as load_mock,
            patch("app.games.crocodile.get_game_history", return_value=[]),
            patch("app.games.crocodile.get_game_hints", return_value=["Hint #1"]),
        ):
            load_mock.return_value = game

            async with test_client.websocket(url) as ws:
                await ws.receive()

                await ws.send(json.dumps({"type": "hint", "hint_index": 0}))
                resp1_raw = await ws.receive()
                resp1 = json.loads(resp1_raw)
                assert resp1["event"] == "hint"
                assert resp1["text"] == "Hint #1"
                assert resp1["available"] is True

                await ws.send(json.dumps({"type": "hint", "hint_index": 5}))
                resp2_raw = await ws.receive()
                resp2 = json.loads(resp2_raw)
                assert resp2["event"] == "hint"
                assert resp2["available"] is False
                assert "готовятся или закончились" in resp2["text"]

    async def test_guess_messaging(self, test_client, mock_bot_token):
        """WS-04: Submit guess."""
        init_data = make_valid_init_data(mock_bot_token, user_id=222)
        url = f"/webapp/game/ws?initData={urllib.parse.quote(init_data)}&game_id=game3"
        game = make_crocodile_game(game_id="game3", creator_id=111, guesser_id=222)
        game.process_guess = AsyncMock(return_value={"event": "cold", "hint": "No."})

        with (
            patch("app.games.crocodile.load_game", new_callable=AsyncMock) as load_mock,
            patch("app.games.crocodile.get_game_history", return_value=[]),
        ):
            load_mock.return_value = game

            async with test_client.websocket(url) as ws:
                await ws.receive()

                await ws.send(json.dumps({"type": "guess", "word": "кот", "pending_id": "pid-1"}))
                resp_raw = await ws.receive()
                resp = json.loads(resp_raw)

                assert resp["event"] == "cold"
                assert resp["hint"] == "No."
                assert resp["pending_id"] == "pid-1"
                assert "seq" in resp

                game.process_guess.assert_awaited_once_with("кот")

    async def test_duplicate_pending_id_reuses_cached_result(self, test_client, mock_bot_token):
        init_data = make_valid_init_data(mock_bot_token, user_id=222)
        url = f"/webapp/game/ws?initData={urllib.parse.quote(init_data)}&game_id=game-dedupe"
        game = make_crocodile_game(game_id="game-dedupe", creator_id=111, guesser_id=222)
        game.process_guess = AsyncMock(return_value={"event": "cold", "hint": "No."})

        with (
            patch("app.games.crocodile.load_game", new_callable=AsyncMock, return_value=game),
            patch("app.games.crocodile.get_game_history", return_value=[]),
        ):
            async with test_client.websocket(url) as ws:
                await ws.receive()

                await ws.send(json.dumps({"type": "guess", "word": "кот", "pending_id": "pid-dup"}))
                first = json.loads(await ws.receive())
                await ws.send(json.dumps({"type": "guess", "word": "кот", "pending_id": "pid-dup"}))
                second = json.loads(await ws.receive())

        assert first["pending_id"] == "pid-dup"
        assert second["pending_id"] == "pid-dup"
        game.process_guess.assert_awaited_once_with("кот")

    async def test_reconnect_with_last_seen_seq_uses_history_replay(self, test_client, mock_bot_token):
        init_data = make_valid_init_data(mock_bot_token, user_id=222)
        url = f"/webapp/game/ws?initData={urllib.parse.quote(init_data)}&game_id=game-replay&last_seen_seq=4"
        game = make_crocodile_game(game_id="game-replay", creator_id=111, guesser_id=222)
        replay_items = [
            {"word": "кот", "status": "cold", "hint": "Мимо", "score": 0.1, "seq": 5, "server_time_ms": 123}
        ]

        with (
            patch("app.games.crocodile.load_game", new_callable=AsyncMock, return_value=game),
            patch("app.games.crocodile_runtime.get_runtime_history", new_callable=AsyncMock, return_value=replay_items),
        ):
            async with test_client.websocket(url) as ws:
                await ws.receive()
                replay_raw = await ws.receive()
                replay = json.loads(replay_raw)

        assert replay["event"] == "history_replay"
        assert replay["items"][0]["seq"] == 5

    async def test_creator_guard(self, test_client, mock_bot_token):
        """WS-05: Creator cannot guess."""
        init_data = make_valid_init_data(mock_bot_token, user_id=111)
        url = f"/webapp/game/ws?initData={urllib.parse.quote(init_data)}&game_id=game4"
        game = make_crocodile_game(game_id="game4", creator_id=111)
        game.process_guess = AsyncMock()

        with (
            patch("app.games.crocodile.load_game", new_callable=AsyncMock) as load_mock,
            patch("app.games.crocodile.get_game_history", return_value=[]),
        ):
            load_mock.return_value = game

            async with test_client.websocket(url) as ws:
                state_raw = await ws.receive()
                state = json.loads(state_raw)
                assert state["is_creator"] is True

                await ws.send(json.dumps({"type": "guess", "word": "кот"}))
                resp_raw = await ws.receive()
                resp = json.loads(resp_raw)

                assert resp["event"] == "error"
                assert "Создатель игры не может отгадывать" in resp["message"]

                game.process_guess.assert_not_called()


@pytest.mark.asyncio
async def test_simultaneous_game_sockets_keep_their_own_player_and_event_sequence(test_client, mock_bot_token):
    left_id, right_id = "room-left", "room-right"
    left = make_crocodile_game(game_id=left_id, creator_id=101, guesser_id=201)
    right = make_crocodile_game(game_id=right_id, creator_id=102, guesser_id=202)
    games = {left_id: left, right_id: right}

    def url(game_id, user_id):
        token = urllib.parse.quote(make_valid_init_data(mock_bot_token, user_id=user_id))
        return f"/webapp/game/ws?initData={token}&game_id={game_id}"

    async def hint(ws):
        await ws.send(json.dumps({"type": "hint", "hint_index": 0}))
        return json.loads(await ws.receive())

    with (
        patch("app.games.crocodile.load_game", new_callable=AsyncMock, side_effect=games.__getitem__),
        patch("app.games.crocodile.get_game_hints", side_effect=lambda game_id: [game_id]),
    ):
        async with test_client.websocket(url(left_id, 201)) as first:
            left_start = json.loads(await first.receive())
            async with test_client.websocket(url(right_id, 102)) as second:
                right_start = json.loads(await second.receive())
                assert not left_start["is_creator"] and left_start["target_word"] is None
                assert right_start["is_creator"] and right_start["target_word"] == right.target_word
                a, b = await hint(first), await hint(second)
                assert (a["text"], a["seq"]) == (left_id, left_start["seq"] + 1)
                assert (b["text"], b["seq"]) == (right_id, right_start["seq"] + 1)
            c = await hint(first)
            assert (c["text"], c["seq"]) == (left_id, a["seq"] + 1)
