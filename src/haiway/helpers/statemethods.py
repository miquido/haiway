from collections.abc import Callable, MutableMapping
from functools import update_wrapper
from inspect import iscoroutinefunction, markcoroutinefunction
from types import MethodType
from typing import TYPE_CHECKING, Any, Concatenate, override

from haiway.attributes import State
from haiway.context.state import ContextState

__all__ = (
    "signedstatemethod",
    "statemethod",
)


class statemethod[Subject: State, **Arguments, Result]:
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
    """

    __slots__ = (
        "_class_cache",
        "_method",
        "_name",
        "_owner",
        "_owner_method",
    )

    def __init__(
        self,
        method: Callable[Concatenate[Subject, Arguments], Result],
    ) -> None:
        self._name: str | None = None
        self._method: Callable[Concatenate[Subject, Arguments], Result] = method
        self._class_cache: MutableMapping[type[State], Callable[Arguments, Result]] = {}
        # the class it is defined in, and what is called through it - the common access,
        # answered without the lookup the classes inheriting it need
        self._owner: type[Any] | None = None
        self._owner_method: Callable[Arguments, Result] | None = None

    def _bind_class_method(
        self,
        owner: type[Subject],
    ) -> Callable[Arguments, Result]:
        assert issubclass(owner, State)  # nosec: B101

        method: Callable[Concatenate[Subject, Arguments], Result] = self._method
        # a generic method given to a precise callable is what ty can't prove a subtype
        resolve: Callable[[type[Subject]], Subject] = ContextState.state  # ty: ignore[unsound-assignment]

        def class_method(
            *args: Arguments.args,
            **kwargs: Arguments.kwargs,
        ) -> Result:
            return method(resolve(owner), *args, **kwargs)

        update_wrapper(class_method, self._method)
        if iscoroutinefunction(self._method):
            # the closure returns the coroutine of the method, keep it recognizable as one
            markcoroutinefunction(class_method)

        return class_method

    def __set_name__(
        self,
        owner: type[Any],
        name: str,
    ) -> None:
        self._name = name
        self._owner = owner
        self._owner_method = self._class_cache[owner] = self._bind_class_method(owner)

    def __get__(
        self,
        obj: Subject | None,
        owner: type[Subject] | None = None,
    ) -> Callable[Arguments, Result]:
        if obj is not None:
            # Instance access
            bound: Callable[Arguments, Result] = MethodType(self._method, obj)
            return bound

        if owner is self._owner and self._owner_method is not None:
            return self._owner_method

        assert owner is not None  # nosec: B101

        # Class access: resolve instance from current ctx
        cached: Callable[Arguments, Result] | None = self._class_cache.get(owner)
        if cached is not None:
            return cached

        # Bind classmethod and cache
        class_method = self._bind_class_method(owner)
        self._class_cache[owner] = class_method
        return class_method


class signedstatemethod[Signature](statemethod[Any, ..., Any]):
    """
    A ``statemethod`` whose calls are typed by an explicit protocol.

    ``statemethod`` keeps the parameters and the result of the method it wraps, except
    for a method with type parameters of its own or with overloads - a type checker can't
    carry those through a decorator. ``Signature`` declares them instead: a protocol with
    ``__call__`` written as the method is called, without the state. At runtime it is a
    ``statemethod``.

    The method is not checked against the protocol - keep both in step, and cover the
    calls with a typing test.

    >>> class Loading(Protocol):
    ...     async def __call__[Loaded: State](self, state: type[Loaded], /) -> Loaded | None: ...
    >>>
    >>> class Repository(State):
    ...     @signedstatemethod[Loading]
    ...     async def load[Loaded: State](self, state: type[Loaded], /) -> Loaded | None: ...
    """

    __slots__ = ()

    if TYPE_CHECKING:
        # the protocol stands for the callable `statemethod` gives
        @override
        def __get__(  # ty: ignore[incompatible-method-override]
            self,
            obj: State | None,
            owner: type[State] | None = None,
        ) -> Signature: ...
