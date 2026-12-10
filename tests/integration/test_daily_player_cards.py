import json
from collections import defaultdict, deque
from datetime import date, timedelta
from email import policy
from email.parser import BytesParser
from urllib.parse import parse_qsl

import httpx
import pytest
from telegram import Bot
from telegram.request import HTTPXRequest

from app.games import cover_photo, daily_2048_telegram, daily_trivia_telegram
from app.repos import crocodile_daily, daily_2048, daily_trivia, settings_repo

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]
DAY = date(2029, 3, 14)
OWNER, PEER = 713001, 713002
GAMES = {
    "2048": (daily_2048, daily_2048_telegram.send_daily2048_result_message, "daily2048"),
    "trivia": (daily_trivia, daily_trivia_telegram.send_trivia_result_message, "dailytrivia"),
}


class CardWire:
    def __init__(self):
        self.calls = []
        self.failures = defaultdict(deque)

    async def respond(self, request):
        raw = await request.aread()
        name = request.url.path.rsplit("/", 1)[-1]
        if name == "getMe":
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "result": {"id": 42, "is_bot": True, "first_name": "Game", "username": "fixture_bot"},
                },
            )
        media_type = request.headers["content-type"]
        if media_type.startswith("multipart"):
            form = BytesParser(policy=policy.default).parsebytes(f"Content-Type: {media_type}\r\n\r\n".encode() + raw)
            data = {
                p.get_param("name", header="content-disposition"): p.get_payload(decode=True) for p in form.iter_parts()
            }
            data = {k: v if k == "photo" else v.decode() for k, v in data.items()}
        else:
            data = dict(parse_qsl(raw.decode()))
        self.calls.append((name, data))
        if self.failures[name]:
            reason = self.failures[name].popleft()
            return httpx.Response(400, json={"ok": False, "error_code": 400, "description": reason})
        assert name in {"editMessageText", "editMessageMedia", "sendMessage", "sendPhoto"}
        answer = {
            "message_id": int(data.get("message_id", 751)),
            "date": 1,
            "chat": {"id": int(data["chat_id"]), "type": "private"},
        }
        if name == "sendPhoto":
            answer["photo"] = [
                {"file_id": "returned-id", "file_unique_id": "fixture-unique", "width": 32, "height": 32}
            ]
        return httpx.Response(200, json={"ok": True, "result": answer})

    def bot(self):
        req = HTTPXRequest(httpx_kwargs={"transport": httpx.MockTransport(self.respond)})
        return Bot("123:synthetic", base_url="http://game.invalid/bot", request=req, get_updates_request=req)


@pytest.fixture
async def player(db_conn, monkeypatch, tmp_path):
    monkeypatch.setattr(cover_photo, "_cache", {})
    monkeypatch.setattr(settings_repo, "_cache", {})
    monkeypatch.setattr(settings_repo, "_table_verified", True)
    monkeypatch.setattr(cover_photo, "_ARTIFACTS_DIR", tmp_path)
    await db_conn.executemany("INSERT INTO users(user_id, is_authorized) VALUES($1,1)", [(OWNER,), (PEER,)])
    for table in ("crocodile_daily_days", "daily_2048_puzzles", "daily_trivia_puzzles"):
        await db_conn.executemany(
            f"INSERT INTO public.{table}(puzzle_date) VALUES($1)", [(DAY,), (DAY + timedelta(days=1),)]
        )


@pytest.mark.parametrize("repo", [daily_2048, daily_trivia, crocodile_daily])
async def test_invite_upsert_stays_with_game_owner_and_day(player, repo):
    tomorrow = DAY + timedelta(days=1)
    for uid, day, mid in [(OWNER, DAY, 96), (PEER, DAY, 106), (OWNER, tomorrow, 116)]:
        await repo.register_prompt_message(user_id=uid, puzzle_date=day, chat_id=uid, message_id=mid)
    first = await repo.get_active_prompt_message(OWNER, DAY)
    await repo.deactivate_prompt_message(OWNER, DAY)
    assert await repo.get_active_prompt_message(OWNER, DAY) is None
    await repo.register_prompt_message(user_id=OWNER, puzzle_date=DAY, chat_id=OWNER, message_id=196)
    assert await repo.get_active_prompt_message(OWNER, DAY) == {**first, "message_id": 196}
    assert (await repo.get_active_prompt_message(PEER, DAY))["message_id"] == 106
    assert (await repo.get_active_prompt_message(OWNER, tomorrow))["message_id"] == 116
    for other in (daily_trivia, daily_2048, crocodile_daily):
        if other is not repo:
            assert await other.get_active_prompt_message(OWNER, DAY) is None


@pytest.mark.parametrize("game", GAMES)
@pytest.mark.parametrize(
    "mode", ["edit", "unchanged", "deleted", "bad-media", "no-cover-unchanged", "rejected-id", "upload"]
)
async def test_public_result_targets_native_invite_and_expected_telegram_fallback(
    player, db_conn, tmp_path, game, mode
):
    repo, deliver, gid = GAMES[game]
    key, file = cover_photo.get_game_keys(gid)
    if mode == "upload":
        file.write_bytes(b"synthetic cover bytes")
    elif mode != "no-cover-unchanged":
        await settings_repo.set_global_setting(key, "prior-id")
        assert await cover_photo.get_cover_photo(gid) == "prior-id"
        await settings_repo.set_global_setting(key, "fresh-id")
        cover_photo.invalidate_cache(gid)
    wire = CardWire()
    for who in (OWNER, PEER):
        await repo.register_prompt_message(user_id=who, puzzle_date=DAY, chat_id=who, message_id=who - 712000)
    await repo.register_prompt_message(user_id=OWNER, puzzle_date=DAY + timedelta(days=1), chat_id=OWNER, message_id=50)
    if mode in {"upload", "rejected-id"}:
        await repo.deactivate_prompt_message(OWNER, DAY)
    if mode in {"unchanged", "no-cover-unchanged"}:
        wire.failures["editMessageText" if mode.startswith("no-cover") else "editMessageMedia"].append(
            "Bad Request: message is not modified"
        )
    if mode == "deleted":
        wire.failures["editMessageMedia"].append("Bad Request: message to edit not found")
    if mode == "bad-media":
        wire.failures["editMessageMedia"].append("Bad Request: media type is invalid")
    if mode == "rejected-id":
        wire.failures["sendPhoto"].append("Bad Request: wrong file identifier")
    async with wire.bot() as bot:
        await deliver(bot, OWNER, DAY)
    methods = [m for m, _ in wire.calls]
    expected = {
        "edit": ["editMessageMedia"],
        "unchanged": ["editMessageMedia"],
        "deleted": ["editMessageMedia", "sendPhoto"],
        "bad-media": ["editMessageMedia", "editMessageText"],
        "no-cover-unchanged": ["editMessageText", "sendMessage"] if game == "2048" else ["editMessageText"],
        "rejected-id": ["sendPhoto", "sendMessage"],
        "upload": ["sendPhoto"],
    }
    assert methods == expected[mode]
    for m, p in wire.calls:
        assert int(p["chat_id"]) == OWNER
        assert "inline_keyboard" in json.loads(p["reply_markup"])
        if m.startswith("edit"):
            assert int(p["message_id"]) == OWNER - 712000
        if m == "editMessageMedia":
            assert json.loads(p["media"])["media"] == "fresh-id"
    if mode == "upload":
        assert wire.calls[0][1]["photo"] == b"synthetic cover bytes"
    if mode in {"upload", "deleted"}:
        assert await db_conn.fetchval("SELECT value_data FROM global_settings WHERE key_name=$1", key) == "returned-id"
    if mode == "deleted":
        active = await repo.get_active_prompt_message(OWNER, DAY)
        assert (active is None) == (game == "trivia")
    assert (await repo.get_active_prompt_message(PEER, DAY))["message_id"] == PEER - 712000
    assert (await repo.get_active_prompt_message(OWNER, DAY + timedelta(days=1)))["message_id"] == 50
