import asyncio
import json
from contextlib import asynccontextmanager
from types import SimpleNamespace

import httpx
import pytest
from telegram import Update

from app import state
from app.handlers import callbacks, messages
from app.handlers.retry_requests import current_request
from app.middleware import debounce, dedup
from app.repos import chats, research_input
from app.response_delivery.delivery import TelegramResponseDelivery
from app.runtime_settings import lifecycle, store
from tests.integration.contracts.test_group_regular_context import Wire
from tests.integration.contracts.test_group_regular_context import only_local_transports as only_local_transports
from tests.integration.contracts.test_telegram_settings_reads import make_application
from tests.test_gemini_native_finish_delivery import local_provider

pytestmark = [pytest.mark.integration, pytest.mark.asyncio, pytest.mark.usefixtures("only_local_transports")]
OWNER = 639813
QUERY = "Почему у мозаики две подписи?"
ROLE = "Синтетический музейный редактор."
ANSWER = "У синтетической мозаики две мастерские."
MODEL = "gemini-2.5-flash"


@asynccontextmanager
async def search_surface(monkeypatch, *, wire=None, vision_query=None):
    sdk, requests, reads, errors = [], [], [], []
    wire = Wire() if wire is None else wire
    app = make_application(wire)
    callbacks.register(app)
    messages.register(app)

    async def sdk_post(request):
        assert request.url.host == "generativelanguage.googleapis.com"
        assert request.url.path.endswith(":streamGenerateContent")
        sdk.append(json.loads(request.content))
        if len(sdk) in fixture.reject:
            return httpx.Response(
                400,
                json={
                    "error": {
                        "code": 400,
                        "status": "INVALID_ARGUMENT",
                        "message": "fixture",
                    }
                },
            )
        is_vision = any("inlineData" in part for turn in sdk[-1]["contents"] for part in turn["parts"])
        if is_vision:
            assert vision_query is not None
        event = {
            "candidates": [
                {
                    "content": {"role": "model", "parts": [{"text": vision_query if is_vision else ANSWER}]},
                    "finishReason": "STOP",
                    "groundingMetadata": {
                        "groundingChunks": [
                            {
                                "web": {
                                    "title": "Мозаика",
                                    "uri": "https://example.invalid/tiles",
                                }
                            }
                        ]
                    },
                }
            ],
            "usageMetadata": {
                "promptTokenCount": 3,
                "candidatesTokenCount": 5,
                "totalTokenCount": 8,
            },
        }
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            text=f"data: {json.dumps(event)}\n\n",
        )

    async def on_error(_, context):
        errors.append(context.error)

    class Router:
        async def stream(self, request):
            requests.append(request)
            async for event in adapter.stream(request, model_name=MODEL):
                yield event

    original_query = chats.db_query

    async def observe(sql, *args, **kwargs):
        result = await original_query(sql, *args, **kwargs)
        if sql in {
            chats._CHAT_HISTORY_READ,
            research_input._DIRECT_TEXT_READ,
            research_input._RESEARCH_INPUT,
            chats._CHAT_METADATA_READ,
        }:
            reads.append(
                (
                    sql != chats._CHAT_METADATA_READ,
                    len(result[0].get("messages") or ()) if result else 0,
                )
            )
        return result

    fixture = SimpleNamespace(app=app, wire=wire, sdk=sdk, typed=requests, reads=reads, reject=set())
    app.add_error_handler(on_error)
    with monkeypatch.context() as patch:
        async with local_provider(patch, sdk_post) as adapter:
            router = Router()
            delivery = TelegramResponseDelivery(router)
            if vision_query is not None:
                patch.setattr("app.providers.get_provider_router", lambda: router)
            patch.setattr(
                "app.response_delivery.delivery.get_telegram_response_delivery",
                lambda: delivery,
            )
            patch.setattr(chats, "db_query", observe)
            patch.setattr(research_input, "db_query", observe)
            patch.setattr(debounce, "_DEFAULT_WINDOW_S", 0)
            route_store = store.RuntimeSettingsStore()
            routes = {"live_route:base_provider": "gemini", "process:search": {"models": [MODEL]}}
            if vision_query is not None:
                routes["process:vision.search_query"] = {"models": [MODEL]}
            frozen = await route_store.update_values(
                routes,
                expected_revision=(await route_store.get_snapshot(force=True)).revision,
                actor="fixture",
            )
            patch.setattr(store, "get_snapshot", route_store.get_snapshot)

            async def reject_other_grounder(*args, **kwargs):
                pytest.fail("A different search backend was reached")

            patch.setattr("app.search_jina.search_for_grounding", reject_other_grounder)
            snapshot = lifecycle._operation_snapshot.set(frozen)
            try:
                async with app:
                    await app.start()
                    try:
                        yield fixture
                    finally:
                        await app.stop()
            finally:
                lifecycle._operation_snapshot.reset(snapshot)
                for uid in (OWNER, OWNER + 1):
                    state.purge_user_runtime_state(uid)
                    dedup.clear_user_dedup(uid)
    assert not errors, errors


def message(app, who=OWNER, *, raw="?" + QUERY, room=None, number=21):
    actor = {"id": who, "first_name": "Fixture", "is_bot": False}
    chat = {"id": who, "type": "private"} if room is None else {"id": room, "type": "supergroup", "title": "Fixture"}
    return Update.de_json(
        {
            "update_id": number,
            "message": {
                "message_id": number,
                "date": 1,
                "from": actor,
                "chat": chat,
                "text": raw,
            },
        },
        app.bot,
    )


def callback(app, who, request, *, number=90):
    msg_id, room = request.response_ref
    return Update.de_json(
        {
            "update_id": number,
            "callback_query": {
                "id": f"fixture-{number}",
                "chat_instance": "fixture",
                "from": {"id": who, "is_bot": False, "first_name": "Fixture"},
                "message": {
                    "message_id": msg_id,
                    "date": 1,
                    "from": {"id": 1, "is_bot": True, "first_name": "Fixture bot"},
                    "chat": {
                        "id": room,
                        "type": "private" if room > 0 else "supergroup",
                    },
                    "text": "Ошибка первого поиска",
                },
                "data": request.callback_data,
            },
        },
        app.bot,
    )


async def dispatch(f, update):
    uid = update.effective_user.id
    previous = current_request(uid)
    old_ref = previous.response_ref if previous else None
    await f.app.process_update(update)
    async with asyncio.timeout(7):
        if query := update.callback_query:
            while not any(key == query.id for key, _ in f.wire.acks):
                await asyncio.sleep(0.001)
            if any(key == query.id and text for key, text in f.wire.acks):
                return
        while (r := current_request(uid)) is None or r.response_ref is None or r.response_ref == old_ref:
            await asyncio.sleep(0.001)
        if task := state.get_active_task(uid):
            await task


async def seed(conn, *, legacy=False, missing=False, epoch=9):
    await conn.execute("INSERT INTO users(user_id,is_authorized) VALUES($1,1),($2,1)", OWNER, OWNER + 1)
    if not missing:
        await conn.execute(
            "INSERT INTO chats(user_id,token_count,model,system_prompt,context_summary,ltm_enabled,memory_epoch) "
            "VALUES($1,$2,$3,$4,'NO-SUMMARY-IN-SEARCH',false,$5)",
            OWNER,
            None if legacy else 5,
            MODEL,
            ROLE,
            epoch,
        )
    await conn.execute("INSERT INTO chats(user_id,system_prompt) VALUES($1,'OTHER-ROLE')", OWNER + 1)
    await conn.execute(
        "INSERT INTO active_chat_messages(user_id,role,content) VALUES"
        " ($1,'user','UNRELATED-OLD-TURN'),($2,'model','OTHER-ACTOR-HISTORY')",
        OWNER,
        OWNER + 1,
    )


@pytest.mark.parametrize("room", [None, -100123010])
async def test_first_search_reads_no_transcript_and_retries_the_exact_provider_request(db_conn, monkeypatch, room):
    await seed(db_conn)
    async with search_surface(monkeypatch) as f:
        f.reject.add(1)
        await dispatch(f, message(f.app, room=room))
        req = current_request(OWNER)
        assert req is not None and req.kind == "search" and req.search_query == QUERY
        assert (req.generation, req.response_ref[1]) == (9, room or OWNER)
        assert req.callback_data in f.wire.keyboards[req.response_ref[1], req.response_ref[0]]
        initial_reads = f.reads.copy()
        await dispatch(f, callback(f.app, OWNER, req))
        assert len(f.sdk) == 2 and f.sdk[0] == f.sdk[1]
        body = f.sdk[0]
        assert body["contents"] == [{"parts": [{"text": QUERY}], "role": "user"}]
        assert body["tools"] == [{"googleSearch": {}}]
        assert ROLE in str(body["systemInstruction"])
        assert "NO-SUMMARY" not in str(body) and "OTHER-" not in str(body) and "UNRELATED" not in str(body)
        assert all(r.scope.user_id == OWNER and r.scope.chat_id == (room or OWNER) for r in f.typed)
        assert any(ANSWER in text for _, _, _, text in f.wire.ledger)
        assert f.reads[len(initial_reads) :] == [(True, 1)]
        assert initial_reads == [(False, 0)]
    assert await db_conn.fetchval("SELECT count(*) FROM active_chat_messages") == 2


@pytest.mark.parametrize("case", ["epoch", "branch", "blocked", "foreign", "missing", "legacy-zero"])
async def test_search_generation_and_existing_retry_boundaries(case, db_conn, monkeypatch):
    await seed(
        db_conn,
        legacy=case == "legacy-zero",
        missing=case == "missing",
        epoch=0 if case == "legacy-zero" else 9,
    )
    async with search_surface(monkeypatch) as f:
        f.reject.add(1)
        await dispatch(f, message(f.app))
        req = current_request(OWNER)
        assert req is not None and len(f.sdk) == 1
        if case == "epoch":
            await db_conn.execute("UPDATE chats SET memory_epoch=memory_epoch+1 WHERE user_id=$1", OWNER)
        elif case == "branch":
            sid = await db_conn.fetchval(
                "INSERT INTO conversation_branches(user_id,snapshot_history) VALUES($1,'[]') RETURNING id", OWNER
            )
            await db_conn.execute("UPDATE chats SET branch_id=$2 WHERE user_id=$1", OWNER, sid)
        elif case == "blocked":
            await db_conn.execute("UPDATE chats SET private_data_blocked=TRUE WHERE user_id=$1", OWNER)
        await dispatch(f, callback(f.app, OWNER + int(case == "foreign"), req))
        if case in {"epoch", "branch", "blocked", "foreign"}:
            assert len(f.sdk) == 1
            assert any("устарел" in str(text) for _, text in f.wire.acks)
        else:
            assert req.generation == await db_conn.fetchval("SELECT memory_epoch FROM chats WHERE user_id=$1", OWNER)
            assert ROLE not in str(f.sdk[0]) and len(f.sdk) == 2


@pytest.mark.parametrize(
    ("origin", "route"),
    [
        ("research", "research"),
        ("research-group", "research"),
        ("research-via-bot", "research"),
        ("research-forward", "research"),
        ("research-edited", "research"),
        ("research-enriched", "research"),
        ("edited", "qna"),
        ("voice", "qna"),
        ("photo", "photo-prompt"),
        ("forward", "qna"),
        ("unknown-forward-origin", "qna"),
        ("batch", "qna"),
        ("enriched", "qna"),
        ("ordinary", "chat"),
    ],
)
async def test_dispatcher_keeps_full_state_for_other_origins(origin, route, db_conn, monkeypatch):
    from app.handlers import agent

    await seed(db_conn)
    async with search_surface(monkeypatch) as f:
        text = ("??" if origin.startswith("research") else "" if origin == "ordinary" else "?") + QUERY
        body = message(f.app, raw=text, room=-100123010 if origin == "research-group" else None).to_dict()
        msg = body["message"]
        if origin == "voice":
            msg.pop("text")
            msg["voice"] = {"file_id": "fixture", "file_unique_id": "fixture", "duration": 2}
        elif origin == "photo":
            msg["caption"] = msg.pop("text")
            msg["photo"] = [{"width": 5, "height": 5, "file_id": "fixture", "file_unique_id": "fixture"}]
        elif origin == "research-via-bot":
            msg["via_bot"] = {"id": 9082, "first_name": "Inline", "is_bot": True}
        elif origin in ("edited", "research-edited"):
            body["edited_message"] = body.pop("message")
        elif origin in ("forward", "research-forward"):
            msg["forward_origin"] = {"type": "hidden_user", "date": 1, "sender_user_name": "Fixture"}
        elif origin in ("enriched", "research-enriched"):
            text += "\n<live_data>fixture</live_data>"
        parsed = Update.de_json(body, f.app.bot)
        upd = (
            SimpleNamespace(
                message=SimpleNamespace(text=text),
                effective_message=parsed.effective_message,
                effective_user=parsed.effective_user,
            )
            if origin == "unknown-forward-origin"
            else parsed
        )
        reached = []
        for key, handler in (
            ("research", "_handle_research_agent"),
            ("qna", "_handle_qna_search"),
            ("chat", "_handle_regular_chat"),
        ):

            async def stop(*args, _name=key, **kwargs):
                chat = next(
                    value for value in args if isinstance(value, (chats.ChatState, research_input.DirectResearchInput))
                )
                scoped = isinstance(chat, research_input.DirectResearchInput)
                reached.append((_name, chat.recent if scoped else chat.history, scoped))

            monkeypatch.setattr(agent, handler, stop)
        await agent.process_long_request(
            message(f.app, number=199).message,
            upd,
            SimpleNamespace(user_data={}),
            text_override=text,
            forwarded_photos=() if origin == "batch" else None,
        )
        assert f.reads == [(True, 1)] and not f.sdk
        if route == "photo-prompt":
            assert not reached and any("сложный запрос" in text for _, _, _, text in f.wire.ledger)
        else:
            assert reached == [(route, [{"role": "user", "parts": ["UNRELATED-OLD-TURN"]}], origin == "research")]


async def test_denied_actor_cannot_begin_quick_search(db_conn, monkeypatch):
    uid = OWNER + 77
    await db_conn.execute("INSERT INTO users(user_id,is_authorized) VALUES($1,0)", uid)
    denied = asyncio.Event()

    async def report(**kwargs):
        assert kwargs["user_id"] == uid
        denied.set()

    monkeypatch.setattr("app.admin_alerts.alert_admin_unauthorized_user", report)
    async with search_surface(monkeypatch) as f:
        await f.app.process_update(message(f.app, who=uid))
        await asyncio.wait_for(denied.wait(), 5)
        assert not f.reads and not f.typed and not f.sdk
    state.purge_user_runtime_state(uid)
    dedup.clear_user_dedup(uid)


async def test_generation_changes_after_read_and_before_provider(db_conn, contract_pool, monkeypatch):
    from app.handlers import ai_search

    await seed(db_conn)
    verified = asyncio.Event()
    original = ai_search.ensure_chat_generation

    async with contract_pool.acquire() as peer:

        async def revoke(user_id, *, expected_epoch):
            assert (user_id, expected_epoch) == (OWNER, 9)
            await peer.execute("UPDATE chats SET memory_epoch=10 WHERE user_id=$1", user_id)
            result = await original(user_id, expected_epoch=expected_epoch)
            assert result is None
            verified.set()
            return result

        monkeypatch.setattr(ai_search, "ensure_chat_generation", revoke)
        async with search_surface(monkeypatch) as f:
            await f.app.process_update(message(f.app))
            await asyncio.wait_for(verified.wait(), 5)
            if task := state.get_active_task(OWNER):
                await task
            assert not f.sdk and not f.typed and current_request(OWNER) is None
            assert await db_conn.fetchval("SELECT memory_epoch FROM chats WHERE user_id=$1", OWNER) == 10
