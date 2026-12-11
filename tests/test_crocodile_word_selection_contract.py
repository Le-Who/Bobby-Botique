"""Observable word selection and cursor contracts shared by inline and Daily Crocodile."""

import random

import pytest

from app.games import word_bank as bank


def test_difficulty_tiers_sort_ties_and_unknown_bands(monkeypatch):
    words = ["aa", "z z", "bb", "bb", "a-b"]
    ratings = {}
    rarity = {}
    monkeypatch.setattr(bank, "_word_difficulty_band", lambda w: ratings.get(w, "future"))
    monkeypatch.setattr(bank, "_word_rarity_band", lambda w: rarity.get(w, "common"))

    def pick(mode):
        return bank._filter_words_by_difficulty(words, topic_id="t", preferred_difficulty=mode)

    for mode in ("medium", "new-mode", None):
        assert pick(mode) == words and pick(mode) is not words
    assert pick("easy") == ["aa", "bb"]
    assert pick("hard") == ["a-b", "z z"]
    ratings.update({"aa": "hard", "bb": "easy", "z z": "medium"})
    rarity["a-b"] = "rare"
    assert pick("easy") == ["bb", "bb"]
    assert pick("hard") == ["aa", "a-b"]
    rarity["bb"] = "rare"
    assert pick("easy") == ["z z", "bb", "bb"]
    ratings.clear()
    ratings["aa"] = "hard"
    assert pick("easy") == ["bb", "bb"]


def test_rotation_uses_lemma_or_raw_and_wraps_after_the_chosen_position(monkeypatch):
    monkeypatch.setattr(bank.random, "shuffle", lambda _: None)
    words = ["крокодил", "крокодилом", "!!!", "???", "Ёлка", "Елка", "", " "]
    used = {"КРОКОДИЛ", "Ёлка", "!!!"}
    assert bank._pick_rotating_word("x", words, used) == "???"
    assert bank._TOPIC_ROTATION["x"][2] == 4
    assert bank._pick_rotating_word("x", words, used) == ""
    assert bank._TOPIC_ROTATION["x"][2] == 7
    assert bank._pick_rotating_word("x", words, set(words)) == " "
    assert bank._TOPIC_ROTATION["x"][2] == 0
    assert bank.describe_word_bank_entry("Ёлка", topic_id="x") == {
        "word": "Ёлка",
        "normalized_lemma": "елк",
        "difficulty_band": "easy",
        "rarity_band": "common",
        "source_topic_id": "x",
    }
    with pytest.raises(ValueError, match="^word list cannot be empty$"):
        bank._pick_rotating_word("x", [])


def test_rotation_preserves_raw_bank_membership_even_for_equal_serializations(monkeypatch):
    # The historical digest joins words with this delimiter; a persisted raw word can contain it.
    monkeypatch.setattr(bank.random, "shuffle", lambda _: None)
    assert bank._pick_rotating_word("x", ["a", "b", "c"]) == "a"
    assert bank._pick_rotating_word("x", ["a\x1fb", "c"]) == "c"
    assert bank._TOPIC_ROTATION["x"][2] == 0
    assert bank._pick_rotating_word("x", ["a\x1fb\x1fc"]) == "a"


def test_only_a_changed_multiset_consumes_randomness(monkeypatch):
    rng = random.Random(1701)
    monkeypatch.setattr(bank.random, "shuffle", rng.shuffle)
    words = ["aa", "bb", "bb", "cc"]
    bank._pick_rotating_word("x", words)
    state = rng.getstate()
    bank._pick_rotating_word("x", list(reversed(words)), set(words))
    assert rng.getstate() == state
    bank._pick_rotating_word("x", ["aa", "bb", "cc"])
    assert rng.getstate() != state
