"""Legacy chat providers share JPEG preparation, not role or wire semantics."""

import base64
import json
from io import BytesIO

import httpx
import pytest
from google import genai
from google.genai import types
from PIL import Image

from app.providers import gemini, openrouter
from app.providers.base import get_provider_for_model
from app.utils import image_utils
from app.utils.image_utils import TaggedImage


@pytest.mark.parametrize("model", ["gemini-2.5-flash", "org/fixture", "cat/fixture", "opencode-go/glm-5"])
async def test_mixed_successful_and_failed_images_preserve_text_role_and_bytes_on_wire(monkeypatch, model):
    source = BytesIO()
    Image.new("RGB", (3, 3), (170, 40, 15)).save(source, format="PNG")
    png = source.getvalue()
    small = Image.new("RGB", (2, 1), (15, 40, 170))
    response = {
        "choices": [{"message": {"content": "answer"}}],
        "candidates": [{"content": {"role": "model", "parts": [{"text": "answer"}]}}],
    }
    sent = []

    def respond(request):
        sent.append(json.loads(request.content))
        return httpx.Response(200, json=response)

    history = [
        {"role": "user", "parts": ["first", TaggedImage(png, pre_compressed=True), b"invalid png", "last"]},
        {"role": "model", "parts": [TaggedImage(png, task_type="search"), small, bytearray(b"invalid"), "end"]},
    ]
    monkeypatch.setattr(image_utils, "_get_image_process_pool", lambda: None)
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond), trust_env=False) as http:
        sdk = genai.Client(api_key="synthetic", http_options=types.HttpOptions(httpx_async_client=http))
        monkeypatch.setattr(gemini, "get_cached_genai_client", lambda _key: sdk)
        monkeypatch.setattr(openrouter, "_openrouter_http_client", http)
        try:
            answer = await get_provider_for_model(model, "synthetic").get_response(history, model, max_retries=1)
        finally:
            await sdk.aio.aclose()
            sdk.close()
    assert answer.success and answer.text == "answer"
    [body] = sent
    if model.startswith("gemini"):
        first, second = body["contents"]
        assert (first["role"], second["role"]) == ("user", "model")
        text, image, tail = first["parts"]
        assert text["text"] == "first" and tail["text"] == "last"
        assert image["inlineData"] == {"mime_type": "image/jpeg", "data": base64.b64encode(png).decode("ascii")}
        red, blue, final = second["parts"]
        images = [part["inlineData"]["data"] for part in (red, blue)]
    else:
        first, second = body["messages"]
        assert (first["role"], second["role"]) == ("user", "assistant")
        text, image, tail = first["content"]
        assert text["text"] == "first" and tail["text"] == "last"
        prefix = "data:image/jpeg;base64,"
        assert image["image_url"]["url"] == prefix + base64.b64encode(png).decode("ascii")
        red, blue, final = second["content"]
        images = [part["image_url"]["url"].removeprefix(prefix) for part in (red, blue)]
    assert final["text"] == "end"
    assert [Image.open(BytesIO(base64.urlsafe_b64decode(image))).size for image in images] == [(3, 3), (2, 1)]
