"""Document upload and Q&A handlers extracted from messages.py.

Manages: document uploads (PDF/DOCX), duplicate detection, document
mode interaction, and document-context Q&A.
"""

import logging
from time import monotonic

import asyncpg
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import ContextTypes

from app.document_processor import document_processor, process_uploaded_document
from app.i18n import t
from app.metrics import metrics_collector
from app.repos.chats import get_ordinary_preferences_row
from app.utils.formatting import TelegramFormatter

_DUPLICATE_UPLOAD_KEY = "document_duplicate_upload"
_DUPLICATE_UPLOAD_TTL = 10 * 60


def clear_pending_document_upload(context) -> None:
    """Discard the short-lived upload confirmation on document navigation."""
    if context.user_data is not None:
        context.user_data.pop(_DUPLICATE_UPLOAD_KEY, None)


def _pending_document_upload(context, user_id):
    pending = context.user_data.get(_DUPLICATE_UPLOAD_KEY) if context.user_data is not None else None
    if (
        not isinstance(pending, dict)
        or pending.get("user_id") != user_id
        or not isinstance(pending.get("created_at"), (int, float))
        or not isinstance(pending.get("confirmed"), bool)
        or not isinstance(pending.get("file_unique_id"), str)
        or not pending["file_unique_id"]
        or not isinstance(pending.get("message_id"), int)
        or not isinstance(pending.get("chat_id"), int)
        or not 0 <= monotonic() - pending["created_at"] <= _DUPLICATE_UPLOAD_TTL
    ):
        clear_pending_document_upload(context)
        return None
    return pending


def confirm_pending_document_upload(query, context, user_id) -> bool:
    """Authorize a single resubmission from its actual duplicate-response button."""
    pending = _pending_document_upload(context, user_id)
    if (
        pending is None
        or pending["confirmed"]
        or query.message is None
        or pending["message_id"] != query.message.message_id
        or pending["chat_id"] != query.message.chat_id
    ):
        clear_pending_document_upload(context)
        return False
    pending["confirmed"] = True
    return True


async def handle_document_mode_interaction(update: Update, context: ContextTypes.DEFAULT_TYPE, user_id: int) -> bool:
    """Handle text input while user is in document mode. Returns True if consumed."""
    from app.state import get_selected_document_id, is_in_document_mode

    if is_in_document_mode(user_id):
        document_id = get_selected_document_id(user_id)
        logging.info("User %s is in document mode, document_id: %s", user_id, document_id)
        if document_id:
            await handle_document_question(update, context, document_id)
        elif message := update.message:
            await message.reply_text(t("doc.mode_hint"))
        return True
    return False


def _open_documents_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[InlineKeyboardButton(t("doc.to_documents"), callback_data="open_documents")]])


async def handle_document_question(update: Update, context: ContextTypes.DEFAULT_TYPE, document_id: int) -> None:
    """Process a user's question about a specific document."""
    user = update.effective_user
    message = update.message
    if user is None or message is None:
        return
    from app.handlers.ai_document import _reply_once
    from app.state import clear_document_state, get_user_state

    user_id = user.id
    selection = get_user_state(user_id)
    user_message = message.text

    try:
        from app.documents.repository import get_document_by_id, has_document_content

        try:
            document = await get_document_by_id(document_id, user_id, raise_on_error=True)
        except (asyncpg.PostgresError, asyncpg.InterfaceError, TimeoutError) as exc:
            logging.warning("Selected document lookup failed: %s", type(exc).__name__)
            await _reply_once(message, t("doc.lookup_unavailable"), reply_markup=_open_documents_keyboard())
            return
        if document is None:
            await _reply_once(message, t("doc.not_found"), reply_markup=_open_documents_keyboard())
            if selection.selected_document_id == document_id:
                clear_document_state(user_id, if_current=selection)
            return
        if not await has_document_content(document_id, user_id):
            await _reply_once(message, t("doc.content_unavailable"), reply_markup=_open_documents_keyboard())
            return

        from app.handlers.agent import _handle_document_question

        prefs = await get_ordinary_preferences_row(user_id)
        if prefs is None:
            return
        await _handle_document_question(
            message,
            user_id,
            user_message or "",
            expected_epoch=prefs.epoch,
            thinking_level=None if prefs.legacy else prefs.thinking_level,
            document_id=document_id,
        )

    except Exception as e:
        logging.error("Error handling document question: %s", e, exc_info=True)
        await _reply_once(message, t("doc.error_question"), reply_markup=_open_documents_keyboard())


async def handle_document(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle uploaded documents (PDF, DOCX)."""
    user, message = update.effective_user, update.message
    if user is None or message is None or not message.document:
        return

    user_id = user.id
    document = message.document
    pending = _pending_document_upload(context, user_id)
    skip_duplicate_check = bool(
        pending and pending["confirmed"] and pending["file_unique_id"] == document.file_unique_id
    )
    clear_pending_document_upload(context)

    _max_file_size = document_processor.max_file_size
    if document.file_size and document.file_size > _max_file_size:
        await message.reply_text(t("doc.file_too_large", max_mb=str(_max_file_size // (1024 * 1024))))
        return

    supported_formats = [".pdf", ".docx", ".doc"]
    file_ext = document.file_name.lower().split(".")[-1] if document.file_name and "." in document.file_name else ""

    if f".{file_ext}" not in supported_formats:
        await message.reply_text(t("doc.unsupported_format", ext=file_ext))
        return

    from app.repos.memory_consent import resolve_current_epoch

    private = update.effective_chat is not None and update.effective_chat.type == "private"
    _memory_epoch = await resolve_current_epoch(user_id, require_ltm=True) if private else None
    processing_msg = await message.reply_text(t("doc.processing"))

    try:
        import os
        import tempfile

        file = await document.get_file()

        if getattr(context.bot, "local_mode", False) and file.file_path:
            result = await process_uploaded_document(
                file.file_path,
                document.file_name or f"document.{file_ext}",
                user_id,
                is_path=True,
                skip_duplicate_check=skip_duplicate_check,
            )
        else:
            tmp_fd, tmp_path = tempfile.mkstemp(suffix=f".{file_ext}")
            os.close(tmp_fd)

            try:
                await file.download_to_drive(custom_path=tmp_path)
                result = await process_uploaded_document(
                    tmp_path,
                    document.file_name or f"document.{file_ext}",
                    user_id,
                    is_path=True,
                    skip_duplicate_check=skip_duplicate_check,
                )
            finally:
                if os.path.exists(tmp_path):
                    try:
                        os.unlink(tmp_path)
                    except OSError as cleanup_error:
                        logging.warning(
                            "Failed to cleanup temp doc file %s: %s",
                            tmp_path,
                            cleanup_error,
                        )

        if result.get("error"):
            if result.get("error") == "duplicate":
                duplicate_info = result.get("duplicate_info", {})
                created_date = duplicate_info.get("created_at", "Unknown")
                if hasattr(created_date, "strftime"):
                    date_str = created_date.strftime("%Y-%m-%d")
                else:
                    date_str = str(created_date)[:10] if created_date != "Unknown" else "Unknown"

                duplicate_text = t(
                    "doc.duplicate_found",
                    filename=document.file_name or "",
                    dup_name=duplicate_info.get("filename", "Unknown"),
                    date=date_str,
                )

                keyboard = [
                    [
                        InlineKeyboardButton(
                            t("doc.btn_use_existing"),
                            callback_data=f"doc:use_existing:{duplicate_info.get('id')}",
                        )
                    ],
                    [InlineKeyboardButton(t("doc.btn_upload_new"), callback_data="doc:force_upload")],
                    [InlineKeyboardButton(t("btn.cancel"), callback_data="doc:cancel")],
                ]

                formatted_text, parse_mode = TelegramFormatter.format_text(duplicate_text)
                await processing_msg.edit_text(
                    formatted_text,
                    parse_mode=parse_mode,
                    reply_markup=InlineKeyboardMarkup(keyboard),
                )
                if context.user_data is not None:
                    context.user_data[_DUPLICATE_UPLOAD_KEY] = {
                        "user_id": user_id,
                        "file_unique_id": document.file_unique_id,
                        "message_id": processing_msg.message_id,
                        "chat_id": processing_msg.chat_id,
                        "created_at": monotonic(),
                        "confirmed": False,
                    }
                return
            else:
                logging.warning("Document processing error: %s", result["error"])
                await processing_msg.edit_text(t("doc.process_failed"))
                return

        user_stats = await document_processor.get_user_document_stats(user_id)

        success_text = t(
            "doc.success",
            filename=document.file_name or "",
            pages=str(result.get("pages", "N/A")),
            chars=f"{result.get('text_length', 0):,}",
        )

        if result.get("paragraphs"):
            success_text += t("doc.paragraphs", count=str(result["paragraphs"]))
        if result.get("tables"):
            success_text += t("doc.tables", count=str(result["tables"]))
        if result.get("truncated"):
            success_text += t("doc.text_truncated")

        success_text += t("doc.user_stats", count=str(user_stats["document_count"]))
        if user_stats["limit_reached"]:
            success_text += t("doc.limit_reached")

        success_text += t("doc.how_to_ask")

        keyboard = [
            [InlineKeyboardButton(t("doc.btn_upload_another"), callback_data="doc:upload_new")],
            [InlineKeyboardButton(t("doc.btn_select_document"), callback_data="doc:select_document")],
            [InlineKeyboardButton(t("doc.btn_cancel_mode"), callback_data="doc:cancel")],
        ]

        formatted_text, parse_mode = TelegramFormatter.format_text(success_text)
        await processing_msg.edit_text(
            formatted_text,
            parse_mode=parse_mode,
            reply_markup=InlineKeyboardMarkup(keyboard),
        )

        from app.state import set_document_mode

        set_document_mode(user_id, True)

        doc_content = result.get("content", "")
        if doc_content and len(doc_content) > 100 and _memory_epoch is not None:
            from app.repos.memory_autosave import submit_memory_task

            _doc_bytes = doc_content.encode("utf-8", errors="replace")
            _doc_uid = user_id

            def _bg_doc_ltm():
                async def _store():
                    from app.utils.multimodal_processor import process_media_for_memory

                    await process_media_for_memory(
                        _doc_bytes,
                        _doc_uid,
                        media_type="document_text",
                        expected_epoch=_memory_epoch,
                    )

                return _store()

            submit_memory_task(user_id, _bg_doc_ltm, expected_epoch=_memory_epoch, retry=2)

    except Exception as e:
        logging.error("Error processing document for user %s: %s", user_id, e, exc_info=True)
        from app.utils.keyboards import error_with_back_keyboard

        await processing_msg.edit_text(
            t("doc.error_processing"),
            reply_markup=error_with_back_keyboard("open_documents", t("doc.to_documents")),
        )
        await metrics_collector.record_error("document_processing", str(e))
