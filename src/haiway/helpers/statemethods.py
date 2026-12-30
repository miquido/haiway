from collections.abc import Callable, MutableMapping
from functools import update_wrapper
from inspect import iscoroutinefunction, markcoroutinefunction
from types import MethodType
from typing import Concatenate, overload

from haiway.attributes import State
from haiway.context.state import ContextState

__all__ = ("statemethod",)


class statemethod[Signature = object]:
    """
    Descriptor that always calls the wrapped function with an instance of the State.

    - When accessed on an instance, it passes that instance directly.
    - When accessed on the class, it resolves an instance from the current context
      via `ctx.state(cls)` and passes it.

    The state is resolved when the class-level call is made. For an async method this is
    the moment the coroutine is created, not the moment it is awaited, so a coroutine
    created within one scope and awaited within another keeps the state of the first.

    The wrapped function must be defined with the instance as the first parameter:

    >>> from haiway import ctx, statemethod, State
    >>>
    >>> class Example(State):
    ...     do: Callable[[], str]
    ...
    ...     @statemethod
    ...     def do_stuff(self) -> str:  # self is always an Example instance
    ...         return self.do()
    >>>
    >>> # Called on the class: resolves instance from context
    ... async with ctx.scope("ex", Example(do=lambda: "ok")):
    ...     _ = Example.do_stuff()
    >>>
    >>> # Called on an instance: uses that instance
    >>> inst = Example(do=lambda: "ok")
    >>> _ = inst.do_stuff()

    A type checker reads the parameters and the result of the calls from the method. It can't
    carry type parameters of the method itself, or its overloads, through a decorator - declare
    the calls of such a method with a protocol, whose ``__call__`` is written as the method is
    called, without the state:

    >>> class Loading(Protocol):
    ...     async def __call__[Loaded: State](self, state: type[Loaded], /) -> Loaded | None: ...
    >>>
    >>> class Repository(State):
    ...     @statemethod[Loading]
    ...     async def load[Loaded: State](self, state: type[Loaded], /) -> Loaded | None: ...

    ``Self`` as the result is lost the same way - name the class instead.

    Parameters
    ----------
    method : Callable[Concatenate[Subject, Arguments], Result]
        The function to call, taking the instance of the State as its first parameter.

    Notes
    -----
    ``Signature`` is the type of what the access gives, and changes nothing at runtime. It is
    inferred unless given explicitly. The method is not checked against an explicit one - keep
    both in step, and cover the calls with a typing test.
    """

    __slots__ = (
        "_class_cache",
        "_method",
        "_name",
        "_owner",
        "_owner_method",
    )

    @overload
    def __init__[Subject: State, **Arguments, Result](
        self: statemethod[Callable[Arguments, Result]],
        method: Callable[Concatenate[Subject, Arguments], Result],
    ) -> None: ...

    # for an explicit `Signature` - without one it is an `object`, which refuses to be called
    @overload
    def __init__(
        self,
        method: Callable[..., object],
    ) -> None: ...

    def __init__(
        self,
        method: Callable[..., object],
    ) -> None:
        self._name: str | None = None
        self._method: Callable[..., object] = method
        self._class_cache: MutableMapping[type[State], Signature] = {}
        # the class it is defined in, and what is called through it - the common access,
        # answered without the lookup the classes inheriting it need
        self._owner: type[State] | None = None
        self._owner_method: Signature | None = None

    def _bind_class_method(
        self,
        owner: type[State],
    ) -> Signature:
        assert issubclass(owner, State)  # nosec: B101

        method: Callable[..., object] = self._method
        resolve = ContextState.state  # looked up once, not in each call

        def class_method(
            *args: object,
            **kwargs: object,
        ) -> object:
            return method(resolve(owner), *args, **kwargs)

        update_wrapper(class_method, self._method)
        if iscoroutinefunction(self._method):
            # the closure returns the coroutine of the method, keep it recognizable as one
            markcoroutinefunction(class_method)

        # `Signature` is what the method is called with, which only its declaration tells
        return class_method  # ty: ignore[invalid-explicit-return]

    def __set_name__(
        self,
        owner: type[State],
        name: str,
    ) -> None:
        self._name = name
        self._owner = owner
        self._owner_method = self._class_cache[owner] = self._bind_class_method(owner)

    def __get__(
        self,
        obj: State | None,
        owner: type[State] | None = None,
    ) -> Signature:
        if obj is not None:
            # Instance access
            # typed by the declaration, as the class access is
            return MethodType(self._method, obj)  # ty: ignore[invalid-explicit-return]

        if owner is self._owner and self._owner_method is not None:
            return self._owner_method

        assert owner is not None  # nosec: B101

        # Class access: resolve instance from current ctx
        cached: Signature | None = self._class_cache.get(owner)
        if cached is not None:
            return cached

        # Bind classmethod and cache
        class_method: Signature = self._bind_class_method(owner)
        self._class_cache[owner] = class_method
        return class_method
