from asyncio import CancelledError, Task, create_task, gather, sleep, to_thread

import pytest
from pytest import mark, raises

from haiway import AsyncStream, ctx


class FakeException(Exception):
    pass


@pytest.mark.asyncio
async def test_fails_when_stream_fails() -> None:
    stream: AsyncStream[int] = AsyncStream()
    Task(stream.send(0))
    elements: int = 0
    with raises(FakeException):
        async for _ in stream:
            elements += 1
            stream.finish(exception=FakeException())

    assert elements == 1


@pytest.mark.asyncio
async def test_cancels_when_iteration_cancels() -> None:
    stream: AsyncStream[int] = AsyncStream()
    elements: int = 0
    with raises(CancelledError):
        ctx.cancel()
        async for _ in stream:
            elements += 1

    assert elements == 0


@pytest.mark.asyncio
async def test_ends_when_stream_ends() -> None:
    stream: AsyncStream[int] = AsyncStream()
    stream.finish()
    elements: int = 0
    async for _ in stream:
        elements += 1

    assert elements == 0


@pytest.mark.asyncio
async def test_finishes_without_buffer() -> None:
    stream: AsyncStream[int] = AsyncStream()
    Task(stream.send(0))
    Task(stream.send(1))
    Task(stream.send(2))
    Task(stream.send(3))
    stream.finish()
    elements: int = 0

    async for _ in stream:
        elements += 1

    assert elements == 0


@pytest.mark.asyncio
async def test_fails_without_buffer() -> None:
    stream: AsyncStream[int] = AsyncStream()
    Task(stream.send(0))
    Task(stream.send(1))
    Task(stream.send(2))
    Task(stream.send(3))
    stream.finish(exception=FakeException())
    elements: int = 0

    with raises(FakeException):
        async for _ in stream:
            elements += 1

    assert elements == 0


@pytest.mark.asyncio
async def test_delivers_updates_when_sending() -> None:
    stream: AsyncStream[int] = AsyncStream()
    Task(stream.send(0))

    elements: list[int] = []

    async for element in stream:
        elements.append(element)
        if len(elements) < 10:
            Task(stream.send(element + 1))
        else:
            stream.finish()

    assert elements == list(range(0, 10))


@pytest.mark.asyncio
async def test_rejects_when_sending_to_finished() -> None:
    stream: AsyncStream[int] = AsyncStream()
    stream.finish()

    # a rejection ends a producer looping over a source, which a silently
    # discarded element would leave spinning without ever yielding control
    with raises(RuntimeError):
        await stream.send(42)


@pytest.mark.asyncio
async def test_rejects_when_sending_to_failed() -> None:
    stream: AsyncStream[int] = AsyncStream()
    stream.finish(exception=FakeException())

    with raises(RuntimeError):
        await stream.send(42)


@pytest.mark.asyncio
async def test_ignores_when_finishing_when_finished() -> None:
    stream: AsyncStream[int] = AsyncStream()
    stream.finish()
    stream.finish()  # should not raise


@pytest.mark.asyncio
async def test_delivers_all_when_sending_async() -> None:
    stream: AsyncStream[int] = AsyncStream()

    async def sender() -> None:
        await stream.send(0)
        await stream.send(1)
        await stream.send(2)
        stream.finish()

    sending = create_task(sender())
    elements: list[int] = []

    async for element in stream:
        elements.append(element)

    assert elements == [0, 1, 2]
    await sending


@pytest.mark.asyncio
async def test_multiple_producers_deliver_all_once() -> None:
    stream: AsyncStream[int] = AsyncStream()

    async def producer(start: int, count: int) -> None:
        for i in range(count):
            await stream.send(start + i)

    async def orchestrate() -> None:
        # two producers sending disjoint ranges concurrently
        t1 = create_task(producer(0, 50))
        t2 = create_task(producer(1000, 50))
        await t1
        await t2
        stream.finish()

    orchestrating = create_task(orchestrate())

    received: list[int] = []
    async for x in stream:
        received.append(x)

    # Validate counts and no duplicates
    assert len(received) == 100
    assert len(received) == len(set(received))
    assert set(range(0, 50)).issubset({x for x in received if x < 1000})
    assert set(range(1000, 1050)).issubset(set(received))
    await orchestrating


@pytest.mark.asyncio
async def test_producer_race_on_same_ready() -> None:
    stream: AsyncStream[str] = AsyncStream()

    # Start two sends that will race to deliver when consumer is ready
    first = create_task(stream.send("first"))
    second = create_task(stream.send("second"))

    got: list[str] = []

    async def consume_n(n: int) -> None:
        async for item in stream:
            got.append(item)
            if len(got) >= n:
                stream.finish()

    await consume_n(2)

    # Exactly both values delivered once, in some order
    assert sorted(got) == ["first", "second"]
    await gather(first, second)


@pytest.mark.asyncio
async def test_delivers_next_element_when_producer_was_cancelled() -> None:
    stream: AsyncStream[int] = AsyncStream()

    abandoned: Task[None] = create_task(stream.send(0))
    await sleep(0)  # let it park waiting for a consumer
    delivering: Task[None] = create_task(stream.send(1))
    await sleep(0)  # let it park behind the abandoned one

    abandoned.cancel()
    with raises(CancelledError):
        await abandoned

    # the abandoned element is dropped, the next one is still delivered
    assert await anext(stream) == 1
    await delivering


@pytest.mark.asyncio
async def test_finishes_when_producer_was_cancelled() -> None:
    stream: AsyncStream[int] = AsyncStream()

    abandoned: Task[None] = create_task(stream.send(0))
    await sleep(0)  # let it park waiting for a consumer

    abandoned.cancel()
    with raises(CancelledError):
        await abandoned

    stream.finish()  # releasing an abandoned producer must not fail

    with raises(StopAsyncIteration):
        await anext(stream)


@pytest.mark.asyncio
async def test_aclose_ends_the_iteration() -> None:
    stream: AsyncStream[int] = AsyncStream()

    await stream.aclose()

    with raises(StopAsyncIteration):
        await anext(stream)


@pytest.mark.asyncio
async def test_aclose_releases_a_waiting_consumer() -> None:
    stream: AsyncStream[int] = AsyncStream()

    consuming: Task[int] = create_task(anext(stream))
    await sleep(0)  # let it park waiting for an element

    await stream.aclose()

    with raises(StopAsyncIteration):
        await consuming


@pytest.mark.asyncio
async def test_aclose_releases_a_waiting_producer() -> None:
    stream: AsyncStream[int] = AsyncStream()

    delivering: Task[None] = create_task(stream.send(0))
    await sleep(0)  # let it park waiting for a consumer

    await stream.aclose()
    await delivering  # a released producer completes instead of hanging

    with raises(StopAsyncIteration):
        await anext(stream)


@pytest.mark.asyncio
async def test_aclose_is_idempotent() -> None:
    stream: AsyncStream[int] = AsyncStream()

    await stream.aclose()
    await stream.aclose()

    with raises(StopAsyncIteration):
        await anext(stream)


@pytest.mark.asyncio
async def test_athrow_finishes_the_stream() -> None:
    stream: AsyncStream[int] = AsyncStream()

    with raises(FakeException):
        await stream.athrow(FakeException())

    # an exception ends the iteration where it stands, as it would a generator
    with raises(FakeException):
        await anext(stream)


@pytest.mark.asyncio
async def test_athrow_normalizes_a_type_with_a_value_like_a_generator() -> None:
    stream: AsyncStream[int] = AsyncStream()

    # `Generator.throw` instantiates the type with the value unless the value is
    # already an instance of it - `ValueError, TypeError("boom")` is a ValueError
    with raises(ValueError):
        await stream.athrow(ValueError, TypeError("boom"))

    with raises(ValueError):
        await anext(stream)


@pytest.mark.asyncio
async def test_asend_resumes_iteration_and_rejects_values() -> None:
    stream: AsyncStream[int] = AsyncStream()

    delivering: Task[None] = create_task(stream.send(7))
    assert await stream.asend() == 7
    await delivering

    with raises(AssertionError):
        await stream.asend(1)  # ty: ignore[invalid-argument-type]


@pytest.mark.asyncio
async def test_aclosing_ends_the_stream() -> None:
    stream: AsyncStream[int] = AsyncStream()

    async with ctx.closing(stream) as elements:
        delivering: Task[None] = create_task(stream.send(1))
        assert await elements.asend() == 1  # ty: ignore[missing-argument]
        await delivering

    with raises(StopAsyncIteration):
        await anext(stream)


@pytest.mark.asyncio
async def test_finish_from_another_thread_releases_waiting_consumer_and_producer() -> None:
    stream = AsyncStream[int]()
    consumer = create_task(stream.__anext__())
    await sleep(0)

    await to_thread(stream.finish)

    with raises(StopAsyncIteration):
        await consumer

    assert stream.finished


@mark.asyncio
async def test_stream_rejects_second_consumer() -> None:
    stream: AsyncStream[int] = AsyncStream()
    first: Task[int] = create_task(anext(stream))
    await sleep(0)

    with raises(RuntimeError):
        await anext(stream)

    await stream.send(1)
    assert await first == 1


@mark.asyncio
async def test_finished_stream_raises_with_a_stable_traceback() -> None:
    stream: AsyncStream[int] = AsyncStream()
    stream.finish(ValueError("finished"))
    depths: list[int] = []
    for _ in range(3):
        with raises(ValueError) as failure:
            await anext(stream)

        traceback = failure.value.__traceback__
        depth: int = 0
        while traceback is not None:
            depth += 1
            traceback = traceback.tb_next

        depths.append(depth)

    assert len(set(depths)) == 1
