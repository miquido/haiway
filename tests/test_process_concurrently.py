import logging
from asyncio import CancelledError, Event, Task, create_task, current_task, sleep, timeout
from collections import deque
from collections.abc import AsyncGenerator, Iterable
from gc import collect
from typing import Any
from weakref import ref

from pytest import LogCaptureFixture, mark, raises

from haiway import AsyncQueue, ctx
from haiway.helpers.concurrent import process_concurrently


class FakeException(Exception):
    pass


async def elements_source(
    elements: Iterable[int] | None = None,
    exception: Exception | None = None,
) -> AsyncGenerator[int]:
    pending: deque[int] = deque(elements or [])
    while pending:
        yield pending.popleft()

    if exception is not None:
        raise exception


@mark.asyncio
async def test_processes_all_elements() -> None:
    processed: list[int] = []

    async def handler(element: int) -> None:
        processed.append(element)

    source = elements_source(range(10))
    await process_concurrently(source, handler)
    assert sorted(processed) == list(range(10))


@mark.asyncio
async def test_processes_elements_concurrently() -> None:
    processed: list[int] = []
    completion_order: list[int] = []

    async def handler(element: int) -> None:
        # Simulate varying processing times
        await sleep(0.1 if element % 2 == 0 else 0.05)
        processed.append(element)
        completion_order.append(element)

    source = elements_source(range(10))
    await process_concurrently(source, handler, concurrent_tasks=3)
    assert sorted(processed) == list(range(10))
    # Odd numbers should complete before even numbers due to sleep times
    assert completion_order != sorted(completion_order)


@mark.asyncio
async def test_handles_empty_source() -> None:
    processed: list[int] = []

    async def handler(element: int) -> None:
        processed.append(element)

    source = elements_source([])
    await process_concurrently(source, handler)
    assert processed == []


@mark.asyncio
async def test_propagates_handler_exceptions() -> None:
    async def handler(element: int) -> None:
        if element == 3:
            raise FakeException("Test exception")

    source = elements_source(range(10))
    with raises(FakeException):
        await process_concurrently(source, handler)


@mark.asyncio
async def test_cancelled_task_does_not_mask_failure() -> None:
    async def handler(element: int) -> None:
        if element == 0:
            task = current_task()
            assert task is not None
            task.cancel()
            await sleep(0)
            return

        await sleep(0.05)
        raise FakeException("boom")

    with raises(FakeException):
        await process_concurrently([0, 1], handler, concurrent_tasks=2)


@mark.asyncio
async def test_ignores_handler_exceptions_when_configured() -> None:
    processed: list[int] = []

    async def handler(element: int) -> None:
        if element == 3:
            raise FakeException("Test exception")
        processed.append(element)

    source = elements_source([0, 1, 2, 3, 4, 5])
    await process_concurrently(source, handler, ignore_exceptions=True)
    assert sorted(processed) == [0, 1, 2, 4, 5]


@mark.asyncio
async def test_ignore_exceptions_inside_scope_task_group() -> None:
    processed: list[int] = []

    async def handler(element: int) -> None:
        if element % 2 == 1:
            raise FakeException("odd")
        processed.append(element)

    source = elements_source(range(10))
    async with ctx.scope("tg_process"):
        await process_concurrently(source, handler, ignore_exceptions=True)

    # Only even elements processed; odd failures ignored without cancelling group
    assert sorted(processed) == [0, 2, 4, 6, 8]


@mark.asyncio
async def test_handles_source_exception() -> None:
    processed: list[int] = []

    async def handler(element: int) -> None:
        processed.append(element)

    source = elements_source([1, 2], FakeException("Source exception"))

    with raises(FakeException):
        await process_concurrently(source, handler)
    assert sorted(processed) == [1, 2]


@mark.asyncio
async def test_cancels_running_tasks_on_cancellation() -> None:
    processed: list[int] = []
    started: list[int] = []
    first_started = Event()

    async def slow_handler(element: int) -> None:
        started.append(element)
        first_started.set()
        try:
            await sleep(10)  # Long sleep that should be cancelled
            processed.append(element)

        except CancelledError:
            # Just to track cancellation, not needed in real code
            pass

    # Run the process with cancellation
    with raises(CancelledError):
        task = create_task(
            process_concurrently(elements_source(range(10)), slow_handler),
        )
        # Wait deterministically until at least one handler actually started
        async with timeout(5):
            await first_started.wait()
        # Cancel the main task
        task.cancel()
        await task
    # Some tasks should have started but none should have completed
    assert len(started) > 0
    assert processed == []


@mark.asyncio
async def test_respects_concurrency_limit() -> None:
    # Test that only the specified number of tasks run concurrently
    currently_running: set[int] = set()
    max_concurrent: int = 0
    processed: list[int] = []

    async def tracking_handler(element: int) -> None:
        nonlocal max_concurrent
        currently_running.add(element)
        max_concurrent = max(max_concurrent, len(currently_running))
        await sleep(0.05)  # Short sleep to allow concurrency
        currently_running.remove(element)
        processed.append(element)

    source = elements_source(range(10))
    await process_concurrently(source, tracking_handler, concurrent_tasks=3)
    assert max_concurrent <= 3
    assert sorted(processed) == list(range(10))
    assert currently_running == set()


@mark.asyncio
async def test_processes_elements_from_queue() -> None:
    queue = AsyncQueue[int]()
    processed: list[int] = []

    async def handler(element: int) -> None:
        processed.append(element + 1)

    # Start processing in the background
    task = create_task(process_concurrently(queue, handler))
    # Add elements to the queue
    for i in range(5):
        queue.enqueue(i)
        await sleep(0.01)  # Small delay to ensure processing happens

    queue.finish()
    await task
    assert sorted(processed) == list(range(1, 6))


@mark.asyncio
async def test_closes_the_source_when_exhausted() -> None:
    closed: list[str] = []

    async def tracked_source() -> AsyncGenerator[int]:
        try:
            for element in range(3):
                yield element

        finally:
            closed.append("source")

    async def handler(element: int) -> None:
        pass

    await process_concurrently(tracked_source(), handler)
    assert closed == ["source"]


@mark.asyncio
async def test_closes_the_source_when_a_handler_fails() -> None:
    closed: list[str] = []

    async def tracked_source() -> AsyncGenerator[int]:
        try:
            for element in range(100):
                yield element

        finally:
            closed.append("source")

    async def handler(element: int) -> None:
        raise FakeException("Test exception")

    # both running handlers fail together, so their errors are raised as a group
    with raises(ExceptionGroup) as failure:
        await process_concurrently(tracked_source(), handler)

    assert all(isinstance(error, FakeException) for error in failure.value.exceptions)
    # the source is released where the processing stopped, not left to the
    # collector - it is what makes an `AsyncGenerator` source a requirement
    assert closed == ["source"]


@mark.asyncio
async def test_closes_the_source_when_cancelled() -> None:
    closed: list[str] = []
    started = Event()

    async def tracked_source() -> AsyncGenerator[int]:
        try:
            for element in range(100):
                yield element

        finally:
            closed.append("source")

    async def slow_handler(element: int) -> None:
        started.set()
        await sleep(10)

    async with ctx.scope("cancelled_source"):
        task = create_task(process_concurrently(tracked_source(), slow_handler))
        await started.wait()
        task.cancel()
        with raises(CancelledError):
            await task

    assert closed == ["source"]


@mark.asyncio
async def test_rejects_source_which_can_not_be_released() -> None:
    class AsyncIterableSource:
        """An async source without `aclose`, which could not be released."""

        def __aiter__(self) -> AsyncIterableSource:
            return self

        async def __anext__(self) -> int:
            return 1

    async def handler(element: int) -> None:
        pass

    # iterating it rejects the source, typing rejects it ahead of runtime
    with raises(TypeError):
        await process_concurrently(
            AsyncIterableSource(),  # ty: ignore[invalid-argument-type]
            handler,
        )


@mark.asyncio
async def test_raises_handler_error_while_awaiting_a_slow_source() -> None:
    async def slow_source() -> AsyncGenerator[int]:
        for element in range(10):
            await sleep(0.01)  # suspends between the elements
            yield element

    async def handler(element: int) -> None:
        if element == 0:
            raise FakeException("handler failed")

        await sleep(10)  # keep the remaining slots busy

    # the task group aborts on the failure while the source is awaited, and the
    # handler error has to surface instead of that cancellation or an exception group
    with raises(FakeException, match="handler failed"):
        await process_concurrently(slow_source(), handler, concurrent_tasks=4)


@mark.asyncio
async def test_releases_completed_tasks_while_processing() -> None:
    finished: list[ref[Task[Any]]] = []
    remaining_alive: list[int] = []

    async def handler(element: int) -> None:
        task: Task[Any] | None = current_task()
        assert task is not None
        finished.append(ref(task))

    async def source() -> AsyncGenerator[int]:
        for element in range(20):
            yield element

        await sleep(0)  # let the done callbacks of the last tasks run
        collect()
        remaining_alive.append(sum(1 for task in finished[:-2] if task() is not None))

    await process_concurrently(source(), handler, concurrent_tasks=2)
    # completed tasks are not kept until the whole source is processed
    assert remaining_alive == [0]


@mark.asyncio
async def test_rejects_no_concurrent_tasks_before_anything_starts() -> None:
    pulled: list[int] = []
    handled: list[int] = []

    async def source() -> AsyncGenerator[int]:
        pulled.append(0)
        yield 0

    async def handler(element: int) -> None:
        handled.append(element)

    with raises(ValueError, match="concurrent_tasks has to be greater than 0, got 0") as failure:
        await process_concurrently(source(), handler, concurrent_tasks=0)

    # translated from the error of the semaphore, which is kept as its cause
    assert isinstance(failure.value.__cause__, ValueError)
    assert pulled == []
    assert handled == []


@mark.asyncio
async def test_logs_ignored_handler_error_without_its_message(caplog: LogCaptureFixture) -> None:
    async def handler(element: int) -> None:
        raise FakeException("sensitive detail")

    with caplog.at_level(logging.ERROR):
        await process_concurrently(elements_source([0]), handler, ignore_exceptions=True)

    logged: list[logging.LogRecord] = [
        record
        for record in caplog.records
        if record.exc_info is not None and isinstance(record.exc_info[1], FakeException)  # ty: ignore[not-subscriptable]
    ]
    # the type only - the message of an error may carry what must not be logged, while the
    # exception itself stays attached for the backend to handle
    assert len(logged) == 1
    assert "FakeException" in logged[0].getMessage()
    assert "sensitive detail" not in logged[0].getMessage()
