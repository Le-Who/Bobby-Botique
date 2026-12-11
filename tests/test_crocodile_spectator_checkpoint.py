"""Keep an active Classic creator's ordinary guesses continuous across snapshot delivery."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock
from urllib.parse import quote

import pytest
from quart.wrappers import Websocket

from app import cache, web_miniapp
from app.database import db_manager
from app.games import crocodile, judge
from app.games import crocodile_runtime as runtime
from app.web import quart_app
from tests.asgi_websocket import websocket_close_event
from tests.factories import make_valid_init_data


@pytest.fixture
async def classic(monkeypatch):
    g = crocodile.CrocodileGame("spectator-checkpoint", "тыква", "слова", "ru", "inline-fixture", 76201, 76202)
    monkeypatch.setattr(web_miniapp, "settings", SimpleNamespace(TELEGRAM_BOT_TOKEN="test-token"))
    monkeypatch.setitem(db_manager._user_auth_cache, g.creator_id, True)
    monkeypatch.setitem(db_manager._user_auth_cache, g.guesser_id, True)
    monkeypatch.setattr(runtime, "redis_client", None)
    monkeypatch.setattr(cache, "redis_client", None)
    monkeypatch.setattr("app.repos.crocodile_daily.record_player_activity", AsyncMock())
    monkeypatch.setattr(
        judge, "judge_guess", AsyncMock(return_value=("cold", SimpleNamespace(score=0.0, hint="мимо", cached=False)))
    )
    await g.save()
    return g


def socket_url(g, uid):
    token = quote(make_valid_init_data("test-token", user_id=uid), safe="")
    return f"/webapp/game/ws?game_id={g.game_id}&initData={token}"


async def receive_through(ws, event, word=None):
    result = []
    async with asyncio.timeout(4):
        while True:
            row = json.loads(await ws.receive())
            result.append(row)
            if row.get("event") == event and (word is None or word == row.get("word")):
                return result


async def hint(ws):
    await ws.send(json.dumps({"type": "hint", "hint_index": 0}))
    return await receive_through(ws, "hint")


@pytest.mark.asyncio
@pytest.mark.parametrize("boundary", ["before-snapshot", "sent-snapshot"])
async def test_accepted_guess_during_creator_join_is_renderable_exactly_once(classic, monkeypatch, boundary):
    reached, release = asyncio.Event(), asyncio.Event()
    watched = False
    get_history = runtime.get_runtime_history
    send_frame = Websocket.send_json

    async def pause():
        if watched and not reached.is_set():
            reached.set()
            await release.wait()

    async def history(*args, **kwargs):
        if boundary == "before-snapshot":
            await pause()
        return await get_history(*args, **kwargs)

    async def transmit(self, frame, *args, **kwargs):
        await send_frame(self, frame, *args, **kwargs)
        if boundary == "sent-snapshot" and frame.get("event") == "history_sync":
            await pause()

    monkeypatch.setattr(runtime, "get_runtime_history", history)
    monkeypatch.setattr(Websocket, "send_json", transmit)
    client = quart_app.test_client()

    async def play(ws, word, pending):
        await ws.send(json.dumps({"type": "guess", "word": word, "pending_id": pending}))
        result = (await receive_through(ws, "result"))[-1]
        assert result["pending_id"] == pending
        assert len(await hint(ws)) == 1
        return result

    async with client.websocket(socket_url(classic, classic.guesser_id)) as actor:
        await receive_through(actor, "game_state")
        first = await play(actor, "globus", "first")
        watched = True
        try:
            async with client.websocket(socket_url(classic, classic.creator_id)) as viewer:
                async with asyncio.timeout(4):
                    await reached.wait()
                middle = await play(actor, "globus", "second")
                assert await play(actor, "globus", "second") == middle
                release.set()
                delivered = await hint(viewer)
                later = await play(actor, "lantern", "third")
                delivered += await receive_through(viewer, "spectator_result", "lantern")
        finally:
            release.set()

    rows = []
    shown_attempts = 0
    for event in delivered:
        if event["event"] == "game_state":
            assert event["is_creator"]
            shown_attempts = event["attempts"]
        elif event["event"] == "history_sync":
            rows.extend((i["word"], i["seq"]) for i in event["items"])
            shown_attempts = max(shown_attempts, len(event["items"]))
        elif event["event"] == "spectator_result":
            rows.append((event["word"], event["seq"]))
            shown_attempts += 1
    assert rows == [("globus", first["seq"]), ("globus", middle["seq"]), ("lantern", later["seq"])]
    assert shown_attempts == later["attempts"] == 3
    assert not runtime._local_subscribers.get(classic.game_id)


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["ack", "read", "truncated", "invalid", "empty-with-legacy"])
async def test_untrusted_creator_checkpoint_closes_without_success_or_stale_data(classic, monkeypatch, failure):
    classic.attempts = ["stored"]
    monkeypatch.setattr(crocodile, "load_game", AsyncMock(return_value=classic))
    chan = runtime._events_channel(classic.game_id)
    ack = {"type": "subscribe", "channel": chan if failure != "ack" else "other-game"}
    sub = SimpleNamespace(
        subscribe=AsyncMock(), get_message=AsyncMock(return_value=ack), unsubscribe=AsyncMock(), aclose=AsyncMock()
    )
    rows = (
        AsyncMock(side_effect=ConnectionError())
        if failure == "read"
        else AsyncMock(return_value=[b"123"] if failure == "invalid" else [])
    )
    redis = SimpleNamespace(pubsub=lambda: sub, lrange=rows)
    monkeypatch.setattr(runtime, "redis_client", redis)
    monkeypatch.setitem(runtime._local_history, classic.game_id, [{"word": "stale", "seq": 2}])
    if failure == "empty-with-legacy":
        monkeypatch.setitem(crocodile._mem_history, classic.game_id, [{"word": "stored", "seq": 2}])
    sent = AsyncMock()
    monkeypatch.setattr(Websocket, "send_json", sent)
    closed = await websocket_close_event(quart_app, socket_url(classic, classic.creator_id))
    assert closed["code"] == 1013
    sent.assert_not_awaited()
    sub.aclose.assert_awaited_once()
    assert rows.await_count == int(failure != "ack")


@pytest.mark.asyncio
async def test_capped_history_preserves_actual_attempt_count_after_an_older_game_read(monkeypatch):
    monkeypatch.setattr(runtime, "redis_client", None)
    words = [f"guess-{n}" for n in range(1, 42)]
    for attempt, word in enumerate(words, start=1):
        await runtime.append_runtime_history("long-history", {"word": word, "attempts": attempt})
    rows, total = await runtime.spectator_checkpoint("long-history", words[:3])
    assert [item["word"] for item in rows] == words[-32:]
    assert total == len(words) == 41


@pytest.mark.asyncio
async def test_cancel_while_waiting_for_subscription_ack_releases_handle(monkeypatch):
    entered = asyncio.Event()

    async def blocked(**kwargs):
        entered.set()
        await asyncio.Future()

    sub = SimpleNamespace(subscribe=AsyncMock(), get_message=blocked, aclose=AsyncMock())
    monkeypatch.setattr(runtime, "redis_client", SimpleNamespace(pubsub=lambda: sub))
    task = asyncio.create_task(runtime.open_game_event_subscription("ordinary", "observer", confirmed=True))
    async with asyncio.timeout(2):
        await entered.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    sub.aclose.assert_awaited_once()


@pytest.mark.asyncio
async def test_unscored_guess_and_pending_retry_do_not_add_a_spectator_attempt(classic, monkeypatch):
    monkeypatch.setattr(
        judge,
        "judge_guess",
        AsyncMock(
            side_effect=[("judge_unavailable", None), ("cold", SimpleNamespace(score=0.0, hint="мимо", cached=False))]
        ),
    )
    client = quart_app.test_client()

    async def move(actor, word, pending, outcome):
        await actor.send(json.dumps({"type": "guess", "word": word, "pending_id": pending}))
        result = (await receive_through(actor, outcome))[-1]
        await hint(actor)
        return result

    async with (
        client.websocket(socket_url(classic, classic.creator_id)) as viewer,
        client.websocket(socket_url(classic, classic.guesser_id)) as actor,
    ):
        await hint(viewer)
        await receive_through(actor, "game_state")
        denied = await move(actor, "облако", "one", "judge_unavailable")
        assert await move(actor, "облако", "one", "judge_unavailable") == denied
        accepted = await move(actor, "маяк", "two", "result")
        emitted = await receive_through(viewer, "spectator_result", "маяк")
    assert [(row["word"], row["seq"]) for row in emitted] == [("маяк", accepted["seq"])]
    assert accepted["attempts"] == 1 and denied["pending_id"] == "one"
    assert [row["word"] for row in await runtime.get_runtime_history(classic.game_id)] == ["маяк"]


@pytest.mark.asyncio
async def test_queued_win_after_the_winning_snapshot_still_finishes_without_a_second_bubble(classic, monkeypatch):
    reached, release, published = asyncio.Event(), asyncio.Event(), asyncio.Event()
    old_history, old_publish = runtime.get_runtime_history, runtime.publish_runtime_event

    async def history(*args, **kwargs):
        if kwargs.get("authoritative"):
            reached.set()
            await release.wait()
        return await old_history(*args, **kwargs)

    async def publish(gid, payload, **kwargs):
        res = await old_publish(gid, payload, **kwargs)
        if payload.get("event") == "spectator_win":
            published.set()
        return res

    monkeypatch.setattr(runtime, "get_runtime_history", history)
    monkeypatch.setattr(runtime, "publish_runtime_event", publish)
    monkeypatch.setattr(
        judge,
        "judge_guess",
        AsyncMock(return_value=("exact_match", SimpleNamespace(score=1.0, hint="да", cached=False))),
    )
    monkeypatch.setattr("app.bot_instance.get_bot", lambda: None)
    client = quart_app.test_client()
    async with asyncio.timeout(4), client.websocket(socket_url(classic, classic.guesser_id)) as actor:
        await receive_through(actor, "game_state")
        try:
            async with client.websocket(socket_url(classic, classic.creator_id)) as viewer:
                await reached.wait()
                await actor.send(json.dumps({"type": "guess", "word": classic.target_word, "pending_id": "win"}))
                accepted = (await receive_through(actor, "result"))[-1]
                await published.wait()
                release.set()
                frames = await receive_through(viewer, "spectator_win")
        finally:
            release.set()
    assert [x["event"] for x in frames] == ["game_state", "history_sync", "spectator_win"]
    assert frames[0]["attempts"] == accepted["attempts"] == 1
    row, win = frames[1]["items"][0], frames[-1]
    assert (row["word"], row["seq"]) == (classic.target_word, win["seq"])
    assert row["status"] == "exact_match" and win["attempt_shown"] is True


@pytest.mark.browser
@pytest.mark.asyncio
async def test_creator_reconnect_url_tracks_rendered_guesses_not_intervening_envelopes():
    from tests.test_natal_web_report import _run_browser_regression

    response = await quart_app.test_client().get("/webapp/game")
    assert response.status_code == 200
    _run_browser_regression(
        {"html": await response.get_data(as_text=True), "headers": dict(response.headers)},
        """
await page.goto('https://natal.test/webapp/game');
async function deliver(event) { await page.evaluate(msg => handleMessage(msg), event); }
async function cursor() { return page.evaluate(() => new URL(wsUrl()).searchParams.get('last_seen_seq')); }
await deliver({event:'game_state',is_creator:true,target_word:'melon',max_attempts:10,attempts:2,seq:8});
assert.equal(await cursor(),'0');
const legacy = {event:'history_sync',seq:9,items:[{word:'unmarked'},{word:'unmarked'}]};
await deliver(legacy);
await deliver(legacy);
assert.equal(await page.locator('.bubble-row.spectator').count(),2);
assert.equal(await cursor(),'0');
await deliver({event:'history_sync',seq:10,items:[{word:'lamp',seq:3},{word:'lamp',seq:6}]});
assert.equal(await page.locator('.bubble-row.spectator').count(),2);
assert.equal(await cursor(),'6');
await deliver({event:'hint',available:false,hint_index:0,text:'wait',seq:14});
await deliver({event:'game_state',is_creator:true,target_word:'melon',max_attempts:10,attempts:3,seq:16});
assert.equal(await cursor(),'6');
await deliver({event:'history_replay',seq:17,items:[{word:'stone',seq:12}]});
assert.equal(await cursor(),'12');
assert.equal(await page.locator('.bubble-row.spectator').count(),3);
await deliver({event:'spectator_result',word:'ring',status:'cold',score:0,seq:21});
assert.equal(await cursor(),'21');
assert.equal(await page.locator('.bubble-row.spectator').count(),4);
assert.equal(await page.locator('#attempts-badge').innerText(),'4 / 10');
await deliver({event:'spectator_win',word:'ring',status:'exact_match',seq:21,attempt_shown:true});
await page.locator('#overlay.visible').waitFor();
assert.equal(await page.locator('.bubble-row.spectator').count(),4);
""",
    )


@pytest.mark.browser
@pytest.mark.asyncio
async def test_terminal_spectator_counter_agrees_with_accepted_player_receipt(classic, monkeypatch):
    from tests.test_natal_web_report import _run_browser_regression

    async def score(target, word, **kwargs):
        exact = word == target
        return "exact_match" if exact else "cold", SimpleNamespace(score=float(exact), hint="ответ", cached=False)

    monkeypatch.setattr(judge, "judge_guess", score)
    monkeypatch.setattr("app.bot_instance.get_bot", lambda: None)
    client = quart_app.test_client()
    cases = {}
    for ending in ("win", "loss"):
        g = crocodile.CrocodileGame(ending, "тыква", "слова", "ru", "fixture", classic.creator_id, classic.guesser_id)
        g.max_attempts = 2
        await g.save()
        async with (
            client.websocket(socket_url(g, g.creator_id)) as viewer,
            client.websocket(socket_url(g, g.guesser_id)) as actor,
        ):
            frames = await receive_through(viewer, "game_state")
            await receive_through(actor, "game_state")
            await actor.send(json.dumps({"type": "guess", "word": "сад", "pending_id": "first"}))
            await receive_through(actor, "result")
            frames += await receive_through(viewer, "spectator_result")
            assert "attempts" not in frames[-1]
            final_word = g.target_word if ending == "win" else "дом"
            await actor.send(json.dumps({"type": "guess", "word": final_word, "pending_id": "last"}))
            receipt = (await receive_through(actor, "result" if ending == "win" else "game_over"))[-1]
            frames += await receive_through(viewer, "spectator_win" if ending == "win" else "spectator_game_over")
        assert frames[-1]["seq"] == receipt["seq"]
        assert frames[-1]["attempts"] == receipt["attempts"] == len(await runtime.get_runtime_history(ending)) == 2
        cases[ending] = frames
    response = await client.get("/webapp/game")
    _run_browser_regression(
        {"html": await response.get_data(as_text=True), "headers": dict(response.headers), "frames": cases},
        """
await page.routeWebSocket('**/webapp/game/ws*', socket => {
  const outcome = new URL(socket.url()).searchParams.get('game_id');
  for (const frame of payload.frames[outcome]) socket.send(JSON.stringify(frame));
});
for (const outcome of ['win','loss']) {
  await page.goto('https://natal.test/webapp/game?game_id=' + outcome);
  await page.locator('#overlay.visible').waitFor();
  assert.equal(await page.locator('#attempts-badge').innerText(),'2 / 2');
  assert.equal(await page.locator('#overlay-sub').innerText(),outcome === 'win'
    ? 'Игрок угадал за 2 попыток! 🎊' : 'Попытки исчерпаны после 2 ходов');
  assert.equal(await page.locator('.bubble-row.spectator').count(),outcome === 'win' ? 2 : 1);
}
""",
    )
