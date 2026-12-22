"""Adaptive Thinking Budget classifier.

Automatically selects the appropriate ``thinking_level`` for a user message
when the user's setting is ``None`` (auto) or explicitly ``"auto"``.

Classification is deterministic and makes no model or network calls:
  1. Ordered regex and length heuristics select HIGH or LOW.
  2. Remaining messages default to MEDIUM.
  3. Three long recent model responses can escalate MEDIUM to HIGH.

User's explicit ``thinking_level`` always overrides.

Model-aware defaults:
  - ``gemini-3.1-flash-lite`` → defaults to ``"high"`` in auto mode
    (stable version benefits from extended thinking; per Google docs).
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from typing import Any

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class ChatComplexity:
    """Conservative model-route decision, independent of user reasoning preference."""

    is_complex: bool
    reason_code: str


_CHAT_TRANSFORM = re.compile(
    r"^\s*(?:пожалуйста[, ]+)?(?:переведи|перепиши|исправь\s+(?:ошибки|опечатки)|сократи|перескажи|"
    r"суммируй|скопируй|отформатируй|выдели\s+(?:имена|даты|ключевые)|извлеки|"
    r"translate|rewrite|summari[sz]e|copy|format|extract)\b",
    re.IGNORECASE,
)
_CHAT_QUOTED_DATA = re.compile(
    r"```[\s\S]*?(?:```|$)|(?m:^\s*>[^\n]*$)|«[^»]*»|\"[^\"]*\"|‘[^’]*’|(?<!\w)'[^'\n]+'(?!\w)"
)
_CHAT_TASK = re.compile(
    r"(?:составь(?:\s+\w+){0,3}\s+план|разработай|спроектируй|спланируй|распредели|выбери\s+оптим|"
    r"найди\s+(?:вариант|решение|порядок|минимальн|максимальн|оптимальн)|"
    r"оптимизируй|минимизируй|максимизируй|перечисли\s+(?:все\s+)?допустим|"
    r"сверь\s+(?:журнал|расч[её]т|заказ|сч[её]т)|"
    r"рассчитай|реши|определи|докажи|проверь\s+(?:логику|выполнимость)|"
    r"\b(?:plan|design|optimi[sz]e|minimi[sz]e|maximi[sz]e|enumerate|reconcile|schedule|allocate|solve|determine|prove)\b)",
    re.IGNORECASE,
)
_CHAT_CONSTRAINT = re.compile(
    r"(?:не\s+более|не\s+менее|не\s+позже|не\s+раньше|не\s+превыш|при\s+условии|при\s+этом|"
    r"обязательно|\bбез\b|\bтолько\b|\bнельзя\b|\bзапрещено\b|"
    r"\bдолж(?:ен|на|но|ны)\b|\bтребуется\b|\bнужно\b|\bмаксимум\b|\bминимум\b|"
    r"исключается|не\s+конверт|округл|"
    r"\bat\s+(?:most|least)\b|\bmust\b|\bcannot\b|\bwithout\b|\bonly\b)",
    re.IGNORECASE,
)
_CHAT_DEPENDENCY = re.compile(
    r"(?:после\s+того\s+как|до\s+того\s+как|зависит\s+от|только\s+после|раньше\s+чем|"
    r"нельзя[^.!?\n]{0,60}(?:пока|до\b)|\bdepends\s+on\b|\bonly\s+after\b|\bbefore\b)",
    re.IGNORECASE,
)
_CHAT_CONDITIONAL = re.compile(r"\b(?:если|if)\b", re.IGNORECASE)
_CHAT_ALTERNATIVE = re.compile(r"(?:\bиначе\b|в\s+противном\s+случае|\botherwise\b|\belse\b)", re.IGNORECASE)
_CHAT_OUTPUT = re.compile(
    r"(?:верни|определи|вычисли|рассчитай|для\s+каждого[^.!?\n]{0,35}ответь|\breturn\b)", re.IGNORECASE
)
_CHAT_LOGICAL_RULE = re.compile(
    r"(?:тогда\s+и\s+только\s+тогда|таблиц\w*\s+истинности|if\s+and\s+only\s+if)", re.IGNORECASE
)
_CHAT_LOGICAL_OPERATOR = re.compile(r"\b(?:и|или|не|and|or|not)\b", re.IGNORECASE)
_CHAT_SOURCE = re.compile(r"\[(?:[A-Za-z]+)?\d+\]")
_CHAT_PRECEDENCE = re.compile(
    r"(?:важнее|приоритет|отмен|исключени|сохраняются|переопредел|supersed|overrid|exception)", re.IGNORECASE
)
_IDENTIFY = re.compile(
    r"(?:(?:что (?:это за|такое|за)|кто (?:такой|такая|такие|это)|(?:what|who) is) .+"
    r"|.+? (?:это|eto|что это|кто это|это (?:что|кто)|что такое|кто такой)"
    r"|(?:таблетки|капсулы|препарат|лекарство|режисс[её]р|акт[её]р)(?: .+)?"
    r"|.+ (?:таблетки|капсулы|препарат|лекарство|режисс[её]р|акт[её]р))",
    re.I,
)
_NAME_PAIR = re.compile(r"[А-ЯЁA-Z][а-яёa-z-]{2,} [А-ЯЁA-Z][а-яёa-z-]{2,}")


def is_text_transform(message: str) -> bool:
    return bool(_CHAT_TRANSFORM.search(message))


def is_identification_query(message: str) -> bool:
    """Recognize short requests to identify a name, including category follow-ups."""
    if len(message) > 120 or is_text_transform(message):
        return False
    query = " ".join(message.split()).rstrip(" ?!.…")
    return len(query.split()) <= 8 and bool(_IDENTIFY.fullmatch(query) or _NAME_PAIR.fullmatch(query))


def classify_chat_complexity(message: str, *, is_forward_batch: bool = False) -> ChatComplexity:
    """Escalate name identification and constrained reasoning tasks."""
    if is_forward_batch:
        return ChatComplexity(False, "forwarded_content")
    if is_text_transform(message):
        return ChatComplexity(False, "text_transform")
    if is_identification_query(message):
        return ChatComplexity(True, "identify_entity")
    instructions = _CHAT_QUOTED_DATA.sub(" ", message[:16_000])
    if _CHAT_OUTPUT.search(instructions):
        if _CHAT_LOGICAL_RULE.search(instructions) and len(_CHAT_LOGICAL_OPERATOR.findall(instructions)) >= 4:
            return ChatComplexity(True, "logical_rules")
        if len(set(_CHAT_SOURCE.findall(instructions))) >= 3 and len(_CHAT_PRECEDENCE.findall(instructions)) >= 2:
            return ChatComplexity(True, "source_precedence")
    if not _CHAT_TASK.search(instructions):
        return ChatComplexity(False, "simple_text")
    if len(_CHAT_CONDITIONAL.findall(instructions)) >= 2 and _CHAT_ALTERNATIVE.search(instructions):
        return ChatComplexity(True, "branching_logic")
    if len(_CHAT_DEPENDENCY.findall(instructions)) >= 2:
        return ChatComplexity(True, "dependent_steps")
    if len(_CHAT_CONSTRAINT.findall(instructions)) >= 3:
        return ChatComplexity(True, "constrained_task")
    return ChatComplexity(False, "simple_text")


_HIGH_CODE = re.compile(
    r"```|(?:^|\s)(?:def |function |class |import |from |#include|const |let |var )",
    re.MULTILINE,
)
_HIGH_MATH = re.compile(r"\d+\s*[+\-*/^=≥≤]\s*\d+|[∫∑√∏∂∇]|\$[^$]+\$")
_HIGH_MULTIPART = re.compile(r"(?:^|\n)\s*\d+\.\s", re.MULTILINE)
_HIGH_COMPARISON = re.compile(
    r"(?:сравни|отлич|vs\b|плюсы и минусы|pros and cons|versus|преимущест|недостат)",
    re.IGNORECASE,
)
_HIGH_ARCHITECTURE = re.compile(
    r"(?:архитектур|design.?pattern|refactor|оптимиз|масштабир|scalab"
    r"|алгоритм|сложност"
    r"|безопасност|security|vulnerab|шифрован|encrypt|хакер|exploit"
    r"|best.?practi"
    r"|стратег|roadmap|план.{1,30}проект|план.{1,30}задач)",
    re.IGNORECASE,
)
_HIGH_LEGAL = re.compile(
    r"(?:договор|контракт|юридич|legal\s|legislation|liability|compliance|terms\s+of|права\s+потребител|нарушени)",
    re.IGNORECASE,
)
_HIGH_DEBUG = re.compile(
    r"(?:ошибк|error|traceback|не работает|bug|fix|exception|stack.?trace|debug)",
    re.IGNORECASE,
)
_HIGH_LONG_FORM_WRITING = re.compile(
    r"(?:сочинени|сачыненне|сказк|эссе|доклад|реферат|курсовая|диплом|essay|report|thesis|dissertation|статью|лонгрид)",
    re.IGNORECASE,
)

_LOW_GREETING = re.compile(
    r"^(?:привет|hello|hi|здравствуй|добрый|хай|хей|hey|yo|good morning|good evening)[\s!.?]*$",
    re.IGNORECASE,
)
_LOW_CONFIRMATION = re.compile(
    r"^(?:да|нет|ок|ладно|понял|хорошо|ага|угу|yes|no|ok|okay|sure|got it|thanks?|спасибо|круто|cool)[\s!.?]*$",
    re.IGNORECASE,
)
_LOW_TRANSLATE = re.compile(
    r"(?:переведи|translate|на русский|на английский|на испанский|в перевод)",
    re.IGNORECASE,
)

_MEDIUM_EXPLAIN = re.compile(
    r"(?:объясни|почему|как работает|зачем|explain|why|how does)",
    re.IGNORECASE,
)
_MEDIUM_CREATIVE = re.compile(
    r"(?:напиши|сочини|придумай|сгенерируй|создай|write|compose|generate|draft|история|рассказ|стих)",
    re.IGNORECASE,
)
_MEDIUM_SUMMARIZE = re.compile(
    r"(?:кратко|резюме|summarize|summary|итого|суть|tl;?dr)",
    re.IGNORECASE,
)


def _count_questions(text: str) -> int:
    """Count question marks in text."""
    return text.count("?")


def _count_numbered_steps(text: str) -> int:
    """Count numbered list items (1. 2. 3. ...)."""
    return len(_HIGH_MULTIPART.findall(text))


@dataclass(frozen=True, slots=True)
class ThinkingDecision:
    """Effective thinking policy with a fixed, content-free diagnostic code."""

    level: str | None
    reason_code: str


def classify_thinking_decision(
    message: str,
    *,
    history: list[dict[str, Any]] | None = None,
) -> ThinkingDecision:
    """Classify message complexity into a thinking level.

    Returns a level and its first matching deterministic reason.

    Args:
        message: The user's message text.
        history: Optional recent conversation history for context-aware escalation.
    """
    msg_len = len(message)
    questions = _count_questions(message)

    if _HIGH_CODE.search(message):
        logger.debug("Thinking classifier: HIGH (code detected)")
        return ThinkingDecision("high", "high_code")

    if _HIGH_MATH.search(message):
        logger.debug("Thinking classifier: HIGH (math detected)")
        return ThinkingDecision("high", "high_math")

    if _count_numbered_steps(message) >= 3:
        logger.debug("Thinking classifier: HIGH (multipart instructions)")
        return ThinkingDecision("high", "high_multipart")

    if _HIGH_COMPARISON.search(message):
        logger.debug("Thinking classifier: HIGH (comparison request)")
        return ThinkingDecision("high", "high_comparison")

    if msg_len > 800:
        logger.debug("Thinking classifier: HIGH (long message: %d chars)", msg_len)
        return ThinkingDecision("high", "high_length")

    if questions >= 3:
        logger.debug("Thinking classifier: HIGH (multiple questions: %d)", questions)
        return ThinkingDecision("high", "high_questions")

    if _HIGH_ARCHITECTURE.search(message):
        logger.debug("Thinking classifier: HIGH (architecture/design)")
        return ThinkingDecision("high", "high_architecture")

    if _HIGH_DEBUG.search(message):
        logger.debug("Thinking classifier: HIGH (debugging)")
        return ThinkingDecision("high", "high_debug")

    if _HIGH_LEGAL.search(message):
        logger.debug("Thinking classifier: HIGH (legal/contract)")
        return ThinkingDecision("high", "high_legal")

    if _HIGH_LONG_FORM_WRITING.search(message):
        logger.debug("Thinking classifier: HIGH (long-form writing / essay)")
        return ThinkingDecision("high", "high_long_form")

    is_short = msg_len < 60
    is_single_question = questions <= 1
    is_greeting = bool(_LOW_GREETING.match(message.strip()))
    is_confirmation = bool(_LOW_CONFIRMATION.match(message.strip()))
    is_translate = bool(_LOW_TRANSLATE.search(message))

    if is_greeting or is_confirmation:
        logger.debug("Thinking classifier: LOW (greeting/confirmation)")
        return ThinkingDecision("low", "low_greeting" if is_greeting else "low_confirmation")

    if is_short and is_single_question and is_translate:
        logger.debug("Thinking classifier: LOW (short translation request)")
        return ThinkingDecision("low", "low_translation")

    if msg_len < 20 and " " not in message.strip():
        logger.debug("Thinking classifier: LOW (single word)")
        return ThinkingDecision("low", "low_single_word")

    if (
        is_short
        and is_single_question
        and not any(
            [
                _MEDIUM_EXPLAIN.search(message),
                _MEDIUM_CREATIVE.search(message),
                _MEDIUM_SUMMARIZE.search(message),
            ]
        )
    ):
        logger.debug("Thinking classifier: LOW (short simple message)")
        return ThinkingDecision("low", "low_short_simple")

    level = "medium"
    reason_code = "medium_default"

    if history:
        recent_model_msgs = [h for h in history[-5:] if h.get("role") == "model"]
        long_responses = sum(
            1
            for h in recent_model_msgs
            if any(len(str(p.get("text", "") if isinstance(p, dict) else str(p))) > 2000 for p in h.get("parts", []))
        )
        if long_responses >= 3:
            logger.debug("Thinking classifier: escalated MEDIUM->HIGH (conversation complexity)")
            level = "high"
            reason_code = "history_complexity"

    if level == "medium":
        if _MEDIUM_EXPLAIN.search(message):
            logger.debug("Thinking classifier: MEDIUM (explanation request)")
            reason_code = "medium_explanation"
        elif _MEDIUM_CREATIVE.search(message):
            logger.debug("Thinking classifier: MEDIUM (creative request)")
            reason_code = "medium_creative"
        elif _MEDIUM_SUMMARIZE.search(message):
            logger.debug("Thinking classifier: MEDIUM (summarization)")
            reason_code = "medium_summary"
        else:
            logger.debug("Thinking classifier: MEDIUM (grey zone, len=%d)", msg_len)

    return ThinkingDecision(level, reason_code)


def classify_thinking_level(message: str, *, history: list[dict[str, Any]] | None = None) -> str:
    """Return the deterministic auto-mode level, preserving the public API."""
    decision = classify_thinking_decision(message, history=history)
    assert decision.level is not None
    return decision.level


_MODEL_DEFAULT_THINKING: dict[str, str] = {
    "3.1-flash-lite": "high",
}


def resolve_thinking_decision(
    user_level: str | None,
    message: str,
    history: list[dict[str, Any]] | None = None,
    *,
    model: str | None = None,
) -> ThinkingDecision:
    """Resolve the effective thinking level.

    If the user has explicitly set a level (low/medium/high/off), respect it.
    If the user's level is None or "auto", check model-specific defaults first,
    then fall back to the adaptive classifier.

    Args:
        user_level: User's explicitly chosen level or None (auto).
        message: The user's message text.
        history: Optional recent conversation history for context-aware escalation.
        model: Model name being used (e.g. "gemini-3.1-flash-lite").

    Returns:
        Effective thinking level and a fixed reason code; explicit off reaches the adapter.
    """
    if user_level and user_level in ("low", "medium", "high"):
        return ThinkingDecision(user_level, "explicit_level")
    if user_level == "off":
        return ThinkingDecision("off", "explicit_off")

    if model:
        for pattern, default_level in _MODEL_DEFAULT_THINKING.items():
            if pattern in model:
                logger.debug(
                    "Thinking resolver: using model default '%s' for %s",
                    default_level,
                    model,
                )
                return ThinkingDecision(default_level, "model_default")

    return classify_thinking_decision(message, history=history)


def resolve_thinking_level(
    user_level: str | None,
    message: str,
    history: list[dict[str, Any]] | None = None,
    *,
    model: str | None = None,
) -> str | None:
    """Return the effective policy; explicit settings precede all auto rules."""
    return resolve_thinking_decision(user_level, message, history, model=model).level
