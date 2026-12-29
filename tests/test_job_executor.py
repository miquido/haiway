import asyncio
import json
import logging
from collections.abc import AsyncGenerator, Awaitable, Callable, Mapping, Sequence
from contextlib import asynccontextmanager
from itertools import pairwise
from logging import getLogger
from typing import Any, override
from uuid import UUID, uuid4

from pytest import LogCaptureFixture, MonkeyPatch, approx, mark, raises

from haiway import (
    LoggerObservability,
    Observability,
    ObservabilityAttribute,
    ObservabilityLevel,
    ObservabilityLink,
    State,
    ctx,
)
from haiway.context import ContextIdentifier, ScopeKind
from haiway.context.jobs import (
    MAXIMUM_TIME_LIMIT,
    InMemoryJobsStore,
    Job,
    JobError,
    JobRequest,
    JobResult,
    Jobs,
    JobsStore,
    JobsStoreSession,
)
from haiway.context.jobs import executor as executor_module
from haiway.context.jobs.executor import JobsExecutor
from haiway.context.jobs.registration import JobFunction, JobsRegistry
from haiway.context.jobs.runtime import JobsRuntime
from haiway.context.jobs.types import (
    JobClaim,
    JobClaimWait,
    JobContentRejected,
    JobFinish,
    JobRelease,
    JobReturn,
    JobSpawn,
)
from haiway.types import Missing
from tests.job_helpers import Claim, MemoryStore, Output, Request, Stored, settled


async def run_job[Argument: State, Result: State](
    job: JobFunction[Argument, Result],
    argument: Argument,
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
async def test_result_past_the_time_limit_is_released_as_the_result() -> None:
    @Jobs.register(name="executor_ignores_timeout", time_limit=0.05)
    async def ignoring(request: Request) -> Output:
        try:
            await asyncio.sleep(10)

        except asyncio.CancelledError:
            pass

        return Output(n=9)

    _, stored, outcome = await run_job(ignoring, Request())

    assert isinstance(outcome, JobResult)
    assert Output.from_json(outcome.content) == Output(n=9)
    assert stored.retries == []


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
    assert outcome.detail == "ValidationError"
    assert stored.retries == []


async def run_interrupted(
    job: JobFunction[Request, Output],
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
async def test_job_returning_after_the_cancellation_of_the_shutdown_is_finished() -> None:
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
    # its result is taken, not given back to run the job again
    assert isinstance(stored.outcome, JobResult)
    assert json.loads(stored.outcome.content) == {"n": 42}
    assert stored.returns == 0


class SlowRelease(MemoryStore):
    def __init__(self) -> None:
        super().__init__()
        self.releasing: asyncio.Event = asyncio.Event()
        self.closed: bool = False

    @override
    async def release(self, release: JobRelease) -> None:
        self.releasing.set()
        await asyncio.sleep(0.1)
        assert not self.closed
        await super().release(release)

    @asynccontextmanager
    @override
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
        return Other()  # ty: ignore[invalid-explicit-return]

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
async def test_try_of_a_job_records_through_the_prepared_observability() -> None:
    entered: list[tuple[str, ScopeKind, Sequence[ObservabilityLink]]] = []
    traces: dict[str, str] = {}

    @Jobs.register(name="executor_prepared")
    async def prepared(request: Request) -> Output:
        traces["job"] = ctx.trace_id()
        return Output()

    store: MemoryStore = MemoryStore()
    async with Jobs.scope(
        store=JobsStore(opening=store.open),
        observability=lambda: linked_scopes(entered),
    ):
        async with ctx.scope("request"):
            traces["request"] = ctx.trace_id()
            spawner: ContextIdentifier = ContextIdentifier.current()
            spawned = await Jobs.spawn(prepared, Request())

        outcome = await settled(store, spawned.identifier)

    assert isinstance(outcome, JobResult)
    assert [name for name, _, _ in entered] == ["executor_prepared"]
    (_, kind, links) = entered[0]
    assert kind == "consumer"
    (link,) = links
    assert link.scope_id == spawner.scope_id
    assert link.trace_id.hex == traces["request"]


@mark.asyncio
async def test_try_of_a_job_records_the_identifier_of_the_job_as_an_attribute() -> None:
    recorded: list[tuple[str, Mapping[str, Any]]] = []

    def observability() -> Observability:
        base: Observability = LoggerObservability(getLogger("tests.job_executor"))

        def attributes_recording(
            scope: ContextIdentifier,
            /,
            level: ObservabilityLevel,
            attributes: Mapping[str, ObservabilityAttribute],
        ) -> None:
            recorded.append((scope.name, attributes))

        return Observability(
            trace_identifying=base.trace_identifying,
            log_recording=base.log_recording,
            event_recording=base.event_recording,
            metric_recording=base.metric_recording,
            attributes_recording=attributes_recording,
            scope_entering=base.scope_entering,
            scope_exiting=base.scope_exiting,
            trace_context_encoding=base.trace_context_encoding,
            level_checking=base.level_checking,
        )

    @Jobs.register(name="executor_identified")
    async def identified(request: Request) -> Output:
        return Output()

    store: MemoryStore = MemoryStore()
    async with Jobs.scope(store=JobsStore(opening=store.open), observability=observability):
        spawned = await Jobs.spawn(identified, Request())
        outcome = await settled(store, spawned.identifier)

    assert isinstance(outcome, JobResult)
    assert recorded == [("executor_identified", {"job.id": str(spawned.identifier)})]


@mark.asyncio
async def test_observability_is_prepared_for_each_try_including_retries() -> None:
    prepared: list[None] = []
    runs: list[None] = []

    def preparing() -> Observability:
        prepared.append(None)
        return linked_scopes([])

    @Jobs.register(name="executor_prepared_retries", retry_limit=2, retry_delay=0)
    async def flaky(request: Request) -> Output:
        runs.append(None)
        if len(runs) < 3:
            raise ValueError("flaky")

        return Output()

    store: MemoryStore = MemoryStore()
    async with Jobs.scope(store=JobsStore(opening=store.open), observability=preparing):
        spawned = await Jobs.spawn(flaky, Request())
        outcome: JobResult | JobError = await settled(store, spawned.identifier)

    assert isinstance(outcome, JobResult)
    assert len(runs) == 3
    assert len(prepared) == 3


@mark.asyncio
async def test_prepared_observability_wins_over_the_one_of_the_jobs_scope() -> None:
    outer: list[tuple[str, ScopeKind, Sequence[ObservabilityLink]]] = []
    inner: list[tuple[str, ScopeKind, Sequence[ObservabilityLink]]] = []

    @Jobs.register(name="executor_prepared_wins")
    async def winning(request: Request) -> Output:
        return Output()

    store: MemoryStore = MemoryStore()
    async with ctx.scope("app", observability=linked_scopes(outer)):
        async with Jobs.scope(
            store=JobsStore(opening=store.open),
            observability=lambda: linked_scopes(inner),
        ):
            spawned = await Jobs.spawn(winning, Request())
            outcome: JobResult | JobError = await settled(store, spawned.identifier)

    assert isinstance(outcome, JobResult)
    assert [name for name, _, _ in inner] == ["executor_prepared_wins"]
    assert "executor_prepared_wins" not in [name for name, _, _ in outer]


@mark.asyncio
async def test_failing_observability_preparation_is_logged_and_fails_the_try_by_its_policy(
    caplog: LogCaptureFixture,
) -> None:
    prepared: list[None] = []
    runs: list[None] = []

    def preparing() -> Observability:
        prepared.append(None)
        raise KeyError("preparing")

    @Jobs.register(name="executor_prepared_failing", retry_limit=1, retry_delay=0)
    async def never(request: Request) -> Output:
        runs.append(None)
        return Output()

    store: MemoryStore = MemoryStore()
    with caplog.at_level(logging.ERROR):
        async with Jobs.scope(store=JobsStore(opening=store.open), observability=preparing):
            spawned = await Jobs.spawn(never, Request())
            outcome: JobResult | JobError = await settled(store, spawned.identifier)

    assert isinstance(outcome, JobError)
    assert outcome.detail == "KeyError"
    assert runs == []
    assert len(prepared) == 2  # the try and its retry
    assert (
        caplog.text.count(f"Preparing observability of job {spawned.identifier} failed: KeyError")
        == 2
    )
    assert "'preparing'" not in caplog.text  # the type only, never the message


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

    @override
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
async def test_retry_delay_above_the_maximum_fails_the_job_with_validation_error() -> None:
    def beyond(attempt: int, exc: Exception) -> float:
        return MAXIMUM_TIME_LIMIT + 1.0

    @Jobs.register(name="executor_delay_above_maximum", retry_limit=3, retry_delay=beyond)
    async def failing(request: Request) -> Output:
        raise KeyError("retried")

    _, stored, outcome = await run_job(failing, Request())

    assert isinstance(outcome, JobError)
    assert outcome.detail == "ValidationError"
    assert stored.retries == []
    assert len(stored.claims) == 1


class SlowClaim(MemoryStore):
    def __init__(self) -> None:
        super().__init__()
        self.claimed: asyncio.Event = asyncio.Event()

    @override
    async def claim(self, claim: JobClaim) -> JobRequest | None:
        request: JobRequest | None = await super().claim(claim)
        self.claimed.set()
        await asyncio.sleep(0.2)  # the response is on its way
        return request


@mark.asyncio
async def test_worker_cancelled_twice_during_a_claim_still_gives_the_request_back(
    monkeypatch: MonkeyPatch,
) -> None:
    async def finishes(request: Request) -> Output:
        return Output()

    job: JobFunction[Request, Output] = JobFunction(
        finishes,
        name="executor_cancelled_during_claim",
        time_limit=60,
    )
    # the only registered job, so the claim waits for the store up to its time limit
    monkeypatch.setattr(JobsRegistry, "_registry", {job.name: job})
    store: SlowClaim = SlowClaim()
    identifier: UUID = await store.record(
        JobSpawn(name="executor_cancelled_during_claim", argument=Request().to_json())
    )
    async with store.open() as session:
        executor: JobsExecutor = JobsRuntime(  # noqa: SLF001
            store=session,
            concurrency_limit=1,
            observability=None,
        )._executor
        worker: asyncio.Task[Any] = asyncio.create_task(executor._claim(uuid4()))  # noqa: SLF001
        await asyncio.wait_for(store.claimed.wait(), 5)

        worker.cancel()
        await asyncio.sleep(0.02)  # the claim is still in flight
        worker.cancel()
        with raises(asyncio.CancelledError):
            await worker

        # the claim goes on without the worker, and gives back what it got
        await asyncio.wait_for(
            asyncio.gather(*executor._claims),  # noqa: SLF001
            5,
        )
        await asyncio.wait_for(
            asyncio.gather(*executor._releases),  # noqa: SLF001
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


@mark.parametrize("operation", ("spawn", "handle", "result", "cancel_requested"))
@mark.asyncio
async def test_job_using_the_runtime_when_stopped_by_the_shutdown_is_given_back(
    operation: str,
) -> None:
    started: asyncio.Event = asyncio.Event()
    used: list[str] = []

    @Jobs.register(name=f"executor_shutdown_child_{operation}")
    async def child(request: Request) -> Output:
        return Output()

    @Jobs.register(name=f"executor_shutdown_using_{operation}")
    async def using(request: Request) -> Output:
        spawned: Job[Output] = await Jobs.spawn(child, Request())
        started.set()
        try:
            await asyncio.sleep(10)

        except asyncio.CancelledError:
            match operation:
                case "spawn":
                    await Jobs.spawn(child, Request())

                case "handle":
                    await Jobs.handle(spawned.identifier)

                case "result":
                    await spawned.result()

                case _:
                    await Jobs.cancel_requested()

            used.append(operation)
            raise

        return Output()

    store: MemoryStore = MemoryStore()
    async with Jobs.scope(store=JobsStore(opening=store.open)):
        spawned = await Jobs.spawn(using, Request())
        await asyncio.wait_for(started.wait(), 5)

    stored: Stored = store.jobs[spawned.identifier]
    assert used == [operation]
    assert stored.outcome is None  # given back, not failed
    assert stored.returns == 1
    assert [claim.returned for claim in stored.claims] == [True]


@mark.parametrize("variant", ("cancel_then_sleep", "cancel_then_return", "raise_cancelled"))
@mark.asyncio
async def test_job_cancelling_its_own_task_fails_once_and_the_runtime_keeps_running(
    variant: str,
) -> None:
    runs: list[str] = []

    @Jobs.register(name=f"executor_self_cancelling_{variant}")
    async def cancelling(request: Request) -> Output:
        runs.append(variant)
        task: asyncio.Task[Any] | None = asyncio.current_task()
        assert task is not None
        match variant:
            case "cancel_then_sleep":
                task.cancel()
                await asyncio.sleep(0)

            case "cancel_then_return":
                task.cancel()

            case _:
                raise asyncio.CancelledError()

        return Output()

    @Jobs.register(name=f"executor_after_self_cancelling_{variant}")
    async def finishes(request: Request) -> Output:
        return Output(n=request.n)

    store: MemoryStore = MemoryStore()
    async with Jobs.scope(store=JobsStore(opening=store.open), concurrency_limit=1):
        cancelled = await Jobs.spawn(cancelling, Request())
        failed: JobResult | JobError = await settled(store, cancelled.identifier)
        following = await Jobs.spawn(finishes, Request(n=5))
        finished: JobResult | JobError = await settled(store, following.identifier)

    assert isinstance(failed, JobError)
    assert failed.detail == "CancelledError"
    assert runs == [variant]
    assert len(store.jobs[cancelled.identifier].claims) == 1
    assert store.jobs[cancelled.identifier].returns == 0
    assert isinstance(finished, JobResult)


class FailingRelease(MemoryStore):
    def __init__(self, failures: int) -> None:
        super().__init__()
        self.failures: int = failures
        self.attempts: list[float] = []

    @override
    async def release(self, release: JobRelease) -> None:
        self.attempts.append(asyncio.get_running_loop().time())
        if len(self.attempts) <= self.failures:
            raise ConnectionError("store unavailable")

        await super().release(release)


@mark.asyncio
async def test_release_the_store_fails_is_retried_until_stored() -> None:
    @Jobs.register(name="executor_release_retried")
    async def finishes(request: Request) -> Output:
        return Output(n=request.n)

    store: FailingRelease = FailingRelease(failures=2)
    async with Jobs.scope(store=JobsStore(opening=store.open)):
        spawned = await Jobs.spawn(finishes, Request(n=4))
        outcome: JobResult | JobError = await settled(store, spawned.identifier)

    assert isinstance(outcome, JobResult)
    assert Output.from_json(outcome.content) == Output(n=4)
    assert len(store.attempts) == 3
    assert len(store.jobs[spawned.identifier].claims) == 1


@mark.asyncio
async def test_release_is_retried_only_until_the_deadline_of_its_claim(
    monkeypatch: MonkeyPatch,
) -> None:
    monkeypatch.setattr(executor_module, "_RELEASE_TIME_MIN", 0.0)

    @Jobs.register(name="executor_release_until_deadline", time_limit=0.3)
    async def finishes(request: Request) -> Output:
        return Output(n=request.n)

    store: FailingRelease = FailingRelease(failures=1_000)
    async with Jobs.scope(store=JobsStore(opening=store.open)):
        spawned = await Jobs.spawn(finishes, Request(n=4))
        async with asyncio.timeout(5):
            while len(store.attempts) < 2:  # retried
                await asyncio.sleep(0.005)

        await asyncio.sleep(0.6)  # past the deadline of the claim
        attempts: int = len(store.attempts)
        await asyncio.sleep(0.3)
        assert len(store.attempts) == attempts  # given up

    assert store.attempts[-1] - store.attempts[0] < 0.3
    assert store.jobs[spawned.identifier].outcome is None


@mark.asyncio
async def test_release_past_the_deadline_of_its_claim_is_retried_for_a_while(
    monkeypatch: MonkeyPatch,
) -> None:
    monkeypatch.setattr(executor_module, "_RELEASE_TIME_MIN", 1.0)

    @Jobs.register(name="executor_late_release_retried", time_limit=0.05)
    async def finishes(request: Request) -> Output:
        return Output(n=request.n)

    store: FailingRelease = FailingRelease(failures=3)
    async with Jobs.scope(store=JobsStore(opening=store.open)):
        spawned = await Jobs.spawn(finishes, Request(n=4))
        outcome: JobResult | JobError = await settled(store, spawned.identifier)

    assert isinstance(outcome, JobResult)
    assert len(store.attempts) == 4
    assert store.attempts[-1] - store.attempts[0] > 0.05  # past the deadline of the claim


class SlowSucceedingRelease(MemoryStore):
    @override
    async def release(self, release: JobRelease) -> None:
        await asyncio.sleep(0.01)  # a store answering over a network
        await super().release(release)


@mark.asyncio
async def test_release_of_a_try_past_its_time_limit_is_stored() -> None:
    runs: list[int] = []

    @Jobs.register(name="executor_timed_out_released", time_limit=0.05, retry_limit=1)
    async def slow(request: Request) -> Output:
        runs.append(1)
        if len(runs) == 1:
            await asyncio.sleep(10)

        return Output(n=request.n)

    store: SlowSucceedingRelease = SlowSucceedingRelease()
    async with Jobs.scope(store=JobsStore(opening=store.open)):
        spawned = await Jobs.spawn(slow, Request(n=6))
        outcome: JobResult | JobError = await settled(store, spawned.identifier)

    assert isinstance(outcome, JobResult)
    assert [retry.detail for retry in store.jobs[spawned.identifier].retries] == ["TimeoutError"]
    assert len(store.jobs[spawned.identifier].claims) == 2


class StalledClaim(MemoryStore):
    def __init__(self) -> None:
        super().__init__()
        self.calls: int = 0
        self.stalled: asyncio.Event = asyncio.Event()

    @override
    async def claim(self, claim: JobClaim) -> JobRequest | None:
        self.calls += 1
        if self.calls == 1:
            self.stalled.set()
            await asyncio.Event().wait()  # never answers

        return await super().claim(claim)


@mark.asyncio
async def test_shutdown_abandons_a_stalled_claim_after_a_short_wait(
    monkeypatch: MonkeyPatch,
) -> None:
    monkeypatch.setattr(executor_module, "_SHUTDOWN_GRACE", 0.1, raising=False)

    @Jobs.register(name="executor_stalled_claim_at_shutdown")  # something to claim
    async def job(request: Request) -> Output:
        return Output()

    store: StalledClaim = StalledClaim()
    async with asyncio.timeout(5):
        async with Jobs.scope(store=JobsStore(opening=store.open), concurrency_limit=1):
            await asyncio.wait_for(store.stalled.wait(), 5)

    assert store.calls == 1


class StalledRelease(MemoryStore):
    def __init__(self) -> None:
        super().__init__()
        self.releasing: asyncio.Event = asyncio.Event()

    @override
    async def release(self, release: JobRelease) -> None:
        self.releasing.set()
        await asyncio.Event().wait()  # never answers


@mark.asyncio
async def test_shutdown_abandons_a_stalled_release_after_a_short_wait(
    monkeypatch: MonkeyPatch,
) -> None:
    monkeypatch.setattr(executor_module, "_SHUTDOWN_GRACE", 0.1, raising=False)

    @Jobs.register(name="executor_stalled_release")
    async def finishes(request: Request) -> Output:
        return Output(n=request.n)

    store: StalledRelease = StalledRelease()
    async with asyncio.timeout(5):
        async with Jobs.scope(store=JobsStore(opening=store.open)):
            spawned = await Jobs.spawn(finishes, Request(n=1))
            await asyncio.wait_for(store.releasing.wait(), 5)

    assert store.jobs[spawned.identifier].outcome is None


@mark.asyncio
async def test_unexpected_end_of_the_executor_is_logged(
    monkeypatch: MonkeyPatch,
    caplog: LogCaptureFixture,
) -> None:
    async def failing(self: JobsExecutor, runner: UUID) -> None:
        raise RuntimeError("broken")

    monkeypatch.setattr(JobsExecutor, "_claim", failing)
    with caplog.at_level(logging.ERROR):
        async with Jobs.scope(store=JobsStore(opening=MemoryStore().open)):
            async with asyncio.timeout(5):
                while "Jobs executor stopped unexpectedly" not in caplog.text:
                    await asyncio.sleep(0.005)

    assert "RuntimeError" in caplog.text


class InterruptingStore(MemoryStore):
    def __init__(self, signal: type[BaseException]) -> None:
        super().__init__()
        self.signal: type[BaseException] = signal

    @override
    async def claim(self, claim: JobClaim) -> JobRequest | None:
        raise self.signal()

    @override
    async def release(self, release: JobRelease) -> None:
        raise self.signal()


@mark.asyncio
@mark.parametrize("signal", (KeyboardInterrupt, SystemExit, Interrupting))
async def test_claiming_lets_an_interrupt_through(signal: type[BaseException]) -> None:
    # only an Exception is a failure of the store, anything else is not caught
    store: InterruptingStore = InterruptingStore(signal)
    async with store.open() as session:
        executor: JobsExecutor = JobsRuntime(  # noqa: SLF001
            store=session,
            concurrency_limit=1,
            observability=None,
        )._executor
        with raises(signal):
            await executor._claiming(  # noqa: SLF001
                uuid4(),
                {"executor_interrupted": 60.0},
                claimed=asyncio.get_running_loop().time(),
            )


@mark.asyncio
@mark.parametrize("signal", (KeyboardInterrupt, SystemExit, Interrupting))
async def test_releasing_lets_an_interrupt_through(signal: type[BaseException]) -> None:
    store: InterruptingStore = InterruptingStore(signal)
    async with store.open() as session:
        executor: JobsExecutor = JobsRuntime(  # noqa: SLF001
            store=session,
            concurrency_limit=1,
            observability=None,
        )._executor
        with raises(signal):
            await executor._releasing(  # noqa: SLF001
                JobRelease(runner=uuid4(), identifier=uuid4(), outcome=JobReturn()),
                deadline=asyncio.get_running_loop().time() + 60.0,
            )


@mark.asyncio
async def test_shutdown_cancelled_meanwhile_raises_the_cancellation() -> None:
    started: asyncio.Event = asyncio.Event()

    @Jobs.register(name="executor_shutdown_cancelled")
    async def lingering(request: Request) -> Output:
        started.set()
        try:
            await asyncio.sleep(10)

        except asyncio.CancelledError:
            await asyncio.sleep(0.1)  # winds down slowly
            raise

        return Output()

    store: MemoryStore = MemoryStore()
    async with store.open() as session:
        runtime: JobsRuntime = JobsRuntime(
            store=session,
            concurrency_limit=1,
            observability=None,
        )
        await runtime._startup()  # noqa: SLF001
        spawned: Job[Output] = await runtime.spawn(lingering, Request())
        await asyncio.wait_for(started.wait(), 5)
        shutdown: asyncio.Task[None] = asyncio.create_task(runtime._shutdown())  # noqa: SLF001
        await asyncio.sleep(0.02)
        shutdown.cancel()
        with raises(asyncio.CancelledError):
            await shutdown

        async with asyncio.timeout(5):
            while store.jobs[spawned.identifier].returns == 0:
                await asyncio.sleep(0.005)


def recording_sleep(
    monkeypatch: MonkeyPatch,
    delays: list[float],
    *,
    blocking_after: int,
    on_delay: Callable[[int], Awaitable[object]] | None = None,
) -> None:
    # the backoff of the claimer as it is asked for, without waiting - past `blocking_after`
    # delays it blocks until cancelled, so the list stays as recorded
    async def sleep(delay: float) -> None:
        delays.append(delay)
        if on_delay is not None:
            await on_delay(len(delays))

        if len(delays) >= blocking_after:
            await asyncio.Event().wait()

        await asyncio.sleep(0)

    monkeypatch.setattr(executor_module, "sleep", sleep)


class ReturningAtOnce(MemoryStore):
    """A store whose wait never waits, as for a job another claim holds."""

    def __init__(self) -> None:
        super().__init__()
        self.claims: int = 0
        self.waits: int = 0

    @override
    async def claim(self, claim: JobClaim) -> JobRequest | None:
        self.claims += 1
        return await super().claim(claim)

    @override
    async def await_claimable(self, wait: JobClaimWait) -> None:
        self.waits += 1


@mark.asyncio
async def test_claimer_backs_off_after_waits_returning_at_once_and_resets_once_it_gets_a_job(
    monkeypatch: MonkeyPatch,
) -> None:
    @Jobs.register(name="executor_backoff_reset")
    async def finishes(request: Request) -> Output:
        return Output(n=request.n)

    store: ReturningAtOnce = ReturningAtOnce()
    delays: list[float] = []
    claims: list[int] = []
    spawned: list[UUID] = []

    async def on_delay(count: int) -> None:
        claims.append(store.claims)
        if count == 7:  # the next claim gets a job
            spawned.append(
                await store.record(JobSpawn(name=finishes.name, argument=Request(n=1).to_json()))
            )

    recording_sleep(monkeypatch, delays, blocking_after=9, on_delay=on_delay)
    async with Jobs.scope(store=JobsStore(opening=store.open), concurrency_limit=1):
        async with asyncio.timeout(5):
            while len(delays) < 9:
                await asyncio.sleep(0.001)

    # the first wait follows the first empty claim at once, every later claim the backoff after
    # the one before: never more than one claim and one wait in each delay
    assert delays == approx([0.05, 0.1, 0.2, 0.4, 0.8, 1.6, 2.0, 0.05, 0.1], abs=0.01)
    assert claims == [1, 2, 3, 4, 5, 6, 7, 9, 10]
    assert store.waits == 9
    assert isinstance(store.jobs[spawned[0]].outcome, JobResult)


class WakingEvery(MemoryStore):
    """A store whose wait returns every period, as for wakes of jobs other runtimes take."""

    def __init__(self, period: float) -> None:
        super().__init__()
        self.period: float = period
        self.claimed: list[float] = []  # the loop times of the claims

    @override
    async def claim(self, claim: JobClaim) -> JobRequest | None:
        self.claimed.append(asyncio.get_running_loop().time())
        return await super().claim(claim)

    @override
    async def await_claimable(self, wait: JobClaimWait) -> None:
        await asyncio.sleep(self.period)


@mark.asyncio
@mark.parametrize("period", (0.1, 0.3))
async def test_claims_follow_the_backoff_not_the_wakes_of_the_store(period: float) -> None:
    @Jobs.register(name="executor_woken_often")
    async def finishes(request: Request) -> Output:
        return Output(n=request.n)

    store: WakingEvery = WakingEvery(period)
    async with Jobs.scope(store=JobsStore(opening=store.open), concurrency_limit=1):
        await asyncio.sleep(2.0)

    # each claim finding nothing is followed by the next one no sooner than the backoff, however
    # often the store wakes the claimer: 2 seconds pass once a claim found nothing 6 times
    gaps: list[float] = [later - earlier for earlier, later in pairwise(store.claimed)]
    assert len(gaps) >= 4
    for gap, delay in zip(gaps, (0.05, 0.1, 0.2, 0.4, 0.8, 1.6), strict=False):
        assert gap >= delay - 0.005


class CountingClaims:
    """The in-memory store, counting the claims made through it."""

    def __init__(self) -> None:
        self.store: JobsStore = InMemoryJobsStore()
        self.claims: int = 0

    @asynccontextmanager
    async def open(self) -> AsyncGenerator[JobsStoreSession]:
        async with self.store.open() as session:

            async def claiming(claim: JobClaim) -> JobRequest | None:
                self.claims += 1
                return await session.claim(claim)

            yield session.updating(claiming=claiming)


@mark.asyncio
async def test_idle_runtime_claims_nothing_until_a_job_is_spawned() -> None:
    started: asyncio.Event = asyncio.Event()

    @Jobs.register(name="executor_idle")
    async def finishes(request: Request) -> Output:
        started.set()
        return Output(n=request.n)

    store: CountingClaims = CountingClaims()
    async with Jobs.scope(store=JobsStore(opening=store.open), concurrency_limit=1):
        await asyncio.sleep(0.5)  # polling would claim 4 times by now
        assert store.claims == 1

        await Jobs.spawn(finishes, Request())
        # woken by the spawn, no backoff - a 2 second poll would take much longer
        await asyncio.wait_for(started.wait(), 0.5)
        await asyncio.sleep(0.5)
        assert store.claims == 3  # the one which found the job, and the one after it


@mark.asyncio
async def test_retried_job_starts_again_at_the_time_of_its_retry() -> None:
    starts: list[float] = []

    @Jobs.register(name="executor_retried_on_time", retry_limit=1, retry_delay=0.5)
    async def retried(request: Request) -> Output:
        starts.append(asyncio.get_running_loop().time())
        if len(starts) == 1:
            raise ValueError("first try")

        return Output(n=request.n)

    async with Jobs.scope(store=InMemoryJobsStore()):
        job: Job[Output] = await Jobs.spawn(retried, Request(n=3))
        assert await asyncio.wait_for(job.wait(), 5) == Output(n=3)

    # polling would start it on its next claim after the retry: 0.75 seconds after the first try
    assert 0.5 <= starts[1] - starts[0] < 0.7


class NeverReturning(MemoryStore):
    """A store whose wait never notices a job: only the bound of the runtime ends it."""

    def __init__(self) -> None:
        super().__init__()
        self.waiting: asyncio.Event = asyncio.Event()

    @override
    async def await_claimable(self, wait: JobClaimWait) -> None:
        self.waiting.set()
        await asyncio.Event().wait()


@mark.asyncio
async def test_wait_of_the_claimer_is_bounded_and_claims_after_it(
    monkeypatch: MonkeyPatch,
) -> None:
    @Jobs.register(name="executor_wait_bounded")
    async def finishes(request: Request) -> Output:
        return Output(n=request.n)

    monkeypatch.setattr(executor_module, "STORE_WAIT_MAX", 0.1)
    store: NeverReturning = NeverReturning()
    async with Jobs.scope(store=JobsStore(opening=store.open), concurrency_limit=1):
        await asyncio.wait_for(store.waiting.wait(), 5)
        spawned = await Jobs.spawn(finishes, Request(n=4))
        outcome: JobResult | JobError = await settled(store, spawned.identifier)

    assert isinstance(outcome, JobResult)


class FailingWait(MemoryStore):
    def __init__(self, failures: int, failure: BaseException) -> None:
        super().__init__()
        self.failures: int = failures
        self.failure: BaseException = failure
        self.calls: int = 0

    @override
    async def await_claimable(self, wait: JobClaimWait) -> None:
        self.calls += 1
        if self.calls <= self.failures:
            raise self.failure

        await super().await_claimable(wait)


@mark.asyncio
async def test_wait_failures_are_backed_off_and_logged_first_and_once_waiting_recovers(
    monkeypatch: MonkeyPatch,
    caplog: LogCaptureFixture,
) -> None:
    @Jobs.register(name="executor_wait_failures_logged")
    async def finishes(request: Request) -> Output:
        return Output(n=request.n)

    store: FailingWait = FailingWait(3, ConnectionError("store unavailable"))
    delays: list[float] = []
    recording_sleep(monkeypatch, delays, blocking_after=1_000)
    with caplog.at_level(logging.DEBUG):
        async with Jobs.scope(store=JobsStore(opening=store.open), concurrency_limit=1):
            async with asyncio.timeout(5):
                while store.calls < 4:
                    await asyncio.sleep(0.001)

            spawned = await Jobs.spawn(finishes, Request(n=2))
            outcome: JobResult | JobError = await settled(store, spawned.identifier)

    assert isinstance(outcome, JobResult)
    assert delays[:3] == approx([0.05, 0.1, 0.2], abs=0.01)
    assert [
        (record.levelno, record.getMessage())
        for record in caplog.records
        if record.getMessage().startswith("Waiting for claimable jobs")
    ] == [
        (logging.ERROR, "Waiting for claimable jobs failed: ConnectionError"),
        (logging.DEBUG, "Waiting for claimable jobs failed again: ConnectionError"),
        (logging.DEBUG, "Waiting for claimable jobs failed again: ConnectionError"),
        (logging.INFO, "Waiting for claimable jobs succeeded again after 3 failures"),
    ]
    assert "store unavailable" not in caplog.text


@mark.asyncio
async def test_store_raising_a_cancellation_from_a_wait_is_backed_off_like_a_failure(
    monkeypatch: MonkeyPatch,
    caplog: LogCaptureFixture,
) -> None:
    @Jobs.register(name="executor_wait_cancelled_by_store")
    async def finishes(request: Request) -> Output:
        return Output(n=request.n)

    store: FailingWait = FailingWait(2, asyncio.CancelledError())
    delays: list[float] = []
    recording_sleep(monkeypatch, delays, blocking_after=1_000)
    with caplog.at_level(logging.ERROR):
        async with Jobs.scope(store=JobsStore(opening=store.open), concurrency_limit=1):
            async with asyncio.timeout(5):
                while store.calls < 3:
                    await asyncio.sleep(0.001)

            spawned = await Jobs.spawn(finishes, Request(n=2))
            outcome: JobResult | JobError = await settled(store, spawned.identifier)

    assert isinstance(outcome, JobResult)
    assert delays[:2] == approx([0.05, 0.1], abs=0.01)
    assert caplog.text.count("Store raised a cancellation waiting for claimable jobs") == 2
    assert "Jobs executor" not in caplog.text  # still running


class FailingOnCancellation(MemoryStore):
    """A store whose wait ends the cancellation of the shutdown with another failure."""

    def __init__(self) -> None:
        super().__init__()
        self.waiting: asyncio.Event = asyncio.Event()
        self.calls: int = 0

    @override
    async def await_claimable(self, wait: JobClaimWait) -> None:
        self.calls += 1
        if self.calls > 1:
            # waiting again after the shutdown, which would wait for it forever - ended here, so
            # the test fails instead of hanging
            raise asyncio.CancelledError()

        self.waiting.set()
        try:
            await asyncio.Event().wait()

        except asyncio.CancelledError:
            raise ConnectionError("closed while waiting") from None


@mark.asyncio
async def test_shutdown_ends_a_wait_the_store_ends_with_another_failure(
    caplog: LogCaptureFixture,
) -> None:
    @Jobs.register(name="executor_wait_failing_on_cancellation")  # something to wait for
    async def job(request: Request) -> Output:
        return Output()

    store: FailingOnCancellation = FailingOnCancellation()
    with caplog.at_level(logging.ERROR):
        async with asyncio.timeout(5):
            async with Jobs.scope(store=JobsStore(opening=store.open), concurrency_limit=1):
                await asyncio.wait_for(store.waiting.wait(), 5)

    assert store.calls == 1  # the claimer stopped instead of waiting again
    assert "Jobs executor" not in caplog.text  # ended by the shutdown, as it should


class CancellingClaim(MemoryStore):
    def __init__(self, cancellations: int) -> None:
        super().__init__()
        self.cancellations: int = cancellations
        self.calls: int = 0

    @override
    async def claim(self, claim: JobClaim) -> JobRequest | None:
        self.calls += 1
        if self.calls <= self.cancellations:
            raise asyncio.CancelledError()  # a breach of the contract of the store

        return await super().claim(claim)


@mark.asyncio
async def test_store_raising_a_cancellation_from_a_claim_is_backed_off_like_a_failure(
    monkeypatch: MonkeyPatch,
    caplog: LogCaptureFixture,
) -> None:
    @Jobs.register(name="executor_claim_cancelled_by_store")
    async def finishes(request: Request) -> Output:
        return Output(n=request.n)

    store: CancellingClaim = CancellingClaim(cancellations=3)
    delays: list[float] = []
    recording_sleep(monkeypatch, delays, blocking_after=1_000)
    with caplog.at_level(logging.ERROR):
        async with Jobs.scope(store=JobsStore(opening=store.open), concurrency_limit=1):
            spawned = await Jobs.spawn(finishes, Request(n=2))
            outcome: JobResult | JobError = await settled(store, spawned.identifier)

    assert isinstance(outcome, JobResult)
    assert delays[:3] == approx([0.05, 0.1, 0.2], abs=0.01)
    assert caplog.text.count("Store raised a cancellation claiming jobs") == 3
    assert "Jobs executor" not in caplog.text  # still running


class UnrequestedName(MemoryStore):
    def __init__(self) -> None:
        super().__init__()
        self.unrequested: UUID = uuid4()
        self.handing: asyncio.Event = asyncio.Event()

    @override
    async def claim(self, claim: JobClaim) -> JobRequest | None:
        if self.handing.is_set():
            return JobRequest(
                name="executor_never_registered",
                identifier=self.unrequested,
                content=Request().to_json(),
                attempt=1,
            )

        return await super().claim(claim)


@mark.asyncio
async def test_request_of_an_unrequested_name_stops_the_executor_naming_it(
    caplog: LogCaptureFixture,
) -> None:
    started: asyncio.Event = asyncio.Event()

    @Jobs.register(name="executor_running_at_unrequested")
    async def blocking(request: Request) -> Output:
        started.set()
        await asyncio.sleep(10)
        return Output()

    store: UnrequestedName = UnrequestedName()
    with caplog.at_level(logging.ERROR):
        async with Jobs.scope(store=JobsStore(opening=store.open), concurrency_limit=2):
            spawned = await Jobs.spawn(blocking, Request())
            await asyncio.wait_for(started.wait(), 5)
            store.handing.set()
            async with asyncio.timeout(5):
                while "Jobs executor stopped unexpectedly" not in caplog.text:
                    await asyncio.sleep(0.005)

            # the try running when it stopped is given back, not failed
            async with asyncio.timeout(5):
                while store.jobs[spawned.identifier].returns == 0:
                    await asyncio.sleep(0.005)

    assert str(store.unrequested) in caplog.text
    assert "executor_never_registered" in caplog.text
    assert store.jobs[spawned.identifier].outcome is None


@mark.asyncio
async def test_stalled_claim_is_abandoned_after_the_shortest_time_limit(
    monkeypatch: MonkeyPatch,
) -> None:
    async def doubling(request: Request) -> Output:
        return Output(n=request.n * 2)

    job: JobFunction[Request, Output] = JobFunction(
        doubling,
        name="executor_stalled_claim_shortest",
        time_limit=0.2,
    )
    longer: JobFunction[Request, Output] = JobFunction(
        doubling,
        name="executor_stalled_claim_longer",
        time_limit=60,
    )
    monkeypatch.setattr(JobsRegistry, "_registry", {job.name: job, longer.name: longer})
    store: StalledClaim = StalledClaim()
    async with asyncio.timeout(5):
        async with Jobs.scope(store=JobsStore(opening=store.open), concurrency_limit=1):
            spawned = await Jobs.spawn(job, Request(n=3))
            outcome: JobResult | JobError = await settled(store, spawned.identifier)

    assert isinstance(outcome, JobResult)
    assert store.calls >= 2


@mark.asyncio
async def test_stalled_claim_is_abandoned_after_the_longest_claim_time(
    monkeypatch: MonkeyPatch,
) -> None:
    monkeypatch.setattr(executor_module, "_CLAIM_TIME_MAX", 0.2)

    async def doubling(request: Request) -> Output:
        return Output(n=request.n * 2)

    job: JobFunction[Request, Output] = JobFunction(
        doubling,
        name="executor_stalled_claim_capped",
        time_limit=60,
    )
    monkeypatch.setattr(JobsRegistry, "_registry", {job.name: job})
    store: StalledClaim = StalledClaim()
    async with asyncio.timeout(5):
        async with Jobs.scope(store=JobsStore(opening=store.open), concurrency_limit=1):
            spawned = await Jobs.spawn(job, Request(n=3))
            outcome: JobResult | JobError = await settled(store, spawned.identifier)

    assert isinstance(outcome, JobResult)
    assert store.calls >= 2


@mark.asyncio
async def test_request_handed_out_by_a_claim_in_flight_at_shutdown_is_given_back() -> None:
    @Jobs.register(name="executor_claim_in_flight_at_shutdown")
    async def job(request: Request) -> Output:
        return Output()

    store: SlowClaim = SlowClaim()
    identifier: UUID = await store.record(JobSpawn(name=job.name, argument=Request().to_json()))
    async with Jobs.scope(store=JobsStore(opening=store.open), concurrency_limit=1):
        await asyncio.wait_for(store.claimed.wait(), 5)

    stored: Stored = store.jobs[identifier]
    assert stored.outcome is None
    assert [claim.returned for claim in stored.claims] == [True]


@mark.asyncio
async def test_release_failures_are_logged_first_and_on_giving_up_only(
    caplog: LogCaptureFixture,
    monkeypatch: MonkeyPatch,
) -> None:
    monkeypatch.setattr(executor_module, "_RELEASE_TIME_MIN", 0.0)

    @Jobs.register(name="executor_release_logged", time_limit=0.3)
    async def finishes(request: Request) -> Output:
        return Output(n=request.n)

    store: FailingRelease = FailingRelease(failures=1_000)
    with caplog.at_level(logging.DEBUG):
        async with Jobs.scope(store=JobsStore(opening=store.open)):
            spawned = await Jobs.spawn(finishes, Request(n=4))
            async with asyncio.timeout(5):
                while "Releasing job" not in caplog.text or "gave up" not in caplog.text:
                    await asyncio.sleep(0.005)

    released: list[logging.LogRecord] = [
        record for record in caplog.records if str(spawned.identifier) in record.getMessage()
    ]
    errors: list[str] = [
        record.getMessage() for record in released if record.levelno >= logging.ERROR
    ]
    assert len(store.attempts) >= 3
    assert len(errors) == 2
    assert "ConnectionError" in errors[0]
    assert "gave up" in errors[1]
    assert "ConnectionError" in errors[1]
    assert all("store unavailable" not in record.getMessage() for record in released)
    assert sum(1 for record in released if record.levelno == logging.DEBUG) == (
        len(store.attempts) - 2
    )


@mark.parametrize("signal", (KeyboardInterrupt, SystemExit))
def test_exit_raised_by_a_job_ends_the_scope_and_counts_its_try(
    signal: type[KeyboardInterrupt | SystemExit],
) -> None:
    other_started: asyncio.Event | None = None
    body_cancelled: list[bool] = []

    @Jobs.register(name=f"executor_exits_{signal.__name__}", retry_limit=3)
    async def exiting(request: Request) -> Output:
        assert other_started is not None
        await other_started.wait()
        raise signal()

    @Jobs.register(name=f"executor_running_at_exit_{signal.__name__}", retry_limit=3)
    async def running(request: Request) -> Output:
        assert other_started is not None
        other_started.set()
        await asyncio.sleep(10)
        return Output()

    store: MemoryStore = MemoryStore()
    spawned: list[UUID] = []

    async def main() -> None:
        nonlocal other_started
        other_started = asyncio.Event()
        async with Jobs.scope(store=JobsStore(opening=store.open), concurrency_limit=2):
            spawned.append((await Jobs.spawn(running, Request())).identifier)
            spawned.append((await Jobs.spawn(exiting, Request())).identifier)
            try:
                await asyncio.sleep(10)

            except asyncio.CancelledError:
                body_cancelled.append(True)
                raise

    with raises(signal):
        asyncio.run(asyncio.wait_for(main(), 5))

    assert body_cancelled == [True]
    running_job, exiting_job = (store.jobs[identifier] for identifier in spawned)
    assert running_job.outcome is None  # pending again, given back by the shutdown
    assert [claim.returned for claim in running_job.claims] == [True]
    assert exiting_job.outcome is None  # tries left, retried
    assert [claim.returned for claim in exiting_job.claims] == [False]
    assert [(retry.delay, retry.detail) for retry in exiting_job.retries] == [
        (0.0, signal.__qualname__)
    ]


@mark.parametrize("signal", (KeyboardInterrupt, SystemExit))
def test_exit_raised_by_a_job_without_tries_left_fails_it(
    signal: type[KeyboardInterrupt | SystemExit],
) -> None:
    @Jobs.register(name=f"executor_exits_finally_{signal.__name__}")
    async def exiting(request: Request) -> Output:
        raise signal()

    store: MemoryStore = MemoryStore()
    spawned: list[UUID] = []

    async def main() -> None:
        async with Jobs.scope(store=JobsStore(opening=store.open)):
            spawned.append((await Jobs.spawn(exiting, Request())).identifier)
            await asyncio.sleep(10)

    with raises(signal):
        asyncio.run(asyncio.wait_for(main(), 5))

    stored: Stored = store.jobs[spawned[0]]
    assert isinstance(stored.outcome, JobError)
    assert stored.outcome.detail == signal.__qualname__
    assert [claim.returned for claim in stored.claims] == [False]


def test_exit_raised_by_a_job_stopped_by_the_shutdown_is_raised_by_the_scope() -> None:
    started: asyncio.Event | None = None

    @Jobs.register(name="executor_exits_at_shutdown")
    async def exiting(request: Request) -> Output:
        assert started is not None
        started.set()
        try:
            await asyncio.sleep(10)

        except asyncio.CancelledError:
            raise KeyboardInterrupt() from None

        return Output()

    store: MemoryStore = MemoryStore()
    spawned: list[UUID] = []
    uncancelled: list[int] = []

    async def main() -> None:
        nonlocal started
        started = asyncio.Event()
        try:
            async with Jobs.scope(store=JobsStore(opening=store.open)):
                spawned.append((await Jobs.spawn(exiting, Request())).identifier)
                await started.wait()

        finally:
            task: asyncio.Task[Any] | None = asyncio.current_task()
            assert task is not None
            uncancelled.append(task.cancelling())

    with raises(KeyboardInterrupt):
        asyncio.run(asyncio.wait_for(main(), 5))

    assert uncancelled == [0]
    stored: Stored = store.jobs[spawned[0]]
    assert isinstance(stored.outcome, JobError)  # no tries left
    assert stored.outcome.detail == KeyboardInterrupt.__qualname__
    assert [claim.returned for claim in stored.claims] == [False]


@mark.parametrize("signal", (KeyboardInterrupt, SystemExit))
def test_exit_raised_by_a_job_stops_claiming_and_the_running_tries_at_once(
    signal: type[KeyboardInterrupt | SystemExit],
) -> None:
    other_started: asyncio.Event | None = None
    runs: list[str] = []
    cancelled: list[str] = []
    cancelled_while_unwinding: list[list[str]] = []

    @Jobs.register(name=f"executor_exit_stops_at_once_{signal.__name__}", retry_limit=3)
    async def exiting(request: Request) -> Output:
        assert other_started is not None
        runs.append("exiting")
        await other_started.wait()
        raise signal()

    @Jobs.register(name=f"executor_running_at_exit_stopped_{signal.__name__}", retry_limit=3)
    async def running(request: Request) -> Output:
        assert other_started is not None
        runs.append("running")
        other_started.set()
        try:
            await asyncio.sleep(10)

        except asyncio.CancelledError:
            cancelled.append("running")
            raise

        return Output()

    store: MemoryStore = MemoryStore()
    spawned: list[UUID] = []

    async def main() -> None:
        nonlocal other_started
        other_started = asyncio.Event()
        async with Jobs.scope(store=JobsStore(opening=store.open), concurrency_limit=2):
            spawned.append((await Jobs.spawn(running, Request())).identifier)
            spawned.append((await Jobs.spawn(exiting, Request())).identifier)
            try:
                await asyncio.sleep(10)

            except asyncio.CancelledError:
                # the body unwinds slowly, before the shutdown of the scope begins
                await asyncio.sleep(0.3)
                cancelled_while_unwinding.append(list(cancelled))
                raise

    with raises(signal):
        asyncio.run(asyncio.wait_for(main(), 5))

    assert sorted(runs) == ["exiting", "running"]  # nothing ran again
    assert cancelled_while_unwinding == [["running"]]
    running_job, exiting_job = (store.jobs[identifier] for identifier in spawned)
    assert running_job.outcome is None
    assert [claim.returned for claim in running_job.claims] == [True]
    assert exiting_job.outcome is None
    assert [retry.detail for retry in exiting_job.retries] == [signal.__qualname__]


@mark.parametrize("signal", (KeyboardInterrupt, SystemExit))
@mark.parametrize("setting", ("retry_delay", "retry_catching"))
def test_exit_raised_by_a_retry_setting_ends_the_scope_and_counts_the_try(
    signal: type[KeyboardInterrupt | SystemExit],
    setting: str,
) -> None:
    def delay(attempt: int, exc: Exception) -> float:
        raise signal()

    def catching(exc: Exception) -> bool:
        raise signal()

    async def failing(request: Request) -> Output:
        raise ValueError("retried")

    name: str = f"executor_exit_from_{setting}_{signal.__name__}"
    job: JobFunction[Request, Output] = (
        Jobs.register(name=name, retry_limit=1, retry_delay=delay)(failing)
        if setting == "retry_delay"
        else Jobs.register(name=name, retry_limit=1, retry_catching=catching)(failing)
    )
    store: MemoryStore = MemoryStore()
    spawned: list[UUID] = []

    async def main() -> None:
        async with Jobs.scope(store=JobsStore(opening=store.open)):
            spawned.append((await Jobs.spawn(job, Request())).identifier)
            await asyncio.sleep(10)

    with raises(signal):
        asyncio.run(asyncio.wait_for(main(), 5))

    stored: Stored = store.jobs[spawned[0]]
    assert stored.outcome is None  # a try left, retried
    assert [claim.returned for claim in stored.claims] == [False]
    assert [retry.detail for retry in stored.retries] == [signal.__qualname__]


class CancellingRelease(MemoryStore):
    def __init__(self, cancellations: int) -> None:
        super().__init__()
        self.cancellations: int = cancellations
        self.calls: int = 0

    @override
    async def release(self, release: JobRelease) -> None:
        self.calls += 1
        if self.calls <= self.cancellations:
            raise asyncio.CancelledError()  # a breach of the contract of the store

        await super().release(release)


@mark.asyncio
async def test_store_raising_a_cancellation_from_a_release_is_retried_like_a_failure(
    caplog: LogCaptureFixture,
) -> None:
    @Jobs.register(name="executor_release_cancelled_by_store")
    async def finishes(request: Request) -> Output:
        return Output(n=request.n)

    store: CancellingRelease = CancellingRelease(cancellations=2)
    with caplog.at_level(logging.ERROR):
        async with Jobs.scope(store=JobsStore(opening=store.open)):
            spawned = await Jobs.spawn(finishes, Request(n=2))
            outcome: JobResult | JobError = await settled(store, spawned.identifier)

    assert isinstance(outcome, JobResult)
    assert store.calls == 3
    assert caplog.text.count("Store raised a cancellation releasing job") == 2


class FailingClaim(MemoryStore):
    def __init__(self, failures: int) -> None:
        super().__init__()
        self.failures: int = failures
        self.calls: int = 0

    @override
    async def claim(self, claim: JobClaim) -> JobRequest | None:
        self.calls += 1
        if self.calls <= self.failures:
            raise ConnectionError("store unavailable")

        return await super().claim(claim)


@mark.asyncio
async def test_claim_failures_are_logged_first_and_once_claiming_recovers(
    monkeypatch: MonkeyPatch,
    caplog: LogCaptureFixture,
) -> None:
    @Jobs.register(name="executor_claim_failures_logged")
    async def finishes(request: Request) -> Output:
        return Output(n=request.n)

    store: FailingClaim = FailingClaim(failures=3)
    recording_sleep(monkeypatch, [], blocking_after=1_000)
    with caplog.at_level(logging.DEBUG):
        async with Jobs.scope(store=JobsStore(opening=store.open), concurrency_limit=1):
            spawned = await Jobs.spawn(finishes, Request(n=2))
            outcome: JobResult | JobError = await settled(store, spawned.identifier)

    assert isinstance(outcome, JobResult)
    assert [
        (record.levelno, record.getMessage())
        for record in caplog.records
        if record.getMessage().startswith("Claiming jobs")
    ] == [
        (logging.ERROR, "Claiming jobs failed: ConnectionError"),
        (logging.DEBUG, "Claiming jobs failed again: ConnectionError"),
        (logging.DEBUG, "Claiming jobs failed again: ConnectionError"),
        (logging.INFO, "Claiming jobs succeeded again after 3 failures"),
    ]
    assert "store unavailable" not in caplog.text


class UnyieldingRelease(MemoryStore):
    """A release ignoring its cancellation until freed, then failing like a closed store."""

    def __init__(self) -> None:
        super().__init__()
        self.releasing: asyncio.Event = asyncio.Event()
        self.freed: asyncio.Event = asyncio.Event()
        self.calls: int = 0

    @override
    async def release(self, release: JobRelease) -> None:
        self.calls += 1
        self.releasing.set()
        while not self.freed.is_set():
            try:
                await self.freed.wait()

            except asyncio.CancelledError:
                pass

        raise ConnectionError("store closed")


@mark.asyncio
async def test_shutdown_leaves_a_release_ignoring_its_cancellation_after_a_bounded_wait(
    monkeypatch: MonkeyPatch,
    caplog: LogCaptureFixture,
) -> None:
    monkeypatch.setattr(executor_module, "_SHUTDOWN_GRACE", 0.1, raising=False)
    monkeypatch.setattr(executor_module, "_ABANDON_GRACE", 0.1, raising=False)

    @Jobs.register(name="executor_unyielding_release", time_limit=3)
    async def finishes(request: Request) -> Output:
        return Output(n=request.n)

    store: UnyieldingRelease = UnyieldingRelease()

    async def scoped() -> None:
        async with Jobs.scope(store=JobsStore(opening=store.open), concurrency_limit=1):
            await Jobs.spawn(finishes, Request())
            await store.releasing.wait()

    with caplog.at_level(logging.ERROR):
        scope: asyncio.Task[None] = asyncio.create_task(scoped())
        done, _ = await asyncio.wait((scope,), timeout=1)
        store.freed.set()  # the call of the closed store ends, failing
        await asyncio.sleep(0.3)  # time for a retry, which must not happen
        await scope

    assert scope in done  # the shutdown did not wait for the release
    assert store.calls == 1  # never retried once abandoned
    assert "Jobs shutdown left 1 cancelled claims and releases running" in caplog.text


class UnyieldingClaim(MemoryStore):
    """A claim ignoring its cancellation until freed, then handing out its request anyway."""

    def __init__(self) -> None:
        super().__init__()
        self.claiming: asyncio.Event = asyncio.Event()
        self.freed: asyncio.Event = asyncio.Event()
        self.released: list[JobRelease] = []

    @override
    async def claim(self, claim: JobClaim) -> JobRequest | None:
        request: JobRequest | None = await super().claim(claim)
        if request is None:
            return None

        self.claiming.set()
        while not self.freed.is_set():
            try:
                await self.freed.wait()

            except asyncio.CancelledError:
                pass

        return request

    @override
    async def release(self, release: JobRelease) -> None:
        self.released.append(release)
        await super().release(release)


@mark.asyncio
async def test_shutdown_leaves_a_claim_ignoring_its_cancellation_and_never_gives_it_back(
    monkeypatch: MonkeyPatch,
) -> None:
    monkeypatch.setattr(executor_module, "_SHUTDOWN_GRACE", 0.1, raising=False)
    monkeypatch.setattr(executor_module, "_ABANDON_GRACE", 0.1, raising=False)

    async def finishes(request: Request) -> Output:
        return Output(n=request.n)

    job: JobFunction[Request, Output] = JobFunction(
        finishes,
        name="executor_unyielding_claim",
        time_limit=60,
    )
    monkeypatch.setattr(JobsRegistry, "_registry", {job.name: job})
    store: UnyieldingClaim = UnyieldingClaim()
    identifier: UUID = await store.record(JobSpawn(name=job.name, argument=Request().to_json()))

    async def scoped() -> None:
        async with Jobs.scope(store=JobsStore(opening=store.open), concurrency_limit=1):
            await store.claiming.wait()

    scope: asyncio.Task[None] = asyncio.create_task(scoped())
    done, _ = await asyncio.wait((scope,), timeout=1)
    store.freed.set()  # the claim hands out its request once the store closed
    await asyncio.sleep(0.3)  # time for a give back, which must not happen
    await scope

    assert scope in done  # the shutdown did not wait for the claim
    assert store.released == []  # the closed store is not used, the claim stays until its deadline
    assert len(store.jobs[identifier].claims) == 1


class HeldClaim(MemoryStore):
    def __init__(self) -> None:
        super().__init__()
        self.claimed: asyncio.Event = asyncio.Event()
        self.answer: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        self.closed: bool = False
        self.released_after_close: int = 0

    @override
    async def claim(self, claim: JobClaim) -> JobRequest | None:
        request: JobRequest | None = await super().claim(claim)
        self.claimed.set()
        await self.answer  # answers only when the test says so
        return request

    @override
    async def release(self, release: JobRelease) -> None:
        if self.closed:
            self.released_after_close += 1
            raise ConnectionError("store closed")

        await super().release(release)

    @asynccontextmanager
    @override
    async def open(self) -> AsyncGenerator[JobsStoreSession]:
        async with super().open() as session:
            yield session

        self.closed = True


@mark.asyncio
async def test_claim_answered_as_the_shutdown_abandons_is_not_given_back(
    monkeypatch: MonkeyPatch,
) -> None:
    @Jobs.register(name="executor_claim_answered_at_abandon")
    async def job(request: Request) -> Output:
        return Output()

    monkeypatch.setattr(executor_module, "_SHUTDOWN_GRACE", 0.0)
    store: HeldClaim = HeldClaim()
    original = executor_module.wait

    async def answering_wait(
        *args: Any,  # noqa: ANN401 - forwarded to wait as they come
        **kwargs: Any,  # noqa: ANN401 - forwarded to wait as they come
    ) -> Any:  # noqa: ANN401 - whatever wait returns
        result = await original(*args, **kwargs)
        if not store.answer.done():
            # the claim completes once the executor stopped, its done callbacks are still
            # queued when the shutdown looks at the claims in flight
            store.answer.set_result(None)
            await asyncio.sleep(0)

        return result

    monkeypatch.setattr(executor_module, "wait", answering_wait)
    identifier: UUID = await store.record(JobSpawn(name=job.name, argument=Request().to_json()))
    async with Jobs.scope(store=JobsStore(opening=store.open), concurrency_limit=1):
        await asyncio.wait_for(store.claimed.wait(), 5)

    await asyncio.sleep(0.2)  # a release made after the close would run by now
    assert store.released_after_close == 0
    assert [claim.returned for claim in store.jobs[identifier].claims] == [False]
