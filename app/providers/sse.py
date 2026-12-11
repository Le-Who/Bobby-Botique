"""JSON event frames consumed by the two HTTP streaming transports."""

from collections.abc import AsyncIterable, AsyncIterator
from typing import Any

from app.utils.json_compat import json


async def _wire_lines(chunks: AsyncIterable[bytes]) -> AsyncIterator[list[bytes]]:
    """Split only CR/LF, not the Unicode paragraph separators allowed inside JSON strings."""
    partial = bytearray()
    skip_lf = False
    async for chunk in chunks:
        if not chunk:
            continue
        if skip_lf:
            chunk = chunk.removeprefix(b"\n")
        skip_lf = chunk.endswith(b"\r")
        lines = chunk.splitlines()
        if not lines:
            continue
        terminated = chunk[-1] in (10, 13)
        if partial:
            partial.extend(lines[0])
            if len(lines) == 1 and not terminated:
                continue
            lines[0] = bytes(partial)
            partial.clear()
        if not terminated:
            partial.extend(lines.pop())
        if lines:
            yield lines
    yield [bytes(partial), b""] if partial else [b""]


async def json_sse_events(chunks: AsyncIterable[bytes], *, chat_completions: bool) -> AsyncIterator[tuple[str, Any]]:
    """Also support complete chat records without a blank separator and complete JSON at clean EOF."""
    name = ""
    fields: list[bytes] = []
    first = True
    async for lines in _wire_lines(chunks):
        for line in lines:
            if first:
                line = line.removeprefix(b"\xef\xbb\xbf")
                first = False
            if line:
                if chat_completions and line[:1] in (b" ", b"\t"):
                    line = line.lstrip()
                field, _, value = line.partition(b":")
                if field == b"event":
                    name = value.decode("utf-8", "replace").strip()
                if field != b"data":
                    continue
                value = value.removeprefix(b" ")
                if chat_completions and value.strip() == b"[DONE]":
                    return
                if not chat_completions or fields:
                    fields.append(value)
                    continue
                event = name
            else:
                event, name = name, ""
                if not fields:
                    continue
                value = b"\n".join(fields)
                fields.clear()
            try:
                data = json.loads(value)
            except json.JSONDecodeError:
                text = value.decode("utf-8", "replace")
                try:
                    data = json.loads(text)
                except json.JSONDecodeError as error:
                    if line and value and error.pos == len(text):
                        fields.append(value)
                    continue
            yield event, data
