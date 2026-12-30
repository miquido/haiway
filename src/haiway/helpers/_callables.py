from collections.abc import Callable, Coroutine
from functools import partial
from inspect import iscoroutinefunction
from typing import Any, TypeIs

__all__ = ("is_asynchronous",)


def is_asynchronous[**Args](
    function: Callable[Args, object],
    /,
) -> TypeIs[Callable[Args, Coroutine[None, None, Any]]]:
    called: Callable[..., object] = function
    while isinstance(called, partial):
        called = called.func

    # an object is called through its class - calling a class itself gives an instance,
    # whichever way that instance is called
    return iscoroutinefunction(called) or iscoroutinefunction(type(called).__call__)  # ty: ignore[unsound-return] - a partial holds a function of unknown type
