"""Public local status polls must obey all queue deadlines without repeated registry scans."""

import asyncio

import pytest

from app.queue_contracts import AdmissionState, JobOutcome, JobResult, JobState, QueueConflict, QueuePolicy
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


async def test_full_lane_checks_replays_without_parsing_unadmitted_payloads(local, monkeypatch):
    from app import queue_store

    _, store, _ = local
    policy = QueuePolicy(max_jobs=1)
    assert (await submit(store, "original", policy=policy)).state is AdmissionState.ACCEPTED
    calls = []
    fingerprint = queue_store._fingerprint

    def counted(job):
        calls.append(job.task_id)
        return fingerprint(job)

    monkeypatch.setattr(queue_store, "_fingerprint", counted)
    assert (await submit(store, "new", policy=policy)).reason_code == "job_capacity"
    assert (await submit(store, "original", policy=policy)).state is AdmissionState.EXISTING
    assert (await submit(store, "original", policy=policy, delay=1)).reason_code == "idempotency_conflict"
    assert calls == ["original", "original"]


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


async def test_one_tracked_deadline_is_cleaned_without_polling_or_scanning_unrelated_jobs(local):
    clock, store, queue = local
    await submit(store, "delayed", delay=1)
    before = store.jobs.scans
    clock[0] += 1
    await store.sweep()
    assert store.jobs.scans == before
    first = await queue.read_job("delayed")
    assert first.state is JobState.QUEUED
    after_first = store.jobs.scans
    assert after_first == before
    assert await queue.read_job("delayed") == first
    assert store.jobs.scans == after_first


async def test_interrupted_due_transition_is_retried_on_next_poll(local):
    clock, store, _ = local
    await submit(store, "delay", delay=1)
    clock[0] += 1

    class Interrupted(dict):
        first = True

        def get(self, key, default=None):
            if self.first and key == "delay":
                self.first = False
                raise MemoryError("temporary allocation failure")
            return super().get(key, default)

    store.jobs = Interrupted(store.jobs)
    with pytest.raises(MemoryError):
        await store.read_job("delay")
    assert (await store.read_job("delay")).state is JobState.QUEUED


async def test_single_ready_transition_ignores_retained_records_and_command_identities(local):
    clock, store, queue = local
    for number in range(96):
        name = f"done-{number}"
        await submit(store, name)
        await queue.request_cancel(name, expected_revision=1, actor="operator", operation_id=name)
    await submit(store, "due", delay=1)
    await queue.read_job("done-0")
    store.identities = CountingJobs(store.identities)
    store.operations = CountingJobs(store.operations)
    scans = store.jobs.scans
    clock[0] += 1
    assert (await queue.read_job("done-0")).state is JobState.CANCELLED
    assert (await store.read_job_by_operation(0, "due")).state is JobState.QUEUED
    assert store.jobs.scans == scans
    assert store.identities.scans == store.operations.scans == 0


async def test_renewal_does_not_grow_frontier_or_retain_erased_identity(local):
    clock, store, queue = local
    await submit(store, "erase-sensitive-id", user=91)
    claim = await store.claim("maintenance", "renew")
    for _ in range(300):
        clock[0] += 0.04
        await store.heartbeat("erase-sensitive-id", "renew", claim.snapshot.revision)
    assert len(store._pending) <= 32
    await queue.request_cancel(
        "erase-sensitive-id", expected_revision=claim.snapshot.revision, actor="person", operation_id="op"
    )
    await store.erase_user(91)
    assert not store.jobs and not store.identities and not store.operations
    assert not store._pending
    clock[0] += METADATA_RETENTION
    assert await queue.read_job("erase-sensitive-id") is None


@pytest.mark.parametrize("count", [5, 65])
async def test_simultaneous_readiness_preserves_priority_and_fifo_and_does_not_repeat(local, count):
    clock, store, queue = local
    inputs = [(f"room-{count - i:03}", 1 + i % 3) for i in range(count)]
    for name, priority in inputs:
        envelope = JobEnvelope(name, "health", "maintenance", 7, "{}", name, delay_seconds=2, priority=priority)
        assert (await store.admit(envelope, QueuePolicy(max_jobs=count))).task_id == name
    full = JobEnvelope("one-too-many", "health", "maintenance", 7, "{}", "one-too-many")
    assert (await store.admit(full, QueuePolicy(max_jobs=count))).reason_code == "job_capacity"
    assert await store.read_job_by_operation(7, "one-too-many") is None

    clock[0] += 2
    await queue.read_job("unrelated")
    for name, _ in inputs:
        state = await store.read_job_by_operation(7, name)
        assert (state.state, state.revision) == (JobState.QUEUED, 2)
        assert await store.read_job_by_operation(8, name) is None
    for name, _ in sorted(inputs, key=lambda item: -item[1]):
        claim = await store.claim("maintenance", "worker")
        assert (claim.snapshot.task_id, claim.snapshot.revision) == (name, 3)
        with pytest.raises(QueueConflict, match="owner_or_revision_conflict"):
            await store.finish(name, "other", 3, JobResult(JobOutcome.SUCCEEDED))
        assert await store.load_payload(name, "worker") == "{}"
        result = await store.finish(name, "worker", 3, JobResult(JobOutcome.SUCCEEDED))
        assert (result.state, result.revision) == (JobState.SUCCEEDED, 4)
        assert await store.finish(name, "worker", 3, JobResult(JobOutcome.SUCCEEDED)) == result
    assert await store.claim("maintenance", "worker") is None
    assert (await store.admit(full, QueuePolicy(max_jobs=count))).task_id == "one-too-many"


@pytest.mark.parametrize("interrupt_after", [0, 17])
async def test_failed_dense_cleanup_can_resume_without_applying_a_transition_twice(local, interrupt_after):
    clock, store, queue = local
    for i in range(48):
        await submit(store, f"dense-{i}", delay=1)
    clock[0] += 1

    class Interrupted(CountingJobs):
        first = True

        def items(self):
            entries = super().items()
            if not self.first:
                return entries
            self.first = False

            def interrupted():
                for i, entry in enumerate(entries):
                    if i == interrupt_after:
                        raise MemoryError("interrupted full scan")
                    yield entry

            return interrupted()

    store.jobs = Interrupted(store.jobs)
    with pytest.raises(MemoryError):
        await queue.read_job("observer")
    assert await queue.read_job("observer") is None
    for i in range(48):
        record = await store.read_job_by_operation(0, f"dense-{i}")
        assert (record.state, record.revision) == (JobState.QUEUED, 2)


@pytest.mark.parametrize("filled,fail_deadline", [(False, False), (True, False), (True, True)])
async def test_failed_early_lease_registration_must_rescan_canonical_state(local, monkeypatch, filled, fail_deadline):
    clock, store, queue = local
    if filled:
        for i in range(48):
            await store.admit(
                JobEnvelope(f"wait-{i}", "health", "maintenance", 7, "{}", f"w{i}", priority=1), QueuePolicy()
            )
    target = "urgent"
    await store.admit(
        JobEnvelope(target, "health", "maintenance", 7, "{}", target, effectful=False, priority=4), QueuePolicy()
    )
    item = (2, target)
    assert (item in store._pending) != filled
    if fail_deadline:
        before = store._job_deadline

        def interrupted_job_deadline(record):
            if record["task_id"] == target and record["state"] == "running":
                monkeypatch.setattr(store, "_job_deadline", before)
                raise MemoryError("calculating earlier lease deadline")
            return before(record)

        monkeypatch.setattr(store, "_job_deadline", interrupted_job_deadline)
    else:

        class Interrupted(dict):
            interrupted = False

            def __setitem__(self, key, value):
                if key == item and not self.interrupted:
                    self.interrupted = True
                    raise MemoryError("allocating earlier lease entry")
                return super().__setitem__(key, value)

        store._pending = Interrupted(store._pending)

    with pytest.raises(MemoryError):
        await store.claim("maintenance", "owner")
    attempt = await store.read_job_by_operation(7, target)
    assert (attempt.state, attempt.revision) == (JobState.RUNNING, 2)
    clock[0] += OWNER_LEASE_SECONDS
    await queue.read_job("observer")
    after = await store.read_job_by_operation(7, target)
    assert (after.state, after.revision) == (JobState.QUEUED, 3)
    with pytest.raises(QueueConflict, match="owner_or_revision_conflict"):
        await store.heartbeat(target, "owner", attempt.revision)


@pytest.mark.parametrize("table,write_first", [("jobs", True), ("payloads", False), ("payloads", True)])
@pytest.mark.parametrize("first_action", ["status", "sweep", "submit"])
async def test_interrupted_admission_publication_cannot_hide_expiry_or_capacity(
    local, table, write_first, first_action
):
    clock, store, queue = local
    key = "interrupted-admission"
    original = getattr(store, table)

    class Interrupted(dict):
        def __setitem__(self, item, value):
            if item != key:
                return super().__setitem__(item, value)
            if write_first:
                super().__setitem__(item, value)
            raise MemoryError("interrupted admission publication")

    setattr(store, table, Interrupted(original))
    policy = QueuePolicy(max_jobs=1, max_age_seconds=30)
    with pytest.raises(MemoryError, match="interrupted admission publication"):
        await store.admit(JobEnvelope(key, "health", "maintenance", 0, "x", key, effectful=False), policy)
    setattr(store, table, dict(getattr(store, table)))
    assert store.jobs[key]["state"] == "queued"
    assert await store.read_job_by_operation(0, key) is None
    clock[0] += 30
    new = JobEnvelope("fresh", "health", "maintenance", 0, "y", "fresh", effectful=False)
    if first_action == "submit":
        assert (await store.admit(new, policy)).state is AdmissionState.ACCEPTED
    elif first_action == "sweep":
        await store.sweep()
    else:
        assert (await queue.read_job(key)).state is JobState.EXPIRED
    assert store.jobs[key]["state"] == "expired" and key not in store.payloads
    if first_action != "submit":
        assert (await store.admit(new, policy)).state is AdmissionState.ACCEPTED
    assert (await store.stats("maintenance"))["nonterminal"] == 1
    assert (await store.claim("maintenance", "owner")).snapshot.task_id == "fresh"
