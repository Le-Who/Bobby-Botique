"""
Callback handlers — heavy AI actions.

Handles complex_search, fallback, and retry_last callbacks.
These are semaphore-guarded and run in background tasks.
"""

__all__ = [
    "cancel_long_wait_callback",
    "complex_search_callback",
    "continue_stream_callback",
    "fallback_callback",
    "retry_last_callback",
    "tts_reply_callback",
]

import asyncio
import contextlib
import logging
import re
from collections.abc import Awaitable, Callable
from typing import cast

from telegram import CallbackQuery, Message, Update
from telegram.ext import ContextTypes

from app import state
from app.handlers import agent
from app.handlers.callback_input import is_inaccessible_message
from app.handlers.callbacks import (
    _BUSY_TOAST,
    _HEAVY_CALLBACK_SEMAPHORE,
    _background_tasks,
)
from app.handlers.chat_audience import shared_audience, shared_reply_parts, state_for_turn
from app.i18n import t
from app.repos.chats import get_photo_append_origin, get_user_chat
from app.request_context import ensure_request_id as set_request_id
from app.request_context import set_user_context
from app.response_delivery.renderer import TelegramFloodWait
from app.runtime_settings.additional_prompts import render_additional_prompt
from app.utils.background_tasks import try_submit_task
from app.utils.metrics_middleware import MetricsMiddleware

_CODE_BLOCK_STRIP_RE = re.compile(r"```.*?```", flags=re.DOTALL)
_STALE_CONTINUATION_TOAST = "Этот ответ уже изменён или устарел. Отправьте исходный запрос ещё раз."


def _callback_language(query: CallbackQuery) -> str:
    language = getattr(getattr(query, "from_user", None), "language_code", None)
    return "en" if isinstance(language, str) and language.lower().startswith("en") else "ru"


async def _callback_with_message(update: Update) -> tuple[CallbackQuery, Message] | None:
    query = update.callback_query
    if query is None:
        return None
    message = query.message
    if message is None or is_inaccessible_message(message):
        await query.answer(t("error.original_not_found", _callback_language(query)))
        return None
    return query, cast(Message, message)


def _message_ref(message, chat_id=None) -> tuple[int, int] | None:
    message_id = getattr(message, "message_id", None)
    chat_id = getattr(getattr(message, "chat", None), "id", chat_id)
    return (message_id, chat_id) if isinstance(message_id, int) and isinstance(chat_id, int) else None


def _callback_source(query, context):
    original = getattr(query.message, "reply_to_message", None)
    if original is None:
        from app.handlers.retry_requests import message_request

        response_ref = _message_ref(query.message)
        if response_ref is None or state.get_last_bot_message(query.from_user.id) != response_ref:
            return None
        original = (getattr(context, "user_data", None) or {}).get("original_message")
        source = message_request(query.from_user.id)
        if source is not None and (
            source.response_ref != response_ref or source.source_ref != _message_ref(original, response_ref[1])
        ):
            return None
    scope = shared_audience(query.message, query.from_user.id)
    if scope is not None and (scope[0] is None or shared_audience(original, query.from_user.id) != scope):
        return None
    if getattr(getattr(original, "from_user", None), "id", None) != query.from_user.id:
        return None
    return original


def _continuation_request(query):
    from app.handlers.retry_requests import StaleRetryRequest, current_request, message_request

    user_id = query.from_user.id
    clicked = _message_ref(query.message)
    last = state.get_last_bot_message(user_id)
    source = message_request(user_id)
    request = current_request(user_id)
    audience = shared_audience(query.message, user_id)
    if audience is not None and (
        audience[0] is None or request is None or request.audience != audience or not request.shared_partial
    ):
        raise StaleRetryRequest("The original shared turn is unavailable here")
    if last is None and source is None and request is None:
        return None
    if clicked is None or request is None or request.response_ref != clicked:
        raise StaleRetryRequest("Continuation no longer owns this response")
    if request.source_ref is not None:
        if source is None or source.source_ref != request.source_ref:
            raise StaleRetryRequest("Continuation source changed")
        return request
    if (last is not None and last != clicked) or (source is not None and source.response_ref != clicked):
        raise StaleRetryRequest("Continuation response ownership is uncertain")
    original = _message_ref(getattr(query.message, "reply_to_message", None), clicked[1])
    if source is not None and original is not None and source.source_ref != original:
        raise StaleRetryRequest("Continuation source changed")
    return request


class _CallbackAdmission:
    def __init__(self, user_id: int, lock: asyncio.Lock):
        self.user_id = user_id
        self.lock = lock
        owner = asyncio.current_task()
        assert owner is not None
        self.owner: asyncio.Task = owner
        self.released = False
        state.get_user_state(user_id).is_processing = True
        state.register_active_task(user_id, self.owner)

    def bind_response(self, message) -> None:
        from app.handlers.retry_requests import message_request

        ref = _message_ref(message)
        if ref is not None:
            state.set_last_bot_message(self.user_id, *ref)
            source = message_request(self.user_id)
            if source is not None and source.owner is self.owner:
                source.response_ref = ref

    def transfer(self, task: asyncio.Task, message) -> None:
        from app.handlers.retry_requests import transfer_message_request

        transfer_message_request(self.user_id, self.owner, task)
        self.owner = task
        state.register_active_task(self.user_id, task)
        self.bind_response(message)
        task.add_done_callback(self.release)

    def release(self, owner: asyncio.Task | None) -> None:
        if self.released or self.owner is not owner:
            return
        self.released = True
        if state.get_active_task(self.user_id) is owner:
            state.clear_active_task(self.user_id)
            state.get_user_state(self.user_id).is_processing = False
        self.lock.release()


async def _admit_callback(
    query,
    original=None,
    *,
    validate: Callable[[], Awaitable[bool]] | None = None,
    source_ref: tuple[int, int] | None = None,
) -> _CallbackAdmission | None:
    from app.handlers.retry_requests import message_request, remember_message_request

    user_id = query.from_user.id
    user_lock = state.get_user_lock(user_id)
    user_state = state.get_user_state(user_id)
    owner = state.get_active_task(user_id)
    interaction = user_state.interaction
    if (
        user_lock.locked()
        or user_state.is_processing
        or (owner is not None and not owner.done())
        or (interaction is not None and interaction.task is not None)
    ):
        await query.answer(_BUSY_TOAST)
        return None
    await user_lock.acquire()
    admission = _CallbackAdmission(user_id, user_lock)
    try:
        if validate is not None and not await validate():
            admission.release(asyncio.current_task())
            await query.answer(_STALE_CONTINUATION_TOAST)
            return None
        source_ref = source_ref or _message_ref(original, getattr(getattr(query.message, "chat", None), "id", None))
        if source_ref is not None:
            remember_message_request(user_id, *source_ref, admission.owner)
        else:
            source = message_request(user_id)
            if source is not None and source.response_ref == _message_ref(query.message):
                source.owner = admission.owner
            else:
                remember_message_request(user_id, None, 0, admission.owner)
        admission.bind_response(query.message)
        await query.answer()
    except BaseException:
        admission.release(asyncio.current_task())
        raise
    return admission


async def _schedule_ai_callback(coroutine, placeholder, *, operation: str, nested=None) -> asyncio.Task | None:
    from app.runtime_settings.lifecycle import current_operation_snapshot, runtime_settings_scope

    snapshot = current_operation_snapshot()

    async def request_worker():
        if snapshot is None:
            await coroutine
        else:
            async with runtime_settings_scope(snapshot):
                await coroutine

    task = try_submit_task(request_worker(), operation=operation)
    if task is None:
        coroutine.close()
        if nested is not None:
            nested.close()
        await placeholder.edit_text(t("role.server_overloaded"))
        return None
    task.add_done_callback(lambda _task: coroutine.close())
    if nested is not None:
        task.add_done_callback(lambda _task: nested.close())
    _background_tasks.add(task)
    task.add_done_callback(_background_tasks.discard)
    return task


def _strip_tts_code_blocks(text: str) -> str:
    return _CODE_BLOCK_STRIP_RE.sub("", text)


async def complex_search_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    callback = await _callback_with_message(update)
    if callback is None:
        return
    query, placeholder_message = callback
    set_request_id(f"tgcb-{query.from_user.id}-{query.id}")
    set_user_context(query.from_user.id, getattr(placeholder_message.chat, "id", None))

    from app.handlers.retry_requests import pending_photo_choice

    parts = (query.data or "").split(":", 2)
    action = parts[1] if len(parts) > 1 else ""
    direct = parts[2:] == ["direct"]
    clicked = _message_ref(placeholder_message)
    user_id = query.from_user.id
    pending = pending_photo_choice(user_id, clicked) if direct else None
    if direct and (pending is None or action not in ("cancel", "vision_only", "confirm")):
        await query.answer("Этот выбор уже закрыт. Отправьте фото ещё раз.")
        return

    if action == "cancel":
        if pending is not None:
            pending.photo_choice = None
        await query.answer()
        await placeholder_message.delete()
        return

    original_message = pending.photo_choice if pending is not None else _callback_source(query, context)

    if not original_message:
        from app.utils.keyboards import error_with_back_keyboard

        await query.answer()
        await placeholder_message.edit_text(
            t("error.original_not_found"),
            reply_markup=error_with_back_keyboard("start_menu", "⬅️ Меню"),
        )
        return

    async def claim() -> bool:
        if pending is None or pending_photo_choice(user_id, clicked) is not pending:
            return False
        pending.photo_choice = None
        return True

    admission = await _admit_callback(query, original_message, validate=claim if direct else None)
    if admission is None:
        return
    try:
        task_to_run = None
        if action == "vision_only":
            await placeholder_message.edit_text(t("processing.describing_image"))
            chat = await get_photo_append_origin(user_id) if direct else await get_user_chat(user_id)
            if chat is not None:
                task_to_run = agent._handle_photo(placeholder_message, original_message, chat)
        elif action == "confirm":
            search_prefix = "??" if (original_message.caption and original_message.caption.startswith("??")) else "?"
            if direct and search_prefix == "?":
                task_to_run = agent._handle_complex_agent_search(
                    placeholder_message, original_message, search_prefix, direct_quick=True
                )
            else:
                task_to_run = agent._handle_complex_agent_search(placeholder_message, original_message, search_prefix)

        if task_to_run:

            async def task_wrapper() -> None:
                try:
                    from app.adapters.concurrency import ultra_heavy_semaphore

                    async with (
                        ultra_heavy_semaphore,
                        MetricsMiddleware("complex_search_callback", user_id=user_id),
                    ):
                        await task_to_run
                except TelegramFloodWait:
                    return
                except Exception as e:
                    logging.error("complex_search task failed: %s", e, exc_info=True)
                    with contextlib.suppress(Exception):
                        await placeholder_message.edit_text(t("error.generic"))

            task = await _schedule_ai_callback(
                task_wrapper(), placeholder_message, operation="callback.complex_search", nested=task_to_run
            )

            if task is not None:
                admission.transfer(task, placeholder_message)
    finally:
        admission.release(asyncio.current_task())


async def fallback_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    callback = await _callback_with_message(update)
    if callback is None:
        return
    query, placeholder_message = callback
    set_request_id(f"tgcb-{query.from_user.id}-{query.id}")
    set_user_context(query.from_user.id, getattr(placeholder_message.chat, "id", None))

    parts = (query.data or "").split(":", 2)
    action = parts[1] if len(parts) > 1 else ""
    model_override = parts[2] if len(parts) > 2 else ""

    if action == "cancel":
        await query.answer()
        await placeholder_message.edit_text(t("btn.operation_cancelled"))
        return

    original_message = _callback_source(query, context)

    if not original_message:
        from app.utils.keyboards import error_with_back_keyboard

        await query.answer()
        await placeholder_message.edit_text(
            t("error.original_not_found"),
            reply_markup=error_with_back_keyboard("start_menu", "⬅️ Меню"),
        )
        return

    user_id = query.from_user.id
    admission = await _admit_callback(query, original_message)
    if admission is None:
        return
    try:

        async def task_wrapper() -> None:
            try:
                async with _HEAVY_CALLBACK_SEMAPHORE:
                    if action == "confirm":
                        user_message = original_message.text
                        from app.voice_intent import detect_tts_intent

                        chat_state, voice_decision = await asyncio.gather(
                            state_for_turn(user_id, placeholder_message, get_user_chat),
                            detect_tts_intent(user_text=user_message),
                        )

                        async with MetricsMiddleware("fallback_callback", user_id=user_id):
                            await agent._handle_regular_chat(
                                placeholder_message,  # type: ignore[arg-type]
                                user_id,
                                user_message,
                                chat_state,
                                model_override=model_override,
                                user_parts=shared_reply_parts(original_message, user_id, user_message),
                                reply_with_voice=voice_decision.explicit_tts,
                            )
            except TelegramFloodWait:
                return
            except Exception as e:
                logging.error("fallback task failed: %s", e, exc_info=True)
                with contextlib.suppress(Exception):
                    await placeholder_message.edit_text(t("error.generic"))

        task = await _schedule_ai_callback(task_wrapper(), placeholder_message, operation="callback.fallback")

        if task is not None:
            admission.transfer(task, placeholder_message)
    finally:
        admission.release(asyncio.current_task())


async def cancel_long_wait_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Cancel only the matching, still-pending reply before enabling retry."""
    del context
    query = update.callback_query
    if query is None:
        return
    lang = _callback_language(query)
    message = query.message
    response_ref = _message_ref(message)
    user = update.effective_user
    if response_ref is None or user is None:
        await query.answer(t("error.original_not_found", lang))
        return
    user_id = user.id
    message_id, chat_id = response_ref
    from app.utils.heartbeat import is_heartbeat_active

    placeholder_owner = state.get_last_bot_message(user_id)
    if (
        query.data != f"retry_wait:{message_id}"
        or placeholder_owner != response_ref
        or not is_heartbeat_active(message_id, chat_id=chat_id)
    ):
        await query.answer(t("processing.long_wait_finished", lang))
        return
    owner = state.get_active_task(user_id)
    if owner is None or not state.cancel_active_task(user_id):
        await query.answer(t("processing.long_wait_finished", lang))
        return

    try:
        async with asyncio.timeout(5.0):
            completion: asyncio.Future[None] = asyncio.get_running_loop().create_future()
            owner.add_done_callback(lambda _owner: completion.set_result(None))
            await asyncio.shield(completion)
            async with state.get_user_lock(user_id):
                pass
    except TimeoutError:
        await query.answer(t("processing.long_wait_stopping", lang))
        return

    def superseded() -> bool:
        return (
            state.get_active_task(user_id) not in (None, owner)
            or state.get_last_bot_message(user_id) is not placeholder_owner
        )

    if superseded():
        await query.answer(t("processing.long_wait_finished", lang))
        return

    await query.answer(t("processing.long_wait_stopped", lang))
    if is_inaccessible_message(message) or superseded():
        return
    from app.errors import build_retry_and_roles_keyboard

    await query.edit_message_text(
        t("processing.long_wait_retry_prompt", lang),
        reply_markup=build_retry_and_roles_keyboard(include_roles=False),
    )


async def retry_last_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Replay the owned logical request, preserving its original chat/search route."""
    del context
    callback = await _callback_with_message(update)
    if callback is None:
        return
    query, message = callback
    user_id = query.from_user.id
    set_request_id(f"tgcb-{user_id}-{query.id}")
    set_user_context(user_id, getattr(message.chat, "id", None))
    from app.handlers.retry_requests import (
        StaleRetryRequest,
        current_request,
        legacy_request,
        message_request,
        retry_history,
        scope_matches,
    )
    from app.state import ensure_state_loaded, get_last_sent_message

    await ensure_state_loaded(user_id)
    identity = (query.data or "").partition(":")[2]
    owner_dm = shared_audience(message, user_id) is None
    legacy_text = get_last_sent_message(user_id) if not identity and owner_dm else None
    if not identity and current_request(user_id) is None and not legacy_text:
        from app.utils.keyboards import error_with_back_keyboard

        await query.answer()
        await query.edit_message_text(
            t("error.no_retry_data"), reply_markup=error_with_back_keyboard("start_menu", "⬅️ Меню")
        )
        return

    user_lock = state.get_user_lock(user_id)
    owner = state.get_active_task(user_id)
    interaction = state.get_user_state(user_id).interaction
    if (
        user_lock.locked()
        or (owner is not None and not owner.done())
        or (interaction is not None and interaction.task is not None)
    ):
        await query.answer(_BUSY_TOAST)
        return
    await user_lock.acquire()
    handed_off = False
    request = None
    try:
        request = current_request(user_id)
        chat_state = (
            await get_user_chat(user_id)
            if request is not None and request.kind == "search"
            else await state_for_turn(user_id, message, get_user_chat)
        )
        source_ref = (message.message_id, message.chat.id)
        if identity:
            if request is None or request.identity != identity or request.response_ref != source_ref:
                raise StaleRetryRequest("Retry no longer owns this response")
        elif request is not None and request.response_ref is not None and request.response_ref != source_ref:
            raise StaleRetryRequest("Legacy retry no longer owns this response")
        if request is None:
            if not legacy_text:
                raise StaleRetryRequest("Retry data expired")
            request = legacy_request(user_id, legacy_text, chat_state)
        if not scope_matches(request, chat_state) or not request.replayable:
            raise StaleRetryRequest("Retry generation or branch changed")
        if request.running:
            await query.answer(_BUSY_TOAST)
            return
        if request.kind == "chat":
            retry_history(request, chat_state)
        request.running = True
        await query.answer()
        reply_text = getattr(message, "reply_text", None)
        if not callable(reply_text):
            return
        placeholder_message = await reply_text(t("processing.retry"))
        state.set_last_bot_message(user_id, placeholder_message.message_id, placeholder_message.chat.id)
        replay = request
        response_ref_before_attempt = replay.response_ref
        released = False
        task = None

        def release_admission() -> None:
            nonlocal released
            if released:
                return
            released = True
            replay.running = False
            if state.get_active_task(user_id) is task:
                state.clear_active_task(user_id)
            user_lock.release()

        async def _retry_wrapper() -> None:
            try:
                async with _HEAVY_CALLBACK_SEMAPHORE, MetricsMiddleware("retry_last_callback", user_id=user_id):
                    if current_request(user_id) is not replay or not scope_matches(replay, chat_state):
                        raise StaleRetryRequest("Retry was superseded before execution")
                    if replay.kind == "search":
                        await agent._handle_qna_search(
                            placeholder_message,
                            replay.user_text,
                            chat_state,
                            search_query=replay.search_query,
                            user_id=user_id,
                            retry_request=replay,
                        )
                    else:
                        await agent._handle_regular_chat(
                            placeholder_message,
                            user_id,
                            replay.user_text,
                            chat_state,
                            retry_request=replay,
                            capture_text_memory=replay.capture_text_memory,
                            is_forward_batch=replay.is_forward_batch,
                            reply_with_voice=replay.reply_with_voice,
                            user_parts=list(replay.text_parts) if replay.text_parts is not None else None,
                        )
            except TelegramFloodWait:
                return
            except asyncio.CancelledError:
                raise
            except Exception as error:
                logging.error("retry_last_callback failed (error_type=%s)", type(error).__name__)
                if replay.response_ref != response_ref_before_attempt:
                    return
                with contextlib.suppress(Exception):
                    from app.errors import build_retry_and_roles_keyboard

                    await placeholder_message.edit_text(
                        t("error.retry_failed"),
                        reply_markup=build_retry_and_roles_keyboard(retry_callback=replay.callback_data),
                    )
                    replay.response_ref = (placeholder_message.message_id, placeholder_message.chat.id)
            finally:
                release_admission()

        task = await _schedule_ai_callback(_retry_wrapper(), placeholder_message, operation="callback.retry")
        if task is None:
            return
        source = message_request(user_id)
        if source is not None and source.response_ref == source_ref:
            source.owner = task
            source.response_ref = (placeholder_message.message_id, placeholder_message.chat.id)
        state.register_active_task(user_id, task)
        task.add_done_callback(lambda _: release_admission())
        handed_off = True
    except StaleRetryRequest:
        await query.answer("Этот запрос уже изменён или устарел. Отправьте его снова.", show_alert=True)
    finally:
        if not handed_off:
            if request is not None:
                request.running = False
            user_lock.release()


async def tts_reply_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Generate voice reply for the current AI response (🔊 Озвучить button)."""
    callback = await _callback_with_message(update)
    if callback is None:
        return
    query, message = callback
    set_request_id(f"tgcb-{query.from_user.id}-{query.id}")
    set_user_context(query.from_user.id, getattr(message.chat, "id", None))

    response_text = message.text

    if message.reply_markup:
        for row in message.reply_markup.inline_keyboard:
            for btn in row:
                if btn.web_app and "/reader?id=" in btn.web_app.url:
                    uid = btn.web_app.url.split("/reader?id=")[1].split("&")[0]
                    try:
                        from app.cache import get_long_message

                        full_text = await get_long_message(uid)
                        if full_text:
                            response_text = full_text
                            logging.info(
                                "tts_reply_callback: Fetched full text (%d chars) for uid=%s", len(full_text), uid
                            )
                    except Exception as e:
                        logging.warning("tts_reply_callback: Failed to load long message from cache: %s", e)
                    break

    if not response_text or len(response_text.strip()) < 5:
        await query.answer(
            "Нет текста для озвучивания."
            if not (response_text or "").strip()
            else "Ответ слишком короткий для озвучки."
        )
        return

    response_text = _strip_tts_code_blocks(response_text)

    chat_id = message.chat_id
    message_id = message.message_id

    try:
        from app.repos.chats import get_voice_reply_settings

        chat_state = await get_voice_reply_settings(query.from_user.id)
        from app.voice_engine import fire_voice_reply, voice_enqueue_feedback
        from app.voice_intent import build_voice_source_key

        enqueue_result = await fire_voice_reply(
            bot=query.get_bot(),
            user_id=query.from_user.id,
            chat_id=chat_id,
            reply_to_message_id=message_id,
            response_text=response_text,
            voice=chat_state.voice_id or "",
            tts_temperature=chat_state.tts_temperature,
            source_key=build_voice_source_key("tts_button", chat_id, message_id),
        )
        feedback = voice_enqueue_feedback(enqueue_result)
    except Exception as e:
        logging.error("TTS reply callback failed: %s", e)
        feedback = "Не удалось подтвердить озвучку. Попробуйте позже."
    await query.answer(feedback)


_INTERRUPTION_FOOTERS = (
    "\n\n⏰ _(ответ был прерван по таймауту)_",
    "\n\n⚠️ _(ответ был прерван из-за ошибки сервера)_",
    "\n\n⚠️ _(ответ был прерван из-за непредвиденной ошибки)_",
    "\n\n⚠️ _(ответ был прерван из-за ошибки API)_",
)


def _strip_interruption_footer(text: str) -> str:
    """Remove the machine-appended interruption footer from partial text."""
    for footer in _INTERRUPTION_FOOTERS:
        if text.endswith(footer):
            return text[: -len(footer)]
    return text


async def continue_stream_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Continue generating a response from where it was interrupted (▶️ Продолжить button)."""
    callback = await _callback_with_message(update)
    if callback is None:
        return
    query, message = callback
    set_request_id(f"tgcb-{query.from_user.id}-{query.id}")
    user_id = query.from_user.id
    set_user_context(user_id, getattr(message.chat, "id", None))

    from app.handlers.retry_requests import StaleRetryRequest, current_request, message_request, scope_matches

    try:
        request = _continuation_request(query)
    except StaleRetryRequest:
        await query.answer(_STALE_CONTINUATION_TOAST)
        return
    shared = request is not None and request.audience is not None
    partial_text = message.text or ""
    if not shared and len(partial_text.strip()) < 10:
        await query.answer("❌")
        return
    clean_partial = _strip_interruption_footer(partial_text)
    chat_state = None
    legacy_scope: tuple[int, object | None] | None = None

    async def validate_continuation() -> bool:
        nonlocal chat_state, legacy_scope
        current = await state_for_turn(user_id, message, get_user_chat)
        if current is None or current_request(user_id) is not request:
            return False
        if request is not None:
            if request.response_ref != _message_ref(message) or not scope_matches(request, current):
                return False
            if request.source_ref is not None:
                source = message_request(user_id)
                if source is None or source.source_ref != request.source_ref:
                    return False
        else:
            if getattr(current, "private_data_blocked", False):
                return False
            scope = (int(getattr(current, "memory_epoch", 0) or 0), getattr(current, "branch_id", None))
            if legacy_scope is not None and legacy_scope != scope:
                return False
            legacy_scope = scope
        chat_state = current
        return True

    admission = await _admit_callback(
        query,
        getattr(message, "reply_to_message", None),
        validate=validate_continuation,
        source_ref=request.source_ref if request is not None else None,
    )
    if admission is None:
        return
    try:
        placeholder_message = await message.reply_text(t("processing.continuing"))

        from app.handlers.agent import _handle_regular_chat

        _clean_partial = clean_partial
        _continuation_prompt = render_additional_prompt("chat.continue")

        async def _continue_wrapper() -> None:
            try:
                async with _HEAVY_CALLBACK_SEMAPHORE:
                    from app.metrics import role_conv_metrics
                    from app.utils.background_tasks import submit_task

                    if not await validate_continuation():
                        await placeholder_message.edit_text(_STALE_CONTINUATION_TOAST)
                        return
                    _chat_state = chat_state
                    assert _chat_state is not None
                    if shared:
                        assert request is not None and request.shared_partial is not None
                        _chat_state.history = [
                            {"role": "user", "parts": list(request.text_parts or (request.user_text,))},
                            {"role": "model", "parts": [request.shared_partial]},
                        ]
                    elif not _chat_state.history or _chat_state.history[-1].get("role") != "model":
                        _chat_state.history.append({"role": "model", "parts": [_clean_partial]})
                    submit_task(role_conv_metrics.record_stream_recovery())

                    async with MetricsMiddleware("continue_stream_callback", user_id=user_id):
                        await _handle_regular_chat(
                            placeholder_message,
                            user_id,
                            _continuation_prompt,
                            _chat_state,
                            **({"continuation": request} if shared else {}),
                        )
            except TelegramFloodWait:
                return
            except Exception as e:
                logging.error("continue_stream_callback failed: %s", e, exc_info=True)
                try:
                    from app.utils.keyboards import error_with_back_keyboard

                    await placeholder_message.edit_text(
                        t("error.retry_failed"),
                        reply_markup=error_with_back_keyboard("start_menu", "⬅️ Меню"),
                    )
                except Exception:
                    pass

        task = await _schedule_ai_callback(_continue_wrapper(), placeholder_message, operation="callback.continue")

        if task is not None:
            admission.transfer(task, placeholder_message)
    finally:
        admission.release(asyncio.current_task())
