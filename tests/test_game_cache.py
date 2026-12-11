"""Unit tests for app/games/judgement_cache.py — the local-file LRU caches.

All tests run offline. In-process stores are cleared before and after each
test. Memory-only checks patch persistence; restart checks use real file I/O
inside pytest's temporary directory.
"""

from __future__ import annotations

import json
from unittest.mock import AsyncMock, patch

import pytest

import app.games.judgement_cache as judgement_cache_module
from app.games.judge import GuessJudgement
from app.games.judgement_cache import (
    _cat_store,
    _generated_words_key,
    _generated_words_store,
    _hints_key,
    _hints_store,
    _make_key,
    _make_key_v2,
    _store,
    cache_generated_words,
    cache_hints,
    cache_judgement,
    cache_word_category,
    get_cached_generated_words,
    get_cached_hints,
    get_cached_judgement,
    get_cached_word_category,
)

_COLD = GuessJudgement(status="cold", score=0.1, hint="Попробуй ещё")
_WARM = GuessJudgement(status="warm", score=0.5, hint="Теплее!")
_HOT = GuessJudgement(status="hot", score=0.9, hint="Горячо!")

_no_persist = patch("app.games.judgement_cache._persist", return_value=None)
_no_persist_hints = patch("app.games.judgement_cache._persist_hints", return_value=None)
_no_persist_cat = patch("app.games.judgement_cache._persist_cat", return_value=None)
_no_persist_generated_words = patch("app.games.judgement_cache._persist_generated_words", return_value=None)


@pytest.fixture(autouse=True)
def _isolated_cache():
    """Clear in-process LRU stores before and after every test."""
    _store.clear()
    _hints_store.clear()
    _cat_store.clear()
    _generated_words_store.clear()
    yield
    _store.clear()
    _hints_store.clear()
    _cat_store.clear()
    _generated_words_store.clear()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("store_name", "limit_name", "lookup", "arguments", "payload"),
    [
        ("_store", "_MAX_ENTRIES", get_cached_judgement, ("cat", "dog"), _COLD.model_dump_json()),
        ("_hints_store", "_MAX_HINTS", get_cached_hints, ("cat", "animals"), '["hint"]'),
        ("_cat_store", "_MAX_CAT", get_cached_word_category, ("cat",), "animals"),
        ("_generated_words_store", "_MAX_GEN_WORDS", get_cached_generated_words, ("en", "animals"), '["cat"]'),
    ],
)
async def test_redis_cache_hits_respect_local_capacity(monkeypatch, store_name, limit_name, lookup, arguments, payload):
    store = getattr(judgement_cache_module, store_name)
    store["old"] = payload
    monkeypatch.setattr(judgement_cache_module, limit_name, 1)
    monkeypatch.setattr(judgement_cache_module, "_redis_hash_get", AsyncMock(return_value=payload))

    assert await lookup(*arguments) is not None

    assert len(store) == 1
    assert "old" not in store


class TestMakeKey:
    def test_deterministic(self):
        assert _make_key("Крокодил", "Аллигатор") == _make_key("Крокодил", "Аллигатор")

    def test_normalises_case_and_whitespace(self):
        assert _make_key("  Крокодил  ", "аллигатор") == _make_key("крокодил", "Аллигатор")

    def test_different_pairs_produce_different_keys(self):
        assert _make_key("кот", "собака") != _make_key("собака", "кот")

    def test_format_is_colon_separated(self):
        key = _make_key("слон", "носорог")
        assert key == "слон:носорог"

    def test_make_key_v2_includes_topic_context(self):
        key1 = _make_key_v2("слон", "носорог", topic_id="topic:a", category="животные")
        key2 = _make_key_v2("слон", "носорог", topic_id="topic:b", category="животные")
        assert key1 != key2


class TestHintsKey:
    def test_normalises(self):
        assert _hints_key("  Слон  ", "Животные") == _hints_key("слон", "животные")

    def test_separator_is_null_byte(self):
        assert _hints_key("слон", "животные") != _hints_key("слонживотные", "")


@pytest.mark.asyncio
class TestJudgementCacheRoundTrip:
    async def test_store_and_retrieve(self):
        with _no_persist:
            await cache_judgement("крокодил", "аллигатор", _WARM)
            result = await get_cached_judgement("крокодил", "аллигатор")

        assert result is not None
        assert result.status == "warm"
        assert result.cached is False

    async def test_case_insensitive_retrieval(self):
        """Cache lookup must normalise keys, so case differences hit the same entry."""
        with _no_persist:
            await cache_judgement("Крокодил", "Аллигатор", _HOT)
            result = await get_cached_judgement("крокодил", "аллигатор")

        assert result is not None
        assert result.status == "hot"

    async def test_miss_returns_none(self):
        result = await get_cached_judgement("кот", "собака")
        assert result is None

    async def test_corrupt_entry_removed_and_returns_none(self):
        """A corrupt JSON value in _store must be removed and return None (not raise)."""
        key = _make_key("крокодил", "аллигатор")
        _store[key] = "{{not-valid-json}}"

        result = await get_cached_judgement("крокодил", "аллигатор")
        assert result is None
        assert key not in _store

    async def test_lru_eviction_at_capacity(self):
        """When _store is at _MAX_ENTRIES, inserting a new entry evicts the oldest.

        Implementation detail: eviction triggers when len >= _MAX_ENTRIES, so
        we must fill to exactly _MAX_ENTRIES before the overflow entry.
        """
        from app.games.judgement_cache import _MAX_ENTRIES

        with _no_persist:
            for i in range(_MAX_ENTRIES):
                _store[f"dummy-key-{i:06d}"] = _COLD.model_dump_json()

            assert len(_store) == _MAX_ENTRIES
            first_key = "dummy-key-000000"
            assert first_key in _store

            await cache_judgement("слон", "носорог", _COLD)

            assert len(_store) == _MAX_ENTRIES
            assert first_key not in _store

    async def test_topic_context_isolated(self):
        with _no_persist:
            await cache_judgement("ноктюрн", "музыка", _COLD, topic_id="topic:music", category="музыка")
            same = await get_cached_judgement("ноктюрн", "музыка", topic_id="topic:music", category="музыка")
            other = await get_cached_judgement("ноктюрн", "музыка", topic_id="topic:lol", category="персонажи")

        assert same is not None
        assert other is None


@pytest.mark.asyncio
class TestHintsCacheRoundTrip:
    async def test_store_and_retrieve(self):
        hints = ["Подсказка 1", "Подсказка 2", "Подсказка 3"]
        with _no_persist_hints:
            await cache_hints("слон", "Животные", hints)
            result = await get_cached_hints("слон", "Животные")

        assert result == hints

    async def test_case_insensitive_retrieval(self):
        hints = ["A", "B", "C"]
        with _no_persist_hints:
            await cache_hints("Слон", "Животные", hints)
            result = await get_cached_hints("слон", "животные")

        assert result == hints

    async def test_miss_returns_none(self):
        result = await get_cached_hints("кот", "Животные")
        assert result is None

    async def test_corrupt_entry_returns_none(self):
        key = _hints_key("слон", "животные")
        _hints_store[key] = "not-valid-json"

        result = await get_cached_hints("слон", "Животные")
        assert result is None
        assert key not in _hints_store

    async def test_topic_context_isolated(self):
        hints = ["A", "B", "C"]
        with _no_persist_hints:
            await cache_hints("слон", "Животные", hints, topic_id="topic:animals")
            same = await get_cached_hints("слон", "Животные", topic_id="topic:animals")
            other = await get_cached_hints("слон", "Животные", topic_id="topic:other")
        assert same == hints
        assert other is None

    async def test_same_topic_id_shares_hints_across_category_variants(self):
        hints = ["A", "B", "C"]
        with _no_persist_hints:
            await cache_hints("райден", "Персонаж Genshin Impact", hints, topic_id="custom:ru:abc")
            same = await get_cached_hints("райден", "Персонаж   genshin impact!!!", topic_id="custom:ru:abc")
        assert same == hints


@pytest.mark.asyncio
class TestCategoryCacheRoundTrip:
    async def test_store_and_retrieve(self):
        with _no_persist_cat:
            await cache_word_category("Венти", "Персонажи")
            result = await get_cached_word_category("венти")

        assert result == "Персонажи"

    async def test_miss_returns_none(self):
        result = await get_cached_word_category("несуществующее-слово")
        assert result is None


@pytest.mark.asyncio
class TestGeneratedWordsCacheRoundTrip:
    async def test_store_and_retrieve(self):
        words = ["венти", "чжун ли", "нахида"]
        with _no_persist_generated_words:
            await cache_generated_words("ru", "Персонаж Genshin Impact", words)
            result = await get_cached_generated_words("ru", "персонаж genshin impact")

        assert result == words

    async def test_key_is_case_insensitive(self):
        assert _generated_words_key("RU", " Персонаж Genshin Impact ") == _generated_words_key(
            "ru",
            "персонаж genshin impact",
        )

    async def test_corrupt_entry_returns_none(self):
        key = _generated_words_key("ru", "персонаж genshin impact")
        _generated_words_store[key] = '{"oops": "not-a-list"}'

        result = await get_cached_generated_words("ru", "Персонаж Genshin Impact")
        assert result is None
        assert key not in _generated_words_store

    async def test_topic_context_isolated(self):
        words = ["венти", "чжун ли", "нахида"]
        with _no_persist_generated_words:
            await cache_generated_words("ru", "персонаж genshin impact", words, topic_id="topic:a")
            same = await get_cached_generated_words("ru", "персонаж genshin impact", topic_id="topic:a")
            other = await get_cached_generated_words("ru", "персонаж genshin impact", topic_id="topic:b")
        assert same == words
        assert other is None

    async def test_same_topic_id_shares_generated_words_across_category_variants(self):
        words = ["венти", "чжун ли", "нахида"]
        with _no_persist_generated_words:
            await cache_generated_words("ru", "Персонаж Genshin Impact", words, topic_id="custom:ru:abc")
            same = await get_cached_generated_words("ru", "Персонаж   genshin impact!!!", topic_id="custom:ru:abc")
        assert same == words

    async def test_topic_scoped_generated_words_survive_restart_and_ignore_other_topic(self, monkeypatch, tmp_path):
        data_dir = tmp_path / "cache"
        cache_path = data_dir / "generated_words_cache.json"
        monkeypatch.setattr(judgement_cache_module, "_DATA_DIR", data_dir)
        monkeypatch.setattr(judgement_cache_module, "_GEN_WORDS_CACHE_PATH", cache_path)
        monkeypatch.setattr(judgement_cache_module, "redis_client", None)
        words = ["венти", "чжун ли", "нахида"]

        await cache_generated_words("ru", "Персонаж Genshin Impact", words, topic_id="custom:ru:abc")
        assert cache_path.is_file()
        persisted_text = cache_path.read_text(encoding="utf-8")
        assert "венти" in persisted_text
        assert [json.loads(value) for value in json.loads(persisted_text).values()] == [words]
        assert not cache_path.with_suffix(".json.tmp").exists()
        _generated_words_store.clear()
        judgement_cache_module._load_generated_words_from_disk()

        same = await get_cached_generated_words("ru", "Персонаж   genshin impact!!!", topic_id="custom:ru:abc")
        other = await get_cached_generated_words("ru", "Персонаж Genshin Impact", topic_id="custom:ru:def")

        assert same == words
        assert other is None

    async def test_corrupt_persisted_generated_words_start_empty(self, monkeypatch, tmp_path):
        cache_path = tmp_path / "generated_words_cache.json"
        cache_path.write_text("not-json", encoding="utf-8")
        monkeypatch.setattr(judgement_cache_module, "_GEN_WORDS_CACHE_PATH", cache_path)
        monkeypatch.setattr(judgement_cache_module, "redis_client", None)

        judgement_cache_module._load_generated_words_from_disk()

        assert not _generated_words_store
        assert await get_cached_generated_words("ru", "Персонаж Genshin Impact", topic_id="custom:ru:abc") is None


_DISK_CASES = [
    (
        ("judgement", "_store", "_CACHE_PATH", "_PERSIST_LOCK", "_load_from_disk"),
        (cache_judgement, ("кот", "рысь", _WARM), _make_key_v2("кот", "рысь"), _WARM.model_dump_json()),
    ),
    (
        ("hints", "_hints_store", "_HINTS_CACHE_PATH", "_PERSIST_HINTS_LOCK", "_load_hints_from_disk"),
        (cache_hints, ("кот", "природа", ["Ищи 🐾"]), "\0кот\0природа", '["Ищи 🐾"]'),
    ),
    (
        ("category", "_cat_store", "_CAT_CACHE_PATH", "_PERSIST_CAT_LOCK", "_load_cat_from_disk"),
        (cache_word_category, (" Ёж ", "Животные"), "ёж", "Животные"),
    ),
    (
        (
            "generated_words",
            "_generated_words_store",
            "_GEN_WORDS_CACHE_PATH",
            "_PERSIST_GEN_WORDS_LOCK",
            "_load_generated_words_from_disk",
        ),
        (cache_generated_words, ("ru", "лес", ["Ёлка"]), "\0ru\0лес", '["Ёлка"]'),
    ),
]


@pytest.mark.parametrize("case", _DISK_CASES, ids=[binding[0] for binding, _ in _DISK_CASES])
async def test_cache_snapshot_replaces_only_its_own_file_and_recovers_from_failure(case, tmp_path, monkeypatch):
    import threading
    from pathlib import Path

    cache = judgement_cache_module
    (name, store_attr, path_attr, lock_attr, loader), (write, args, key, value) = case
    target = tmp_path / f"{name}_cache.json"
    assert getattr(cache, path_attr).name == target.name
    monkeypatch.setattr(cache, "redis_client", None)
    monkeypatch.setattr(cache, "_DATA_DIR", tmp_path)
    monkeypatch.setattr(cache, path_attr, target)
    store = getattr(cache, store_attr)
    load = getattr(cache, loader)
    original = '{"старый":"первый"}'.encode()
    target.write_bytes(original)
    load()
    expected = {"старый": "первый", key: value}
    encoded = json.dumps(expected, ensure_ascii=False, separators=(",", ":")).encode()
    event_loop_thread = threading.get_ident()
    replace = Path.replace
    snapshots = []

    def observe(source, destination):
        held = []
        for (_, _, _, attr, _), _ in _DISK_CASES:
            lock = getattr(cache, attr)
            if lock.acquire(blocking=False):
                lock.release()
            else:
                held.append(attr)
        snapshots.append((source, destination, source.read_bytes(), target.read_bytes(), held, threading.get_ident()))
        if len(snapshots) == 1:
            source.rename(tmp_path / "withheld")  # The real OS replace now fails, without touching the old file.
        return replace(source, destination)

    monkeypatch.setattr(Path, "replace", observe)
    await write(*args)
    assert store == expected
    assert target.read_bytes() == original
    await write(*args)
    sibling = target.with_suffix(".json.tmp")
    assert len(snapshots) == 2
    for source, destination, raw, previous, held_locks, thread in snapshots:
        assert (source, destination, raw, previous, held_locks) == (sibling, target, encoded, original, [lock_attr])
        assert thread != event_loop_thread
    assert target.read_bytes() == encoded and not sibling.exists()
    store.clear()
    load()
    assert list(store.items()) == list(expected.items())
    target.write_bytes(b"{")
    load()
    assert list(store.items()) == list(expected.items())  # One unreadable snapshot cannot clear live entries.
