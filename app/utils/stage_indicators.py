"""
Processing stage indicators for user-facing status updates.

Provides animated, contextual status messages during multi-step AI operations.
Each stage replaces the placeholder message text as the bot progresses through
search → analysis → response generation.
"""

from app.response_delivery.cooldown import TelegramWriteCooldown, edit_status
from app.utils.heartbeat import consume_initial_chat_stage

STAGES_CHAT = [
    ("🤔", "Думаю..."),
    ("💭", "Формирую ответ..."),
]

STAGES_SEARCH_QUICK = [
    ("🔎", "Ищу быстрый ответ..."),
    ("📊", "Анализирую результаты..."),
    ("💡", "Формулирую ответ..."),
]

STAGES_SEARCH_DEEP = [
    ("🔎", "Ищу источники..."),
    ("📚", "Изучаю найденное..."),
    ("🧠", "Синтезирую информацию..."),
    ("📝", "Пишу развёрнутый ответ..."),
]

STAGES_PHOTO = [
    ("🖼️", "Обрабатываю изображение..."),
    ("👁️", "Анализирую содержимое..."),
    ("💬", "Формирую описание..."),
]

STAGES_DOCUMENT = [
    ("📄", "Читаю документ..."),
    ("🔍", "Анализирую содержимое..."),
    ("💬", "Формирую ответ..."),
]

STAGES_AGENTIC_RESEARCH = [
    ("🧠", "Планирую исследование..."),
    ("🔎", "Ищу информацию..."),
    ("📖", "Читаю источник..."),
    ("🔄", "Уточняю запрос..."),
    ("📝", "Формирую ответ..."),
]


async def update_stage(
    message,
    stage_list: list,
    stage_index: int,
    extra_text: str | None = None,
    *,
    cooldown: TelegramWriteCooldown | None = None,
) -> int:
    """
    Update the placeholder message to show the current processing stage.

    Args:
        message: Telegram Message object to edit
        stage_list: List of (emoji, text) stage tuples
        stage_index: Current stage index (0-based)
        extra_text: Optional additional context line

    Returns:
        Next stage index (capped at len(stage_list) - 1)
    """
    if stage_index >= len(stage_list):
        stage_index = len(stage_list) - 1

    emoji, text = stage_list[stage_index]
    full_text = f"{emoji} {text}"
    if extra_text:
        full_text += f"\n{extra_text}"

    if not consume_initial_chat_stage(message, full_text) or stage_list is not STAGES_CHAT or stage_index != 0:
        await edit_status(message, full_text, cooldown=cooldown)

    return min(stage_index + 1, len(stage_list) - 1)
