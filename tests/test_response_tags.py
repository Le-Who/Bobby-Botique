"""Tests for hidden response-tag parsing."""

from cachetools import LRUCache

from app.utils import response_tags
from app.utils.response_tags import extract_suggestions


def test_suggestion_ids_use_sha256_prefix():
    cleaned, suggestions = extract_suggestions("Ответ [SUGGESTIONS: hello]")

    assert cleaned == "Ответ "
    assert suggestions == [{"id": "2cf24dba5f", "label": "hello"}]


def test_suggestion_whitespace_and_unfinished_tags():
    unfinished = "[SUGGESTIONS:" + " " * 4096
    assert extract_suggestions("[ref] " + unfinished) == ("[ref] " + unfinished, [])
    assert extract_suggestions("[SUGGESTIONS:  ]") == ("", [])
    assert extract_suggestions("[SUGGESTIONS:\n]") == ("[SUGGESTIONS:\n]", [])
    empty = "[SUGGESTIONS:] Keep [this link](https://example.com)"
    assert extract_suggestions(empty) == (empty, [])
    _, items = extract_suggestions("[SUGGESTIONS:\n ||a|| b |c|ignored]")
    assert [item["label"] for item in items] == ["a", "b", "c"]


def test_wrapped_suggestions_preserve_surrounding_links():
    text = "Ответ\n[ SUGGESTIONS: Один |\n Два\r\n | Три\n]\n[Источник](https://example.com)"
    cleaned, items = extract_suggestions(text)
    assert cleaned == "Ответ\n\n[Источник](https://example.com)"
    assert [item["label"] for item in items] == ["Один", "Два", "Три"]
    unfinished = "[SUGGESTIONS: Один |\n[Источник](https://example.com)"
    assert extract_suggestions(unfinished) == (unfinished, [])


def test_hidden_suggestions_cannot_evict_visible_actions(monkeypatch):
    cache = LRUCache(maxsize=3)
    monkeypatch.setattr(response_tags, "SUGGESTION_CACHE", cache)
    label = "Ж" * 101
    cleaned, suggestions = extract_suggestions(f"Answer [SUGGESTIONS: one | | two | {label} | unused]")
    assert cleaned == "Answer "
    assert [cache.get(item["id"]) for item in suggestions] == ["one", "two", label]
    assert suggestions[-1]["label"] == "Ж" * 97 + "..."
