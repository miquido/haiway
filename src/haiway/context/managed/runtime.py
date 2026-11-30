from collections.abc import AsyncGenerator, Iterable, Mapping
from contextlib import asynccontextmanager
from logging import Logger
from math import isfinite
from typing import Literal, Never, final

from haiway.attributes import State
from haiway.context.managed.memory import InMemoryTaskStore
from haiway.context.managed.registration import RegisteredTask, registered_tasks_by_name
from haiway.context.managed.root import TaskRoot, take_root_snapshot
from haiway.context.managed.session import RuntimeSession
from haiway.context.managed.state import ManagedTasks
from haiway.context.managed.store import TaskStore
from haiway.context.managed.types import TaskRetryPolicy
from haiway.context.observability import LoggerObservability, Observability
from haiway.types.frozen import refuse_assignment, refuse_deletion, same_copy, same_deepcopy

__all__ = ("TaskRuntime",)


@final
class _Opening:
    __slots__ = ()


# the token of the block which enters a runtime, left out of ``__all__`` and imported by
# ``block.py`` only
OPENING: _Opening = _Opening()


@final
class TaskRuntime:
    """
    The settings of managed tasks kept for a block entered later.

    ``ctx.managed_tasks`` takes these settings directly. ``TaskRuntime`` holds them for
    an integration which enters the block itself, ``ServerContext(tasks=...)`` of the
    Starlette integration, which opens it in its lifespan. The parameters are the ones of
    ``ctx.managed_tasks`` and mean the same, except that a runtime given no
    ``observability`` records through the backend of the integration.

    A runtime object is entered once.

    Parameters
    ----------
    store : TaskStore | None, default=None
        Where the tasks are kept. A new ``InMemoryTaskStore`` when absent.
    tasks : Iterable[RegisteredTask[Never, State | None]], default=()
        The registered tasks the block spawns and runs.
    retry : TaskRetryPolicy, default=TaskRetryPolicy(delays=(1.0, 5.0))
        The retry policy of a task whose registered task gives none.
    grace_period : float, default=0.0
        Seconds for which a close lets running attempts finish before cancelling the
        rest, finite and at least 0.
    concurrency_limit : int | None, default=None
        The largest number of attempts the block runs at the same time, at least 1.
        Unlimited when absent.
    observability : Observability | Logger | None, default=None
        The backend recording every task and the block itself. A ``Logger`` is wrapped
        in a ``LoggerObservability``. When absent, the backend of the integration.
    unsupported : Literal["leave", "fail"], default="leave"
        What the block does with a due stored task whose registered name it does not
        list, as described for ``ctx.managed_tasks``.

    Raises
    ------
    ValueError
        When ``grace_period`` is not finite or is below 0, ``concurrency_limit`` is below
        1, ``tasks`` holds two tasks of one registered name, or ``unsupported`` is neither
        ``"leave"`` nor ``"fail"``.
    """

    __slots__ = (
        "_concurrency_limit",
        "_entered",
        "_grace_period",
        "_observability",
        "_retry",
        "_store",
        "_tasks",
        "_unsupported",
    )

    def __init__(
        self,
        *,
        store: TaskStore | None = None,
        tasks: Iterable[RegisteredTask[Never, State | None]] = (),
        retry: TaskRetryPolicy = TaskRetryPolicy(delays=(1.0, 5.0)),  # noqa: B008
        grace_period: float = 0.0,
        concurrency_limit: int | None = None,
        observability: Observability | Logger | None = None,
        unsupported: Literal["leave", "fail"] = "leave",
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

        self._tasks: Mapping[str, RegisteredTask[Never, State | None]]
        object.__setattr__(self, "_tasks", registered_tasks_by_name(tasks))
        self._store: TaskStore
        object.__setattr__(self, "_store", store if store is not None else InMemoryTaskStore())
        self._retry: TaskRetryPolicy
        object.__setattr__(self, "_retry", retry)
        self._grace_period: float
        object.__setattr__(self, "_grace_period", float(grace_period))
        self._concurrency_limit: int | None
        object.__setattr__(self, "_concurrency_limit", concurrency_limit)
        self._observability: Observability | Logger | None
        object.__setattr__(self, "_observability", observability)
        self._unsupported: Literal["leave", "fail"]
        object.__setattr__(self, "_unsupported", unsupported)
        self._entered: bool
        object.__setattr__(self, "_entered", False)

    @asynccontextmanager
    async def opening(
        self,
        opening: _Opening,
        observability: Observability | None,
        /,
    ) -> AsyncGenerator[ManagedTasks]:
        """
        Open the runtime, for the managed tasks block only.

        Public in name since pyright forbids private access across modules, guarded by a
        token only the block holds: anything else gets ``TypeError``.

        Parameters
        ----------
        opening : _Opening
            The token of the managed tasks block.
        observability : Observability | None
            The backend recording the runtime, when it is given one.

        Returns
        -------
        AsyncGenerator[ManagedTasks]
            Takes the root snapshot, once, before the runtime opens, opens the store session
            and starts the first claim round, so the due tasks the runtime lists start running
            at once. Yields the ``ManagedTasks`` of the runtime and closes it on exit.

        Raises
        ------
        TypeError
            When the token is not the one of the managed tasks block.
        RuntimeError
            When the runtime object was entered before.
        """
        if opening is not OPENING:
            raise TypeError("TaskRuntime is entered by the managed tasks block")

        root: TaskRoot = take_root_snapshot()
        if self._entered:
            raise RuntimeError("TaskRuntime was entered before, a runtime is entered once")

        object.__setattr__(self, "_entered", True)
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

        session: RuntimeSession = RuntimeSession(
            store=self._store,
            tasks=self._tasks,
            retry=self._retry,
            grace_period=self._grace_period,
            concurrency_limit=self._concurrency_limit,
            backend=backend,
            root=root,
            unsupported=self._unsupported,
        )
        async with session.running() as tasks:
            yield tasks

    __setattr__ = refuse_assignment
    __delattr__ = refuse_deletion
    __copy__ = same_copy
    __deepcopy__ = same_deepcopy
