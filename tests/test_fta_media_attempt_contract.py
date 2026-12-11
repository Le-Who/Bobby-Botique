import asyncio
from functools import partial
from unittest.mock import patch

import httpx
import pytest

from app.providers import freetheai_audio as music
from app.providers import freetheai_image as images
from app.runtime_settings.lifecycle import runtime_settings_scope
from app.runtime_settings.store import SettingsSnapshot


def local_transport(monkeypatch, handler):
    client = partial(httpx.AsyncClient, transport=httpx.MockTransport(handler), trust_env=False)
    monkeypatch.setattr(httpx, "AsyncClient", client)


@pytest.mark.parametrize("first", ["audio", "images"])
async def test_media_pools_share_configuration_but_do_not_suspend_each_others_key(monkeypatch, first):
    keys = ["synthetic-first-1111", "synthetic-reserve-2222"]
    for adapter in (music, images):
        monkeypatch.setattr(adapter, "get_freetheai_keys", lambda: keys)
    requests = []

    def handle(request):
        requests.append((request.url.path, request.headers["Authorization"]))
        return httpx.Response(429 if len(requests) == 1 else 200, json={})

    local_transport(monkeypatch, handle)
    callers = {"audio": music.FreeTheAIAudioProvider(), "images": images.FreeTheAIImageProvider()}
    other = "images" if first == "audio" else "audio"
    with patch.dict(music._lyria_key_health, clear=True), patch.dict(images._fta_img_key_health, clear=True):
        async with runtime_settings_scope(SettingsSnapshot(7, {})):
            assert (await callers[first].generate("fixture")).error_message == "rate_limited"
            assert (await callers[other].generate("fixture")).error_message == "empty_response"
            assert (await callers[first].generate("fixture")).error_message == "empty_response"
    assert requests[0][0] == requests[2][0] != requests[1][0]
    assert [key for _, key in requests] == [f"Bearer {key}" for key in [keys[0], keys[0], keys[1]]]


@pytest.mark.parametrize("audio", [True, False])
async def test_cancellation_after_media_post_never_dispatches_to_reserve(monkeypatch, audio):
    adapter, policy, models, caller = (
        (
            music,
            "music.fta",
            ["or/google/lyria-3-clip-preview", "or/google/lyria-3-pro-preview"],
            music.get_lyria_provider(),
        )
        if audio
        else (images, "image.fta", ["vhr/gpt_image_2", "vhr/nano_banana_2"], images.get_fta_image_provider())
    )
    monkeypatch.setattr(adapter, "get_freetheai_keys", lambda: ["synthetic-media-cancel-3333"])
    received = asyncio.Event()
    posts = []

    async def hold_after_receipt(request):
        posts.append(request.content)
        received.set()
        await asyncio.Event().wait()

    local_transport(monkeypatch, hold_after_receipt)
    async with runtime_settings_scope(SettingsSnapshot(8, {f"process:{policy}": {"models": models}})):
        task = asyncio.create_task(caller.generate("fixture"))
        try:
            await asyncio.wait_for(received.wait(), 1.0)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
    assert len(posts) == 1
    assert models[0].encode() in posts[0]
