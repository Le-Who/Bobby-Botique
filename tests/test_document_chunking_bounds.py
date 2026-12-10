"""Bounded document retrieval must terminate and use its remaining context."""

import pytest

from app.documents.chunking import chunk_for_context, recursive_chunk


@pytest.mark.parametrize("budget", [0, -1])
def test_recursive_chunk_rejects_nonprogressing_budget_even_for_empty_text(budget):
    with pytest.raises(ValueError, match="max_tokens"):
        recursive_chunk("", max_tokens=budget)


@pytest.mark.parametrize("overlap", [-0.1, 1.0, 1.2, float("nan"), float("inf")])
def test_recursive_chunk_rejects_overlap_that_prevents_progress(overlap):
    with pytest.raises(ValueError, match="overlap_ratio"):
        recursive_chunk("", overlap_ratio=overlap)


def test_context_considers_smaller_relevant_chunks_after_oversized_candidate():
    first = "needle " + "A" * 2990
    second = "secondary " + "B" * 2990
    last = "tailmatch " + "C" * 500
    text = "\n\n".join((first, second, last))
    result = chunk_for_context(text, query="needle secondary tailmatch", max_context_tokens=1143)
    assert result.startswith("needle ")
    assert "tailmatch" in result
    assert len(result) <= 4000


def test_short_document_cannot_exceed_budget_by_token_estimate_rounding():
    text = "x" * 352
    assert len(chunk_for_context(text, max_context_tokens=100)) <= 350


def test_small_budget_retains_top_match_before_unrelated_short_tail():
    text = "needle " + "A" * 3540 + "\n\n" + "unrelated tail " * 5
    result = chunk_for_context(text, query="needle", max_context_tokens=200)
    assert result.startswith("needle ")
    assert len(result) <= 700


def test_negative_context_budget_is_rejected_instead_of_returning_almost_full_text():
    with pytest.raises(ValueError, match="max_context_tokens"):
        chunk_for_context("x" * 500, max_context_tokens=-1)


def test_zero_context_budget_returns_empty():
    assert chunk_for_context("content", max_context_tokens=0) == ""


def test_native_chunks_preserve_whitespace_codepoint_overlaps_and_context_slice():
    from app.documents.chunking import hierarchical_chunk

    text = "\tX\u00a0\n\n\n\nAb e\u0301\u2003\n\n🛶 Ж"
    assert recursive_chunk(text, 3, 0.3) == ["X", "X\n\nAb e\u0301", "e\u0301\n\n🛶 Ж"]
    hierarchy = hierarchical_chunk(text, child_tokens=2, parent_tokens=4)
    assert [(part.parent, part.children) for part in hierarchy] == [
        ("X\u00a0\n\n\n\nAb e\u0301", ["X", "Ab e\u0301"]),
        ("\u0301\n\n🛶 Ж", ["\u0301\n\n🛶 Ж"]),
    ]
    assert chunk_for_context(text, query="Ж🧭", max_context_tokens=4) == "X\u00a0\n\n\n\nAb e\u0301\u2003\n\n"


def test_dense_fragments_do_not_recopy_an_unfinished_prefix_per_word():
    from app.documents.chunking import _merge_parts

    class ObservedSeparator(str):
        prefix_chars = 0

        def __radd__(self, prefix):
            self.prefix_chars += len(prefix)
            return prefix + str(self)

    words = ["ab", "я", "🧭"] * 400
    separator = ObservedSeparator(" ")
    expected = _merge_parts(words, " ", max_chars=480, overlap_chars=17)
    assert _merge_parts(words, separator, max_chars=480, overlap_chars=17) == expected
    assert separator.prefix_chars < len(" ".join(words)) * 2
