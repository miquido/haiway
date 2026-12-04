import asyncio
import gc
from uuid import UUID, uuid4

from pytest import mark

from haiway import State
from haiway.context.jobs import InMemoryJobsStore, Job, Jobs, JobsStore
from haiway.context.jobs.runtime import _forgetting  # pyright: ignore[reportPrivateUsage]
from haiway.types import Missing
from haiway.utils.pagination import Pagination
from tests.job_helpers import Output, Request, wait_for

gates: list[asyncio.Event] = []
starts: list[asyncio.Event] = []


@Jobs.register(name="prune_started_gated")
async def started_gated(request: Request) -> Output:
    starts[-1].set()
    await gates[-1].wait()
    return Output(n=request.n)


@Jobs.register(name="prune_double")
async def double(request: Request) -> Output:
    return Output(n=request.n * 2)


@Jobs.register(name="prune_gated")
async def gated(request: Request) -> Output:
    await gates[-1].wait()
    return Output(n=request.n)


async def held(
    store: JobsStore,
    identifier: UUID,
) -> bool:
    async with store.open() as session:
        page = await session.query(
            identifiers={identifier},
            pagination=Pagination.of(limit=1),
        )

    return bool(page.items)


async def collected() -> None:
    # the callback of the finalizer is scheduled on the loop, which runs it on its next turns
    gc.collect()
    for _ in range(5):
        await asyncio.sleep(0)


async def removed(
    store: JobsStore,
    identifier: UUID,
) -> bool:
    try:
        async with asyncio.timeout(2):
            while await held(store, identifier):
                await asyncio.sleep(0.01)

    except TimeoutError:
        return False

    return True


@mark.asyncio
async def test_finished_job_is_removed_once_its_handle_is_dropped() -> None:
    store: JobsStore = InMemoryJobsStore()
    async with Jobs.scope(store=store):
        job: Job[Output] = await Jobs.spawn(double, Request(n=1))
        await wait_for(job.result())
        identifier: UUID = job.identifier
        assert await held(store, identifier)

        del job
        await collected()

        assert not await held(store, identifier)


@mark.asyncio
async def test_handles_of_one_job_are_equal_whichever_call_made_them() -> None:
    async with Jobs.scope(store=InMemoryJobsStore()):
        spawned: Job[Output] = await Jobs.spawn(double, Request(n=1))
        looked_up: Job[State] | Missing = await Jobs.handle(spawned.identifier)

        assert looked_up == spawned
        assert hash(looked_up) == hash(spawned)


@mark.asyncio
async def test_job_cancelled_through_another_runtime_is_interrupted_and_pruned() -> None:
    gates.append(asyncio.Event())
    started: asyncio.Event = asyncio.Event()
    starts.append(started)
    store: JobsStore = InMemoryJobsStore()
    async with Jobs.scope(store=store, concurrency_limit=1):
        async with Jobs.scope(store=store, concurrency_limit=0):
            job: Job[Output] = await Jobs.spawn(started_gated, Request())
            identifier: UUID = job.identifier
            await wait_for(started.wait())

            await job.cancel()
            del job  # at once: nothing keeps the job but its running attempt
            await collected()

            # polled within a second, then released and removed
            assert await removed(store, identifier)


@mark.asyncio
async def test_job_with_a_live_handle_stays() -> None:
    store: JobsStore = InMemoryJobsStore()
    async with Jobs.scope(store=store):
        job: Job[Output] = await Jobs.spawn(double, Request(n=1))
        await wait_for(job.result())
        await collected()

        assert await held(store, job.identifier)
        assert await wait_for(job.result()) == Output(n=2)


@mark.asyncio
async def test_job_dropped_while_pending_is_removed_once_it_settles() -> None:
    gates.append(asyncio.Event())
    store: JobsStore = InMemoryJobsStore()
    async with Jobs.scope(store=store, concurrency_limit=0):
        job: Job[Output] = await Jobs.spawn(gated, Request())
        identifier: UUID = job.identifier
        del job
        await collected()
        assert await held(store, identifier)  # not settled

        async with Jobs.scope(store=store, concurrency_limit=1):
            assert await held(store, identifier)
            gates[-1].set()
            assert await removed(store, identifier)


@mark.asyncio
async def test_cancelled_job_is_removed_once_its_handle_is_dropped() -> None:
    store: JobsStore = InMemoryJobsStore()
    async with Jobs.scope(store=store, concurrency_limit=0):
        job: Job[Output] = await Jobs.spawn(double, Request())
        identifier: UUID = job.identifier
        await job.cancel()
        assert await held(store, identifier)

        del job
        await collected()

        assert not await held(store, identifier)


@mark.asyncio
async def test_job_is_removed_only_once_every_handle_is_gone() -> None:
    store: JobsStore = InMemoryJobsStore()
    async with Jobs.scope(store=store):
        spawned: Job[Output] = await Jobs.spawn(double, Request(n=1))
        await wait_for(spawned.result())
        identifier: UUID = spawned.identifier
        looked_up: Job[State] | Missing = await Jobs.handle(identifier)
        assert isinstance(looked_up, Job)

        del spawned
        await collected()
        assert await held(store, identifier)

        del looked_up
        await collected()
        assert not await held(store, identifier)


@mark.asyncio
async def test_handle_lookup_of_an_unknown_job_keeps_nothing() -> None:
    store: JobsStore = InMemoryJobsStore()
    async with Jobs.scope(store=store, concurrency_limit=0):
        assert not isinstance(await Jobs.handle(uuid4()), Job)


@mark.asyncio
async def test_copies_of_a_handle_share_its_retention() -> None:
    store: JobsStore = InMemoryJobsStore()
    async with Jobs.scope(store=store):
        job: Job[Output] = await Jobs.spawn(double, Request(n=1))
        await wait_for(job.result())
        identifier: UUID = job.identifier
        copy: Job[Output] = job.updating(name=job.name)

        del job
        await collected()
        assert await held(store, identifier)

        del copy
        await collected()
        assert not await held(store, identifier)


@mark.asyncio
async def test_job_is_not_removed_under_a_waiting_result() -> None:
    gates.append(asyncio.Event())
    store: JobsStore = InMemoryJobsStore()
    async with Jobs.scope(store=store):
        job: Job[Output] = await Jobs.spawn(gated, Request(n=3))
        identifier: UUID = job.identifier
        waiting: asyncio.Task[Output] = asyncio.create_task(job.result())
        await asyncio.sleep(0.05)

        del job
        await collected()
        gates[-1].set()

        assert await wait_for(waiting) == Output(n=3)
        assert await removed(store, identifier)  # the wait ended, nothing keeps it


@mark.asyncio
async def test_job_retained_by_the_recording_alone_is_kept_until_forgotten() -> None:
    store: JobsStore = InMemoryJobsStore()
    async with store.open() as session:
        identifier: UUID = await session.record(name="prune_double", argument=Request().to_json())
        assert await session.cancel(identifier)
        assert await held(store, identifier)

        session.retain(identifier)
        session.forget(identifier)
        assert await held(store, identifier)

        session.forget(identifier)
        assert not await held(store, identifier)

        session.retain(identifier)  # nothing to keep
        session.forget(identifier)


def test_forgetting_through_a_closed_loop_raises_nothing() -> None:
    loop: asyncio.AbstractEventLoop = asyncio.new_event_loop()
    loop.close()

    async def check() -> None:
        async with InMemoryJobsStore().open() as session:
            _forgetting(loop, session, uuid4())

    asyncio.run(check())
