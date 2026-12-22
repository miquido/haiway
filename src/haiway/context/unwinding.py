import sys
from asyncio import CancelledError
from collections.abc import Callable, Coroutine, MutableSequence
from types import TracebackType

from haiway.context.observability import ContextObservability, ObservabilityLevel
from haiway.utils.exceptions import raise_collected

__all__ = (
    "Unwind",
    "unwind",
)

Unwind = Callable[
    [
        type[BaseException] | None,
        BaseException | None,
        TracebackType | None,
    ],
    Coroutine[None, None, None] | None,
]


def _fix_exception_context(
    new_exception: BaseException,
    old_exception: BaseException | None,
    frame_exception: BaseException | None,
    /,
) -> None:
    # the context of the newly raised error may point anywhere - walk to the end of its
    # chain and link it to the error it is replacing, the same way nested `with`
    # statements would have chained them
    while (context := new_exception.__context__) is not None and context is not old_exception:
        if context is frame_exception:
            new_exception.__context__ = old_exception
            return

        new_exception = context


async def unwind(
    unwinds: MutableSequence[Unwind],
    exc_type: type[BaseException] | None,
    exc_val: BaseException | None,
    exc_tb: TracebackType | None,
    /,
    *,
    message: str,
) -> None:
    frame_exception: BaseException | None = sys.exception()
    # what ended the body - the elements are given the newest error instead
    given: BaseException | None = exc_val
    collected: MutableSequence[BaseException] = []
    while unwinds:
        element = unwinds.pop()
        try:
            # an element exits synchronously, returning nothing, or hands over the
            # coroutine of its asynchronous exit - nothing else, so nothing else is
            # checked for on the way out of every scope
            result: Coroutine[None, None, None] | None = element(exc_type, exc_val, exc_tb)
            if result is not None:
                await result

        except BaseException as exc:
            if exc is exc_val:
                continue  # reraised what it was given - nothing of its own failed

            _fix_exception_context(exc, exc_val, frame_exception)
            collected.append(exc)
            # the remaining elements are exited against the newest error, exactly
            # as the enclosing `with` statements of a nesting would have been
            exc_type = type(exc)
            exc_val = exc
            exc_tb = exc.__traceback__

    interruption: BaseException | None = None
    failure: BaseException | None = None
    try:
        if not collected:
            return  # nothing of their own failed - the common exit, kept the cheapest

        # a cancellation, or a `GeneratorExit` closing the generator the exits run in, is
        # never grouped with failures - it would no longer be recognized as what it is, an
        # enclosing timeout would not convert it and the task would not end as cancelled.
        # Arriving while exiting or having cancelled the body, it is raised once every
        # element exited, the failures are logged instead of being lost. A `GeneratorExit`
        # of the body is not given way to - a generator closed from another context is
        # what fails its exit, and that failure is raised
        interruption = next(
            (exc for exc in collected if isinstance(exc, CancelledError | GeneratorExit)),
            given if isinstance(given, CancelledError) else None,
        )
        # an exit of the process (`SystemExit`, `KeyboardInterrupt`) is no failure to log
        # either - with one collected, all are raised together as they always were
        if interruption is None or any(
            not isinstance(exc, Exception | CancelledError | GeneratorExit) for exc in collected
        ):
            raise_collected(
                collected,
                message=message,
            )
            return

        for failure in collected:
            if not isinstance(failure, CancelledError | GeneratorExit):
                ContextObservability.record_log(
                    ObservabilityLevel.ERROR,
                    f"{message}: failure logged, raising {type(interruption).__name__} instead",
                    exception=failure,
                )

        if interruption is given:
            return  # the cancellation of the body propagates as it is

        raise_collected(
            (interruption,),
            message=message,
        )

    finally:
        # what is raised holds this frame through its traceback, and so does an error an
        # element reraised - kept by a local or a parameter, it would keep itself
        del collected, interruption, failure, given, exc_val, exc_tb, frame_exception
