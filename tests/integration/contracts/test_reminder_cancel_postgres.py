import asyncio
import json
from pathlib import Path
from urllib.parse import parse_qsl
from uuid import uuid4

import asyncpg
import httpx
import pytest
from telegram import Bot, Update
from telegram.ext import Application
from telegram.request import HTTPXRequest

from app import database
from app.broadcast_delivery import DeliveryResult
from app.handlers import callbacks
from app.repos import scheduled_deliveries as journal
from app.repos.reminders import ReminderCancellation, delete_reminder
from app.scheduled_delivery import run_scheduled_delivery

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


@pytest.fixture
async def click_reminder():
    calls = []

    def wire(request):
        op = request.url.path.rsplit("/", 1)[-1]
        fields = dict(parse_qsl(request.content.decode()))
        if op == "getMe":
            result = {"id": 1, "is_bot": True, "first_name": "Fixture", "username": "fixture_bot"}
        else:
            assert op in ("answerCallbackQuery", "editMessageReplyMarkup")
            calls.append((op, fields))
            result = True
        return httpx.Response(200, json={"ok": True, "result": result})

    transport = HTTPXRequest(httpx_kwargs={"transport": httpx.MockTransport(wire)})
    app = Application.builder().token("123:fixture").request(transport).updater(None).job_queue(None).build()
    callbacks.register(app)

    async def click(uid, selected, keep):
        calls.clear()
        user = {"id": uid, "is_bot": False, "first_name": "Fixture"}
        keyboard = [[{"text": "Cancel", "callback_data": f"reminder_cancel:{i}"}] for i in (selected, keep)]
        update = Update.de_json(
            {
                "update_id": 1,
                "callback_query": {
                    "id": "button",
                    "from": user,
                    "chat_instance": "fixture",
                    "data": f"reminder_cancel:{selected}",
                    "message": {
                        "message_id": 5,
                        "date": 1,
                        "chat": {"id": uid, "type": "private"},
                        "reply_markup": {"inline_keyboard": keyboard},
                    },
                },
            },
            app.bot,
        )
        await app.start()
        try:
            await app.process_update(update)
        finally:
            await app.stop()
        return (
            [data for op, data in calls if op == "answerCallbackQuery"],
            [data for op, data in calls if op == "editMessageReplyMarkup"],
        )

    async with app:
        yield click


@pytest.mark.parametrize("case", ["own", "started", "missing", "other", "delivered"])
async def test_reminder_cancel_confirms_only_a_committed_owned_row(
    contract_database_url, db_conn, monkeypatch, click_reminder, case
):
    uid = 38178
    await db_conn.executemany("INSERT INTO users(user_id) VALUES($1)", [(uid,), (uid + 1,)])

    async def insert(owner):
        return await db_conn.fetchval(
            "INSERT INTO user_reminders(user_id,trigger_at,prompt) VALUES($1,now(),'Fixture') RETURNING id", owner
        )

    own, keep, other = await insert(uid), await insert(uid), await insert(uid + 1)
    if case == "delivered":
        await db_conn.execute("UPDATE user_reminders SET is_delivered = TRUE WHERE id = $1", own)
    if case == "started":
        claim = await journal.claim_reminder(own)
        assert await journal.start_attempt(claim["delivery_id"], uid, claim["owner_token"], 1)
    selected = {"own": own, "started": own, "missing": other + 1, "other": other, "delivered": own}[case]
    role = "reminder_receipt_" + uuid4().hex
    await db_conn.execute(f'CREATE ROLE "{role}" NOSUPERUSER NOBYPASSRLS NOLOGIN')
    try:
        await db_conn.execute(f'GRANT USAGE ON SCHEMA public TO "{role}"')
        await db_conn.execute(f'GRANT SELECT,DELETE ON user_reminders TO "{role}"')

        async def role_setup(conn):
            await conn.execute(f'SET ROLE "{role}"')

        async with asyncpg.create_pool(contract_database_url, min_size=1, max_size=1, setup=role_setup) as pool:
            assert not await pool.fetchval("SELECT rolsuper OR rolbypassrls FROM pg_roles WHERE rolname=current_user")
            monkeypatch.setattr(database.db_manager, "pool", pool)
            answers, edits = await click_reminder(uid, selected, keep)
            expected = [keep, other] if case in ("own", "started") else [own, keep, other]
            assert [r["id"] for r in await db_conn.fetch("SELECT id FROM user_reminders ORDER BY id")] == expected
            assert len(answers) == 1
            if case in ("own", "started"):
                assert ("удалено" if case == "own" else "отозвать нельзя") in answers[0]["text"]
                assert len(edits) == 1
                assert json.loads(edits[0]["reply_markup"])["inline_keyboard"] == [
                    [{"callback_data": f"reminder_cancel:{keep}", "text": "Cancel"}]
                ]
            else:
                assert answers[0]["show_alert"] == "true" and "удалено" not in answers[0]["text"]
                assert not edits
    finally:
        await db_conn.execute(f'DROP OWNED BY "{role}"')
        await db_conn.execute(f'DROP ROLE "{role}"')


async def pending_claim(conn, user_id=38179):
    await conn.execute("INSERT INTO public.users(user_id) VALUES($1)", user_id)
    source = await conn.fetchval(
        "INSERT INTO public.user_reminders(user_id,trigger_at,prompt) VALUES($1,now()-interval '1 hour','t') RETURNING id",
        user_id,
    )
    claim = await journal.claim_reminder(source)
    assert claim
    return source, user_id, claim["delivery_id"], claim["owner_token"]


async def wait_for_blocked_neighbor(pool, blocker_pid):
    async with asyncio.timeout(5), pool.acquire() as observer:
        while not await observer.fetchval(
            "SELECT EXISTS(SELECT FROM pg_stat_activity WHERE datname=current_database() AND $1=ANY(pg_blocking_pids(pid)))",
            blocker_pid,
        ):
            await asyncio.sleep(0.01)


@pytest.mark.parametrize("first", ["removal", "admission"])
@pytest.mark.parametrize("commit_first", [True, False], ids=["commit", "rollback"])
async def test_cancellation_and_old_worker_admission_have_one_order(contract_pool, db_conn, first, commit_first):
    source, user, delivery, token = await pending_claim(db_conn)
    pid = await db_conn.fetchval("SELECT pg_backend_pid()")
    tx = db_conn.transaction()
    await tx.start()
    if first == "removal":
        await db_conn.execute("DELETE FROM public.user_reminders WHERE id=$1 AND user_id=$2", source, user)
        waiting = asyncio.create_task(journal.start_attempt(delivery, user, token, 1))
    else:
        await db_conn.execute(
            """INSERT INTO public.scheduled_delivery_attempts(attempt_id,delivery_id,owner_token,sequence)
               VALUES($1,$2,$3,1)""",
            uuid4(),
            delivery,
            token,
        )
        waiting = asyncio.create_task(delete_reminder(source, user))
    try:
        await wait_for_blocked_neighbor(contract_pool, pid)
    finally:
        if commit_first:
            await tx.commit()
        else:
            await tx.rollback()
        result = await asyncio.wait_for(waiting, 5)
    if first == "removal":
        assert bool(result) is not commit_first
    else:
        assert result is (ReminderCancellation.ALREADY_STARTED if commit_first else ReminderCancellation.CANCELLED)
    assert (
        await db_conn.fetchval("SELECT COUNT(*) FROM public.scheduled_delivery_attempts WHERE delivery_id=$1", delivery)
    ) == (int(not commit_first) if first == "removal" else int(commit_first))


async def test_cancelling_safe_retry_does_not_admit_another_send(db_conn):
    source, user, delivery, token = await pending_claim(db_conn)
    attempt = await journal.start_attempt(delivery, user, token, 1)
    failed = DeliveryResult("failed", "known_no_effect", True)
    assert await journal.finish_attempt(attempt["attempt_id"], token, failed)
    claim = dict(await db_conn.fetchrow("SELECT * FROM public.scheduled_deliveries WHERE delivery_id=$1", delivery))
    assert await journal.finish_delivery(claim, failed)
    await db_conn.execute(
        "UPDATE public.scheduled_deliveries SET retry_at=now()-interval '1 minute' WHERE delivery_id=$1", delivery
    )
    retry = await journal.claim_reminder(source)
    assert retry and retry["attempt_sequence"] == 1
    assert await delete_reminder(source, user) is ReminderCancellation.ALREADY_STARTED
    assert await journal.start_attempt(delivery, user, retry["owner_token"], 2) is None
    assert (
        await db_conn.fetchval("SELECT count(*) FROM public.scheduled_delivery_attempts WHERE delivery_id=$1", delivery)
        == 1
    )


async def test_legacy_journal_backfill_respects_kind_owner_and_previous_attempts(db_conn):
    migration = Path("scripts/migrations/083_reminder_cancellation_receipts.sql").read_text(encoding="utf-8")
    await db_conn.execute("""DROP TRIGGER reminder_fence_attempt ON public.scheduled_delivery_attempts;
        DROP TRIGGER reminder_mark_attempt ON public.scheduled_delivery_attempts;
        DROP TRIGGER reminder_mark_possible_delivery ON public.scheduled_deliveries;
        ALTER TABLE public.user_reminders DROP COLUMN delivery_attempted;""")
    owner, other = 38181, 38182
    await db_conn.executemany("INSERT INTO public.users(user_id) VALUES($1)", [(owner,), (other,)])
    expectations = []
    for kind, journal_owner, state, outcome, expected in [
        ("reminder", owner, "started", "no_row", False),
        ("reminder", owner, "started", None, True),
        ("reminder", owner, "failed", "failed", True),
        ("reminder", owner, "unknown_delivery", "no_row", True),
        ("reminder", owner, "sent", "no_row", True),
        ("brief", owner, "unknown_delivery", "no_row", False),
        ("reminder", other, "started", None, False),
    ]:
        source = await db_conn.fetchval(
            "INSERT INTO public.user_reminders(user_id,trigger_at,prompt) VALUES($1,now(),'t') RETURNING id", owner
        )
        delivery, token = uuid4(), uuid4()
        await db_conn.execute(
            """INSERT INTO public.scheduled_deliveries
               (delivery_id,kind,source_id,source_revision,slot_date,user_id,privacy_epoch,owner_token,state)
               VALUES($1,$2,$3,1,current_date,$4,0,$5,$6)""",
            delivery,
            kind,
            source,
            journal_owner,
            token,
            state,
        )
        if outcome != "no_row":
            await db_conn.execute(
                """INSERT INTO public.scheduled_delivery_attempts(attempt_id,delivery_id,owner_token,sequence,outcome)
                   VALUES($1,$2,$3,1,$4)""",
                uuid4(),
                delivery,
                token,
                outcome,
            )
        expectations.append((source, expected))
    for _ in range(2):
        async with db_conn.transaction():
            await db_conn.execute(migration)
        assert [
            tuple(row)
            for row in await db_conn.fetch(
                "SELECT id,delivery_attempted FROM public.user_reminders WHERE user_id=$1 ORDER BY id", owner
            )
        ] == expectations


async def test_quarantine_without_attempt_row_is_not_claimed_as_pre_dispatch(db_conn):
    source, user, delivery, token = await pending_claim(db_conn)
    claim = dict(await db_conn.fetchrow("SELECT * FROM public.scheduled_deliveries WHERE delivery_id=$1", delivery))
    assert await journal.finish_delivery(claim, DeliveryResult("unknown_delivery", "receipt_lost"))
    assert await delete_reminder(source, user) is ReminderCancellation.ALREADY_STARTED
    assert await journal.start_attempt(delivery, user, token, 1) is None


@pytest.mark.parametrize("already_in_transport", [False, True])
async def test_full_telegram_attempt_reports_only_what_the_cancel_button_can_guarantee(
    db_conn, click_reminder, already_in_transport
):
    source, user, delivery, _ = await pending_claim(db_conn)
    claim = dict(await db_conn.fetchrow("SELECT * FROM public.scheduled_deliveries WHERE delivery_id=$1", delivery))
    entered, release = asyncio.Event(), asyncio.Event()
    sent = []

    async def telegram_wire(request):
        method = request.url.path.rsplit("/", 1)[-1]
        if method == "getMe":
            data = {"id": 1, "first_name": "Fixture", "is_bot": True, "username": "fixture_bot"}
        else:
            assert method == "sendMessage"
            fields = dict(parse_qsl(request.content.decode()))
            entered.set()
            await release.wait()
            sent.append(fields)
            data = {"message_id": 91, "date": 1, "chat": {"id": user, "type": "private"}, "text": fields["text"]}
        return httpx.Response(200, json={"ok": True, "result": data})

    async def send(owner):
        await owner.send_message(chat_id=user, text="local reminder")

    request = HTTPXRequest(httpx_kwargs={"transport": httpx.MockTransport(telegram_wire)})
    async with Bot("123:fixture", request=request) as bot:
        worker = None
        if already_in_transport:
            worker = asyncio.create_task(run_scheduled_delivery(claim, bot, send))
        try:
            if worker is not None:
                await asyncio.wait_for(entered.wait(), 3)
            answers, edits = await click_reminder(user, source, source + 1)
        finally:
            release.set()
            if worker is not None:
                await asyncio.wait_for(worker, 3)
        if worker is None:
            await asyncio.wait_for(run_scheduled_delivery(claim, bot, send), 3)
    assert len(answers) == len(edits) == 1
    assert ("отозвать нельзя" if already_in_transport else "удалено") in answers[0]["text"]
    assert [x["text"] for x in sent] == (["local reminder"] if already_in_transport else [])
    assert await db_conn.fetchval("SELECT count(*) FROM public.user_reminders WHERE id=$1", source) == 0


async def test_duplicate_transport_id_does_not_mark_an_unattempted_source(db_conn):
    source1, user1, delivery1, token1 = await pending_claim(db_conn, 38187)
    source2, user2, delivery2, token2 = await pending_claim(db_conn, 38188)
    first = await journal.start_attempt(delivery1, user1, token1, 1)
    assert first
    repeat = await db_conn.fetchval(
        """INSERT INTO public.scheduled_delivery_attempts(attempt_id,delivery_id,owner_token,sequence)
           VALUES($1,$2,$3,1) ON CONFLICT DO NOTHING RETURNING attempt_id""",
        first["attempt_id"],
        delivery2,
        token2,
    )
    assert repeat is None
    assert await delete_reminder(source2, user2) is ReminderCancellation.CANCELLED
    assert await delete_reminder(source1, user1) is ReminderCancellation.ALREADY_STARTED


async def test_worker_recovery_preserves_started_marker_without_new_attempts(db_conn):
    source, user, delivery, token = await pending_claim(db_conn)
    first = await journal.start_attempt(delivery, user, token, 1)
    assert first
    await db_conn.execute(
        "UPDATE public.scheduled_deliveries SET expires_at=now()-interval '1 minute' WHERE delivery_id=$1", delivery
    )
    await journal.recover_abandoned()
    assert (
        await db_conn.fetchval(
            "SELECT outcome FROM public.scheduled_delivery_attempts WHERE attempt_id=$1", first["attempt_id"]
        )
        == "unknown_delivery"
    )
    assert await delete_reminder(source, user) is ReminderCancellation.ALREADY_STARTED
    assert await journal.start_attempt(delivery, user, token, 2) is None
