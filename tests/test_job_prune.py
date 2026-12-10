from uuid import UUID, uuid4

from pytest import mark, raises

from haiway.context.jobs import (
    InMemoryJobsStore,
    Jobs,
    JobsStore,
    JobsStoreSession,
)
from haiway.context.jobs.types import (
    JobClaim,
    JobFail,
    JobFetch,
    JobFinish,
    JobQuery,
    JobRelease,
    JobSpawn,
)
from haiway.context.types import JobMissingException
from haiway.types import Missing
from haiway.utils.pagination import Pagination
from tests.job_helpers import Output, Request, settled_result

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
    return [
        await session.record(JobSpawn(name=NAME, argument=Request(n=n).to_json()))
        for n in range(count)
    ]


async def claim(
    session: JobsStoreSession,
    identifiers: list[UUID],
) -> dict[UUID, UUID]:
    # claims the jobs in the order of creation, returns the runner of each
    runners: dict[UUID, UUID] = {}
    for _ in identifiers:
        runner: UUID = uuid4()
        request = await session.claim(JobClaim(runner=runner, limits=LIMITS))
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
                JobRelease(
                    runner=runners[identifier],
                    identifier=identifier,
                    outcome=JobFinish(content=Output().to_json()),
                )
            )

        case _:
            await session.release(
                JobRelease(
                    runner=runners[identifier],
                    identifier=identifier,
                    outcome=JobFail(detail="ValueError"),
                )
            )


async def held(
    session: JobsStoreSession,
    identifiers: list[UUID],
) -> set[UUID]:
    page = await session.query(
        JobQuery(identifiers=set(identifiers), pagination=Pagination.of(limit=1000))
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
@mark.parametrize("kind", ("finished", "failed"))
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
        assert await session.fetch(JobFetch(identifier=order[0])) is Missing
        assert await session.fetch(JobFetch(identifier=order[1])) is not Missing


@mark.asyncio
async def test_pending_jobs_stay_while_settled_ones_are_removed() -> None:
    async with InMemoryJobsStore().open() as session:
        settled: list[UUID] = await record(session, LIMIT + 5)
        runners: dict[UUID, UUID] = await claim(session, settled)
        pending: list[UUID] = await record(session, 10)
        for identifier in settled:
            await settle(session, "failed", identifier, runners)

        assert await held(session, pending) == set(pending)
        assert await held(session, settled) == set(settled[5:])


@mark.asyncio
async def test_removed_job_is_found_by_nothing() -> None:
    store: JobsStore = InMemoryJobsStore()
    async with Jobs.scope(store=store, concurrency_limit=1):
        job = await Jobs.spawn(double, Request(n=1))
        await settled_result(job)
        assert await Jobs.handle(job.identifier) == job

        others = [await Jobs.spawn(double, Request(n=2)) for _ in range(LIMIT)]
        for other in others:
            await settled_result(other, timeout=20)

        assert await Jobs.handle(job.identifier) is Missing
        with raises(JobMissingException):
            await job.result()

        page = await Jobs.query(pagination=Pagination.of(limit=1000))
        assert job.identifier not in {summary.identifier for summary in page.items}
        assert len(page.items) == LIMIT

        async with store.open() as session:
            assert await session.fetch(JobFetch(identifier=job.identifier)) is Missing
