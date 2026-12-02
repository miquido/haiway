from contextlib import AbstractAsyncContextManager
from logging import Logger
from typing import TYPE_CHECKING, Final, final
from uuid import UUID

from haiway.attributes import State
from haiway.context.managed.binding import current_session
from haiway.context.managed.handle import ManagedTask
from haiway.context.managed.listing import TaskFilter, TaskSummary
from haiway.context.managed.registration import RegisteredTask
from haiway.context.managed.runtime import TaskRuntime
from haiway.context.managed.store import TaskStore
from haiway.context.managed.types import TaskUnsupportedPolicy, require_time_limit
from haiway.context.observability import (
    ContextObservability,
    Observability,
    ObservabilityLevel,
    ObservabilityLink,
)
from haiway.context.types import ContextMissing
from haiway.utils.pagination import Paginated, Pagination

if TYPE_CHECKING:
    from haiway.context.managed.session import RuntimeSession

__all__ = ("ManagedTasks",)


# every task, the default of a listing
_ANY_TASK: Final[TaskFilter] = TaskFilter()


@final
class ManagedTasks:
    """
    Managed tasks: work which outlives the scope that spawned it.

    ``ManagedTasks.scope`` opens a runtime over a task store for the body of an
    ``async with`` block. The class methods act on the runtime of the current context:
    the block body, every task it runs and, with the Starlette integration, every request
    scope. Where there is none they raise ``ManagedTasksMissing``. The runtime is
    propagated through a context variable of its own, it is not part of the state of a
    context.
    """

    __slots__ = ()

    def __init__(self) -> None:
        raise TypeError("ManagedTasks is not instantiated, use its class methods")

    @classmethod
    def scope(
        cls,
        *,
        store: TaskStore,
        grace_period: float = 0.0,
        concurrency_limit: int | None = None,
        observability: Observability | Logger | None = None,
        unsupported: TaskUnsupportedPolicy = "leave",
    ) -> AbstractAsyncContextManager[None]:
        """
        Open a managed tasks runtime for the body of an ``async with`` block.

        The block owns scheduling, the queue, concurrency, retries, time limits, attempt
        scopes, telemetry links, close and the handle API. The task store holds the tasks
        and lists the registered tasks the block spawns and runs: an ``InMemoryTaskStore``,
        a ``PostgresTaskStore`` or any other implementing ``TaskStore``. Every block opening
        one store is a worker of one shared queue, claiming any due task whose registered
        name the store lists.

        Calling it only checks the settings. Entering the returned block takes the root
        snapshot, opens the task store and binds the runtime for the body, so the class
        methods of ``ManagedTasks`` act on it. Leaving the block restores the context and
        closes the runtime: running attempts get the grace period, the rest are cancelled
        and released to the store. An integration may enter it instead:
        ``ServerContext(tasks=ManagedTasks.scope(...))`` of the Starlette integration opens it
        in its lifespan. A returned block is entered once.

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
        its own tasks, which belong to its runtime. Everything is served
        on the event loop the block was entered on.

        Without ``concurrency_limit``, every attempt starts as soon as it is due: the first
        block to claim from a shared store takes every due task, so a limit is recommended
        for blocks sharing a store, and for any application which spawns without bound.

        Parameters
        ----------
        store : TaskStore
            Where the tasks are kept. The block spawns and runs the registered tasks the
            store lists, and never claims a stored task of any other registered name.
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
        unsupported : TaskUnsupportedPolicy, default="leave"
            What the block does with a due stored task whose registered name its store does
            not list. With ``"leave"`` it never claims it and the task stays as it is. With
            ``"fail"`` every claim round of the block, while it is open, also finishes
            every due ``queued`` or ``retry_pending`` task of an unlisted name as failed
            with ``TaskUnsupported``, never retried, and logs one ERROR record for each in
            the block scope. A cancel requested before still wins, and no ``running`` task
            is taken, expired lease or not.

        Returns
        -------
        AbstractAsyncContextManager[None]
            The block, entered once with ``async with``. Entering raises ``RuntimeError``
            when it was entered before, and whatever opening the store raised, leaving
            nothing entered.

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
        >>> @managed_task
        ... async def build_report(request: Request) -> Report: ...
        >>>
        >>> async with ctx.scope("app"):
        ...     store = InMemoryTaskStore(tasks=(build_report,))
        ...     async with ManagedTasks.scope(store=store, concurrency_limit=8):
        ...         task = await ManagedTasks.spawn(build_report, Request())
        ...         outcome = await task.outcome()
        """
        return TaskRuntime(
            store=store,
            grace_period=grace_period,
            concurrency_limit=concurrency_limit,
            observability=observability,
            unsupported=unsupported,
        )

    @classmethod
    async def spawn[Argument: State, Result: State | None](
        cls,
        task: RegisteredTask[Argument, Result],
        argument: Argument,
        /,
        *,
        time_limit: float | None = None,
    ) -> ManagedTask[Result]:
        """
        Spawn a registered task out of the current scope.

        The task is stored before this returns, and it is tied to no scope: the exit of the
        spawning scope neither waits for it, cancels it, nor fails it. Every attempt runs
        in a context of its own, built from the root snapshot of the runtime, so nothing of
        the spawning scope reaches the task but its argument. The task is linked to the
        scope which spawned it, when there is one.

        The store records the task through its own connections: a task spawned inside an
        application transaction is stored at once, can start before that transaction
        commits and survives its rollback. Applications spawn after commit.

        Spawning is allowed while the disposables of a scope are prepared or disposed.

        Parameters
        ----------
        task : RegisteredTask[Argument, Result]
            The task registered with ``managed_task`` and listed by the store of the runtime.
        argument : Argument
            The argument of the task, stored as JSON: encoded with ``to_json`` and decoded
            back to check it before anything is stored.
        time_limit : float | None, default=None
            Seconds each attempt may run, counted from the claim of the attempt. Exceeding
            it fails the attempt, which the retry settings of the task may retry. Unlimited when
            absent.

        Returns
        -------
        ManagedTask[Result]
            The handle of the stored task.

        Raises
        ------
        ManagedTasksMissing
            When the context holds no ``ManagedTasks``, also outside any scope.
        TypeError
            When ``argument`` is not an instance of the parameter's class. Nothing is stored.
        ValueError
            When ``time_limit`` is not a finite number above 0, when the name of the task is
            not listed by the store of the runtime, when another task is listed under its
            name, or when ``argument`` fails to encode or to decode back. Nothing is stored.
        RuntimeError
            When the runtime is closing or closed, or on another event loop than the one
            the block was entered on.
        """
        session: RuntimeSession = current_session()
        if time_limit is not None:
            require_time_limit(time_limit, name="time_limit", owner="spawn")

        origin: ObservabilityLink | None
        try:
            origin = ObservabilityLink.current()

        except ContextMissing:
            origin = None  # spawned outside of any scope

        spawned: ManagedTask[Result] = await session.spawn(
            task,
            argument,
            time_limit=time_limit,
            origin=origin,
        )
        if origin is not None:
            ContextObservability.record_log(
                ObservabilityLevel.DEBUG,
                "Managed task %s spawned: %s",
                (
                    spawned.name,
                    spawned.identifier,
                ),
                exception=None,
            )

        return spawned

    @classmethod
    async def task(
        cls,
        identifier: UUID,
        /,
    ) -> ManagedTask[State | None] | None:
        """
        Look a task up by its identifier.

        The handle is returned whether or not the runtime lists the registered name of the
        task. For a task of an unlisted name, its status works, and its outcome raises
        ``ValueError``.

        Parameters
        ----------
        identifier : UUID
            The identifier of the task.

        Returns
        -------
        ManagedTask[State | None] | None
            The handle while the store holds the task, ``None`` otherwise.

        Raises
        ------
        ManagedTasksMissing
            When the context holds no ``ManagedTasks``, also outside any scope.
        RuntimeError
            When the runtime is closed, or on another event loop than the one the block
            was entered on.
        """
        return await current_session().lookup(identifier)

    @classmethod
    async def tasks(
        cls,
        pagination: Pagination,
        /,
        *,
        matching: TaskFilter = _ANY_TASK,
    ) -> Paginated[TaskSummary]:
        """
        List the stored tasks, oldest first, a page at a time.

        Tasks are listed by creation time and then by identifier, whether or not the
        runtime lists their registered names. Each is described by a ``TaskSummary``: its
        identifier, registered name, status, number of counted attempts and creation time,
        and the finish time when finished, never its argument, result or failure. The
        creation and finish times are the clock of the store, which with a database store is
        the clock of the database server.

        A page holds the first ``pagination.limit`` matching tasks after the position of its
        token, or from the start without one. The token of the returned pagination is given
        only for a full page, so a partial page ends a traversal and its ``has_next_page`` is
        ``False``, while a full last page leads to one empty page. Tokens are opaque: they
        are produced by this method and only passed back to it, also with another filter.
        A traversal returns every task which matches and is held from its start to its end
        once, a task created during it only when its creation time is after the position.

        Parameters
        ----------
        pagination : Pagination
            The page requested: ``limit`` from 1 to 1,000, ``token`` ``None`` for the first
            page or a token a listing returned, and no ``arguments``.
        matching : TaskFilter, default=TaskFilter()
            The conditions a listed task meets. Every task by default.

        Returns
        -------
        Paginated[TaskSummary]
            The page, with the ``pagination`` given and its token replaced.

        Raises
        ------
        ManagedTasksMissing
            When the context holds no ``ManagedTasks``, also outside any scope.
        ValueError
            When ``pagination.limit`` is not an integer from 1 to 1,000, ``pagination.token``
            is not a token of a listing, or ``pagination.arguments`` is not empty. No store
            operation is called.
        RuntimeError
            When the runtime is closed, or on another event loop than the one the block was
            entered on.
        """
        return await current_session().listing(pagination, matching=matching)
