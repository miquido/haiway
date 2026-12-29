import asyncio
import logging
from collections.abc import Callable
from types import TracebackType
from typing import Any, Literal

import pytest

from haiway import State, ctx
from haiway.context import ContextPresets, Disposable, Disposables, DisposableState
from haiway.context.unwinding import unwind
from haiway.helpers import cache_externally


@pytest.mark.asyncio
async def test_body_explicit_cause_is_kept_when_tasks_fail() -> None:
    async def failing() -> None:
        raise ValueError("task")

    root = KeyError("root")
    with pytest.raises(RuntimeError) as info:
        async with ctx.scope("cause"):
            ctx.spawn(failing)
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            raise RuntimeError("body") from root

    assert info.value.__cause__ is root


@pytest.mark.asyncio
async def test_body_without_cause_gets_task_failure_as_cause() -> None:
    async def failing() -> None:
        raise ValueError("task")

    with pytest.raises(RuntimeError) as info:
        async with ctx.scope("cause"):
            ctx.spawn(failing)
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            raise RuntimeError("body")

    assert isinstance(info.value.__cause__, ValueError)


@pytest.mark.asyncio
async def test_task_spawned_while_cancelling_is_cancelled() -> None:
    spawned: list[asyncio.Task[None]] = []

    async def child() -> None:
        await asyncio.sleep(10)

    async def parent() -> None:
        try:
            await asyncio.sleep(10)

        except asyncio.CancelledError:
            spawned.append(ctx.spawn(child))
            raise

    with pytest.raises(RuntimeError):
        async with ctx.scope("cancelling"):
            ctx.spawn(parent)
            await asyncio.sleep(0)
            raise RuntimeError("fail")

    assert len(spawned) == 1
    assert spawned[0].cancelled()


@pytest.mark.asyncio
async def test_external_cache_write_failure_does_not_fail_scope() -> None:
    async def read(key: str) -> int | None:
        return None

    async def write(key: str, value: int) -> None:
        raise OSError("write failed")

    @cache_externally(make_key=lambda: "key", read=read, write=write)
    async def compute() -> int:
        return 1

    async with ctx.scope("cache"):
        assert await compute() == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("hops", range(4))
async def test_disposal_errors_are_logged_when_cancellation_lands_on_completion(
    hops: int,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # the cancellation is delayed by a number of loop iterations, so that one of
    # them lands exactly when the disposal has completed but the caller did not resume
    loop = asyncio.get_running_loop()
    caller: asyncio.Task[None] | None = None

    def cancel_later(remaining: int) -> None:
        if remaining > 0:
            loop.call_soon(cancel_later, remaining - 1)

        elif caller is not None:
            caller.cancel()

    class Failing:
        async def __aenter__(self) -> tuple[()]:
            return ()

        async def __aexit__(self, *args: object) -> None:
            cancel_later(hops)
            raise OSError("close failed")

    disposables = Disposables.of(Failing())
    await disposables.__aenter__()

    async def dispose() -> None:
        await disposables.__aexit__(None, None, None)

    caller = asyncio.create_task(dispose())
    with caplog.at_level("ERROR"), pytest.raises(asyncio.CancelledError):
        await caller

    assert any(
        record.exc_info is not None and record.exc_info[0] is OSError  # ty: ignore[not-subscriptable]
        for record in caplog.records
    )


class _Ping(State):
    value: int = 0


class _Resource:
    def __init__(self, log: list[str]) -> None:
        self._log: list[str] = log

    async def __aenter__(self) -> State:
        return _Ping()

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        self._log.append("disposed")


@pytest.mark.asyncio
async def test_late_subscription_within_nested_scope_finishes() -> None:
    async def scope_with_late_subscriber() -> None:
        async with ctx.scope("outer"):
            async with ctx.scope("inner"):

                async def late_subscriber() -> None:
                    await asyncio.sleep(0.01)
                    async for _ in ctx.subscribe(_Ping):
                        pass

                ctx.spawn(late_subscriber)

    await asyncio.wait_for(scope_with_late_subscriber(), timeout=1.0)


@pytest.mark.asyncio
async def test_tasks_spawned_within_disposables_are_joined_before_disposal() -> None:
    log: list[str] = []

    async def task() -> None:
        await asyncio.sleep(0.02)
        log.append("task")

    async with ctx.scope("disposables"):
        async with ctx.disposables(_Resource(log)):
            ctx.spawn(task)

    assert log == ["task", "disposed"]


@pytest.mark.asyncio
async def test_tasks_of_failing_disposables_body_are_cancelled_and_disposed() -> None:
    log: list[str] = []

    async def task() -> None:
        try:
            await asyncio.sleep(10)

        except asyncio.CancelledError:
            log.append("cancelled")
            raise

    with pytest.raises(RuntimeError):
        async with ctx.scope("disposables"):
            async with ctx.disposables(_Resource(log)):
                ctx.spawn(task)
                await asyncio.sleep(0)
                raise RuntimeError("body")

    assert log == ["cancelled", "disposed"]


class _Outcome:
    def __init__(self, log: list[BaseException | None]) -> None:
        self._log: list[BaseException | None] = log

    async def __aenter__(self) -> State:
        return _Ping()

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        self._log.append(exc_val)


@pytest.mark.asyncio
async def test_disposables_are_released_with_the_failure_of_a_task() -> None:
    seen: list[BaseException | None] = []

    async def failing() -> None:
        raise RuntimeError("task")

    with pytest.raises(RuntimeError, match="task"):
        async with ctx.scope("disposables"):
            async with ctx.disposables(_Outcome(seen)):
                ctx.spawn(failing)

    assert len(seen) == 1
    assert isinstance(seen[0], RuntimeError)


@pytest.mark.asyncio
async def test_disposables_are_released_with_the_cancellation_of_the_join() -> None:
    seen: list[BaseException | None] = []
    joining: asyncio.Event = asyncio.Event()

    async def scope() -> None:
        async with ctx.scope("disposables"):
            async with ctx.disposables(_Outcome(seen)):
                ctx.spawn(asyncio.sleep, 10)
                joining.set()

    task: asyncio.Task[None] = asyncio.create_task(scope())
    await joining.wait()
    await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert len(seen) == 1
    assert isinstance(seen[0], asyncio.CancelledError)


type _Releasing = Literal["scope", "disposables"]


async def _released(
    releasing: _Releasing,
    disposable: Disposable,
    body: Callable[[], Any],
) -> None:
    match releasing:
        case "scope":
            async with ctx.scope("releasing", disposables=(disposable,)):
                body()

        case "disposables":
            async with ctx.scope("releasing"), ctx.disposables(disposable):
                body()


class _Exiting:
    def __init__(
        self,
        exiting: Callable[[], Any],
    ) -> None:
        self._exiting: Callable[[], Any] = exiting

    async def __aenter__(self) -> tuple[()]:
        return ()

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        await self._exiting()


def _logged(
    caplog: pytest.LogCaptureFixture,
    failure: BaseException,
) -> list[str]:
    return [
        record.getMessage()
        for record in caplog.records
        if record.exc_info is not None and record.exc_info[1] is failure  # ty: ignore[not-subscriptable]
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("releasing", ["scope", "disposables"])
async def test_cancellation_while_releasing_wins_over_task_failure(
    releasing: _Releasing,
    caplog: pytest.LogCaptureFixture,
) -> None:
    disposing: asyncio.Event = asyncio.Event()
    released: asyncio.Event = asyncio.Event()
    failure = RuntimeError("task")

    async def failing() -> None:
        raise failure

    async def exiting() -> None:
        disposing.set()
        await released.wait()

    task: asyncio.Task[None] = asyncio.create_task(
        _released(releasing, _Exiting(exiting), lambda: ctx.spawn(failing))
    )
    await disposing.wait()
    task.cancel("stopping")  # delivered while the disposables are released
    released.set()
    with caplog.at_level(logging.ERROR), pytest.raises(asyncio.CancelledError) as cancelled:
        await task

    assert task.cancelled()
    assert cancelled.value.args == ("stopping",)
    # the failure of the task is not lost - logged when it failed, and when it gave way
    expected: str = "Scope" if releasing == "scope" else "Disposables"
    assert any(
        message.endswith(f"{expected} exit errors: failure logged, raising CancelledError instead")
        for message in _logged(caplog, failure)
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("releasing", ["scope", "disposables"])
async def test_timeout_while_releasing_wins_over_task_failure(releasing: _Releasing) -> None:
    loop = asyncio.get_running_loop()

    async def failing() -> None:
        raise RuntimeError("task")

    async def scenario() -> None:
        async with asyncio.timeout(None) as deadline:

            async def exiting() -> None:
                deadline.reschedule(loop.time())  # expires while the disposables are released
                await asyncio.sleep(0.01)

            await _released(releasing, _Exiting(exiting), lambda: ctx.spawn(failing))

    with pytest.raises(TimeoutError):
        await scenario()


@pytest.mark.asyncio
@pytest.mark.parametrize("releasing", ["scope", "disposables"])
async def test_cancellation_of_the_join_wins_over_disposal_failure(
    releasing: _Releasing,
    caplog: pytest.LogCaptureFixture,
) -> None:
    joining: asyncio.Event = asyncio.Event()
    failure = OSError("close failed")

    async def exiting() -> None:
        raise failure

    def body() -> None:
        ctx.spawn(asyncio.sleep, 10)
        joining.set()

    task: asyncio.Task[None] = asyncio.create_task(_released(releasing, _Exiting(exiting), body))
    await joining.wait()
    await asyncio.sleep(0)
    task.cancel()  # delivered while the tasks are joined
    with caplog.at_level(logging.ERROR), pytest.raises(asyncio.CancelledError):
        await task

    assert task.cancelled()
    expected: str = "Scope" if releasing == "scope" else "Disposables"
    assert any(
        message.endswith(f"{expected} exit errors: failure logged, raising CancelledError instead")
        for message in _logged(caplog, failure)
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("releasing", ["scope", "disposables"])
async def test_generator_exit_while_releasing_wins_over_task_failure(
    releasing: _Releasing,
) -> None:
    async def failing() -> None:
        raise RuntimeError("task")

    async def exiting() -> None:
        raise GeneratorExit()

    with pytest.raises(GeneratorExit):
        await _released(releasing, _Exiting(exiting), lambda: ctx.spawn(failing))


@pytest.mark.asyncio
async def test_exit_of_the_process_is_not_given_way_to_a_cancellation() -> None:
    def cancelled(*_: object) -> None:
        raise asyncio.CancelledError("stopping")

    def exiting(*_: object) -> None:
        raise SystemExit(3)

    # exited in reverse - the cancellation is collected first, then the exit of the process
    with pytest.raises(BaseExceptionGroup) as caught:
        await unwind([exiting, cancelled], None, None, None, message="Exit errors")

    assert [type(exc) for exc in caught.value.exceptions] == [asyncio.CancelledError, SystemExit]


class _Logging:
    def __init__(
        self,
        log: list[str],
        name: str,
        exiting: Callable[[], Any] | None = None,
    ) -> None:
        self._log: list[str] = log
        self._name: str = name
        self._exiting: Callable[[], Any] | None = exiting

    async def __aenter__(self) -> tuple[()]:
        return ()

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        if self._exiting is not None:
            await self._exiting()

        await asyncio.sleep(0.01)  # suspends past the cancellation, which must not cut it short
        self._log.append(self._name)


async def _released_in_layers(
    releasing: _Releasing,
    first: Disposable,
    later: Disposable,
) -> None:
    # `first` exits first, `later` in a later step of the same exit
    match releasing:
        case "scope":
            async with ctx.scope(
                ContextPresets.of("releasing", disposables=(lambda: later,)),
                _Ping(value=2),
                disposables=(first,),
            ):
                assert ctx.state(_Ping).value == 2

        case "disposables":
            async with (
                ctx.disposables(later),
                ctx.disposables(first, DisposableState.of(_Ping(value=2))),
            ):
                assert ctx.state(_Ping).value == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("releasing", ["scope", "disposables"])
@pytest.mark.parametrize("cancellations", [1, 2])
async def test_cancellation_while_releasing_lets_every_later_step_finish(
    releasing: _Releasing,
    cancellations: int,
) -> None:
    disposing: asyncio.Event = asyncio.Event()
    log: list[str] = []
    observed: list[tuple[int, int]] = []

    async def exiting() -> None:
        disposing.set()

    async def scenario() -> None:
        async with ctx.scope("outer", _Ping(value=1)):
            try:
                await _released_in_layers(
                    releasing,
                    _Logging(log, "first", exiting),
                    _Logging(log, "later"),
                )

            except asyncio.CancelledError:
                task: asyncio.Task[Any] | None = asyncio.current_task()
                assert task is not None
                # the state of the released layers is gone, the cancellation is counted once
                # for each time it was requested
                observed.append((ctx.state(_Ping).value, task.cancelling()))
                raise

    task: asyncio.Task[None] = asyncio.create_task(scenario())
    await disposing.wait()
    for _ in range(cancellations):
        task.cancel()  # delivered while the first disposable is released
        await asyncio.sleep(0)

    with pytest.raises(asyncio.CancelledError):
        await task

    assert task.cancelled()
    assert log == ["first", "later"]
    assert observed == [(1, cancellations)]


@pytest.mark.asyncio
@pytest.mark.parametrize("releasing", ["scope", "disposables"])
async def test_cancelled_body_wins_over_exit_failure(
    releasing: _Releasing,
    caplog: pytest.LogCaptureFixture,
) -> None:
    entered: asyncio.Event = asyncio.Event()
    log: list[str] = []
    failure = OSError("close failed")
    observed: list[int] = []

    async def exiting() -> None:
        raise failure

    async def body() -> None:
        entered.set()
        await asyncio.sleep(10)

    async def scenario() -> None:
        async with ctx.scope("outer", _Ping(value=1)):
            try:
                match releasing:
                    case "scope":
                        async with ctx.scope(
                            ContextPresets.of(
                                "releasing", disposables=(lambda: _Logging(log, "later"),)
                            ),
                            _Ping(value=2),
                            disposables=(_Exiting(exiting),),
                        ):
                            await body()

                    case "disposables":
                        async with (
                            ctx.disposables(_Logging(log, "later")),
                            ctx.disposables(_Exiting(exiting), DisposableState.of(_Ping(value=2))),
                        ):
                            await body()

            except asyncio.CancelledError:
                observed.append(ctx.state(_Ping).value)
                raise

    task: asyncio.Task[None] = asyncio.create_task(scenario())
    await entered.wait()
    task.cancel("stopping")  # delivered to the body, the exit then fails
    with caplog.at_level(logging.ERROR), pytest.raises(asyncio.CancelledError) as cancelled:
        await task

    assert task.cancelled()
    assert cancelled.value.args == ("stopping",)
    # every step of the exit ran - the later disposable and the restore of the state
    assert log == ["later"]
    assert observed == [1]
    expected: str = "Scope" if releasing == "scope" else "Disposables"
    assert any(
        message.endswith(f"{expected} exit errors: failure logged, raising CancelledError instead")
        for message in _logged(caplog, failure)
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("releasing", ["scope", "disposables"])
async def test_timeout_of_the_body_wins_over_exit_failure(releasing: _Releasing) -> None:
    async def exiting() -> None:
        raise OSError("close failed")

    async def body() -> None:
        await asyncio.sleep(10)

    async def scenario() -> None:
        async with asyncio.timeout(0.01):
            match releasing:
                case "scope":
                    async with ctx.scope("releasing", disposables=(_Exiting(exiting),)):
                        await body()

                case "disposables":
                    async with ctx.scope("releasing"), ctx.disposables(_Exiting(exiting)):
                        await body()

    with pytest.raises(TimeoutError):
        await scenario()
