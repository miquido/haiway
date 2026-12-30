import asyncio
from collections.abc import AsyncGenerator, Coroutine, Set
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
import pytest_asyncio

from haiway import Pagination
from haiway.context.jobs import memory as memory_module
from haiway.context.jobs.memory import InMemoryJobsStore
from haiway.context.jobs.store import JobsStore, JobsStoreSession
from haiway.context.jobs.types import (
    JobAttemptEnd,
    JobAttemptFinished,
    JobAttemptRetried,
    JobCancel,
    JobCancelled,
    JobClaim,
    JobClaimWait,
    JobError,
    JobFail,
    JobFetch,
    JobFinish,
    JobOutcomeWait,
    JobPending,
    JobQuery,
    JobRelease,
    JobRequest,
    JobResult,
    JobRetry,
    JobSchedule,
    JobScheduleDrop,
    JobSchedulePut,
    JobSchedulesQuery,
    JobSpawn,
    JobStatus,
    JobSummary,
)
from haiway.types import Missing

RUNNER = uuid4()
OTHER = uuid4()
LIMITS = {"a": 60.0, "b": 30.0}
SHORT = 0.01  # seconds, a claim or retry which passes within the sleep below
PASSED = 0.03

pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture
async def session() -> AsyncGenerator[JobsStoreSession]:
    async with InMemoryJobsStore().open() as opened:
        yield opened


async def claimed(
    session: JobsStoreSession,
    runner: UUID = RUNNER,
    limits: dict[str, float] = LIMITS,
) -> JobRequest:
    request: JobRequest | None = await session.claim(JobClaim(runner=runner, limits=limits))
    assert request is not None
    return request


def result(
    request: JobRequest | UUID,
    name: str = "a",
) -> JobResult:
    return JobResult(
        name=name,
        identifier=request.identifier if isinstance(request, JobRequest) else request,
        content="1",
    )


def error(identifier: UUID) -> JobError:
    return JobError(name="a", identifier=identifier, detail="ValueError")


async def summaries(
    session: JobsStoreSession,
    *,
    identifiers: Set[UUID] | None = None,
    names: Set[str] | None = None,
    statuses: Set[JobStatus] | None = None,
) -> list[JobSummary]:
    page = await session.query(
        JobQuery(
            identifiers=identifiers,
            names=names,
            statuses=statuses,
            pagination=Pagination.of(limit=1000),
        )
    )
    return list(page.items)


async def test_a_recorded_job_is_pending_without_outcome(session: JobsStoreSession) -> None:
    identifier: UUID = await session.record(JobSpawn(name="a", argument="{}"))

    (summary,) = await summaries(session)
    assert summary.identifier == identifier
    assert summary.name == "a"
    assert summary.status == "pending"
    assert summary.attempts == ()
    assert await session.fetch(JobFetch(identifier=identifier)) == JobPending(
        name="a", identifier=identifier
    )


async def test_claim_hands_out_the_oldest_job_across_names(session: JobsStoreSession) -> None:
    first: UUID = await session.record(JobSpawn(name="b", argument="1"))
    second: UUID = await session.record(JobSpawn(name="a", argument="2"))

    one: JobRequest = await claimed(session)
    two: JobRequest = await claimed(session)

    assert (one.identifier, one.name, one.content, one.attempt) == (first, "b", "1", 1)
    assert (two.identifier, two.name, two.content, two.attempt) == (second, "a", "2", 1)
    assert await session.claim(JobClaim(runner=RUNNER, limits=LIMITS)) is None


async def test_claimable_is_the_deadline_of_the_start_plus_the_limit_of_the_claimed_name(
    session: JobsStoreSession,
) -> None:
    await session.record(JobSpawn(name="a", argument="1"))
    await session.record(JobSpawn(name="b", argument="2"))
    before: datetime = datetime.now(UTC)

    await claimed(session)
    await claimed(session)

    after: datetime = datetime.now(UTC)
    first, second = await summaries(session)
    for summary, limit in ((first, 60.0), (second, 30.0)):
        (attempt,) = summary.attempts
        assert attempt.runner == RUNNER
        assert before <= attempt.started <= after
        assert isinstance(summary.claimable, datetime)
        assert (summary.claimable - attempt.started).total_seconds() == limit
        assert attempt.end is Missing
        assert summary.status == "claimed"


async def test_a_job_is_reclaimed_after_its_deadline_with_the_next_attempt(
    session: JobsStoreSession,
) -> None:
    identifier: UUID = await session.record(JobSpawn(name="a", argument="1"))
    first: JobRequest = await claimed(session, limits={"a": SHORT})
    assert first.attempt == 1
    await asyncio.sleep(PASSED)

    (summary,) = await summaries(session)
    assert summary.status == "pending"

    second: JobRequest = await claimed(session, OTHER, {"a": 60.0})

    assert second.identifier == identifier
    assert second.attempt == 2
    (summary,) = await summaries(session)
    assert [attempt.runner for attempt in summary.attempts] == [RUNNER, OTHER]
    assert summary.status == "claimed"


async def test_release_of_an_unclaimed_job_is_ignored(session: JobsStoreSession) -> None:
    identifier: UUID = await session.record(JobSpawn(name="a", argument="1"))

    await session.release(
        JobRelease(runner=RUNNER, identifier=identifier, outcome=JobFinish(content="1"))
    )
    await session.release(
        JobRelease(runner=RUNNER, identifier=identifier, outcome=JobRetry(delay=0))
    )

    assert isinstance(await session.fetch(JobFetch(identifier=identifier)), JobPending)
    (summary,) = await summaries(session)
    assert summary.status == "pending"
    assert summary.attempts == ()


async def test_release_of_an_unknown_job_is_ignored(session: JobsStoreSession) -> None:
    await session.release(
        JobRelease(runner=RUNNER, identifier=uuid4(), outcome=JobFinish(content="1"))
    )
    await session.release(JobRelease(runner=RUNNER, identifier=uuid4(), outcome=JobRetry(delay=0)))

    assert await summaries(session) == []


async def test_release_of_a_settled_job_is_ignored(session: JobsStoreSession) -> None:
    await session.record(JobSpawn(name="a", argument="1"))
    request: JobRequest = await claimed(session)
    await session.release(
        JobRelease(runner=RUNNER, identifier=request.identifier, outcome=JobFinish(content="1"))
    )

    await session.release(
        JobRelease(
            runner=RUNNER, identifier=request.identifier, outcome=JobFail(detail="ValueError")
        )
    )
    await session.release(
        JobRelease(runner=RUNNER, identifier=request.identifier, outcome=JobRetry(delay=0))
    )

    assert await session.fetch(JobFetch(identifier=request.identifier)) == result(request)
    (summary,) = await summaries(session)
    assert summary.status == "finished"


async def test_late_result_after_a_reclaim_finishes_the_job_once(
    session: JobsStoreSession,
) -> None:
    await session.record(JobSpawn(name="a", argument="1"))
    request: JobRequest = await claimed(session, limits={"a": SHORT})
    await asyncio.sleep(PASSED)
    await claimed(session, OTHER)

    await session.release(
        JobRelease(runner=RUNNER, identifier=request.identifier, outcome=JobFinish(content="1"))
    )
    await session.release(
        JobRelease(runner=RUNNER, identifier=request.identifier, outcome=JobRetry(delay=0))
    )

    assert await session.fetch(JobFetch(identifier=request.identifier)) == JobResult(
        name="a", identifier=request.identifier, content="1"
    )
    (summary,) = await summaries(session)
    assert len(summary.attempts) == 2
    assert isinstance(summary.attempts[0].end, JobAttemptFinished)
    assert summary.attempts[-1].end is Missing  # the newer claim is not stopped
    assert summary.claimable is Missing
    assert summary.status == "finished"


async def test_release_after_the_claim_gave_the_job_back_is_ignored(
    session: JobsStoreSession,
) -> None:
    await session.record(JobSpawn(name="a", argument="1"))
    request: JobRequest = await claimed(session)
    await session.release(
        JobRelease(runner=RUNNER, identifier=request.identifier, outcome=JobRetry(delay=60))
    )
    (before,) = await summaries(session)

    await session.release(
        JobRelease(runner=RUNNER, identifier=request.identifier, outcome=JobFinish(content="1"))
    )
    await session.release(
        JobRelease(runner=RUNNER, identifier=request.identifier, outcome=JobRetry(delay=0))
    )

    assert isinstance(await session.fetch(JobFetch(identifier=request.identifier)), JobPending)
    assert await summaries(session) == [before]


async def test_retry_keeps_the_job_pending_until_the_retry_comes(
    session: JobsStoreSession,
) -> None:
    await session.record(JobSpawn(name="a", argument="1"))
    request: JobRequest = await claimed(session)
    before: datetime = datetime.now(UTC)

    await session.release(
        JobRelease(runner=RUNNER, identifier=request.identifier, outcome=JobRetry(delay=SHORT))
    )

    after: datetime = datetime.now(UTC)
    (summary,) = await summaries(session)
    (attempt,) = summary.attempts
    assert isinstance(attempt.end, JobAttemptRetried)
    assert isinstance(summary.claimable, datetime)
    retry: datetime = summary.claimable
    assert before <= attempt.end.ended <= after
    assert before.timestamp() + SHORT <= retry.timestamp() <= after.timestamp() + SHORT
    assert summary.status == "pending"
    assert isinstance(await session.fetch(JobFetch(identifier=request.identifier)), JobPending)

    await asyncio.sleep(PASSED)

    again: JobRequest = await claimed(session, OTHER)
    assert again.identifier == request.identifier
    assert again.attempt == 2


async def test_query_gives_a_token_only_on_a_full_page_and_resumes_after_it(
    session: JobsStoreSession,
) -> None:
    identifiers: list[UUID] = [
        await session.record(JobSpawn(name="a", argument="1")) for _ in range(5)
    ]

    first = await session.query(JobQuery(pagination=Pagination.of(limit=2)))
    assert [s.identifier for s in first.items] == identifiers[:2]
    assert first.token is not None

    second = await session.query(JobQuery(pagination=Pagination.of(limit=2, token=first.token)))
    assert [s.identifier for s in second.items] == identifiers[2:4]
    assert second.token is not None

    last = await session.query(JobQuery(pagination=Pagination.of(limit=2, token=second.token)))
    assert [s.identifier for s in last.items] == identifiers[4:]
    assert last.token is None


async def test_query_with_an_exactly_full_last_page_gives_a_token_to_an_empty_page(
    session: JobsStoreSession,
) -> None:
    await session.record(JobSpawn(name="a", argument="1"))
    await session.record(JobSpawn(name="a", argument="2"))

    page = await session.query(JobQuery(pagination=Pagination.of(limit=2)))
    assert page.token is not None
    after = await session.query(JobQuery(pagination=Pagination.of(limit=2, token=page.token)))
    assert list(after.items) == []
    assert after.token is None


async def test_sessions_of_one_store_share_jobs_and_stores_do_not() -> None:
    store: JobsStore = InMemoryJobsStore()
    async with store.open() as one:
        identifier: UUID = await one.record(JobSpawn(name="a", argument="1"))

    async with store.open() as two, InMemoryJobsStore().open() as other:
        assert [s.identifier for s in await summaries(two)] == [identifier]
        assert (await claimed(two)).identifier == identifier
        assert await summaries(other) == []
        assert await other.claim(JobClaim(runner=RUNNER, limits=LIMITS)) is None


async def test_retried_attempt_carries_the_detail_and_the_retry_time(
    session: JobsStoreSession,
) -> None:
    await session.record(JobSpawn(name="a", argument="1"))
    request: JobRequest = await claimed(session)

    await session.release(
        JobRelease(
            runner=RUNNER,
            identifier=request.identifier,
            outcome=JobRetry(delay=60, detail="ValueError"),
        )
    )

    (summary,) = await summaries(session)
    end: JobAttemptEnd | Missing = summary.attempts[-1].end
    assert isinstance(end, JobAttemptRetried)
    assert end.detail == "ValueError"
    assert isinstance(summary.claimable, datetime)
    assert (summary.claimable - end.ended).total_seconds() == 60
    assert summary.status == "pending"


async def _claim_after_record(session: JobsStoreSession) -> JobRequest:
    await session.record(JobSpawn(name="a", argument="1"))
    return await claimed(session)


async def test_query_pagination_survives_the_removal_of_the_last_job_listed(
    session: JobsStoreSession,
) -> None:
    identifiers: list[UUID] = [
        await session.record(JobSpawn(name="a", argument="1")) for _ in range(5)
    ]
    first = await session.query(JobQuery(pagination=Pagination.of(limit=2)))
    assert [item.identifier for item in first.items] == identifiers[:2]

    async def settle(identifier: UUID) -> None:
        request: JobRequest | None = None
        while request is None or request.identifier != identifier:
            request = await claimed(session)

        await session.release(
            JobRelease(runner=RUNNER, identifier=identifier, outcome=JobFail(detail="ValueError"))
        )

    await settle(identifiers[1])  # the settled first is the job of the token
    for _ in range(256):  # the 257th settled job removes it: the job of the token is gone
        await settle(await session.record(JobSpawn(name="a", argument="1")))

    assert await session.fetch(JobFetch(identifier=identifiers[1])) is Missing
    assert identifiers[1] not in {item.identifier for item in await summaries(session)}
    second = await session.query(JobQuery(pagination=Pagination.of(limit=2, token=first.token)))

    assert [item.identifier for item in second.items] == identifiers[2:4]


async def test_cancelled_jobs_count_as_settled_for_the_eviction(
    session: JobsStoreSession,
) -> None:
    first: UUID = await session.record(JobSpawn(name="a", argument="1"))
    await session.cancel(JobCancel(identifier=first))
    assert await session.fetch(JobFetch(identifier=first)) == JobCancelled(
        name="a", identifier=first
    )

    for _ in range(256):  # the 257th settled job removes the oldest settled
        identifier: UUID = await session.record(JobSpawn(name="a", argument="1"))
        await session.cancel(JobCancel(identifier=identifier))

    assert await session.fetch(JobFetch(identifier=first)) is Missing


async def test_claims_keep_their_order_across_returns_retries_and_evictions(
    session: JobsStoreSession,
) -> None:
    # every job claimed, given back and settled again leaves the order of the rest as it was
    recorded: list[UUID] = [
        await session.record(JobSpawn(name="a" if index % 2 else "b", argument="1"))
        for index in range(300)
    ]
    returned: JobRequest = await claimed(session)
    await session.release(
        JobRelease(runner=RUNNER, identifier=returned.identifier, outcome=JobRetry(delay=0.0))
    )
    handed: list[UUID] = []
    while (request := await session.claim(JobClaim(runner=RUNNER, limits=LIMITS))) is not None:
        handed.append(request.identifier)
        await session.release(
            JobRelease(runner=RUNNER, identifier=request.identifier, outcome=JobFinish(content="1"))
        )

    assert handed == [*recorded[1:], recorded[0]]
    assert returned.identifier == recorded[0]
    assert await session.fetch(JobFetch(identifier=recorded[0])) == result(recorded[0], "b")


# schedules

GRID = datetime(2026, 12, 16, 12, 0, tzinfo=UTC)
MICROSECOND = timedelta(microseconds=1)
PERIODS = (
    timedelta(seconds=1),
    timedelta(seconds=1, microseconds=1),
    timedelta(seconds=7, microseconds=333_333),
    timedelta(hours=1),
    timedelta(days=365),
)


@pytest.mark.parametrize("period", PERIODS)
async def test_due_is_the_following_point_while_it_is_ahead(period: timedelta) -> None:
    assert memory_module._due(GRID, period, GRID - MICROSECOND) == GRID  # noqa: SLF001
    assert memory_module._due(GRID, period, GRID - period * 3) == GRID  # noqa: SLF001


@pytest.mark.parametrize(
    ("period", "passed"),
    [
        (period, passed)
        for period in PERIODS
        for passed in (0, 1, 2, 1_000, 10_000_000)
        # points within the dates a datetime holds
        if passed < 10_000_000 or period < timedelta(days=1)
    ],
)
async def test_due_is_exact_one_microsecond_around_each_grid_point(
    period: timedelta,
    passed: int,
) -> None:
    point: datetime = GRID + period * passed
    # a microsecond before a point it is due, on it and after it the next one is
    assert memory_module._due(GRID, period, point - MICROSECOND) == (point if passed else GRID)  # noqa: SLF001
    assert memory_module._due(GRID, period, point) == point + period  # noqa: SLF001
    assert memory_module._due(GRID, period, point + MICROSECOND) == point + period  # noqa: SLF001


@pytest.mark.parametrize("period", PERIODS)
async def test_due_is_the_first_grid_point_strictly_after_any_time(period: timedelta) -> None:
    for offset in range(0, 10_000_000_000, 7_654_321):
        now: datetime = GRID + timedelta(microseconds=offset)
        due: datetime = memory_module._due(GRID, period, now)  # noqa: SLF001
        assert now < due <= now + period
        assert (due - GRID) % period == timedelta(0)


async def schedule(
    session: JobsStoreSession,
    argument: str = "{}",
    period: float = 1.0,
    delay: float = 0.0,
) -> JobSchedule:
    return await session.schedule(
        JobSchedulePut(key="k", name="a", argument=argument, period=period, delay=delay)
    )


async def test_schedule_compares_the_argument_as_text(session: JobsStoreSession) -> None:
    first: JobSchedule = await schedule(session, argument='{"a": 1}')

    second: JobSchedule = await schedule(session, argument='{"a":1}')

    # an equivalent spelling replaces the occurrence, which has not started, at its due time
    assert second.occurrence != first.occurrence
    (old,) = await summaries(session, identifiers={first.occurrence})
    (new,) = await summaries(session, identifiers={second.occurrence})
    assert old.status == "cancelled"
    assert new.claimable == old.created
    assert (await claimed(session)).content == '{"a":1}'


async def test_occurrences_chain_across_evictions_on_their_grid(
    session: JobsStoreSession,
) -> None:
    first: JobSchedule = await schedule(session, delay=30.0)
    (found,) = await summaries(session, identifiers={first.occurrence})
    due = found.claimable
    assert isinstance(due, datetime)

    # every cancelled occurrence is settled and skips its point, the oldest ones are removed
    occurrence = first.occurrence
    for _ in range(300):
        await session.cancel(JobCancel(identifier=occurrence))
        page = await session.schedules(JobSchedulesQuery(pagination=Pagination.of(limit=1)))
        occurrence = page.items[0].occurrence

    assert await session.fetch(JobFetch(identifier=first.occurrence)) is Missing
    (current,) = await summaries(session, statuses={"pending"})
    assert current.identifier == occurrence
    assert current.claimable == due + timedelta(seconds=300)
    assert len(await summaries(session)) == 257


async def test_unschedule_does_not_check_the_key(session: JobsStoreSession) -> None:
    assert await session.unschedule(JobScheduleDrop(key="")) is Missing


# waits: woken by the changes and timers, without reading the store periodically


@pytest_asyncio.fixture
async def jobs() -> memory_module._InMemoryJobs:
    return memory_module._InMemoryJobs()  # noqa: SLF001


def no_waiters(jobs: memory_module._InMemoryJobs) -> bool:
    return not jobs._claim_waiters and not jobs._outcome_waiters  # noqa: SLF001


async def started[T](awaitable: Coroutine[None, None, T]) -> asyncio.Task[T]:
    waiting: asyncio.Task[T] = asyncio.create_task(awaitable)
    await asyncio.sleep(0.01)
    assert not waiting.done()
    return waiting


async def test_await_claimable_returns_as_soon_as_a_job_is_recorded(
    jobs: memory_module._InMemoryJobs,
) -> None:
    async with jobs.open() as session:
        waiting = await started(session.await_claimable(JobClaimWait(names={"a", "b"})))
        assert set(jobs._claim_waiters) == {"a", "b"}  # noqa: SLF001
        await session.record(JobSpawn(name="c", argument="{}"))
        await asyncio.sleep(0.01)
        assert not waiting.done()

        await session.record(JobSpawn(name="b", argument="{}"))
        await asyncio.wait_for(waiting, 0.01)
        assert no_waiters(jobs)


async def test_await_claimable_returns_at_the_time_a_retry_is_due_not_before(
    jobs: memory_module._InMemoryJobs,
) -> None:
    async with jobs.open() as session:
        await session.record(JobSpawn(name="a", argument="{}"))
        request: JobRequest = await claimed(session)
        waiting = await started(session.await_claimable(JobClaimWait(names={"a"})))
        loop = asyncio.get_running_loop()
        released: float = loop.time()
        await session.release(
            JobRelease(runner=RUNNER, identifier=request.identifier, outcome=JobRetry(delay=0.1))
        )
        await asyncio.wait_for(waiting, 1)
        assert 0.1 <= loop.time() - released < 0.15
        assert await session.claim(JobClaim(runner=OTHER, limits=LIMITS)) is not None
        assert no_waiters(jobs)


async def test_await_claimable_keeps_waiting_through_a_claim_made_meanwhile(
    jobs: memory_module._InMemoryJobs,
) -> None:
    async with jobs.open() as session:
        waiting = await started(session.await_claimable(JobClaimWait(names={"a"})))
        # recorded and claimed before the wait reads the store again, which then waits for the
        # deadline of the claim
        await session.record(JobSpawn(name="a", argument="{}"))
        await claimed(session, limits={"a": 0.1})
        await asyncio.sleep(0.05)
        assert not waiting.done()

        await asyncio.wait_for(waiting, 1)


async def test_await_claimable_cancelled_leaves_no_waiter_and_no_timer(
    jobs: memory_module._InMemoryJobs,
) -> None:
    async with jobs.open() as session:
        await session.record(JobSpawn(name="a", argument="{}"))
        await claimed(session)  # claimable again at its deadline, a timer waits for it
        waiting = await started(session.await_claimable(JobClaimWait(names={"a", "b"})))
        timers: list[asyncio.TimerHandle] = [
            timer
            for timer in asyncio.get_running_loop()._scheduled  # ty: ignore[missing-attribute]  # noqa: SLF001
            if not timer.cancelled()
        ]
        waiting.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiting

        assert no_waiters(jobs)
        assert any(timer.cancelled() for timer in timers)  # the one to the deadline


async def test_await_outcome_returns_as_soon_as_the_job_settles(
    jobs: memory_module._InMemoryJobs,
) -> None:
    async with jobs.open() as session:
        await session.record(JobSpawn(name="a", argument="{}"))
        request: JobRequest = await claimed(session)
        waiting = await started(
            session.await_outcome(JobOutcomeWait(identifier=request.identifier))
        )
        assert set(jobs._outcome_waiters) == {request.identifier}  # noqa: SLF001
        await session.release(
            JobRelease(runner=RUNNER, identifier=request.identifier, outcome=JobFail(detail="E"))
        )

        # the detail recorded on the attempt after the state changed is read by the wait
        assert await asyncio.wait_for(waiting, 0.01) == error(request.identifier).updating(
            detail="E"
        )
        assert no_waiters(jobs)


async def test_await_outcome_cancelled_leaves_no_waiter(
    jobs: memory_module._InMemoryJobs,
) -> None:
    async with jobs.open() as session:
        identifier: UUID = await session.record(JobSpawn(name="a", argument="{}"))
        first = await started(session.await_outcome(JobOutcomeWait(identifier=identifier)))
        second = await started(session.await_outcome(JobOutcomeWait(identifier=identifier)))
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first

        assert jobs._outcome_waiters[identifier]  # the other one still waits  # noqa: SLF001
        await session.cancel(JobCancel(identifier=identifier))
        assert await asyncio.wait_for(second, 0.01) == JobCancelled(name="a", identifier=identifier)
        assert no_waiters(jobs)


async def test_waits_in_progress_raise_once_the_session_closes(
    jobs: memory_module._InMemoryJobs,
) -> None:
    async with jobs.open() as session:
        identifier: UUID = await session.record(JobSpawn(name="a", argument="{}"))
        claiming = await started(session.await_claimable(JobClaimWait(names={"b"})))
        waiting = await started(session.await_outcome(JobOutcomeWait(identifier=identifier)))
        # what they wait for comes as the session closes, before they look again
        await session.record(JobSpawn(name="b", argument="{}"))
        await session.cancel(JobCancel(identifier=identifier))

    for task in (claiming, waiting):
        with pytest.raises(RuntimeError, match=r"^Job store session is closed$"):
            await task

    assert no_waiters(jobs)
