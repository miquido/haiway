import asyncio
import gc
import threading
from collections.abc import Callable
from typing import Any

import pytest

from haiway.utils.completion import completed


async def cancelled_repeatedly(
    waiter: asyncio.Task[asyncio.CancelledError | None],
    /,
    *messages: str,
) -> None:
    for message in messages:
        waiter.cancel(message)
        # each delivered on its own, a later request would replace the message of a pending one
        await asyncio.sleep(0)


@pytest.mark.asyncio
async def test_repeated_cancellations_return_the_first_once_the_work_is_done() -> None:
    release = asyncio.Event()

    async def work() -> str:
        await release.wait()
        return "done"

    running = asyncio.create_task(work())
    waiter = asyncio.create_task(completed(running))
    await asyncio.sleep(0)
    await cancelled_repeatedly(waiter, "first", "second", "third")
    assert not waiter.done()
    assert not running.done()

    release.set()
    cancellation = await waiter
    assert isinstance(cancellation, asyncio.CancelledError)
    assert cancellation.args == ("first",)
    assert cancellation.__traceback__ is None  # its frames would hold it and the work
    assert running.result() == "done"


@pytest.mark.asyncio
async def test_cancellation_is_never_uncancelled_so_a_timeout_converts_it() -> None:
    release = asyncio.Event()
    running = asyncio.create_task(release.wait())
    asyncio.get_running_loop().call_later(0.05, release.set)

    async def waiting() -> None:
        async with asyncio.timeout(0.01):
            cancellation = await completed(running)
            assert cancellation is not None
            assert running.done()  # the timeout fired before the work was done
            raise cancellation

    with pytest.raises(TimeoutError):
        await waiting()

    assert running.result() is True


@pytest.mark.asyncio
async def test_cancellation_of_the_work_itself_is_not_the_waiters() -> None:
    work: asyncio.Future[None] = asyncio.get_running_loop().create_future()  # ty: ignore[unsound-assignment]
    waiter = asyncio.create_task(completed(work))
    await asyncio.sleep(0)
    work.cancel()
    assert await waiter is None
    assert work.cancelled()


@pytest.mark.asyncio
async def test_waiter_cancelled_with_the_work_keeps_its_cancellation() -> None:
    work: asyncio.Future[None] = asyncio.get_running_loop().create_future()  # ty: ignore[unsound-assignment]
    waiter = asyncio.create_task(completed(work))
    await asyncio.sleep(0)
    work.cancel()
    waiter.cancel("waiter")
    cancellation = await waiter
    assert cancellation is not None
    assert cancellation.args == ("waiter",)
    assert work.cancelled()


@pytest.mark.asyncio
async def test_waiter_cancelled_as_the_work_finishes_keeps_its_cancellation() -> None:
    work: asyncio.Future[str] = asyncio.get_running_loop().create_future()  # ty: ignore[unsound-assignment]
    waiter = asyncio.create_task(completed(work))
    await asyncio.sleep(0)
    work.set_result("done")
    waiter.cancel("waiter")
    cancellation = await waiter
    assert cancellation is not None
    assert cancellation.args == ("waiter",)
    assert work.result() == "done"


@pytest.mark.asyncio
async def test_failure_of_the_work_is_left_to_the_caller() -> None:
    loop = asyncio.get_running_loop()
    reported: list[dict[str, Any]] = []
    loop.set_exception_handler(lambda _, context: reported.append(context))
    try:
        release = asyncio.Event()

        async def work() -> None:
            await release.wait()
            raise ValueError("work failed")

        running = asyncio.create_task(work())
        waiter = asyncio.create_task(completed(running))
        await asyncio.sleep(0)
        await cancelled_repeatedly(waiter, "first")
        release.set()
        cancellation = await waiter
        assert cancellation is not None
        assert cancellation.args == ("first",)
        failure = running.exception()
        assert isinstance(failure, ValueError)
        assert str(failure) == "work failed"

        del running, failure
        gc.collect()
        assert reported == []

    finally:
        loop.set_exception_handler(None)


@pytest.mark.asyncio
async def test_failure_of_the_work_is_never_retrieved_by_the_helper() -> None:
    loop = asyncio.get_running_loop()
    reported: list[dict[str, Any]] = []
    loop.set_exception_handler(lambda _, context: reported.append(context))
    try:
        work: asyncio.Future[None] = loop.create_future()  # ty: ignore[unsound-assignment]
        waiter = asyncio.create_task(completed(work))
        await asyncio.sleep(0)
        work.set_exception(ValueError("work failed"))
        assert await waiter is None

        del work, waiter  # dropped unread
        gc.collect()
        assert [context["message"] for context in reported] == [
            "Future exception was never retrieved"
        ]
        assert isinstance(reported[0]["exception"], ValueError)

    finally:
        loop.set_exception_handler(None)


@pytest.mark.asyncio
async def test_executor_work_is_waited_for_until_its_thread_finished() -> None:
    started = threading.Event()
    release = threading.Event()
    steps: list[str] = []

    def work() -> str:
        started.set()
        release.wait(5)
        steps.append("finished")
        return "done"

    submitted = asyncio.get_running_loop().run_in_executor(None, work)
    waiter = asyncio.create_task(completed(submitted))
    await asyncio.sleep(0)
    await cancelled_repeatedly(waiter, "first", "second", "third")
    assert await asyncio.to_thread(started.wait, 5)
    assert not waiter.done()
    assert steps == []

    release.set()
    cancellation = await waiter
    assert steps == ["finished"]
    assert cancellation is not None
    assert cancellation.args == ("first",)
    assert submitted.result() == "done"


def succeeded(future: asyncio.Future[str], /) -> None:
    future.set_result("done")


def failed(future: asyncio.Future[str], /) -> None:
    future.set_exception(ValueError("work failed"))


def cancelled(future: asyncio.Future[str], /) -> None:
    future.cancel()


@pytest.mark.parametrize("finish", [succeeded, failed, cancelled])
@pytest.mark.asyncio
async def test_work_done_already_returns_at_once(
    finish: Callable[[asyncio.Future[str]], None],
) -> None:
    work: asyncio.Future[str] = asyncio.get_running_loop().create_future()  # ty: ignore[unsound-assignment]
    finish(work)
    assert await completed(work) is None
    if not work.cancelled():
        work.exception()  # retrieved, as the caller has to
