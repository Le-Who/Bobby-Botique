"""Thin message router — dispatches incoming messages to specialized sub-modules.

Sub-modules:
    msg_media    — media group accumulation, deferred processing
    msg_roles    — role creation (AI / manual), role/conversation rename
    msg_document — document upload, document-mode Q&A

Key architectural decisions:
    - All handlers use ``update.effective_message`` instead of ``update.message``
      so filters work safely across message/edited_message/channel_post update types.
    - ``handle_request``        — new messages only (filters.UpdateType.MESSAGE)
    - ``handle_edited_request`` — edited messages (filters.UpdateType.EDITED_MESSAGE)
      Supersedes the same source request and reuses its owned bot reply in-place.
"""

import asyncio
import logging
import time
from collections.abc import Callable

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Message, Update
from telegram.error import BadRequest, NetworkError
from telegram.ext import (
    Application,
    ApplicationHandlerStop,
    CallbackQueryHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

from app import state
from app.config import settings
from app.handlers.chat_audience import shared_audience
from app.handlers.msg_document import handle_document, handle_document_mode_interaction
from app.handlers.msg_media import (
    process_media_group_update,
)
from app.handlers.msg_roles import (
    handle_conversation_rename,
    handle_custom_role_generation,
    handle_edit_prompt,
    handle_manual_role_input,
    handle_role_rename,
)
from app.handlers.msg_voice import handle_voice_inline
from app.i18n import detect_language, t
from app.metrics import metrics_collector
from app.middleware.debounce import SpeechIngressReservation
from app.observability.content import content_fields
from app.repos.users import is_authorized
from app.request_context import ensure_request_id as set_request_id
from app.request_context import set_user_context
from app.security import check_user_rate_limit
from app.tracing import bind_request_span
from app.utils.api_logger import api_logger
from app.utils.background_tasks import submit_task, try_submit_task
from app.utils.chat_actions import send_chat_action
from app.utils.heartbeat import (
    InitialChatStage,
    register_heartbeat,
    register_wait_notice,
    retire_heartbeat,
    stop_heartbeat,
    unregister_heartbeat,
)
from app.utils.keyboards import DIRECT_PHOTO_CHOICE_MARKUP, PHOTO_CHOICE_TEXT


async def show_long_wait_retry(
    placeholder_message,
    done_event: asyncio.Event,
    *,
    delay_seconds: float = 60.0,
    lang: str = "ru",
) -> None:
    """Offer a safe cancel-and-retry path if no response text arrives soon."""
    try:
        await asyncio.wait_for(done_event.wait(), timeout=delay_seconds)
        return
    except TimeoutError:
        pass
    if done_event.is_set():
        return
    if isinstance(done_event, InitialChatStage):
        done_event.confirmed = None
    try:
        await placeholder_message.edit_text(
            t("processing.long_wait", lang),
            reply_markup=InlineKeyboardMarkup(
                [
                    [
                        InlineKeyboardButton(
                            t("btn.stop_and_retry", lang),
                            callback_data=f"retry_wait:{placeholder_message.message_id}",
                        )
                    ]
                ]
            ),
        )
    except (BadRequest, NetworkError) as exc:
        logging.debug("Long-wait notice skipped: %s", type(exc).__name__)


def chunk_message(text: str, max_length: int = 4096) -> list[str]:
    """Split *text* into chunks of at most *max_length* characters.

    Split priority per chunk boundary: newline → space → hard cut.
    Each chunk is stripped; empty chunks are silently dropped.

    Args:
        text: The text to split.
        max_length: Maximum character count per chunk. Must be > 0.

    Raises:
        ValueError: If *max_length* is not positive.
    """
    if max_length <= 0:
        raise ValueError("max_length must be > 0")
    if not text:
        return []

    chunks: list[str] = []
    text_length = len(text)
    start_idx = 0

    while start_idx < text_length:
        remaining_length = text_length - start_idx
        if remaining_length <= max_length:
            chunk = text[start_idx:].strip()
            if chunk:
                chunks.append(chunk)
            break

        window = text[start_idx : start_idx + max_length]

        nl_pos = window.rfind("\n")
        if nl_pos > 0:
            chunk = text[start_idx : start_idx + nl_pos].strip()
            start_idx += nl_pos + 1
        else:
            sp_pos = window.rfind(" ")
            if sp_pos > 0:
                chunk = text[start_idx : start_idx + sp_pos].strip()
                start_idx += sp_pos + 1
            else:
                chunk = window.strip()
                start_idx += max_length

        if chunk:
            chunks.append(chunk)

    return chunks


async def _send_busy_ephemeral(update: Update) -> None:
    """Send localized busy toast that self-destructs after 4s."""
    msg_obj = update.effective_message
    text = msg_obj.text if msg_obj else None
    lang = detect_language(text)
    if not msg_obj:
        return
    try:
        busy_msg = await msg_obj.reply_text(t("busy.toast", lang))

        async def _del() -> None:
            await asyncio.sleep(4)
            try:
                await busy_msg.delete()
            except Exception:
                pass

        submit_task(_del())
    except Exception as e:
        logging.warning("Failed to send busy toast: %s", e)


async def _cancel_and_drain(task: asyncio.Task, *, cancellation: asyncio.CancelledError | None = None) -> None:
    """Keep cancelled request work owned through asynchronous cleanup."""
    if not task.done() and not task.cancelling():
        task.cancel()
    completion: asyncio.Future[None] = asyncio.get_running_loop().create_future()
    task.add_done_callback(lambda _owner: completion.set_result(None))
    while not completion.done():
        try:
            await asyncio.shield(completion)
        except asyncio.CancelledError as error:
            cancellation = cancellation or error
    completion.result()
    try:
        task.result()
    except Exception, asyncio.CancelledError:
        pass
    if cancellation is not None:
        raise cancellation


def _release_admission(user_id: int, owner: asyncio.Task) -> None:
    if state.get_active_task(user_id) is owner:
        state.get_user_state(user_id).is_processing = False
        state.clear_active_task(user_id)


def _private_reading_busy(user_id: int, chat_id: int) -> bool:
    """Never let a different room cancel the owner's running private reading."""
    if chat_id == user_id:
        return False
    interaction = state.get_user_state(user_id).interaction
    return bool(interaction and interaction.kind == "tarot" and interaction.task and not interaction.task.done())


def _reserve_admission(user_id: int, message, chat_id: int) -> asyncio.Task:
    from app.handlers.retry_requests import remember_message_request

    owner = asyncio.current_task()
    assert owner is not None
    state.get_user_state(user_id).is_processing = True
    state.register_active_task(user_id, owner)
    remember_message_request(user_id, getattr(message, "message_id", None), chat_id, owner)
    return owner


async def _retire_admitted_interaction(user_id: int, owner: asyncio.Task, *, replace_preview: bool = False) -> None:
    interaction = state.get_user_state(user_id).interaction
    if interaction is None or (interaction.task is None and not replace_preview):
        return
    try:
        await state.cancel_interaction(user_id)
    except BaseException:
        _release_admission(user_id, owner)
        raise


def _bind_request_response(user_id: int, message_id: int, chat_id: int, *, photo_choice: Message | None = None) -> None:
    from app.handlers.retry_requests import message_request

    state.set_last_bot_message(user_id, message_id, chat_id)
    source = message_request(user_id)
    if source is not None and source.owner is asyncio.current_task():
        source.response_ref = (message_id, chat_id)
        source.photo_choice = photo_choice


def _request_cleanup(user_id: int, placeholder_message, done_event: asyncio.Event) -> Callable[[asyncio.Task], None]:
    """Release worker resources even when cancellation precedes its first step."""
    finished = False

    def finish(owner: asyncio.Task) -> None:
        nonlocal finished
        if finished:
            return
        finished = True
        _release_admission(user_id, owner)
        stop_heartbeat(placeholder_message.message_id, event=done_event)
        unregister_heartbeat(placeholder_message.message_id, event=done_event)
        done_event.set()

    return finish


async def _submit_request_worker(
    user_id: int,
    coroutine,
    finish_request: Callable[[asyncio.Task], None],
    *,
    placeholder_message,
    done_event: asyncio.Event,
    lang: str = "ru",
    retry_text: bool = False,
) -> bool:
    """Explicitly reject mandatory work instead of accepting a no-op task."""
    from app.observability.ingress import current_update_admitted
    from app.observability.request_metrics import RequestObservation

    observation = RequestObservation(started=current_update_admitted.get())

    async def observed_worker():
        with observation.bind():
            observation.stage("ingress_wait", observation.clock() - observation.started)
            try:
                await coroutine
            except asyncio.CancelledError:
                observation.set_outcome("cancelled")
                raise
            except Exception:
                observation.set_outcome("failed")
                raise
            finally:
                owner = asyncio.current_task()
                if owner is not None and owner.cancelling():
                    observation.set_outcome("cancelled")
                observation.finish()

    task = try_submit_task(observed_worker())
    if task is None:
        coroutine.close()
        observation.set_outcome("rejected")
        observation.finish()
        owner = asyncio.current_task()
        assert owner is not None
        state.register_active_task(user_id, owner)
        try:
            await retire_heartbeat(placeholder_message.message_id, event=done_event)
            from app.errors import build_retry_and_roles_keyboard

            await placeholder_message.edit_text(
                t("role.server_overloaded", lang),
                reply_markup=build_retry_and_roles_keyboard(include_roles=False) if retry_text else None,
            )
        finally:
            finish_request(owner)
        return False
    from app.handlers.retry_requests import transfer_message_request

    transfer_message_request(user_id, asyncio.current_task(), task)
    state.register_active_task(user_id, task)

    def completed(owner: asyncio.Task) -> None:
        coroutine.close()
        if owner.cancelled():
            observation.set_outcome("cancelled")
        observation.finish()
        finish_request(owner)

    task.add_done_callback(completed)
    return True


async def handle_request(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Reserve only source identity before async hydration/auth can reorder parts."""
    from app.middleware.debounce import release_speech_hint, release_speech_reservation, reserve_speech_hint

    user, message = update.effective_user if update else None, update.effective_message if update else None
    owner = asyncio.current_task()
    assert owner is not None
    reservation = SpeechIngressReservation()
    if user is not None and message is not None and message.text:
        reservation = reserve_speech_hint(user.id, message)
    try:
        await _handle_request(update, context, speech_reservation=reservation)
    except Exception, asyncio.CancelledError:
        if reservation.continuation:
            from app.middleware.debounce import reject_speech_reservation

            reject_speech_reservation(reservation)
        raise
    finally:
        release_speech_reservation(reservation)
        if user is not None:
            release_speech_hint(user.id, owner)


async def _handle_request(
    update: Update, context: ContextTypes.DEFAULT_TYPE, *, speech_reservation: SpeechIngressReservation
) -> None:
    """Main message router — handles NEW messages only.

    Registered with ``filters.UpdateType.MESSAGE`` so ``update.message``
    is guaranteed non-None. Uses ``effective_message`` for forward-compatibility.
    """
    if not update or not update.effective_user:
        logging.debug(
            "Skipping update without effective_user (update_id=%s)",
            getattr(update, "update_id", "?"),
        )
        return

    effective_msg = update.effective_message
    chat = update.effective_chat
    if not effective_msg or chat is None:
        return

    user_id = update.effective_user.id
    chat_id = chat.id

    from app.state import ensure_state_loaded

    await ensure_state_loaded(user_id)

    from app.handlers.tarot_chat import owns_tarot_chat
    from app.middleware.debounce import accepts_speech_message, starts_long_speech

    if (
        effective_msg.text
        and state.is_in_tarot_mode(user_id)
        and owns_tarot_chat(chat, user_id)
        and not speech_reservation.continuation
        and not starts_long_speech(effective_msg)
        and not accepts_speech_message(user_id, effective_msg)
    ):
        from app.handlers.tarot_chat import handle_tarot_message

        await handle_tarot_message(update, context)
        return

    request_id = set_request_id(f"tgmsg-{chat_id}-{getattr(update, 'update_id', 'na')}")
    set_user_context(user_id, chat_id)

    try:
        submit_task(send_chat_action(context.bot, chat_id))
    except Exception:
        pass

    with bind_request_span(request_id, span_name="telegram-message"):
        if not isinstance(user_id, int) or user_id <= 0:
            logging.error("Invalid user_id: %s", user_id)
            return

        message_type = (
            "photo"
            if effective_msg.photo
            else "voice"
            if effective_msg.voice
            else "text"
            if effective_msg.text
            else "other"
        )
        start_time = api_logger.log_request(
            "telegram",
            method="handle_message",
            message_type=message_type,
        )

        message_text = effective_msg.text if effective_msg.text else "No text"
        if len(message_text) > settings.TELEGRAM_MESSAGE_LIMIT:
            logging.warning("Message too long from user %s: %d chars", user_id, len(message_text))
            await effective_msg.reply_text(t("error.message_too_long"))
            return

        if speech_reservation.continuation:
            is_rate_ok, is_auth_ok = True, await is_authorized(user_id)
        else:
            is_rate_ok, is_auth_ok = await asyncio.gather(check_user_rate_limit(user_id), is_authorized(user_id))

        logging.info(
            "Received Telegram message",
            extra={
                "_event_name": "telegram.message_received",
                "message_type": message_type,
                **content_fields(
                    "user_message",
                    message_text,
                    sensitive=(
                        not is_auth_ok or message_type != "text" or message_text.startswith(("/addkey", "/keys"))
                    ),
                    subsystem="telegram_message",
                ),
            },
        )

        if not is_rate_ok:
            logging.warning("Rate limit exceeded for user %s", user_id)
            await effective_msg.reply_text(t("error.rate_limit"))
            return

        if effective_msg.text:
            from app.middleware.dedup import is_duplicate_request

            if await is_duplicate_request(
                user_id, effective_msg.text, chat_id=chat_id, message_id=getattr(effective_msg, "message_id", None)
            ):
                logging.info("Dedup: skipping duplicate from user %s", user_id)
                return

        if not is_auth_ok:
            if speech_reservation.continuation:
                from app.middleware.debounce import reject_speech_reservation

                reject_speech_reservation(speech_reservation)
            logging.warning("Unauthorized user %s attempted to use bot", user_id)
            from app.admin_alerts import alert_admin_unauthorized_user

            _user = update.effective_user
            await alert_admin_unauthorized_user(
                app=context.application,
                user_id=user_id,
                username=_user.username if _user else None,
                first_name=_user.first_name if _user else None,
                language_code=_user.language_code if _user else None,
                chat_type=effective_msg.chat.type,
                message_text=message_text,
            )
            return

        if _private_reading_busy(user_id, chat_id):
            await _send_busy_ephemeral(update)
            return

        from app.handlers.cb_voice import commit_voice_edit, prepare_voice_edit

        voice_edit_selection = None
        if effective_msg.text and context.user_data and context.user_data.get("voice_edit_pending"):
            voice_edit_selection = await prepare_voice_edit(context.user_data, user_id, chat_id)

        def finish_voice_edit():
            if commit_voice_edit(context.user_data, voice_edit_selection):
                logging.info("Voice edit: user %s sent corrected text", user_id)

        from app.handlers.msg_speech import try_handle_speech_collection

        if await try_handle_speech_collection(update, context, speech_reservation, on_admitted=finish_voice_edit):
            return

        if await process_media_group_update(update, context, user_id, chat_id):
            return

        if effective_msg.document:
            logging.info(
                "Processing document from user %s: %s",
                user_id,
                effective_msg.document.file_name,
            )
            await handle_document(update, context)
            return

        if effective_msg.voice:
            logging.info("Processing voice message from user %s", user_id)

            from app.middleware.dedup import is_duplicate_voice

            if await is_duplicate_voice(user_id, effective_msg.voice.file_unique_id):
                logging.debug("Voice dedup: skipping duplicate voice for user %s", user_id)
                return

            if int(getattr(effective_msg.voice, "duration", 0)) < 1:
                await effective_msg.reply_text(t("voice.too_short", detect_language(None)))
                return

            if state.is_ordinary_request_busy(user_id) or _private_reading_busy(user_id, chat_id):
                await _send_busy_ephemeral(update)
                return
            admission_owner = _reserve_admission(user_id, effective_msg, chat_id)

            try:
                await _retire_admitted_interaction(user_id, admission_owner)
                placeholder_message = await effective_msg.reply_text(t("voice.processing", "ru"))
            except Exception, asyncio.CancelledError:
                _release_admission(user_id, admission_owner)
                raise

            done_event = asyncio.Event()
            register_heartbeat(placeholder_message.message_id, done_event, update.effective_chat)
            _bind_request_response(user_id, placeholder_message.message_id, chat_id)
            finish_request = _request_cleanup(user_id, placeholder_message, done_event)

            async def voice_task_wrapper() -> None:
                try:
                    async with state.get_user_lock(user_id):
                        logging.info("Starting voice processing for user %s", user_id)

                        await handle_voice_inline(placeholder_message, update, context)

                        stop_heartbeat(placeholder_message.message_id, event=done_event)
                        logging.info("Completed voice processing for user %s", user_id)

                        elapsed = api_logger.log_response(
                            "telegram",
                            start_time,
                            method="handle_message",
                        )
                        await metrics_collector.record_request(
                            "handle_message",
                            elapsed,
                            success=True,
                            user_id=user_id,
                        )

                except Exception as e:
                    logging.error("Error in voice task wrapper for user %s: %s", user_id, e, exc_info=True)
                    try:
                        stop_heartbeat(placeholder_message.message_id, event=done_event)
                        from app.errors import build_retry_and_roles_keyboard

                        await placeholder_message.edit_text(
                            t("error.generic"),
                            reply_markup=build_retry_and_roles_keyboard(),
                        )
                    except (BadRequest, NetworkError) as edit_error:
                        logging.error("Could not edit placeholder message: %s", edit_error)

                    elapsed = api_logger.log_response(
                        "telegram",
                        start_time,
                        method="handle_message",
                        success=False,
                        error_message=str(e),
                    )
                    await metrics_collector.record_request(
                        "handle_message",
                        elapsed,
                        success=False,
                        user_id=user_id,
                    )
                finally:
                    try:
                        await retire_heartbeat(placeholder_message.message_id, event=done_event)
                    finally:
                        owner = asyncio.current_task()
                        assert owner is not None
                        finish_request(owner)

            await _submit_request_worker(
                user_id,
                voice_task_wrapper(),
                finish_request,
                placeholder_message=placeholder_message,
                done_event=done_event,
            )
            return

        from app.handlers.cmd_image import handle_draw_prompt_input

        if await handle_draw_prompt_input(update, context):
            finish_voice_edit()
            return

        if await handle_role_rename(update, context, user_id):
            finish_voice_edit()
            return
        if await handle_edit_prompt(update, context, user_id):
            finish_voice_edit()
            return
        if await handle_conversation_rename(update, context, user_id):
            finish_voice_edit()
            return
        if await handle_manual_role_input(update, context, user_id):
            finish_voice_edit()
            return
        if await handle_custom_role_generation(update, context, user_id, chat_id, message_text):
            finish_voice_edit()
            return

        if await handle_document_mode_interaction(update, context, user_id):
            finish_voice_edit()
            return

        try:
            from app.state import set_last_sent_message

            if effective_msg.text and shared_audience(effective_msg, user_id) is None:
                set_last_sent_message(user_id, effective_msg.text)
        except Exception:
            logging.exception("Error saving last sent message text")

        is_photo = bool(effective_msg.photo)
        debounce_result = None
        forwarded_photos = None
        if not is_photo and not effective_msg.voice and not effective_msg.document:
            from app.middleware.debounce import debounce_message

            debounce_result = await debounce_message(
                user_id,
                effective_msg,
                bot=context.bot,
            )
            if debounce_result is None:
                return
            message_text = debounce_result.build_llm_context()
            if debounce_result.has_forwarded_content:
                forwarded_photos = tuple(debounce_result.forwarded_photo_messages)

        from app.handlers.msg_speech import handle_speech_request, speech_request_for_message

        if effective_msg.text and message_text and shared_audience(effective_msg, user_id) is None:
            state.set_last_sent_message(user_id, message_text)

        if effective_msg.text and not is_photo:
            speech_request = speech_request_for_message(effective_msg, debounce_result)
            if speech_request.action != "none":
                if state.is_ordinary_request_busy(user_id) or _private_reading_busy(user_id, chat_id):
                    await _send_busy_ephemeral(update)
                    return
                speech_owner = _reserve_admission(user_id, effective_msg, chat_id)
                try:
                    await _retire_admitted_interaction(user_id, speech_owner, replace_preview=True)
                    await handle_speech_request(update, context, speech_request, on_admitted=finish_voice_edit)
                finally:
                    _release_admission(user_id, speech_owner)
                return

        if (
            effective_msg.text
            and chat.type == "private"
            and not (debounce_result and debounce_result.has_forwarded_content)
        ):
            from app.handlers.natal_chart import natal_command
            from app.natal.intent import is_natal_chart_request

            if is_natal_chart_request(message_text, bot_username=context.bot.username):
                await natal_command(update, context)
                finish_voice_edit()
                return

        from app.voice_intent import detect_tts_intent

        voice_intent = await detect_tts_intent(
            user_text=effective_msg.text,
            caption=effective_msg.caption,
            llm_context=message_text,
            user_entries=debounce_result.user_entries if debounce_result else None,
            forwarded_entries=debounce_result.forwarded_entries if debounce_result else None,
        )
        reply_with_voice = voice_intent.explicit_tts

        from app.handlers.cmd_image import check_draw_intent_async

        _draw_prompt = await check_draw_intent_async(message_text)
        if _draw_prompt:
            logging.info("Draw intent detected for user %s: %r", user_id, _draw_prompt[:60])
            if state.is_ordinary_request_busy(user_id) or _private_reading_busy(user_id, chat_id):
                await _send_busy_ephemeral(update)
                return
            admission_owner = _reserve_admission(user_id, effective_msg, chat_id)

            try:
                await _retire_admitted_interaction(user_id, admission_owner, replace_preview=True)
                draw_placeholder = await effective_msg.reply_text("🎨 Рисую... это займёт несколько секунд.")
            except Exception, asyncio.CancelledError:
                _release_admission(user_id, admission_owner)
                raise

            done_event = asyncio.Event()
            _bind_request_response(user_id, draw_placeholder.message_id, chat_id)
            finish_request = _request_cleanup(user_id, draw_placeholder, done_event)

            async def _draw_task_wrapper(
                _prompt=_draw_prompt,
                _ph=draw_placeholder,
                _uid=user_id,
                _st=start_time,
            ) -> None:
                try:
                    async with state.get_user_lock(_uid):
                        from app.handlers.cmd_image import _get_draw_state, _run_generation

                        _ds = _get_draw_state(context)
                        try:
                            await _ph.delete()
                        except Exception:
                            pass
                        await _run_generation(
                            update,
                            context,
                            prompt=_prompt,
                            model=_ds.get("model"),
                            aspect_ratio=_ds.get("aspect_ratio", "1:1"),
                        )
                        elapsed = api_logger.log_response("telegram", _st, method="handle_message")
                        await metrics_collector.record_request("handle_message", elapsed, success=True, user_id=_uid)
                except Exception as _e:
                    logging.error("Error in draw task wrapper for user %s: %s", _uid, _e, exc_info=True)
                    elapsed = api_logger.log_response(
                        "telegram", _st, method="handle_message", success=False, error_message=str(_e)
                    )
                    await metrics_collector.record_request("handle_message", elapsed, success=False, user_id=_uid)
                finally:
                    owner = asyncio.current_task()
                    assert owner is not None
                    finish_request(owner)

            accepted = await _submit_request_worker(
                user_id,
                _draw_task_wrapper(),
                finish_request,
                placeholder_message=draw_placeholder,
                done_event=done_event,
                lang=detect_language(message_text),
            )
            if accepted:
                finish_voice_edit()
            return

        user_state = state.get_user_state(user_id)
        if _private_reading_busy(user_id, chat_id):
            await _send_busy_ephemeral(update)
            return

        if user_state.is_processing or state.get_user_lock(user_id).locked():
            if state.is_task_stalled(user_id):
                was_cancelled = state.cancel_active_task(user_id)
                if was_cancelled:
                    logging.info(
                        "Network-stall cancellation: cancelled stalled task for user %s (new message arrived)",
                        user_id,
                    )
                    await asyncio.sleep(0.15)
                    if user_state.is_processing or state.get_user_lock(user_id).locked():
                        await _send_busy_ephemeral(update)
                        return
                else:
                    await _send_busy_ephemeral(update)
                    return
            else:
                await _send_busy_ephemeral(update)
                return

        admission_owner = _reserve_admission(user_id, effective_msg, chat_id)
        await _retire_admitted_interaction(user_id, admission_owner)

        if (
            is_photo
            and (effective_msg.caption or "").startswith("?")
            and getattr(effective_msg, "forward_origin", ...) is None
            and getattr(effective_msg, "media_group_id", ...) is None
            and shared_audience(effective_msg, user_id) is None
        ):
            try:
                menu = await effective_msg.reply_text(PHOTO_CHOICE_TEXT, reply_markup=DIRECT_PHOTO_CHOICE_MARKUP)
                _bind_request_response(user_id, menu.message_id, chat_id, photo_choice=effective_msg)
                elapsed = api_logger.log_response("telegram", start_time, method="handle_message")
                await metrics_collector.record_request("handle_message", elapsed, success=True, user_id=user_id)
            finally:
                _release_admission(user_id, admission_owner)
            return

        if not is_photo and message_text:
            intent_result = None
            try:
                from app.intent_router import try_direct_intent

                intent_task = asyncio.create_task(try_direct_intent(message_text))
                intent_result = await asyncio.shield(intent_task)
            except asyncio.CancelledError as cancellation:
                try:
                    await _cancel_and_drain(intent_task, cancellation=cancellation)
                finally:
                    _release_admission(user_id, admission_owner)
            except Exception as e:
                logging.debug("Intent routing failed (falling back to LLM): %s", e)
            try:
                if intent_result and intent_result.handled:
                    finish_voice_edit()
                    direct_reply = await effective_msg.reply_text(
                        intent_result.text,
                        parse_mode="Markdown",
                    )
                    _bind_request_response(user_id, direct_reply.message_id, chat_id)
                    if reply_with_voice:
                        try:
                            from app.repos.chats import get_voice_reply_settings
                            from app.voice_engine import fire_voice_reply
                            from app.voice_intent import build_voice_source_key

                            chat_state = await get_voice_reply_settings(user_id)
                            await fire_voice_reply(
                                bot=context.bot,
                                user_id=user_id,
                                chat_id=chat_id,
                                reply_to_message_id=direct_reply.message_id,
                                response_text=intent_result.text,
                                voice=chat_state.voice_id or "",
                                tts_temperature=chat_state.tts_temperature,
                                source_key=build_voice_source_key(
                                    "direct_intent_tts", chat_id, direct_reply.message_id
                                ),
                            )
                        except Exception as tts_err:
                            logging.debug("Direct intent TTS skipped: %s", tts_err)
                    if shared_audience(effective_msg, user_id) is None:
                        state.set_last_sent_message(user_id, message_text)
                    logging.info("Intent direct routing handled for user %s", user_id)
                    elapsed = api_logger.log_response("telegram", start_time, method="handle_message")
                    await metrics_collector.record_request("handle_message", elapsed, success=True, user_id=user_id)
                    return
                elif intent_result and not intent_result.handled and intent_result.context_data:
                    message_text = (
                        f"{message_text}\n\n"
                        f"<live_data>\n{intent_result.context_data}\n</live_data>\n"
                        f"Используй эти актуальные данные для формирования полноценного ответа."
                    )
                    logging.info("Context enriched with live data for user %s", user_id)
            finally:
                if intent_result and intent_result.handled:
                    _release_admission(user_id, admission_owner)

        try:
            if is_photo:
                logging.info("Processing single photo from user %s", user_id)
                placeholder_message = await effective_msg.reply_text(t("msg.processing_image"))
            else:
                logging.info("Processing text message from user %s", user_id)
                placeholder_message = await effective_msg.reply_text(t("msg.thinking"))
        except Exception, asyncio.CancelledError:
            _release_admission(user_id, admission_owner)
            raise

        _bind_request_response(user_id, placeholder_message.message_id, chat_id)

        done_event = (
            InitialChatStage(placeholder_message)
            if getattr(chat, "type", None) == "private"
            and not is_photo
            and effective_msg.text == message_text
            and not message_text.startswith("?")
            and getattr(effective_msg, "forward_origin", ...) is None
            and forwarded_photos is None
            else asyncio.Event()
        )
        register_heartbeat(placeholder_message.message_id, done_event, update.effective_chat)
        finish_request = _request_cleanup(user_id, placeholder_message, done_event)

        async def task_wrapper() -> None:
            try:
                async with state.get_user_lock(user_id):
                    logging.info("Starting task processing for user %s", user_id)
                    if not is_photo:
                        notice = show_long_wait_retry(
                            placeholder_message, done_event, lang=detect_language(message_text)
                        )
                        register_wait_notice(done_event, submit_task(notice), notice)

                    try:
                        from app.handlers.agent import process_long_request

                        await process_long_request(
                            placeholder_message,
                            update,
                            context,
                            text_override=message_text,
                            reply_with_voice=reply_with_voice,
                            forwarded_photos=forwarded_photos,
                        )
                    except ImportError:
                        await retire_heartbeat(placeholder_message.message_id, event=done_event)
                        await placeholder_message.edit_text(t("processing.simplified"))

                    stop_heartbeat(placeholder_message.message_id, event=done_event)

                    _bind_request_response(user_id, placeholder_message.message_id, chat_id)

                    logging.info("Completed task processing for user %s", user_id)

                    elapsed = api_logger.log_response(
                        "telegram",
                        start_time,
                        method="handle_message",
                    )
                    await metrics_collector.record_request("handle_message", elapsed, success=True, user_id=user_id)

            except asyncio.CancelledError:
                logging.info("task_wrapper: cancelled for user %s (edit supersede)", user_id)
                stop_heartbeat(placeholder_message.message_id, event=done_event)
            except Exception as e:
                logging.error("Error in task wrapper for user %s: %s", user_id, e, exc_info=True)
                try:
                    await retire_heartbeat(placeholder_message.message_id, event=done_event)
                    from app.errors import build_retry_and_roles_keyboard

                    await placeholder_message.edit_text(
                        t("error.generic"),
                        reply_markup=build_retry_and_roles_keyboard(),
                    )
                except (BadRequest, NetworkError) as edit_error:
                    logging.error("Could not edit placeholder message: %s", edit_error)

                elapsed = api_logger.log_response(
                    "telegram",
                    start_time,
                    method="handle_message",
                    success=False,
                    error_message=str(e),
                )
                await metrics_collector.record_request("handle_message", elapsed, success=False, user_id=user_id)
            finally:
                try:
                    await retire_heartbeat(placeholder_message.message_id, event=done_event)
                finally:
                    owner = asyncio.current_task()
                    assert owner is not None
                    finish_request(owner)

        accepted = await _submit_request_worker(
            user_id,
            task_wrapper(),
            finish_request,
            placeholder_message=placeholder_message,
            done_event=done_event,
            lang=detect_language(message_text),
            retry_text=not is_photo,
        )
        if accepted:
            finish_voice_edit()


async def handle_edited_request(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle edited messages (UpdateType.EDITED_MESSAGE).

    UX-first in-place edit flow:
    1. Check that the edit belongs to the latest admitted source message.
    2. Cancel its inflight AI task if one is running.
    3. Reuse that request's placeholder / response when available.
    4. Kick off a fresh AI request with the corrected text.

    Falls back to a fresh reply if the previous bot message is unavailable.
    """
    chat = update.effective_chat
    if not update.effective_user or not update.edited_message or chat is None:
        return

    user_id = update.effective_user.id
    edited_msg = update.edited_message
    chat_id = chat.id

    if not edited_msg.text:
        return

    from app.state import ensure_state_loaded

    is_rate_ok, is_auth_ok, _ = await asyncio.gather(
        check_user_rate_limit(user_id), is_authorized(user_id), ensure_state_loaded(user_id)
    )

    if not is_rate_ok:
        return
    if not is_auth_ok:
        return

    new_text = edited_msg.text.strip()
    logging.info(
        "Edited Telegram message received",
        extra={
            "_event_name": "telegram.message_edited",
            "message_type": "text",
            **content_fields("user_message", new_text, subsystem="telegram_message"),
        },
    )

    from app.handlers.retry_requests import message_request, remember_message_request

    source = message_request(user_id)
    edited_message_id = getattr(edited_msg, "message_id", None)
    previous_owner = state.get_active_task(user_id)
    if isinstance(edited_message_id, int):
        if source is not None:
            if source.source_ref != (edited_message_id, chat_id):
                return
            if previous_owner is not None and previous_owner is not source.owner:
                return
        elif previous_owner is not None or state.get_user_lock(user_id).locked():
            return
    if _private_reading_busy(user_id, chat_id):
        await _send_busy_ephemeral(update)
        return
    admission_owner = asyncio.current_task()
    assert admission_owner is not None
    if source is not None:
        source.owner = admission_owner
    else:
        remember_message_request(user_id, edited_message_id, chat_id, admission_owner)
    state.register_active_task(user_id, admission_owner)
    state.get_user_state(user_id).is_processing = True
    try:
        if previous_owner is not None and previous_owner is not admission_owner:
            await _cancel_and_drain(previous_owner)
        await _retire_admitted_interaction(user_id, admission_owner)

        from app.handlers.msg_speech import handle_speech_request, speech_request_for_message

        speech_request = speech_request_for_message(edited_msg)
        if speech_request.action != "none":
            await handle_speech_request(update, context, speech_request)
            return

        last = state.get_last_bot_message(user_id)
        if isinstance(edited_message_id, int):
            source = message_request(user_id)
            if source is None or source.response_ref != last:
                last = None
        placeholder_message = None

        if last:
            last_msg_id, last_chat_id = last
            if last_chat_id == chat_id:
                try:
                    _edited = await context.bot.edit_message_text(
                        chat_id=chat_id,
                        message_id=last_msg_id,
                        text=t("msg.rethinking"),
                    )
                    placeholder_message = None if isinstance(_edited, bool) else _edited
                except (BadRequest, NetworkError) as e:
                    logging.warning("edit: could not reuse message %s: %s", last_msg_id, e)

        if placeholder_message is None:
            placeholder_message = await edited_msg.reply_text(t("msg.rethinking"))

        _bind_request_response(user_id, placeholder_message.message_id, chat_id)
        if shared_audience(edited_msg, user_id) is None:
            state.set_last_sent_message(user_id, new_text)

        done_event = asyncio.Event()
        register_heartbeat(placeholder_message.message_id, done_event, update.effective_chat)
        finish_request = _request_cleanup(user_id, placeholder_message, done_event)

        start_time = api_logger.log_request("telegram", method="handle_edited_message", message_type="text")

        async def edit_task_wrapper() -> None:
            try:
                async with state.get_user_lock(user_id):
                    from app.handlers.agent import process_long_request

                    await process_long_request(placeholder_message, update, context, text_override=new_text)

                    stop_heartbeat(placeholder_message.message_id, event=done_event)
                    _bind_request_response(user_id, placeholder_message.message_id, chat_id)
                    logging.info("edit: completed for user %s", user_id)

                    elapsed = api_logger.log_response("telegram", start_time, method="handle_edited_message")
                    await metrics_collector.record_request(
                        "handle_edited_message", elapsed, success=True, user_id=user_id
                    )

            except asyncio.CancelledError:
                logging.info("edit: task cancelled for user %s (superseded by newer edit)", user_id)
                stop_heartbeat(placeholder_message.message_id, event=done_event)
            except Exception as e:
                logging.error("edit: error for user %s: %s", user_id, e, exc_info=True)
                try:
                    await retire_heartbeat(placeholder_message.message_id, event=done_event)
                    from app.errors import build_retry_and_roles_keyboard

                    await placeholder_message.edit_text(
                        t("error.generic"), reply_markup=build_retry_and_roles_keyboard()
                    )
                except Exception:
                    pass

                elapsed = api_logger.log_response(
                    "telegram",
                    start_time,
                    method="handle_edited_message",
                    success=False,
                    error_message=str(e),
                )
                await metrics_collector.record_request("handle_edited_message", elapsed, success=False, user_id=user_id)
            finally:
                try:
                    await retire_heartbeat(placeholder_message.message_id, event=done_event)
                finally:
                    owner = asyncio.current_task()
                    assert owner is not None
                    finish_request(owner)

        await _submit_request_worker(
            user_id,
            edit_task_wrapper(),
            finish_request,
            placeholder_message=placeholder_message,
            done_event=done_event,
            lang=detect_language(new_text),
            retry_text=True,
        )
    finally:
        _release_admission(user_id, admission_owner)


class _SpeechContinuationFilter(filters.MessageFilter):
    def filter(self, message) -> bool:
        from app.middleware.debounce import accepts_speech_message

        return bool(message.from_user and accepts_speech_message(message.from_user.id, message))


class _SpeechSourceFilter(filters.MessageFilter):
    def filter(self, message) -> bool:
        from app.middleware.debounce import accepts_speech_message, starts_long_speech

        return bool(
            message.from_user and (starts_long_speech(message) or accepts_speech_message(message.from_user.id, message))
        )


async def _handle_speech_command_data(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await handle_request(update, context)
    raise ApplicationHandlerStop


async def _handle_board_reply(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    from app.handlers.board_handler import try_handle_board_reply

    if await try_handle_board_reply(update, context):
        raise ApplicationHandlerStop


def register(application: Application) -> None:
    _msg = filters.UpdateType.MESSAGE
    application.add_handler(
        MessageHandler(
            (_msg | filters.UpdateType.EDITED_MESSAGE) & filters.REPLY & ~filters.COMMAND,
            _handle_board_reply,
            block=True,
        ),
        group=-101,
    )
    speech_source_filter = _SpeechSourceFilter()
    application.add_handler(
        MessageHandler(
            _msg & filters.TEXT & filters.COMMAND & _SpeechContinuationFilter(), _handle_speech_command_data
        ),
        group=-99,
    )

    from app.handlers.cmd_tarot import tarot_command
    from app.handlers.menu_intents import TAROT_MENU_RE

    tarot_intent_filter = filters.ChatType.PRIVATE & filters.TEXT & filters.Regex(TAROT_MENU_RE)

    from app.handlers.tarot_chat import (
        handle_tarot_end_session_message,
        handle_tarot_idle_choice_callback,
        handle_tarot_message,
        is_tarot_end_session_filter,
        is_tarot_mode_filter,
    )

    application.add_handler(
        MessageHandler(
            _msg & filters.TEXT & is_tarot_end_session_filter & ~speech_source_filter,
            handle_tarot_end_session_message,
            block=False,
        )
    )
    application.add_handler(
        MessageHandler(
            _msg & filters.TEXT & is_tarot_mode_filter & ~tarot_intent_filter & ~speech_source_filter,
            handle_tarot_message,
            block=False,
        )
    )
    application.add_handler(
        CallbackQueryHandler(handle_tarot_idle_choice_callback, pattern=r"^tarot_idle:", block=False)
    )

    application.add_handler(
        MessageHandler(_msg & tarot_intent_filter & ~speech_source_filter, tarot_command, block=False)
    )

    application.add_handler(MessageHandler(_msg & filters.TEXT & ~filters.COMMAND, handle_request, block=False))
    application.add_handler(MessageHandler(_msg & filters.PHOTO, handle_request, block=False))
    application.add_handler(MessageHandler(_msg & filters.Document.ALL, handle_request, block=False))
    application.add_handler(MessageHandler(_msg & filters.VOICE, handle_request, block=False))

    application.add_handler(
        MessageHandler(
            filters.UpdateType.EDITED_MESSAGE & filters.TEXT & ~filters.COMMAND,
            handle_edited_request,
            block=False,
        )
    )
