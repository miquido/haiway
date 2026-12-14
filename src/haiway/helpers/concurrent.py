from asyncio import (
    CancelledError,
    Semaphore,
    Task,
    current_task,
    get_running_loop,
)
from collections.abc import (
    AsyncGenerator,
    Callable,
    Collection,
    Coroutine,
    Iterable,
    Iterator,
    MutableSequence,
    MutableSet,
    Sequence,
)
from contextvars import copy_context
from types import TracebackType
from typing import Any, Literal, NoReturn, Self, final, overload

from haiway.context import ctx
from haiway.context.tasks import ContextTaskGroup
from haiway.utils.completion import completed
from haiway.utils.exceptions import thrown_exception
from haiway.utils.stream import AsyncStream

__all__ = (
    "concurrently",
    "execute_concurrently",
    "gather",
    "process_concurrently",
    "stream2_concurrently",
    "stream3_concurrently",
    "stream4_concurrently",
    "stream_concurrently",
)


def _slots(
    concurrent_tasks: int,
    /,
) -> Semaphore:
    # the slot of the task being spawned is not counted, so waiting for a free one happens
    # right after a spawn instead of ahead of it - which keeps the source from being consumed
    # any further than the running tasks allow
    try:
        return Semaphore(concurrent_tasks - 1)

    except ValueError as exc:
        raise ValueError(
            f"concurrent_tasks has to be greater than 0, got {concurrent_tasks}"
        ) from exc


async def process_concurrently[Element](
    source: AsyncGenerator[Element] | Iterable[Element],
    /,
    handler: Callable[[Element], Coroutine[None, None, None]],
    *,
    concurrent_tasks: int = 2,
    ignore_exceptions: bool = False,
) -> None:
    """Process elements from a source concurrently.

    Consumes elements from a source and processes them using the provided
    handler function. Processing happens concurrently with a configurable maximum
    number of concurrent tasks. Elements are processed as they become available,
    maintaining the specified concurrency limit.

    The function continues until the source is exhausted. If the function
    is cancelled, all running tasks are also cancelled. When ignore_exceptions is
    False, the first exception encountered stops processing and propagates - on its
    own, or in an `ExceptionGroup` with the errors of handlers failing alongside it.

    Parameters
    ----------
    source : AsyncGenerator[Element] | Iterable[Element]
        An async generator or an iterable providing elements to process. Elements
        are consumed one at a time as processing slots become available.
    handler : Callable[[Element], Coroutine[None, None, None]]
        A coroutine function that processes each element. The handler should
        not return a value (returns None).
    concurrent_tasks : int, default=2
        Maximum number of concurrent tasks. Must be greater than 0. Higher
        values allow more parallelism but consume more resources.
    ignore_exceptions : bool, default=False
        If True, exceptions from handler tasks will be logged but not propagated,
        allowing processing to continue. If False, the first exception stops
        all processing and is raised - on its own, or in an `ExceptionGroup` with
        the errors of handlers failing alongside it.

    Raises
    ------
    ValueError
        If concurrent_tasks is less than 1, before anything is consumed or started.
    CancelledError
        If the function is cancelled, propagated after cancelling all running tasks.
    Exception
        Any exception raised by handler tasks when ignore_exceptions is False.
        Multiple handlers failing together raise their errors as an `ExceptionGroup`.

    Examples
    --------
    >>> async def process_item(item: str) -> None:
    ...     await some_async_operation(item)
    ...
    >>> async def items() -> AsyncGenerator[str]:
    ...     for i in range(10):
    ...         yield f"item_{i}"
    ...
    >>> await process_concurrently(
    ...     items(),
    ...     process_item,
    ...     concurrent_tasks=5
    ... )

    """

    async def ignoring_errors(
        element: Element,
        /,
    ) -> None:
        try:
            return await handler(element)

        except Exception as exc:
            ctx.log_error(
                "Concurrent processing error: %s",
                exc.__class__.__qualname__,
                exception=exc,
            )

    run: Callable[[Element], Coroutine[None, None, None]] = (
        ignoring_errors if ignore_exceptions else handler
    )

    slots: Semaphore = _slots(concurrent_tasks)
    # local task group for more granular management
    async with ContextTaskGroup() as group:

        def complete(
            task: Task[None],
            /,
        ) -> None:
            slots.release()  # free the slot for the next task

        async def spawn(
            element: Element,
            /,
        ) -> None:
            # the task is not kept by a local - failing while this waits for a slot, it
            # would keep itself through the cancellation raised here
            group.run(run, element).add_done_callback(complete)
            await slots.acquire()

        if isinstance(source, AsyncGenerator):
            try:
                async for element in source:
                    await spawn(element)

            finally:
                await source.aclose()

        else:
            # an async iterable which is not a generator has no `aclose`, so the
            # source could not be released when processing ends - hence not accepted,
            # which the type of the argument already ensures and iterating it rejects
            for element in source:
                await spawn(element)


@overload
async def execute_concurrently[Element, Result](
    handler: Callable[[Element], Coroutine[None, None, Result]],
    /,
    elements: AsyncGenerator[Element] | Iterable[Element],
    *,
    concurrent_tasks: int = 2,
    return_exceptions: Literal[False] = False,
) -> Sequence[Result]: ...


@overload
async def execute_concurrently[Element, Result](
    handler: Callable[[Element], Coroutine[None, None, Result]],
    /,
    elements: AsyncGenerator[Element] | Iterable[Element],
    *,
    concurrent_tasks: int = 2,
    return_exceptions: Literal[True],
) -> Sequence[Result | Exception]: ...


async def execute_concurrently[Element, Result](
    handler: Callable[[Element], Coroutine[None, None, Result]],
    /,
    elements: AsyncGenerator[Element] | Iterable[Element],
    *,
    concurrent_tasks: int = 2,
    return_exceptions: bool = False,
) -> Sequence[Result | Exception] | Sequence[Result]:
    """Execute handler for each element from a collection concurrently.

    Processes all elements from a collection using the provided handler function,
    executing multiple handlers concurrently up to the specified limit. Results
    are collected and returned in the same order as the input elements.

    Unlike `process_concurrently`, this function:
    - Returns results from each handler invocation
    - Preserves the order of results to match input order

    The function ensures all tasks complete before returning. If cancelled,
    all running tasks are cancelled before propagating the cancellation.

    Parameters
    ----------
    handler : Callable[[Element], Coroutine[None, None, Result]]
        A coroutine function that processes each element and returns a result.
    elements : AsyncGenerator[Element] | Iterable[Element]
        A source of elements to process. The source size determines
        the result sequence length.
    concurrent_tasks : int, default=2
        Maximum number of concurrent tasks. Must be greater than 0. Higher
        values allow more parallelism but consume more resources.
    return_exceptions : bool, default=False
        If True, exceptions from handler tasks are included in the results
        as Exception instances. If False, the first exception stops
        processing and is raised - on its own, or in an `ExceptionGroup` with
        the errors of tasks failing alongside it.

    Returns
    -------
    Sequence[Result] or Sequence[Result | Exception]
        Results from each handler invocation, in the same order as input elements.
        If return_exceptions is True, failed tasks return Exception instances.

    Raises
    ------
    ValueError
        If concurrent_tasks is less than 1, before anything is consumed or started.
    CancelledError
        If the function is cancelled, propagated after cancelling all running tasks.
    Exception
        Any exception raised by handler tasks when return_exceptions is False.
        Multiple handlers failing together raise their errors as an `ExceptionGroup`.

    Examples
    --------
    >>> async def fetch_data(url: str) -> dict:
    ...     return await http_client.get(url)
    ...
    >>> urls = ["http://api.example.com/1", "http://api.example.com/2"]
    >>> results = await execute_concurrently(
    ...     fetch_data,
    ...     urls,
    ...     concurrent_tasks=10
    ... )
    >>> # results[0] corresponds to urls[0], results[1] to urls[1], etc.

    >>> # With exception handling
    >>> results = await execute_concurrently(
    ...     fetch_data,
    ...     urls,
    ...     concurrent_tasks=10,
    ...     return_exceptions=True
    ... )
    >>> for url, result in zip(urls, results):
    ...     if isinstance(result, Exception):
    ...         print(f"Failed to fetch {url}: {result}")
    ...     else:
    ...         print(f"Got data from {url}")

    """

    async def returning_errors(
        element: Element,
        /,
    ) -> Result | Exception:
        try:
            return await handler(element)

        except Exception as exc:
            return exc

    run: Callable[[Element], Coroutine[None, None, Result | Exception]] = (
        returning_errors if return_exceptions else handler
    )
    slots: Semaphore = _slots(concurrent_tasks)
    results: MutableSequence[Task[Result | Exception]] = []  # ordered results collection
    try:
        # local task group for more granular management
        async with ContextTaskGroup() as group:

            def complete(
                task: Task[Result | Exception],
                /,
            ) -> None:
                slots.release()  # free the slot for the next task

            async def spawn(
                element: Element,
                /,
            ) -> None:
                task: Task[Result | Exception] = group.run(run, element)
                task.add_done_callback(complete)
                results.append(task)
                # failing while this waits for a slot, the task would keep itself through
                # the cancellation raised here
                del task
                await slots.acquire()

            if isinstance(elements, AsyncGenerator):
                try:
                    async for element in elements:
                        await spawn(element)

                finally:
                    await elements.aclose()

            else:
                # an async iterable which is not a generator has no `aclose`, so the
                # source could not be released when execution ends - hence not accepted,
                # which the type of the argument already ensures and iterating it rejects
                for element in elements:
                    await spawn(element)

    except BaseException:
        # a failed task holds what is raised through this frame - kept by a local, it would
        # keep itself
        results.clear()
        raise

    # task group joins all tasks so at this point it will be all completed
    return tuple(result.result() for result in results)


@overload
async def concurrently[Result](
    coroutines: AsyncGenerator[Coroutine[None, None, Result]]
    | Iterable[Coroutine[None, None, Result]],
    /,
    *,
    concurrent_tasks: int = 2,
    return_exceptions: Literal[False] = False,
) -> Sequence[Result]: ...


@overload
async def concurrently[Result](
    coroutines: AsyncGenerator[Coroutine[None, None, Result]]
    | Iterable[Coroutine[None, None, Result]],
    /,
    *,
    concurrent_tasks: int = 2,
    return_exceptions: Literal[True],
) -> Sequence[Result | Exception]: ...


async def concurrently[Result](  # noqa: C901
    coroutines: AsyncGenerator[Coroutine[None, None, Result]]
    | Iterable[Coroutine[None, None, Result]],
    /,
    *,
    concurrent_tasks: int = 2,
    return_exceptions: bool = False,
) -> Sequence[Result | Exception] | Sequence[Result]:
    """Execute multiple coroutines concurrently with controlled parallelism.

    Executes a collection of coroutines concurrently, limiting the number of
    simultaneous tasks to the specified maximum. Results are collected and
    returned in the same order as the input coroutines. This is useful for
    executing pre-created coroutines with controlled concurrency.

    Unlike `execute_concurrently`, this function works directly with coroutine
    objects rather than applying a handler function to elements. This allows
    for more flexibility when coroutines need different parameters or come
    from different sources.

    The function ensures all tasks complete before returning. If cancelled,
    all running tasks are cancelled before propagating the cancellation.

    Parameters
    ----------
    coroutines : AsyncGenerator[Coroutine] | Iterable[Coroutine]
        A collection of coroutine objects to execute. Each coroutine should
        return a Result type value.
    concurrent_tasks : int, default=2
        Maximum number of concurrent tasks. Must be greater than 0. Higher
        values allow more parallelism but consume more resources.
    return_exceptions : bool, default=False
        If True, exceptions from coroutines are included in the results
        as Exception instances. If False, the first exception stops
        processing and is raised - on its own, or in an `ExceptionGroup` with
        the errors of tasks failing alongside it.

    Returns
    -------
    Sequence[Result] or Sequence[Result | Exception]
        Results from each coroutine execution, in the same order as input.
        If return_exceptions is True, failed tasks return Exception instances.

    Raises
    ------
    ValueError
        If concurrent_tasks is less than 1, before anything is consumed or started.
    CancelledError
        If the function is cancelled, propagated after cancelling all running tasks.
    Exception
        Any exception raised by coroutines when return_exceptions is False.
        Multiple coroutines failing together raise their errors as an `ExceptionGroup`.

    Examples
    --------
    >>> async def fetch_with_timeout(url: str, timeout: float) -> dict:
    ...     return await asyncio.wait_for(http_client.get(url), timeout)
    ...
    >>> # Create coroutines with different parameters
    >>> coroutines = [
    ...     fetch_with_timeout("http://api.example.com/1", 5.0),
    ...     fetch_with_timeout("http://api.example.com/2", 10.0),
    ...     fetch_with_timeout("http://api.example.com/3", 3.0),
    ... ]
    >>> results = await concurrently(
    ...     coroutines,
    ...     concurrent_tasks=2
    ... )
    >>> # results[0] from first coroutine, results[1] from second, etc.

    >>> # With exception handling
    >>> results = await concurrently(
    ...     coroutines,
    ...     concurrent_tasks=2,
    ...     return_exceptions=True
    ... )
    >>> for i, result in enumerate(results):
    ...     if isinstance(result, Exception):
    ...         print(f"Coroutine {i} failed: {result}")
    ...     else:
    ...         print(f"Coroutine {i} succeeded")

    Notes
    -----
    When execution ends early, the coroutines which were never executed are closed -
    but only when the source is a collection, the sole shape where they are known to
    exist already. A lazy source creates its coroutines on demand, so it has none
    left over, while draining it to find out could never end. This leaves one shape
    unclaimed: an iterator over already created coroutines, like ``iter([...])``,
    which is neither collection nor lazy - pass the collection itself instead of an
    iterator over it, otherwise its leftovers are only reclaimed by the garbage
    collector, warning about coroutines which were never awaited.
    """

    async def returning_errors(
        coro: Coroutine[None, None, Result],
        /,
    ) -> Result | Exception:
        try:
            return await coro

        except Exception as exc:
            return exc

    slots: Semaphore = _slots(concurrent_tasks)
    results: MutableSequence[Task[Result | Exception]] = []  # ordered results collection
    try:
        # local task group for more granular management
        async with ContextTaskGroup() as group:

            def complete(
                task: Task[Result | Exception],
                /,
            ) -> None:
                slots.release()  # free the slot for the next task

            def run(
                coro: Callable[[], Coroutine[None, None, Result | Exception]]
                | Coroutine[None, None, Result | Exception],
                /,
            ) -> Task[Result | Exception]:
                # typed as this union, a coroutine leaves no arguments of `run` unsolved
                return group.run(coro)

            async def spawn(
                coro: Coroutine[None, None, Result],
                /,
            ) -> None:
                task: Task[Result | Exception] = run(
                    returning_errors(coro) if return_exceptions else coro
                )
                task.add_done_callback(complete)
                results.append(task)
                # failing while this waits for a slot, the task would keep itself through
                # the cancellation raised here
                del task
                await slots.acquire()

            if isinstance(coroutines, AsyncGenerator):
                try:
                    async for coro in coroutines:
                        await spawn(coro)

                finally:
                    await coroutines.aclose()

            else:
                remaining: Iterator[Coroutine[None, None, Result]] = iter(coroutines)
                try:
                    for coro in remaining:
                        await spawn(coro)

                finally:
                    if isinstance(coroutines, Collection):
                        # a collection holds all of its coroutines already, so the ones
                        # left when execution ends early are released here - a lazy
                        # source has none left over, draining it could never end
                        for coro in remaining:
                            coro.close()

    except BaseException:
        # a failed task holds what is raised through this frame - kept by a local, it would
        # keep itself
        results.clear()
        raise

    # task group joins all tasks so at this point it will be all completed
    return tuple(result.result() for result in results)


async def gather[Result](
    *coroutines: Coroutine[None, None, Result],
) -> Sequence[Result]:
    """Execute all given coroutines concurrently, cancelling the rest when one fails.

    Runs every coroutine at once, without a limit of concurrent tasks, and returns their
    results in the order of the arguments. Unlike `asyncio.gather` no coroutine keeps
    running in the background after a failure - the remaining ones are cancelled and awaited
    before the failure is raised. Tasks inherit a copy of the current context.

    Use `concurrently` instead when the number of running tasks has to be limited or when
    failures should be returned instead of raised.

    Parameters
    ----------
    *coroutines : Coroutine[None, None, Result]
        Coroutines to run concurrently. All of them share a single result type.

    Returns
    -------
    Sequence[Result]
        Results in the order of the given coroutines, empty when none was given.

    Raises
    ------
    CancelledError
        If the function is cancelled, propagated after cancelling all running tasks.
    Exception
        The exception raised by a coroutine. Multiple coroutines failing together raise
        their errors as an `ExceptionGroup`.

    Examples
    --------
    >>> user, account = await gather(
    ...     fetch_user("u1"),
    ...     fetch_account("u1"),
    ... )
    """
    tasks: MutableSequence[Task[Result]] = []

    def spawn(
        coro: Callable[[], Coroutine[None, None, Result]] | Coroutine[None, None, Result],
        /,
    ) -> Task[Result]:
        return ContextTaskGroup.run(coro)

    try:
        try:
            async with ContextTaskGroup():
                for coroutine in coroutines:
                    tasks.append(spawn(coroutine))

        finally:
            # the coroutines which never got a task, because the group failed while the tasks
            # were created, are closed to avoid warnings about coroutines never awaited
            for coroutine in coroutines[len(tasks) :]:
                coroutine.close()

    except BaseException:
        # a failed task holds what is raised through this frame - kept by a local, it would
        # keep itself
        tasks.clear()
        raise

    # task group joins all tasks so at this point it will be all completed
    return tuple(task.result() for task in tasks)


@final
class _DummyGenerator[Element](AsyncGenerator[Element]):
    __slots__ = ()

    def __aiter__(self) -> Self:
        return self

    async def __anext__(self) -> NoReturn:
        raise StopAsyncIteration

    async def asend(
        self,
        value: None = None,
        /,
    ) -> NoReturn:
        raise StopAsyncIteration

    async def athrow(
        self,
        typ: type[BaseException] | BaseException,
        val: object = None,
        tb: TracebackType | None = None,
        /,
    ) -> NoReturn:
        try:
            raise thrown_exception(typ, val, tb)

        finally:
            # its traceback holds this frame - kept by a parameter, it would keep itself
            del typ, val

    async def aclose(self) -> None:
        pass  # there is nothing left to release


def _report(
    exception: BaseException,
    /,
) -> None:
    # an error of a source which is not raised would be lost without a trace
    ctx.log_error(
        "Concurrent stream source failed: %s",
        exception.__class__.__qualname__,
        exception=exception,
    )


def _report_replaced(
    cancellation: CancelledError,
    producer: Task[Any],
    /,
) -> None:
    # stopped by the merge while its source cleaned up after an error of its own - that error
    # is replaced by the cancellation and would be lost without a trace
    if producer.cancelling() and not isinstance(cancellation.__context__, CancelledError | None):
        _report(cancellation.__context__)


@final
class _StreamMerge[Element]:
    __slots__ = (
        "_draining",
        "_exhaustive",
        "_failure",
        "_remaining",
        "stream",
    )

    def __init__(
        self,
        sources: int,
        /,
        *,
        exhaustive: bool,
    ) -> None:
        self.stream: AsyncStream[Element] = AsyncStream()
        # the producers still pulling from their sources - each is cancelled once, when the
        # merge ends, and never again while it releases its source
        self._draining: MutableSet[Task[None]] = set()
        self._remaining: int = sources  # the sources which did not run out yet
        self._exhaustive: bool = exhaustive
        # the first error of the sources, raised once all of them are released
        self._failure: BaseException | None = None

    def failure(self) -> BaseException | None:
        # handed over - kept here, it would keep itself through the frames of its traceback
        failure: BaseException | None = self._failure
        self._failure = None
        return failure

    def end(self) -> None:
        self.stream.finish()
        # a producer ending the merge itself is releasing its source already
        for producer in self._draining - {current_task()}:
            producer.cancel()

        self._draining.clear()

    def _fail(
        self,
        exception: BaseException,
        /,
    ) -> None:
        if self._failure is None:
            self._failure = exception  # only the first error is raised

        else:
            _report(exception)

        self.end()

    async def drain(
        self,
        source: AsyncGenerator[Element],
        /,
    ) -> None:
        try:
            if self.stream.finished:
                return  # the merge ended before this producer started - it pulls nothing

            producer: Task[Any] | None = current_task()
            assert producer is not None  # nosec: B101
            self._draining.add(producer)
            try:
                async for element in source:
                    if self.stream.finished:
                        break  # the output ended - sending to it is rejected

                    # ended while sending, the merge has cancelled this producer already -
                    # it never pulls an element only to drop it
                    await self.stream.send(element)

            except CancelledError as exc:
                _report_replaced(exc, producer)  # cancellation of producer is not an error

            except BaseException as exc:
                self._fail(exc)

            # still draining unless the merge ended - the source ran out, or ended with a
            # cancellation of its own, which is no error either
            if producer in self._draining:
                self._draining.discard(producer)
                self._remaining -= 1
                # the merge goes on with the remaining sources only when exhaustive
                if not self._exhaustive or not self._remaining:
                    self.end()

        finally:
            try:
                await source.aclose()

            except CancelledError:
                raise  # a cancellation is not an error of the source

            except BaseException as exc:
                self._fail(exc)

    async def stopped(
        self,
        producers: Sequence[Task[None]],
        /,
    ) -> CancelledError | None:
        self.end()
        # each source is released before the merge raises or returns - a cancellation of
        # the consumer meanwhile is handed back to be raised then, not passed on to them
        cancellation: CancelledError | None = None
        for producer in producers:
            waited: CancelledError | None = await completed(producer)
            cancellation = cancellation or waited

        return cancellation


def stream_concurrently[Element](  # noqa: C901
    *sources: AsyncGenerator[Element],
    exhaustive: bool = False,
) -> AsyncGenerator[Element]:
    """Merge streams from multiple async generators consumed concurrently.

    Concurrently consumes elements from all of the provided async generators and
    yields them as they become available. Elements from the sources are interleaved
    based on which generator produces them first. By default, streaming stops when
    any of the generators is exhausted; when `exhaustive=True`, it continues until
    all of the generators are exhausted.

    This is useful for combining multiple async data sources into a single stream
    while maintaining concurrency. Each generator is drained independently, and
    whichever has data available first will have its element yielded. Delivery is
    flow-controlled - a source producing faster than the merged stream is consumed
    is suspended instead of buffering, so a fast source can't outrun the consumer.

    Parameters
    ----------
    *sources : AsyncGenerator[Element]
        Generators to consume from. Merging no sources produces an empty stream,
        while a single source is returned as is - there is nothing to merge it with.
    exhaustive : bool, default=False
        If False (default, recommended), streaming continues until any source becomes
        exhausted. If True, streaming ends when all sources become exhausted.

    Yields
    ------
    Element
        Elements from the sources as they become available. The order depends on
        which generator produces elements first.

    Raises
    ------
    CancelledError
        If the merged stream is cancelled, all source producers are cancelled once and
        each source is released before propagating the cancellation. A cancellation
        arriving while the sources are being released does not cut their release
        short - it is raised once they all are.
    Exception
        Any exception raised by any of the source generators, or by releasing one of
        them. The first error ends the merged stream, cancelling the remaining
        producers at once regardless of `exhaustive`, and is raised on its own when
        the merged stream is next asked for an element, once every source is
        released. Errors of the other sources, failing alongside it or while being
        released, are logged instead. A failing source never cancels the task
        consuming the merged stream.

    Examples
    --------
    >>> async def numbers() -> AsyncGenerator[int]:
    ...     for i in range(5):
    ...         await asyncio.sleep(0.1)
    ...         yield i
    ...
    >>> async def letters() -> AsyncGenerator[str]:
    ...     for c in "abcde":
    ...         await asyncio.sleep(0.15)
    ...         yield c
    ...
    >>> async with ctx.closing(stream_concurrently(numbers(), letters())) as merged:
    ...     async for item in merged:
    ...         print(item)  # Prints interleaved numbers and letters

    Notes
    -----
    Element types are unified under a single `Element` type variable - use
    ``stream2_concurrently``, ``stream3_concurrently`` or ``stream4_concurrently``
    to merge a fixed number of differently typed sources into their union.

    Each source is drained by exactly one producer task, so the merge keeps at most
    one pending element per source.

    Each source is closed by the producer draining it, however the merged stream
    ends - exhausted, failed, closed or thrown into - so a source failing to close
    does not strand the others, and the merged stream ends only once all of them are
    released, however long their release takes. A cleanup a source runs on its own
    while it is being read - after running out or failing, before the merge took its
    end - is an ordinary await of that read, which the one cancellation stopping the
    merge ends like any other; an error it was cleaning up after is logged.
    A merged stream which is being closed, thrown into or cancelled raises that
    instead of the errors of its sources - they are logged, the first one chained as
    the cause of the closing or thrown exception unless it has a cause of its own.
    A merged stream which was never started is the exception: closing it does not
    run its frame, so it never reaches its sources - start it, or close the sources
    directly. This holds for an actual merge only; the single source returned as is
    has no frame of its own to start, so closing it always releases it. The merged
    stream itself is the caller's to close: its producers are joined within the
    generator frame, so only closing the stream releases them, while an abandoned
    generator leaves that to the garbage collector, finalizing it outside the task
    which started it. Wrap it in ``ctx.closing`` whenever the iteration may be left
    early.
    """
    match len(sources):
        case 0:
            return _DummyGenerator()

        case 1:
            return sources[0]

        case _:
            pass  # continue with actual merge

    async def merged() -> AsyncGenerator[Element]:
        merge: _StreamMerge[Element] = _StreamMerge(
            len(sources),
            exhaustive=exhaustive,
        )
        # tasks of their own instead of a task group - its abort would cancel the producers
        # again while they release their sources, and a failing one would cancel the consumer
        producers: Sequence[Task[None]] = tuple(
            get_running_loop().create_task(
                merge.drain(source),
                context=copy_context(),
            )
            for source in sources
        )
        try:
            async for element in merge.stream:
                yield element

        except BaseException as exc:
            # the consumer closed, threw into or cancelled the merged stream - what ended it
            # takes precedence over the errors of the sources, which are logged instead
            interrupted: CancelledError | None = await merge.stopped(producers)
            if (failure := merge.failure()) is not None:
                _report(failure)
                # an explicit cause is never replaced, a cancellation never gets one
                if not isinstance(exc, CancelledError) and exc.__cause__ is None:
                    exc.__cause__ = failure

            if interrupted is not None and not isinstance(exc, CancelledError):
                # a fresh one, this frame holds the first and would keep itself through
                # its traceback - what ended the merged stream before is its cause
                raise CancelledError(*interrupted.args) from exc

            raise

        cancellation: CancelledError | None = await merge.stopped(producers)
        if (failure := merge.failure()) is None:
            if cancellation is not None:
                raise CancelledError(*cancellation.args)

            return  # all sources released without an error

        try:
            if cancellation is not None:
                _report(failure)
                raise CancelledError(*cancellation.args)

            raise failure

        finally:
            del failure  # its traceback holds this frame

    return merged()


def stream2_concurrently[ElementA, ElementB](
    source_a: AsyncGenerator[ElementA],
    source_b: AsyncGenerator[ElementB],
    /,
    *,
    exhaustive: bool = False,
) -> AsyncGenerator[ElementA | ElementB]:
    """Merge streams from two differently typed async generators consumed concurrently.

    Typed variant of ``stream_concurrently`` preserving the type of each source in
    the union of the merged stream. See ``stream_concurrently`` for the merging,
    closing and failure semantics.

    Parameters
    ----------
    source_a : AsyncGenerator[ElementA]
        First generator to consume from.
    source_b : AsyncGenerator[ElementB]
        Second generator to consume from.
    exhaustive : bool, default=False
        If False (default, recommended), streaming continues until any source becomes
        exhausted. If True, streaming ends when all sources become exhausted.

    Yields
    ------
    ElementA | ElementB
        Elements from either source as they become available.

    Raises
    ------
    CancelledError
        If the merged stream is cancelled - see the Raises section of
        ``stream_concurrently``.
    Exception
        Any exception raised by the sources - see the Raises section of
        ``stream_concurrently``.
    """
    return stream_concurrently(
        source_a,
        source_b,
        exhaustive=exhaustive,
    )


def stream3_concurrently[ElementA, ElementB, ElementC](
    source_a: AsyncGenerator[ElementA],
    source_b: AsyncGenerator[ElementB],
    source_c: AsyncGenerator[ElementC],
    /,
    *,
    exhaustive: bool = False,
) -> AsyncGenerator[ElementA | ElementB | ElementC]:
    """Merge streams from three differently typed async generators consumed concurrently.

    Typed variant of ``stream_concurrently`` preserving the type of each source in
    the union of the merged stream. See ``stream_concurrently`` for the merging,
    closing and failure semantics.

    Parameters
    ----------
    source_a : AsyncGenerator[ElementA]
        First generator to consume from.
    source_b : AsyncGenerator[ElementB]
        Second generator to consume from.
    source_c : AsyncGenerator[ElementC]
        Third generator to consume from.
    exhaustive : bool, default=False
        If False (default, recommended), streaming continues until any source becomes
        exhausted. If True, streaming ends when all sources become exhausted.

    Yields
    ------
    ElementA | ElementB | ElementC
        Elements from any of the sources as they become available.

    Raises
    ------
    CancelledError
        If the merged stream is cancelled - see the Raises section of
        ``stream_concurrently``.
    Exception
        Any exception raised by the sources - see the Raises section of
        ``stream_concurrently``.
    """
    return stream_concurrently(
        source_a,
        source_b,
        source_c,
        exhaustive=exhaustive,
    )


def stream4_concurrently[ElementA, ElementB, ElementC, ElementD](
    source_a: AsyncGenerator[ElementA],
    source_b: AsyncGenerator[ElementB],
    source_c: AsyncGenerator[ElementC],
    source_d: AsyncGenerator[ElementD],
    /,
    *,
    exhaustive: bool = False,
) -> AsyncGenerator[ElementA | ElementB | ElementC | ElementD]:
    """Merge streams from four differently typed async generators consumed concurrently.

    Typed variant of ``stream_concurrently`` preserving the type of each source in
    the union of the merged stream. See ``stream_concurrently`` for the merging,
    closing and failure semantics.

    Parameters
    ----------
    source_a : AsyncGenerator[ElementA]
        First generator to consume from.
    source_b : AsyncGenerator[ElementB]
        Second generator to consume from.
    source_c : AsyncGenerator[ElementC]
        Third generator to consume from.
    source_d : AsyncGenerator[ElementD]
        Fourth generator to consume from.
    exhaustive : bool, default=False
        If False (default, recommended), streaming continues until any source becomes
        exhausted. If True, streaming ends when all sources become exhausted.

    Yields
    ------
    ElementA | ElementB | ElementC | ElementD
        Elements from any of the sources as they become available.

    Raises
    ------
    CancelledError
        If the merged stream is cancelled - see the Raises section of
        ``stream_concurrently``.
    Exception
        Any exception raised by the sources - see the Raises section of
        ``stream_concurrently``.
    """
    return stream_concurrently(
        source_a,
        source_b,
        source_c,
        source_d,
        exhaustive=exhaustive,
    )
