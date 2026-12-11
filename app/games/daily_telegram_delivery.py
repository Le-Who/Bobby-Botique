"""Shared scheduling and recipient-failure policy for the three daily games."""

from __future__ import annotations

from datetime import date, datetime

from telegram.error import BadRequest, Forbidden

from app.repos import crocodile_daily as repo


def is_unreachable_chat_error(error: BaseException) -> bool:
    """Distinguish an unreachable private chat from a bad photo or transient error."""
    message = str(error).lower()
    if isinstance(error, BadRequest):
        return "chat not found" in message
    if isinstance(error, Forbidden):
        return any(
            phrase in message for phrase in ("bot was blocked", "user is deactivated", "can't initiate conversation")
        )
    return False


async def retire_unreachable_daily_recipient(user_id: int, error: BaseException, *, discovery: bool) -> bool:
    """Stop repeated sends until the player returns or discovery snooze expires."""
    if not is_unreachable_chat_error(error):
        return False
    if discovery:
        await repo.snooze_discovery(user_id)
    else:
        await repo.unsubscribe(user_id)
        await repo.snooze_discovery(user_id)
    return True


async def enqueue_daily_audiences(*, game: str, default_game: str, today: date, now: datetime) -> None:
    """Queue opted-in players first; only the default game may send discovery offers."""
    due = await repo.get_due_deliveries(puzzle_date=today, now=now, game_mode=game, default_game_mode=default_game)
    from app.broadcast_jobs import enqueue_scheduled

    if due:
        await enqueue_scheduled(
            channel="daily_challenge",
            user_ids=[int(item["user_id"]) for item in due],
            effective_date=today,
            variant=game,
            mode="delivery",
        )
    if game == default_game and (discovery := await repo.get_discovery_candidates(now=now)):
        await enqueue_scheduled(
            channel="daily_challenge",
            user_ids=[int(item["user_id"]) for item in discovery],
            effective_date=today,
            variant=game,
            mode="offer",
        )
