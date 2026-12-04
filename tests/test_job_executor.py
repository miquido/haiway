import asyncio
from collections.abc import AsyncGenerator, Sequence
from contextlib import asynccontextmanager
from logging import getLogger
from typing import Any
from uuid import UUID, uuid4

from pytest import mark, raises

from haiway import LoggerObservability, Observability, ObservabilityLink, State, ctx
from haiway.context import ContextIdentifier, ScopeKind
from haiway.context.jobs import (
    MAXIMUM_TIME_LIMIT,
    JobError,
    JobRequest,
    JobResult,
    Jobs,
    JobsStore,
    JobsStoreSession,
)
from haiway.context.jobs.executor import JobsExecutor
from haiway.context.jobs.types import (
    JobClaim,
    JobContentRejected,
    JobFinish,
    JobRelease,
    JobSpawn,
)
from haiway.types import Missing
from tests.job_helpers import Claim, MemoryStore, Output, Request, Stored, settled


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
        identifier: UUID = await store.record(
            JobSpawn(name="executor_undecodable", argument='{"n":"x"}')
        )
        outcome: JobResult | JobError = await settled(store, identifier)

    assert isinstance(outcome, JobError)
    assert len(store.jobs[identifier].claims) == 1


@mark.asyncio
async def test_job_running_at_shutdown_is_given_back_not_counted() -> None:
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

    stored: Stored = store.jobs[spawned.identifier]
    assert stored.outcome is None  # the job is not settled
    assert stored.returns == 1
    assert [claim.returned for claim in stored.claims] == [True]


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
    def negative(attempt: int, exc: Exception) -> float:
        return -1.0

    @Jobs.register(name="executor_negative_delay", retry_limit=1, retry_delay=negative)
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
    identifier: UUID = await store.record(JobSpawn(name=job.name, argument=Request().to_json()))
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


class Interrupting(BaseException):
    pass


@mark.asyncio
async def test_job_raising_a_base_exception_fails_and_keeps_the_runtime_running() -> None:
    @Jobs.register(name="executor_base_exception", retry_limit=2)
    async def interrupting(request: Request) -> Output:
        raise Interrupting()

    @Jobs.register(name="executor_after_base_exception")
    async def finishes(request: Request) -> Output:
        return Output(n=request.n)

    store: MemoryStore = MemoryStore()
    async with Jobs.scope(store=JobsStore(opening=store.open)):
        interrupted = await Jobs.spawn(interrupting, Request())
        failed: JobResult | JobError = await settled(store, interrupted.identifier)
        following = await Jobs.spawn(finishes, Request(n=5))
        finished: JobResult | JobError = await settled(store, following.identifier)

    assert isinstance(failed, JobError)
    assert failed.detail == "Interrupting"
    assert len(store.jobs[interrupted.identifier].claims) == 1  # never retried
    assert isinstance(finished, JobResult)


@mark.asyncio
async def test_job_returning_after_the_cancellation_of_the_shutdown_is_given_back() -> None:
    started: asyncio.Event = asyncio.Event()

    @Jobs.register(name="executor_swallows_shutdown")
    async def swallowing(request: Request) -> Output:
        started.set()
        try:
            await asyncio.sleep(10)

        except asyncio.CancelledError:
            pass

        return Output(n=42)

    store: MemoryStore = MemoryStore()
    async with Jobs.scope(store=JobsStore(opening=store.open)):
        spawned = await Jobs.spawn(swallowing, Request())
        await asyncio.wait_for(started.wait(), 5)

    stored: Stored = store.jobs[spawned.identifier]
    assert stored.outcome is None  # its result is not taken
    assert stored.returns == 1


class SlowRelease(MemoryStore):
    def __init__(self) -> None:
        super().__init__()
        self.releasing: asyncio.Event = asyncio.Event()
        self.closed: bool = False

    async def release(self, release: JobRelease) -> None:
        self.releasing.set()
        await asyncio.sleep(0.1)
        assert not self.closed
        await super().release(release)

    @asynccontextmanager
    async def open(self) -> AsyncGenerator[JobsStoreSession]:
        async with super().open() as session:
            yield session

        self.closed = True


@mark.asyncio
async def test_outcome_being_released_at_shutdown_is_stored_before_the_store_closes() -> None:
    @Jobs.register(name="executor_released_at_shutdown")
    async def finishes(request: Request) -> Output:
        return Output(n=request.n)

    store: SlowRelease = SlowRelease()
    async with Jobs.scope(store=JobsStore(opening=store.open)):
        spawned = await Jobs.spawn(finishes, Request(n=3))
        await asyncio.wait_for(store.releasing.wait(), 5)

    outcome: JobResult | JobError | None = store.jobs[spawned.identifier].outcome
    assert isinstance(outcome, JobResult)
    assert Output.from_json(outcome.content) == Output(n=3)


class Other(State):
    text: str = "other"


@mark.asyncio
async def test_job_returning_another_result_type_fails_with_type_error() -> None:
    @Jobs.register(name="executor_wrong_result")
    async def wrong(request: Request) -> Output:
        return Other()  # pyright: ignore[reportReturnType]

    _, stored, outcome = await run_job(wrong, Request())

    assert isinstance(outcome, JobError)
    assert outcome.detail == "TypeError"
    assert len(stored.claims) == 1


@mark.asyncio
async def test_tasks_spawned_by_a_job_are_joined_within_its_try() -> None:
    finished: list[str] = []

    async def child() -> None:
        await asyncio.sleep(0.02)
        finished.append("child")

    @Jobs.register(name="executor_spawns_child")
    async def spawning(request: Request) -> Output:
        ctx.spawn(child)
        return Output()

    async with ctx.scope("app"):
        _, _, outcome = await run_job(spawning, Request())
        assert finished == ["child"]

    assert isinstance(outcome, JobResult)


@mark.asyncio
async def test_failure_of_a_task_spawned_by_a_job_fails_the_job_not_the_application() -> None:
    async def child() -> None:
        raise ValueError("child")

    @Jobs.register(name="executor_failing_child")
    async def spawning(request: Request) -> Output:
        ctx.spawn(child)
        await asyncio.sleep(0.02)
        return Output()

    async with ctx.scope("app"):
        _, _, outcome = await run_job(spawning, Request())

    assert isinstance(outcome, JobError)


def linked_scopes(
    entered: list[tuple[str, ScopeKind, Sequence[ObservabilityLink]]],
) -> Observability:
    base: Observability = LoggerObservability(getLogger("tests.job_executor"))

    def scope_entering(
        scope: ContextIdentifier,
        /,
        *,
        links: Sequence[ObservabilityLink],
    ) -> str:
        entered.append((scope.name, scope.kind, tuple(links)))
        return base.scope_entering(scope, links=links)

    return Observability(
        trace_identifying=base.trace_identifying,
        log_recording=base.log_recording,
        event_recording=base.event_recording,
        metric_recording=base.metric_recording,
        attributes_recording=base.attributes_recording,
        scope_entering=scope_entering,
        scope_exiting=base.scope_exiting,
        trace_context_encoding=base.trace_context_encoding,
        level_checking=base.level_checking,
    )


@mark.asyncio
async def test_try_of_a_job_runs_in_a_new_trace_linked_to_the_spawning_scope() -> None:
    traces: dict[str, str] = {}
    entered: list[tuple[str, ScopeKind, Sequence[ObservabilityLink]]] = []

    @Jobs.register(name="executor_linked")
    async def linked(request: Request) -> Output:
        traces["job"] = ctx.trace_id()
        return Output()

    store: MemoryStore = MemoryStore()
    async with ctx.scope("app", observability=linked_scopes(entered)):
        async with Jobs.scope(store=JobsStore(opening=store.open)):
            async with ctx.scope("request"):
                traces["request"] = ctx.trace_id()
                spawner: ContextIdentifier = ContextIdentifier.current()
                spawned = await Jobs.spawn(linked, Request())

            outcome = await settled(store, spawned.identifier)

    assert isinstance(outcome, JobResult)
    assert traces["job"] != traces["request"]
    (_, kind, links) = next(entry for entry in entered if entry[0] == "executor_linked")
    assert kind == "consumer"
    (link,) = links
    assert link.scope_id == spawner.scope_id
    assert link.trace_id.hex == traces["request"]


@mark.asyncio
async def test_job_recorded_without_origin_runs_its_try_without_links() -> None:
    entered: list[tuple[str, ScopeKind, Sequence[ObservabilityLink]]] = []

    @Jobs.register(name="executor_unlinked")
    async def unlinked(request: Request) -> Output:
        return Output()

    store: MemoryStore = MemoryStore()
    async with ctx.scope("app", observability=linked_scopes(entered)):
        async with Jobs.scope(store=JobsStore(opening=store.open)):
            identifier: UUID = await store.record(
                JobSpawn(name=unlinked.name, argument=Request().to_json(), origin=Missing)
            )
            outcome = await settled(store, identifier)

    assert isinstance(outcome, JobResult)
    assert [links for name, _, links in entered if name == "executor_unlinked"] == [()]


@mark.asyncio
async def test_job_spawned_outside_of_any_scope_is_recorded_without_origin() -> None:
    @Jobs.register(name="executor_spawned_bare")
    async def bare(request: Request) -> Output:
        return Output()

    store: MemoryStore = MemoryStore()
    async with Jobs.scope(store=JobsStore(opening=store.open)):
        spawned = await Jobs.spawn(bare, Request())
        outcome = await settled(store, spawned.identifier)

    assert isinstance(outcome, JobResult)
    assert store.jobs[spawned.identifier].origin is Missing


class RejectingFinish(MemoryStore):
    def __init__(self) -> None:
        super().__init__()
        self.rejected: list[JobRelease] = []

    async def release(self, release: JobRelease) -> None:
        if isinstance(release.outcome, JobFinish):
            self.rejected.append(release)
            raise JobContentRejected("Store cannot hold the content")

        await super().release(release)


@mark.asyncio
async def test_result_the_store_rejects_fails_the_job_without_running_it_again() -> None:
    runs: list[int] = []

    @Jobs.register(name="executor_rejected_result", retry_limit=3)
    async def finishes(request: Request) -> Output:
        runs.append(request.n)
        return Output(n=request.n)

    store: RejectingFinish = RejectingFinish()
    async with Jobs.scope(store=JobsStore(opening=store.open)):
        spawned = await Jobs.spawn(finishes, Request(n=1))
        outcome: JobResult | JobError = await settled(store, spawned.identifier)

    assert isinstance(outcome, JobError)
    assert outcome.detail == "JobContentRejected"
    assert runs == [1]
    assert len(store.rejected) == 1
    assert len(store.jobs[spawned.identifier].claims) == 1


@mark.asyncio
async def test_retry_delay_above_the_maximum_fails_the_job_with_value_error() -> None:
    def beyond(attempt: int, exc: Exception) -> float:
        return MAXIMUM_TIME_LIMIT + 1.0

    @Jobs.register(name="executor_delay_above_maximum", retry_limit=3, retry_delay=beyond)
    async def failing(request: Request) -> Output:
        raise KeyError("retried")

    _, stored, outcome = await run_job(failing, Request())

    assert isinstance(outcome, JobError)
    assert outcome.detail == "ValueError"
    assert stored.retries == []
    assert len(stored.claims) == 1


class SlowClaim(MemoryStore):
    def __init__(self) -> None:
        super().__init__()
        self.claimed: asyncio.Event = asyncio.Event()

    async def claim(self, claim: JobClaim) -> JobRequest | None:
        request: JobRequest | None = await super().claim(claim)
        self.claimed.set()
        await asyncio.sleep(0.2)  # the response is on its way
        return request


@mark.asyncio
async def test_worker_cancelled_twice_during_a_claim_still_gives_the_request_back() -> None:
    @Jobs.register(name="executor_cancelled_during_claim")
    async def job(request: Request) -> Output:
        return Output()

    store: SlowClaim = SlowClaim()
    identifier: UUID = await store.record(
        JobSpawn(name="executor_cancelled_during_claim", argument=Request().to_json())
    )
    async with store.open() as session:
        executor: JobsExecutor = JobsExecutor(store=session, concurrency_limit=1)
        worker: asyncio.Task[Any] = asyncio.create_task(
            executor._claim(uuid4())  # pyright: ignore[reportPrivateUsage]
        )
        await asyncio.wait_for(store.claimed.wait(), 5)

        worker.cancel()
        await asyncio.sleep(0.02)  # the claim is still in flight
        worker.cancel()
        with raises(asyncio.CancelledError):
            await worker

        await asyncio.wait_for(
            asyncio.gather(*executor._releases),  # pyright: ignore[reportPrivateUsage]
            5,
        )

    stored: Stored = store.jobs[identifier]
    assert stored.outcome is None
    assert stored.returns == 1
    assert [claim.returned for claim in stored.claims] == [True]


@mark.asyncio
async def test_cancellation_raised_by_the_retry_delay_fails_the_job_without_running_it_again() -> (
    None
):
    runs: list[int] = []

    def delay(attempt: int, exc: Exception) -> float:
        raise asyncio.CancelledError()

    @Jobs.register(name="executor_delay_cancelled", retry_limit=1, retry_delay=delay)
    async def failing(request: Request) -> Output:
        runs.append(1)
        raise ValueError("retried")

    _, stored, outcome = await run_job(failing, Request())

    assert isinstance(outcome, JobError)
    assert outcome.detail == "CancelledError"
    assert runs == [1]
    assert stored.returns == 0
    assert len(stored.claims) == 1
