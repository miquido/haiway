import asyncio
from uuid import UUID

from pytest import mark

from haiway import Pagination
from haiway.context.managed import (
    InMemoryTaskStore,
    ManagedTask,
    ManagedTasks,
    TaskCancelled,
    TaskResult,
    TaskSummary,
    TaskSummaryFinished,
    managed_task,
)
from tests.managed_helpers import ListingStore, Output, Request, wait_for


@managed_task(name="work")
async def work(request: Request) -> Output:
    return Output(n=request.n)


async def finish_summary(identifier: UUID) -> TaskSummaryFinished:
    summaries: list[TaskSummary] = list(await ManagedTasks.tasks(Pagination.of(limit=10)))
    (summary,) = [item for item in summaries if item.identifier == identifier]
    assert isinstance(summary.status, TaskSummaryFinished)
    return summary.status


@mark.asyncio
async def test_a_result_read_by_another_runtime_equals_the_finishing_ones() -> None:
    inner = InMemoryTaskStore()
    async with ManagedTasks.scope(store=ListingStore(inner, tasks=(work,))):
        task = await ManagedTasks.spawn(work, Request(n=3))
        finished: TaskResult[Output] = await wait_for(task.outcome(), 2.0)

        async with ManagedTasks.scope(store=ListingStore(inner, tasks=(work,))):
            remote: ManagedTask[Output] | None = await ManagedTasks.task(task.identifier)
            assert remote is not None
            read: TaskResult[Output] = await wait_for(remote.outcome(), 2.0)

    assert finished.content == Output(n=3)
    assert read == finished
    assert hash(read) == hash(finished)
    assert read.finished == finished.finished
    assert finished.finished.utcoffset() is not None


@mark.asyncio
async def test_the_finish_time_of_a_result_is_the_listed_one() -> None:
    async with ManagedTasks.scope(store=InMemoryTaskStore(tasks=(work,))):
        task = await ManagedTasks.spawn(work, Request(n=1))
        result: TaskResult[Output] = await wait_for(task.outcome(), 2.0)

        assert (await finish_summary(task.identifier)).finished == result.finished


@mark.asyncio
async def test_cancelling_a_queued_task_gives_a_result_with_the_listed_finish_time() -> None:
    started = asyncio.Event()

    @managed_task(name="held")
    async def held(request: Request) -> Output:
        started.set()
        await asyncio.sleep(10)
        return Output()

    async with ManagedTasks.scope(store=InMemoryTaskStore(tasks=(held,)), concurrency_limit=1):
        first = await ManagedTasks.spawn(held, Request(n=1))
        second = await ManagedTasks.spawn(held, Request(n=2))
        await started.wait()

        assert await second.cancel() == "cancelled"
        result: TaskResult[Output] = await wait_for(second.outcome(), 2.0)

        assert result.content == TaskCancelled()
        assert (await finish_summary(second.identifier)).finished == result.finished
        assert await first.cancel() == "pending"
