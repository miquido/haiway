import asyncio
from collections.abc import AsyncGenerator, Callable
from contextlib import asynccontextmanager
from math import nan
from typing import Any
from uuid import UUID, uuid4

import pytest

from haiway import JobException, State, ctx
from haiway.context.jobs import (
    MAXIMUM_TIME_LIMIT,
    InMemoryJobsStore,
    Job,
    JobRequest,
    Jobs,
    JobsStore,
    JobsStoreSession,
)
from haiway.context.jobs.types import (
    JobAttemptReturned,
    JobClaim,
    JobQuery,
    JobRelease,
    JobReturn,
    JobSpawn,
)
from haiway.types import Missing
from haiway.utils.pagination import Pagination
from tests.job_helpers import Output, Request, settled_result, wait_for


class Measured(State):
    value: float = 0.0


async def failure_of(job: Job[Any]) -> JobException:
    with pytest.raises(JobException) as raised:
        await settled_result(job, timeout=5)

    return raised.value


# the outcome of a try


@pytest.mark.asyncio
async def test_time_limit_turned_into_another_exception_is_retried() -> None:
    starts: list[int] = []

    @Jobs.register(name="scenario_converts_timeout", time_limit=0.1, retry_limit=1, retry_delay=0)
    async def converting(request: Request) -> Output:
        starts.append(len(starts) + 1)
        try:
            await asyncio.sleep(10)

        except asyncio.CancelledError:
            raise ValueError("converted") from None

        return Output()

    async with Jobs.scope(store=InMemoryJobsStore()):
        job: Job[Output] = await Jobs.spawn(converting, Request())
        failure: JobException = await failure_of(job)

    assert failure.detail == "TimeoutError"
    assert starts == [1, 2]


@pytest.mark.asyncio
async def test_result_which_cannot_be_encoded_fails_with_value_error_and_is_not_retried() -> None:
    runs: list[int] = []

    @Jobs.register(name="scenario_unencodable", retry_limit=2, retry_delay=0)
    async def unencodable(request: Request) -> Measured:
        runs.append(1)
        return Measured(value=nan)

    async with Jobs.scope(store=InMemoryJobsStore()):
        job: Job[Measured] = await Jobs.spawn(unencodable, Request())
        failure: JobException = await failure_of(job)

    assert failure.detail == "ValueError"
    assert runs == [1]


# retrying


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("catching", "raised", "retried"),
    [
        (KeyError, KeyError("again"), True),
        (KeyError, ValueError("not again"), False),
        (lambda exc: "again" in str(exc), ValueError("again"), True),
        (lambda exc: "again" in str(exc), ValueError("never"), False),
    ],
    ids=["type-caught", "type-not-caught", "predicate-true", "predicate-false"],
)
async def test_retry_catching_decides_what_is_retried(
    catching: Callable[[Exception], bool] | type[Exception],
    raised: Exception,
    retried: bool,
) -> None:
    runs: list[int] = []

    @Jobs.register(
        name=f"scenario_catching_{'retried' if retried else 'failed'}_{type(raised).__name__}",
        retry_limit=1,
        retry_delay=0,
        retry_catching=catching,
    )
    async def failing(request: Request) -> Output:
        runs.append(1)
        raise raised

    async with Jobs.scope(store=InMemoryJobsStore()):
        job: Job[Output] = await Jobs.spawn(failing, Request())
        failure: JobException = await failure_of(job)

    assert failure.detail == type(raised).__qualname__
    assert len(runs) == (2 if retried else 1)


@pytest.mark.asyncio
async def test_claim_past_the_tries_fails_with_timeout_without_running_the_body() -> None:
    runs: list[int] = []

    @Jobs.register(name="scenario_tries_used_up", retry_limit=0)
    async def job(request: Request) -> Output:
        runs.append(1)
        return Output()

    store: JobsStore = InMemoryJobsStore()
    async with store.open() as session:
        identifier: UUID = await session.record(
            JobSpawn(name="scenario_tries_used_up", argument="{}")
        )
        claimed = await session.claim(
            JobClaim(runner=UUID(int=1), limits={"scenario_tries_used_up": 0.1})
        )
        assert claimed is not None
        assert claimed.attempt == 1

    await asyncio.sleep(0.2)  # the claim passes its deadline without a release
    async with Jobs.scope(store=store):
        handle = await Jobs.handle(identifier)
        assert handle is not Missing
        failure: JobException = await failure_of(handle)
        summary = (
            await Jobs.query(
                names={"scenario_tries_used_up"},
                pagination=Pagination.of(limit=10),
            )
        ).items[0]

    assert failure.detail == "TimeoutError"
    assert runs == []
    assert [attempt.runner == UUID(int=1) for attempt in summary.attempts] == [True, False]


# concurrency


@pytest.mark.asyncio
async def test_a_runtime_without_concurrency_never_claims() -> None:
    runs: list[int] = []

    @Jobs.register(name="scenario_spawn_only")
    async def job(request: Request) -> Output:
        runs.append(1)
        return Output()

    async with Jobs.scope(store=InMemoryJobsStore(), concurrency_limit=0):
        spawned: Job[Output] = await Jobs.spawn(job, Request())
        await asyncio.sleep(0.3)
        with pytest.raises(TimeoutError):
            await settled_result(spawned, timeout=0.1)

    assert runs == []


@pytest.mark.asyncio
@pytest.mark.parametrize("limit", [1, 3])
async def test_exactly_the_limit_of_jobs_run_at_once(limit: int) -> None:
    running: int = 0
    peak: int = 0
    full: asyncio.Event = asyncio.Event()

    @Jobs.register(name=f"scenario_concurrent_{limit}")
    async def counting(request: Request) -> Output:
        nonlocal running, peak
        running += 1
        peak = max(peak, running)
        if running == limit:
            full.set()

        await asyncio.sleep(0.05)
        running -= 1
        return Output()

    async with Jobs.scope(store=InMemoryJobsStore(), concurrency_limit=limit):
        jobs: list[Job[Output]] = [await Jobs.spawn(counting, Request()) for _ in range(limit * 3)]
        await wait_for(full.wait(), 5)
        for job in jobs:
            await settled_result(job, timeout=5)

    assert peak == limit


@pytest.mark.asyncio
async def test_the_innermost_runtime_is_used_by_a_scope_nested_in_another() -> None:
    runs: list[str] = []

    @Jobs.register(name="scenario_nested")
    async def job(request: Request) -> Output:
        runs.append("ran")
        return Output()

    outer: JobsStore = InMemoryJobsStore()
    inner: JobsStore = InMemoryJobsStore()
    async with Jobs.scope(store=outer, concurrency_limit=2):
        async with Jobs.scope(store=inner, concurrency_limit=0):
            nested: Job[Output] = await Jobs.spawn(job, Request())
            await asyncio.sleep(0.3)  # the outer runtime does not hold the job
            assert runs == []
            assert await Jobs.handle(nested.identifier) is not Missing

        # the outer runtime is bound again, and it never saw the job of the inner store
        assert await Jobs.handle(nested.identifier) is Missing
        spawned: Job[Output] = await Jobs.spawn(job, Request())
        await settled_result(spawned, timeout=5)

    assert runs == ["ran"]
    assert await has(inner, nested.identifier)
    assert not await has(outer, nested.identifier)


async def has(
    store: JobsStore,
    identifier: UUID,
) -> bool:
    session: JobsStoreSession
    async with store.open() as session:
        page = await session.query(
            JobQuery(identifiers={identifier}, pagination=Pagination.of(limit=1))
        )

    return bool(page.items)


# regressions of defects found in the first version of the jobs


@pytest.mark.asyncio
async def test_a_huge_time_limit_is_refused_at_registration_and_spares_the_other_jobs() -> None:
    @Jobs.register(name="scenario_normal")
    async def normal(request: Request) -> Output:
        return Output(n=request.n)

    async def registered(request: Request) -> Output:
        return Output()

    with pytest.raises(ValueError):
        Jobs.register(name="scenario_huge_time_limit", time_limit=1e12)(registered)

    with pytest.raises(ValueError):
        Jobs.register(name="scenario_maximum_time_limit_plus", time_limit=MAXIMUM_TIME_LIMIT + 1)(
            registered
        )

    Jobs.register(name="scenario_maximum_time_limit", time_limit=MAXIMUM_TIME_LIMIT)(registered)

    async with Jobs.scope(store=InMemoryJobsStore()):
        job: Job[Output] = await Jobs.spawn(normal, Request(n=3))

        assert await settled_result(job, timeout=2) == Output(n=3)


@pytest.mark.asyncio
async def test_a_huge_retry_delay_is_refused_at_registration_and_spares_the_other_jobs() -> None:
    @Jobs.register(name="scenario_normal_after_delay")
    async def normal(request: Request) -> Output:
        return Output(n=request.n)

    async def failing(request: Request) -> Output:
        raise ValueError("failing")

    with pytest.raises(ValueError):
        Jobs.register(name="scenario_huge_retry_delay", retry_limit=1, retry_delay=1e12)(failing)

    with pytest.raises(ValueError):
        Jobs.register(name="scenario_huge_retry_delay_int", retry_limit=1, retry_delay=10**12)(
            failing
        )

    Jobs.register(
        name="scenario_maximum_retry_delay", retry_limit=1, retry_delay=MAXIMUM_TIME_LIMIT
    )(failing)

    async with Jobs.scope(store=InMemoryJobsStore()):
        job: Job[Output] = await Jobs.spawn(normal, Request(n=3))

        assert await settled_result(job, timeout=2) == Output(n=3)


@pytest.mark.asyncio
async def test_a_second_cancellation_does_not_end_the_scope_before_its_shutdown() -> None:
    order: list[str] = []
    started: asyncio.Event = asyncio.Event()
    cleaning_up: asyncio.Event = asyncio.Event()

    @Jobs.register(name="scenario_slow_cleanup")
    async def cleaning(request: Request) -> Output:
        started.set()
        try:
            await asyncio.sleep(10)

        finally:
            cleaning_up.set()  # the shutdown is running
            await asyncio.shield(asyncio.sleep(0.3))
            order.append("job cleanup finished")

        return Output()

    async def outer() -> None:
        try:
            async with ctx.scope("scenario_outer"), Jobs.scope(store=InMemoryJobsStore()):
                await Jobs.spawn(cleaning, Request())
                await started.wait()
                await asyncio.sleep(10)

        finally:
            order.append("scope exited")

    task: asyncio.Task[None] = asyncio.create_task(outer())
    await wait_for(started.wait(), 5)
    task.cancel()
    await wait_for(cleaning_up.wait(), 5)  # inside the shutdown, waiting for the cleanup
    assert order == []
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert order == ["job cleanup finished", "scope exited"]


@pytest.mark.asyncio
async def test_shutdown_during_a_claim_gives_the_claimed_job_back() -> None:
    inner: JobsStore = InMemoryJobsStore()
    committed: asyncio.Event = asyncio.Event()

    @asynccontextmanager
    async def opening() -> AsyncGenerator[JobsStoreSession]:
        async with inner.open() as session:

            async def claiming(claim: JobClaim) -> JobRequest | None:
                request: JobRequest | None = await session.claim(claim)
                if request is not None:
                    committed.set()
                    await asyncio.sleep(0.3)  # the response is on its way when the shutdown comes

                return request

            yield session.updating(claiming=claiming)

    runs: list[int] = []

    @Jobs.register(name="scenario_orphaned_claim", retry_limit=0)
    async def job(request: Request) -> Output:
        runs.append(1)
        return Output()

    async with Jobs.scope(store=JobsStore(opening=opening)):
        spawned: Job[Output] = await Jobs.spawn(job, Request())
        await wait_for(committed.wait(), 5)

    assert runs == []
    async with inner.open() as session:
        page = await session.query(
            JobQuery(identifiers={spawned.identifier}, pagination=Pagination.of(limit=1))
        )

        (found,) = page.items
        assert found.status == "pending"
        assert isinstance(found.attempts[-1].end, JobAttemptReturned)

        # claimable again at once, the given back try is not counted
        runner: UUID = uuid4()
        again: JobRequest | None = await session.claim(
            JobClaim(runner=runner, limits={"scenario_orphaned_claim": 60.0})
        )
        assert again is not None
        assert again.identifier == spawned.identifier
        assert again.attempt == 1
        await session.release(
            JobRelease(runner=runner, identifier=again.identifier, outcome=JobReturn())
        )

    # and its body runs, with no try used up, in a runtime of the same store
    async with Jobs.scope(store=inner):
        # the handle of the closed runtime refuses, the one of the new runtime reads the store
        handle = await Jobs.handle(spawned.identifier)
        assert handle is not Missing
        await settled_result(handle.typed(job), timeout=5)

    assert runs == [1]


@pytest.mark.asyncio
async def test_shutdown_gives_the_running_try_back_for_another_runtime_to_run() -> None:
    started: asyncio.Event = asyncio.Event()
    gate: asyncio.Event = asyncio.Event()
    runs: list[int] = []

    @Jobs.register(name="scenario_restarted", retry_limit=0)
    async def restarted(request: Request) -> Output:
        runs.append(len(runs) + 1)
        started.set()
        await gate.wait()
        return Output(n=request.n)

    store: JobsStore = InMemoryJobsStore()
    async with Jobs.scope(store=store):
        spawned: Job[Output] = await Jobs.spawn(restarted, Request(n=4))
        await wait_for(started.wait(), 5)

    async with store.open() as session:
        page = await session.query(
            JobQuery(identifiers={spawned.identifier}, pagination=Pagination.of(limit=1))
        )

    (found,) = page.items
    assert found.status == "pending"
    assert isinstance(found.attempts[-1].end, JobAttemptReturned)

    # another runtime on the same store runs it, though retry_limit=0 allows no second try
    started.clear()
    gate.set()
    async with Jobs.scope(store=store):
        handle = await Jobs.handle(spawned.identifier)
        assert handle is not Missing
        assert await settled_result(handle.typed(restarted), timeout=5) == Output(n=4)

    assert runs == [1, 2]
