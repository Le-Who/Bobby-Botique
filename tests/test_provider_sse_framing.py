"""Provider text must survive the actual wire framing, not only a list of decoded lines."""

from contextlib import aclosing

import httpx
import pytest

from app.providers import openrouter
from app.providers.base import get_provider_for_model
from app.providers.sse import json_sse_events
from app.providers.stream_types import StreamCompleted, TextDelta
from tests.test_native_provider_stream_contracts import request_for


class _Bytes(httpx.AsyncByteStream):
    def __init__(self, data):
        self.data = data
        self.closed = False

    async def __aiter__(self):
        for byte in self.data:
            yield bytes((byte,))

    async def aclose(self):
        self.closed = True


@pytest.mark.parametrize(
    "model", ["org/model", "opencode-go/glm-5", "cat/unlisted-chat-model", "opencode-go/minimax-m2.7"]
)
async def test_provider_preserves_text_across_byte_boundaries_and_ordinary_sse_variants(monkeypatch, model):
    named = model.endswith("/minimax-m2.7")
    hello, world = "Привет, ", "🌍\u0085.\u2028!\u2029"
    if named:
        first = 'event:content_block_delta\rdata:{"delta":{"type":"text_delta","text":"' + hello + '"}}'
        second = 'data: {"delta":\r\ndata:{"type":"text_delta","text":"' + world + '"}}\r\nevent:content_block_delta'
        tail = "\nevent: message_stop\ndata: {}\n\n" + first + "\n\n"
    else:
        first = 'data:{"choices":[{"delta":{"content":"' + hello + '"}}]}'
        second = 'data: {"choices":\r\ndata:[{"delta":{"content":"' + world + '"}}]}'
        tail = '\ndata:[DONE]\n\ndata:{"choices":[{"delta":{"content":"ignore after terminal"}}]}\n\n'
    body = _Bytes(("\ufeff" + first + "\r\r: heartbeat\r\n\r\n" + second + "\r\n\r\n" + tail).encode())
    requests = []

    def respond(request):
        requests.append(request)
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=body)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond), trust_env=False) as client:
        monkeypatch.setattr(openrouter, "_openrouter_http_client", client)
        provider = get_provider_for_model(model, "test-key")
        async with aclosing(provider.stream(request_for(model), model_name=model)) as stream:
            events = [event async for event in stream]
    assert len(requests) == 1 and body.closed
    assert events[:-1] == [TextDelta(hello), TextDelta(world)] and isinstance(events[-1], StreamCompleted)


@pytest.mark.parametrize("eol", [b"\r", b"\n", b"\r\n"])
async def test_chat_proxy_legacy_records_and_clean_eof_for_every_single_transport_split(eol):
    raw = eol.join(
        [
            b"data: {malformed}",
            b'data: {"before":1}',
            b'data: {"array":',
            b"data: [1, 2],",
            b'data: "text":"last"}',
        ]
    )
    for cut in range(len(raw) + 1):

        async def stream():
            for chunk in (raw[:cut], b"", raw[cut:]):
                yield chunk

        assert [data async for _, data in json_sse_events(stream(), chat_completions=True)] == [
            {"before": 1},
            {"array": [1, 2], "text": "last"},
        ]


async def test_incomplete_record_is_not_flushed_on_read_failure():
    async def stream():
        yield b'data: {"earlier":1}\n\ndata: {"interrupted":\ndata: true}'
        raise httpx.ReadError("local connection interrupted before final delimiter")

    observed = []
    with pytest.raises(httpx.ReadError):
        async for _, data in json_sse_events(stream(), chat_completions=True):
            observed.append(data)
    assert observed == [{"earlier": 1}]


async def test_done_stops_a_chat_even_after_a_broken_partial_proxy_record():
    async def stream():
        yield b'  data: {"first":1}\ndata: {"interrupted":\n\tdata:[DONE]\n\ndata:{"after-end":1}\n\n'

    assert [data async for _, data in json_sse_events(stream(), chat_completions=True)] == [{"first": 1}]
