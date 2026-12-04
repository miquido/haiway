from uuid import UUID, uuid4

from pytest import mark, raises

from haiway.context.jobs import (
    InMemoryJobsStore,
    JobError,
    JobResult,
    Jobs,
    JobsStore,
    JobsStoreSession,
)
from haiway.types import Missing
from haiway.utils.pagination import Pagination
from tests.job_helpers import Output, Request

# the limit of settled jobs kept by InMemoryJobsStore
LIMIT = 256
NAME = "prune_double"
LIMITS = {NAME: 60.0}


@Jobs.register(name=NAME)
async def double(request: Request) -> Output:
    return Output(n=request.n * 2)


async def record(
    session: JobsStoreSession,
    count: int,
) -> list[UUID]:
    return [await session.record(name=NAME, argument=Request(n=n).to_json()) for n in range(count)]


async def claim(
    session: JobsStoreSession,
    identifiers: list[UUID],
) -> dict[UUID, UUID]:
    # claims the jobs in the order of creation, returns the runner of each
    runners: dict[UUID, UUID] = {}
    for _ in identifiers:
        runner: UUID = uuid4()
        request = await session.claim(runner=runner, limits=LIMITS)
        assert request is not None
        runners[request.identifier] = runner

    return runners


async def settle(
    session: JobsStoreSession,
    kind: str,
    identifier: UUID,
    runners: dict[UUID, UUID],
) -> None:
    match kind:
        case "finished":
            await session.release(
                runner=runners[identifier],
                result=JobResult(name=NAME, identifier=identifier, content=Output().to_json()),
            )

        case "failed":
            await session.release(
                runner=runners[identifier],
                result=JobError(name=NAME, identifier=identifier, detail="ValueError"),
            )

        case _:
            assert await session.cancel(identifier)


async def held(
    session: JobsStoreSession,
    identifiers: list[UUID],
) -> set[UUID]:
    page = await session.query(
        identifiers=set(identifiers),
        pagination=Pagination.of(limit=1000),
    )
    return {summary.identifier for summary in page.items}


@mark.asyncio
async def test_pending_jobs_are_never_removed() -> None:
    async with InMemoryJobsStore().open() as session:
        identifiers: list[UUID] = await record(session, LIMIT * 2)

        assert await held(session, identifiers) == set(identifiers)


@mark.asyncio
async def test_claimed_jobs_are_never_removed() -> None:
    async with InMemoryJobsStore().open() as session:
        identifiers: list[UUID] = await record(session, LIMIT * 2)
        await claim(session, identifiers)

        assert await held(session, identifiers) == set(identifiers)


@mark.asyncio
@mark.parametrize("kind", ("finished", "failed", "cancelled"))
async def test_the_job_settled_first_is_removed_by_the_one_settled_after_the_limit(
    kind: str,
) -> None:
    async with InMemoryJobsStore().open() as session:
        identifiers: list[UUID] = await record(session, LIMIT + 1)
        runners: dict[UUID, UUID] = await claim(session, identifiers)

        # settled against the order of creation: the last created settles first
        order: list[UUID] = list(reversed(identifiers))
        for identifier in order[:LIMIT]:
            await settle(session, kind, identifier, runners)

        assert await held(session, identifiers) == set(identifiers)  # the limit is not exceeded

        await settle(session, kind, order[LIMIT], runners)  # the first created, settled last

        assert await held(session, identifiers) == set(identifiers) - {order[0]}
        assert await session.fetch(order[0]) is Missing
        assert await session.fetch(order[1]) is not Missing


@mark.asyncio
async def test_pending_jobs_stay_while_settled_ones_are_removed() -> None:
    async with InMemoryJobsStore().open() as session:
        pending: list[UUID] = await record(session, 10)
        settled: list[UUID] = await record(session, LIMIT + 5)
        for identifier in settled:
            assert await session.cancel(identifier)

        assert await held(session, pending) == set(pending)
        assert await held(session, settled) == set(settled[5:])


@mark.asyncio
@mark.parametrize(
    "released",
    (
        JobResult(name=NAME, identifier=UUID(int=0), content="{}"),
        JobError(name=NAME, identifier=UUID(int=0), detail="CancelledError"),
    ),
    ids=("result", "error"),
)
async def test_cancelled_job_removed_while_its_try_runs_ignores_the_release(
    released: JobResult | JobError,
) -> None:
    async with InMemoryJobsStore().open() as session:
        victim: UUID = (await record(session, 1))[0]
        runner: UUID = (await claim(session, [victim]))[victim]
        assert await session.cancel(victim)  # settled, with its try still running

        others: list[UUID] = await record(session, LIMIT)
        for identifier in others:
            assert await session.cancel(identifier)

        assert victim not in await held(session, [victim, *others])
        assert await held(session, others) == set(others)

        await session.release(runner=runner, result=released.updating(identifier=victim))

        assert await session.fetch(victim) is Missing
        assert await held(session, [victim, *others]) == set(others)
        assert (
            await session.query(
                identifiers=None,
                names=None,
                statuses=["pending"],
                pagination=Pagination.of(limit=10),
            )
        ).items == ()


@mark.asyncio
async def test_cancelled_job_with_a_running_try_counts_as_settled() -> None:
    async with InMemoryJobsStore().open() as session:
        running: UUID = (await record(session, 1))[0]
        await claim(session, [running])
        assert await session.cancel(running)

        others: list[UUID] = await record(session, LIMIT - 1)
        for identifier in others:
            assert await session.cancel(identifier)

        assert await held(session, [running]) == {running}  # the limit is reached

        extra: UUID = (await record(session, 1))[0]
        assert await session.cancel(extra)

        assert await held(session, [running]) == set()


@mark.asyncio
async def test_removed_job_is_found_by_nothing() -> None:
    store: JobsStore = InMemoryJobsStore()
    async with Jobs.scope(store=store, concurrency_limit=0):
        job = await Jobs.spawn(double, Request(n=1))
        await job.cancel()
        assert await Jobs.handle(job.identifier) == job

        for _ in range(LIMIT):
            other = await Jobs.spawn(double, Request(n=2))
            await other.cancel()

        assert await Jobs.handle(job.identifier) is Missing
        assert await job.result() is Missing
        with raises(LookupError):
            await job.cancel()

        page = await Jobs.query(pagination=Pagination.of(limit=1000))
        assert job.identifier not in {summary.identifier for summary in page.items}
        assert len(page.items) == LIMIT

        async with store.open() as session:
            assert await session.fetch(job.identifier) is Missing
