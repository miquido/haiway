import logging
from asyncio import CancelledError, Event, Task, all_tasks, current_task, ensure_future, sleep
from collections.abc import AsyncGenerator, Coroutine, Iterable
from contextlib import asynccontextmanager
from types import SimpleNamespace, TracebackType
from typing import Any, Never

from pytest import LogCaptureFixture, MonkeyPatch, mark, raises

from haiway import State, ctx
from haiway.context import disposables as disposables_module
from haiway.context.disposables import ContextDisposables, Disposables


class ExampleState(State):
    value: str = "test"


class AnotherExampleState(State):
    data: int = 42


class MockDisposable:
    """Mock disposable for testing that tracks calls and can simulate various behaviors."""

    def __init__(
        self,
        enter_return: Iterable[State] | State = (),
        enter_exception: Exception | None = None,
        exit_exception: Exception | None = None,
    ) -> None:
        self.enter_return = enter_return
        self.enter_exception = enter_exception
        self.exit_exception = exit_exception
        self.enter_called = False
        self.exit_called = False
        self.exit_args: tuple[object, ...] = ()

    async def __aenter__(self) -> Iterable[State] | State:
        self.enter_called = True
        if self.enter_exception:
            raise self.enter_exception
        return self.enter_return

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        self.exit_called = True
        self.exit_args = (exc_type, exc_val, exc_tb)
        if self.exit_exception:
            raise self.exit_exception


@asynccontextmanager
async def disposable_returning_single_state() -> AsyncGenerator[ExampleState]:
    yield ExampleState(value="single")


@asynccontextmanager
async def disposable_returning_multiple_states() -> AsyncGenerator[list[State]]:
    yield [ExampleState(value="first"), AnotherExampleState(data=100)]


def test_context_disposables_empty_is_falsy() -> None:
    disposables = ContextDisposables.of()
    assert not disposables


def test_context_disposables_non_empty_is_truthy() -> None:
    disposables = ContextDisposables.of(MockDisposable())
    assert bool(disposables) is True


@mark.asyncio
async def test_context_disposables_collects_state() -> None:
    state = ExampleState(value="test")
    mock = MockDisposable(enter_return=state)
    disposables = ContextDisposables.of(mock)

    async with disposables:
        assert ctx.state(ExampleState) is state
    assert mock.enter_called
    assert mock.exit_called


@mark.asyncio
async def test_context_disposables_collects_multiple_states() -> None:
    state1 = ExampleState(value="first")
    state2 = AnotherExampleState(data=42)
    mock = MockDisposable(enter_return=[state1, state2])
    disposables = ContextDisposables.of(mock)

    async with disposables:
        assert ctx.state(ExampleState) is state1
        assert ctx.state(AnotherExampleState) is state2
    assert mock.enter_called
    assert mock.exit_called


@mark.asyncio
async def test_context_disposables_enter_exception_propagates() -> None:
    exc = RuntimeError("enter failed")
    mock = MockDisposable(enter_exception=exc)
    disposables = ContextDisposables.of(mock)

    with raises(RuntimeError, match="enter failed"):
        async with disposables:
            pass

    assert mock.enter_called
    assert mock.exit_called is False


@mark.asyncio
async def test_context_disposables_exit_with_single_exception_is_risen() -> None:
    exc = RuntimeError("cleanup failed")
    mock = MockDisposable(exit_exception=exc)
    disposables = ContextDisposables.of(mock)

    with raises(RuntimeError, match="cleanup failed"):
        async with disposables:
            pass

    assert mock.enter_called
    assert mock.exit_called


@mark.asyncio
async def test_context_disposables_exit_with_multiple_exceptions_groups() -> None:
    exc1 = RuntimeError("error 1")
    exc2 = ValueError("error 2")
    mock1 = MockDisposable(exit_exception=exc1)
    mock2 = MockDisposable(exit_exception=exc2)
    disposables = ContextDisposables.of(mock1, mock2)

    with raises(ExceptionGroup) as exc_info:
        async with disposables:
            pass

    exception_group = exc_info.value
    assert "Disposables disposal errors" in str(exception_group)
    assert len(exception_group.exceptions) == 2
    assert exc1 in exception_group.exceptions
    assert exc2 in exception_group.exceptions


@mark.asyncio
async def test_context_disposables_raises_task_and_disposal_failures_together() -> None:
    task_failure = RuntimeError("task failed")
    disposal_failure = ValueError("disposal failed")
    mock = MockDisposable(exit_exception=disposal_failure)

    async def failing() -> None:
        raise task_failure

    with raises(ExceptionGroup) as exc_info:
        async with ctx.scope("test"), ContextDisposables.of(mock):
            ctx.spawn(failing)

    assert exc_info.value.message == "Disposables exit errors"
    assert exc_info.value.exceptions == (task_failure, disposal_failure)
    # the failed task ends the body - the disposables are released against it
    assert mock.exit_args[1] is task_failure


@mark.asyncio
@mark.parametrize("failing", ["ContextState", "ScopeTaskGroup"])
async def test_context_disposables_failed_enter_exits_what_was_entered(
    monkeypatch: MonkeyPatch,
    failing: str,
) -> None:
    failure = RuntimeError("enter failed")

    def fail(*args: object) -> Never:
        raise failure

    monkeypatch.setattr(
        disposables_module,
        failing,
        SimpleNamespace(updating=fail) if failing == "ContextState" else fail,
    )
    mock = MockDisposable(enter_return=ExampleState(value="prepared"))

    async with ctx.scope("test"):
        with raises(RuntimeError) as exc_info:
            async with ContextDisposables.of(mock):
                pass  # pragma: no cover

        assert exc_info.value is failure
        assert mock.exit_args[1] is failure
        assert ctx.state(ExampleState).value == "test"


@mark.asyncio
async def test_disposables_collects_state() -> None:
    async with Disposables.of(disposable_returning_single_state()) as states:
        collected = tuple(states)

    assert len(collected) == 1
    assert isinstance(collected[0], ExampleState)
    assert collected[0].value == "single"


@mark.asyncio
async def test_disposables_collects_multiple_states() -> None:
    async with Disposables.of(disposable_returning_multiple_states()) as states:
        collected = tuple(states)

    assert len(collected) == 2
    assert {type(state) for state in collected} == {ExampleState, AnotherExampleState}
    assert next(state for state in collected if isinstance(state, ExampleState)).value == "first"
    assert next(state for state in collected if isinstance(state, AnotherExampleState)).data == 100


@mark.asyncio
async def test_partial_preparation_failure_disposes_prepared() -> None:
    prepared = MockDisposable(enter_return=ExampleState(value="prepared"))
    failing = MockDisposable(enter_exception=RuntimeError("cannot prepare"))

    with raises(RuntimeError):
        async with ctx.disposables(prepared, failing):
            pass

    # the disposable which was prepared has to be disposed instead of leaking
    assert prepared.enter_called is True
    assert prepared.exit_called is True
    # the one which failed to prepare was never prepared, so it is not disposed
    assert failing.exit_called is False


@mark.asyncio
async def test_preparation_failure_within_scope_is_not_disposed() -> None:
    failing = MockDisposable(enter_exception=RuntimeError("cannot prepare"))

    with raises(RuntimeError):
        async with ctx.scope("test", disposables=(failing,)):
            pass

    assert failing.enter_called is True
    assert failing.exit_called is False


@mark.asyncio
async def test_preparation_failure_reports_original_error() -> None:
    @asynccontextmanager
    async def failing_disposable() -> AsyncGenerator[ExampleState]:
        raise RuntimeError("original failure")
        yield ExampleState()  # pragma: no cover

    with raises(RuntimeError, match="original failure"):
        async with ctx.scope("test", disposables=(failing_disposable(),)):
            pass


@mark.asyncio
async def test_cancelled_preparation_disposes_prepared() -> None:
    entered: Event = Event()

    class FastDisposable:
        def __init__(self) -> None:
            self.exit_called: bool = False

        async def __aenter__(self) -> ExampleState:
            entered.set()
            return ExampleState(value="prepared")

        async def __aexit__(
            self,
            exc_type: type[BaseException] | None,
            exc_val: BaseException | None,
            exc_tb: TracebackType | None,
        ) -> None:
            self.exit_called = True

    class SlowDisposable:
        def __init__(self) -> None:
            self.exit_called: bool = False

        async def __aenter__(self) -> ExampleState:
            await sleep(0.1)
            return ExampleState(value="slow")

        async def __aexit__(
            self,
            exc_type: type[BaseException] | None,
            exc_val: BaseException | None,
            exc_tb: TracebackType | None,
        ) -> None:
            self.exit_called = True

    prepared = FastDisposable()
    slow = SlowDisposable()

    async def entering() -> None:
        async with ctx.scope("test", disposables=(prepared, slow)):
            pass  # pragma: no cover

    task = ensure_future(entering())
    await entered.wait()  # one is prepared, the other is still preparing
    task.cancel()
    with raises(CancelledError):
        await task

    # preparation is atomic - cancelling it midway completes the preparation
    # and disposes everything prepared instead of leaking it
    assert prepared.exit_called is True
    assert slow.exit_called is True


@mark.asyncio
async def test_cancelled_before_preparation_skips_preparation() -> None:
    class NeverPreparedDisposable:
        def __init__(self) -> None:
            self.enter_called: bool = False

        async def __aenter__(self) -> ExampleState:
            self.enter_called = True  # pragma: no cover
            return ExampleState(value="never")  # pragma: no cover

        async def __aexit__(
            self,
            exc_type: type[BaseException] | None,
            exc_val: BaseException | None,
            exc_tb: TracebackType | None,
        ) -> None:
            pass  # pragma: no cover

    disposable = NeverPreparedDisposable()

    async def entering() -> None:
        ctx.cancel()  # request cancellation before preparing
        async with ctx.scope("test", disposables=(disposable,)):
            pass  # pragma: no cover

    with raises(CancelledError):
        await ensure_future(entering())

    # preparation is not started when cancellation is already pending
    assert disposable.enter_called is False


@mark.asyncio
async def test_self_cancelled_preparation_disposes_prepared() -> None:
    class CancellingDisposable:
        async def __aenter__(self) -> Never:
            raise CancelledError

        async def __aexit__(
            self,
            exc_type: type[BaseException] | None,
            exc_val: BaseException | None,
            exc_tb: TracebackType | None,
        ) -> None:
            pass  # pragma: no cover

    prepared = MockDisposable(enter_return=ExampleState(value="prepared"))

    with raises(CancelledError):
        async with ctx.disposables(prepared, CancellingDisposable()):
            pass  # pragma: no cover

    # cancellation of a single preparation cancels the whole preparation
    assert prepared.exit_called is True


@mark.asyncio
async def test_spawned_tasks_are_joined_before_disposables_are_released() -> None:
    task_completed: bool = False
    completed_before_release: bool | None = None

    class TrackedDisposable:
        async def __aenter__(self) -> ExampleState:
            return ExampleState(value="tracked")

        async def __aexit__(
            self,
            exc_type: type[BaseException] | None,
            exc_val: BaseException | None,
            exc_tb: TracebackType | None,
        ) -> None:
            nonlocal completed_before_release
            completed_before_release = task_completed

    async def work() -> None:
        nonlocal task_completed
        for _ in range(4):  # outlive the scope body and any single teardown step
            await sleep(0)

        # the state provided by the disposable is still available to the task
        assert ctx.state(ExampleState).value == "tracked"
        task_completed = True

    async with ctx.scope("ordering", disposables=(TrackedDisposable(),)):
        ctx.spawn(work)

    assert task_completed is True
    assert completed_before_release is True


@mark.asyncio
async def test_cancelled_again_during_cleanup_waits_for_disposal() -> None:
    entered: Event = Event()
    disposing: Event = Event()
    released: Event = Event()
    disposed: Event = Event()

    class FastDisposable:
        async def __aenter__(self) -> ExampleState:
            entered.set()
            return ExampleState(value="prepared")

        async def __aexit__(
            self,
            exc_type: type[BaseException] | None,
            exc_val: BaseException | None,
            exc_tb: TracebackType | None,
        ) -> None:
            disposing.set()
            await released.wait()  # cleanup still running when cancelled again
            disposed.set()

    class SlowDisposable:
        async def __aenter__(self) -> ExampleState:
            await sleep(0.01)
            return ExampleState(value="slow")

        async def __aexit__(
            self,
            exc_type: type[BaseException] | None,
            exc_val: BaseException | None,
            exc_tb: TracebackType | None,
        ) -> None:
            pass

    async def entering() -> None:
        async with ctx.scope("test", disposables=(FastDisposable(), SlowDisposable())):
            pass  # pragma: no cover

    task = ensure_future(entering())
    await entered.wait()
    task.cancel()
    await disposing.wait()
    task.cancel()  # delivered again while the abandoned preparation is disposed
    await sleep(0)
    await sleep(0)
    # the scope is left only once its disposal completed
    assert not task.done()
    released.set()
    with raises(CancelledError):
        await task

    assert disposed.is_set()


@mark.asyncio
async def test_cancelled_again_during_failed_preparation_cleanup_waits() -> None:
    disposing: Event = Event()
    released: Event = Event()
    disposed: Event = Event()

    class PreparedDisposable:
        async def __aenter__(self) -> ExampleState:
            return ExampleState(value="prepared")

        async def __aexit__(
            self,
            exc_type: type[BaseException] | None,
            exc_val: BaseException | None,
            exc_tb: TracebackType | None,
        ) -> None:
            disposing.set()
            await released.wait()
            disposed.set()

    class FailingDisposable:
        async def __aenter__(self) -> Never:
            raise RuntimeError("preparation failed")

        async def __aexit__(
            self,
            exc_type: type[BaseException] | None,
            exc_val: BaseException | None,
            exc_tb: TracebackType | None,
        ) -> None:
            pass  # pragma: no cover

    async def entering() -> None:
        async with ctx.scope("test", disposables=(PreparedDisposable(), FailingDisposable())):
            pass  # pragma: no cover

    task = ensure_future(entering())
    await disposing.wait()
    task.cancel()  # delivered while the prepared part is disposed
    await sleep(0)
    await sleep(0)
    assert not task.done()  # still waiting for the disposal
    released.set()
    with raises(CancelledError):
        await task

    assert disposed.is_set()


@mark.asyncio
async def test_cleanup_cancelled_itself_ends_failed_preparation_as_cancelled() -> None:
    cleanups: list[Task[Any]] = []
    known: set[Task[Any]] = all_tasks()

    class PreparedDisposable:
        async def __aenter__(self) -> ExampleState:
            return ExampleState(value="prepared")

        async def __aexit__(
            self,
            exc_type: type[BaseException] | None,
            exc_val: BaseException | None,
            exc_tb: TracebackType | None,
        ) -> None:
            current = current_task()
            assert current is not None
            # the cleanup running this disposal, as a loop shutting down cancels it
            cleanups.extend(all_tasks() - known - {current})
            await Event().wait()

    failure = RuntimeError("preparation failed")
    disposables = Disposables(
        (
            PreparedDisposable(),
            MockDisposable(enter_exception=failure),
        )
    )
    entering = ensure_future(disposables.__aenter__())
    known.add(entering)
    while not cleanups:
        await sleep(0)

    (cleanup,) = cleanups
    cleanup.cancel()
    with raises(CancelledError) as cancelled:
        await entering

    # the entry itself was never cancelled - the cancellation of its cleanup goes on
    assert cancelled.value.__cause__ is failure


@mark.asyncio
async def test_cleanup_failing_while_cancelled_ends_failed_preparation_as_cancelled(
    caplog: LogCaptureFixture,
) -> None:
    entering: Task[Any]
    cleanup_failure = RuntimeError("cleanup failed")

    class PreparedDisposable:
        async def __aenter__(self) -> ExampleState:
            return ExampleState(value="prepared")

        def __aexit__(
            self,
            exc_type: type[BaseException] | None,
            exc_val: BaseException | None,
            exc_tb: TracebackType | None,
        ) -> Coroutine[Any, Any, None]:
            # the cleanup fails while the entry waiting for it is cancelled
            entering.cancel()
            raise cleanup_failure

    failure = RuntimeError("preparation failed")
    disposables = Disposables(
        (  # ty: ignore[invalid-argument-type]
            PreparedDisposable(),
            MockDisposable(enter_exception=failure),
        )
    )
    entering = ensure_future(disposables.__aenter__())
    with caplog.at_level(logging.ERROR), raises(CancelledError) as cancelled:
        await entering

    assert cancelled.value.__cause__ is failure
    (record,) = caplog.records
    assert record.getMessage() == "Disposables cleanup failed during cancellation"
    assert record.exc_info is not None
    assert record.exc_info[1] is cleanup_failure  # ty: ignore[not-subscriptable]
