import asyncio
import time
from collections.abc import Callable
from typing import Any

from pytest import mark

from haiway import ObservabilityLevel, State
from haiway.context.managed import (
    InMemoryTaskStore,
    ManagedTasks,
    RegisteredTask,
    TaskError,
    TaskInterrupted,
    TaskRaised,
    TaskResult,
    TaskTimeLimitExceeded,
    managed_task,
)
from tests.managed_helpers import Output, Recording, Request, holding, wait_for


async def run_task(
    task: RegisteredTask[Request, Output],
    *,
    time_limit: float | None = None,
    recording: Recording | None = None,
) -> tuple[TaskResult[Output], int]:
    # the result and the number of attempts the store counted
    store = InMemoryTaskStore(tasks=(task,))
    async with holding(store) as holder:
        async with ManagedTasks.scope(
            store=store,
            observability=None if recording is None else recording.observability,
        ):
            handle = await ManagedTasks.spawn(task, Request(), time_limit=time_limit)
            result: TaskResult[Output] = await wait_for(handle.outcome(), 5.0)

        stored = (await holder.read({handle.identifier}))[handle.identifier]

    # the attempt which finished the task is carried by its outcome, not by the failures
    return result, len(stored.failures) + 1


@mark.asyncio
async def test_a_task_is_not_retried_by_default() -> None:
    calls: list[int] = []

    @managed_task(name="plain")
    async def plain(request: Request) -> Output:
        calls.append(1)
        raise ValueError("secret")

    result, attempts = await run_task(plain)

    assert result.content == TaskRaised("builtins.ValueError")
    assert len(calls) == attempts == 1


@mark.asyncio
async def test_a_limit_retries_after_a_fixed_delay() -> None:
    calls: list[float] = []

    @managed_task(name="limited", retry_limit=2, retry_delay=0.1)
    async def limited(request: Request) -> Output:
        calls.append(time.monotonic())
        raise ValueError

    result, attempts = await run_task(limited)

    assert isinstance(result.content, TaskRaised)
    assert len(calls) == attempts == 3
    assert calls[1] - calls[0] >= 0.09 and calls[2] - calls[1] >= 0.09


@mark.asyncio
async def test_a_retry_which_succeeds_gives_the_value() -> None:
    calls: list[int] = []

    @managed_task(name="recovering", retry_limit=3)
    async def recovering(request: Request) -> Output:
        calls.append(1)
        if len(calls) < 3:
            raise ValueError

        return Output(n=len(calls))

    result, attempts = await run_task(recovering)

    assert result.content == Output(n=3)
    assert attempts == 3


@mark.asyncio
async def test_a_delay_function_receives_the_retry_number_and_the_original_exception() -> None:
    raised: list[Exception] = []
    seen: list[tuple[int, Exception]] = []

    def delay(retry: int, error: Exception) -> float:
        seen.append((retry, error))
        return 0.0

    @managed_task(name="delayed", retry_limit=2, retry_delay=delay)
    async def delayed(request: Request) -> Output:
        error = ValueError(f"secret {len(raised)}")
        raised.append(error)
        raise error

    result, attempts = await run_task(delayed)

    assert attempts == 3
    assert [number for number, _ in seen] == [1, 2]
    assert [error for _, error in seen] == raised[:2]
    assert all(error is original for (_, error), original in zip(seen, raised, strict=False))
    assert "secret" not in str(result.content) and "secret" not in repr(result.content)


@mark.asyncio
async def test_catching_a_type_stops_retries_of_other_exceptions() -> None:
    calls: list[str] = []

    @managed_task(name="typed", retry_limit=3, retry_catching=ValueError)
    async def typed(request: Request) -> Output:
        calls.append("x")
        if len(calls) == 1:
            raise ValueError

        raise KeyError

    result, attempts = await run_task(typed)

    assert result.content == TaskRaised("builtins.KeyError")
    assert attempts == 2


@mark.asyncio
async def test_catching_a_predicate_decides_by_the_exception() -> None:
    @managed_task(
        name="predicate",
        retry_limit=3,
        retry_catching=lambda error: "again" in str(error),
    )
    async def predicate(request: Request) -> Output:
        raise ValueError("no")

    result, attempts = await run_task(predicate)

    assert isinstance(result.content, TaskRaised)
    assert attempts == 1


@mark.asyncio
@mark.parametrize(
    ("catching", "attempts"),
    [(TimeoutError, 2), (ConnectionError, 1)],
)
async def test_a_time_limit_is_retried_only_when_catching_matches_timeouts(
    catching: type[Exception],
    attempts: int,
) -> None:
    caught: list[Exception] = []

    def predicate(error: Exception) -> bool:
        caught.append(error)
        return isinstance(error, catching)

    @managed_task(name="slow", retry_limit=1, retry_catching=predicate)
    async def slow(request: Request) -> Output:
        await asyncio.sleep(10)
        return Output()

    result, counted = await run_task(slow, time_limit=0.05)

    assert result.content == TaskTimeLimitExceeded(0.05)
    assert counted == attempts
    assert caught[0] == TaskTimeLimitExceeded(0.05)


@mark.asyncio
async def test_an_interrupted_attempt_passes_task_interrupted() -> None:
    caught: list[Exception] = []

    def predicate(error: Exception) -> bool:
        caught.append(error)
        return True

    @managed_task(name="strays", retry_limit=1, retry_catching=predicate)
    async def strays(request: Request) -> Output:
        raise asyncio.CancelledError

    result, attempts = await run_task(strays)

    assert result.content == TaskInterrupted()
    assert attempts == 2
    # the second failure has no retry left to decide on
    assert caught == [TaskInterrupted()]


@mark.asyncio
async def test_a_group_holding_a_cancellation_is_never_caught() -> None:
    caught: list[Exception] = []

    def predicate(error: Exception) -> bool:
        caught.append(error)
        return True

    @managed_task(name="grouped", retry_limit=2, retry_catching=predicate)
    async def grouped(request: Request) -> Output:
        raise BaseExceptionGroup("x", [asyncio.CancelledError(), ValueError()])

    result, attempts = await run_task(grouped)

    assert isinstance(result.content, TaskRaised)
    assert attempts == 1
    assert caught == []


def raising_catching(error: Exception) -> bool:
    raise RuntimeError("secret")


def raising_delay(retry: int, error: Exception) -> float:
    raise RuntimeError("secret")


@mark.asyncio
@mark.parametrize(
    "settings",
    [
        {"retry_catching": raising_catching},
        {"retry_delay": raising_delay},
        {"retry_delay": lambda retry, error: float("nan")},
        {"retry_delay": lambda retry, error: float("inf")},
        {"retry_delay": lambda retry, error: -1.0},
        {"retry_delay": lambda retry, error: "soon"},
    ],
)
async def test_a_failing_retry_decision_fails_the_task_without_a_retry(
    settings: dict[str, Callable[..., Any]],
) -> None:
    calls: list[int] = []

    @managed_task(name="undecided", retry_limit=2, **settings)
    async def undecided(request: Request) -> Output:
        calls.append(1)
        raise ValueError("secret")

    recording = Recording()
    result, attempts = await run_task(undecided, recording=recording)

    assert result.content == TaskRaised("builtins.ValueError")
    assert len(calls) == attempts == 1
    errors = recording.messages(level=ObservabilityLevel.ERROR, containing="retry")
    assert len(errors) >= 1
    assert all("secret" not in message for message in errors)


@mark.asyncio
async def test_failed_results_of_two_runtimes_are_equal() -> None:
    @managed_task(name="failing", retry_limit=1)
    async def failing(request: Request) -> Output:
        raise ValueError

    inner = InMemoryTaskStore(tasks=(failing,))
    async with ManagedTasks.scope(store=inner):
        task = await ManagedTasks.spawn(failing, Request())
        finished: TaskResult[Output] = await wait_for(task.outcome(), 5.0)

        async with ManagedTasks.scope(store=inner):
            remote = await ManagedTasks.task(task.identifier)
            assert remote is not None
            read: TaskResult[Output] = await wait_for(remote.outcome(), 5.0)

    assert isinstance(finished.content, TaskError)
    assert read == finished
    assert read.content == finished.content
    assert hash(read) == hash(finished)


@mark.asyncio
async def test_a_result_the_store_cannot_keep_fails_the_attempt_and_is_retried() -> None:
    class Text(State):
        text: str

    calls: list[int] = []

    @managed_task(name="surrogate", retry_limit=1)
    async def surrogate(request: Request) -> Text:
        calls.append(1)
        return Text(text="a\ud800" if len(calls) == 1 else "fine")

    async with ManagedTasks.scope(store=InMemoryTaskStore(tasks=(surrogate,))):
        handle = await ManagedTasks.spawn(surrogate, Request())
        result = await wait_for(handle.outcome(), 5.0)

    assert result.content == Text(text="fine")
    assert len(calls) == 2


@mark.asyncio
@mark.parametrize("text", ("a\x00b", "a\ud800"))
async def test_a_result_with_nul_or_a_lone_surrogate_ends_as_raised(text: str) -> None:
    class Text(State):
        text: str

    @managed_task(name="unstorable")
    async def unstorable(request: Request) -> Text:
        return Text(text=text)

    async with ManagedTasks.scope(store=InMemoryTaskStore(tasks=(unstorable,))):
        handle = await ManagedTasks.spawn(unstorable, Request())
        result = await wait_for(handle.outcome(), 5.0)

    assert result.content == TaskRaised("builtins.ValueError")


@mark.asyncio
async def test_escaped_nul_text_in_a_result_is_kept() -> None:
    class Text(State):
        text: str

    @managed_task(name="escaped")
    async def escaped(request: Request) -> Text:
        return Text(text="\\u0000")

    async with ManagedTasks.scope(store=InMemoryTaskStore(tasks=(escaped,))):
        handle = await ManagedTasks.spawn(escaped, Request())
        result = await wait_for(handle.outcome(), 5.0)

    assert result.content == Text(text="\\u0000")
