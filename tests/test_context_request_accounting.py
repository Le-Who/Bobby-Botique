"""Offline context accounting at the typed provider boundary, not a live provider token count."""

from types import SimpleNamespace

import pytest
from PIL import Image

from app.context.assembler import ContextAssembler
from app.context.summarizer import split_into_chunks
from app.prompt_registry import estimate_tokens_cyrillic
from app.providers.request_factory import generation_request_from_history
from app.providers.stream_types import ImagePart, TextPart
from app.utils.image_utils import TaggedImage


async def typed(ctx):
    return await generation_request_from_history(
        models=("gemini-fixture",), history=ctx.history, system_instruction=ctx.system_instruction
    )


def measured(request):
    return sum(
        estimate_tokens_cyrillic(part.text)
        for turn in request.turns
        for part in turn.parts
        if isinstance(part, TextPart)
    )


@pytest.mark.parametrize("shape", ["typed-media-caption", "unknown-caption", "object-caption"])
async def test_oversized_wire_caption_is_budgeted_but_opaque_caption_is_never_added_to_summary(shape):
    line = "actual-wire-caption Ж💡" * 2500
    value = (
        SimpleNamespace(text=line)
        if shape == "object-caption"
        else {
            "type": "image_url" if shape == "typed-media-caption" else "unknown",
            "text": line,
            "image_url": {"url": "opaque-fixture"},
        }
    )
    old = {"role": "user", "parts": [value]}
    rest = [{"role": "model" if n % 2 == 0 else "user", "parts": [f"retained {n}"]} for n in range(4)]
    ctx = ContextAssembler().assemble([old, *rest], "потом", "S", token_budget=20_000)
    request = await typed(ctx)
    assert ctx.dropped_messages == [old] and ctx.dropped_tokens == estimate_tokens_cyrillic(line)
    assert ctx.retained_history == rest and ctx.summary is None and not split_into_chunks([old])
    assert all(line not in part.text for turn in request.turns for part in turn.parts if isinstance(part, TextPart))
    assert ctx.budget.used == ctx.budget.response_reserve + estimate_tokens_cyrillic("S") + measured(request) <= 20_000


async def test_measurement_follows_typed_parts_not_their_names_binary_bytes_or_raw_legacy_metadata():
    old = [
        {
            "role": "user",
            "parts": [{"type": "image_url", "text": "  Считается  ", "source": "ignore"}, SimpleNamespace(text="東")],
        },
        {"role": "model", "parts": [b"GIF89a998", TaggedImage(data=b"GIF87a77", pre_compressed=True)]},
        {
            "role": "user",
            "content": [{"inline_data": {"data": "never send"}}, {"type": "text", "text": "legacy typed text"}],
        },
        {"role": "model", "parts": [Image.new("RGB", (1, 1), color="red")]},
    ]
    user_parts = [TextPart("A"), *("x" for _ in range(56)), bytearray(b"GIF89aXX"), "   "]
    ctx = ContextAssembler().assemble(
        old, "a deliberately unrelated user_message", "sys", token_budget=21_000, user_parts=user_parts
    )
    req = await typed(ctx)
    texts = [p.text for t in req.turns for p in t.parts if isinstance(p, TextPart)]
    images = [p for t in req.turns for p in t.parts if isinstance(p, ImagePart)]
    assert texts == ["  Считается  ", "東", "A", *("x" for _ in range(56))]
    assert (
        len(images) == 4
        and [images[i].data for i in (0, 1, 3)] == [b"GIF89a998", b"GIF87a77", b"GIF89aXX"]
        and images[2].data
    )
    assert images[0].needs_compression and not images[1].needs_compression
    assert (
        ctx.retained_history[0]["parts"] == old[0]["parts"] and ctx.retained_history[0]["parts"] is not old[0]["parts"]
    )
    assert ctx.budget.user_message == sum(estimate_tokens_cyrillic(t) for t in texts[2:])
    assert ctx.budget.used == measured(req) + estimate_tokens_cyrillic("sys") + ctx.budget.response_reserve
    assert ctx.budget.history >= 0 and ctx.summary is None and not ctx.was_truncated
    assert "never send" not in str(req.turns) and "legacy typed text" in split_into_chunks([old[2]])[0]


@pytest.mark.parametrize("source", ["value", "mapping", "bytes"])
async def test_nonadjacent_single_supported_part_keeps_its_wire_meaning(source):
    value = {"value": "текст", "mapping": {"type": "text", "text": "日本語"}, "bytes": b"GIF89axy"}[source]
    history = [{"role": "model", "parts": value}]
    ctx = ContextAssembler().assemble(history, "reply", "S")
    req = await typed(ctx)
    part = req.turns[0].parts[0]
    assert len(req.turns[0].parts) == 1
    if source == "bytes":
        assert isinstance(part, ImagePart) and part.data == value
    else:
        assert isinstance(part, TextPart) and part.text == ("текст" if source == "value" else "日本語")
    assert ctx.budget.used == measured(req) + estimate_tokens_cyrillic("S") + ctx.budget.response_reserve
