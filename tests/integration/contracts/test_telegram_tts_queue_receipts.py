"""Match Telegram feedback to the real queue's admission decision; never synthesize or send audio."""

import asyncio

import pytest
from telegram import Update
from telegram.ext import CallbackQueryHandler

from app import voice_engine
from app.handlers import cb_ai_actions, cb_smart_actions
from tests.integration.contracts.test_telegram_settings_reads import MenuWire, make_application

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]
UID, TEXT = 835141, "Прочитай этот ответ, пожалуйста."


@pytest.fixture
async def controls(db_conn, monkeypatch):
    await db_conn.execute("INSERT INTO users(user_id,is_authorized) VALUES($1,1)", UID)
    await db_conn.execute("INSERT INTO chats(user_id,voice_id,tts_temperature) VALUES($1,'Kore',0.61)", UID)
    manager = voice_engine.VoiceReplyManager()
    monkeypatch.setattr(voice_engine, "_voice_reply_manager", manager)
    gate = asyncio.Event()

    async def parked_worker(user_id):
        await gate.wait()

    monkeypatch.setattr(manager, "_run_user_queue", parked_worker)
    monkeypatch.setattr(manager, "_schedule_refresh", lambda user_id: None)

    class ReceiptWire(MenuWire):
        fail_feedback = False

        async def do_request(self, url, method, request_data=None, *args, **kwargs):
            result = await super().do_request(url, method, request_data, *args, **kwargs)
            if self.fail_feedback and request_data and request_data.parameters.get("text"):
                self.fail_feedback = False
                return 400, b'{"ok":false,"error_code":400,"description":"Synthetic feedback delivery failed"}'
            return result

    wire = ReceiptWire()
    app = make_application(wire)
    app.add_handler(CallbackQueryHandler(cb_smart_actions.intent_route_callback, pattern="^intent_route:"))
    app.add_handler(CallbackQueryHandler(cb_ai_actions.tts_reply_callback, pattern="^tts_reply$"))
    async with app:

        async def click(route, text=TEXT, mid=18, fail_feedback=False, reader=None):
            user = {"id": UID, "first_name": "Fixture", "is_bot": False}
            msg = {"date": 1, "message_id": mid, "chat": {"id": UID, "type": "private"}, "text": text}
            if reader is not None:
                msg["reply_markup"] = {"inline_keyboard": [[{"text": "Читать полностью", "web_app": {"url": reader}}]]}
            body = {"id": "click", "from": user, "chat_instance": "fixture", "data": route, "message": msg}
            wire.calls.clear()
            wire.fail_feedback = fail_feedback
            await app.process_update(Update.de_json({"update_id": 5, "callback_query": body}, app.bot))
            acks = [fields.get("text", "") for method, fields in wire.calls if method == "answerCallbackQuery"]
            printed = [fields["text"] for method, fields in wire.calls if method == "sendMessage"]
            assert len(acks) == 1, wire.calls
            feedback = [line for line in acks + printed if line.strip()]
            assert len(feedback) == 1, wire.calls
            return feedback[0]

        try:
            yield manager, click
        finally:
            await manager.close()


@pytest.mark.parametrize("route", ["tts_reply", "intent_route:tts"])
async def test_ack_distinguishes_retained_from_repeated_job(controls, route):
    manager, click = controls
    accepted = await click(route)
    jobs = list(manager._queues[UID])
    assert len(jobs) == manager._retained_jobs == 1
    assert jobs[0].response_text == TEXT and jobs[0].voice == "Kore" and jobs[0].tts_temperature == pytest.approx(0.61)
    repeated = await click(route)
    assert list(manager._queues[UID]) == jobs and manager._retained_jobs == 1
    assert "очеред" in accepted.lower() and "уже" not in accepted.lower() and "генерир" not in accepted.lower()
    assert "уже в очереди" in repeated.lower()


@pytest.mark.parametrize("route", ["tts_reply", "intent_route:tts"])
@pytest.mark.parametrize(
    ("cause", "expect"),
    [
        ("closed", "недоступна"),
        ("blocked", "недоступна"),
        ("capacity", "заполнена"),
        ("user_capacity", "дождитесь"),
        ("too_large", "длинный"),
    ],
)
async def test_refused_job_is_never_reported_as_generating(controls, route, cause, expect, db_conn, monkeypatch):
    manager, click = controls
    if cause == "closed":
        await manager.close()
    elif cause == "blocked":
        await db_conn.execute("UPDATE chats SET private_data_blocked=true WHERE user_id=$1", UID)
    elif cause in {"user_capacity", "capacity"}:
        monkeypatch.setattr(voice_engine, "_MAX_USER_JOBS" if cause == "user_capacity" else "_MAX_JOBS", 0)
    else:
        monkeypatch.setattr(voice_engine, "_MAX_JOB_BYTES", len(TEXT.encode()) - 1)
    feedback = await click(route)
    assert manager._retained_jobs == manager._retained_bytes == 0 and not manager._worker_tasks
    assert expect in feedback.lower() and "генерир" not in feedback.lower()


async def test_short_button_acknowledges_without_scheduling(controls):
    manager, click = controls
    result = await click("tts_reply", "ок")
    assert "корот" in result.lower() and not manager._worker_tasks
    assert manager._retained_jobs == 0


async def test_whitespace_smart_action_cannot_claim_success(controls):
    manager, click = controls
    result = await click("intent_route:tts", "    ")
    assert "нет текста" in result.lower() and not manager._worker_tasks
    assert manager._retained_jobs == 0


@pytest.mark.parametrize("route", ["tts_reply", "intent_route:tts"])
async def test_failed_feedback_delivery_does_not_send_a_false_rejection_or_queue_twice(controls, route):
    manager, click = controls
    recorded = await click(route, fail_feedback=True)
    assert manager._retained_jobs == 1
    assert "очеред" in recorded.lower()


@pytest.mark.parametrize("first,second", [("tts_reply", "intent_route:tts"), ("intent_route:tts", "tts_reply")])
async def test_legacy_controls_share_pending_speech_identity_but_an_edit_is_new(controls, first, second):
    manager, click = controls
    assert "уже" not in await click(first)
    assert "уже" in await click(second)
    assert len(manager._queues[UID]) == manager._retained_jobs == 1
    assert manager._retained_bytes == len(TEXT.encode())
    changed = "Новая версия того же сообщения."
    assert "уже" not in await click(second, changed)
    assert "уже" in await click(first, changed)
    assert "уже" not in await click(second, changed, mid=19)
    assert [job.response_text for job in manager._queues[UID]] == [TEXT, changed, changed]


async def test_distinct_reader_excerpt_or_code_is_not_deduplicated(controls, monkeypatch):
    manager, click = controls
    excerpt = "Короткий фрагмент читателя."
    full = "Полная история.\n```txt\nСлужебный текст.\n```\nПродолжение после блока."

    async def read(uid):
        assert uid == "fixture"
        return full

    monkeypatch.setattr("app.cache.get_long_message", read)
    link = "https://example.invalid/webapp/reader?id=fixture"
    assert "уже" not in await click("intent_route:tts", excerpt, reader=link)
    assert "уже" not in await click("tts_reply", excerpt, reader=link)
    assert "уже" in await click("tts_reply", excerpt, reader=link)
    assert [job.response_text for job in manager._queues[UID]] == [
        excerpt,
        "Полная история.\n\nПродолжение после блока.",
    ]
    assert len({job.source_key for job in manager._queues[UID]}) == 1


async def test_original_short_smart_readout_is_not_lost(controls):
    manager, click = controls
    assert "очереди" in await click("intent_route:tts", "Да.")
    assert "корот" in await click("tts_reply", "Да.")
    assert manager._retained_jobs == 1 and manager._queues[UID][0].response_text == "Да."
