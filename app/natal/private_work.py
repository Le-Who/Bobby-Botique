"""Capture a durable account generation before accepting natal input work."""


async def capture_natal_epoch(user_id: int) -> int | None:
    """An explicit report does not require opting into long-term memory."""
    from app.repos.chats import capture_submission_epoch

    return await capture_submission_epoch(user_id)
