import asyncio
import logging
from uuid import uuid4

from pytest import LogCaptureFixture, mark, raises

from haiway import JobCancelledException, JobException
from haiway.context.jobs import Job, JobCancelled, Jobs, JobSummary
from haiway.context.jobs.memory import InMemoryJobsStore
from haiway.context.types import JobsMissing
from haiway.types import Missing
from haiway.utils.pagination import Pagination
from tests.job_helpers import Output, Request, wait_for


@Jobs.register(name="cancel_double")
async def double(request: Request) -> Output:
    return Output(n=request.n * 2)


async def _waiting_for(condition: asyncio.Event) -> None:
    await asyncio.wait_for(condition.wait(), timeout=5)


@mark.asyncio
async def test_cancel_settles_a_job_which_is_not_run_and_result_raises() -> None:
    # spawn-only runtime: nothing claims the job
    async with Jobs.scope(store=InMemoryJobsStore(), concurrency_limit=0):
        job: Job[Output] = await Jobs.spawn(double, Request(n=1))

        summary = await Jobs.cancel(job.identifier)

        assert isinstance(summary, JobSummary)
        assert summary.status == "cancelled"
        with raises(JobCancelledException) as caught:
            await job.result()

        assert caught.value.identifier == job.identifier
        assert caught.value.name == "cancel_double"
        assert not isinstance(caught.value, JobException)


@mark.asyncio
async def test_cancel_of_an_unknown_job_is_missing() -> None:
    async with Jobs.scope(store=InMemoryJobsStore(), concurrency_limit=0):
        assert await Jobs.cancel(uuid4()) is Missing


@mark.asyncio
async def test_handle_of_a_cancelled_job_is_returned() -> None:
    async with Jobs.scope(store=InMemoryJobsStore(), concurrency_limit=0):
        job: Job[Output] = await Jobs.spawn(double, Request())
        await Jobs.cancel(job.identifier)

        handle = await Jobs.handle(job.identifier)

        assert isinstance(handle, Job)
        assert handle.identifier == job.identifier
        with raises(JobCancelledException):
            await handle.result()


def test_cancelled_outcome_builds_its_exception() -> None:
    identifier = uuid4()

    exception = JobCancelled(name="x", identifier=identifier).exception()

    assert isinstance(exception, JobCancelledException)
    assert (exception.name, exception.identifier) == ("x", identifier)
    assert str(identifier) in str(exception)


@mark.asyncio
async def test_cancel_outside_of_a_scope_raises() -> None:
    with raises(JobsMissing):
        await Jobs.cancel(uuid4())

    with raises(JobsMissing):
        await Jobs.cancel_requested()

    with raises(JobsMissing):
        Jobs.binding()


@mark.asyncio
async def test_cancel_requested_outside_of_a_job_raises() -> None:
    async with Jobs.scope(store=InMemoryJobsStore(), concurrency_limit=0):
        with raises(RuntimeError):
            await Jobs.cancel_requested()


@mark.asyncio
async def test_running_attempt_is_not_interrupted_and_its_result_is_discarded(
    caplog: LogCaptureFixture,
) -> None:
    started: asyncio.Event = asyncio.Event()
    proceed: asyncio.Event = asyncio.Event()
    observed: list[bool] = []

    @Jobs.register(name="cancel_checking")
    async def checking(request: Request) -> Output:
        observed.append(await Jobs.cancel_requested())
        started.set()
        await _waiting_for(proceed)
        observed.append(await Jobs.cancel_requested())
        return Output(n=7)

    with caplog.at_level(logging.WARNING):
        async with Jobs.scope(store=InMemoryJobsStore()):
            job: Job[Output] = await Jobs.spawn(checking, Request())
            await wait_for(started.wait())

            summary = await Jobs.cancel(job.identifier)
            assert isinstance(summary, JobSummary)
            assert summary.status == "cancelled"
            proceed.set()
            while len(observed) < 2:
                await asyncio.sleep(0.005)

            await asyncio.sleep(0.05)  # the release of the finished attempt, ignored
            with raises(JobCancelledException):
                await job.result()

            page = await Jobs.query(statuses=("cancelled",), pagination=Pagination.of(limit=5))

    assert observed == [False, True]
    assert [item.identifier for item in page] == [job.identifier]
    assert "Releasing job" not in caplog.text
    assert "Settling job" not in caplog.text


@mark.asyncio
async def test_cancel_requested_is_true_once_the_store_dropped_the_job() -> None:
    started: asyncio.Event = asyncio.Event()
    proceed: asyncio.Event = asyncio.Event()
    observed: list[bool] = []

    @Jobs.register(name="cancel_dropped")
    async def dropped(request: Request) -> Output:
        started.set()
        await _waiting_for(proceed)
        observed.append(await Jobs.cancel_requested())
        return Output()

    async with Jobs.scope(store=InMemoryJobsStore()):
        job: Job[Output] = await Jobs.spawn(dropped, Request())
        await wait_for(started.wait())
        await Jobs.cancel(job.identifier)
        for _ in range(256):  # the 257th settled job evicts the cancelled one
            other: Job[Output] = await Jobs.spawn(double, Request())
            await Jobs.cancel(other.identifier)

        assert await Jobs.handle(job.identifier) is Missing
        proceed.set()
        while not observed:
            await asyncio.sleep(0.005)

    assert observed == [True]


@mark.asyncio
async def test_cancel_requested_asks_the_runtime_running_the_job() -> None:
    started: asyncio.Event = asyncio.Event()
    cancelled: asyncio.Event = asyncio.Event()
    observed: list[bool] = []

    @Jobs.register(name="cancel_nested")
    async def nested(request: Request) -> Output:
        async with Jobs.scope(store=InMemoryJobsStore(), concurrency_limit=0):
            # another runtime is bound, the job still belongs to the one which runs it
            observed.append(await Jobs.cancel_requested())
            started.set()
            await _waiting_for(cancelled)
            observed.append(await Jobs.cancel_requested())

        return Output()

    async with Jobs.scope(store=InMemoryJobsStore()):
        job: Job[Output] = await Jobs.spawn(nested, Request())
        await wait_for(started.wait())
        await Jobs.cancel(job.identifier)
        cancelled.set()
        while len(observed) < 2:
            await asyncio.sleep(0.005)

    assert observed == [False, True]


@mark.asyncio
async def test_query_by_identifiers() -> None:
    async with Jobs.scope(store=InMemoryJobsStore(), concurrency_limit=0):
        first: Job[Output] = await Jobs.spawn(double, Request())
        second: Job[Output] = await Jobs.spawn(double, Request())

        page = await Jobs.query(
            identifiers=[second.identifier, uuid4()],
            pagination=Pagination.of(limit=10),
        )
        empty = await Jobs.query(identifiers=(), pagination=Pagination.of(limit=10))
        everything = await Jobs.query(pagination=Pagination.of(limit=10))

        assert [item.identifier for item in page] == [second.identifier]
        assert list(empty) == []
        assert [item.identifier for item in everything] == [first.identifier, second.identifier]
        with raises(TypeError):
            await Jobs.query(identifiers="x", pagination=Pagination.of(limit=1))  # pyright: ignore[reportArgumentType]
