from asyncio import CancelledError, Task, get_running_loop, wait
from collections.abc import AsyncGenerator, Callable, Collection, Coroutine
from contextlib import asynccontextmanager
from contextvars import Token
from typing import final, overload
from uuid import UUID

from haiway.attributes import State
from haiway.context.jobs.executor import JobsExecutor
from haiway.context.jobs.registration import JobFunction, JobsRegistry
from haiway.context.jobs.runtime import Job, JobsRuntime
from haiway.context.jobs.store import JobsStore
from haiway.context.jobs.types import JobStatus, JobSummary
from haiway.context.types import JobsMissing
from haiway.types import Missing
from haiway.utils.pagination import Paginated, Pagination

__all__ = ("Jobs",)


@final
class Jobs:
    """
    Durable jobs: registered functions run by a runtime claiming them from a job store.
    """

    @classmethod
    @asynccontextmanager
    async def scope(
        cls,
        *,
        store: JobsStore,
        concurrency_limit: int = 2,
    ) -> AsyncGenerator[None]:
        """
        Open the store and run the registered jobs for the duration of the scope.

        The runtime is bound to the context for the scope, making ``Jobs.spawn``,
        ``Jobs.handle`` and ``Jobs.query`` available. While the scope lasts it claims pending
        jobs of the registered names from the store and runs them, each in a context copied
        when the scope was entered. Each try runs in a ``ctx.scope`` of its own, named after
        the job, which logs its failure and holds the tasks the job spawns. On exit it stops
        claiming and cancels the running jobs at once, which are given back to the store with a
        ``JobReturn`` - not counted as a try and claimable at once by another runtime, also when
        a job ignores the cancellation and returns - waits for the claims in flight and the
        outcomes still being stored, and closes the store. A claim in flight when it stops is
        given back as well. The shutdown runs to its end even when the task is cancelled again
        meanwhile, and the cancellation is raised after it. No failure stops the runtime: an
        exception of any type raised by a job fails its try, and a claim or release the store
        fails is logged with the type of the exception, claiming goes on after a while.

        Parameters
        ----------
        store : JobsStore
            The job store to open for the scope.
        concurrency_limit : int, default=2
            Maximum number of jobs run at once. ``0`` makes the runtime spawn only: it never
            claims, so the jobs it spawns run in other runtimes sharing the store - a web
            process spawning for worker processes.

        Yields
        ------
        None
            Nothing: the runtime is bound to the context for the scope.

        """
        assert not isinstance(concurrency_limit, bool) and concurrency_limit >= 0  # nosec: B101

        async with store.open() as store_session:
            runtime: JobsRuntime = JobsRuntime(
                store=store_session,
                executor=JobsExecutor(
                    store=store_session,
                    concurrency_limit=concurrency_limit,
                ),
            )
            # keeping separate token for root
            token: Token[JobsRuntime] = JobsRuntime._context.set(runtime)  # pyright: ignore[reportPrivateUsage]
            try:
                await runtime._startup()  # pyright: ignore[reportPrivateUsage]
                yield

            finally:
                JobsRuntime._context.reset(token)  # pyright: ignore[reportPrivateUsage]
                shutdown: Task[None] = get_running_loop().create_task(
                    runtime._shutdown()  # pyright: ignore[reportPrivateUsage]
                )
                cancelled: bool = False
                while not shutdown.done():
                    try:
                        await wait((shutdown,))  # does not cancel the shutdown

                    except CancelledError:
                        cancelled = True  # waits for the shutdown to complete first

                shutdown.result()
                if cancelled:
                    raise CancelledError()

    @overload
    @classmethod
    def register[Argument: State, Result: State](
        cls,
        function: Callable[[Argument], Coroutine[None, None, Result]],
        /,
    ) -> JobFunction[Argument, Result]: ...

    @overload
    @classmethod
    def register[Argument: State, Result: State](
        cls,
        /,
        *,
        name: str | None = None,
        time_limit: float = 3600.0,
        retry_limit: int = 0,
        retry_delay: Callable[[int, Exception], float] | float | int | None = None,
        retry_catching: Callable[[Exception], bool] | type[Exception] = Exception,
    ) -> Callable[
        [Callable[[Argument], Coroutine[None, None, Result]]],
        JobFunction[Argument, Result],
    ]: ...

    @classmethod
    def register[Argument: State, Result: State](
        cls,
        function: Callable[[Argument], Coroutine[None, None, Result]] | None = None,
        /,
        *,
        name: str | None = None,
        time_limit: float = 3600.0,
        retry_limit: int = 0,
        retry_delay: Callable[[int, Exception], float] | float | int | None = None,
        retry_catching: Callable[[Exception], bool] | type[Exception] = Exception,
    ) -> (
        Callable[
            [Callable[[Argument], Coroutine[None, None, Result]]],
            JobFunction[Argument, Result],
        ]
        | JobFunction[Argument, Result]
    ):
        """
        Register a coroutine function as a job.

        Used bare (``@Jobs.register``) it registers the function with the defaults, or
        configured with keyword arguments (``@Jobs.register(name=..., retry_limit=...)``).

        The function takes exactly one positional parameter, annotated with a ``State``
        class, and returns an instance of a ``State`` class. Its argument and result are
        stored as JSON.

        The registered name is ``name``, or else the ``__name__`` of the function, read once
        when the decorator is applied - never its qualified name or a module path. Renaming
        the function therefore changes its registered name, so stored jobs of the old name
        are claimed by no runtime of the new code and wait for one which registers them. An
        explicit ``name`` keeps the identity stable across renames and moves.

        Every registered job is kept in a registry of the process, by its name. Registering
        a name which is taken raises ``ValueError``, the registry never replaces a job.

        Parameters
        ----------
        function : Callable[[Argument], Coroutine[None, None, Result]] | None, default=None
            The function to register, given when the decorator is used bare.
        name : str | None, default=None
            The registered name. When absent, the ``__name__`` of the function.
        time_limit : float, default=3600.0
            Seconds one try of the job may take. Each claim of the job gets the deadline
            ``time_limit`` after the claim, by the clock of the store, and the runtime cancels
            the try once ``time_limit`` passed. A try past it fails with ``TimeoutError``,
            also when the job turned its cancellation into another exception or returned
            anyway. Finite, above 0 and at most ``MAXIMUM_TIME_LIMIT``, 365 days
            (``31_536_000`` seconds).
        retry_limit : int, default=0
            Number of retries after the first try. A failed try which is retried gives the job
            back to the store, to be claimed again by any runtime - every try is a claim of
            its own. Claims which passed their deadline without a release, of a runtime which
            stopped or crashed or whose release the store failed, count as tries as well: a
            job claimed once its tries are used up fails with ``TimeoutError`` at once,
            without running. A try given back because the runtime stopped is not counted.
        retry_delay : Callable[[int, Exception], float] | float | int | None, default=None
            Seconds before a retry, as the ``delay`` of ``retry``: called with the number of
            the retry, ``1`` for the first, and the exception. The store counts them by its
            own clock. Finite, at least 0 and at most ``MAXIMUM_TIME_LIMIT``, 365 days. A number
            out of range raises ``ValueError`` at registration, a delay a callable returns out
            of range fails the job with ``ValueError``.
        retry_catching : Callable[[Exception], bool] | type[Exception], default=Exception
            Predicate or exception type deciding whether an exception is retried, as the
            ``catching`` of ``retry``. A try past its time limit is decided with a
            ``TimeoutError``. An argument which fails to decode and a cancellation are never
            retried.

        Returns
        -------
        Callable[[Callable[[Argument], Coroutine[None, None, Result]]], JobFunction]
        | JobFunction
            ``@Jobs.register`` returns the ``JobFunction``. ``@Jobs.register(...)`` returns
            the decorator returning it.

        Raises
        ------
        ValueError
            When ``time_limit`` is not finite, above 0 and at most ``MAXIMUM_TIME_LIMIT``,
            when a numeric ``retry_delay`` is not finite, at least 0 and at most
            ``MAXIMUM_TIME_LIMIT``, when ``retry_limit`` is negative, or when the name is
            registered already.
        """

        def register(
            function: Callable[[Argument], Coroutine[None, None, Result]],
            /,
        ) -> JobFunction[Argument, Result]:
            return JobsRegistry._registering(  # pyright: ignore[reportPrivateUsage]
                JobFunction(
                    function,
                    name=name,
                    time_limit=time_limit,
                    retry_limit=retry_limit,
                    retry_delay=retry_delay,
                    retry_catching=retry_catching,
                )
            )

        if function is None:
            return register

        else:
            return register(function)

    @staticmethod
    async def spawn[Argument: State, Result: State](
        job: JobFunction[Argument, Result],
        /,
        argument: Argument,
    ) -> Job[Result]:
        """
        Spawn a registered job out of the current scope.

        The job is stored before this returns, and it is tied to no scope: the exit of the
        spawning scope neither waits for it nor fails it. It runs in a context
        copied when the runtime was entered, so nothing of the spawning scope reaches the job
        but its argument and, when spawned inside a scope, its position: the scope of each try
        of the job starts a new trace linked to the spawning scope. Any runtime sharing the
        store which registered the job may run it.

        The store records the job through its own connections: a job spawned inside an
        application transaction is stored at once, can start before that transaction
        commits and survives its rollback. Applications spawn after commit.

        Parameters
        ----------
        job : JobFunction[Argument, Result]
            The job registered with ``Jobs.register``.
        argument : Argument
            The argument of the job, stored as its ``to_json`` text.

        Returns
        -------
        Job[Result]
            The handle of the stored job.

        Raises
        ------
        JobsMissing
            When used outside of any ``Jobs.scope``.
        ValidationError
            When the argument is refused by the annotation of the job's argument, its
            validators or verifiers. The argument is validated at spawn, so a State of
            a different class with the same shape is refused as well. Nothing is stored.
        JobContentRejected
            When the store cannot hold the argument as JSON, nothing is stored.
        """
        runtime: JobsRuntime | None = JobsRuntime._context.get(None)  # pyright: ignore[reportPrivateUsage]
        if runtime is None:
            raise JobsMissing("Jobs are not available outside of Jobs.scope")

        return await runtime.spawn(job, argument)

    @staticmethod
    async def handle(
        identifier: UUID,
        /,
    ) -> Job[State] | Missing:
        """
        Look up the handle of a stored job.

        Parameters
        ----------
        identifier : UUID
            The identifier of the job.

        Returns
        -------
        Job[State] | Missing
            The handle of the job whatever its status, ``Missing`` when the store does not
            hold it. ``Job.typed`` narrows its result type.

        Raises
        ------
        JobsMissing
            When used outside of any ``Jobs.scope``.
        """
        runtime: JobsRuntime | None = JobsRuntime._context.get(None)  # pyright: ignore[reportPrivateUsage]
        if runtime is None:
            raise JobsMissing("Jobs are not available outside of Jobs.scope")

        return await runtime.handle(identifier)

    @staticmethod
    async def query(
        *,
        names: Collection[str] | None = None,
        statuses: Collection[JobStatus] | None = None,
        pagination: Pagination,
    ) -> Paginated[JobSummary]:
        """
        List the stored jobs, oldest first, a page at a time.

        Jobs are listed whether or not their names are registered in this process. Each is
        described by a ``JobSummary``: its identifier, registered name, attempts and times,
        never its argument or outcome. The times are the clock of the store.

        The ``statuses`` filter and ``JobSummary.status`` may read different clocks: the
        Postgres store filters by the clock of the database server, the status of a summary
        is derived by the local clock. A job listed as claimed can therefore report pending
        when the deadline of its claim falls between the two clocks.

        Every given condition has to be met at once. An empty ``names`` or ``statuses``
        collection matches no job.

        Parameters
        ----------
        names : Collection[str] | None, default=None
            Registered names, any of. Every name by default. Not a ``str``.
        statuses : Collection[JobStatus] | None, default=None
            Statuses, any of. Every status by default. Not a ``str``.
        pagination : Pagination
            The page requested. Tokens are made by the store and only passed back to it.

        Returns
        -------
        Paginated[JobSummary]
            The page, as returned by the store.

        Raises
        ------
        JobsMissing
            When used outside of any ``Jobs.scope``.
        TypeError
            When ``names`` or ``statuses`` is a single ``str`` instead of a collection.
        ValueError
            When the store rejects the pagination, passed on unchanged.
        """
        if isinstance(names, str) or isinstance(statuses, str):
            raise TypeError("Jobs query names and statuses have to be collections, not a str")

        runtime: JobsRuntime | None = JobsRuntime._context.get(None)  # pyright: ignore[reportPrivateUsage]
        if runtime is None:
            raise JobsMissing("Jobs are not available outside of Jobs.scope")

        return await runtime.query(
            names=None if names is None else frozenset(names),
            statuses=None if statuses is None else frozenset(statuses),
            pagination=pagination,
        )

    def __init__(self) -> None:
        raise TypeError("Jobs instantiation is forbidden")
