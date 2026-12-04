import asyncio
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from logging import getLogger
from uuid import UUID, uuid4

from pytest import LogCaptureFixture, mark, raises

from haiway import JobException, LoggerObservability, ctx
from haiway.context.jobs import (
    InMemoryJobsStore,
    Job,
    JobAttemptFailed,
    JobError,
    JobResult,
    Jobs,
    JobsStore,
    JobsStoreSession,
    JobSummary,
)
from haiway.types import Missing
from haiway.utils.pagination import Pagination
from tests.job_helpers import Output, Request, settled_result, wait_for

# seconds the polling of a cancellation takes at most, with a margin of the test machine
POLLED = 3.0


class Probe:
    def __init__(self) -> None:
        self.started: asyncio.Event = asyncio.Event()
        self.gate: asyncio.Event = asyncio.Event()
        self.interrupted: asyncio.Event = asyncio.Event()
        self.runs: int = 0


probes: dict[str, Probe] = {}


def probe(name: str) -> Probe:
    probes[name] = Probe()
    return probes[name]


@Jobs.register(name="cancel_gated")
async def gated(request: Request) -> Output:
    current: Probe = probes["gated"]
    current.runs += 1
    current.started.set()
    try:
        await current.gate.wait()

    except asyncio.CancelledError:
        current.interrupted.set()
        raise

    return Output(n=request.n)


@Jobs.register(name="cancel_swallowing")
async def swallowing(request: Request) -> Output:
    current: Probe = probes["swallowing"]
    current.started.set()
    try:
        await current.gate.wait()

    except asyncio.CancelledError:
        current.interrupted.set()

    return Output(n=request.n)


@Jobs.register(name="cancel_retried", retry_limit=2, retry_delay=0.2)
async def retried(request: Request) -> Output:
    current: Probe = probes["retried"]
    current.runs += 1
    current.started.set()
    try:
        await current.gate.wait()

    except asyncio.CancelledError:
        current.interrupted.set()
        raise

    raise ValueError("retried")


@Jobs.register(name="cancel_failing_fast", retry_limit=2, retry_delay=5.0)
async def failing_fast(request: Request) -> Output:
    probes["failing_fast"].runs += 1
    raise ValueError("failing")


@Jobs.register(name="cancel_double")
async def double(request: Request) -> Output:
    return Output(n=request.n * 2)


@Jobs.register(name="cancel_spawning")
async def spawning(request: Request) -> Output:
    current: Probe = probes["spawning"]

    async def child() -> None:
        try:
            await asyncio.sleep(10)

        except asyncio.CancelledError:
            current.interrupted.set()
            raise

    ctx.spawn(child)
    current.started.set()
    await current.gate.wait()
    return Output(n=request.n)


async def summary(identifier: UUID) -> JobSummary:
    page = await Jobs.query(pagination=Pagination.of(limit=1000))
    (found,) = (item for item in page.items if item.identifier == identifier)
    return found


@mark.asyncio
async def test_pending_job_is_cancelled_and_never_runs() -> None:
    current: Probe = probe("gated")
    store: JobsStore = InMemoryJobsStore()
    async with Jobs.scope(store=store, concurrency_limit=0):
        job: Job[Output] = await Jobs.spawn(gated, Request())
        await job.cancel()

        found: JobSummary = await summary(job.identifier)
        assert found.status == "cancelled"
        assert found.cancelled is not Missing
        assert found.attempts == ()

        async with Jobs.scope(store=store, concurrency_limit=2):
            await asyncio.sleep(0.3)

        with raises(JobException) as raised:
            await settled_result(job)

    assert current.runs == 0
    assert raised.value.detail == "CancelledError"
    assert raised.value.identifier == job.identifier


@mark.asyncio
async def test_running_job_of_the_same_runtime_is_interrupted_at_once() -> None:
    current: Probe = probe("gated")
    async with Jobs.scope(store=InMemoryJobsStore()):
        job: Job[Output] = await Jobs.spawn(gated, Request())
        await wait_for(current.started.wait())

        await job.cancel()
        await wait_for(current.interrupted.wait(), 0.5)  # well before any polling

        with raises(JobException) as raised:
            await settled_result(job, timeout=0.5)

        found: JobSummary = await summary(job.identifier)

    assert raised.value.detail == "CancelledError"
    assert found.status == "cancelled"
    (attempt,) = found.attempts
    assert attempt.end is Missing or isinstance(attempt.end, JobAttemptFailed)
    assert current.runs == 1


@mark.asyncio
async def test_running_job_of_another_runtime_is_interrupted_by_polling() -> None:
    current: Probe = probe("gated")
    store: JobsStore = InMemoryJobsStore()
    async with Jobs.scope(store=store, concurrency_limit=1):
        async with Jobs.scope(store=store, concurrency_limit=0):
            job: Job[Output] = await Jobs.spawn(gated, Request())
            await wait_for(current.started.wait())

            await job.cancel()
            await wait_for(current.interrupted.wait(), POLLED)

            with raises(JobException) as raised:
                await settled_result(job, timeout=POLLED)

    assert raised.value.detail == "CancelledError"
    assert current.runs == 1


@mark.asyncio
async def test_worker_goes_on_with_the_next_job_after_an_interruption() -> None:
    current: Probe = probe("gated")
    async with Jobs.scope(store=InMemoryJobsStore(), concurrency_limit=1):
        job: Job[Output] = await Jobs.spawn(gated, Request())
        await wait_for(current.started.wait())
        await job.cancel()
        await wait_for(current.interrupted.wait())

        next_job: Job[Output] = await Jobs.spawn(double, Request(n=4))
        assert await settled_result(next_job) == Output(n=8)


@mark.asyncio
async def test_job_which_swallows_its_interruption_has_its_outcome_discarded() -> None:
    current: Probe = probe("swallowing")
    async with Jobs.scope(store=InMemoryJobsStore()):
        job: Job[Output] = await Jobs.spawn(swallowing, Request(n=1))
        await wait_for(current.started.wait())
        await job.cancel()
        await wait_for(current.interrupted.wait())
        await asyncio.sleep(0.1)  # the outcome it returns would be released by now

        found: JobSummary = await summary(job.identifier)
        with raises(JobException) as raised:
            await settled_result(job)

    assert found.status == "cancelled"
    end = found.attempts[-1].end
    assert isinstance(end, JobAttemptFailed)  # ended by its release as cancelled, no result
    assert end.detail == "CancelledError"
    assert raised.value.detail == "CancelledError"


@mark.asyncio
async def test_interruption_of_a_try_ends_the_scope_of_the_try() -> None:
    current: Probe = probe("spawning")
    async with Jobs.scope(store=InMemoryJobsStore()):
        job: Job[Output] = await Jobs.spawn(spawning, Request())
        await wait_for(current.started.wait())
        await job.cancel()
        await wait_for(current.interrupted.wait(), 0.5)  # the task spawned by the try ends


@mark.asyncio
async def test_cancelling_a_finished_job_changes_nothing() -> None:
    async with Jobs.scope(store=InMemoryJobsStore()):
        job: Job[Output] = await Jobs.spawn(double, Request(n=2))
        assert await settled_result(job) == Output(n=4)

        await job.cancel()

        found: JobSummary = await summary(job.identifier)
        assert await settled_result(job) == Output(n=4)

    assert found.status == "finished"
    assert found.cancelled is Missing


@mark.asyncio
async def test_cancelling_a_failed_job_changes_nothing() -> None:
    @Jobs.register(name="cancel_failing_for_good")
    async def failing(request: Request) -> Output:
        raise KeyError("secret")

    async with Jobs.scope(store=InMemoryJobsStore()):
        job: Job[Output] = await Jobs.spawn(failing, Request())
        with raises(JobException):
            await settled_result(job)

        await job.cancel()

        found: JobSummary = await summary(job.identifier)
        with raises(JobException) as raised:
            await settled_result(job)

    assert found.status == "failed"
    assert raised.value.detail == "KeyError"


@mark.asyncio
async def test_cancelling_twice_keeps_the_first_time() -> None:
    async with Jobs.scope(store=InMemoryJobsStore(), concurrency_limit=0):
        job: Job[Output] = await Jobs.spawn(double, Request())
        await job.cancel()
        first: JobSummary = await summary(job.identifier)
        await job.cancel()
        second: JobSummary = await summary(job.identifier)

    assert first.cancelled is not Missing
    assert first.cancelled == second.cancelled


@mark.asyncio
async def test_cancelling_a_job_the_store_does_not_hold_raises_lookup_error() -> None:
    async with Jobs.scope(store=InMemoryJobsStore(), concurrency_limit=0) as runtime:
        job: Job[Output] = await Jobs.spawn(double, Request())
        unknown: Job[Output] = job.updating(identifier=uuid4())

        with raises(LookupError):
            await unknown.cancel()

        with raises(LookupError):
            await runtime.cancel(uuid4())


@mark.asyncio
async def test_cancelled_job_is_not_retried_while_it_runs() -> None:
    current: Probe = probe("retried")
    async with Jobs.scope(store=InMemoryJobsStore(), concurrency_limit=1):
        job: Job[Output] = await Jobs.spawn(retried, Request())
        await wait_for(current.started.wait())
        await job.cancel()
        await wait_for(current.interrupted.wait())
        await asyncio.sleep(0.5)  # past the retry delay

    assert current.runs == 1


@mark.asyncio
async def test_cancelled_job_given_back_for_a_retry_is_not_claimed_again() -> None:
    current: Probe = probe("failing_fast")
    async with Jobs.scope(store=InMemoryJobsStore(), concurrency_limit=1):
        job: Job[Output] = await Jobs.spawn(failing_fast, Request())
        while current.runs == 0:
            await asyncio.sleep(0.01)

        # given back, to be claimed in 5 seconds
        found: JobSummary = await summary(job.identifier)
        while found.attempts[-1].end is Missing:
            await asyncio.sleep(0.01)
            found = await summary(job.identifier)

        assert found.status == "pending"

        await job.cancel()
        found = await summary(job.identifier)
        assert found.status == "cancelled"
        with raises(JobException) as raised:
            await settled_result(job)

    assert raised.value.detail == "CancelledError"
    assert current.runs == 1


@mark.asyncio
async def test_shutdown_still_fails_a_running_job_as_cancelled() -> None:
    current: Probe = probe("gated")
    store: JobsStore = InMemoryJobsStore()
    async with Jobs.scope(store=store):
        job: Job[Output] = await Jobs.spawn(gated, Request())
        await wait_for(current.started.wait())

    assert current.interrupted.is_set()
    async with store.open() as session:
        found: JobSummary = (
            await session.query(
                identifiers={job.identifier},
                pagination=Pagination.of(limit=1),
            )
        ).items[0]

    assert found.status == "failed"
    assert found.cancelled is Missing
    assert isinstance(found.attempts[-1].end, JobAttemptFailed)
    assert found.attempts[-1].end.detail == "CancelledError"


@mark.asyncio
async def test_failing_check_of_the_store_is_logged_by_type_and_the_job_keeps_running(
    caplog: LogCaptureFixture,
) -> None:
    current: Probe = probe("gated")
    base: JobsStore = InMemoryJobsStore()
    checks: list[UUID] = []

    @asynccontextmanager
    async def opening() -> AsyncGenerator[JobsStoreSession]:
        async with base.open() as session:

            async def fetching(identifier: UUID) -> JobResult | JobError | Missing:
                checks.append(identifier)
                raise RuntimeError("secret detail")

            yield session.updating(fetching=fetching)

    caplog.set_level("DEBUG", logger="tests.job_cancel")
    async with ctx.scope("app", observability=LoggerObservability(getLogger("tests.job_cancel"))):
        async with Jobs.scope(store=JobsStore(opening=opening)):
            job: Job[Output] = await Jobs.spawn(gated, Request(n=5))
            await wait_for(current.started.wait())
            while not checks:
                await asyncio.sleep(0.05)

            assert not current.interrupted.is_set()
            current.gate.set()
            while (await summary(job.identifier)).status != "finished":
                await asyncio.sleep(0.01)

    assert checks == [job.identifier]
    messages: str = "\n".join(record.getMessage() for record in caplog.records)
    assert "RuntimeError" in messages
    assert "secret detail" not in messages
