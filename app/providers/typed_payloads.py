"""Provider-native payloads built directly from the typed generation boundary."""

from __future__ import annotations

import asyncio
import base64
from typing import Any

from google.genai import types

from app.providers.stream_types import (
    GenerationRequest,
    ImagePart,
    PromptRole,
    TextPart,
)
from app.utils.image_utils import save_image_as_bytes


async def _materialize_image(part: ImagePart) -> tuple[bytes, str] | None:
    if not part.needs_compression:
        return part.data, part.mime_type
    data = await save_image_as_bytes(
        part.data,
        cache_key=part.cache_key,
        task_type=part.task_type or "default",
    )
    return (data, "image/jpeg") if data else None


async def gemini_contents(request: GenerationRequest) -> list[types.Content]:
    contents: list[types.Content] = []
    for turn in request.turns:
        image_parts = [part for part in turn.parts if isinstance(part, ImagePart)]
        materialized = await asyncio.gather(*(_materialize_image(part) for part in image_parts))
        image_index = 0
        native_parts: list[types.Part] = []
        for part in turn.parts:
            if isinstance(part, TextPart):
                native_parts.append(types.Part.from_text(text=part.text))
                continue
            image = materialized[image_index]
            image_index += 1
            if image is not None:
                data, mime_type = image
                native_parts.append(types.Part(inline_data=types.Blob(mime_type=mime_type, data=data)))
        if native_parts:
            contents.append(types.Content(role=turn.role.value, parts=native_parts))
    return contents


async def _base64_image(part: ImagePart) -> tuple[str, str] | None:
    image = await _materialize_image(part)
    if image is None:
        return None
    data, mime_type = image
    encoded = await asyncio.to_thread(base64.b64encode, data)
    return encoded.decode("ascii"), mime_type


async def _wire_messages(request: GenerationRequest, *, anthropic: bool) -> list[dict[str, Any]]:
    messages: list[dict[str, Any]] = []
    if not anthropic and request.system_instruction:
        messages.append({"role": "system", "content": request.system_instruction})
    for turn in request.turns:
        parts = turn.parts
        if len(parts) == 1 and isinstance(parts[0], TextPart):
            text = parts[0].text
            content: str | list[dict[str, Any]] = "".join((text,)) if anthropic and type(text) is not str else text
        else:
            images = [part for part in parts if isinstance(part, ImagePart)]
            prepared = iter(await asyncio.gather(*(_base64_image(part) for part in images)) if images else ())
            blocks: list[dict[str, Any]] = []
            for part in parts:
                if isinstance(part, TextPart):
                    blocks.append({"type": "text", "text": part.text})
                elif (image := next(prepared)) is not None:
                    encoded, mime = image
                    if anthropic:
                        blocks.append(
                            {"type": "image", "source": {"type": "base64", "media_type": mime, "data": encoded}}
                        )
                    else:
                        blocks.append({"type": "image_url", "image_url": {"url": f"data:{mime};base64,{encoded}"}})
            if not blocks:
                continue
            if anthropic and all(block["type"] == "text" for block in blocks):
                content = "\n".join(block["text"] for block in blocks)
            elif len(blocks) == 1 and blocks[0]["type"] == "text":
                content = blocks[0]["text"]
            else:
                content = blocks
        messages.append({"role": "assistant" if turn.role is PromptRole.MODEL else "user", "content": content})
    return messages


async def openai_messages(request: GenerationRequest) -> list[dict[str, Any]]:
    return await _wire_messages(request, anthropic=False)


async def anthropic_messages_payload(
    request: GenerationRequest,
    *,
    api_model: str,
    max_tokens: int,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "model": api_model,
        "messages": await _wire_messages(request, anthropic=True),
        "max_tokens": max_tokens,
    }
    if request.system_instruction:
        payload["system"] = request.system_instruction
    return payload


__all__ = [
    "anthropic_messages_payload",
    "gemini_contents",
    "openai_messages",
]
