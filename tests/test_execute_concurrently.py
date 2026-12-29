from asyncio import CancelledError, create_task, current_task, sleep
from collections.abc import AsyncGenerator, Sequence

from pytest import mark, raises

from haiway import ctx
from haiway.helpers.concurrent import execute_concurrently


class FakeException(Exception):
    pass


@mark.asyncio
async def test_processes_all_elements() -> None:
    results: Sequence[int] = []  # ty: ignore[unsound-assignment]

    async def handler(element: int) -> int:
        return element * 2

    elements = list(range(10))
    results = await execute_concurrently(
        handler,
        elements,
    )
    assert list(results) == [i * 2 for i in range(10)]


@mark.asyncio
async def test_preserves_order() -> None:
    async def handler(element: int) -> int:
        # Simulate varying processing times
        await sleep(0.1 if element % 2 == 0 else 0.05)
        return element * 2

    elements = list(range(10))
    results = await execute_concurrently(handler, elements, concurrent_tasks=3)
    # Results should be in the same order as inputs despite different processing times
    assert list(results) == [i * 2 for i in range(10)]


@mark.asyncio
async def test_handles_empty_collection() -> None:
    async def handler(element: int) -> int:
        return element * 2

    results = await execute_concurrently(
        handler,
        [],
    )
    assert list(results) == []


@mark.asyncio
async def test_propagates_handler_exceptions() -> None:
    async def handler(element: int) -> int:
        if element == 3:
            raise FakeException("Test exception")
        return element * 2

    elements = list(range(10))
    with raises(FakeException):
        await execute_concurrently(
            handler,
            elements,
        )


@mark.asyncio
async def test_cancelled_task_does_not_mask_failure() -> None:
    async def handler(element: int) -> int:
        if element == 0:
            task = current_task()
            assert task is not None
            task.cancel()
            await sleep(0)
            return 0

        await sleep(0.05)
        raise FakeException("boom")

    with raises(FakeException):
        await execute_concurrently(handler, [0, 1], concurrent_tasks=2)


@mark.asyncio
async def test_returns_exceptions_when_configured() -> None:
    async def handler(element: int) -> int:
        if element == 3:
            raise FakeException("Test exception")
        return element * 2

    elements = list(range(6))
    results = await execute_concurrently(handler, elements, return_exceptions=True)

    # Check that we got all results
    assert len(results) == 6

    # Check that element 3 returned an exception
    assert isinstance(results[3], FakeException)
    assert str(results[3]) == "Test exception"


@mark.asyncio
async def test_return_exceptions_inside_scope_task_group() -> None:
    async def handler(element: int) -> int:
        if element % 2 == 1:
            raise FakeException(f"odd {element}")
        return element * 2

    elements = list(range(6))
    async with ctx.scope("tg_execute"):
        results = await execute_concurrently(handler, elements, return_exceptions=True)

    assert len(results) == 6
    for i, res in enumerate(results):
        if i % 2 == 1:
            assert isinstance(res, FakeException)
            assert str(res) == f"odd {i}"
        else:
            assert res == i * 2

    # Verify values already covered above, no extra assertions here


@mark.asyncio
async def test_cancels_running_tasks_on_cancellation() -> None:
    started: list[int] = []
    completed: list[int] = []

    async def slow_handler(element: int) -> int:
        started.append(element)
        try:
            await sleep(10)  # Long sleep that should be cancelled
            completed.append(element)
            return element * 2
        except CancelledError:
            raise

    # Run the process with cancellation
    with raises(CancelledError):
        task = create_task(
            execute_concurrently(slow_handler, list(range(10))),
        )
        # Give some time for tasks to start
        await sleep(0.1)
        # Cancel the main task
        task.cancel()
        await task

    # Some tasks should have started but none should have completed
    assert len(started) > 0
    assert completed == []


@mark.asyncio
async def test_respects_concurrency_limit() -> None:
    currently_running: set[int] = set()
    max_concurrent: int = 0

    async def tracking_handler(element: int) -> int:
        nonlocal max_concurrent
        currently_running.add(element)
        max_concurrent = max(max_concurrent, len(currently_running))
        await sleep(0.05)  # Short sleep to allow concurrency
        currently_running.remove(element)
        return element * 2

    elements = list(range(10))
    results = await execute_concurrently(tracking_handler, elements, concurrent_tasks=3)
    assert max_concurrent <= 3
    assert list(results) == [i * 2 for i in range(10)]
    assert currently_running == set()


@mark.asyncio
async def test_works_with_different_types() -> None:
    async def handler(element: str) -> int:
        return len(element)

    words = ["hello", "world", "test", "async"]
    results = await execute_concurrently(
        handler,
        words,
    )
    assert list(results) == [5, 5, 4, 5]


@mark.asyncio
async def test_handles_mixed_success_and_failure() -> None:
    async def handler(element: int) -> str:
        if element % 3 == 0:
            raise FakeException(f"Failed on {element}")
        return f"Success: {element}"

    elements = list(range(10))
    results = await execute_concurrently(handler, elements, return_exceptions=True)

    for i, result in enumerate(results):
        if i % 3 == 0:
            assert isinstance(result, FakeException)
            assert str(result) == f"Failed on {i}"
        else:
            assert result == f"Success: {i}"


@mark.asyncio
async def test_works_with_sets_and_tuples() -> None:
    async def handler(element: int) -> int:
        return element**2

    # Test with set (unordered collection)
    elements_set = {1, 2, 3, 4, 5}
    results_set = await execute_concurrently(
        handler,
        elements_set,
    )
    # Convert to set for comparison since order isn't guaranteed with input sets
    assert set(results_set) == {1, 4, 9, 16, 25}

    # Test with tuple (ordered collection)
    elements_tuple = (1, 2, 3, 4, 5)
    results_tuple = await execute_concurrently(
        handler,
        elements_tuple,
    )
    assert list(results_tuple) == [1, 4, 9, 16, 25]


@mark.asyncio
async def test_exception_details_preserved() -> None:
    class CustomError(Exception):
        def __init__(self, code: int, message: str) -> None:
            self.code = code
            super().__init__(message)

    async def handler(element: int) -> int:
        if element == 2:
            raise CustomError(404, "Not found")
        return element

    results = await execute_concurrently(handler, [1, 2, 3], return_exceptions=True)

    assert results[0] == 1
    assert isinstance(results[1], CustomError)
    assert results[1].code == 404
    assert str(results[1]) == "Not found"
    assert results[2] == 3


@mark.asyncio
async def test_closes_the_source_when_exhausted() -> None:
    closed: list[str] = []

    async def tracked_elements() -> AsyncGenerator[int]:
        try:
            for element in range(3):
                yield element

        finally:
            closed.append("source")

    async def handler(element: int) -> int:
        return element

    assert list(await execute_concurrently(handler, tracked_elements())) == [0, 1, 2]
    assert closed == ["source"]


@mark.asyncio
async def test_closes_the_source_when_a_handler_fails() -> None:
    closed: list[str] = []

    async def tracked_elements() -> AsyncGenerator[int]:
        try:
            for element in range(100):
                yield element

        finally:
            closed.append("source")

    async def handler(element: int) -> int:
        raise FakeException("Test exception")

    # both running handlers fail together, so their errors are raised as a group
    with raises(ExceptionGroup) as failure:
        await execute_concurrently(handler, tracked_elements())

    assert all(isinstance(error, FakeException) for error in failure.value.exceptions)
    assert closed == ["source"]


@mark.asyncio
async def test_rejects_elements_which_can_not_be_released() -> None:
    class AsyncIterableSource:
        """An async source without `aclose`, which could not be released."""

        def __aiter__(self) -> AsyncIterableSource:
            return self

        async def __anext__(self) -> int:
            return 1

    async def handler(element: int) -> int:
        return element

    # iterating it rejects the source, typing rejects it ahead of runtime
    with raises(TypeError):
        await execute_concurrently(
            handler,
            AsyncIterableSource(),  # ty: ignore[invalid-argument-type]
        )


@mark.asyncio
async def test_raises_handler_error_while_awaiting_a_slow_source() -> None:
    async def slow_source() -> AsyncGenerator[int]:
        for element in range(10):
            await sleep(0.01)  # suspends between the elements
            yield element

    async def handler(element: int) -> int:
        if element == 0:
            raise FakeException("handler failed")

        await sleep(10)  # keep the remaining slots busy
        return element

    # the task group aborts on the failure while the source is awaited, and the
    # handler error has to surface instead of that cancellation or an exception group
    with raises(FakeException, match="handler failed"):
        await execute_concurrently(handler, slow_source(), concurrent_tasks=4)


@mark.asyncio
async def test_rejects_no_concurrent_tasks_before_anything_starts() -> None:
    pulled: list[int] = []
    handled: list[int] = []

    async def source() -> AsyncGenerator[int]:
        pulled.append(0)
        yield 0

    async def handler(element: int) -> int:
        handled.append(element)
        return element

    with raises(ValueError, match="concurrent_tasks has to be greater than 0, got 0") as failure:
        await execute_concurrently(handler, source(), concurrent_tasks=0)

    # translated from the error of the semaphore, which is kept as its cause
    assert isinstance(failure.value.__cause__, ValueError)
    assert pulled == []
    assert handled == []
