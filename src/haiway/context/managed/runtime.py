from collections.abc import AsyncGenerator
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from logging import Logger
from math import isfinite
from types import TracebackType
from typing import Literal, final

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
# the Starlette integration only, through ``managed_tasks_block``
OPENING: _Opening = _Opening()


@asynccontextmanager
async def managed_tasks_block(
    runtime: TaskRuntime,
    /,
    *,
    observability: Observability | None,
) -> AsyncGenerator[ManagedTasks]:
    async with runtime.opening(OPENING, observability) as tasks:
        # bound for the body, and restored first on exit
        with tasks.binding():
            yield tasks


@final
class TaskRuntime:
    """
    The block in which managed tasks are spawned and run.

    The block owns scheduling, the queue, concurrency, retries, time limits, attempt
    scopes, telemetry links, close and the handle API. The task store holds the tasks
    and lists the registered tasks the block spawns and runs: an ``InMemoryTaskStore``,
    a ``PostgresTaskStore`` or any other implementing ``TaskStore``. Every block opening
    one store is a worker of one shared queue, claiming any due task whose registered
    name the store lists.

    Constructing a runtime only checks its settings. Entering it with ``async with``
    takes the root snapshot, opens the task store, binds the ``ManagedTasks`` of the
    block for the body and yields it. Leaving the block restores the
    context and closes it: running attempts get the grace period, the rest are
    cancelled and released to the store. An integration may enter it instead:
    ``ServerContext(tasks=...)`` of the Starlette integration opens it in its lifespan.
    A runtime object is entered once.

    Entering the block starts executing stored tasks: the due tasks of the store
    whose registered names the store lists start running at once, concurrently with
    the body and without any spawn. A task can therefore start before the first
    statement of the body. The body does not wait for them.

    The root snapshot holds the ``State`` instances and the presets registry current
    when the block is entered, and never changes afterwards: state merged or presets
    entered in the body do not reach tasks. Every task shares the instances of the
    snapshot, so a snapshot holding a single connection, for example a
    ``PostgresConnection``, hands that one connection to every task at once, which
    most connections do not support. The block ends every attempt before it returns,
    so the state taken from the scopes and disposables around it stays usable for
    every attempt - this holds only when the block is exited before them, as nesting
    ``async with`` blocks ensures.

    A block entered inside another block, or inside a task, is a separate block with
    its own tasks, which have its ``ManagedTasks`` as their owner. Everything is served
    on the event loop the block was entered on.

    Without ``concurrency_limit``, every attempt starts as soon as it is due: the first
    block to claim from a shared store takes every due task, so a limit is recommended
    for blocks sharing a store, and for any application which spawns without bound.

    Parameters
    ----------
    store : TaskStore
        Where the tasks are kept. The block spawns and runs the registered tasks the
        store lists, and never claims a stored task of any other registered name.
    retry : TaskRetryPolicy, default=TaskRetryPolicy(delays=(1.0, 5.0))
        The retry policy of a task whose registered task gives none. The default allows
        3 attempts in all, retried after 1 and 5 seconds. ``TaskRetryPolicy()`` allows
        no retry.
    grace_period : float, default=0.0
        Seconds for which a close lets running attempts finish before cancelling the
        rest, finite and at least 0. The default cancels them at once. A ``record`` of
        the store failing when a close begins is retried only until the grace period
        has elapsed from the close, so with the default grace period it is abandoned at
        once, and the task, still running in the store, is recovered as interrupted
        once its lease expires.
    concurrency_limit : int | None, default=None
        The largest number of attempts this block runs at the same time, at least 1.
        Due tasks beyond it wait in the store as queued, in the order they became due.
        Unlimited when absent.
    observability : Observability | Logger | None, default=None
        The backend recording every task and the block itself. A ``Logger`` is wrapped
        in a ``LoggerObservability``. When absent, the backend of the integration which
        enters the block, or a ``LoggerObservability`` created when it is entered with
        ``async with``.
    unsupported : Literal["leave", "fail"], default="leave"
        What the block does with a due stored task whose registered name its store does
        not list. With ``"leave"`` it never claims it and the task stays as it is. With
        ``"fail"`` every claim round of the block, while it is open, also finishes
        every due ``queued`` or ``retry_pending`` task of an unlisted name as failed
        with ``TaskUnsupported``, never retried, and logs one ERROR record for each in
        the block scope. A cancel requested before still wins, and no ``running`` task
        is taken, expired lease or not.

    Raises
    ------
    ValueError
        When ``grace_period`` is not finite or is below 0, ``concurrency_limit`` is
        below 1, or ``unsupported`` is neither ``"leave"`` nor ``"fail"``.

    Warnings
    --------
    With ``unsupported="fail"``, a block fails every due stored task of a name its store
    does not list, also one which another block on the same database lists and would
    run. Blocks of different applications or worker kinds sharing one database fail
    each other's tasks; during a rolling deploy, older replicas fail tasks of names only
    newer ones list; a store listing no tasks fails every due task; and tasks of a
    renamed function are failed, as the registered name is the name of the function
    unless given.

    Examples
    --------
    >>> @managed_task(name="build_report")
    ... async def build_report(request: Request) -> Report: ...
    >>>
    >>> async with ctx.scope("app"):
    ...     store = InMemoryTaskStore(tasks=(build_report,))
    ...     async with TaskRuntime(store=store, concurrency_limit=8):
    ...         task = await ManagedTasks.spawn(build_report(Request()))
    ...         outcome = await task.outcome()
    """

    __slots__ = (
        "_block",
        "_concurrency_limit",
        "_entered",
        "_grace_period",
        "_observability",
        "_retry",
        "_store",
        "_unsupported",
    )

    def __init__(
        self,
        *,
        store: TaskStore,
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

        self._store: TaskStore
        object.__setattr__(self, "_store", store)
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
        self._block: AbstractAsyncContextManager[ManagedTasks] | None
        object.__setattr__(self, "_block", None)

    async def __aenter__(self) -> ManagedTasks:
        """
        Enter the block.

        Returns
        -------
        ManagedTasks
            The ``ManagedTasks`` of the block, also bound for the body.

        Raises
        ------
        RuntimeError
            When the runtime object was entered before.
        Exception
            Whatever opening the store raised, leaving nothing entered.
        """
        block: AbstractAsyncContextManager[ManagedTasks] = managed_tasks_block(
            self,
            observability=None,
        )
        tasks: ManagedTasks = await block.__aenter__()
        object.__setattr__(self, "_block", block)
        return tasks

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> bool | None:
        """
        Leave the block, closing it and restoring the context.

        Parameters
        ----------
        exc_type : type[BaseException] | None
            The type of the exception leaving the body, if any.
        exc_val : BaseException | None
            The exception leaving the body, if any.
        exc_tb : TracebackType | None
            The traceback of that exception, if any.

        Returns
        -------
        bool | None
            What the block returns, never suppressing the exception of the body.
        """
        block: AbstractAsyncContextManager[ManagedTasks] | None = self._block
        assert block is not None, "TaskRuntime is exited without being entered"  # nosec: B101
        object.__setattr__(self, "_block", None)
        return await block.__aexit__(exc_type, exc_val, exc_tb)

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
            tasks=self._store.tasks,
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
