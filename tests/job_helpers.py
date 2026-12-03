import asyncio
from collections.abc import AsyncGenerator, Awaitable, Callable, Generator, Mapping
from contextlib import asynccontextmanager, contextmanager
from typing import Any, final
from uuid import UUID

from haiway import Observability, ObservabilityLevel, State
from haiway.context import ContextIdentifier
from haiway.context.jobs import JobRequest, JobStore, JobStoreSession, registration


class Request(State):
    n: int = 0


class Output(State):
    n: int = 0


@final
class Record:
    def __init__(
        self,
        scope: ContextIdentifier,
        level: ObservabilityLevel,
        message: str,
        exception: BaseException | None,
    ) -> None:
        self.scope: ContextIdentifier = scope
        self.level: ObservabilityLevel = level
        self.message: str = message
        self.exception: BaseException | None = exception


@final
class Entered:
    def __init__(
        self,
        scope: ContextIdentifier,
        trace: UUID,
    ) -> None:
        self.scope: ContextIdentifier = scope
        self.trace: UUID = trace


@final
class Recording:
    """A backend recording every scope entered and every log made through it."""

    def __init__(self) -> None:
        self.records: list[Record] = []
        self.entered: list[Entered] = []
        self._traces: dict[UUID, UUID] = {}
        self.observability: Observability = Observability(
            trace_identifying=self._trace_identifying,
            log_recording=self._log_recording,
            event_recording=self._ignore,
            metric_recording=self._ignore,
            attributes_recording=self._ignore,
            scope_entering=self._scope_entering,
            scope_exiting=self._scope_exiting,
            trace_context_encoding=self._trace_context_encoding,
        )

    def _trace_identifying(self, scope: ContextIdentifier, /) -> UUID:
        return self._traces[scope.scope_id]

    def _log_recording(
        self,
        scope: ContextIdentifier,
        /,
        level: ObservabilityLevel,
        message: str,
        *args: Any,
        exception: BaseException | None,
    ) -> None:
        self.records.append(Record(scope, level, message % args if args else message, exception))

    def _ignore(self, scope: ContextIdentifier, /, level: ObservabilityLevel, *_: Any, **__: Any):
        pass

    def _scope_entering(
        self,
        scope: ContextIdentifier,
        /,
    ) -> str:
        trace: UUID = UUID(int=scope.scope_id.int ^ 0xFFFF)
        self._traces[scope.scope_id] = trace
        self.entered.append(Entered(scope, trace))
        return trace.hex

    def _scope_exiting(
        self,
        scope: ContextIdentifier,
        /,
        *,
        exception: BaseException | None,
    ) -> None:
        pass

    def _trace_context_encoding(self, scope: ContextIdentifier, /) -> Mapping[str, str]:
        return {}

    def messages(
        self,
        *,
        level: ObservabilityLevel | None = None,
        scope: str | None = None,
        containing: str | None = None,
    ) -> list[str]:
        return [
            record.message
            for record in self.records
            if (level is None or record.level == level)
            and (scope is None or record.scope.name == scope)
            and (containing is None or containing in record.message)
        ]

    def scopes(
        self,
        name: str,
    ) -> list[Entered]:
        return [entered for entered in self.entered if entered.scope.name == name]


async def wait_for(
    awaitable: Awaitable[Any],
    timeout: float = 2.0,
) -> Any:
    async with asyncio.timeout(timeout):
        return await awaitable


async def eventually(
    condition: Callable[[], bool],
    *,
    timeout: float = 2.0,
) -> None:
    deadline: float = asyncio.get_running_loop().time() + timeout
    while not condition():
        if asyncio.get_running_loop().time() > deadline:
            raise AssertionError("condition did not hold in time")

        await asyncio.sleep(0.005)


@contextmanager
def forgetting(*names: str) -> Generator[None]:
    """Hide jobs from the registry, so runtimes entered meanwhile do not know them."""
    with registration._REGISTRY.lock:  # pyright: ignore[reportPrivateUsage]
        hidden = {name: registration._REGISTRY.jobs.pop(name) for name in names}  # pyright: ignore[reportPrivateUsage]

    try:
        yield

    finally:
        with registration._REGISTRY.lock:  # pyright: ignore[reportPrivateUsage]
            registration._REGISTRY.jobs.update(hidden)  # pyright: ignore[reportPrivateUsage]


def expiring(store: JobStore, *claim_limits: float) -> JobStore:
    """
    A store which holds the claims for the given seconds, whatever the runtime asks.

    The first claim is held for the first limit, the second for the second and so on, every
    claim after the last limit is held for the last one.
    """
    claims: list[None] = []

    @asynccontextmanager
    async def opening() -> AsyncGenerator[JobStoreSession]:
        async with store.open() as session:

            async def claiming(runner: UUID, name: str, time_limit: float) -> JobRequest | None:
                request: JobRequest | None = await session.claiming(
                    runner=runner,
                    name=name,
                    time_limit=claim_limits[min(len(claims), len(claim_limits) - 1)],
                )
                if request is not None:
                    claims.append(None)

                return request

            yield JobStoreSession(
                recording=session.recording,
                claiming=claiming,
                releasing=session.releasing,
                querying=session.querying,
                result_fetching=session.result_fetching,
            )

    return JobStore(opening=opening)
