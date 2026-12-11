"""Successive test servers own different loops; concurrent settings reads must still be serialized per server."""

import asyncio

import asyncpg
import pytest

from app.database import db_manager
from app.runtime_settings import models, store
from tests.integration.contracts.miniapp_runtime import bind_miniapp_runtime

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


async def test_each_app_loop_shares_a_real_store_with_its_catalog_but_not_the_previous_app(contract_database_url):
    async def active_app(patch):
        async with asyncpg.create_pool(contract_database_url, min_size=1, max_size=2) as pool:
            patch.setattr(db_manager, "pool", pool)
            entered, release, competing = asyncio.Event(), asyncio.Event(), asyncio.Event()
            reads = []
            db_read = store.RuntimeSettingsStore._read

            async def hold_first_read(runtime):
                reads.append(runtime)
                if len(reads) == 1:
                    entered.set()
                    await release.wait()
                return await db_read(runtime)

            patch.setattr(store.RuntimeSettingsStore, "_read", hold_first_read)

            async def read_catalog():
                competing.set()
                return await models.get_snapshot(force=True)

            async with asyncio.timeout(5):
                first = asyncio.create_task(store.get_snapshot(force=True))
                await entered.wait()
                second = asyncio.create_task(read_catalog())
                try:
                    await competing.wait()
                    queued = not second.done() and len(reads) == 1
                finally:
                    release.set()
                answers = await asyncio.gather(first, second)
            assert queued and len(reads) == 2 and reads[0] is reads[1]
            assert answers[0] == answers[1] and not answers[0].degraded
            return reads[0]

    def consecutive_apps():
        observed = []
        for _ in range(2):
            with pytest.MonkeyPatch.context() as patch:
                bind_miniapp_runtime(patch)
                observed.append(asyncio.run(active_app(patch)))
        assert observed[0] is not observed[1]

    await asyncio.to_thread(consecutive_apps)
