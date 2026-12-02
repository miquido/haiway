from collections.abc import AsyncGenerator
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from logging import Logger
from math import isfinite
from types import TracebackType
from typing import final

from haiway.context.managed.binding import SessionBinding
from haiway.context.managed.root import TaskRoot, take_root_snapshot
from haiway.context.managed.session import RuntimeSession
from haiway.context.managed.store import TaskStore
from haiway.context.managed.types import TaskUnsupportedPolicy
from haiway.context.observability import LoggerObservability, Observability

__all__ = ("TaskRuntime",)


@final
class TaskRuntime:
    # the block of ``ManagedTasks.scope``, also opened by the Starlette integration through
    # ``opening``, which leaves binding the session to the integration
    __slots__ = (
        "_block",
        "_concurrency_limit",
        "_entered",
        "_grace_period",
        "_observability",
        "_store",
        "_unsupported",
    )

    def __init__(
        self,
        *,
        store: TaskStore,
        grace_period: float,
        concurrency_limit: int | None,
        observability: Observability | Logger | None,
        unsupported: TaskUnsupportedPolicy,
    ) -> None:
        if isinstance(grace_period, bool) or not isfinite(grace_period) or grace_period < 0:
            raise ValueError(
                f"Managed tasks grace_period has to be finite and at least 0: {grace_period}"
            )

        if concurrency_limit is not None and (
            isinstance(concurrency_limit, bool) or concurrency_limit < 1
        ):
            raise ValueError(
                f"Managed tasks concurrency_limit has to be an integer of at least 1: "
                f"{concurrency_limit}"
            )

        if unsupported not in ("leave", "fail"):
            raise ValueError(
                f"Managed tasks unsupported has to be 'leave' or 'fail': {unsupported!r}"
            )

        self._store: TaskStore = store
        self._grace_period: float = float(grace_period)
        self._concurrency_limit: int | None = concurrency_limit
        self._observability: Observability | Logger | None = observability
        self._unsupported: TaskUnsupportedPolicy = unsupported
        self._entered: bool = False
        self._block: AbstractAsyncContextManager[None] | None = None

    async def __aenter__(self) -> None:
        block: AbstractAsyncContextManager[None] = self._bound()
        await block.__aenter__()
        self._block = block

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> bool | None:
        block: AbstractAsyncContextManager[None] | None = self._block
        assert block is not None, "ManagedTasks scope is exited without being entered"  # nosec: B101
        self._block = None
        return await block.__aexit__(exc_type, exc_val, exc_tb)

    @asynccontextmanager
    async def _bound(self) -> AsyncGenerator[None]:
        async with self.opening(None) as session:
            # bound for the body, and restored first on exit
            with SessionBinding(session):
                yield

    @asynccontextmanager
    async def opening(
        self,
        observability: Observability | None,
        /,
    ) -> AsyncGenerator[RuntimeSession]:
        # the root snapshot is taken once, before the store opens
        root: TaskRoot = take_root_snapshot()
        if self._entered:
            raise RuntimeError("ManagedTasks scope was entered before, a scope is entered once")

        self._entered = True
        backend: Observability
        match self._observability:
            case None:
                backend = (
                    observability
                    if observability is not None
                    else LoggerObservability(debug_context=False)
                )

            case Logger() as logger:
                backend = LoggerObservability(logger, debug_context=False)

            case configured:
                backend = configured

        async with RuntimeSession.running(
            store=self._store,
            grace_period=self._grace_period,
            concurrency_limit=self._concurrency_limit,
            backend=backend,
            root=root,
            unsupported=self._unsupported,
        ) as session:
            yield session
