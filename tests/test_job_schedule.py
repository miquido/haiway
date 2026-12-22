import asyncio
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any
from uuid import UUID

from pytest import mark, raises

from haiway import JobsBinding, JobsMissing, State, ValidationError, Verifier
from haiway.context.jobs import (
    InMemoryJobsStore,
    Job,
    JobFunction,
    Jobs,
    JobSchedule,
    JobsStore,
    JobSummary,
)
from haiway.types import Missing
from haiway.utils.pagination import Paginated, Pagination
from tests.job_helpers import Output, Request, settled_result, wait_for


async def doubling(request: Request) -> Output:
    return Output(n=request.n * 2)


def _refusing(value: Request) -> Request:
    raise ValueError("refused")


@Jobs.register(name="schedule_double")
async def double(request: Request) -> Output:
    return Output(n=request.n * 2)


@Jobs.register(name="schedule_refusing_argument")
async def refusing_argument(
    request: Annotated[Request, Verifier(_refusing)],
) -> Output:
    return Output(n=request.n)


async def summary_of(identifier: UUID) -> JobSummary:
    page: Paginated[JobSummary] = await Jobs.query(
        identifiers=[identifier],
        pagination=Pagination.of(limit=1),
    )
    return page.items[0]


async def stored_nothing() -> None:
    assert (await Jobs.schedules(pagination=Pagination.of(limit=10))).items == ()
    assert (await Jobs.query(pagination=Pagination.of(limit=10))).items == ()


# errors


@mark.asyncio
@mark.parametrize(
    "call",
    (
        lambda: Jobs.schedule(double, Request(), key="key", period=1.0),
        lambda: Jobs.unschedule("key"),
        lambda: Jobs.schedules(pagination=Pagination.of(limit=1)),
    ),
    ids=("schedule", "unschedule", "schedules"),
)
async def test_the_interface_needs_a_scope(call: Callable[[], Awaitable[Any]]) -> None:
    with raises(JobsMissing):
        await call()


@mark.asyncio
async def test_schedule_refuses_a_function_which_is_not_registered() -> None:
    unregistered: JobFunction[Request, Output] = JobFunction(
        doubling, name="schedule_never_registered"
    )
    impostor: JobFunction[Request, Output] = JobFunction(doubling, name=double.name)
    async with Jobs.scope(store=InMemoryJobsStore(), concurrency_limit=0):
        with raises(ValueError, match="schedule_never_registered"):
            await Jobs.schedule(unregistered, Request(), key="key", period=1.0)

        with raises(ValueError, match=double.name):
            await Jobs.schedule(impostor, Request(), key="key", period=1.0)

        await stored_nothing()


@mark.asyncio
async def test_schedule_refuses_an_argument_the_job_refuses() -> None:
    async with Jobs.scope(store=InMemoryJobsStore(), concurrency_limit=0):
        with raises(ValidationError):
            await Jobs.schedule(refusing_argument, Request(n=1), key="key", period=1.0)

        with raises(ValidationError):  # a State of another class
            await Jobs.schedule(double, Output(), key="key", period=1.0)  # pyright: ignore[reportArgumentType]

        await stored_nothing()


@mark.asyncio
@mark.parametrize(
    ("key", "period", "delay"),
    (
        ("", 1.0, 0.0),
        ("key", 0.5, 0.0),
        ("key", 1.0, -1.0),
    ),
    ids=("empty-key", "period-below-minimum", "negative-delay"),
)
async def test_schedule_refuses_values_out_of_their_range(
    key: str,
    period: float,
    delay: float,
) -> None:
    async with Jobs.scope(store=InMemoryJobsStore(), concurrency_limit=0):
        with raises(ValidationError):
            await Jobs.schedule(double, Request(), key=key, period=period, delay=delay)

        await stored_nothing()


@mark.asyncio
@mark.parametrize("limit", (0, 1001))
async def test_schedules_refuses_a_page_limit_out_of_its_range(limit: int) -> None:
    async with Jobs.scope(store=InMemoryJobsStore(), concurrency_limit=0):
        with raises(ValidationError):
            await Jobs.schedules(pagination=Pagination.of(limit=limit))


@mark.asyncio
async def test_schedules_refuses_a_bare_string_for_keys() -> None:
    async with Jobs.scope(store=InMemoryJobsStore(), concurrency_limit=0):
        await Jobs.schedule(double, Request(), key="key", period=1.0)

        with raises(TypeError):
            await Jobs.schedules(keys="key", pagination=Pagination.of(limit=10))  # pyright: ignore[reportArgumentType]


# listing and unscheduling, nothing runs


@mark.asyncio
async def test_schedules_are_listed_by_key_and_unscheduled_through_the_interface() -> None:
    async with Jobs.scope(store=InMemoryJobsStore(), concurrency_limit=0):
        first: JobSchedule = await Jobs.schedule(
            double, Request(n=1), key="a", period=60.0, delay=30.0
        )
        second: JobSchedule = await Jobs.schedule(double, Request(n=2), key="b", period=120.0)
        assert (first.key, first.name, first.period, first.delay) == ("a", double.name, 60.0, 30.0)

        page: Paginated[JobSchedule] = await Jobs.schedules(pagination=Pagination.of(limit=1))
        assert page.items == (first,)
        rest: Paginated[JobSchedule] = await Jobs.schedules(pagination=page.pagination)
        assert rest.items == (second,)

        assert (
            await Jobs.schedules(keys=["b", "c"], pagination=Pagination.of(limit=10))
        ).items == (second,)
        assert (await Jobs.schedules(keys=[], pagination=Pagination.of(limit=10))).items == ()

        # the next run is an ordinary pending job, created by the schedule
        occurrence: JobSummary = await summary_of(first.occurrence)
        assert (occurrence.status, occurrence.schedule) == ("pending", "a")
        assert occurrence.claimable is not Missing
        assert occurrence.claimable > datetime.now(UTC) + timedelta(seconds=25)

        # equal definition: nothing changes
        assert await Jobs.schedule(double, Request(n=1), key="a", period=60.0, delay=30.0) == first

        assert await Jobs.unschedule("a") == first
        assert await Jobs.unschedule("a") is Missing
        assert (await summary_of(first.occurrence)).status == "cancelled"
        assert (await Jobs.schedules(pagination=Pagination.of(limit=10))).items == (second,)


# scenarios on a runtime, as few waits as possible: the period is at least a second


@mark.asyncio
async def test_a_run_outlasting_the_period_is_the_only_one_and_the_next_follows_the_grid() -> None:
    started: asyncio.Event = asyncio.Event()
    release: asyncio.Event = asyncio.Event()
    runs: list[int] = []

    @Jobs.register(name="schedule_outlasting")
    async def outlasting(request: Request) -> Output:
        runs.append(1)
        started.set()
        await release.wait()
        return Output()

    async with Jobs.scope(store=InMemoryJobsStore()):
        before: datetime = datetime.now(UTC)
        schedule: JobSchedule = await Jobs.schedule(outlasting, Request(), key="key", period=1.0)
        after: datetime = datetime.now(UTC)
        await wait_for(started.wait())

        # the first grid point passes while the run is still going
        await asyncio.sleep(1.05)
        stored: Paginated[JobSummary] = await Jobs.query(
            names=[outlasting.name],
            pagination=Pagination.of(limit=10),
        )
        assert [job.identifier for job in stored.items] == [schedule.occurrence]
        assert runs == [1]

        release.set()
        await settled_result(await _handle(schedule.occurrence, outlasting))

        # the point which passed meanwhile is skipped: the next run is the one after it
        following: JobSchedule = (await Jobs.schedules(pagination=Pagination.of(limit=1))).items[0]
        assert following.occurrence != schedule.occurrence
        successor: JobSummary = await summary_of(following.occurrence)
        assert successor.claimable is not Missing
        assert before + timedelta(seconds=2) <= successor.claimable <= after + timedelta(seconds=2)

        # a run which has not started is cancelled with its schedule
        assert await Jobs.unschedule("key") == following
        assert (await summary_of(following.occurrence)).status == "cancelled"
        assert runs == [1]


@mark.asyncio
async def test_a_run_which_started_finishes_when_unscheduled_and_nothing_follows() -> None:
    started: asyncio.Event = asyncio.Event()
    release: asyncio.Event = asyncio.Event()

    @Jobs.register(name="schedule_unscheduled_running")
    async def running(request: Request) -> Output:
        started.set()
        await release.wait()
        return Output(n=7)

    async with Jobs.scope(store=InMemoryJobsStore()):
        schedule: JobSchedule = await Jobs.schedule(running, Request(), key="key", period=1.0)
        await wait_for(started.wait())

        assert await Jobs.unschedule("key") == schedule
        release.set()
        assert await settled_result(await _handle(schedule.occurrence, running)) == Output(n=7)

        everything: Paginated[JobSummary] = await Jobs.query(pagination=Pagination.of(limit=10))
        assert [job.identifier for job in everything.items] == [schedule.occurrence]
        assert (await Jobs.schedules(pagination=Pagination.of(limit=10))).items == ()


@mark.asyncio
async def test_a_spawn_only_runtime_schedules_for_a_running_one_and_a_retry_delays_the_next() -> (
    None
):
    runs: list[int] = []
    next_run: asyncio.Event = asyncio.Event()

    @Jobs.register(name="schedule_flaky", retry_limit=1, retry_delay=1.2)
    async def flaky(request: Request) -> Output:
        runs.append(len(runs) + 1)
        if len(runs) == 1:
            raise ValueError("first try fails")

        if len(runs) == 3:
            next_run.set()

        return Output(n=len(runs))

    store: JobsStore = InMemoryJobsStore()
    async with Jobs.scope(store=store, concurrency_limit=0):
        binding: JobsBinding = Jobs.binding()
        async with Jobs.scope(store=store):  # runs what the first one stored
            with binding:
                before: datetime = datetime.now(UTC)
                schedule: JobSchedule = await Jobs.schedule(flaky, Request(), key="key", period=1.0)
                after: datetime = datetime.now(UTC)

            # the retry runs after the first grid point passed, so that one is skipped
            assert await settled_result(await _handle(schedule.occurrence, flaky)) == Output(n=2)
            settled: datetime = datetime.now(UTC)
            first: JobSummary = await summary_of(schedule.occurrence)
            assert (len(first.attempts), first.schedule) == (2, "key")

            following: JobSchedule = (
                await Jobs.schedules(pagination=Pagination.of(limit=1))
            ).items[0]
            successor: JobSummary = await summary_of(following.occurrence)
            assert successor.status == "pending"
            assert successor.claimable is not Missing
            # on the grid, past the first point, and the first point after the settle
            points: int = (successor.claimable - before) // timedelta(seconds=1)
            assert points >= 2
            assert (
                before + timedelta(seconds=points)
                <= successor.claimable
                <= after + timedelta(seconds=points)
            )
            assert successor.claimable <= settled + timedelta(seconds=1)

            # and it runs as a job of its own
            await wait_for(next_run.wait(), timeout=5)

    assert runs == [1, 2, 3]


async def _handle[Result: State](
    identifier: UUID,
    job: JobFunction[Any, Result],
) -> Job[Result]:
    handle: Job[State] | Missing = await Jobs.handle(identifier)
    assert isinstance(handle, Job)
    return handle.typed(job)
