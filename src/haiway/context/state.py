from collections.abc import Collection, Iterable, Mapping
from contextvars import Context, ContextVar, Token
from types import TracebackType
from typing import ClassVar, Self, final

from haiway.attributes import State
from haiway.context.types import ContextMissing, ContextStateMissing

__all__ = ("ContextState",)


@final
class ContextState:
    @classmethod
    def snapshot(cls) -> Collection[State]:
        current: Self | None = cls._context.get(None)
        if current is None:
            return ()  # return empty as default

        return tuple(current._state.values())  # noqa: SLF001

    @classmethod
    def installing(
        cls,
        context: Context,
        state: Iterable[State | None],
        /,
    ) -> None:
        # sets exactly the given state, ignoring the state current here, as the root
        # of a context built apart from the current one
        context.run(cls._context.set, cls(state=state))

    @classmethod
    def contains[StateType: State](
        cls,
        state: type[StateType],
        /,
    ) -> bool:
        current: Self | None = cls._context.get(None)
        if current is None:
            return False  # no context no state

        return state in current._state  # noqa: SLF001

    @classmethod
    def state[StateType: State](
        cls,
        state: type[StateType],
        /,
        default: StateType | None = None,
    ) -> StateType:
        current: Self | None = cls._context.get(None)
        if current is None:
            if default is not None:
                return default  # do not store default

            else:
                raise ContextMissing("ContextState requested but not defined!") from None

        if state in current._state:  # noqa: SLF001
            # an instance is stored under its own type, which no type of a mapping tells
            return current._state[state]  # noqa: SLF001  # ty: ignore[invalid-explicit-return]

        if default is not None:
            return default  # do not store default

        initialized: StateType
        try:
            initialized = state()

        except Exception as exc:
            raise ContextStateMissing(
                f"{state.__qualname__} is not defined in current scope"
                " and failed to provide a default value"
            ) from exc

        # concurrent first accesses may both create one, the first stored wins
        return current._state.setdefault(state, initialized)  # noqa: SLF001  # ty: ignore[invalid-explicit-return] - as above

    @classmethod
    def updating(
        cls,
        state: Iterable[State | None],
        /,
    ) -> Self:
        """Create a new context by merging the current state with provided values.

        Parameters
        ----------
        state:
            Iterable of states to merge. ``None`` entries are ignored. Later items
            override earlier items by their concrete ``type``.

        Returns
        -------
        Self
            A new context instance. When a current context exists, this method
            allocates a copy via ``object.__new__(cls)`` and merges into
            ``updated._state`` from the current state and the resolved input. When
            no current context exists, it creates a new root by delegating to
            ``cls(state=state)``.

        Raises
        ------
        ContextMissing
            If ``cls(state=state)`` fails due to missing required state in the
            constructor. Any such exception is propagated from that creation path.
        """
        # read without raising - a root scope has no state around it to update
        current: Self | None = cls._context.get(None)
        if current is None:  # create root scope when missing
            return cls(state=state)

        resolved: Mapping[type[State], State] = {
            type(element): element for element in state if element is not None
        }
        updated: Self = object.__new__(cls)  # always provide a copy
        updated._state = current._state.copy()  # noqa: SLF001
        updated._state.update(resolved)
        updated._token = None
        return updated

    @final
    class Updating:
        # merges into the state current when entered, not when created - as a scope does
        __slots__ = (
            "_state",
            "_token",
        )

        def __init__(
            self,
            state: Iterable[State | None],
        ) -> None:
            self._state: Iterable[State | None] = state
            self._token: Token[ContextState] | None = None

        def __enter__(self) -> None:
            assert self._token is None, "Context reentrance is not allowed"  # nosec: B101
            self._token = ContextState._context.set(ContextState.updating(self._state))

        def __exit__(
            self,
            exc_type: type[BaseException] | None,
            exc_val: BaseException | None,
            exc_tb: TracebackType | None,
        ) -> None:
            assert self._token is not None, "Unbalanced context enter/exit"  # nosec: B101
            ContextState._context.reset(self._token)
            self._token = None

    _context: ClassVar[ContextVar[Self]] = ContextVar("ContextState")
    __slots__ = (
        "_state",
        "_token",
    )

    def __init__(
        self,
        state: Iterable[State | None],
    ) -> None:
        self._state: dict[type[State], State] = {
            type(element): element for element in state if element is not None
        }
        self._token: Token[ContextState] | None = None

    def __enter__(self) -> None:
        assert self._token is None, "Context reentrance is not allowed"  # nosec: B101
        self._token = ContextState._context.set(self)

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        assert self._token is not None, "Unbalanced context enter/exit"  # nosec: B101
        ContextState._context.reset(self._token)
        self._token = None
