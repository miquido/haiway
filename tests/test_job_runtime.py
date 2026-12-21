import asyncio
import logging
from collections.abc import AsyncGenerator, Collection, Set
from contextlib import asynccontextmanager
from contextvars import Context
from datetime import UTC, datetime
from typing import Annotated, Any
from uuid import UUID, uuid4

from pytest import LogCaptureFixture, mark, raises

from haiway import State, ValidationError, Validator, Verifier, ctx
from haiway.context.jobs import (
    Job,
    JobAttemptRetried,
    JobAttemptReturned,
    JobError,
    JobResult,
    Jobs,
    JobsStore,
    JobsStoreSession,
    JobSummary,
)
from haiway.context.jobs.memory import InMemoryJobsStore
from haiway.context.jobs.registration import JobFunction
from haiway.context.jobs.runtime import JobsBinding, JobsRuntime
from haiway.context.jobs.types import (
    JobFetch,
    JobPending,
    JobQuery,
    JobSpawn,
)
from haiway.context.types import JobsMissing
from haiway.types import Missing
from haiway.utils.pagination import Paginated, Pagination
from tests.job_helpers import MemoryStore, Output, Request, settled, wait_for


class Mode(State):
    value: str


class QueryingStore(MemoryStore):
    def __init__(self, *, failing: Exception | None = None) -> None:
        super().__init__()
        self.queries: list[tuple[Set[UUID] | None, Collection[str] | None, Any, Pagination]] = []
        self.failing: Exception | None = failing

    async def query(self, query: JobQuery) -> Paginated[JobSummary]:
        self.queries.append((query.identifiers, query.names, query.statuses, query.pagination))
        if self.failing is not None:
            raise self.failing

        now: datetime = datetime.now(UTC)
        return Paginated(
            (
                JobSummary(
                    name=job.name,
                    identifier=identifier,
                    attempts=(),
                    created=now,
                    claimable=now,
                )
                for identifier, job in self.jobs.items()
                if query.names is None or job.name in query.names
            ),
            pagination=query.pagination,
        )


@Jobs.register(name="rt_double")
async def double(request: Request) -> Output:
    return Output(n=request.n * 2)


@Jobs.register(name="rt_failing")
async def failing(request: Request) -> Output:
    raise ValueError("failing")


def _doubled(value: Any) -> Any:
    return Request(n=value.n * 2)


def _small(value: Output) -> Output:
    if value.n > 10:
        raise ValueError("too big")

    return value


@Jobs.register(name="rt_annotated")
async def annotated(
    request: Annotated[Request, Validator(_doubled)],
) -> Annotated[Output, Verifier(_small)]:
    return Output(n=request.n)


def opening(store: MemoryStore) -> JobsStore:
    return JobsStore(opening=store.open)


@mark.asyncio
async def test_spawn_stores_the_job_and_returns_its_handle() -> None:
    store: MemoryStore = MemoryStore()
    async with Jobs.scope(store=opening(store)):
        job: Job[Output] = await Jobs.spawn(double, Request(n=4))
        await settled(store, job.identifier)

    assert job.name == "rt_double"
    assert store.jobs[job.identifier].name == "rt_double"
    assert store.jobs[job.identifier].argument == Request(n=4).to_json()


async def doubling(request: Request) -> Output:
    return Output(n=request.n * 2)


@mark.asyncio
async def test_spawn_refuses_a_job_function_which_is_not_registered() -> None:
    unregistered: JobFunction[Request, Output] = JobFunction(doubling, name="rt_never_registered")
    store: MemoryStore = MemoryStore()
    async with Jobs.scope(store=opening(store), concurrency_limit=0):
        with raises(ValueError, match="rt_never_registered"):
            await Jobs.spawn(unregistered, Request())

    assert store.jobs == {}


@mark.asyncio
async def test_spawn_refuses_another_job_function_of_a_registered_name() -> None:
    impostor: JobFunction[Request, Output] = JobFunction(doubling, name=double.name)
    store: MemoryStore = MemoryStore()
    async with Jobs.scope(store=opening(store), concurrency_limit=0):
        with raises(ValueError, match=double.name):
            await Jobs.spawn(impostor, Request())

    assert store.jobs == {}


@mark.asyncio
async def test_spawned_job_is_run_and_released_with_its_result() -> None:
    store: MemoryStore = MemoryStore()
    async with Jobs.scope(store=opening(store)):
        job: Job[Output] = await Jobs.spawn(double, Request(n=4))
        outcome: JobResult | JobError = await settled(store, job.identifier)

    assert isinstance(outcome, JobResult)
    assert outcome.identifier == job.identifier
    assert outcome.name == "rt_double"
    assert Output.from_json(outcome.content) == Output(n=8)


@mark.asyncio
async def test_failing_job_is_released_with_the_type_of_its_exception() -> None:
    store: MemoryStore = MemoryStore()
    async with Jobs.scope(store=opening(store)):
        job: Job[Output] = await Jobs.spawn(failing, Request())
        outcome: JobResult | JobError = await settled(store, job.identifier)

    assert isinstance(outcome, JobError)
    assert outcome.detail == "ValueError"
    assert outcome.identifier == job.identifier


@mark.asyncio
async def test_jobs_of_different_names_all_run() -> None:
    @Jobs.register(name="rt_other")
    async def other(request: Request) -> Output:
        return Output(n=request.n + 1)

    store: MemoryStore = MemoryStore()
    async with Jobs.scope(store=opening(store)):
        first: Job[Output] = await Jobs.spawn(double, Request(n=2))
        second: Job[Output] = await Jobs.spawn(other, Request(n=2))
        outcomes: list[JobResult | JobError] = [
            await settled(store, first.identifier),
            await settled(store, second.identifier),
        ]

    assert [
        Output.from_json(outcome.content) for outcome in outcomes if isinstance(outcome, JobResult)
    ] == [Output(n=4), Output(n=3)]


@mark.asyncio
async def test_a_job_of_an_unregistered_name_is_never_claimed() -> None:
    store: MemoryStore = MemoryStore()
    async with Jobs.scope(store=opening(store)):
        identifier: UUID = await store.record(
            JobSpawn(name="rt_unregistered", argument=Request().to_json())
        )
        known: Job[Output] = await Jobs.spawn(double, Request(n=1))
        await settled(store, known.identifier)

    assert store.jobs[identifier].claims == []
    assert store.jobs[identifier].outcome is None


@mark.asyncio
async def test_a_job_can_spawn_a_job() -> None:
    spawned: list[UUID] = []

    @Jobs.register(name="rt_spawning")
    async def spawning(request: Request) -> Output:
        spawned.append((await Jobs.spawn(double, Request(n=request.n))).identifier)
        return Output()

    store: MemoryStore = MemoryStore()
    async with Jobs.scope(store=opening(store)):
        job: Job[Output] = await Jobs.spawn(spawning, Request(n=3))
        await settled(store, job.identifier)
        outcome: JobResult | JobError = await settled(store, spawned[0])

    assert isinstance(outcome, JobResult)
    assert Output.from_json(outcome.content) == Output(n=6)


@mark.asyncio
async def test_a_job_runs_in_the_context_of_the_runtime_not_of_the_spawner() -> None:
    seen: list[str] = []

    @Jobs.register(name="rt_seeing")
    async def seeing(request: Request) -> Output:
        seen.append(ctx.state(Mode).value)
        return Output()

    store: MemoryStore = MemoryStore()
    with ctx.updating(Mode(value="runtime")):
        async with Jobs.scope(store=opening(store)):
            with ctx.updating(Mode(value="later")):
                async with ctx.scope("spawner", Mode(value="spawner")):
                    job: Job[Output] = await Jobs.spawn(seeing, Request())

                await settled(store, job.identifier)

    assert seen == ["runtime"]


@mark.asyncio
async def test_handle_of_a_pending_job_names_it() -> None:
    store: MemoryStore = MemoryStore()
    async with Jobs.scope(store=opening(store)):
        identifier: UUID = await store.record(
            JobSpawn(name="rt_unregistered", argument=Request().to_json())
        )
        handle: Job[State] | Missing = await Jobs.handle(identifier)

    assert isinstance(handle, Job)
    assert handle.identifier == identifier
    assert handle.name == "rt_unregistered"


@mark.asyncio
async def test_handle_is_missing_for_an_unknown_job() -> None:
    async with Jobs.scope(store=opening(MemoryStore())):
        assert await Jobs.handle(uuid4()) is Missing


@mark.asyncio
@mark.parametrize("job", (double, failing), ids=("finished", "failed"))
async def test_handle_of_a_settled_job_names_it(job: Any) -> None:
    store: MemoryStore = MemoryStore()
    async with Jobs.scope(store=opening(store)):
        spawned: Job[Output] = await Jobs.spawn(job, Request())
        await settled(store, spawned.identifier)
        handle: Job[State] | Missing = await Jobs.handle(spawned.identifier)

    assert isinstance(handle, Job)
    assert handle.identifier == spawned.identifier
    assert handle.name == job.name


@mark.asyncio
async def test_typed_handle_is_the_same_handle() -> None:
    store: MemoryStore = MemoryStore()
    async with Jobs.scope(store=opening(store)):
        spawned: Job[Output] = await Jobs.spawn(double, Request())
        await settled(store, spawned.identifier)
        handle: Job[State] | Missing = await Jobs.handle(spawned.identifier)
        assert isinstance(handle, Job)
        typed: Job[Output] = handle.typed(double)

    assert typed.identifier == spawned.identifier
    assert typed.name == "rt_double"


@mark.asyncio
async def test_typed_handle_of_another_job_is_refused() -> None:
    store: MemoryStore = MemoryStore()
    async with Jobs.scope(store=opening(store)):
        spawned: Job[Output] = await Jobs.spawn(double, Request())

        with raises(TypeError):
            spawned.typed(failing)


@mark.asyncio
async def test_query_passes_the_filters_and_the_pagination_to_the_store() -> None:
    store: QueryingStore = QueryingStore()
    pagination: Pagination = Pagination.of(limit=5)
    async with Jobs.scope(store=opening(store)):
        await Jobs.query(
            names=["rt_double", "rt_failing", "rt_double"],
            statuses=("pending", "failed"),
            pagination=pagination,
        )

    assert store.queries == [
        (
            None,
            frozenset({"rt_double", "rt_failing"}),
            frozenset({"pending", "failed"}),
            pagination,
        )
    ]


@mark.asyncio
async def test_query_without_filters_passes_none() -> None:
    store: QueryingStore = QueryingStore()
    async with Jobs.scope(store=opening(store)):
        await Jobs.query(pagination=Pagination.of(limit=1))

    assert [(names, statuses) for _, names, statuses, _ in store.queries] == [(None, None)]


@mark.asyncio
async def test_query_with_empty_collections_passes_them_on() -> None:
    store: QueryingStore = QueryingStore()
    async with Jobs.scope(store=opening(store)):
        await Jobs.query(names=(), statuses=(), pagination=Pagination.of(limit=1))

    assert [(names, statuses) for _, names, statuses, _ in store.queries] == [
        (frozenset(), frozenset())
    ]


@mark.asyncio
async def test_query_returns_the_page_of_the_store() -> None:
    store: QueryingStore = QueryingStore()
    async with Jobs.scope(store=opening(store)):
        recorded: UUID = await store.record(
            JobSpawn(name="rt_double", argument=Request().to_json())
        )
        page: Paginated[JobSummary] = await Jobs.query(
            names=["rt_double"],
            pagination=Pagination.of(limit=10),
        )

    assert [summary.identifier for summary in page] == [recorded]
    assert page[0].status == "pending"


@mark.asyncio
@mark.parametrize("filters", ({"names": "rt_double"}, {"statuses": "pending"}))
async def test_query_refuses_a_bare_string_filter(filters: dict[str, Any]) -> None:
    async with Jobs.scope(store=opening(QueryingStore())):
        with raises(TypeError):
            await Jobs.query(pagination=Pagination.of(limit=1), **filters)


@mark.asyncio
@mark.parametrize("limit", (0, 1001))
async def test_query_refuses_a_page_limit_out_of_its_range(limit: int) -> None:
    store: QueryingStore = QueryingStore()
    async with Jobs.scope(store=opening(store)):
        with raises(ValidationError):
            await Jobs.query(pagination=Pagination.of(limit=limit))

    assert store.queries == []


@mark.asyncio
async def test_query_passes_the_rejection_of_the_pagination_on() -> None:
    store: QueryingStore = QueryingStore(failing=ValueError("unknown token"))
    async with Jobs.scope(store=opening(store)):
        with raises(ValueError, match="unknown token"):
            await Jobs.query(pagination=Pagination.of(token="x", limit=1))


@mark.asyncio
async def test_operations_outside_a_scope_raise_jobs_missing() -> None:
    with raises(JobsMissing):
        await Jobs.spawn(double, Request())

    with raises(JobsMissing):
        await Jobs.handle(uuid4())

    with raises(JobsMissing):
        await Jobs.query(pagination=Pagination.of(limit=1))


@mark.asyncio
async def test_scope_yields_none_and_binds_the_runtime_to_the_context() -> None:
    async with Jobs.scope(store=opening(MemoryStore())) as yielded:
        assert yielded is None
        assert isinstance(JobsRuntime._context.get(), JobsRuntime)  # pyright: ignore[reportPrivateUsage]

    assert JobsRuntime._context.get(None) is None  # pyright: ignore[reportPrivateUsage]


@mark.asyncio
async def test_runtime_binding_makes_jobs_available_where_the_scope_is_not_entered() -> None:
    store: MemoryStore = MemoryStore()
    async with Jobs.scope(store=opening(store)):
        runtime: JobsRuntime = JobsRuntime._context.get()  # pyright: ignore[reportPrivateUsage]

        # as a request scope of a server runs, in a context the scope is not bound in
        async def requesting() -> Job[Output]:
            with raises(JobsMissing):
                await Jobs.handle(uuid4())

            with JobsBinding(runtime):
                return await Jobs.spawn(double, Request(n=1))

        spawned: Job[Output] = await asyncio.create_task(
            requesting(),
            context=Context(),
        )
        outcome: JobResult | JobError = await settled(store, spawned.identifier)

    assert isinstance(outcome, JobResult)


@mark.asyncio
async def test_nested_bindings_of_one_runtime_restore_each_other() -> None:
    async with Jobs.scope(store=opening(MemoryStore())):
        runtime: JobsRuntime = JobsRuntime._context.get()  # pyright: ignore[reportPrivateUsage]
        with JobsBinding(runtime):
            with JobsBinding(runtime):
                assert JobsRuntime._context.get() is runtime  # pyright: ignore[reportPrivateUsage]

            assert JobsRuntime._context.get() is runtime  # pyright: ignore[reportPrivateUsage]


@mark.asyncio
async def test_concurrency_never_exceeds_the_limit() -> None:
    running: int = 0
    peak: int = 0
    done: int = 0

    @Jobs.register(name="rt_counting")
    async def counting(request: Request) -> Output:
        nonlocal running, peak, done
        running += 1
        peak = max(peak, running)
        await asyncio.sleep(0.02)
        running -= 1
        done += 1
        return Output()

    store: MemoryStore = MemoryStore()
    async with Jobs.scope(store=opening(store), concurrency_limit=2):
        spawned: list[Job[Output]] = [await Jobs.spawn(counting, Request()) for _ in range(6)]
        for job in spawned:
            await settled(store, job.identifier)

    assert done == 6
    assert peak == 2


@mark.asyncio
async def test_a_slow_job_does_not_hold_back_the_others() -> None:
    release: asyncio.Event = asyncio.Event()

    @Jobs.register(name="rt_blocking")
    async def blocking(request: Request) -> Output:
        await release.wait()
        return Output()

    store: MemoryStore = MemoryStore()
    async with Jobs.scope(store=opening(store), concurrency_limit=2):
        slow: Job[Output] = await Jobs.spawn(blocking, Request())
        fast: Job[Output] = await Jobs.spawn(double, Request(n=1))
        await wait_for(settled(store, fast.identifier))
        assert store.jobs[slow.identifier].outcome is None
        release.set()
        await settled(store, slow.identifier)


@mark.asyncio
async def test_the_store_is_open_for_the_scope_and_closed_after() -> None:
    log: list[str] = []
    store: MemoryStore = MemoryStore()

    @asynccontextmanager
    async def tracking() -> AsyncGenerator[JobsStoreSession]:
        log.append("open")
        async with store.open() as session:
            yield session

        log.append("close")

    async with Jobs.scope(store=JobsStore(opening=tracking)):
        assert log == ["open"]

    assert log == ["open", "close"]


@mark.asyncio
async def test_a_failing_body_still_unbinds_the_runtime_and_closes_the_store() -> None:
    closed: list[str] = []
    store: MemoryStore = MemoryStore()

    @asynccontextmanager
    async def tracking() -> AsyncGenerator[JobsStoreSession]:
        async with store.open() as session:
            try:
                yield session

            finally:
                closed.append("close")

    with raises(KeyError):
        async with Jobs.scope(store=JobsStore(opening=tracking)):
            raise KeyError("body")

    assert closed == ["close"]
    assert JobsRuntime._context.get(None) is None  # pyright: ignore[reportPrivateUsage]


@mark.asyncio
async def test_nothing_is_claimed_once_the_scope_exited() -> None:
    store: MemoryStore = MemoryStore()
    async with Jobs.scope(store=opening(store)):
        job: Job[Output] = await Jobs.spawn(double, Request(n=1))
        await settled(store, job.identifier)

    later: UUID = await store.record(JobSpawn(name="rt_double", argument=Request().to_json()))
    await asyncio.sleep(0.05)

    assert store.jobs[later].claims == []


async def outcome_of(
    store: JobsStore,
    identifier: UUID,
) -> JobResult | JobError:
    # a session of its own sees the jobs of the store the scope runs on
    async with store.open() as session, asyncio.timeout(3):
        while True:
            fetched: JobResult | JobError | JobPending | Missing = await session.fetch(
                JobFetch(identifier=identifier)
            )
            if isinstance(fetched, JobResult | JobError):
                return fetched

            await asyncio.sleep(0.005)


@mark.asyncio
async def test_jobs_run_end_to_end_on_the_in_memory_store() -> None:
    store: JobsStore = InMemoryJobsStore()
    async with Jobs.scope(store=store):
        spawned: Job[Output] = await Jobs.spawn(double, Request(n=3))
        outcome: JobResult | JobError = await outcome_of(store, spawned.identifier)
        handle: Job[State] | Missing = await Jobs.handle(spawned.identifier)

    assert isinstance(outcome, JobResult)
    assert Output.from_json(outcome.content) == Output(n=6)
    assert isinstance(handle, Job)
    assert handle.identifier == spawned.identifier


@mark.asyncio
async def test_a_failing_job_is_retried_on_the_in_memory_store() -> None:
    tries: list[int] = []

    @Jobs.register(name="rt_memory_retries", retry_limit=2, retry_delay=0.01)
    async def flaky(request: Request) -> Output:
        tries.append(len(tries) + 1)
        if len(tries) < 3:
            raise ValueError("flaky")

        return Output(n=request.n)

    store: JobsStore = InMemoryJobsStore()
    async with Jobs.scope(store=store):
        spawned: Job[Output] = await Jobs.spawn(flaky, Request(n=5))
        outcome: JobResult | JobError = await outcome_of(store, spawned.identifier)

    assert isinstance(outcome, JobResult)
    assert tries == [1, 2, 3]
    async with store.open() as session:
        page: Paginated[JobSummary] = await session.query(
            JobQuery(pagination=Pagination.of(limit=10))
        )

    (summary,) = page.items
    assert [
        (end.kind, end.detail) if isinstance(end, JobAttemptRetried) else end.kind
        for end in (attempt.end for attempt in summary.attempts)
        if end is not Missing
    ] == [("retried", "ValueError"), ("retried", "ValueError"), "finished"]
    assert summary.status == "finished"


@mark.asyncio
async def test_a_job_past_its_time_limit_fails_on_the_in_memory_store() -> None:
    @Jobs.register(name="rt_memory_times_out", time_limit=0.05)
    async def slow(request: Request) -> Output:
        await asyncio.sleep(10)
        return Output()

    store: JobsStore = InMemoryJobsStore()
    async with Jobs.scope(store=store):
        spawned: Job[Output] = await Jobs.spawn(slow, Request())
        outcome: JobResult | JobError = await outcome_of(store, spawned.identifier)

    assert isinstance(outcome, JobError)
    assert outcome.detail == "TimeoutError"


@mark.asyncio
async def test_shutdown_gives_a_running_job_back_instead_of_failing_it() -> None:
    started: asyncio.Event = asyncio.Event()

    @Jobs.register(name="rt_given_back_at_shutdown")
    async def blocking(request: Request) -> Output:
        started.set()
        await asyncio.sleep(10)
        return Output()

    store: JobsStore = InMemoryJobsStore()
    async with Jobs.scope(store=store):
        job: Job[Output] = await Jobs.spawn(blocking, Request())
        await wait_for(started.wait())

    async with store.open() as session:
        page: Paginated[JobSummary] = await session.query(
            JobQuery(identifiers={job.identifier}, pagination=Pagination.of(limit=1))
        )

    (found,) = page.items
    assert found.status == "pending"
    assert isinstance(found.attempts[-1].end, JobAttemptReturned)


@mark.asyncio
async def test_runtime_applies_validators_of_annotated_argument_and_result() -> None:
    store: MemoryStore = MemoryStore()
    async with Jobs.scope(store=opening(store)):
        accepted: Job[Output] = await Jobs.spawn(annotated, Request(n=2))
        rejected: Job[Output] = await Jobs.spawn(annotated, Request(n=6))
        first: JobResult | JobError = await settled(store, accepted.identifier)
        second: JobResult | JobError = await settled(store, rejected.identifier)

    assert isinstance(first, JobResult)
    assert Output.from_json(first.content) == Output(n=4)
    assert isinstance(second, JobError)


@mark.asyncio
async def test_spawn_stores_the_argument_as_given_not_as_the_validator_made_it() -> None:
    store: MemoryStore = MemoryStore()
    async with Jobs.scope(store=opening(store)):
        spawned: Job[Output] = await Jobs.spawn(annotated, Request(n=2))

    assert store.jobs[spawned.identifier].argument == Request(n=2).to_json()


@mark.asyncio
async def test_spawn_refuses_another_state_class_before_its_validators_convert_it() -> None:
    store: MemoryStore = MemoryStore()
    async with Jobs.scope(store=opening(store)):
        with raises(ValidationError):
            await Jobs.spawn(annotated, Output(n=2))  # pyright: ignore[reportArgumentType]

    assert store.jobs == {}


refusals: list[Request] = []


def _refusing(value: Request) -> Request:
    refusals.append(value)
    raise ValueError("refused")


@Jobs.register(name="rt_refusing_argument", retry_limit=2, retry_delay=0.01)
async def refusing_argument(
    request: Annotated[Request, Verifier(_refusing)],
) -> Output:
    return Output(n=request.n)


@mark.asyncio
async def test_spawn_raises_for_an_argument_refused_by_its_verifier() -> None:
    refusals.clear()
    store: MemoryStore = MemoryStore()
    async with Jobs.scope(store=opening(store)):
        with raises(ValidationError):
            await Jobs.spawn(refusing_argument, Request(n=1))

    assert store.jobs == {}


@mark.asyncio
async def test_stored_argument_refused_by_its_verifier_fails_without_retries() -> None:
    refusals.clear()
    store: MemoryStore = MemoryStore()
    async with Jobs.scope(store=opening(store)):
        identifier: UUID = await store.record(
            JobSpawn(name="rt_refusing_argument", argument=Request(n=1).to_json())
        )
        outcome: JobResult | JobError = await settled(store, identifier)

    assert isinstance(outcome, JobError)
    assert outcome.detail == "ValidationError"
    assert len(refusals) == 1


@mark.asyncio
async def test_stored_argument_refused_at_execution_is_logged_without_its_message(
    caplog: LogCaptureFixture,
) -> None:
    refusals.clear()
    store: MemoryStore = MemoryStore()
    with caplog.at_level(logging.ERROR):
        async with Jobs.scope(store=opening(store)):
            identifier: UUID = await store.record(
                JobSpawn(name="rt_refusing_argument", argument=Request(n=1).to_json())
            )
            await settled(store, identifier)

    assert "ValidationError" in caplog.text
    assert str(identifier) in caplog.text
    assert "refused" not in caplog.text


@mark.parametrize("concurrency_limit", (-1, True, False))
@mark.asyncio
async def test_concurrency_limit_out_of_range_is_refused_before_the_store_opens(
    concurrency_limit: Any,
) -> None:
    opened: list[bool] = []

    @asynccontextmanager
    async def opening_store() -> AsyncGenerator[JobsStoreSession]:
        opened.append(True)
        async with MemoryStore().open() as session:
            yield session

    with raises(ValueError, match="concurrency_limit"):
        async with Jobs.scope(
            store=JobsStore(opening=opening_store),
            concurrency_limit=concurrency_limit,
        ):
            pass

    assert opened == []
