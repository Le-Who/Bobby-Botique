"""Request-scoped retry ownership; no provider text or durable schema changes."""

import asyncio
import uuid
import weakref
from dataclasses import dataclass
from typing import Literal

from telegram import Message

from app import state
from app.repos.photo_quick_search import PhotoQuickSearchInput

_MAX_SHARED_PARTIAL = 32_768


class StaleRetryRequest(ValueError):
    pass


@dataclass(slots=True)
class MessageRequest:
    source_ref: tuple[int, int]
    owner: asyncio.Task
    response_ref: tuple[int, int] | None = None
    photo_choice: Message | None = None


_message_requests: weakref.WeakKeyDictionary[state.UserState, MessageRequest] = weakref.WeakKeyDictionary()


def message_request(user_id: int) -> MessageRequest | None:
    return _message_requests.get(state.get_user_state(user_id))


def pending_photo_choice(user_id: int, menu: tuple[int, int] | None) -> MessageRequest | None:
    request = message_request(user_id)
    if (
        menu is None
        or menu[1] != user_id
        or request is None
        or request.response_ref != menu
        or state.get_last_bot_message(user_id) != menu
    ):
        return None
    photo = request.photo_choice
    if (
        photo is None
        or photo.from_user is None
        or photo.from_user.id != user_id
        or photo.chat_id != user_id
        or request.source_ref != (photo.message_id, user_id)
    ):
        return None
    return request


def remember_message_request(user_id: int, message_id, chat_id: int, owner: asyncio.Task) -> None:
    user_state = state.get_user_state(user_id)
    if isinstance(message_id, int):
        _message_requests[user_state] = MessageRequest((message_id, chat_id), owner)
    else:
        _message_requests.pop(user_state, None)


def transfer_message_request(user_id: int, previous_owner: asyncio.Task | None, owner: asyncio.Task) -> None:
    request = message_request(user_id)
    if request is not None and request.owner is previous_owner:
        request.owner = owner


@dataclass(slots=True)
class RetryRequest:
    identity: str
    kind: Literal["chat", "search"]
    user_text: str
    search_query: str | None
    generation: int
    branch_id: object | None
    history_start: int | None
    response_ref: tuple[int, int] | None = None
    memory_scheduled: bool = False
    running: bool = False
    capture_text_memory: bool = True
    is_forward_batch: bool = False
    reply_with_voice: bool = False
    text_parts: tuple[str, ...] | None = None
    replayable: bool = True
    source_ref: tuple[int, int] | None = None
    saved_tail_id: int | None = None

    audience: tuple[int | None, int | None] | None = None
    shared_partial: str | None = None

    def record_shared_partial(self, text: str | None, *, restart: bool) -> None:
        """Only the latest delivered button can resume; never persist or silently truncate its context."""
        previous = "" if restart else self.shared_partial or ""
        size = len(previous) + bool(previous) + len(text or "")
        self.shared_partial = (
            (f"{previous}\n{text}" if previous else text) if text and size <= _MAX_SHARED_PARTIAL else None
        )

    @property
    def callback_data(self) -> str:
        return f"retry_last:{self.identity}"


def current_request(user_id: int) -> RetryRequest | None:
    user_state = state.get_user_state(user_id)
    value = user_state.retry_request
    if isinstance(value, RetryRequest):
        return value
    user_state.retry_request = None
    return None


def _shared_scope(chat_state) -> tuple[int | None, int | None] | None:
    scope = getattr(chat_state, "audience", None)
    return scope if isinstance(scope, tuple) else None


def scope_matches(request: RetryRequest, chat_state) -> bool:
    return (
        not getattr(chat_state, "private_data_blocked", False)
        and request.generation == int(getattr(chat_state, "memory_epoch", 0) or 0)
        and request.branch_id == getattr(chat_state, "branch_id", None)
        and request.audience == _shared_scope(chat_state)
        and (request.audience is None or bool(getattr(chat_state, "_has_persisted_chat", False)))
    )


def request_is_current(user_id: int, request: RetryRequest, chat_state) -> bool:
    return current_request(user_id) is request and scope_matches(request, chat_state)


def begin_request(
    user_id: int,
    kind: Literal["chat", "search"],
    text: str,
    chat_state,
    *,
    search_query: str | None = None,
    retry: RetryRequest | None = None,
) -> RetryRequest:
    photo_search = isinstance(chat_state, PhotoQuickSearchInput)
    if photo_search and (kind != "search" or retry is not None):
        raise StaleRetryRequest("A photo's quick-search snapshot is only for its initial search")
    if retry is not None:
        if (
            current_request(user_id) is not retry
            or not scope_matches(retry, chat_state)
            or (retry.history_start is None and kind != "search")
        ):
            raise StaleRetryRequest("Retry scope changed")
        return retry
    history_start = None if photo_search else len(getattr(chat_state, "history", ()))
    request = RetryRequest(
        uuid.uuid4().hex[:16],
        kind,
        text,
        search_query,
        int(getattr(chat_state, "memory_epoch", 0) or 0),
        getattr(chat_state, "branch_id", None),
        history_start,
        audience=_shared_scope(chat_state),
    )
    try:
        owner = asyncio.current_task()
    except RuntimeError:
        owner = None
    source = message_request(user_id)
    if owner is not None and state.get_active_task(user_id) is owner and source is not None and source.owner is owner:
        request.source_ref = source.source_ref
    state.get_user_state(user_id).retry_request = request
    return request


def retry_history(request: RetryRequest, chat_state) -> list:
    """Trim only the exact last logical turn; callers retain the original for rollback."""
    start = request.history_start
    if start is None:
        raise StaleRetryRequest("Search requests have no chat turn to rewrite")
    history = chat_state.history
    if request.saved_tail_id is not None:
        if request.saved_tail_id != getattr(chat_state, "_history_tail_id", None) or len(history) < 2:
            raise StaleRetryRequest("Persisted turn is no longer last")
        start = len(history) - 2
    if len(history) == start:
        return list(history)
    if start >= len(history) or len(history) > start + 2:
        raise StaleRetryRequest("Retry history changed")
    turn = history[start]
    text = "".join(
        part if isinstance(part, str) else part.get("text", "") if isinstance(part, dict) else ""
        for part in turn.get("parts", [])
    )
    expected_text = "".join(request.text_parts) if request.text_parts is not None else request.user_text
    if turn.get("role") != "user" or text != expected_text:
        raise StaleRetryRequest("Retry history no longer belongs to the request")
    return list(history[:start])


def bind_response(request: RetryRequest, outcome) -> None:
    receipt = getattr(outcome, "receipt", None)
    ref = getattr(receipt, "final_message", None)
    if ref is not None and isinstance(ref.message_id, int) and isinstance(ref.chat_id, int):
        request.response_ref = (ref.message_id, ref.chat_id)


def legacy_request(user_id: int, text: str, chat_state) -> RetryRequest:
    kind: Literal["chat", "search"] = "search" if text.startswith("?") and not text.startswith("??") else "chat"
    query = text[1:].strip() if kind == "search" else None
    request = begin_request(user_id, kind, query if query is not None else text, chat_state, search_query=query)
    history = chat_state.history
    if (
        kind == "chat"
        and len(history) >= 2
        and history[-2].get("role") == "user"
        and history[-1].get("role") == "model"
    ):
        request.history_start = len(history) - 2
        try:
            retry_history(request, chat_state)
        except StaleRetryRequest:
            request.history_start = len(history)
        else:
            request.memory_scheduled = True
    return request
