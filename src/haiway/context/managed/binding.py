from contextvars import Context, ContextVar, Token
from types import TracebackType
from typing import TYPE_CHECKING, final

from haiway.context.types import ManagedTasksMissing

if TYPE_CHECKING:
    from haiway.context.managed.session import RuntimeSession

__all__ = (
    "SessionBinding",
    "current_session",
    "installing_session",
)

# the open runtime of the current context, propagated apart from the context state
_SESSION: ContextVar[RuntimeSession] = ContextVar("ManagedTasks")


@final
class SessionBinding:
    # holds its own token, so one session is bound by many tasks at once
    __slots__ = ("_session", "_token")

    def __init__(
        self,
        session: RuntimeSession,
        /,
    ) -> None:
        self._session: RuntimeSession = session
        self._token: Token[RuntimeSession] | None = None

    def __enter__(self) -> None:
        assert self._token is None, "Context reentrance is not allowed"  # nosec: B101
        self._token = _SESSION.set(self._session)

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        assert self._token is not None, "Unbalanced context enter/exit"  # nosec: B101
        _SESSION.reset(self._token)
        self._token = None


def installing_session(
    context: Context,
    session: RuntimeSession,
    /,
) -> None:
    # sets the session in a context built apart from the current one
    context.run(_SESSION.set, session)


def current_session() -> RuntimeSession:
    session: RuntimeSession | None = _SESSION.get(None)
    if session is None:
        raise ManagedTasksMissing("ManagedTasks is not defined in current context")

    return session
