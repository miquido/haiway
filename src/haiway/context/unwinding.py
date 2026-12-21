import sys
from collections.abc import Callable, Coroutine, MutableSequence
from types import TracebackType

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

    try:
        raise_collected(
            collected,
            message=message,
        )

    finally:
        # what is raised holds this frame through its traceback, and so does an error an
        # element reraised - kept by a local or a parameter, it would keep itself
        del collected, exc_val, exc_tb, frame_exception
