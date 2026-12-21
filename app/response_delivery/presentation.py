"""Pure preparation of canonical response text and Telegram actions."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Protocol
from urllib.parse import urlsplit

from telegram import InlineKeyboardMarkup

from app.providers.stream_types import GenerationTerminalEvent, StreamCompleted
from app.response_delivery.normalization import strip_hallucinated_tool_trace
from app.utils.response_tags import parse_response_tags


@dataclass(frozen=True, slots=True)
class PresentationFacts:
    raw_content: str
    terminal: GenerationTerminalEvent | None
    voice_requested: bool


@dataclass(frozen=True, slots=True)
class PreparedPresentation:
    content_text: str
    actions: InlineKeyboardMarkup | None
    recovery_actions: InlineKeyboardMarkup | None
    failure_actions: InlineKeyboardMarkup | None
    display_prefix: str
    footer: str
    long_read_title: str


class TelegramPresentation(Protocol):
    def prepare(self, facts: PresentationFacts) -> PreparedPresentation: ...


@dataclass(frozen=True, slots=True)
class FixedPresentation:
    actions: InlineKeyboardMarkup | None = None
    recovery_actions: InlineKeyboardMarkup | None = None
    failure_actions: InlineKeyboardMarkup | None = None
    display_prefix: str = ""
    footer: str = ""
    long_read_title: str = "Ответ ИИ"

    def prepare(self, facts: PresentationFacts) -> PreparedPresentation:
        content = strip_hallucinated_tool_trace(facts.raw_content)
        if content.lstrip().startswith("[VOICE]"):
            leading = len(content) - len(content.lstrip())
            content = content[:leading] + content.lstrip()[len("[VOICE]") :].lstrip()
        content, _, _ = parse_response_tags(content)
        return PreparedPresentation(
            content_text=content.strip(),
            actions=self.actions,
            recovery_actions=self.recovery_actions,
            failure_actions=self.failure_actions,
            display_prefix=self.display_prefix,
            footer=self.footer,
            long_read_title=self.long_read_title,
        )


ActionBuilder = Callable[
    [str, str | None, list[dict[str, str]]],
    InlineKeyboardMarkup | None,
]


def _chat_sources(content: str, terminal: GenerationTerminalEvent | None) -> str:
    if not isinstance(terminal, StreamCompleted):
        return ""
    links: dict[str, str] = {}
    for source in terminal.grounding.sources:
        url = source.url
        if len(url) > 1024 or url in content or any(c.isspace() or c in '\\[]<>"`' for c in url):
            continue
        try:
            parsed = urlsplit(url)
        except ValueError:
            continue
        if parsed.scheme not in {"https", "http"} or not parsed.hostname or parsed.username is not None:
            continue
        target = url.replace("(", "%28").replace(")", "%29")
        links[url] = f"[{parsed.hostname}]({target})"
        if len(links) == 3:
            break
    return "🔎 " + " · ".join(links.values()) if links else ""


@dataclass(frozen=True, slots=True)
class ChatPresentation:
    action_builder: ActionBuilder
    recovery_actions: InlineKeyboardMarkup | None = None
    failure_actions: InlineKeyboardMarkup | None = None
    display_prefix: str = ""
    footer: str = ""
    long_read_title: str = "Ответ ИИ"

    def prepare(self, facts: PresentationFacts) -> PreparedPresentation:
        content = strip_hallucinated_tool_trace(facts.raw_content)
        if content.lstrip().startswith("[VOICE]"):
            leading = len(content) - len(content.lstrip())
            content = content[:leading] + content.lstrip()[len("[VOICE]") :].lstrip()
        content, intent, suggestions = parse_response_tags(content)
        content = content.strip()
        sources = _chat_sources(content, facts.terminal)
        return PreparedPresentation(
            content_text=content,
            actions=self.action_builder(content, intent, suggestions),
            recovery_actions=self.recovery_actions,
            failure_actions=self.failure_actions,
            display_prefix=self.display_prefix,
            footer="\n\n".join(filter(None, (sources, self.footer))),
            long_read_title=self.long_read_title,
        )


__all__ = [
    "ChatPresentation",
    "FixedPresentation",
    "PreparedPresentation",
    "PresentationFacts",
    "TelegramPresentation",
]
