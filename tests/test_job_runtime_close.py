import asyncio
from typing import Any
from uuid import uuid4

from pytest import mark, raises

from haiway import (
    JobInterrupted,
    JobsClosed,
    Pagination,
)
from haiway.context.jobs import InMemoryJobStore, Job, Jobs
from haiway.context.jobs.binding import current_session
from tests.job_helpers import Output, Request, eventually, expiring, wait_for


@mark.asyncio
async def test_a_closed_runtime_refuses_every_operation() -> None:
    @Jobs.register(name="quick")
    async def quick(request: Request) -> Output:
        return Output()

    async with Jobs.scope(store=InMemoryJobStore()):
        job = await Jobs.spawn(quick, Request())
        await wait_for(job.outcome())

    with raises(JobsClosed):
        await job.status()

    with raises(JobsClosed):
        await job.outcome()


@mark.asyncio
async def test_the_operations_through_a_leaked_session_are_refused_once_closed() -> None:
    @Jobs.register(name="quick")
    async def quick(request: Request) -> Output:
        return Output()

    captured: list[Any] = []

    @Jobs.register(name="capturing")
    async def capturing(request: Request) -> Output:
        captured.append(current_session())
        return Output()

    async with Jobs.scope(store=InMemoryJobStore()):
        job = await Jobs.spawn(capturing, Request())
        await wait_for(job.outcome())

    session = captured[0]
    with raises(JobsClosed):
        await session.spawn(quick, Request())

    with raises(JobsClosed):
        await session.lookup(uuid4())

    with raises(JobsClosed):
        await session.listing(Pagination.of(limit=1), names=None, statuses=None)


@mark.asyncio
async def test_a_job_can_spawn_a_job_during_the_grace_period() -> None:
    started = asyncio.Event()
    closing = asyncio.Event()
    spawned: list[Job[Output]] = []

    @Jobs.register(name="late")
    async def late(request: Request) -> Output:
        return Output()

    @Jobs.register(name="holding")
    async def holding(request: Request) -> Output:
        started.set()
        await closing.wait()
        spawned.append(await Jobs.spawn(late, Request()))
        return Output(n=1)

    store = InMemoryJobStore()
    async with Jobs.scope(store=store, grace_period=2):
        job = await Jobs.spawn(holding, Request())
        await wait_for(started.wait())
        closing.set()

    assert len(spawned) == 1
    async with store.open() as session:
        # the one which was running ended within the grace period, the one it recorded then
        # waits for a runtime to claim it
        summaries = await session.query(pagination=Pagination.of(limit=10))
        assert [(summary.name, summary.status) for summary in summaries] == [
            ("holding", "finished"),
            ("late", "pending"),
        ]
        assert summaries[0].identifier == job.identifier
        assert summaries[1].identifier == spawned[0].identifier


@mark.asyncio
async def test_a_running_job_ends_within_the_grace_period() -> None:
    @Jobs.register(name="finishing")
    async def finishing(request: Request) -> Output:
        await asyncio.sleep(0.2)
        return Output(n=3)

    store = InMemoryJobStore()
    async with Jobs.scope(store=store, grace_period=2):
        job = await Jobs.spawn(finishing, Request())
        await asyncio.sleep(0.1)  # claimed by now

    async with Jobs.scope(store=store):
        looked_up = await Jobs.lookup(job.identifier)
        assert looked_up is not None

        assert await wait_for(looked_up.outcome()) == Output(n=3)
        summary = (await Jobs.listing(Pagination.of(limit=10)))[0]
        assert len(summary.attempts) == 1


@mark.asyncio
async def test_a_job_over_the_grace_period_is_cut_off_and_reclaimed_by_another_runtime() -> None:
    cancelled: list[int] = []
    hanging = [True]
    store = expiring(InMemoryJobStore(), 0.3)

    @Jobs.register(name="work_reclaimed", time_limit=0.3)
    async def work(request: Request) -> Output:
        if hanging[0]:
            try:
                await asyncio.sleep(10)

            except asyncio.CancelledError:
                cancelled.append(1)
                raise

        return Output(n=request.n + 1)

    async with Jobs.scope(store=store, grace_period=0.05):
        job = await Jobs.spawn(work, Request(n=1))
        await asyncio.sleep(0.1)  # claimed and running

    assert cancelled == [1]
    async with store.open() as session:
        summary = (await session.query(pagination=Pagination.of(limit=10)))[0]
        # cut off without a release: still pending, its claim waits for its deadline
        assert summary.status == "pending"
        assert len(summary.attempts) == 1

    hanging[0] = False
    async with Jobs.scope(store=store):
        looked_up = await Jobs.lookup(job.identifier)
        assert looked_up is not None

        assert await wait_for(looked_up.outcome()) == Output(n=2)
        summary = (await Jobs.listing(Pagination.of(limit=10)))[0]
        assert len(summary.attempts) == 2
        assert summary.attempts[0].runner != summary.attempts[1].runner


@mark.asyncio
async def test_a_job_cut_off_as_many_times_as_the_store_allows_is_interrupted() -> None:
    store = expiring(InMemoryJobStore(interruption_limit=2), 0.1)

    @Jobs.register(name="work_interrupted", time_limit=0.1)
    async def work(request: Request) -> Output:
        await asyncio.sleep(10)
        return Output()

    identifier = None
    for _ in range(2):
        async with Jobs.scope(store=store, grace_period=0):
            if identifier is None:
                identifier = (await Jobs.spawn(work, Request())).identifier

            await asyncio.sleep(0.05)

        await asyncio.sleep(0.12)  # its claim expires

    async with Jobs.scope(store=store, grace_period=0):
        assert identifier is not None
        job = await Jobs.lookup(identifier)
        assert job is not None

        with raises(JobInterrupted):
            await wait_for(job.outcome())


@mark.asyncio
async def test_a_runtime_closing_stops_waiting_outcomes() -> None:
    release = asyncio.Event()

    @Jobs.register(name="blocking", time_limit=5)
    async def blocking(request: Request) -> None:
        await release.wait()

    waiting: asyncio.Future[Any]
    async with Jobs.scope(store=InMemoryJobStore(), grace_period=0):
        job = await Jobs.spawn(blocking, Request())
        waiting = asyncio.ensure_future(job.outcome())
        await asyncio.sleep(0.1)

    with raises(JobsClosed):
        await wait_for(waiting)


@mark.asyncio
async def test_a_failing_body_still_closes_the_runtime() -> None:
    ended = asyncio.Event()

    @Jobs.register(name="finishing")
    async def finishing(request: Request) -> None:
        await asyncio.sleep(0.1)
        ended.set()

    with raises(ZeroDivisionError):
        async with Jobs.scope(store=InMemoryJobStore(), grace_period=2):
            await Jobs.spawn(finishing, Request())
            await asyncio.sleep(0.05)
            1 / 0  # noqa: B018

    assert ended.is_set()


@mark.asyncio
async def test_concurrency_never_exceeds_the_limit() -> None:
    running = 0
    peak = 0
    release = asyncio.Event()

    @Jobs.register(name="counting")
    async def counting(request: Request) -> None:
        nonlocal running, peak
        running += 1
        peak = max(peak, running)
        await release.wait()
        running -= 1

    async with Jobs.scope(store=InMemoryJobStore(), concurrency_limit=2):
        jobs = [await Jobs.spawn(counting, Request(n=index)) for index in range(6)]
        await eventually(lambda: running == 2)
        await asyncio.sleep(0.2)

        assert running == 2
        assert peak == 2
        release.set()
        for job in jobs:
            await wait_for(job.outcome())

        assert peak == 2


@mark.asyncio
async def test_a_freed_slot_is_refilled_at_once() -> None:
    started: list[int] = []
    releases: dict[int, asyncio.Event] = {index: asyncio.Event() for index in range(3)}

    @Jobs.register(name="counting")
    async def counting(request: Request) -> None:
        started.append(request.n)
        await releases[request.n].wait()

    async with Jobs.scope(store=InMemoryJobStore(), concurrency_limit=1):
        for index in range(3):
            await Jobs.spawn(counting, Request(n=index))

        await eventually(lambda: started == [0])
        releases[0].set()

        await eventually(lambda: started == [0, 1])
        releases[1].set()
        releases[2].set()
        await eventually(lambda: started == [0, 1, 2])
