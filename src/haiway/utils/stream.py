from asyncio import (
    AbstractEventLoop,
    CancelledError,
    Future,
    get_running_loop,
)
from collections import deque
from collections.abc import AsyncGenerator
from types import TracebackType
from typing import Any, NoReturn, final, override

from haiway.types import assign
from haiway.utils.exceptions import finish_exception, thrown_exception
from haiway.utils.loops import loop_safe

__all__ = ("AsyncStream",)


@final
class AsyncStream[Element](AsyncGenerator[Element]):
    """
    An asynchronous stream implementation supporting push-based async iteration.

    AsyncStream provides a way to create a stream of elements where producers
    asynchronously send elements and a single consumer iterates over them using
    async iteration.

    This class implements a flow-controlled stream. When no consumer is waiting,
    a producer calling :meth:`send` waits until that element is consumed,
    providing back-pressure.

    Unlike :class:`AsyncQueue`, this primitive is designed for paced handoff
    rather than unconstrained buffering.
    """

    __slots__ = (
        "_finish_reason",
        "_finish_traceback",
        "_loop",
        "_pending",
        "_waiting",
    )

    def __init__(
        self,
        loop: AbstractEventLoop | None = None,
    ) -> None:
        """
        Initialize a new asynchronous stream.

        Parameters
        ----------
        loop : AbstractEventLoop | None, default=None
            Event loop to use for async operations. If None, the running loop is used.
        """
        self._loop: AbstractEventLoop
        assign(
            self,
            "_loop",
            loop or get_running_loop(),
        )
        self._pending: deque[tuple[Future[None], Element]]
        assign(
            self,
            "_pending",
            deque(),
        )
        self._waiting: Future[Element] | None
        assign(
            self,
            "_waiting",
            None,
        )
        self._finish_reason: BaseException | type[StopAsyncIteration] | None
        assign(
            self,
            "_finish_reason",
            None,
        )
        self._finish_traceback: TracebackType | None
        assign(
            self,
            "_finish_traceback",
            None,
        )

    @override
    def __setattr__(
        self,
        name: str,
        value: Any,
    ) -> NoReturn:
        raise AttributeError(
            f"Can't modify immutable {self.__class__.__qualname__}"
            f" attribute - '{name}' cannot be modified"
        )

    @override
    def __delattr__(
        self,
        name: str,
    ) -> NoReturn:
        raise AttributeError(
            f"Can't modify immutable {self.__class__.__qualname__}"
            f" attribute - '{name}' cannot be deleted"
        )

    @property
    def finished(self) -> bool:
        """
        Check if the stream has been marked as finished.

        Returns
        -------
        bool
            True if the stream has been finished, False otherwise
        """
        assert get_running_loop() is self._loop  # nosec: B101
        return self._finish_reason is not None

    async def send(
        self,
        element: Element,
        /,
    ) -> None:
        """
        Send an element to the stream.

        If a consumer is already waiting, the element is delivered immediately.
        Otherwise the element is queued and this call waits until the consumer
        takes it, implementing back-pressure. Sending to a finished stream is
        rejected - unlike a delivery which the stream outlived, it never suspends,
        so a producer looping over a source would spin without ever yielding
        control instead of ending along with the stream.

        A producer already waiting when the stream finishes completes without
        delivering, its element dropped - it learns of the end from the next send.

        Parameters
        ----------
        element : Element
            The element to send to the stream

        Raises
        ------
        RuntimeError
            If the stream has already been finished
        """
        assert get_running_loop() is self._loop  # nosec: B101

        if self._finish_reason is not None:
            raise RuntimeError("AsyncStream is already finished")

        # fulfill waiting first
        if self._waiting is not None and not self._waiting.done():
            self._waiting.set_result(element)

        else:  # otherwise wait pending
            consumed: Future[None] = self._loop.create_future()  # ty: ignore[unsound-assignment] - a future of anything by its stub
            self._pending.append((consumed, element))
            await consumed

    @loop_safe
    def finish(
        self,
        exception: BaseException | None = None,
    ) -> None:
        """
        Mark the stream as finished, optionally with an exception.

        After finishing, future sends are rejected. Pending producers are
        released, and the consumer receives the provided exception or
        ``StopAsyncIteration`` when attempting to get the next element.

        If the stream is already finished, this method does nothing. It may be
        called from another thread (so may ``cancel()``), it takes effect on the
        stream's loop then - the stream is not finished yet when it returns. Every
        other operation has to run within the loop of the stream.

        Parameters
        ----------
        exception : BaseException | None, default=None
            Optional exception to raise in the consumer. If None, StopAsyncIteration
            is used to signal normal completion.
        """
        if self.finished:
            return  # already finished, ignore

        reason: BaseException | type[StopAsyncIteration] = (
            StopAsyncIteration if exception is None else exception
        )
        assign(
            self,
            "_finish_traceback",
            None if exception is None else exception.__traceback__,
        )
        assign(
            self,
            "_finish_reason",
            reason,
        )

        while self._pending:
            consumed: Future[None]
            consumed, _ = self._pending.popleft()
            if consumed.done():
                continue  # skip dropped

            consumed.set_result(None)

        if self._waiting is not None and not self._waiting.done():
            self._waiting.set_exception(finish_exception(reason, self._finish_traceback))

    def cancel(self) -> None:
        """
        Cancel the stream with a CancelledError exception.

        This is a convenience method that calls finish() with a CancelledError.
        The consumer will receive this exception when attempting to get the next element.
        """
        self.finish(exception=CancelledError())

    @override
    async def __anext__(self) -> Element:
        """
        Get the next element from the stream.

        This method is called automatically when the stream is used in an
        async for loop. It waits for the next element to be sent or for
        the stream to be finished.

        Returns
        -------
        Element
            The next element from the stream

        Raises
        ------
        BaseException
            The exception provided to finish(), or StopAsyncIteration if
            finish() was called without an exception
        """
        assert get_running_loop() is self._loop  # nosec: B101

        if self._waiting is not None:
            raise RuntimeError("Only a single stream consumer is supported!")

        if self._finish_reason is not None:
            raise finish_exception(self._finish_reason, self._finish_traceback)

        while self._pending:
            consumed: Future[None]
            pending: Element
            consumed, pending = self._pending.popleft()
            if consumed.done():
                continue  # skip dropped

            consumed.set_result(None)
            return pending

        waiting: Future[Element] = self._loop.create_future()  # ty: ignore[unsound-assignment] - a future of anything by its stub
        try:
            assign(
                self,
                "_waiting",
                waiting,
            )
            # and wait for the result
            return await waiting

        except CancelledError:
            self.cancel()  # when consumer is cancelled, signal producers to stop waiting
            raise

        finally:
            # cleanup waiting future
            assign(
                self,
                "_waiting",
                None,
            )
            # holds what it raised through this frame - kept by a local, it would keep itself
            del waiting

    @override
    async def asend(
        self,
        value: None = None,
        /,
    ) -> Element:
        """
        Resume the iteration, conforming to the async generator protocol.

        This is not the producer side of the stream - use :meth:`send` to deliver
        elements. Only None can be sent, exactly like resuming a generator which
        does not use the value of its yield expression.

        Parameters
        ----------
        value : None, default=None
            Must be None - there is nothing within the stream to receive it.

        Returns
        -------
        Element
            The next element from the stream
        """
        assert value is None  # nosec: B101
        assert get_running_loop() is self._loop  # nosec: B101

        return await self.__anext__()

    @override
    async def athrow(
        self,
        typ: type[BaseException] | BaseException,
        val: object = None,
        tb: TracebackType | None = None,
        /,
    ) -> NoReturn:
        """
        Throw an exception into the stream, finishing it.

        Nothing within the stream can handle the exception - it finishes the
        stream with it, the same way an exception raised within a generator frame
        would end it, and propagates to the caller. Waiting producers are released.

        Parameters
        ----------
        typ : type[BaseException] | BaseException
            Exception type or instance to throw into the stream
        val : object, default=None
            Exception instance or its argument when a type was provided
        tb : TracebackType | None, default=None
            Optional traceback to attach to the exception

        Raises
        ------
        BaseException
            Always - the exception which was thrown in
        """
        exception: BaseException = thrown_exception(typ, val, tb)
        self.finish(exception=exception)
        raise exception

    @override
    async def aclose(self) -> None:
        """
        Finish the stream, ending the iteration.

        Equivalent to calling finish() without an exception - waiting producers
        are released, not yet consumed elements are dropped, subsequent sends are
        rejected and all subsequent iterations raise StopAsyncIteration. Doing
        nothing when already finished, which preserves the existing finish reason -
        when cancel(), athrow() or finish() finished the stream first, subsequent
        iterations keep raising that original exception instead of
        StopAsyncIteration.
        """
        self.finish()
