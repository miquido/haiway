import asyncio
import inspect
import sys
import threading
from asyncio import create_task, gather, get_running_loop, sleep
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
from contextvars import ContextVar
from functools import partial
from time import monotonic
from time import sleep as blocking_sleep

import pytest

from haiway import asynchronous

variable: ContextVar[str] = ContextVar("variable", default="default")


@pytest.mark.asyncio
async def test_runs_sync_function_off_the_event_loop_thread() -> None:
    @asynchronous
    def thread_id() -> int:
        return threading.get_ident()

    assert await thread_id() != threading.get_ident()


@pytest.mark.asyncio
async def test_forwards_arguments_and_returns_result() -> None:
    @asynchronous
    def add(a: int, *, b: int = 0) -> int:
        return a + b

    assert await add(1, b=2) == 3
    assert await add(5) == 5


@pytest.mark.asyncio
async def test_propagates_exceptions() -> None:
    @asynchronous
    def failing() -> None:
        raise ValueError("boom")

    with pytest.raises(ValueError, match="boom"):
        await failing()


@pytest.mark.asyncio
async def test_does_not_block_event_loop() -> None:
    @asynchronous
    def slow() -> str:
        blocking_sleep(0.3)
        return "done"

    ticks = 0

    async def ticker() -> None:
        nonlocal ticks
        while True:
            await sleep(0.01)
            ticks += 1

    task = create_task(ticker())
    started = monotonic()
    result = await slow()
    task.cancel()

    assert result == "done"
    assert monotonic() - started >= 0.25
    assert ticks >= 2


@pytest.mark.asyncio
async def test_runs_calls_concurrently() -> None:
    @asynchronous
    def slow() -> None:
        blocking_sleep(0.3)

    started = monotonic()
    await gather(slow(), slow(), slow())

    assert monotonic() - started < 0.8


@pytest.mark.asyncio
async def test_does_not_propagate_context_variables_to_executor() -> None:
    @asynchronous
    def read() -> str:
        return variable.get()

    token = variable.set("from-caller")
    try:
        assert await read() == "default"  # the caller's context is not visible there

    finally:
        variable.reset(token)


@pytest.mark.asyncio
@pytest.mark.parametrize("warm_pool", [False, True])
async def test_executor_threads_do_not_inherit_the_submission_context(warm_pool: bool) -> None:
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-X",
        "thread_inherit_context=1",
        "-c",
        f"""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextvars import ContextVar
from haiway import asynchronous

variable = ContextVar('variable', default='default')

async def main():
    with ThreadPoolExecutor(max_workers=1) as executor:
        read = asynchronous(executor=executor)(variable.get)
        token = variable.set('from-caller')
        try:
            if {warm_pool!r}:
                await asyncio.get_running_loop().run_in_executor(executor, variable.get)
            assert await read() == 'default'
            retained = await asyncio.get_running_loop().run_in_executor(executor, variable.get)
            assert retained == ('from-caller' if {warm_pool!r} else 'default')
        finally:
            variable.reset(token)

asyncio.run(main())
""",
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    async with asyncio.timeout(10):
        _, error = await process.communicate()

    assert process.returncode == 0, error.decode()


@pytest.mark.asyncio
async def test_context_changes_do_not_leak_between_calls_in_the_same_worker() -> None:
    with ThreadPoolExecutor(max_workers=1) as executor:

        @asynchronous(executor=executor)
        def write() -> None:
            variable.set("from-previous-call")

        @asynchronous(executor=executor)
        def read() -> str:
            return variable.get()

        await write()
        assert await read() == "default"


@pytest.mark.asyncio
async def test_context_changes_in_executor_do_not_leak_back() -> None:
    @asynchronous
    def write() -> None:
        variable.set("from-executor")

    await write()

    assert variable.get() == "default"


@pytest.mark.asyncio
async def test_custom_executor_is_used() -> None:
    with ThreadPoolExecutor(max_workers=1, thread_name_prefix="custom-pool") as executor:

        @asynchronous(executor=executor)
        def thread_name() -> str:
            return threading.current_thread().name

        assert (await thread_name()).startswith("custom-pool")


@pytest.mark.asyncio
async def test_context_isolation_preserves_process_pool_serialization() -> None:
    with ProcessPoolExecutor(max_workers=1) as executor:
        absolute = asynchronous(executor=executor)(abs)
        assert await absolute(-7) == 7


@pytest.mark.asyncio
async def test_explicit_loop_is_used() -> None:
    loop = get_running_loop()

    @asynchronous(loop=loop)
    def value() -> int:
        return 1

    assert await value() == 1


@pytest.mark.asyncio
async def test_preserves_function_metadata() -> None:
    @asynchronous
    def documented(a: int, b: str = "x") -> str:
        """Docstring."""
        return b * a

    assert documented.__name__ == "documented"
    assert documented.__doc__ == "Docstring."
    assert documented.__module__ == __name__
    assert documented.__wrapped__ is not None  # ty: ignore[missing-attribute]
    assert documented.__annotations__["a"] is int


def test_rejects_coroutine_functions() -> None:
    async def coroutine() -> None:
        return None

    with pytest.raises(AssertionError):
        asynchronous(coroutine)


def test_rejects_objects_with_asynchronous_call() -> None:
    class Awaited:
        async def __call__(self) -> None:
            return None

    with pytest.raises(AssertionError):
        asynchronous(Awaited())

    with pytest.raises(AssertionError):
        asynchronous(partial(Awaited()))


@asynchronous
def _declared_before(value: "_DeclaredLater") -> "_DeclaredLater":  # noqa: UP037
    return value


@asynchronous
def _annotated_before(value: _AnnotatedLater) -> _AnnotatedLater:
    return value


class _DeclaredLater: ...


class _AnnotatedLater: ...


@pytest.mark.asyncio
async def test_wraps_function_annotated_with_names_declared_later() -> None:
    later: _AnnotatedLater = _AnnotatedLater()
    assert await _annotated_before(later) is later
    # the annotations of the wrapped function, as `functools.wraps` gives them
    assert _annotated_before.__annotations__ == {
        "value": _AnnotatedLater,
        "return": _AnnotatedLater,
    }
    assert inspect.signature(_annotated_before).parameters["value"].annotation is _AnnotatedLater
    assert _declared_before.__name__ == "_declared_before"


def test_wraps_callable_without_function_attributes() -> None:
    def add(first: int, second: int) -> int:
        return first + second

    wrapped = asynchronous(partial(add, 1))
    assert inspect.iscoroutinefunction(wrapped)
    assert wrapped.__wrapped__.func is add  # ty: ignore[missing-attribute]
