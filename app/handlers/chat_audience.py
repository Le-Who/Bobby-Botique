"""Audience of an ordinary Telegram turn, independent of the sender's DM settings."""

from app.repos.chats import get_shared_turn_state


def shared_audience(message, owner: int) -> tuple[int | None, int | None] | None:
    """Only Telegram's own direct dialog can use an owner's private conversation."""
    chat = getattr(message, "chat", None)
    chat_id = getattr(chat, "id", None)
    if getattr(chat, "type", None) == "private" and chat_id == owner:
        return None
    topic = getattr(message, "message_thread_id", None)
    return (chat_id if isinstance(chat_id, int) else None, topic if isinstance(topic, int) else None)


async def state_for_turn(user_id, message, private_reader):
    scope = shared_audience(message, user_id)
    return await private_reader(user_id) if scope is None else await get_shared_turn_state(user_id, scope)


def shared_reply_parts(message, user_id: int, text: str) -> list[str] | None:
    """An explicit in-room reply is visible context; never follow external replies or other topics."""
    scope = shared_audience(message, user_id)
    reply = getattr(message, "reply_to_message", None)
    if scope is None or scope[0] is None or reply is None:
        return None
    previous = shared_audience(reply, user_id)
    if previous is None or previous[0] != scope[0]:
        return None
    # A Telegram forum topic starter may itself carry no message_thread_id.
    if previous[1] != scope[1] and not (
        previous[1] is None and scope[1] is not None and getattr(reply, "message_id", None) == scope[1]
    ):
        return None
    excerpt = (
        getattr(getattr(message, "quote", None), "text", None)
        or getattr(reply, "text", None)
        or getattr(reply, "caption", None)
    )
    if not isinstance(excerpt, str) or not excerpt.strip():
        return None
    return [f"Сообщение в этой теме, на которое отвечает пользователь:\n{excerpt[:4096]}\n\n", text]
