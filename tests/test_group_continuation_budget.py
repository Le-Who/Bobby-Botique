"""Opaque, bounded continuation state is neither a durable transcript nor a cross-topic cache."""

from dataclasses import replace

from app.handlers.retry_requests import begin_request, scope_matches
from app.repos.chats import SharedTurnState


def _source():
    return SharedTurnState([], "unit", 0, False, None, audience=(-1000042, 7), participant_id=42)


def test_partial_budget_expires_instead_of_silently_dropping_the_first_answer():
    request = begin_request(42, "chat", "original fixture", _source())
    segment = "я" * 32_765
    request.record_shared_partial(segment, restart=False)
    request.record_shared_partial("аб", restart=False)
    assert request.shared_partial == segment + "\nаб"
    request.record_shared_partial("в", restart=False)
    assert request.shared_partial is None
    request.record_shared_partial("Новый показанный ответ", restart=True)
    assert request.shared_partial == "Новый показанный ответ"
    request.record_shared_partial(None, restart=False)
    assert request.shared_partial is None


def test_legacy_zero_is_an_actual_chat_row_not_a_wildcard_for_a_new_registration():
    source = _source()
    request = begin_request(42, "chat", "fixture", source)
    assert request.generation == 0 and scope_matches(request, source)
    assert not scope_matches(request, replace(source, _has_persisted_chat=False))
    assert not scope_matches(request, replace(source, audience=(-1000042, 8)))
    assert not scope_matches(request, replace(source, audience=(-1000043, 7)))
