import asyncio
from uuid import UUID

from pytest import mark, raises

from haiway import JobException, Jobs, JobsStore
from haiway.context.jobs import InMemoryJobsStore, Job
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
