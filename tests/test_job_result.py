import asyncio
from uuid import UUID, uuid4

from pytest import MonkeyPatch, mark, raises

from haiway import (
    JobCancelledException,
    JobDecodeFailure,
    JobException,
    JobMissingException,
    Jobs,
    JobsMissing,
    JobsStore,
    State,
)
from haiway.context.jobs import InMemoryJobsStore, Job
from haiway.context.jobs import memory as memory_module
from haiway.context.jobs import runtime as runtime_module
from haiway.context.jobs.registration import JobsRegistry
from haiway.context.jobs.types import (
    JobQuery,
    JobSpawn,
)
from haiway.types import Missing
from haiway.utils.pagination import Pagination
from tests.job_helpers import Output, Request, settled_result


@Jobs.register(name="result_double")
async def double(request: Request) -> Output:
    return Output(n=request.n * 2)


@Jobs.register(name="result_failing")
async def failing(request: Request) -> Output:
    raise KeyError("secret")


gates: list[asyncio.Event] = []
entries: list[asyncio.Event] = []


@Jobs.register(name="result_gated")
async def gated(request: Request) -> Output:
    entries[-1].set()
    await gates[-1].wait()
    return Output(n=request.n)


@mark.asyncio
async def test_result_of_a_finished_job_is_decoded() -> None:
    async with Jobs.scope(store=InMemoryJobsStore()):
        job: Job[Output] = await Jobs.spawn(double, Request(n=4))
        result: Output = await settled_result(job, timeout=5)

    assert result == Output(n=8)


@mark.asyncio
async def test_result_of_a_failed_job_raises_with_the_exception_type_only() -> None:
    async with Jobs.scope(store=InMemoryJobsStore()):
        job: Job[Output] = await Jobs.spawn(failing, Request())
        with raises(JobException) as raised:
            await settled_result(job, timeout=5)

    assert raised.value.identifier == job.identifier
    assert raised.value.name == "result_failing"
    assert raised.value.detail == "KeyError"
    assert "secret" not in str(raised.value)


@mark.asyncio
async def test_result_of_a_pending_job_is_missing_without_waiting() -> None:
    gate: asyncio.Event = asyncio.Event()
    gates.append(gate)
    entered: asyncio.Event = asyncio.Event()
    entries.append(entered)
    async with Jobs.scope(store=InMemoryJobsStore()):
        job: Job[Output] = await Jobs.spawn(gated, Request(n=3))

        assert await job.result() is Missing  # pending, then running
        await asyncio.wait_for(entered.wait(), 5)  # running now
        assert await job.result() is Missing

        gate.set()
        result: Output = await settled_result(job, timeout=5)

    assert result == Output(n=3)


@mark.asyncio
async def test_result_released_by_another_runtime_is_polled() -> None:
    gate: asyncio.Event = asyncio.Event()
    gates.append(gate)
    entries.append(asyncio.Event())
    store: JobsStore = InMemoryJobsStore()
    async with Jobs.scope(store=store, concurrency_limit=1):
        # the only worker of the waiting runtime is held, the other runtime runs the job
        await Jobs.spawn(gated, Request())
        async with store.open() as session:
            while not (
                await session.query(
                    JobQuery(statuses={"claimed"}, pagination=Pagination.of(limit=1))
                )
            ).items:
                await asyncio.sleep(0.01)

            identifier: UUID = await session.record(
                JobSpawn(name="result_double", argument=Request(n=5).to_json())
            )

        handle = await Jobs.handle(identifier)
        assert isinstance(handle, Job)
        async with Jobs.scope(store=store):
            result: Output = await settled_result(handle.typed(double), timeout=5)
            gate.set()

    assert result == Output(n=10)


@mark.asyncio
async def test_result_of_a_job_not_registered_here_raises() -> None:
    store: JobsStore = InMemoryJobsStore()
    async with Jobs.scope(store=store):
        async with store.open() as session:
            identifier: UUID = await session.record(
                JobSpawn(name="result_double", argument=Request(n=1).to_json())
            )

        handle = await Jobs.handle(identifier)
        assert isinstance(handle, Job)
        await settled_result(handle, timeout=5)  # registered: decoded

        renamed = handle.updating(name="result_elsewhere")
        with raises(RuntimeError, match="unregistered"):
            await settled_result(renamed, timeout=5)


class Reshaped(State):
    n: int
    label: str


@mark.asyncio
async def test_result_which_does_not_decode_raises_decode_failure() -> None:
    store: JobsStore = InMemoryJobsStore()
    async with Jobs.scope(store=store):
        job: Job[Output] = await Jobs.spawn(double, Request(n=1))
        await settled_result(job, timeout=5)
        # as if the result type changed since the job finished
        job_function = JobsRegistry.job("result_double")
        original = job_function._result  # pyright: ignore[reportPrivateUsage]
        job_function._result = Reshaped  # pyright: ignore[reportPrivateUsage, reportAttributeAccessIssue]
        try:
            with raises(JobDecodeFailure, match=str(job.identifier)) as raised:
                await settled_result(job, timeout=5)

        finally:
            job_function._result = original  # pyright: ignore[reportPrivateUsage]

    assert raised.value.__cause__ is not None


@mark.asyncio
async def test_result_of_a_job_the_store_does_not_hold_raises() -> None:
    store: JobsStore = InMemoryJobsStore()
    async with Jobs.scope(store=store):
        job: Job[Output] = await Jobs.spawn(double, Request(n=1))
        await settled_result(job, timeout=5)
        unknown: Job[Output] = job.updating(identifier=uuid4())

        with raises(JobMissingException) as raised:
            await unknown.result()

    assert raised.value.identifier == unknown.identifier
    assert raised.value.name == "result_double"
    assert str(unknown.identifier) in str(raised.value)


@mark.asyncio
async def test_result_of_a_job_the_store_pruned_raises() -> None:
    async with Jobs.scope(store=InMemoryJobsStore(), concurrency_limit=0):
        job: Job[Output] = await Jobs.spawn(double, Request(n=1))
        assert await job.result() is Missing  # pending
        await Jobs.cancel(job.identifier)
        for _ in range(256):  # the 257th settled job evicts the first one
            other: Job[Output] = await Jobs.spawn(double, Request())
            await Jobs.cancel(other.identifier)

        with raises(JobMissingException):
            await job.result()


@mark.asyncio
async def test_every_claim_of_a_runtime_has_a_runner_of_its_own() -> None:
    @Jobs.register(name="result_retried_twice", retry_limit=2, retry_delay=0.0)
    async def retried(request: Request) -> Output:
        raise ValueError("retried")

    async with Jobs.scope(store=InMemoryJobsStore(), concurrency_limit=1):
        job: Job[Output] = await Jobs.spawn(retried, Request())
        with raises(JobException):
            await settled_result(job, timeout=5)

        listed = await Jobs.query(pagination=Pagination.of(limit=1))

    runners = [attempt.runner for attempt in listed.items[0].attempts]
    assert len(runners) == 3
    assert len(set(runners)) == 3


@mark.asyncio
async def test_spawn_only_runtime_never_claims_and_another_runtime_runs_its_jobs() -> None:
    store: JobsStore = InMemoryJobsStore()
    async with Jobs.scope(store=store, concurrency_limit=0):
        job: Job[Output] = await Jobs.spawn(double, Request(n=2))
        await asyncio.sleep(0.1)
        listed = await Jobs.query(pagination=Pagination.of(limit=1))
        assert listed.items[0].attempts == ()  # nothing claimed it

        async with Jobs.scope(store=store):
            result: Output = await settled_result(job, timeout=5)

    assert result == Output(n=4)


@mark.asyncio
async def test_wait_returns_the_result_of_a_job_settled_by_another_runtime() -> None:
    gate: asyncio.Event = asyncio.Event()
    gates.append(gate)
    entries.append(asyncio.Event())
    store: JobsStore = InMemoryJobsStore()
    async with Jobs.scope(store=store, concurrency_limit=1):
        # the only worker of the waiting runtime is held, the other runtime runs the job
        await Jobs.spawn(gated, Request())
        async with store.open() as session:
            while not (
                await session.query(
                    JobQuery(statuses={"claimed"}, pagination=Pagination.of(limit=1))
                )
            ).items:
                await asyncio.sleep(0.01)

            identifier: UUID = await session.record(
                JobSpawn(name="result_double", argument=Request(n=6).to_json())
            )

        handle = await Jobs.handle(identifier)
        assert isinstance(handle, Job)
        async with Jobs.scope(store=store):
            result: Output = await asyncio.wait_for(handle.typed(double).wait(), 5)
            gate.set()

    assert result == Output(n=12)


@mark.asyncio
async def test_wait_returns_at_once_for_a_settled_job() -> None:
    async with Jobs.scope(store=InMemoryJobsStore()):
        job: Job[Output] = await Jobs.spawn(double, Request(n=2))
        await settled_result(job, timeout=5)

        result: Output = await asyncio.wait_for(job.wait(), 0.5)

    assert result == Output(n=4)


@mark.asyncio
async def test_wait_returns_as_soon_as_the_job_settles() -> None:
    gate: asyncio.Event = asyncio.Event()
    gates.append(gate)
    entered: asyncio.Event = asyncio.Event()
    entries.append(entered)
    async with Jobs.scope(store=InMemoryJobsStore()):
        job: Job[Output] = await Jobs.spawn(gated, Request(n=7))
        await asyncio.wait_for(entered.wait(), 5)
        waiting: asyncio.Task[Output] = asyncio.create_task(job.wait())
        await asyncio.sleep(0.05)
        assert not waiting.done()

        gate.set()
        # woken by the settling, not by a read made after a while
        result: Output = await asyncio.wait_for(waiting, 0.1)

    assert result == Output(n=7)


@mark.asyncio
async def test_wait_raises_for_a_failed_job() -> None:
    async with Jobs.scope(store=InMemoryJobsStore()):
        job: Job[Output] = await Jobs.spawn(failing, Request())
        with raises(JobException) as raised:
            await asyncio.wait_for(job.wait(), 5)

    assert raised.value.detail == "KeyError"


@mark.asyncio
async def test_wait_raises_for_a_job_cancelled_while_it_waits() -> None:
    gate: asyncio.Event = asyncio.Event()
    gates.append(gate)
    entered: asyncio.Event = asyncio.Event()
    entries.append(entered)
    async with Jobs.scope(store=InMemoryJobsStore()):
        job: Job[Output] = await Jobs.spawn(gated, Request(n=1))
        await asyncio.wait_for(entered.wait(), 5)
        waiting: asyncio.Task[Output] = asyncio.create_task(job.wait())
        await asyncio.sleep(0.01)
        await Jobs.cancel(job.identifier)

        with raises(JobCancelledException):
            await asyncio.wait_for(waiting, 0.1)

        gate.set()


@mark.asyncio
async def test_wait_raises_for_a_job_the_store_does_not_hold() -> None:
    async with Jobs.scope(store=InMemoryJobsStore()):
        job: Job[Output] = await Jobs.spawn(double, Request(n=1))
        await settled_result(job, timeout=5)
        unknown: Job[Output] = job.updating(identifier=uuid4())

        with raises(JobMissingException):
            await asyncio.wait_for(unknown.wait(), 0.5)


@mark.asyncio
async def test_wait_reads_again_after_a_while_and_raises_for_a_job_removed_meanwhile(
    monkeypatch: MonkeyPatch,
) -> None:
    monkeypatch.setattr(runtime_module, "STORE_WAIT_MAX", 0.05)
    jobs = memory_module._InMemoryJobs()
    async with Jobs.scope(store=JobsStore(opening=jobs.open), concurrency_limit=0):
        job: Job[Output] = await Jobs.spawn(double, Request(n=1))
        waiting: asyncio.Task[Output] = asyncio.create_task(job.wait())
        await asyncio.sleep(0.01)
        # removed while pending, which the in-memory store never does and never wakes a wait on
        del jobs._jobs[job.identifier]

        with raises(JobMissingException):
            await asyncio.wait_for(waiting, 1)


@mark.asyncio
async def test_wait_bounded_by_a_timeout_leaves_the_job_pending() -> None:
    gate: asyncio.Event = asyncio.Event()
    gates.append(gate)
    entered: asyncio.Event = asyncio.Event()
    entries.append(entered)
    async with Jobs.scope(store=InMemoryJobsStore()):
        job: Job[Output] = await Jobs.spawn(gated, Request(n=9))
        await asyncio.wait_for(entered.wait(), 5)

        with raises(TimeoutError):
            async with asyncio.timeout(0.1):
                await job.wait()

        assert await job.result() is Missing  # not affected by the cancelled wait
        gate.set()
        result: Output = await asyncio.wait_for(job.wait(), 5)

    assert result == Output(n=9)


@mark.asyncio
async def test_wait_outliving_its_scope_raises_jobs_missing_at_once() -> None:
    async with Jobs.scope(store=InMemoryJobsStore(), concurrency_limit=0):
        job: Job[Output] = await Jobs.spawn(double, Request(n=1))  # never claimed
        waiting: asyncio.Task[Output] = asyncio.create_task(job.wait())
        await asyncio.sleep(0.05)
        assert not waiting.done()

    with raises(JobsMissing):
        await asyncio.wait_for(waiting, 1)
