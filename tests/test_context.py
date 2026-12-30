import asyncio
import gc
import logging
import warnings
from collections.abc import AsyncGenerator, Callable, Mapping, Sequence
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from typing import override
from uuid import UUID, uuid4

from pytest import mark, raises

from haiway import ContextMissing, ObservabilityLink, State, ctx
from haiway.context import (
    ContextIdentifier,
    Observability,
    ObservabilityLevel,
)
from haiway.context.state import ContextState
from haiway.context.tasks import ContextTaskGroup, ScopeTaskGroup


class ExampleState(State):
    state: str = "default"


class StateThatFailsInit(State):
    required_param: str


class FakeException(Exception):
    pass


class DisposableBaseError(BaseException):
    pass


def disposable_that_raises(
    exc_factory: Callable[[], BaseException],
) -> AbstractAsyncContextManager[ExampleState]:
    @asynccontextmanager
    async def managed() -> AsyncGenerator[ExampleState]:
        try:
            yield ExampleState()
        finally:
            raise exc_factory()

    return managed()


@mark.asyncio
async def test_state_is_available_according_to_context() -> None:
    # Outside of context, require explicit default
    assert ctx.state(ExampleState, default=ExampleState()).state == "default"

    async with ctx.scope("default"):
        assert ctx.state(ExampleState).state == "default"

        async with ctx.scope("specified", ExampleState(state="specified")):
            assert ctx.state(ExampleState).state == "specified"

            async with ctx.scope("modified", ExampleState(state="modified")):
                assert ctx.state(ExampleState).state == "modified"

            assert ctx.state(ExampleState).state == "specified"

        assert ctx.state(ExampleState).state == "default"

    # Outside of context again, require explicit default
    assert ctx.state(ExampleState, default=ExampleState()).state == "default"


@mark.asyncio
async def test_state_update_updates_local_context() -> None:
    # Outside of context, require explicit default
    assert ctx.state(ExampleState, default=ExampleState()).state == "default"

    async with ctx.scope("default"):
        assert ctx.state(ExampleState).state == "default"

        with ctx.updating(ExampleState(state="updated")):
            assert ctx.state(ExampleState).state == "updated"

            with ctx.updating(ExampleState(state="modified")):
                assert ctx.state(ExampleState).state == "modified"

            assert ctx.state(ExampleState).state == "updated"

        assert ctx.state(ExampleState).state == "default"

    # Outside of context again, require explicit default
    assert ctx.state(ExampleState, default=ExampleState()).state == "default"


@mark.asyncio
async def test_exceptions_are_propagated() -> None:
    with raises(FakeException):
        async with ctx.scope("outer"):
            async with ctx.scope("inner"):
                raise FakeException()


def test_state_context_outside_scope_with_default_constructor() -> None:
    """Test that ContextState.state() requires explicit default outside of any context."""
    with raises(ContextMissing, match="ContextState requested but not defined"):
        ContextState.state(ExampleState)


def test_state_context_outside_scope_with_default_parameter() -> None:
    """Test that ContextState.state() uses default parameter outside of any context."""
    default_state = ExampleState(state="custom_default")

    # Should use the provided default instead of instantiating
    state = ContextState.state(ExampleState, default=default_state)
    assert state is default_state
    assert state.state == "custom_default"


def test_state_context_outside_scope_fails_without_default() -> None:
    """Test that ContextState.state() raises ContextMissing for non-instantiable states."""
    # StateThatFailsInit requires parameters, so instantiation should fail
    # and ContextMissing should be raised
    with raises(ContextMissing, match="ContextState requested but not defined"):
        ContextState.state(StateThatFailsInit)


def test_ctx_state_outside_scope_fails_without_default() -> None:
    """Test that ctx.state() raises ContextMissing for non-instantiable states."""
    # StateThatFailsInit requires parameters, so instantiation should fail
    # and ContextMissing should be raised
    with raises(ContextMissing, match="ContextState requested but not defined"):
        ctx.state(StateThatFailsInit)


def test_state_context_outside_scope_works_with_explicit_default() -> None:
    """Test that ContextState.state() uses provided default for non-instantiable states."""
    default_state = StateThatFailsInit(required_param="test_value")

    # Should use the provided default instead of trying to instantiate
    state = ContextState.state(StateThatFailsInit, default=default_state)
    assert state is default_state
    assert state.required_param == "test_value"


@mark.asyncio
async def test_state_that_fails_init_works_within_context() -> None:
    """Test that StateThatFailsInit works when provided explicitly in context scope."""
    test_state = StateThatFailsInit(required_param="context_value")

    async with ctx.scope("test", test_state):
        # Should resolve from context
        state = ctx.state(StateThatFailsInit)
        assert state is test_state
        assert state.required_param == "context_value"


def test_check_state_outside_scope() -> None:
    """Test that ContextState.contains() returns False outside of any context."""
    # Outside of any context, should return False
    assert not ContextState.contains(ExampleState)
    assert not ContextState.contains(StateThatFailsInit)


def test_current_state_outside_scope() -> None:
    """Test that ContextState.snapshot() returns empty tuple outside of any context."""
    # Outside of any context, should return empty tuple
    current = ContextState.snapshot()
    assert current == ()
    assert isinstance(current, tuple)


@mark.asyncio
async def test_scope_task_group_waits_for_spawned_tasks() -> None:
    completed = asyncio.Event()

    async def worker() -> None:
        await asyncio.sleep(0)
        completed.set()

    async with ctx.scope("task-group-root"):
        ctx.spawn(worker)

    assert completed.is_set()


@mark.asyncio
async def test_nested_scope_uses_own_task_group() -> None:
    async with ctx.scope("parent"):
        parent_group = ScopeTaskGroup._context.get()  # noqa: SLF001

        async with ctx.scope("child"):
            child_group = ScopeTaskGroup._context.get()  # noqa: SLF001
            assert child_group is not parent_group

        # parent task group context should be restored after nested scope exit
        assert ScopeTaskGroup._context.get() is parent_group  # noqa: SLF001


@mark.asyncio
async def test_nested_scope_awaits_own_spawned_tasks() -> None:
    completion = asyncio.Event()

    async def worker() -> None:
        await asyncio.sleep(0.01)
        completion.set()

    async with ctx.scope("parent"):
        async with ctx.scope("child"):
            ctx.spawn(worker)

        # the nested scope owns the task, so it is joined when that scope exits
        assert completion.is_set()


@mark.asyncio
async def test_isolated_scope_uses_separate_task_group() -> None:
    async with ctx.scope("parent"):
        parent_group = ScopeTaskGroup._context.get()  # noqa: SLF001
        completion = asyncio.Event()

        async def worker() -> None:
            await asyncio.sleep(0)
            completion.set()

        async with ctx.scope("child", isolated=True):
            isolated_group = ScopeTaskGroup._context.get()  # noqa: SLF001
            assert isolated_group is not parent_group
            ctx.spawn(worker)

        assert completion.is_set()
        # Parent task group context should be restored after isolated scope exit
        assert ScopeTaskGroup._context.get() is parent_group  # noqa: SLF001


@mark.asyncio
async def test_scope_task_group_cancels_subtasks_on_parent_failure() -> None:
    started = 0
    started_event = asyncio.Event()
    lock = asyncio.Lock()
    cancellations: set[str] = set()
    blocker = asyncio.Event()

    async def worker(name: str) -> None:
        nonlocal started
        async with lock:
            started += 1
            if started == 2:
                started_event.set()

        try:
            await blocker.wait()
        except asyncio.CancelledError:
            cancellations.add(name)
            raise

    with raises(FakeException):
        async with ctx.scope("cancel-subtasks"):
            ctx.spawn(worker, "alpha")
            ctx.spawn(worker, "beta")
            await started_event.wait()
            raise FakeException()

    assert cancellations == {"alpha", "beta"}


@mark.asyncio
async def test_scope_task_group_exit_propagates_spawned_task_error() -> None:
    async def worker() -> None:
        await asyncio.sleep(0)
        raise FakeException()

    # a single failed task raises its error on its own instead of the group wrapper
    with raises(FakeException):
        async with ctx.scope("task-group-error"):
            ctx.spawn(worker)


@mark.asyncio
async def test_scope_task_group_exit_groups_multiple_spawned_task_errors() -> None:
    async def worker(tag: str) -> None:
        await asyncio.sleep(0)
        raise FakeException(tag)

    # multiple failed tasks raise all of their errors within a single group
    with raises(ExceptionGroup) as failure:
        async with ctx.scope("task-group-errors"):
            ctx.spawn(worker, "first")
            ctx.spawn(worker, "second")

    assert "Context task group failed" in str(failure.value)
    assert sorted(str(error) for error in failure.value.exceptions) == ["first", "second"]


@mark.asyncio
async def test_scope_task_group_exit_preserves_spawned_task_error_chain() -> None:
    async def worker() -> None:
        await asyncio.sleep(0)
        raise FakeException("failure") from ValueError("cause")

    with raises(FakeException) as failure:
        async with ctx.scope("task-group-error-chain"):
            ctx.spawn(worker)
            # the body is not cancelled by the failure of the task - the error is
            # raised once the body is done
            await asyncio.sleep(0.05)

    assert isinstance(failure.value.__cause__, ValueError)
    assert failure.value.__suppress_context__


@mark.asyncio
async def test_scope_task_group_exit_chains_spawned_task_errors_to_body_error() -> None:
    async def worker() -> None:
        raise ValueError("task failure")

    # the error propagating through the body takes precedence, with the errors of the
    # tasks failing alongside it chained as its cause instead of being lost
    with raises(FakeException, match="body failure") as failure:
        async with ctx.scope("task-group-body-error"):
            ctx.spawn(worker)
            await asyncio.sleep(0)
            raise FakeException("body failure")

    assert isinstance(failure.value.__cause__, ValueError)


@mark.asyncio
async def test_context_task_group_runs_tasks_spawned_during_exit() -> None:
    finished: list[str] = []
    body_ended = asyncio.Event()

    async def late() -> None:
        await asyncio.sleep(0)
        finished.append("late")

    async with ContextTaskGroup() as group:

        async def spawning() -> None:
            await body_ended.wait()  # resumed while the group waits for its tasks
            group.run(late)

        group.run(spawning)
        body_ended.set()

    assert finished == ["late"]


@mark.asyncio
async def test_scope_task_group_exit_propagates_cancelled_error() -> None:
    cancellation = asyncio.Event()
    started = asyncio.Event()

    async def worker() -> None:
        started.set()
        try:
            await asyncio.sleep(10)
        except asyncio.CancelledError:
            cancellation.set()
            raise

    async def run_scope() -> None:
        async with ctx.scope("cancel-during-exit"):
            ctx.spawn(worker)
            await asyncio.sleep(10)

    task = asyncio.create_task(run_scope())
    await started.wait()
    task.cancel()

    with raises(asyncio.CancelledError):
        await task


@mark.asyncio
async def test_spawned_task_error_is_recorded_on_task() -> None:
    async def failing_task() -> None:
        await asyncio.sleep(0)
        raise FakeException()

    task: asyncio.Task[None] | None = None
    with raises(FakeException):
        async with ctx.scope("subtask-error"):
            task = ctx.spawn(failing_task)
            # Yield control so the task can run and fail inside the scope
            await asyncio.sleep(0)

    assert task is not None
    assert task.done()
    assert not task.cancelled()
    exception = task.exception()
    assert isinstance(exception, FakeException)


@mark.asyncio
async def test_scope_disposables_error_is_propagated() -> None:
    with raises(RuntimeError, match="dispose failed"):
        async with ctx.scope(
            "disposable-error",
            disposables=(disposable_that_raises(lambda: RuntimeError("dispose failed")),),
        ):
            pass


@mark.asyncio
async def test_scope_disposables_base_exception_group_contains_all_errors() -> None:
    with raises(BaseExceptionGroup) as excinfo:
        async with ctx.scope(
            "disposable-errors",
            disposables=(
                disposable_that_raises(lambda: DisposableBaseError("base failure")),
                disposable_that_raises(lambda: RuntimeError("runtime failure")),
            ),
        ):
            pass

    errors = excinfo.value.exceptions
    assert any(isinstance(err, DisposableBaseError) for err in errors)
    assert any(isinstance(err, RuntimeError) for err in errors)


@mark.asyncio
async def test_spawned_task_error_propagates_out_of_scope() -> None:
    async def failing() -> None:
        raise ValueError("spawned failure")

    async def scope_with_failing_task() -> None:
        async with ctx.scope("test"):
            ctx.spawn(failing)
            # still running when the spawned task fails, so the task group
            # cancels this body - that cancellation must not replace the error
            await asyncio.sleep(0.05)

    with raises(ValueError, match="spawned failure"):
        await scope_with_failing_task()


@mark.asyncio
async def test_spawned_task_error_is_visible_to_enclosing_task_group() -> None:
    async def failing() -> None:
        raise ValueError("spawned failure")

    async def scope_with_failing_task() -> None:
        async with ctx.scope("test"):
            ctx.spawn(failing)
            await asyncio.sleep(0.05)

    # an enclosing task group has to observe the failure instead of
    # treating the inner task as merely cancelled
    with raises(BaseExceptionGroup):
        async with asyncio.TaskGroup() as group:
            group.create_task(scope_with_failing_task())


@mark.asyncio
async def test_record_outside_of_scope_is_silent() -> None:
    records: list[logging.LogRecord] = []

    class CapturingHandler(logging.Handler):
        @override
        def emit(self, record: logging.LogRecord) -> None:
            records.append(record)

    handler = CapturingHandler()
    root = logging.getLogger()
    root.addHandler(handler)
    try:
        # recording out of context has no backend to record within,
        # it has to degrade silently like logging does instead of reporting a failure
        ctx.record_info(event="event_out_of_context")
        ctx.record_info(metric="metric_out_of_context", value=1, kind="counter")
        ctx.record_info(attributes={"attribute": "out_of_context"})

    finally:
        root.removeHandler(handler)

    assert [record for record in records if record.levelno >= logging.ERROR] == []


@mark.asyncio
async def test_observability_lookup_failures_are_reported() -> None:
    failures: list[str] = []

    def log_recording(
        scope: ContextIdentifier,
        /,
        level: ObservabilityLevel,
        message: str,
        *args: object,
        exception: BaseException | None,
    ) -> None:
        if level >= ObservabilityLevel.ERROR:
            failures.append(message)

    def failing(*args: object, **kwargs: object) -> None:
        # LookupError covers KeyError/IndexError, which a backend may raise on
        # its own - it must not be mistaken for a missing observability context
        raise KeyError("backend lookup failure")

    def trace_identifying(
        scope: ContextIdentifier,
        /,
    ) -> UUID:
        return uuid4()

    observability = Observability(
        trace_identifying=trace_identifying,
        log_recording=log_recording,
        metric_recording=failing,
        event_recording=failing,
        attributes_recording=failing,
        scope_entering=lambda scope, /, *, links: "trace",
        scope_exiting=lambda scope, /, *, exception: None,
    )

    async with ctx.scope("test", observability=observability):
        ctx.record_info(event="event")
        ctx.record_info(metric="metric", value=1, kind="counter")
        ctx.record_info(attributes={"attribute": "value"})

    assert failures == [
        "Failed to record event: event",
        "Failed to record metric: metric",
        "Failed to record attributes",
    ]


def test_trace_context_out_of_context_is_empty() -> None:
    # like recording, encoding a trace position out of context has no backend to
    # ask - it degrades silently instead of failing the request being propagated
    assert ctx.trace_context() == {}


@mark.asyncio
async def test_trace_context_encoding_failure_is_reported() -> None:
    failures: list[str] = []

    def log_recording(
        scope: ContextIdentifier,
        /,
        level: ObservabilityLevel,
        message: str,
        *args: object,
        exception: BaseException | None,
    ) -> None:
        if level >= ObservabilityLevel.ERROR:
            failures.append(message)

    def failing(scope: ContextIdentifier, /) -> Mapping[str, str]:
        raise KeyError("backend lookup failure")

    def trace_identifying(
        scope: ContextIdentifier,
        /,
    ) -> UUID:
        return uuid4()

    observability = Observability(
        trace_identifying=trace_identifying,
        log_recording=log_recording,
        metric_recording=lambda scope, /, level, **kwargs: None,
        event_recording=lambda scope, /, level, **kwargs: None,
        attributes_recording=lambda scope, /, level, attributes: None,
        scope_entering=lambda scope, /, *, links: "trace",
        scope_exiting=lambda scope, /, *, exception: None,
        trace_context_encoding=failing,
    )

    async with ctx.scope("test", observability=observability):
        # propagation is best effort - a failing encoder is reported instead of
        # taking down the request which asked for it
        assert ctx.trace_context() == {}

    assert failures == ["Failed to encode trace context"]


@mark.asyncio
async def test_scope_within_generator_exit_from_a_different_context_fails() -> None:
    unwound: bool = False

    async def source() -> AsyncGenerator[int]:
        nonlocal unwound
        try:
            async with ctx.scope("generator"):
                for element in range(100):
                    yield element

        finally:
            unwound = True

    async with ctx.scope("test"):
        generator = source()
        assert await anext(generator) == 0

        async def close() -> None:
            await generator.aclose()

        # a plain task, exactly like the finalizer of the event loop uses for an
        # abandoned generator - a task of the enclosing scope would be joined by the
        # task group of the scope within the generator, which the frame leaked here
        closing = asyncio.get_running_loop().create_task(close())

        # the scope within the generator frame was entered within the context which
        # iterated it, so releasing it from another one cannot restore what it set
        # there - which is an error rather than something to be quietly tolerated.
        # every element of that scope fails the same way, so all of them are
        # delivered instead of all but the last being lost to the context chain
        with raises(ExceptionGroup) as failure:
            await closing

        assert [type(error) for error in failure.value.exceptions] == [ValueError] * 5
        assert all(
            "was created in a different Context" in str(error) for error in failure.value.exceptions
        )

    # the frame is unwound either way, only its scope could not be released
    assert unwound


@mark.asyncio
async def test_propagating_exception_is_not_reported_as_scope_exit_failure() -> None:
    records: list[logging.LogRecord] = []

    class CapturingHandler(logging.Handler):
        @override
        def emit(self, record: logging.LogRecord) -> None:
            records.append(record)

    handler = CapturingHandler()
    root = logging.getLogger()
    root.addHandler(handler)
    try:
        # the task group of a scope reraises the error propagating through its body,
        # which must not be mistaken for the exit of that scope failing - the error
        # is already reported where it was raised
        with raises(FakeException, match="body failure"):
            async with ctx.scope("outer"):
                async with ctx.scope("inner"):
                    raise FakeException("body failure")

    finally:
        root.removeHandler(handler)

    assert [record.getMessage() for record in records if "exit failed" in record.getMessage()] == []


@mark.asyncio
async def test_failing_scope_exit_is_reported() -> None:
    records: list[logging.LogRecord] = []

    class CapturingHandler(logging.Handler):
        @override
        def emit(self, record: logging.LogRecord) -> None:
            records.append(record)

    handler = CapturingHandler()
    root = logging.getLogger()
    root.addHandler(handler)
    try:
        # an element raising an error of its own is an actual exit failure and
        # stays reported - it is not the error which was propagating
        with raises(RuntimeError, match="dispose failed"):
            async with ctx.scope(
                "exit-failure",
                disposables=(disposable_that_raises(lambda: RuntimeError("dispose failed")),),
            ):
                pass

    finally:
        root.removeHandler(handler)

    assert [record.levelno for record in records if "exit failed" in record.getMessage()] == [
        logging.ERROR
    ]


@mark.asyncio
async def test_observability_scope_exits_when_released_from_a_different_context() -> None:
    exited: list[ContextIdentifier] = []
    entered: list[ContextIdentifier] = []

    def trace_identifying(scope: ContextIdentifier, /) -> UUID:
        return uuid4()

    def scope_entering(scope: ContextIdentifier, /, *, links: Sequence[ObservabilityLink]) -> str:
        entered.append(scope)
        return "trace"

    def scope_exiting(scope: ContextIdentifier, /, *, exception: BaseException | None) -> None:
        exited.append(scope)

    observability = Observability(
        trace_identifying=trace_identifying,
        log_recording=lambda scope, /, level, message, *, exception: None,  # ty: ignore[invalid-argument-type]
        metric_recording=lambda scope, /, level, **kwargs: None,
        event_recording=lambda scope, /, level, **kwargs: None,
        attributes_recording=lambda scope, /, level, attributes: None,
        scope_entering=scope_entering,
        scope_exiting=scope_exiting,
    )

    async def source() -> AsyncGenerator[int]:
        async with ctx.scope("generator", observability=observability):
            for element in range(100):
                yield element

    async with ctx.scope("test"):
        generator = source()
        assert await anext(generator) == 0
        closing = asyncio.get_running_loop().create_task(generator.aclose())
        with raises(ExceptionGroup):
            await closing

    # releasing the context variable failed, the backend still has to learn the scope ended
    assert exited == entered
    assert len(exited) == 1


@mark.asyncio
async def test_spawn_outside_of_scope_raises_context_missing_and_closes_coroutine() -> None:
    ran: list[str] = []

    async def worker() -> None:
        ran.append("ran")

    coroutine = worker()

    with warnings.catch_warnings():
        warnings.simplefilter("error")
        with raises(ContextMissing):
            ctx.spawn(coroutine)

        assert coroutine.cr_frame is None  # closed, never started
        del coroutine
        gc.collect()

    assert ran == []


@mark.asyncio
async def test_spawn_function_outside_of_scope_raises_context_missing() -> None:
    called: list[str] = []

    async def worker() -> None:
        called.append("ran")

    with raises(ContextMissing):
        ctx.spawn(worker)

    assert called == []


@mark.asyncio
@mark.parametrize("exited", [False, True])
async def test_context_task_group_run_outside_of_task_group_closes_coroutine(
    exited: bool,
) -> None:
    async def worker() -> None:
        pass

    group = ContextTaskGroup()
    if exited:
        async with group:
            pass

    coroutine = worker()

    with warnings.catch_warnings():
        warnings.simplefilter("error")
        with raises(ContextMissing):
            group.run(coroutine)

        assert coroutine.cr_frame is None  # closed, never started
        del coroutine
        gc.collect()
