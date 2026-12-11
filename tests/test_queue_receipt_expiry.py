from math import inf, nextafter

import pytest

from app.queue_contracts import JobState, QueueConflict, QueuePolicy
from app.queue_runtime import TaskQueue
from app.queue_store import METADATA_RETENTION, JobEnvelope, MemoryQueueStore


async def test_lane_receipt_ttl_without_unrelated_sweep_is_actor_scoped():
    t = [1000.0]
    s = MemoryQueueStore(clock=lambda: t[0])
    q = TaskQueue(store=s, clock=s.clock)

    async def write(actor, revision, paused):
        return await q.set_lane_state(
            "maintenance",
            expected_revision=revision,
            admission_paused=paused,
            claim_paused=False,
            actor=actor,
            operation_id="shared",
        )

    assert (await write("one", 0, True)).revision == 1
    assert (await write("two", 1, False)).revision == 2
    t[0] = nextafter(1000.0 + METADATA_RETENTION, -inf)
    with pytest.raises(QueueConflict, match="operation_id_conflict"):
        await write("one", 2, True)
    assert (await s.read_lane("maintenance")).revision == 2
    t[0] = 1000.0 + METADATA_RETENTION
    assert (await write("one", 2, True)).revision == 3
    assert (await s.read_lane("daily")).revision == 0


async def test_cancel_receipt_outliving_its_job_never_confirms_missing_or_replacement():
    t = [1000.0]
    s = MemoryQueueStore(clock=lambda: t[0])
    q = TaskQueue(store=s, clock=s.clock)
    target = JobEnvelope("original", "kind", "maintenance", 81, "{}", "stable-request")
    assert (await s.admit(target, QueuePolicy())).task_id == target.task_id
    ended = await q.request_cancel("original", expected_revision=1, actor="admin", operation_id="first")
    assert ended.state is JobState.CANCELLED
    t[0] += METADATA_RETENTION - 1
    receipt = {"expected_revision": ended.revision, "actor": "admin", "operation_id": "late"}
    assert (await q.request_cancel("original", **receipt)) == ended
    assert (await q.request_cancel("original", **receipt)) == ended
    t[0] += 1
    with pytest.raises(QueueConflict, match="revision_conflict"):
        await q.request_cancel("original", **receipt)
    assert await q.read_job("original") is None
    assert (await s.admit(target, QueuePolicy())).task_id == target.task_id
    claim = await s.claim("maintenance", "replacement-owner")
    replacement = claim.snapshot
    assert replacement.revision == ended.revision and replacement.state is JobState.RUNNING
    with pytest.raises(QueueConflict, match="revision_conflict"):
        await q.request_cancel("original", **receipt)
    assert await q.read_job("original") == replacement
    assert await s.load_payload("original", "replacement-owner") == "{}"
    await s.erase_user(81)
    assert not s.operations
