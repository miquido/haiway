from asyncio import AbstractEventLoop, get_running_loop
from collections.abc import Callable, Coroutine
from concurrent.futures import Executor
from contextvars import Context
from functools import partial, update_wrapper
from typing import overload

from haiway.helpers._callables import is_asynchronous
from haiway.types.missing import Missing

__all__ = ("asynchronous",)


@overload
def asynchronous[**Args, Result]() -> Callable[
    [Callable[Args, Result]],
    Callable[Args, Coroutine[None, None, Result]],
]: ...


@overload
def asynchronous[**Args, Result](
    *,
    loop: AbstractEventLoop | None = None,
    executor: Executor | Missing = Missing,
) -> Callable[
    [Callable[Args, Result]],
    Callable[Args, Coroutine[None, None, Result]],
]: ...


@overload
def asynchronous[**Args, Result](
    function: Callable[Args, Result],
    /,
) -> Callable[Args, Coroutine[None, None, Result]]: ...


def asynchronous[**Args, Result](
    function: Callable[Args, Result] | None = None,
    /,
    *,
    loop: AbstractEventLoop | None = None,
    executor: Executor | Missing = Missing,
) -> (
    Callable[
        [Callable[Args, Result]],
        Callable[Args, Coroutine[None, None, Result]],
    ]
    | Callable[Args, Coroutine[None, None, Result]]
):
    """
    Convert a synchronous function to an asynchronous one that runs in an executor.

    This decorator transforms synchronous, potentially blocking functions into
    asynchronous coroutines that execute in an event loop's executor, allowing
    them to be used with async/await syntax without blocking the event loop.

    Can be used as a simple decorator (@asynchronous) or with configuration
    parameters (@asynchronous(executor=my_executor)).

    Parameters
    ----------
    function: Callable[Args, Result] | None
        The synchronous function to be wrapped. When used as a simple decorator,
        this parameter is provided automatically.
    loop: AbstractEventLoop | None
        The event loop to run the function in. When None is provided, the currently
        running loop while executing the function will be used. Default is None.
    executor: Executor | Missing
        The executor used to run the function. When not provided, the default loop
        executor will be used. Useful for CPU-bound tasks or operations that would
        otherwise block the event loop.

    Returns
    -------
    Callable
        When used as @asynchronous: Returns the wrapped function that can be awaited.
        When used as @asynchronous(...): Returns a decorator that can be applied to a function.

    Notes
    -----
    The function preserves the original function's signature, docstring, and other attributes.
    The calling context is not propagated to the executor. Pass required state as
    explicit arguments. Each call runs in an empty context. Submission also uses
    an empty context, preventing threads started by this submission from
    inheriting the caller's scope when thread context inheritance is enabled.

    Examples
    --------
    Basic usage:

    >>> @asynchronous
    ... def cpu_intensive_task(data):
    ...     # This runs in the default executor
    ...     return process_data(data)
    ...
    >>> await cpu_intensive_task(my_data)  # Non-blocking

    With custom executor:

    >>> absolute = asynchronous(executor=process_pool)(abs)
    >>> await absolute(-7)
    7
    """

    def wrap(
        wrapped: Callable[Args, Result],
    ) -> Callable[Args, Coroutine[None, None, Result]]:
        assert not is_asynchronous(wrapped), "Cannot wrap async function in executor"  # nosec: B101

        async def asynchronous(
            *args: Args.args,
            **kwargs: Args.kwargs,
        ) -> Result:
            return await Context().run(
                (loop or get_running_loop()).run_in_executor,
                None if executor is Missing else executor,
                partial(_call_without_context, partial(wrapped, *args, **kwargs)),
            )

        # the attributes of the function, its annotations evaluated only once read - they may
        # name what is declared after it - and `__wrapped__`, which its signature is read from
        update_wrapper(asynchronous, wrapped)
        return asynchronous

    if function is not None:
        return wrap(wrapped=function)

    else:
        return wrap


def _call_without_context[Result](
    function: Callable[[], Result],
    /,
) -> Result:
    return Context().run(function)
