import asyncio
from collections.abc import AsyncGenerator, Collection, Mapping, Set
from contextlib import asynccontextmanager
from typing import Any, final
from uuid import UUID, uuid4

from pytest import mark

from haiway import State
from haiway.context.jobs import (
    JobError,
    JobRequest,
    JobResult,
    JobRetry,
    Jobs,
    JobsStore,
    JobsStoreSession,
    JobStatus,
    JobSummary,
)
from haiway.types import Missing
from haiway.utils.pagination import Paginated, Pagination


class Request(State):
    n: int = 0


class Output(State):
    n: int = 0


@final
class Claim:
    def __init__(
        self,
        runner: UUID,
        limit: float,
    ) -> None:
        self.runner: UUID = runner
        self.limit: float = limit
        self.retry: float | None = None  # loop time of the retry once given back


@final
class Stored:
    def __init__(
        self,
        name: str,
        argument: str,
    ) -> None:
        self.name: str = name
        self.argument: str = argument
        self.claims: list[Claim] = []
        self.retries: list[JobRetry] = []
        self.outcome: JobResult | JobError | None = None


@final
class MemoryStore:
    """A store of the test, claimable after a give back once its delay passed."""

    def __init__(self) -> None:
        self.jobs: dict[UUID, Stored] = {}

    async def record(
        self,
        name: str,
        argument: str,
    ) -> UUID:
        identifier: UUID = uuid4()
        self.jobs[identifier] = Stored(name, argument)
        return identifier

    async def claim(
        self,
        runner: UUID,
        limits: Mapping[str, float],
    ) -> JobRequest | None:
        now: float = asyncio.get_running_loop().time()
        for identifier, job in self.jobs.items():
            if job.outcome is not None or job.name not in limits:
                continue

            if job.claims and (job.claims[-1].retry is None or job.claims[-1].retry > now):
                continue  # running, the tests never let a deadline pass

            job.claims.append(Claim(runner, limits[job.name]))
            return JobRequest(
                name=job.name,
                identifier=identifier,
                content=job.argument,
                attempt=len(job.claims),
            )

        return None

    async def release(
        self,
        runner: UUID,
        result: JobResult | JobError | JobRetry,
    ) -> None:
        job: Stored = self.jobs[result.identifier]
        assert job.outcome is None
        assert job.claims[-1].runner == runner
        assert job.claims[-1].retry is None
        match result:
            case JobRetry():
                job.retries.append(result)
                job.claims[-1].retry = asyncio.get_running_loop().time() + result.delay

            case outcome:
                job.outcome = outcome

    async def fetch(
        self,
        identifier: UUID,
    ) -> JobResult | JobError | Missing:
        job: Stored | None = self.jobs.get(identifier)
        if job is None or job.outcome is None:
            return Missing

        return job.outcome

    async def query(
        self,
        identifiers: Set[UUID] | None,
        names: Collection[str] | None,
        statuses: Collection[JobStatus] | None,
        pagination: Pagination,
    ) -> Paginated[JobSummary]:
        raise NotImplementedError

    @asynccontextmanager
    async def open(self) -> AsyncGenerator[JobsStoreSession]:
        yield JobsStoreSession(
            recording=self.record,
            claiming=self.claim,
            releasing=self.release,
            fetching=self.fetch,
            querying=self.query,
        )


async def settled(
    store: MemoryStore,
    identifier: UUID,
) -> JobResult | JobError:
    async with asyncio.timeout(5):
        while True:
            outcome: Any = store.jobs[identifier].outcome
            if outcome is not None:
                return outcome

            await asyncio.sleep(0.001)


async def run_job(
    job: Any,
    argument: State,
) -> tuple[MemoryStore, Stored, JobResult | JobError]:
    store: MemoryStore = MemoryStore()
    async with Jobs.scope(store=JobsStore(opening=store.open)):
        spawned = await Jobs.spawn(job, argument)
        outcome: JobResult | JobError = await settled(store, spawned.identifier)

    return store, store.jobs[spawned.identifier], outcome


@mark.asyncio
async def test_finished_job_is_released_with_its_result() -> None:
    @Jobs.register(name="executor_finishes", time_limit=7)
    async def finishes(request: Request) -> Output:
        return Output(n=request.n + 1)

    _, stored, outcome = await run_job(finishes, Request(n=1))

    assert isinstance(outcome, JobResult)
    assert Output.from_json(outcome.content) == Output(n=2)
    assert [claim.limit for claim in stored.claims] == [7.0]
    assert stored.retries == []


@mark.asyncio
async def test_failed_job_is_given_back_until_it_succeeds() -> None:
    delays: list[tuple[int, str]] = []

    def delay(attempt: int, exc: Exception) -> float:
        delays.append((attempt, type(exc).__name__))
        return 0.01

    @Jobs.register(name="executor_retries", retry_limit=3, retry_delay=delay)
    async def flaky(request: Request) -> Output:
        if len(delays) < 2:
            raise ValueError("flaky")

        return Output(n=request.n)

    _, stored, outcome = await run_job(flaky, Request(n=3))

    assert isinstance(outcome, JobResult)
    assert len(stored.claims) == 3
    assert delays == [(1, "ValueError"), (2, "ValueError")]
    assert [retry.delay for retry in stored.retries] == [0.01, 0.01]


@mark.asyncio
async def test_failed_job_fails_once_retries_are_exhausted() -> None:
    @Jobs.register(name="executor_exhausts", retry_limit=2)
    async def failing(request: Request) -> Output:
        raise ValueError("always")

    _, stored, outcome = await run_job(failing, Request())

    assert isinstance(outcome, JobError)
    assert outcome.detail == "ValueError"
    assert len(stored.claims) == 3
    assert len(stored.retries) == 2


@mark.asyncio
async def test_failure_not_caught_is_never_retried() -> None:
    @Jobs.register(name="executor_not_caught", retry_limit=2, retry_catching=KeyError)
    async def failing(request: Request) -> Output:
        raise ValueError("not retried")

    _, stored, outcome = await run_job(failing, Request())

    assert isinstance(outcome, JobError)
    assert outcome.detail == "ValueError"
    assert len(stored.claims) == 1


@mark.asyncio
async def test_job_past_its_time_limit_fails_with_timeout() -> None:
    @Jobs.register(name="executor_times_out", time_limit=0.05)
    async def slow(request: Request) -> Output:
        await asyncio.sleep(10)
        return Output()

    _, stored, outcome = await run_job(slow, Request())

    assert isinstance(outcome, JobError)
    assert outcome.detail == "TimeoutError"
    assert len(stored.claims) == 1


@mark.asyncio
async def test_job_past_its_time_limit_is_retried() -> None:
    @Jobs.register(name="executor_times_out_retried", time_limit=0.05, retry_limit=1)
    async def slow(request: Request) -> Output:
        await asyncio.sleep(10)
        return Output()

    _, stored, outcome = await run_job(slow, Request())

    assert isinstance(outcome, JobError)
    assert outcome.detail == "TimeoutError"
    assert len(stored.claims) == 2


@mark.asyncio
async def test_time_limit_turned_into_another_exception_still_fails_with_timeout() -> None:
    @Jobs.register(name="executor_converts_timeout", time_limit=0.05)
    async def converting(request: Request) -> Output:
        try:
            await asyncio.sleep(10)

        except asyncio.CancelledError:
            raise ValueError("converted") from None

        return Output()

    _, _, outcome = await run_job(converting, Request())

    assert isinstance(outcome, JobError)
    assert outcome.detail == "TimeoutError"


@mark.asyncio
async def test_result_past_the_time_limit_fails_with_timeout() -> None:
    @Jobs.register(name="executor_ignores_timeout", time_limit=0.05)
    async def ignoring(request: Request) -> Output:
        try:
            await asyncio.sleep(10)

        except asyncio.CancelledError:
            pass

        return Output()

    _, _, outcome = await run_job(ignoring, Request())

    assert isinstance(outcome, JobError)
    assert outcome.detail == "TimeoutError"


@mark.asyncio
async def test_undecodable_argument_is_never_retried() -> None:
    @Jobs.register(name="executor_undecodable", retry_limit=3)
    async def job(request: Request) -> Output:
        return Output()

    store: MemoryStore = MemoryStore()
    async with Jobs.scope(store=JobsStore(opening=store.open)):
        identifier: UUID = await store.record(name="executor_undecodable", argument='{"n":"x"}')
        outcome: JobResult | JobError = await settled(store, identifier)

    assert isinstance(outcome, JobError)
    assert len(store.jobs[identifier].claims) == 1


@mark.asyncio
async def test_job_running_at_shutdown_fails_as_cancelled() -> None:
    started: asyncio.Event = asyncio.Event()

    @Jobs.register(name="executor_shutdown", retry_limit=3)
    async def blocking(request: Request) -> Output:
        started.set()
        try:
            await asyncio.sleep(10)

        except asyncio.CancelledError:
            raise ValueError("converted") from None

        return Output()

    store: MemoryStore = MemoryStore()
    async with Jobs.scope(store=JobsStore(opening=store.open)):
        spawned = await Jobs.spawn(blocking, Request())
        await asyncio.wait_for(started.wait(), 5)

    outcome: JobResult | JobError | None = store.jobs[spawned.identifier].outcome
    assert isinstance(outcome, JobError)
    assert outcome.detail == "CancelledError"
    assert len(store.jobs[spawned.identifier].claims) == 1


@mark.asyncio
async def test_failing_retry_setting_fails_the_job_and_keeps_the_runtime_running() -> None:
    def delay(attempt: int, exc: Exception) -> float:
        raise KeyError("delay")

    @Jobs.register(name="executor_broken_delay", retry_limit=1, retry_delay=delay)
    async def failing(request: Request) -> Output:
        raise ValueError("retried")

    @Jobs.register(name="executor_after_broken_delay")
    async def finishes(request: Request) -> Output:
        return Output(n=request.n)

    store: MemoryStore = MemoryStore()
    async with Jobs.scope(store=JobsStore(opening=store.open)):
        broken = await Jobs.spawn(failing, Request())
        failed: JobResult | JobError = await settled(store, broken.identifier)
        following = await Jobs.spawn(finishes, Request(n=5))
        finished: JobResult | JobError = await settled(store, following.identifier)

    assert isinstance(failed, JobError)
    assert failed.detail == "KeyError"
    assert isinstance(finished, JobResult)


@mark.asyncio
async def test_invalid_retry_delay_fails_the_job() -> None:
    @Jobs.register(name="executor_negative_delay", retry_limit=1, retry_delay=-1.0)
    async def failing(request: Request) -> Output:
        raise ValueError("retried")

    _, stored, outcome = await run_job(failing, Request())

    assert isinstance(outcome, JobError)
    assert outcome.detail == "ValueError"
    assert stored.retries == []


async def run_interrupted(
    job: Any,
    *,
    interrupted: int,
) -> tuple[Stored, JobResult | JobError]:
    store: MemoryStore = MemoryStore()
    identifier: UUID = await store.record(name=job.name, argument=Request().to_json())
    for _ in range(interrupted):  # claims of a crashed runtime, claimable again
        claim: Claim = Claim(uuid4(), 1.0)
        claim.retry = 0.0
        store.jobs[identifier].claims.append(claim)

    async with Jobs.scope(store=JobsStore(opening=store.open)):
        outcome: JobResult | JobError = await settled(store, identifier)

    return store.jobs[identifier], outcome


@mark.asyncio
async def test_interrupted_claims_count_as_tries() -> None:
    runs: list[int] = []

    @Jobs.register(name="executor_interrupted_within_limit", retry_limit=1)
    async def job(request: Request) -> Output:
        runs.append(request.n)
        return Output()

    stored, outcome = await run_interrupted(job, interrupted=1)

    assert isinstance(outcome, JobResult)
    assert len(runs) == 1
    assert len(stored.claims) == 2


@mark.asyncio
async def test_job_whose_tries_were_used_up_by_interrupted_claims_fails_without_running() -> None:
    runs: list[int] = []

    @Jobs.register(name="executor_interrupted_past_limit", retry_limit=1)
    async def job(request: Request) -> Output:
        runs.append(request.n)
        return Output()

    stored, outcome = await run_interrupted(job, interrupted=2)

    assert isinstance(outcome, JobError)
    assert outcome.detail == "TimeoutError"
    assert runs == []
    assert len(stored.claims) == 3
