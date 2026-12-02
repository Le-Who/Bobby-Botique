"""PostgreSQL contracts for inline-board identity and concurrent replies."""

import asyncio
from uuid import uuid4

import pytest

from app.repos import boards_repo

pytestmark = pytest.mark.integration


@pytest.mark.asyncio
async def test_board_binding_and_reply_retries_are_atomic(contract_pool, monkeypatch):
    monkeypatch.setattr(boards_repo, "_TABLE_VERIFIED", True)
    inline_id = f"offline-board-{uuid4()}"
    creator_id = 10**12 + uuid4().int % 10**12
    with pytest.raises(boards_repo.BoardCreatorUnavailable):
        await boards_repo.create_board(inline_id, "Ideas", creator_id=creator_id)
    async with contract_pool.acquire() as connection:
        await connection.execute("INSERT INTO users (user_id, is_authorized) VALUES ($1, 1)", creator_id)
    board_id = await boards_repo.create_board(inline_id, "Ideas", creator_id=creator_id)
    assert board_id is not None
    assert await boards_repo.bind_board_reply(board_id=board_id, creator_id=202, chat_id=-10003, message_id=80) is None

    contenders = await asyncio.gather(
        boards_repo.bind_board_reply(board_id=board_id, creator_id=creator_id, chat_id=-10001, message_id=81),
        boards_repo.bind_board_reply(board_id=board_id, creator_id=creator_id, chat_id=-10002, message_id=82),
    )
    [winner] = [board for board in contenders if board is not None]
    assert (
        await boards_repo.bind_board_reply(
            board_id=board_id, creator_id=creator_id, chat_id=winner["chat_id"], message_id=winner["message_id"]
        )
        == winner
    )

    await asyncio.gather(
        boards_repo.add_entry(board_id, "Member", "first", message_id=100),
        boards_repo.add_entry(board_id, "Member", "first", message_id=100),
        boards_repo.add_entry(board_id, "Member", "second", message_id=101),
    )
    latest = await boards_repo.get_board_by_chat_msg(winner["chat_id"], winner["message_id"])
    assert latest is not None
    assert sorted((entry["message_id"], entry["text"]) for entry in latest["entries"]) == [
        (100, "first"),
        (101, "second"),
    ]
    assert latest["entries_since_last_synthesis"] == 2

    assert await boards_repo.update_summary(board_id, "last good summary", expected_entry_count=2)
    await boards_repo.add_entry(board_id, "Member", "third", message_id=102)
    assert not await boards_repo.update_summary(board_id, " \n ", expected_entry_count=3)
    latest = await boards_repo.get_board_by_inline_msg(inline_id)
    assert latest is not None
    assert latest["last_summary"] == "last good summary"
    assert latest["entries_since_last_synthesis"] == 1
