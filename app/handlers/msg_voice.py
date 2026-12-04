"""Voice message handler — conversational voice flow.

Downloads OGG from Telegram, transcribes via Gemini, shows transcript
with inline confirmation buttons (confirm / edit / transcribe-only / cancel).

Smart enhancements:
  - **Auto-Routing**: If thinking_classifier deems the transcript LOW complexity,
    the confirmation UI is bypassed and the request is sent directly to AI chat.
  - **Agentic Search**: When ASR detects INTENT:SEARCH, the primary button
    becomes "🔍 Deep Search" routing to the agentic research pipeline.
  - **Show & Tell**: If the voice is a Reply to a photo message, the image
    bytes are attached to voice_pending for cross-modal LLM context.

Called from ``handle_request`` in messages.py via task_wrapper (inherits all
auth/rate-limit/tracing/lock/heartbeat guards), NOT registered standalone.
"""

import asyncio
import logging
import re
import time

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Message, Update
from telegram.ext import ContextTypes

from app.i18n import detect_language, t
from app.observability.content import content_fields
from app.repos.chats import get_user_chat, update_user_chat
from app.repos.memory_autosave import submit_memory_task
from app.repos.memory_consent import capture_epoch
from app.utils.metrics_middleware import mark_operation_failed
from app.utils.tg_file import get_file_bytes

_VOICE_OVERALL_TIMEOUT_S = 90.0

_VOICE_ACTION_PATTERN = re.compile(
    r"^(?:вот,?\s*)?(сочини|напиши|бот,?|расскажи|сделай|найди|поищи|скажи|подскажи)\s", re.IGNORECASE
)


async def handle_voice_inline(
    placeholder_message: Message,
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    """Handle voice message — processes voice within caller-provided placeholder.

    The caller (messages.py task_wrapper) is responsible for:
      - Creating the placeholder message
      - Acquiring user_lock
      - Registering heartbeat
      - Logging RESPONSE COMPLETED
      - Error recovery UI on exception

    This function raises on failure (caller handles the exception).
    """
    user = update.effective_user
    message = update.message
    if user is None or message is None or not message.voice:
        return
    user_id = user.id
    voice = message.voice

    lang = "ru"

    try:
        await asyncio.wait_for(
            _process_voice_pipeline(placeholder_message, update, context, user_id, voice, lang),
            timeout=_VOICE_OVERALL_TIMEOUT_S,
        )
    except TimeoutError:
        logging.error(
            "Voice processing timed out after %.0fs for user %s",
            _VOICE_OVERALL_TIMEOUT_S,
            user_id,
        )
        await placeholder_message.edit_text(t("voice.error", lang))
        raise


async def _process_voice_pipeline(
    placeholder: Message,
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    user_id: int,
    voice,
    lang: str,
) -> None:
    """Lease the exact account generation before sending raw audio to ASR."""
    chat_state = await get_user_chat(user_id)
    known_epoch = None if getattr(chat_state, "_has_persisted_chat", True) is False else int(chat_state.memory_epoch)
    from app.repos.chats import ensure_chat_generation
    from app.repos.memory_consent import private_data_lease

    expected_epoch = await ensure_chat_generation(user_id, expected_epoch=known_epoch)
    if expected_epoch is None:
        await placeholder.edit_text("Запрос отменён: настройки приватности изменились.")
        return
    chat_state.memory_epoch = expected_epoch
    chat_state._has_persisted_chat = True

    async with private_data_lease(
        user_id,
        expected_epoch,
        purpose="conversation:voice-ingress",
        require_ltm=False,
    ) as lease_current:
        if not lease_current:
            await placeholder.edit_text("Запрос отменён: настройки приватности изменились.")
            return
        await _process_voice_pipeline_leased_impl(
            placeholder,
            update,
            context,
            user_id,
            voice,
            lang,
            memory_epoch=expected_epoch,
        )


async def _process_voice_pipeline_leased_impl(
    placeholder: Message,
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    user_id: int,
    voice,
    lang: str,
    *,
    memory_epoch: int | None = None,
) -> None:
    """Core voice pipeline: download → transcribe → show UI / auto-route."""
    voice_file = await voice.get_file()
    voice_bytes = await get_file_bytes(context.bot, voice_file)

    if not voice_bytes:
        mark_operation_failed()
        await placeholder.edit_text(t("voice.download_failed", lang))
        return

    from app.utils.multimodal_processor import transcribe_voice

    transcript, intent, ai_draw_prompt = await transcribe_voice(voice_bytes, mime_type="audio/ogg")

    if not transcript:
        mark_operation_failed()
        await placeholder.edit_text(t("voice.transcription_failed", lang))
        return

    lang = detect_language(transcript)

    _draw_prompt = None
    if intent == "draw" and ai_draw_prompt:
        _draw_prompt = ai_draw_prompt
    else:
        from app.handlers.cmd_image import check_draw_intent as _check_draw

        _draw_prompt = _check_draw(transcript)

    if _draw_prompt:
        logging.info(
            "Voice draw intent detected",
            extra={
                "_event_name": "voice.draw_intent_detected",
                "actor_user_id": user_id,
                **content_fields(
                    "voice_derived_image_prompt",
                    _draw_prompt,
                    sensitive=True,
                    subsystem="voice",
                ),
            },
        )
        await _auto_route_to_image(
            placeholder,
            transcript,
            _draw_prompt,
            lang,
            user_id,
            voice_bytes,
            voice,
            context,
            update,
        )
        return

    attached_image = await _detect_show_and_tell(update)

    if intent == "transcription":
        await _show_transcript_only(
            placeholder,
            transcript,
            lang,
            user_id,
            voice_bytes,
            voice,
            chat_state=None,
        )
    elif intent == "search":
        from app.intent_router import try_direct_intent

        intent_result = await try_direct_intent(transcript)
        if intent_result and intent_result.handled:
            logging.info("Voice fast intent routing handled for user %s", user_id)
            try:
                await placeholder.edit_text(intent_result.text, parse_mode="Markdown")
            except Exception:
                pass
            return

        should_auto = _should_auto_route(transcript)
        if should_auto and not attached_image:
            logging.info("Voice auto-route triggered for user %s (SEARCH intent)", user_id)
            await _auto_route_to_search(
                placeholder,
                transcript,
                lang,
                user_id,
                voice_bytes,
                voice,
                context,
            )
        else:
            await _show_confirmation_ui(
                placeholder,
                transcript,
                lang,
                user_id,
                voice_bytes,
                voice,
                context,
                intent=intent,
                attached_image=attached_image,
                memory_epoch=memory_epoch,
            )
    else:
        from app.intent_router import try_direct_intent

        intent_result = await try_direct_intent(transcript)
        if intent_result and intent_result.handled:
            logging.info("Voice fast intent routing handled for user %s", user_id)
            try:
                await placeholder.edit_text(intent_result.text, parse_mode="Markdown")
            except Exception:
                pass
            return

        should_auto = _should_auto_route(transcript)

        if should_auto and not attached_image:
            logging.info("Voice auto-route triggered for user %s (LOW complexity)", user_id)
            await _auto_route_to_chat(
                placeholder,
                transcript,
                lang,
                user_id,
                voice_bytes,
                voice,
                context,
            )
        else:
            await _show_confirmation_ui(
                placeholder,
                transcript,
                lang,
                user_id,
                voice_bytes,
                voice,
                context,
                intent=intent,
                attached_image=attached_image,
                memory_epoch=memory_epoch,
            )

    logging.info(
        "Voice message processed for user %s: %d bytes, %ds duration, intent=%s, show_tell=%s",
        user_id,
        len(voice_bytes),
        voice.duration,
        intent,
        bool(attached_image),
    )


def _should_auto_route(transcript: str) -> bool:
    """Determine if the transcript is simple enough to bypass confirmation UI.

    Uses lexical heuristics and the thinking_classifier (0ms, no API calls).
    Returns True for explicit intent commands or LOW complexity messages.
    """
    text_lower = transcript.strip().lower()

    if _VOICE_ACTION_PATTERN.match(text_lower) and len(text_lower) > 8:
        return True

    from app.thinking_classifier import classify_thinking_level

    level = classify_thinking_level(transcript)
    return level == "low"


async def _detect_show_and_tell(update: Update) -> dict | None:
    """Check if the voice message is a Reply to a photo and extract image bytes.

    Returns a dict with 'bytes', 'mime_type', 'file_unique_id' if photo found,
    or None otherwise.
    """
    message = update.message
    reply = message.reply_to_message if message else None
    if not reply or not reply.photo:
        return None

    try:
        photo = reply.photo[-1]
        file_unique_id = photo.file_unique_id

        from app.utils.image_utils import _compressed_cache

        cached = _compressed_cache.get(file_unique_id)
        if cached:
            logging.info("Show & Tell: image %s found in compressed cache", file_unique_id)
            return {
                "bytes": cached,
                "mime_type": "image/jpeg",
                "file_unique_id": file_unique_id,
            }

        photo_file = await photo.get_file()
        photo_bytes = await get_file_bytes(reply.get_bot(), photo_file)
        if photo_bytes:
            logging.info("Show & Tell: downloaded image %s (%d bytes)", file_unique_id, len(photo_bytes))
            return {
                "bytes": photo_bytes,
                "mime_type": "image/jpeg",
                "file_unique_id": file_unique_id,
            }
    except Exception as e:
        logging.warning("Show & Tell: failed to get reply photo: %s", e)

    return None


async def _show_confirmation_ui(
    placeholder: Message,
    transcript: str,
    lang: str,
    user_id: int,
    voice_bytes: bytes,
    voice,
    context: ContextTypes.DEFAULT_TYPE,
    *,
    intent: str = "conversational",
    attached_image: dict | None = None,
    memory_epoch: int | None = None,
    _operation=None,
) -> None:
    from app.handlers.cb_voice import _finish_voice_operation, _register_voice_operation

    operation = _register_voice_operation(user_id, placeholder, lang, operation=_operation)
    if operation is None:
        return
    try:
        await _show_confirmation_ui_owned(
            placeholder,
            transcript,
            lang,
            user_id,
            voice_bytes,
            voice,
            context,
            intent=intent,
            attached_image=attached_image,
            memory_epoch=memory_epoch,
            _operation=operation,
        )
    finally:
        if _operation is None:
            _finish_voice_operation(operation)


async def _show_confirmation_ui_owned(
    placeholder,
    transcript,
    lang,
    user_id,
    voice_bytes,
    voice,
    context,
    *,
    intent,
    attached_image,
    memory_epoch,
    _operation,
) -> None:
    """Show transcript with confirmation buttons. Dynamic layout based on intent."""
    from app.handlers.cb_voice import _discard_voice_edit, _voice_operation_current
    from app.utils.formatting import TelegramFormatter

    show_tell_indicator = f"\n🖼️ _{t('voice.show_tell_detected', lang)}_" if attached_image else ""
    confirm_text = (
        f"{t('voice.transcript_label', lang)}\n\n"
        f"{transcript}\n\n"
        f"_{t('voice.confirm_prompt', lang)}_"
        f"{show_tell_indicator}"
    )
    formatted, parse_mode = TelegramFormatter.format_text(confirm_text)

    if intent == "search":
        keyboard = [
            [InlineKeyboardButton(t("voice.btn_deep_search", lang), callback_data="voice:deep_search")],
            [
                InlineKeyboardButton(t("voice.btn_confirm", lang), callback_data="voice:confirm"),
                InlineKeyboardButton(t("voice.btn_transcribe_only", lang), callback_data="voice:transcribe_only"),
            ],
            [InlineKeyboardButton("⚡ Re-transcribe (Flash)", callback_data="voice:retranscribe_flash")],
            [InlineKeyboardButton(t("voice.btn_cancel", lang), callback_data="voice:cancel")],
        ]
    else:
        keyboard = [
            [InlineKeyboardButton(t("voice.btn_confirm", lang), callback_data="voice:confirm")],
            [
                InlineKeyboardButton(t("voice.btn_transcribe_only", lang), callback_data="voice:transcribe_only"),
                InlineKeyboardButton(t("voice.btn_edit", lang), callback_data="voice:edit"),
            ],
            [InlineKeyboardButton("⚡ Re-transcribe (Flash)", callback_data="voice:retranscribe_flash")],
            [InlineKeyboardButton(t("voice.btn_cancel", lang), callback_data="voice:cancel")],
        ]

    await placeholder.edit_text(
        formatted,
        parse_mode=parse_mode,
        reply_markup=InlineKeyboardMarkup(keyboard),
    )
    if not _voice_operation_current(_operation):
        return

    if context.user_data is not None:
        from app.voice_intent import detect_tts_intent

        voice_decision = await detect_tts_intent(user_text=transcript)
        if not _voice_operation_current(_operation):
            return
        from app.repos.memory_consent import is_private_data_snapshot_current

        if not await is_private_data_snapshot_current(
            user_id, memory_epoch, require_ltm=False
        ) or not _voice_operation_current(_operation):
            context.user_data.pop(f"voice_pending_{placeholder.message_id}", None)
            return
        pending = {
            "transcript": transcript,
            "voice_bytes": voice_bytes,
            "user_id": user_id,
            "chat_id": getattr(getattr(placeholder, "chat", None), "id", None),
            "lang": lang,
            "file_unique_id": voice.file_unique_id,
            "placeholder_id": placeholder.message_id,
            "memory_epoch": memory_epoch,
            "intent": intent,
            "reply_with_voice": voice_decision.explicit_tts,
            "_operation": _operation,
        }
        if attached_image:
            pending["attached_image"] = attached_image

        _operation.pending = pending
        _discard_voice_edit(context.user_data)
        context.user_data[f"voice_pending_{placeholder.message_id}"] = pending


async def _auto_route_to_image(
    placeholder: Message,
    transcript: str,
    draw_prompt: str,
    lang: str,
    user_id: int,
    voice_bytes: bytes,
    voice,
    context: ContextTypes.DEFAULT_TYPE,
    update,
) -> None:
    """Route a voice-detected draw request to the Canvas 2.0 image pipeline.

    Shows the transcript and hands off control to the user via the interactive menu,
    allowing them to modify Model or Aspect Ratio before generating.
    """
    from app.handlers.cmd_image import _build_main_menu, _escape_md, _set_draw_state
    from app.runtime_settings.lifecycle import operation_snapshot
    from app.utils.formatting import TelegramFormatter

    state = _set_draw_state(
        context,
        prompt=draw_prompt,
        awaiting_prompt=False,
    )

    auto_text = (
        f"{t('voice.transcript_label', lang)}\n_{transcript}_\n\n"
        f"🎨 **Подтвердите запрос к ИИ-художнику:**\n`{_escape_md(draw_prompt)}`"
    )
    formatted, parse_mode = TelegramFormatter.format_text(auto_text)

    keyboard = _build_main_menu(state, await operation_snapshot())
    await placeholder.edit_text(formatted, parse_mode=parse_mode, reply_markup=keyboard)

    chat_state = await get_user_chat(user_id)
    memory_epoch = capture_epoch(chat_state)
    if memory_epoch is not None:
        _uid = user_id
        _fid = getattr(voice, "file_unique_id", None)
        _vb = voice_bytes

        def _bg():
            async def _store():
                from app.utils.multimodal_processor import process_media_for_memory

                await process_media_for_memory(
                    _vb,
                    _uid,
                    media_type="voice",
                    telegram_file_id=_fid,
                    expected_epoch=memory_epoch,
                )

            return _store()

        submit_memory_task(user_id, _bg, retry=2)


async def _auto_route_to_chat(
    placeholder: Message,
    transcript: str,
    lang: str,
    user_id: int,
    voice_bytes: bytes,
    voice,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    """Auto-route low-complexity voice to AI chat, skipping confirmation UI.

    Shows a brief indicator that auto-routing happened, then runs the
    regular chat pipeline using a NEW placeholder message so the transcript
    remains visible in chat history.
    """
    from app.utils.formatting import TelegramFormatter

    auto_text = f"{t('voice.transcript_label', lang)}\n\n{transcript}\n\n⚡ _{t('voice.auto_confirm', lang)}_"
    formatted, parse_mode = TelegramFormatter.format_text(auto_text)
    await placeholder.edit_text(formatted, parse_mode=parse_mode, reply_markup=None)

    from app.handlers.ai_chat import _handle_regular_chat
    from app.voice_intent import detect_tts_intent

    new_placeholder, chat_state, voice_decision = await asyncio.gather(
        placeholder.reply_text("⏳ _Анализирую текст..._", parse_mode="Markdown"),
        get_user_chat(user_id),
        detect_tts_intent(user_text=transcript),
    )

    await _handle_regular_chat(
        new_placeholder,
        user_id,
        transcript,
        chat_state,
        reply_with_voice=voice_decision.explicit_tts,
        capture_text_memory=False,
        user_parts=[f"{t('voice.history_marker', lang)}\n{transcript}"],
    )

    memory_epoch = capture_epoch(chat_state)
    if memory_epoch is not None:
        _uid = user_id
        _fid = getattr(voice, "file_unique_id", None)
        _vb = voice_bytes

        def _bg():
            async def _store():
                from app.utils.multimodal_processor import process_media_for_memory

                await process_media_for_memory(
                    _vb,
                    _uid,
                    media_type="voice",
                    telegram_file_id=_fid,
                    expected_epoch=memory_epoch,
                )

            return _store()

        submit_memory_task(user_id, _bg, retry=2)


async def _show_transcript_only(
    placeholder,
    transcript: str,
    lang: str,
    user_id: int,
    voice_bytes: bytes,
    voice,
    *,
    chat_state=None,
) -> None:
    """Show clean transcript (no buttons), store in history + LTM.

    Used for both explicit transcription intent and the "transcribe_only" callback.
    """
    from app.utils.formatting import TelegramFormatter

    display_text = f"{t('voice.transcript_label', lang)}\n\n{transcript}"
    formatted, parse_mode = TelegramFormatter.format_text(display_text)
    await placeholder.edit_text(formatted, parse_mode=parse_mode, reply_markup=None)

    if chat_state is None:
        chat_state = await get_user_chat(user_id)

    chat_state.history.append(
        {
            "role": "user",
            "parts": [f"{t('voice.history_marker', lang)}\n{transcript}"],
        }
    )
    await update_user_chat(user_id, chat_state)

    memory_epoch = capture_epoch(chat_state)
    if memory_epoch is not None:
        _voice_uid = user_id
        _voice_file_id = getattr(voice, "file_unique_id", None)
        _voice_bytes = voice_bytes

        def _bg_voice_ltm():
            async def _store():
                from app.utils.multimodal_processor import process_media_for_memory

                await process_media_for_memory(
                    _voice_bytes,
                    _voice_uid,
                    media_type="voice",
                    telegram_file_id=_voice_file_id,
                    expected_epoch=memory_epoch,
                )

            return _store()

        submit_memory_task(user_id, _bg_voice_ltm, retry=2)


async def _auto_route_to_search(
    placeholder: Message,
    transcript: str,
    lang: str,
    user_id: int,
    voice_bytes: bytes,
    voice,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    """Auto-route search voice requests to QnA search (or deep research if enabled).

    Shows a brief indicator that auto-routing happened, then runs the
    search pipeline using a NEW placeholder message.

    History persistence:
      - Deep research path: handled internally by _handle_research_agent.
      - QnA path: captured here and saved via update_user_chat so QnA
        results are not silently lost between sessions.
    """
    from app.utils.formatting import TelegramFormatter

    auto_text = f"{t('voice.transcript_label', lang)}\n\n{transcript}\n\n🔎 _{t('voice.auto_confirm', lang)}_"
    formatted, parse_mode = TelegramFormatter.format_text(auto_text)
    await placeholder.edit_text(formatted, parse_mode=parse_mode, reply_markup=None)

    new_placeholder, chat_state = await asyncio.gather(
        placeholder.reply_text("⏳ _Ищу информацию в сети..._", parse_mode="Markdown"), get_user_chat(user_id)
    )

    user_message_with_marker = f"{t('voice.history_marker', lang)}\n{transcript}"

    if getattr(chat_state, "is_deep_dive", False) or getattr(chat_state, "search_enabled", False):
        from app.handlers.ai_search import _handle_research_agent

        await _handle_research_agent(
            placeholder_message=new_placeholder,
            user_id=user_id,
            user_message=user_message_with_marker,
            chat_state=chat_state,
            search_query=transcript,
        )
    else:
        from app.handlers.ai_search import _handle_qna_search

        answer = await _handle_qna_search(
            placeholder_message=new_placeholder,
            user_message=user_message_with_marker,
            chat_state=chat_state,
            search_query=transcript,
            user_id=user_id,
        )

        if answer:
            chat_state.history.append({"role": "user", "parts": [user_message_with_marker]})
            chat_state.history.append({"role": "model", "parts": [answer]})
            await update_user_chat(user_id, chat_state)
