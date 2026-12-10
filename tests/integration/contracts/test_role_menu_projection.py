"""Role menu pages and indicators through real PTB dispatch and a migrated PostgreSQL database."""

import json
from types import SimpleNamespace
from uuid import uuid4

import asyncpg
import pytest
from telegram import Update
from telegram.ext import Application, CallbackQueryHandler

from app.handlers import cb_roles, menus
from app.prompt_registry import DEFAULT_ROLES
from app.repos import roles
from tests.test_inline_retry_dispatch import CallbackTransport

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


def role_app():
    wire = CallbackTransport()
    wire.release.set()
    app = (
        Application.builder()
        .token("123:fixture")
        .request(wire)
        .get_updates_request(wire)
        .updater(None)
        .job_queue(None)
        .build()
    )
    for callback, prefix in (
        (cb_roles.role_nav_callback, "role_nav:"),
        (cb_roles.role_page_callback, "role_page:"),
        (cb_roles.role_detail_callback, "role_detail:"),
    ):
        app.add_handler(CallbackQueryHandler(callback, pattern="^" + prefix))
    return app, wire


async def click_role(app, wire, uid, data):
    user = {"id": uid, "is_bot": False, "first_name": "Test"}
    message = {"date": 1, "message_id": 9, "chat": {"id": uid, "type": "private"}, "text": "roles"}
    body = {"id": "click", "from": user, "chat_instance": "fixture", "message": message, "data": data}
    wire.calls.clear()
    await app.process_update(Update.de_json({"update_id": 1, "callback_query": body}, app.bot))
    assert [method for method, _ in wire.calls] == ["answerCallbackQuery", "editMessageText"]
    return wire.calls[1][1]


async def test_active_role_and_paging_from_real_telegram_buttons(db_conn, monkeypatch):
    uid = 99470
    await db_conn.execute("INSERT INTO users(user_id) VALUES($1),($1+1::bigint)", uid)
    await db_conn.execute("INSERT INTO chats(user_id,token_count,system_prompt) VALUES($1,20,'same')", uid)
    await db_conn.execute(
        "INSERT INTO active_chat_messages(user_id,role,content) VALUES($1,'user','not for menus')", uid
    )
    await db_conn.execute(
        """INSERT INTO user_roles(user_id,title,prompt,created_at)
           SELECT $1, i::text, CASE WHEN i IN (1,8,9) THEN 'same' ELSE i::text END, to_timestamp((i / 2)::int)
           FROM generate_series(1,14)i""",
        uid,
    )
    await db_conn.execute(
        "INSERT INTO user_roles(user_id,title,prompt,created_at) VALUES($1,'other profile','same',now())", uid + 1
    )
    ids = dict(await db_conn.fetch("SELECT title,id FROM user_roles WHERE user_id=$1", uid))
    reads = []
    fetch = roles.db.db_manager.query

    async def observed(sql, *args, **kwargs):
        reads.append(sql)
        return await fetch(sql, *args, **kwargs)

    monkeypatch.setattr(roles.db.db_manager, "query", observed)
    app, wire = role_app()
    async with app:
        hub = await click_role(app, wire, uid, "role_nav:hub")
        first = await click_role(app, wire, uid, "role_page:my_roles:0")
        middle = await click_role(app, wire, uid, "role_page:my_roles:1")
        last = await click_role(app, wire, uid, "role_page:my_roles:99")
        active = await click_role(app, wire, uid, f"role_detail:user_role:{ids['9']}")
        inactive = await click_role(app, wire, uid, f"role_detail:user_role:{ids['8']}")
    assert "🎭 9" in hub["text"]
    assert "Мои роли (14)" in json.dumps(hub, ensure_ascii=False)
    for reply, titles, page in (
        (first, ["14", "13", "12", "11", "10", "✅ 9"], 1),
        (middle, ["8", "7", "6", "5", "4", "3"], 2),
        (last, ["2", "1"], 3),
    ):
        assert f"Страница {page} из 3" in reply["text"]
        entries = [
            row[0]
            for row in reply["reply_markup"]["inline_keyboard"]
            if row[0]["callback_data"].startswith("role_detail:")
        ]
        assert [entry["text"] for entry in entries] == titles
        assert [entry["callback_data"] for entry in entries] == [
            f"role_detail:user_role:{ids[t.removeprefix('✅ ')]}" for t in titles
        ]
    assert "АКТИВНА" in active["text"] and "Не активна" in inactive["text"]
    assert sum("user_roles" in sql for sql in reads) == 6
    assert not any("active_chat_messages" in sql for sql in reads)


@pytest.mark.parametrize("profile", ["no_chat", "legacy", "custom"])
async def test_role_projection_keeps_default_marker_and_empty_page(profile, db_conn):
    uid = 99471
    await db_conn.execute("INSERT INTO users(user_id) VALUES($1)", uid)
    if profile != "no_chat":
        await db_conn.execute(
            "INSERT INTO chats(user_id,token_count,system_prompt) VALUES($1,$2,'an unmatched instruction')",
            uid,
            None if profile == "legacy" else 3,
        )
    text, _, _ = await menus.get_roles_menu_content(uid)
    assert ("📝 Пользовательская инструкция" in text) == (profile == "custom")
    app, wire = role_app()
    async with app:
        empty = await click_role(app, wire, uid, "role_page:my_roles:7")
    assert "Страница 1 из 1" in empty["text"] and "нет сохраненных ролей" in empty["text"]


async def test_role_read_model_with_ordinary_database_role(contract_database_url, db_conn, monkeypatch):
    uid = 99472
    await db_conn.execute("INSERT INTO users(user_id) VALUES($1),($1+1::bigint)", uid)
    await db_conn.execute("INSERT INTO chats(user_id,token_count,system_prompt) VALUES($1,0,'own')", uid)
    own = await db_conn.fetchval(
        "INSERT INTO user_roles(user_id,title,prompt) VALUES($1,'My title', 'own') RETURNING id", uid
    )
    await db_conn.execute("INSERT INTO user_roles(user_id,title,prompt) VALUES($1,'Another role', 'own')", uid + 1)
    role = "menu_reader_" + uuid4().hex
    await db_conn.execute(f'CREATE ROLE "{role}" NOSUPERUSER NOBYPASSRLS NOLOGIN')
    try:
        await db_conn.execute(f'GRANT USAGE ON SCHEMA public TO "{role}"')
        await db_conn.execute(f'GRANT SELECT ON users, chats, user_roles TO "{role}"')

        async def assume_role(conn):
            await conn.execute(f'SET ROLE "{role}"')

        async with asyncpg.create_pool(contract_database_url, min_size=1, max_size=1, setup=assume_role) as pool:
            assert not await pool.fetchval("SELECT rolsuper OR rolbypassrls FROM pg_roles WHERE rolname=current_user")
            monkeypatch.setattr(roles.db.db_manager, "pool", pool)
            app, wire = role_app()
            async with app:
                hub = await click_role(app, wire, uid, "role_nav:hub")
                listing = await click_role(app, wire, uid, "role_nav:my_roles")
                details = await click_role(app, wire, uid, f"role_detail:user_role:{own}")
            assert "My title" in hub["text"] and "Мои роли (1)" in json.dumps(hub, ensure_ascii=False)
            assert "✅ My title" in json.dumps(listing, ensure_ascii=False) and "АКТИВНА" in details["text"]
    finally:
        await db_conn.execute(f'DROP OWNED BY "{role}"')
        await db_conn.execute(f'DROP ROLE "{role}"')


async def test_post_mutation_role_view_keeps_the_supplied_value(db_conn):
    uid = 99473
    await db_conn.execute("INSERT INTO users(user_id) VALUES($1)", uid)
    await db_conn.execute("INSERT INTO chats(user_id,token_count,system_prompt) VALUES($1,3,'stored')", uid)
    await db_conn.execute("INSERT INTO user_roles(user_id,title,prompt) VALUES($1,'Stored title','stored')", uid)
    stored, _, _ = await menus.get_roles_menu_content(uid)
    different, _, _ = await menus.get_roles_menu_content(uid, SimpleNamespace(system_prompt="not stored"))
    cleared, _, _ = await menus.get_roles_menu_content(uid, SimpleNamespace(system_prompt=None))
    assert "Stored title" in stored and "Пользовательская инструкция" in different and "Базовая" in cleared


async def test_builtin_catalog_and_detail_do_not_read_custom_roles(db_conn, monkeypatch):
    uid = 99474
    key, role = next(iter(DEFAULT_ROLES.items()))
    await db_conn.execute("INSERT INTO users(user_id) VALUES($1)", uid)
    await db_conn.execute("INSERT INTO chats(user_id,token_count,system_prompt) VALUES($1,0,$2)", uid, role["prompt"])
    await db_conn.execute(
        "INSERT INTO user_roles(user_id,title,prompt) VALUES($1,'duplicate', $2)", uid, role["prompt"]
    )
    fetch = roles.db.db_manager.query

    async def only_preferences(sql, *args, **kwargs):
        assert "user_roles" not in sql and "active_chat_messages" not in sql
        return await fetch(sql, *args, **kwargs)

    monkeypatch.setattr(roles.db.db_manager, "query", only_preferences)
    app, wire = role_app()
    async with app:
        listing = await click_role(app, wire, uid, "role_nav:system_roles")
        detail = await click_role(app, wire, uid, f"role_detail:{key}")
    assert "✅ " + role["title"] in json.dumps(listing, ensure_ascii=False)
    assert "АКТИВНА" in detail["text"]


async def test_custom_preview_is_bounded_and_other_users_detail_is_inaccessible(db_conn):
    uid = 99475
    await db_conn.execute("INSERT INTO users(user_id) VALUES($1),($1+1::bigint)", uid)
    prefix = "🎨щ" * 75
    own = await db_conn.fetchval(
        "INSERT INTO user_roles(user_id,title,prompt) VALUES($1,'preview',$2) RETURNING id", uid, prefix + "XY" * 5000
    )
    foreign = await db_conn.fetchval(
        "INSERT INTO user_roles(user_id,title,prompt) VALUES($1,'other role','another prompt') RETURNING id", uid + 1
    )
    snap = await roles.read_role_menu(uid, "role_details", 0, own, use_chat=True, prompt=None)
    assert snap["detail"]["prompt"] == prefix + "X"
    app, wire = role_app()
    async with app:
        own_detail = await click_role(app, wire, uid, f"role_detail:user_role:{own}")
        foreign_detail = await click_role(app, wire, uid, f"role_detail:user_role:{foreign}")
    assert prefix + "..." in own_detail["text"] and prefix + "X" not in own_detail["text"]
    assert "Роль не найдена" in foreign_detail["text"] and "other role" not in foreign_detail["text"]
