import asyncio
from collections.abc import Mapping
from uuid import UUID, uuid4

from pytest import mark, raises

from haiway.context.jobs import (
    Job,
    JobError,
    JobRequest,
    JobResult,
    JobRetry,
    Jobs,
    JobsStore,
)
from haiway.types import Missing
from tests.job_helpers import MemoryStore, Output, Request, settled, wait_for


@Jobs.register(name="st_double")
async def double(request: Request) -> Output:
    return Output(n=request.n * 2)


class FailingRecord(MemoryStore):
    async def record(self, name: str, argument: str) -> UUID:
        raise ConnectionError("record")


class FailingFetch(MemoryStore):
    async def fetch(self, identifier: UUID) -> JobResult | JobError | Missing:
        raise ConnectionError("fetch")


class FailingOnce(MemoryStore):
    def __init__(self, operation: str) -> None:
        super().__init__()
        self.operation: str = operation
        self.failures: int = 0

    async def claim(self, runner: UUID, limits: Mapping[str, float]) -> JobRequest | None:
        if self.operation == "claim" and self.failures == 0:
            self.failures += 1
            raise ConnectionError("claim")

        return await super().claim(runner, limits)

    async def release(self, runner: UUID, result: JobResult | JobError | JobRetry) -> None:
        if self.operation == "release" and self.failures == 0:
            self.failures += 1
            raise ConnectionError("release")

        await super().release(runner, result)


@mark.asyncio
async def test_a_store_failing_to_record_fails_the_spawn() -> None:
    async with Jobs.scope(store=JobsStore(opening=FailingRecord().open)):
        with raises(ConnectionError, match="record"):
            await Jobs.spawn(double, Request())


@mark.asyncio
async def test_a_store_failing_to_fetch_fails_the_handle() -> None:
    async with Jobs.scope(store=JobsStore(opening=FailingFetch().open)):
        with raises(ConnectionError, match="fetch"):
            await Jobs.handle(uuid4())


@mark.asyncio
@mark.xfail(
    strict=True,
    reason=(
        "a failing claim ends the whole claiming loop: the exception leaves the worker task"
        " of the executor, the task group fails and no job is claimed again"
    ),
)
async def test_a_failing_claim_does_not_end_the_runtime() -> None:
    store: FailingOnce = FailingOnce("claim")
    async with Jobs.scope(store=JobsStore(opening=store.open)):
        await asyncio.sleep(0.1)  # the first claim fails
        job: Job[Output] = await Jobs.spawn(double, Request(n=1))
        outcome: JobResult | JobError = await wait_for(settled(store, job.identifier), 1)

    assert isinstance(outcome, JobResult)


@mark.asyncio
@mark.xfail(
    strict=True,
    reason=(
        "a failing release ends the whole claiming loop: the exception leaves the worker task"
        " of the executor, the task group fails and no job is claimed again"
    ),
)
async def test_a_failing_release_does_not_end_the_runtime() -> None:
    store: FailingOnce = FailingOnce("release")
    async with Jobs.scope(store=JobsStore(opening=store.open)):
        first: Job[Output] = await Jobs.spawn(double, Request(n=1))
        await asyncio.sleep(0.1)  # the first release fails
        assert store.failures == 1
        second: Job[Output] = await Jobs.spawn(double, Request(n=2))
        outcome: JobResult | JobError = await wait_for(settled(store, second.identifier), 1)

    assert store.jobs[first.identifier].outcome is None
    assert isinstance(outcome, JobResult)
