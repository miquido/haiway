import asyncio
from uuid import UUID, uuid4

from pytest import mark, raises

from haiway import JobDecodeFailure, JobException, Jobs, JobsStore, State
from haiway.context.jobs import InMemoryJobsStore, Job
from haiway.context.jobs.registration import JobsRegistry
from haiway.utils.pagination import Pagination
from tests.job_helpers import Output, Request


@Jobs.register(name="result_double")
async def double(request: Request) -> Output:
    return Output(n=request.n * 2)


@Jobs.register(name="result_failing")
async def failing(request: Request) -> Output:
    raise KeyError("secret")


gates: list[asyncio.Event] = []


@Jobs.register(name="result_gated")
async def gated(request: Request) -> Output:
    await gates[-1].wait()
    return Output(n=request.n)


@mark.asyncio
async def test_result_of_a_finished_job_is_decoded() -> None:
    async with Jobs.scope(store=InMemoryJobsStore()):
        job: Job[Output] = await Jobs.spawn(double, Request(n=4))
        result: Output = await asyncio.wait_for(job.result(), 5)

    assert result == Output(n=8)


@mark.asyncio
async def test_result_of_a_failed_job_raises_with_the_exception_type_only() -> None:
    async with Jobs.scope(store=InMemoryJobsStore()):
        job: Job[Output] = await Jobs.spawn(failing, Request())
        with raises(JobException) as raised:
            await asyncio.wait_for(job.result(), 5)

    assert raised.value.identifier == job.identifier
    assert raised.value.name == "result_failing"
    assert raised.value.detail == "KeyError"
    assert "secret" not in str(raised.value)


@mark.asyncio
async def test_result_waits_for_a_running_job_and_wakes_on_its_release() -> None:
    gate: asyncio.Event = asyncio.Event()
    gates.append(gate)
    async with Jobs.scope(store=InMemoryJobsStore()):
        job: Job[Output] = await Jobs.spawn(gated, Request(n=3))
        waiting: asyncio.Task[Output] = asyncio.create_task(job.result())
        await asyncio.sleep(0.3)  # long enough for the polls to back off
        assert not waiting.done()
        gate.set()
        started: float = asyncio.get_running_loop().time()
        result: Output = await asyncio.wait_for(waiting, 5)
        woken: float = asyncio.get_running_loop().time() - started

    assert result == Output(n=3)
    assert woken < 0.1  # woken by the release, not by the next poll


@mark.asyncio
async def test_result_released_by_another_runtime_is_polled() -> None:
    gate: asyncio.Event = asyncio.Event()
    gates.append(gate)
    store: JobsStore = InMemoryJobsStore()
    async with Jobs.scope(store=store, concurrency_limit=1) as waiting_runtime:
        # the only worker of the waiting runtime is held, the other runtime runs the job
        await Jobs.spawn(gated, Request())
        async with store.open() as session:
            while not (
                await session.query(statuses={"claimed"}, pagination=Pagination.of(limit=1))
            ).items:
                await asyncio.sleep(0.01)

            identifier: UUID = await session.record(
                name="result_double",
                argument=Request(n=5).to_json(),
            )

        handle = await waiting_runtime.handle(identifier)
        assert isinstance(handle, Job)
        async with Jobs.scope(store=store):
            result: Output = await asyncio.wait_for(handle.typed(double).result(), 5)
            gate.set()

    assert result == Output(n=10)


@mark.asyncio
async def test_cancelling_the_wait_leaves_the_job_running() -> None:
    gate: asyncio.Event = asyncio.Event()
    gates.append(gate)
    async with Jobs.scope(store=InMemoryJobsStore()):
        job: Job[Output] = await Jobs.spawn(gated, Request(n=7))
        with raises(TimeoutError):
            async with asyncio.timeout(0.05):
                await job.result()

        gate.set()
        result: Output = await asyncio.wait_for(job.result(), 5)

    assert result == Output(n=7)


@mark.asyncio
async def test_result_of_a_job_not_registered_here_raises() -> None:
    store: JobsStore = InMemoryJobsStore()
    async with Jobs.scope(store=store) as runtime:
        async with store.open() as session:
            identifier: UUID = await session.record(
                name="result_double",
                argument=Request(n=1).to_json(),
            )

        handle = await runtime.handle(identifier)
        assert isinstance(handle, Job)
        await asyncio.wait_for(handle.result(), 5)  # registered: decoded

        renamed = handle.updating(name="result_elsewhere")
        with raises(RuntimeError, match="unregistered"):
            await asyncio.wait_for(renamed.result(), 5)


class Reshaped(State):
    n: int
    label: str


@mark.asyncio
async def test_result_which_does_not_decode_raises_decode_failure() -> None:
    store: JobsStore = InMemoryJobsStore()
    async with Jobs.scope(store=store):
        job: Job[Output] = await Jobs.spawn(double, Request(n=1))
        await asyncio.wait_for(job.result(), 5)
        # as if the result type changed since the job finished
        job_function = JobsRegistry.job("result_double")
        original = job_function._result  # pyright: ignore[reportPrivateUsage]
        job_function._result = Reshaped  # pyright: ignore[reportPrivateUsage, reportAttributeAccessIssue]
        try:
            with raises(JobDecodeFailure, match=str(job.identifier)) as raised:
                await asyncio.wait_for(job.result(), 5)

        finally:
            job_function._result = original  # pyright: ignore[reportPrivateUsage]

    assert raised.value.__cause__ is not None


@mark.asyncio
async def test_result_of_a_job_the_store_does_not_hold_raises_lookup_error() -> None:
    store: JobsStore = InMemoryJobsStore()
    async with Jobs.scope(store=store):
        job: Job[Output] = await Jobs.spawn(double, Request(n=1))
        await asyncio.wait_for(job.result(), 5)
        unknown: Job[Output] = job.updating(identifier=uuid4())
        with raises(LookupError, match=str(unknown.identifier)):
            await asyncio.wait_for(unknown.result(), 5)


@mark.asyncio
async def test_concurrency_limit_below_zero_raises_before_opening_the_store() -> None:
    for limit in (-1, True):
        with raises(ValueError, match="concurrency_limit"):
            async with Jobs.scope(store=InMemoryJobsStore(), concurrency_limit=limit):
                pass


@mark.asyncio
async def test_every_claim_of_a_runtime_has_a_runner_of_its_own() -> None:
    @Jobs.register(name="result_retried_twice", retry_limit=2, retry_delay=0.0)
    async def retried(request: Request) -> Output:
        raise ValueError("retried")

    async with Jobs.scope(store=InMemoryJobsStore(), concurrency_limit=1):
        job: Job[Output] = await Jobs.spawn(retried, Request())
        with raises(JobException):
            await asyncio.wait_for(job.result(), 5)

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
            result: Output = await asyncio.wait_for(job.result(), 5)

    assert result == Output(n=4)
