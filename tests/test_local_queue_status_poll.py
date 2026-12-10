"""Public local status polls must obey all queue deadlines without repeated registry scans."""

import asyncio

import pytest

from app.queue_contracts import JobOutcome, JobResult, JobState, QueueConflict, QueuePolicy
from app.queue_runtime import TaskQueue
from app.queue_store import (
    METADATA_RETENTION,
    OWNER_LEASE_SECONDS,
    RETRY_PAYLOAD_RETENTION,
    JobEnvelope,
    MemoryQueueStore,
)


class CountingJobs(dict):
    scans = 0

    def items(self):
        self.scans += 1
        return super().items()

    def values(self):
        self.scans += 1
        return super().values()


@pytest.fixture
def local():
    clock = [1000.0]
    store = MemoryQueueStore(clock=lambda: clock[0])
    store.jobs = CountingJobs()
    return clock, store, TaskQueue(store=store, clock=lambda: clock[0])


async def submit(store, name, *, delay=0, effectful=False, policy=QueuePolicy(), user=0):
    return await store.admit(
        JobEnvelope(name, "health", "maintenance", user, "{}", name, delay_seconds=delay, effectful=effectful), policy
    )


async def poll(queue, name="observer"):
    for _ in range(3):
        state = await queue.read_job(name)
    return state


async def test_unchanged_status_reuses_the_sweep_but_deadlines_still_apply_to_other_jobs(local):
    clock, store, queue = local
    await submit(store, "delayed", delay=2)
    await poll(queue)
    scans = store.jobs.scans
    clock[0] += 1.99
    assert await poll(queue) is None
    assert store.jobs.scans == scans
    before = await store.read_job_by_operation(0, "delayed")
    assert before.state is JobState.DELAYED
    clock[0] = 1002.0
    await queue.read_job("observer")
    after = await store.read_job_by_operation(0, "delayed")
    assert (after.state, after.revision) == (JobState.QUEUED, before.revision + 1)


@pytest.mark.parametrize("effectful,expected", [(True, JobState.UNKNOWN_DELIVERY), (False, JobState.QUEUED)])
async def test_new_claim_and_heartbeat_replace_a_warm_idle_read_deadline(local, effectful, expected):
    clock, store, queue = local
    await poll(queue)
    await submit(store, "active", effectful=effectful)
    claim = await store.claim("maintenance", "a")
    assert (await poll(queue, "active")).state is JobState.RUNNING
    clock[0] += 45
    await store.heartbeat("active", "a", claim.snapshot.revision)
    clock[0] += OWNER_LEASE_SECONDS - 0.01
    assert (await poll(queue, "active")).state is JobState.RUNNING
    clock[0] = 1000 + 45 + OWNER_LEASE_SECONDS
    await queue.read_job("other")
    assert (await store.read_job_by_operation(0, "active")).state is expected
    with pytest.raises(QueueConflict):
        await store.heartbeat("active", "a", claim.snapshot.revision)


async def test_retained_retry_payload_and_job_metadata_disappear_at_separate_deadlines(local):
    clock, store, queue = local
    await submit(store, "failed", policy=QueuePolicy(max_attempts=1))
    claim = await store.claim("maintenance", "owner")
    await store.finish("failed", "owner", claim.snapshot.revision, JobResult(JobOutcome.RETRYABLE_FAILURE))
    assert (await poll(queue, "failed")).retry_payload_available
    clock[0] += RETRY_PAYLOAD_RETENTION
    expired_payload = await poll(queue, "failed")
    assert expired_payload.state is JobState.FAILED and not expired_payload.retry_eligible
    assert "failed" not in store.payloads
    scans = store.jobs.scans
    await poll(queue, "failed")
    assert store.jobs.scans == scans
    clock[0] = 1000 + METADATA_RETENTION
    assert await queue.read_job("failed") is None
    assert await store.read_job_by_operation(0, "failed") is None


async def test_operator_command_expiry_is_respected_after_an_empty_queue_was_polled(local):
    clock, store, queue = local
    await poll(queue)
    await store.set_lane_state(
        "maintenance", expected_revision=0, admission_paused=True, claim_paused=False, actor="admin", operation_id="key"
    )
    clock[0] += METADATA_RETENTION - 1
    await poll(queue)
    with pytest.raises(QueueConflict, match="operation_id_conflict"):
        await store.set_lane_state(
            "maintenance",
            expected_revision=1,
            admission_paused=False,
            claim_paused=False,
            actor="admin",
            operation_id="key",
        )
    clock[0] += 1
    await queue.read_job("observer")
    state = await store.set_lane_state(
        "maintenance",
        expected_revision=1,
        admission_paused=False,
        claim_paused=False,
        actor="admin",
        operation_id="key",
    )
    assert state.revision == 2 and not state.admission_paused


@pytest.mark.parametrize("owner_first", [False, True])
async def test_poll_and_owner_contending_at_exact_deadline_observe_one_terminal_transition(local, owner_first):
    clock, store, queue = local
    await submit(store, "effect", effectful=True)
    owned = await store.claim("maintenance", "worker")
    await poll(queue, "effect")
    clock[0] += OWNER_LEASE_SECONDS

    async def heartbeat():
        with pytest.raises(QueueConflict, match="owner_or_revision_conflict"):
            await store.heartbeat("effect", "worker", owned.snapshot.revision)

    observers = [queue.read_job("effect"), heartbeat()]
    if owner_first:
        observers.reverse()
    results = await asyncio.gather(*observers)
    found = next(item for item in results if item is not None)
    assert (found.state, found.revision) == (JobState.UNKNOWN_DELIVERY, owned.snapshot.revision + 1)
    assert (await store.stats("maintenance"))["unknown_delivery"] == 1
    assert not store.payloads


async def test_due_cleanup_without_poll_does_not_walk_history_twice(local):
    clock, store, queue = local
    await submit(store, "delayed", delay=1)
    before = store.jobs.scans
    clock[0] += 1
    await store.sweep()
    assert store.jobs.scans == before + 1
    first = await queue.read_job("delayed")
    assert first.state is JobState.QUEUED
    after_first = store.jobs.scans
    assert after_first == before + 2
    assert await queue.read_job("delayed") == first
    assert store.jobs.scans == after_first


async def test_interrupted_due_scan_does_not_publish_a_future_poll_bound(local):
    clock, store, _ = local
    await submit(store, "delay", delay=1)
    clock[0] += 1

    class Interrupted(dict):
        first = True

        def items(self):
            if self.first:
                self.first = False
                raise MemoryError("temporary allocation failure")
            return super().items()

    store.jobs = Interrupted(store.jobs)
    with pytest.raises(MemoryError):
        await store.read_job("delay")
    assert (await store.read_job("delay")).state is JobState.QUEUED
