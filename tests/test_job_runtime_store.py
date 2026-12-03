import asyncio
from collections.abc import AsyncGenerator, Set
from contextlib import asynccontextmanager
from datetime import timedelta
from uuid import UUID

from pytest import mark, raises

from haiway import (
    JobNotFound,
    JobStoreFailure,
    JobTimeLimitExceeded,
    ObservabilityLevel,
    Pagination,
    State,
    ctx,
)
from haiway.context.jobs import (
    InMemoryJobStore,
    JobFailure,
    JobRequest,
    JobResult,
    Jobs,
    JobStatus,
    JobStore,
    JobStoreSession,
    JobSummary,
)
from haiway.types import Missing
from haiway.utils.pagination import Paginated
from tests.job_helpers import Output, Recording, Request, eventually, expiring, wait_for


class Faults:
    """Operations of a store which fail, by name, as many times as asked."""

    def __init__(self) -> None:
        self.remaining: dict[str, int] = {}
        # names whose claims fail, whatever the other operations do
        self.claims: set[str] = set()
        self.releases: list[JobResult | JobFailure] = []
        self.runners: list[UUID] = []

    def fail(self, operation: str, times: int = 1_000_000) -> None:
        self.remaining[operation] = times

    def check(self, operation: str) -> None:
        if self.remaining.get(operation, 0) > 0:
            self.remaining[operation] -= 1
            raise RuntimeError(f"secret-{operation}")


def faulty(store: JobStore, faults: Faults) -> JobStore:
    @asynccontextmanager
    async def opening() -> AsyncGenerator[JobStoreSession]:
        async with store.open() as session:

            async def recording(name: str, argument: str) -> UUID:
                faults.check("record")
                return await session.recording(name=name, argument=argument)

            async def claiming(runner: UUID, name: str, time_limit: float) -> JobRequest | None:
                faults.check("claim")
                if name in faults.claims:
                    raise RuntimeError(f"secret-claim-{name}")

                faults.runners.append(runner)
                return await session.claiming(runner=runner, name=name, time_limit=time_limit)

            async def releasing(runner: UUID, result: JobResult | JobFailure) -> None:
                faults.check("release")
                await session.releasing(runner=runner, result=result)
                faults.releases.append(result)

            async def querying(
                identifiers: Set[UUID] | None,
                names: Set[str] | None,
                statuses: Set[JobStatus] | None,
                pagination: Pagination,
            ) -> Paginated[JobSummary]:
                faults.check("query")
                return await session.querying(
                    identifiers=identifiers,
                    names=names,
                    statuses=statuses,
                    pagination=pagination,
                )

            async def result_fetching(identifier: UUID) -> JobResult | JobFailure | Missing:
                faults.check("fetch")
                return await session.result_fetching(identifier)

            yield JobStoreSession(
                recording=recording,
                claiming=claiming,
                releasing=releasing,
                querying=querying,
                result_fetching=result_fetching,
            )

    return JobStore(opening=opening)


@Jobs.register(name="st_failing_claim")
async def failing_claim(request: Request) -> Output:
    return Output()


@Jobs.register(name="st_double")
async def double(request: Request) -> Output:
    return Output(n=request.n * 2)


@mark.asyncio
async def test_a_store_failing_to_record_fails_the_spawn() -> None:
    faults = Faults()
    async with Jobs.scope(store=faulty(InMemoryJobStore(), faults)):
        faults.fail("record")

        with raises(JobStoreFailure) as failure:
            await Jobs.spawn(double, Request())

        assert "secret" not in str(failure.value)
        assert isinstance(failure.value.__cause__, RuntimeError)


@mark.asyncio
async def test_a_store_failing_to_query_fails_the_reads() -> None:
    faults = Faults()
    async with Jobs.scope(store=faulty(InMemoryJobStore(), faults)):
        job = await Jobs.spawn(double, Request())
        await wait_for(job.outcome())
        faults.fail("query")

        with raises(JobStoreFailure) as failure:
            await Jobs.lookup(job.identifier)

        assert "secret" not in str(failure.value)

        with raises(JobStoreFailure):
            await job.status()

        with raises(JobStoreFailure):
            await Jobs.listing(Pagination.of(limit=1))


@mark.asyncio
async def test_a_store_failing_to_fetch_fails_the_outcome() -> None:
    faults = Faults()
    async with Jobs.scope(store=faulty(InMemoryJobStore(), faults)):
        job = await Jobs.spawn(double, Request())
        faults.fail("fetch")

        with raises(JobStoreFailure) as failure:
            await wait_for(job.outcome())

        assert "secret" not in str(failure.value)
        assert isinstance(failure.value.__cause__, RuntimeError)


@mark.asyncio
async def test_a_token_the_store_rejects_is_a_value_error_of_the_caller() -> None:
    async with Jobs.scope(store=InMemoryJobStore()):
        with raises(ValueError) as failure:
            await Jobs.listing(Pagination.of(limit=1, token="unknown"))

        assert not isinstance(failure.value, JobStoreFailure)


@mark.asyncio
@mark.parametrize("limit", (0, -1, 1001))
async def test_a_page_limit_out_of_range_is_refused_before_the_store(limit: int) -> None:
    faults = Faults()
    faults.fail("query")
    async with Jobs.scope(store=faulty(InMemoryJobStore(), faults)):
        with raises(ValueError) as failure:
            await Jobs.listing(Pagination.of(limit=limit))

        assert not isinstance(failure.value, JobStoreFailure)
        assert faults.remaining["query"] == 1_000_000


@mark.asyncio
async def test_any_other_error_of_the_store_query_is_a_store_failure() -> None:
    faults = Faults()
    faults.fail("query")
    async with Jobs.scope(store=faulty(InMemoryJobStore(), faults)):
        with raises(JobStoreFailure):
            await Jobs.listing(Pagination.of(limit=1))


@mark.asyncio
async def test_a_failing_claim_is_logged_by_type_and_does_not_end_the_runtime() -> None:
    faults = Faults()
    faults.fail("claim", times=3)
    recording = Recording()
    async with Jobs.scope(
        store=faulty(InMemoryJobStore(), faults),
        observability=recording.observability,
    ):
        job = await Jobs.spawn(double, Request(n=2))

        assert await wait_for(job.outcome(), timeout=5) == Output(n=4)

    messages = recording.messages(level=ObservabilityLevel.ERROR, containing="claim")
    assert len(messages) == 3
    assert all("RuntimeError" in message for message in messages)
    assert not any("secret" in record.message for record in recording.records)


@mark.asyncio
async def test_a_claim_failing_for_one_name_does_not_stop_the_round() -> None:
    faults = Faults()
    faults.claims.add("st_failing_claim")
    async with Jobs.scope(store=faulty(InMemoryJobStore(), faults)):
        stuck = await Jobs.spawn(failing_claim, Request())
        job = await Jobs.spawn(double, Request(n=3))

        assert await wait_for(job.outcome(), timeout=5) == Output(n=6)
        assert await stuck.status() == "pending"


@mark.asyncio
async def test_a_failing_release_is_logged_and_the_job_is_reclaimed_after_its_deadline() -> None:
    faults = Faults()
    faults.fail("release", times=1)
    recording = Recording()
    calls: list[int] = []

    @Jobs.register(name="work", time_limit=0.2)
    async def work(request: Request) -> Output:
        calls.append(request.n)
        return Output(n=len(calls))

    async with Jobs.scope(
        store=faulty(expiring(InMemoryJobStore(), 0.2), faults),
        observability=recording.observability,
    ):
        job = await Jobs.spawn(work, Request(n=1))

        assert await wait_for(job.outcome(), timeout=5) == Output(n=2)

    assert calls == [1, 1]
    messages = recording.messages(level=ObservabilityLevel.ERROR, containing="release")
    assert len(messages) == 1
    assert "RuntimeError" in messages[0]
    assert "work" in messages[0]
    assert not any("secret" in record.message for record in recording.records)


@mark.asyncio
async def test_the_records_of_the_runtime_never_carry_arguments_results_or_messages() -> None:
    class Secret(State):
        value: str

    recording = Recording()

    @Jobs.register(name="failing")
    async def failing(request: Secret) -> None:
        raise ValueError("secret-message")

    @Jobs.register(name="succeeding")
    async def succeeding(request: Secret) -> Secret:
        return Secret(value="secret-result")

    async with Jobs.scope(
        store=InMemoryJobStore(),
        observability=recording.observability,
    ):
        for job in (
            await Jobs.spawn(failing, Secret(value="secret-argument")),
            await Jobs.spawn(succeeding, Secret(value="secret-argument")),
        ):
            try:
                await wait_for(job.outcome())

            except Exception:  # nosec: B110
                pass

    assert not any("secret" in record.message for record in recording.records)


@mark.asyncio
async def test_a_spawn_inside_a_scope_is_recorded_at_debug() -> None:
    recording = Recording()
    async with Jobs.scope(store=InMemoryJobStore()):
        async with ctx.scope("caller", observability=recording.observability):
            job = await Jobs.spawn(double, Request())

        await wait_for(job.outcome())

    assert recording.messages(level=ObservabilityLevel.DEBUG, scope="caller") == [
        f"Job st_double spawned: {job.identifier}"
    ]


class Mode(State):
    value: str = "default"


@mark.asyncio
async def test_a_job_runs_in_the_snapshot_of_the_runtime_not_of_the_spawner() -> None:
    seen: list[str] = []

    @Jobs.register(name="seeing")
    async def seeing(request: Request) -> None:
        seen.append(ctx.state(Mode).value)

    with ctx.updating(Mode(value="snapshot")):
        async with Jobs.scope(store=InMemoryJobStore()):
            with ctx.updating(Mode(value="later")):
                async with ctx.scope("spawner", Mode(value="spawner")):
                    job = await Jobs.spawn(seeing, Request())

                await wait_for(job.outcome())

    assert seen == ["snapshot"]


@mark.asyncio
async def test_a_job_runs_in_a_scope_named_after_it() -> None:
    recording = Recording()
    async with Jobs.scope(
        store=InMemoryJobStore(),
        observability=recording.observability,
    ):
        job = await Jobs.spawn(double, Request())
        await wait_for(job.outcome())

    entered = recording.scopes("st_double")
    assert entered
    assert entered[0].scope.is_root


@mark.asyncio
async def test_each_claim_has_a_runner_of_its_own() -> None:
    faults = Faults()
    async with Jobs.scope(store=faulty(InMemoryJobStore(), faults)):
        for number in range(3):
            job = await Jobs.spawn(double, Request(n=number))
            await wait_for(job.outcome())

        summaries = await Jobs.listing(Pagination.of(limit=10), names={"st_double"})

    runners = [attempt.runner for summary in summaries for attempt in summary.attempts]
    assert len(runners) == 3
    assert len(set(runners)) == 3


@mark.asyncio
async def test_the_late_release_of_an_expired_claim_is_not_accepted_after_a_reclaim() -> None:
    faults = Faults()
    ends = [asyncio.Event(), asyncio.Event()]
    runs: list[int] = []

    @Jobs.register(name="st_fenced", time_limit=60)
    async def fenced(request: Request) -> Output:
        runs.append(len(runs) + 1)
        number: int = runs[-1]
        await ends[number - 1].wait()
        return Output(n=number)

    # the first claim expires while its run goes on, the second one lasts
    async with Jobs.scope(store=faulty(expiring(InMemoryJobStore(), 0.1, 60), faults)):
        job = await Jobs.spawn(fenced, Request())

        # reclaimed by this same runtime once the first claim expired
        await eventually(lambda: len(runs) == 2, timeout=5)
        ends[0].set()
        await eventually(lambda: len(faults.releases) == 1)

        # the release of the first claim came while the second one holds the job
        assert await job.status() == "pending"
        ends[1].set()
        assert await wait_for(job.outcome()) == Output(n=2)

        summary = (await Jobs.listing(Pagination.of(limit=10), names={"st_fenced"}))[0]
        assert len(summary.attempts) == 2
        assert summary.attempts[0].runner != summary.attempts[1].runner


@mark.asyncio
async def test_the_claim_of_the_store_outlives_the_time_limit_enforced_by_the_runtime() -> None:
    @Jobs.register(name="st_limited", time_limit=0.1)
    async def limited(request: Request) -> Output:
        await asyncio.sleep(10)
        return Output()

    async with Jobs.scope(store=InMemoryJobStore()):
        job = await Jobs.spawn(limited, Request())

        with raises(JobTimeLimitExceeded):
            await wait_for(job.outcome())

        summary = (await Jobs.listing(Pagination.of(limit=10), names={"st_limited"}))[0]

    attempt = summary.attempts[0]
    assert summary.status == "failed"
    # released by the runtime well before the store would let the claim expire
    assert attempt.deadline - attempt.started > timedelta(seconds=5)
    assert attempt.deadline - attempt.started < timedelta(seconds=6)
    assert summary.updated < attempt.deadline


def vanishing(store: JobStore, gone: list[UUID]) -> JobStore:
    # a custom store which stops knowing the jobs it was told are gone
    @asynccontextmanager
    async def opening() -> AsyncGenerator[JobStoreSession]:
        async with store.open() as session:

            async def querying(
                identifiers: Set[UUID] | None,
                names: Set[str] | None,
                statuses: Set[JobStatus] | None,
                pagination: Pagination,
            ) -> Paginated[JobSummary]:
                if identifiers is not None and identifiers & set(gone):
                    return Paginated((), pagination=pagination)

                return await session.querying(
                    identifiers=identifiers,
                    names=names,
                    statuses=statuses,
                    pagination=pagination,
                )

            yield JobStoreSession(
                recording=session.recording,
                claiming=session.claiming,
                releasing=session.releasing,
                querying=querying,
                result_fetching=session.result_fetching,
            )

    return JobStore(opening=opening)


@mark.asyncio
async def test_a_job_the_store_lost_while_waiting_raises_not_found() -> None:
    gone: list[UUID] = []
    store = InMemoryJobStore()
    async with store.open() as session:
        identifier = await session.record(name="st_unclaimed", argument="{}")

    async with Jobs.scope(store=vanishing(store, gone)):
        job = await Jobs.lookup(identifier)
        assert job is not None
        waiting = asyncio.ensure_future(job.outcome())
        await asyncio.sleep(0.3)
        assert not waiting.done()
        gone.append(identifier)

        with raises(JobNotFound):
            await wait_for(waiting, timeout=5)
