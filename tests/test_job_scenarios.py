import asyncio
import gc
from collections.abc import AsyncGenerator, Callable, Mapping
from contextlib import asynccontextmanager
from math import nan
from typing import Any
from uuid import UUID

import pytest

from haiway import JobException, State, ctx
from haiway.context.jobs import (
    InMemoryJobsStore,
    Job,
    JobRequest,
    Jobs,
    JobsStore,
    JobsStoreSession,
)
from haiway.types import Missing
from haiway.utils.pagination import Pagination
from tests.job_helpers import Output, Request, wait_for


class Measured(State):
    value: float = 0.0


async def failure_of(job: Job[Any]) -> JobException:
    with pytest.raises(JobException) as raised:
        await wait_for(job.result(), 5)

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
        identifier: UUID = await session.record(name="scenario_tries_used_up", argument="{}")
        claimed = await session.claim(runner=UUID(int=1), limits={"scenario_tries_used_up": 0.1})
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


# cancelling


async def collected() -> None:
    # the finalizer of the retention hands the forgetting to the loop
    gc.collect()
    for _ in range(5):
        await asyncio.sleep(0)


@pytest.mark.asyncio
async def test_cancelling_a_job_the_store_pruned_raises_lookup_error() -> None:
    @Jobs.register(name="scenario_pruned")
    async def pruned(request: Request) -> Output:
        return Output()

    async with Jobs.scope(store=InMemoryJobsStore()) as runtime:
        job: Job[Output] = await Jobs.spawn(pruned, Request())
        await wait_for(job.result())
        identifier: UUID = job.identifier

        del job
        await collected()

        with pytest.raises(LookupError):
            async with asyncio.timeout(2):
                while True:  # pruned once the forgetting ran
                    await runtime.cancel(identifier)
                    await asyncio.sleep(0.01)

        assert await Jobs.handle(identifier) is Missing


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
            await wait_for(spawned.result(), 0.1)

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
            await wait_for(job.result(), 5)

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
        await wait_for(spawned.result(), 5)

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
            identifiers={identifier},
            pagination=Pagination.of(limit=1),
        )

    return bool(page.items)


# known defects of the in-memory store, strict so they flip once fixed


@pytest.mark.asyncio
@pytest.mark.xfail(
    strict=True,
    raises=TimeoutError,
    reason=(
        "a job registered with time_limit=1e12 makes every claim of the in-memory store raise"
        " OverflowError (timedelta overflow in _InMemoryJobs._claim), so a normal job spawned"
        " after it never runs"
    ),
)
async def test_a_huge_time_limit_of_one_job_does_not_stop_the_others() -> None:
    @Jobs.register(name="scenario_normal")
    async def normal(request: Request) -> Output:
        return Output(n=request.n)

    huge: Any = None
    try:

        @Jobs.register(name="scenario_huge_time_limit", time_limit=1e12)
        async def registered(request: Request) -> Output:
            return Output()

        huge = registered

    except ValueError:
        pass  # rejecting the value at registration is a fix as well

    async with Jobs.scope(store=InMemoryJobsStore()):
        if huge is not None:
            await Jobs.spawn(huge, Request())  # the oldest, claimed first

        job: Job[Output] = await Jobs.spawn(normal, Request(n=3))

        assert await wait_for(job.result(), 2) == Output(n=3)


@pytest.mark.asyncio
@pytest.mark.xfail(
    strict=True,
    raises=TimeoutError,
    reason=(
        "retry_delay=1e12 makes the release of the retry raise OverflowError inside the"
        " in-memory store (timedelta overflow in _InMemoryJobs._release): it is only logged and"
        " the job stays claimed until its deadline instead of settling"
    ),
)
async def test_a_huge_retry_delay_settles_the_job_promptly() -> None:
    failed_at: list[float] = []

    async def failing(request: Request) -> Output:
        failed_at.append(asyncio.get_running_loop().time())
        raise ValueError("failing")

    try:
        job_function: Any = Jobs.register(
            name="scenario_huge_retry_delay",
            time_limit=1.0,
            retry_limit=1,
            retry_delay=1e12,
        )(failing)

    except ValueError:
        return  # rejecting the value at registration is a fix as well

    async with Jobs.scope(store=InMemoryJobsStore()):
        job: Job[Output] = await Jobs.spawn(job_function, Request())
        while not failed_at:
            await asyncio.sleep(0.01)

        elapsed: float = asyncio.get_running_loop().time() - failed_at[0]
        with pytest.raises(JobException):
            await wait_for(job.result(), max(0.5 - elapsed, 0.05))


@pytest.mark.asyncio
@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason=(
        "a second cancellation of the task inside Jobs.scope raises out of the finally at"
        " `await shield(runtime._shutdown())` (access.py), so the scope exits before the"
        " shutdown finished: the cleanup of the job ends after the scope exited"
    ),
)
async def test_a_second_cancellation_does_not_end_the_scope_before_its_shutdown() -> None:
    order: list[str] = []
    started: asyncio.Event = asyncio.Event()

    @Jobs.register(name="scenario_slow_cleanup")
    async def cleaning(request: Request) -> Output:
        started.set()
        try:
            await asyncio.sleep(10)

        finally:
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
    await asyncio.sleep(0.05)  # inside the shutdown, waiting for the cleanup
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    await asyncio.sleep(0.6)  # lets the shutdown finish whatever the scope did

    assert order == ["job cleanup finished", "scope exited"]


@pytest.mark.asyncio
@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason=(
        "shutdown while a claim is in flight orphans it: the store committed the claim but the"
        " runtime got CancelledError, so the attempt is never run nor released and stays open"
    ),
)
async def test_shutdown_during_a_claim_leaves_no_open_attempt() -> None:
    inner: JobsStore = InMemoryJobsStore()
    committed: asyncio.Event = asyncio.Event()

    @asynccontextmanager
    async def opening() -> AsyncGenerator[JobsStoreSession]:
        async with inner.open() as session:

            async def claiming(
                runner: Any,
                limits: Mapping[str, float],
            ) -> JobRequest | None:
                request: JobRequest | None = await session.claim(runner=runner, limits=limits)
                if request is not None:
                    committed.set()
                    await asyncio.sleep(10)  # the response is on its way when the shutdown comes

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

    async with inner.open() as session:
        page = await session.query(
            identifiers={spawned.identifier},
            pagination=Pagination.of(limit=1),
        )

    (found,) = page.items
    assert runs == []
    assert not found.attempts or found.attempts[-1].end is not Missing
