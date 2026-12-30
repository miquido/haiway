from asyncio import CancelledError, create_task, current_task, sleep
from collections.abc import AsyncGenerator, Coroutine
from inspect import CORO_CREATED, getcoroutinestate

from pytest import mark, raises

from haiway import ctx
from haiway.helpers.concurrent import concurrently


class FakeException(Exception):
    pass


@mark.asyncio
async def test_processes_all_coroutines() -> None:
    async def coro1() -> int:
        return 10

    async def coro2() -> int:
        return 20

    async def coro3() -> int:
        return 30

    coroutines = [coro1(), coro2(), coro3()]
    results = await concurrently(coroutines)
    assert list(results) == [10, 20, 30]


@mark.asyncio
async def test_preserves_order() -> None:
    async def fast_coro(value: int) -> int:
        await sleep(0.05)
        return value * 2

    async def slow_coro(value: int) -> int:
        await sleep(0.1)
        return value * 3

    # Mix fast and slow coroutines
    coroutines = [
        slow_coro(1),  # Should be 3
        fast_coro(2),  # Should be 4
        slow_coro(3),  # Should be 9
        fast_coro(4),  # Should be 8
    ]

    results = await concurrently(coroutines, concurrent_tasks=2)
    # Results should be in the same order as inputs despite different processing times
    assert list(results) == [3, 4, 9, 8]


@mark.asyncio
async def test_handles_empty_collection() -> None:
    results = await concurrently([])
    assert list(results) == []


@mark.asyncio
async def test_propagates_coroutine_exceptions() -> None:
    async def good_coro() -> int:
        return 42

    async def bad_coro() -> int:
        raise FakeException("Test exception")

    coroutines = [good_coro(), bad_coro(), good_coro()]
    with raises(FakeException):
        await concurrently(coroutines)


@mark.asyncio
async def test_cancelled_task_does_not_mask_failure() -> None:
    async def cancelled_coro() -> int:
        task = current_task()
        assert task is not None
        task.cancel()
        await sleep(0)
        return 1

    async def failing_coro() -> int:
        await sleep(0.05)
        raise FakeException("boom")

    coroutines = [cancelled_coro(), failing_coro()]
    with raises(FakeException):
        await concurrently(coroutines, concurrent_tasks=2)


@mark.asyncio
async def test_returns_exceptions_when_configured() -> None:
    async def good_coro(value: int) -> int:
        return value * 2

    async def bad_coro() -> int:
        raise FakeException("Test exception")

    coroutines = [
        good_coro(1),  # Should return 2
        bad_coro(),  # Should return FakeException
        good_coro(3),  # Should return 6
        bad_coro(),  # Should return FakeException
    ]

    results = await concurrently(coroutines, return_exceptions=True)

    # Check that we got all results
    assert len(results) == 4

    # Check successful results
    assert results[0] == 2
    assert results[2] == 6

    # Check that failed coroutines returned exceptions
    assert isinstance(results[1], FakeException)
    assert str(results[1]) == "Test exception"
    assert isinstance(results[3], FakeException)
    assert str(results[3]) == "Test exception"


@mark.asyncio
async def test_return_exceptions_inside_scope_task_group() -> None:
    async def good(value: int) -> int:
        return value * 10

    async def bad() -> int:
        raise FakeException("boom")

    coroutines = [good(1), bad(), good(2), bad()]
    async with ctx.scope("tg_concurrently"):
        results = await concurrently(coroutines, return_exceptions=True)

    assert len(results) == 4
    assert results[0] == 10
    assert isinstance(results[1], FakeException) and str(results[1]) == "boom"
    assert results[2] == 20
    assert isinstance(results[3], FakeException) and str(results[3]) == "boom"


@mark.asyncio
async def test_cancels_running_tasks_on_cancellation() -> None:
    started: list[int] = []
    completed: list[int] = []

    async def slow_coro(element: int) -> int:
        started.append(element)
        try:
            await sleep(10)  # Long sleep that should be cancelled
            completed.append(element)
            return element * 2
        except CancelledError:
            raise

    coroutines = [slow_coro(i) for i in range(5)]

    # Run the process with cancellation
    with raises(CancelledError):
        task = create_task(
            concurrently(coroutines),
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

    async def tracking_coro(element: int) -> int:
        nonlocal max_concurrent
        currently_running.add(element)
        max_concurrent = max(max_concurrent, len(currently_running))
        await sleep(0.05)  # Short sleep to allow concurrency
        currently_running.remove(element)
        return element * 2

    coroutines = [tracking_coro(i) for i in range(10)]
    results = await concurrently(coroutines, concurrent_tasks=3)
    assert max_concurrent <= 3
    assert list(results) == [i * 2 for i in range(10)]
    assert currently_running == set()


@mark.asyncio
async def test_works_with_different_return_types() -> None:
    async def int_coro() -> int:
        return 42

    async def str_coro() -> str:
        return "hello"

    async def float_coro() -> float:
        return 3.14

    coroutines = [int_coro(), str_coro(), float_coro()]
    results = await concurrently(coroutines)
    assert results[0] == 42
    assert results[1] == "hello"
    assert results[2] == 3.14


@mark.asyncio
async def test_handles_mixed_success_and_failure() -> None:
    async def success_coro(value: int) -> str:
        return f"Success: {value}"

    async def failure_coro(value: int) -> str:
        raise FakeException(f"Failed on {value}")

    coroutines = [
        success_coro(1),
        failure_coro(2),
        success_coro(3),
        failure_coro(4),
        success_coro(5),
    ]

    results = await concurrently(coroutines, return_exceptions=True)

    assert results[0] == "Success: 1"
    assert isinstance(results[1], FakeException)
    assert str(results[1]) == "Failed on 2"
    assert results[2] == "Success: 3"
    assert isinstance(results[3], FakeException)
    assert str(results[3]) == "Failed on 4"
    assert results[4] == "Success: 5"


@mark.asyncio
async def test_exception_details_preserved() -> None:
    class CustomError(Exception):
        def __init__(self, code: int, message: str) -> None:
            self.code = code
            super().__init__(message)

    async def good_coro() -> int:
        return 100

    async def bad_coro() -> int:
        raise CustomError(404, "Not found")

    coroutines = [good_coro(), bad_coro(), good_coro()]
    results = await concurrently(coroutines, return_exceptions=True)

    assert results[0] == 100
    assert isinstance(results[1], CustomError)
    assert results[1].code == 404
    assert str(results[1]) == "Not found"
    assert results[2] == 100


@mark.asyncio
async def test_works_with_async_generators_as_source() -> None:
    async def make_coro(value: int) -> int:
        return value * 2

    async def async_generator() -> AsyncGenerator[Coroutine[None, None, int]]:
        for i in range(5):
            yield make_coro(i)

    results = await concurrently(async_generator())
    assert list(results) == [0, 2, 4, 6, 8]


@mark.asyncio
async def test_single_coroutine() -> None:
    async def single_coro() -> str:
        await sleep(0.01)
        return "single result"

    results = await concurrently([single_coro()])
    assert list(results) == ["single result"]


@mark.asyncio
async def test_no_tasks_with_return_exceptions_false() -> None:
    """Test the edge case where no tasks are spawned with return_exceptions=False"""
    results = await concurrently([], return_exceptions=False)
    assert list(results) == []


@mark.asyncio
async def test_no_tasks_with_return_exceptions_true() -> None:
    """Test the edge case where no tasks are spawned with return_exceptions=True"""
    results = await concurrently([], return_exceptions=True)
    assert list(results) == []


@mark.asyncio
async def test_concurrent_limit_larger_than_coroutines() -> None:
    """Test when concurrent_tasks is larger than the number of coroutines"""

    async def simple_coro(value: int) -> int:
        return value

    coroutines = [simple_coro(i) for i in range(3)]
    results = await concurrently(coroutines, concurrent_tasks=10)
    assert list(results) == [0, 1, 2]


@mark.asyncio
async def test_all_coroutines_fail_with_return_exceptions() -> None:
    """Test when all coroutines fail but return_exceptions=True"""

    async def failing_coro(value: int) -> int:
        raise FakeException(f"Error {value}")

    coroutines = [failing_coro(i) for i in range(3)]
    results = await concurrently(coroutines, return_exceptions=True)

    assert len(results) == 3
    for i, result in enumerate(results):
        assert isinstance(result, FakeException)
        assert str(result) == f"Error {i}"


@mark.asyncio
async def test_closes_the_source_when_exhausted() -> None:
    closed: list[str] = []

    async def value(element: int) -> int:
        return element

    async def tracked_coroutines() -> AsyncGenerator[Coroutine[None, None, int]]:
        try:
            for element in range(3):
                yield value(element)

        finally:
            closed.append("source")

    assert list(await concurrently(tracked_coroutines())) == [0, 1, 2]
    assert closed == ["source"]


@mark.asyncio
async def test_closes_the_source_when_a_coroutine_fails() -> None:
    closed: list[str] = []

    async def failing() -> int:
        raise FakeException("Test exception")

    async def tracked_coroutines() -> AsyncGenerator[Coroutine[None, None, int]]:
        try:
            while True:
                yield failing()

        finally:
            closed.append("source")

    # both running coroutines fail together, so their errors are raised as a group
    with raises(ExceptionGroup) as failure:
        await concurrently(tracked_coroutines())

    assert all(isinstance(error, FakeException) for error in failure.value.exceptions)
    assert closed == ["source"]


@mark.asyncio
async def test_rejects_coroutines_which_can_not_be_released() -> None:
    async def coro() -> int:
        return 1

    class AsyncIterableSource:
        """An async source without `aclose`, which could not be released."""

        def __aiter__(self) -> AsyncIterableSource:
            return self

        async def __anext__(self) -> Coroutine[None, None, int]:
            return coro()

    # iterating it rejects the source, typing rejects it ahead of runtime
    with raises(TypeError):
        await concurrently(
            AsyncIterableSource(),  # ty: ignore[invalid-argument-type]
        )


@mark.asyncio
async def test_raises_coroutine_error_while_awaiting_a_slow_source() -> None:
    async def handler(element: int) -> int:
        if element == 0:
            raise FakeException("coroutine failed")

        await sleep(10)  # keep the remaining slots busy
        return element

    async def slow_source() -> AsyncGenerator[Coroutine[None, None, int]]:
        for element in range(10):
            await sleep(0.01)  # suspends between the elements
            yield handler(element)

    # the task group aborts on the failure while the source is awaited, and the
    # coroutine error has to surface instead of that cancellation or an exception group
    with raises(FakeException, match="coroutine failed"):
        await concurrently(slow_source(), concurrent_tasks=4)


@mark.asyncio
async def test_rejects_no_concurrent_tasks_before_anything_starts() -> None:
    async def coro() -> int:
        return 1

    pending: Coroutine[None, None, int] = coro()
    with raises(ValueError, match="concurrent_tasks has to be greater than 0, got 0") as failure:
        await concurrently([pending], concurrent_tasks=0)

    # translated from the error of the semaphore, which is kept as its cause
    assert isinstance(failure.value.__cause__, ValueError)
    assert getcoroutinestate(pending) == CORO_CREATED
    pending.close()
