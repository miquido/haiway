from asyncio import CancelledError, Task, sleep
from collections.abc import Coroutine
from functools import partial
from unittest import TestCase

from pytest import MonkeyPatch, mark, raises

from haiway import retry
from haiway.helpers import retries


class FakeException(Exception):
    pass


@mark.asyncio
async def test_returns_value_without_errors() -> None:
    executions: int = 0

    @retry
    def compute(value: str, /) -> str:
        nonlocal executions
        executions += 1
        return value

    assert compute("expected") == "expected"
    assert executions == 1


@mark.asyncio
async def test_retries_with_errors() -> None:
    executions: int = 0

    @retry
    def compute(value: str, /) -> str:
        nonlocal executions
        executions += 1
        if executions == 1:
            raise FakeException()
        else:
            return value

    assert compute("expected") == "expected"
    assert executions == 2


@mark.asyncio
async def test_logs_issue_with_errors() -> None:
    executions: int = 0
    test_case = TestCase()

    @retry
    def compute(value: str, /) -> str:
        nonlocal executions
        executions += 1
        if executions == 1:
            raise FakeException("fake")
        else:
            return value

    with test_case.assertLogs() as logs:
        compute("expected")
        assert executions == 2
        assert logs.output[0].startswith(
            f"ERROR:root:Attempting to retry {compute.__name__} which failed due to an error"
        )
        # the failure is reported with its traceback, as the async retry does
        assert logs.records[0].exc_info is not None
        assert logs.records[0].exc_info[1] is not None  # ty: ignore[not-subscriptable]
        assert str(logs.records[0].exc_info[1]) == "fake"  # ty: ignore[not-subscriptable]


@mark.asyncio
async def test_fails_with_exceeding_errors() -> None:
    executions: int = 0

    @retry(limit=1)
    def compute(value: str, /) -> str:
        nonlocal executions
        executions += 1
        raise FakeException()

    with raises(FakeException):
        compute("expected")
    assert executions == 2


@mark.asyncio
async def test_fails_with_cancellation() -> None:
    executions: int = 0

    @retry(limit=1)
    def compute(value: str, /) -> str:
        nonlocal executions
        executions += 1
        raise CancelledError()

    with raises(CancelledError):
        compute("expected")
    assert executions == 1


@mark.asyncio
async def test_retries_with_selected_errors() -> None:
    executions: int = 0

    @retry
    def compute(value: str, /) -> str:
        nonlocal executions
        executions += 1
        if executions == 1:
            raise FakeException()
        else:
            return value

    assert compute("expected") == "expected"
    assert executions == 2


@mark.asyncio
async def test_fails_with_not_selected_errors() -> None:
    executions: int = 0

    def should_retry(exc: Exception) -> bool:
        return isinstance(exc, ValueError)

    @retry(catching=should_retry)
    def compute(value: str, /) -> str:
        nonlocal executions
        executions += 1
        raise FakeException()

    with raises(FakeException):
        compute("expected")

    assert executions == 1


@mark.asyncio
async def test_retries_with_custom_predicate() -> None:
    executions: int = 0
    observed: list[Exception] = []

    def should_retry(exc: Exception) -> bool:
        observed.append(exc)
        return isinstance(exc, FakeException)

    @retry(catching=should_retry)
    def compute(value: str, /) -> str:
        nonlocal executions
        executions += 1
        if executions == 1:
            raise FakeException("retryable")
        else:
            return value

    assert compute("expected") == "expected"
    assert executions == 2
    assert len(observed) == 1
    assert isinstance(observed[0], FakeException)


@mark.asyncio
async def test_async_returns_value_without_errors() -> None:
    executions: int = 0

    @retry
    async def compute(value: str, /) -> str:
        nonlocal executions
        executions += 1
        return value

    assert await compute("expected") == "expected"
    assert executions == 1


@mark.asyncio
async def test_async_retries_with_errors() -> None:
    executions: int = 0

    @retry
    async def compute(value: str, /) -> str:
        nonlocal executions
        executions += 1
        if executions == 1:
            raise FakeException()
        else:
            return value

    assert await compute("expected") == "expected"
    assert executions == 2


@mark.asyncio
async def test_async_fails_with_exceeding_errors() -> None:
    executions: int = 0

    @retry(limit=1)
    async def compute(value: str, /) -> str:
        nonlocal executions
        executions += 1
        raise FakeException()

    with raises(FakeException):
        await compute("expected")
    assert executions == 2


@mark.asyncio
async def test_async_fails_with_cancellation() -> None:
    executions: int = 0

    @retry(limit=1)
    async def compute(value: str, /) -> str:
        nonlocal executions
        executions += 1
        raise CancelledError()

    with raises(CancelledError):
        await compute("expected")
    assert executions == 1


@mark.asyncio
async def test_async_fails_when_cancelled() -> None:
    executions: int = 0

    @retry(limit=1)
    async def compute(value: str, /) -> str:
        nonlocal executions
        executions += 1
        await sleep(1)
        return value

    with raises(CancelledError):
        task = Task(compute("expected"))
        await sleep(0.02)
        task.cancel()
        await task
    assert executions == 1


@mark.asyncio
async def test_async_uses_delay_with_errors(monkeypatch: MonkeyPatch) -> None:
    executions: int = 0
    delays: list[float] = []

    async def record_delay(delay: float, /) -> None:
        delays.append(delay)

    # assert the requested delays instead of measuring wall clock time
    monkeypatch.setattr(retries, "sleep", record_delay)

    @retry(limit=2, delay=0.05)
    async def compute(value: str, /) -> str:
        nonlocal executions
        executions += 1
        raise FakeException()

    with raises(FakeException):
        await compute("expected")
    assert delays == [0.05, 0.05]
    assert executions == 3


@mark.asyncio
async def test_async_uses_computed_delay_with_errors(monkeypatch: MonkeyPatch) -> None:
    executions: int = 0
    delays: list[float] = []

    async def record_delay(delay: float, /) -> None:
        delays.append(delay)

    # assert the requested delays instead of measuring wall clock time
    monkeypatch.setattr(retries, "sleep", record_delay)

    @retry(limit=2, delay=lambda attempt, _: attempt * 0.035)
    async def compute(value: str, /) -> str:
        nonlocal executions
        executions += 1
        raise FakeException()

    with raises(FakeException):
        await compute("expected")
    assert delays == [0.035, 0.07]
    assert executions == 3


@mark.asyncio
async def test_async_logs_issue_with_errors() -> None:
    executions: int = 0
    test_case = TestCase()

    @retry
    async def compute(value: str, /) -> str:
        nonlocal executions
        executions += 1
        if executions == 1:
            raise FakeException("fake")
        else:
            return value

    with test_case.assertLogs() as logs:
        await compute("expected")
        assert executions == 2
        assert logs.output[0].startswith(
            f"ERROR:root:Attempting to retry {compute.__name__} which failed due to an error"
        )


@mark.asyncio
async def test_async_retries_with_selected_errors() -> None:
    executions: int = 0

    @retry
    async def compute(value: str, /) -> str:
        nonlocal executions
        executions += 1
        if executions == 1:
            raise FakeException()
        else:
            return value

    assert await compute("expected") == "expected"
    assert executions == 2


@mark.asyncio
async def test_async_fails_with_not_selected_errors() -> None:
    executions: int = 0

    def should_retry(exc: Exception) -> bool:
        return isinstance(exc, ValueError)

    @retry(catching=should_retry)
    async def compute(value: str, /) -> str:
        nonlocal executions
        executions += 1
        raise FakeException()

    with raises(FakeException):
        await compute("expected")

    assert executions == 1


@mark.asyncio
async def test_async_retries_with_custom_predicate() -> None:
    executions: int = 0
    observed: list[Exception] = []

    def should_retry(exc: Exception) -> bool:
        observed.append(exc)
        return isinstance(exc, FakeException)

    @retry(catching=should_retry)
    async def compute(value: str, /) -> str:
        nonlocal executions
        executions += 1
        if executions == 1:
            raise FakeException("retryable")
        else:
            return value

    assert await compute("expected") == "expected"
    assert executions == 2
    assert len(observed) == 1
    assert isinstance(observed[0], FakeException)


def test_sync_uses_delay_with_errors(monkeypatch: MonkeyPatch) -> None:
    executions: int = 0
    delays: list[float] = []

    # assert the requested delays instead of measuring wall clock time
    monkeypatch.setattr(retries, "sleep_sync", delays.append)

    @retry(limit=2, delay=0.05)
    def compute(value: str, /) -> str:
        nonlocal executions
        executions += 1
        raise FakeException()

    with raises(FakeException):
        compute("expected")

    assert delays == [0.05, 0.05]
    assert executions == 3


def test_sync_uses_integer_delay_as_seconds(monkeypatch: MonkeyPatch) -> None:
    delays: list[float] = []
    monkeypatch.setattr(retries, "sleep_sync", delays.append)

    @retry(limit=1, delay=2)
    def compute() -> None:
        raise FakeException()

    with raises(FakeException):
        compute()

    assert delays == [2.0]
    assert isinstance(delays[0], float)


def test_sync_uses_computed_delay_with_errors(monkeypatch: MonkeyPatch) -> None:
    delays: list[float] = []
    seen: list[tuple[int, type[Exception]]] = []
    monkeypatch.setattr(retries, "sleep_sync", delays.append)

    def make_delay(attempt: int, exc: Exception) -> float:
        seen.append((attempt, type(exc)))
        return attempt * 0.035

    @retry(limit=2, delay=make_delay)
    def compute() -> None:
        raise FakeException()

    with raises(FakeException):
        compute()

    assert delays == [0.035, 0.07]
    assert seen == [(1, FakeException), (2, FakeException)]


def test_sync_without_delay_does_not_sleep(monkeypatch: MonkeyPatch) -> None:
    delays: list[float] = []
    monkeypatch.setattr(retries, "sleep_sync", delays.append)
    executions: int = 0

    @retry(limit=3)
    def compute() -> str:
        nonlocal executions
        executions += 1
        if executions < 3:
            raise FakeException()

        return "done"

    assert compute() == "done"
    assert delays == []
    assert executions == 3


def test_sync_does_not_sleep_for_errors_which_are_not_retried(monkeypatch: MonkeyPatch) -> None:
    delays: list[float] = []
    monkeypatch.setattr(retries, "sleep_sync", delays.append)

    @retry(limit=3, delay=1, catching=FakeException)
    def compute() -> None:
        raise ValueError("not retried")

    with raises(ValueError):
        compute()

    assert delays == []


def test_sync_stops_sleeping_after_success(monkeypatch: MonkeyPatch) -> None:
    delays: list[float] = []
    monkeypatch.setattr(retries, "sleep_sync", delays.append)
    executions: int = 0

    @retry(limit=5, delay=0.5)
    def compute() -> int:
        nonlocal executions
        executions += 1
        if executions == 1:
            raise FakeException()

        return executions

    assert compute() == 2
    assert delays == [0.5]


@mark.parametrize("delay", (True, False, -1, -0.5, float("nan"), float("inf"), float("-inf")))
def test_rejects_an_invalid_numeric_delay(delay: object) -> None:
    with raises(ValueError):
        retry(delay=delay)  # ty: ignore[invalid-argument-type]


def test_retries_partial_without_logging_its_arguments() -> None:
    executions: int = 0
    test_case = TestCase()

    def compute(value: str, /) -> str:
        nonlocal executions
        executions += 1
        if executions == 1:
            raise FakeException("fake")

        return value

    with test_case.assertLogs() as logs:
        assert retry(partial(compute, "expected"))() == "expected"

    assert executions == 2
    assert "Attempting to retry partial which failed due to an error" in logs.output[0]
    assert "expected" not in logs.records[0].getMessage()


@mark.asyncio
async def test_retries_partial_of_coroutine_function() -> None:
    executions: int = 0
    test_case = TestCase()

    async def compute(value: str, /) -> str:
        nonlocal executions
        executions += 1
        if executions == 1:
            raise FakeException("fake")

        return value

    with test_case.assertLogs() as logs:
        assert await retry(partial(compute, "expected"))() == "expected"

    assert executions == 2
    assert "Attempting to retry partial which failed due to an error" in logs.output[0]
    assert "expected" not in logs.records[0].getMessage()


class AsyncCallable:
    def __init__(
        self,
        *errors: BaseException,
    ) -> None:
        self.errors: list[BaseException] = list(errors)
        self.executions: int = 0

    async def __call__(self, value: str, /) -> str:
        self.executions += 1
        if self.errors:
            raise self.errors.pop(0)

        return value


@mark.asyncio
async def test_retries_object_with_async_call() -> None:
    function = AsyncCallable(FakeException("fake"))

    assert await retry(function)("expected") == "expected"
    assert function.executions == 2


@mark.asyncio
async def test_retries_partial_of_object_with_async_call() -> None:
    function = AsyncCallable(FakeException("fake"))

    assert await retry(partial(function, "expected"))() == "expected"
    assert function.executions == 2


@mark.asyncio
async def test_fails_object_with_async_call_after_exceeding_limit() -> None:
    function = AsyncCallable(*(FakeException(str(index)) for index in range(4)))

    with raises(FakeException, match="2"):
        await retry(limit=2)(function)("expected")

    assert function.executions == 3


@mark.asyncio
async def test_delays_retries_of_object_with_async_call() -> None:
    delays: list[tuple[int, str]] = []

    def delay(attempt: int, exception: Exception) -> float:
        delays.append((attempt, str(exception)))
        return 0.001

    function = AsyncCallable(FakeException("first"), FakeException("second"))

    assert await retry(limit=2, delay=delay)(function)("expected") == "expected"
    assert delays == [(1, "first"), (2, "second")]


@mark.asyncio
async def test_does_not_retry_cancelled_object_with_async_call() -> None:
    function = AsyncCallable(CancelledError(), FakeException("fake"))

    with raises(CancelledError):
        await retry(limit=3, catching=lambda _: True)(function)("expected")

    assert function.executions == 1


def test_retries_class_whose_instances_have_async_call() -> None:
    executions: int = 0

    class Created:
        def __init__(self) -> None:
            nonlocal executions
            executions += 1
            if executions == 1:
                raise FakeException("fake")

        async def __call__(self) -> None:
            pass

    # creating an instance is not asynchronous, whichever way the instance is called
    assert isinstance(retry(Created)(), Created)
    assert executions == 2


@mark.asyncio
async def test_does_not_await_result_of_sync_function() -> None:
    function = AsyncCallable(FakeException("fake"))
    executions: int = 0

    def giving_coroutine(value: str, /) -> Coroutine[None, None, str]:
        nonlocal executions
        executions += 1
        return function(value)

    result = retry(giving_coroutine)("expected")
    assert executions == 1  # called right away, not when awaited

    with raises(FakeException):
        await result

    assert executions == 1
    assert function.executions == 1
