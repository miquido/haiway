from asyncio import CancelledError, Task, get_running_loop
from collections.abc import AsyncGenerator, Callable, Collection, Coroutine
from contextlib import asynccontextmanager
from contextvars import Token
from typing import final, overload
from uuid import UUID

from haiway.attributes import State
from haiway.context.jobs.executor import JobsExecutor
from haiway.context.jobs.registration import JobFunction, JobsRegistry
from haiway.context.jobs.runtime import Job, JobsBinding, JobsRuntime
from haiway.context.jobs.store import JobsStore
from haiway.context.jobs.types import (
    JobObservabilityPreparing,
    JobSchedule,
    JobStatus,
    JobSummary,
)
from haiway.context.types import JobsMissing
from haiway.types import Missing
from haiway.utils.completion import completed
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
        observability: JobObservabilityPreparing | None = None,
    ) -> AsyncGenerator[None]:
        """
        Open the store and run the registered jobs for the duration of the scope.

        The runtime is bound to the context for the scope, making ``Jobs.spawn``,
        ``Jobs.handle``, ``Jobs.query``, ``Jobs.cancel``, ``Jobs.schedule``,
        ``Jobs.unschedule`` and ``Jobs.schedules`` available, and ``Jobs.binding``
        to bind it elsewhere. While the scope lasts it claims pending
        jobs of the registered names from the store and runs them, each in a context copied
        when the scope was entered. A single claimer asks the store for one job at a time,
        whenever fewer than ``concurrency_limit`` tries run. When the store has no job for it,
        the claimer waits until the store tells that one may be claimable - how soon it notices
        a job depends on the store - and for 60 seconds at most, then asks again. A claim which
        finds nothing or fails, and a wait which fails, is followed by the next claim no sooner
        than 0.05 seconds after it, doubling the delay up to 2 seconds until a claim gets a job:
        however often the store wakes it, the claimer never asks the store more often than by
        that backoff, while a claim long after the last one is made at once. Each try runs in a
        task and a ``ctx.scope`` of its own, named after the job, which logs its failure and
        holds the tasks the job spawns. A cancellation the job requests of its own task fails
        its try like any other exception.

        On exit it stops claiming and cancels the running jobs at once. Every try ending from then
        on without a result before the deadline of its claim is given back to the store with a
        ``JobReturn`` - not counted as a try and claimable at once by another runtime. One ending
        without a result past the deadline is released as a failed try with ``TimeoutError``, as on
        its time limit, and a job which ignores the cancellation and returns a result is finished.
        Until the shutdown completes, the running jobs and the bindings entered already keep using
        the runtime, while entering a binding raises ``JobsMissing``. The shutdown waits for the
        running tries without a bound, so a job which ignores its cancellation holds up the exit
        until it ends. Then it waits up to 5 seconds for the claims in flight and the outcomes still
        being stored, and abandons the rest: it cancels them and waits up to 1 second more for them
        to end, then leaves those still running - once the store ends their calls, they neither
        retry nor give a job back. Their jobs stay claimed until their deadlines pass and count as
        tries then, as after a crash. A claim in flight when it stops is given back as well. Then it
        closes the store. It runs to its end even when the task is cancelled again meanwhile, and
        the cancellation is raised after it.

        A ``KeyboardInterrupt`` or ``SystemExit`` raised by a job, or by its ``retry_delay``
        or ``retry_catching``, ends the scope. Its own try counts as failed with the name of
        the exit type as its ``detail``: retried at once while the job has tries left, the job
        fails otherwise, so a job which always raises it stops a limited number of runtimes.
        Claiming stops and the other running tries are cancelled at once, as on exit, and every
        other try ending from then on without a result is given back with a ``JobReturn``, or
        released as a failed try with ``TimeoutError`` past its deadline. The task which
        entered the scope is cancelled, and
        the scope shuts down as on exit and raises the exit once the shutdown completes, in
        place of the cancellation. One raised by a task the job spawned is raised out of the
        event loop by asyncio at once instead.

        No other failure stops the runtime: an exception of any other type raised by a job
        fails its try. A result a job returns past its time limit, ignoring its cancellation,
        is released as its result. A claim the store fails, or does not answer within the
        shortest time limit of the registered jobs and at most 30 seconds, is claimed again
        after a while - a claim the store made nonetheless costs a try once its deadline
        passes, as after a crash. The first failed claim of a run of them is logged with the
        type of the exception, the ones after it at the debug level, and the first claim the
        store answers after them at the info level, with their number. A release the
        store fails is retried with a growing delay until the deadline of its claim and for 5
        seconds at least, also past that deadline. Its first failure and giving up are logged
        with the type of the exception, the failures between them at the debug level; a
        release never stored leaves the job claimed until its deadline passes, and it counts
        as a try then.

        Parameters
        ----------
        store : JobsStore
            The job store to open for the scope.
        concurrency_limit : int, default=2
            Maximum number of jobs run at once. ``0`` makes the runtime spawn only: it never
            claims, so the jobs it spawns run in other runtimes sharing the store - a web
            process spawning for worker processes.
        observability : JobObservabilityPreparing | None, default=None
            Prepares the observability backend recording a try, called once for each try,
            retries included, right before its ``ctx.scope`` is entered, in the context of the
            try. The scope of the try records through the backend it returns, still linked to
            the scope which spawned the job. An exception it raises is logged with its type
            and fails the try like one the job raises, retried by the same policy. When
            ``None``, the scope of a try records through the backend of the context the scope
            was entered in, or through logging named after the job when there is none.

        Yields
        ------
        None
            Nothing: the runtime is bound to the context for the scope.

        Raises
        ------
        ValueError
            When ``concurrency_limit`` is negative or a ``bool``, before the store is opened.
        KeyboardInterrupt
            When a job raised it, once the shutdown completes.
        SystemExit
            When a job raised it, once the shutdown completes.
        """
        if isinstance(concurrency_limit, bool) or concurrency_limit < 0:
            raise ValueError(f"Jobs concurrency_limit has to be at least 0: {concurrency_limit!r}")

        async with store.open() as store_session:
            runtime: JobsRuntime = JobsRuntime(
                store=store_session,
                concurrency_limit=concurrency_limit,
                observability=observability,
            )
            # keeping separate token for root
            token: Token[JobsRuntime] = JobsRuntime._context.set(runtime)  # pyright: ignore[reportPrivateUsage]
            try:
                await runtime._startup()  # pyright: ignore[reportPrivateUsage]
                yield

            finally:
                JobsRuntime._context.reset(token)  # pyright: ignore[reportPrivateUsage]
                # started at once, so the runtime is stopping before anything else runs
                shutdown: Task[None] = get_running_loop().create_task(
                    runtime._shutdown(),  # pyright: ignore[reportPrivateUsage]
                    eager_start=True,
                )
                # waits for the shutdown to complete first, without cancelling it
                cancellation: CancelledError | None = await completed(shutdown)
                try:
                    shutdown.result()

                finally:
                    # an exit raised by a job takes the place of the cancellation which ended
                    # the scope, and of anything else ending it
                    runtime.raise_interruption()

                if cancellation is not None:
                    # a fresh one, the scope's frame holds the first and would keep itself
                    # and the runtime alive in a cycle through its traceback
                    raise CancelledError(*cancellation.args)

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
            The registered name, not empty. When absent, the ``__name__`` of the function.
        time_limit : float, default=3600.0
            Seconds one try of the job may take. Each claim of the job gets the deadline
            ``time_limit`` after the claim, by the clock of the store, and the runtime cancels
            the try once ``time_limit`` passed. A try past it fails with ``TimeoutError``,
            also when the job turned its cancellation into another exception. A job which
            ignores its cancellation and returns is released with its result, which the store
            takes while the job is pending. Finite, above 0 and at most ``MAXIMUM_TIME_LIMIT``,
            365 days (``31_536_000`` seconds).
        retry_limit : int, default=0
            Number of retries after the first try. A failed try which is retried gives the job
            back to the store, to be claimed again by any runtime - every try is a claim of
            its own. Claims which passed their deadline without a release, of a runtime which
            stopped or crashed or whose release the store failed, count as tries as well: a
            job claimed once its tries are used up fails with ``TimeoutError`` at once,
            without running. A try given back because the runtime stopped is not counted,
            unless it ended without a result past its deadline, which counts as a try which
            timed out.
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
            empty or registered already.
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
            The job returned by ``Jobs.register``.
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
        ValueError
            When ``job`` is not the ``JobFunction`` registered under its name - one made
            without ``Jobs.register`` - before the argument is validated. Nothing is stored.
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
    async def cancel(
        identifier: UUID,
        /,
    ) -> JobSummary | Missing:
        """
        Cancel a job, whichever process runs or will run it.

        The cancellation is recorded in the job store, which fences it: the job is settled
        as cancelled and never claimed again. The release of a claim running meanwhile ends
        its attempt only - a late finish or failure is recorded on that attempt, a return
        records nothing - and the job stays cancelled, its result is never its outcome. The
        running attempt is not stopped - it runs to its end or its time limit, and a job may
        call ``Jobs.cancel_requested`` to stop early.
        Nothing polls the store for it. It works from any process sharing the store and is
        idempotent: a job already settled - finished, failed or cancelled - is left unchanged,
        keeps its outcome and, when cancelled, the time of its cancellation.

        Parameters
        ----------
        identifier : UUID
            The identifier of the job.

        Returns
        -------
        JobSummary | Missing
            The summary of the job after the operation, so its ``status`` tells the effect:
            ``"cancelled"``, or ``"finished"`` or ``"failed"`` when the job had settled
            already. ``Missing`` when the store does not hold the job.

        Raises
        ------
        JobsMissing
            When used outside of any ``Jobs.scope``.
        """
        runtime: JobsRuntime | None = JobsRuntime._context.get(None)  # pyright: ignore[reportPrivateUsage]
        if runtime is None:
            raise JobsMissing("Jobs are not available outside of Jobs.scope")

        return await runtime.cancel(identifier)

    @staticmethod
    async def cancel_requested() -> bool:
        """
        Check whether the job being run was cancelled, or is gone.

        An opt-in checkpoint for a job which wants to stop early: it fetches the current job
        from the store of the runtime running it once, with no caching and no background
        task. That is the runtime which claimed the job, whatever is bound in the context of
        the job body - a nested ``Jobs.scope`` or ``JobsBinding`` does not change it. It is
        true when the job was cancelled, and also when the store does not hold the job any
        more - a settled job the store removed, such as an evicted ``InMemoryJobsStore``
        job, or a deleted row - since nothing will take its result then. Cancelling does not
        stop a running attempt, and its result never becomes the outcome of the job.

        Returns
        -------
        bool
            ``True`` when the job being run is cancelled or no longer held by the store.

        Raises
        ------
        JobsMissing
            When used outside of a running job and outside of any ``Jobs.scope`` as well, or
            when the runtime running the job closed.
        RuntimeError
            When used outside of a running job, inside some ``Jobs.scope`` or binding.
        """
        current: tuple[UUID, JobsRuntime] | None = JobsExecutor._current.get(None)  # pyright: ignore[reportPrivateUsage]
        if current is None:
            if JobsRuntime._context.get(None) is None:  # pyright: ignore[reportPrivateUsage]
                raise JobsMissing("Jobs are not available outside of Jobs.scope")

            raise RuntimeError("Jobs.cancel_requested is available only inside of a running job")

        identifier, runtime = current
        return await runtime.cancel_requested(identifier)

    @staticmethod
    def binding() -> JobsBinding:
        """
        Make a binding of the open runtime, to use it from where the scope is not in effect.

        Request handlers of a server often run outside of the context of its lifespan, which
        opened ``Jobs.scope``. Make the binding inside the scope, keep it, and enter it
        around the handler with ``with binding:``: ``Jobs.spawn``, ``Jobs.handle``,
        ``Jobs.query``, ``Jobs.cancel``, ``Jobs.schedule``, ``Jobs.unschedule`` and
        ``Jobs.schedules`` work inside. It can be entered any number of
        times, nested and by many tasks at once.

        Returns
        -------
        JobsBinding
            The binding, opaque. Entering it once the scope began to exit raises
            ``JobsMissing``, a use entered before works until the shutdown of the scope
            completes.

        Raises
        ------
        JobsMissing
            When used outside of any ``Jobs.scope``.
        """
        runtime: JobsRuntime | None = JobsRuntime._context.get(None)  # pyright: ignore[reportPrivateUsage]
        if runtime is None:
            raise JobsMissing("Jobs are not available outside of Jobs.scope")

        return JobsBinding(runtime)

    @staticmethod
    async def query(
        *,
        identifiers: Collection[UUID] | None = None,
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

        Every given condition has to be met at once. An empty ``identifiers``, ``names`` or
        ``statuses`` collection matches no job.

        Parameters
        ----------
        identifiers : Collection[UUID] | None, default=None
            Identifiers, any of. Every job by default.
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
            When ``identifiers``, ``names`` or ``statuses`` is a single ``str`` instead of a
            collection.
        ValueError
            When the store rejects the pagination, passed on unchanged.
        """
        if isinstance(identifiers, str) or isinstance(names, str) or isinstance(statuses, str):
            raise TypeError(
                "Jobs query identifiers, names and statuses have to be collections, not a str"
            )

        runtime: JobsRuntime | None = JobsRuntime._context.get(None)  # pyright: ignore[reportPrivateUsage]
        if runtime is None:
            raise JobsMissing("Jobs are not available outside of Jobs.scope")

        return await runtime.query(
            identifiers=None if identifiers is None else frozenset(identifiers),
            names=None if names is None else frozenset(names),
            statuses=None if statuses is None else frozenset(statuses),
            pagination=pagination,
        )

    @staticmethod
    async def schedule[Argument: State, Result: State](
        job: JobFunction[Argument, Result],
        /,
        argument: Argument,
        *,
        key: str,
        period: float,
        delay: float = 0.0,
    ) -> JobSchedule:
        """
        Run a registered job periodically, under a key, whichever process runs it.

        The schedule is held by the job store: calling this with the same ``key`` from any
        process updates it, so every replica can schedule at its start. Its next run is an
        ordinary pending job, ``JobSchedule.occurrence``, claimable from the time it is due
        - read it through ``Jobs.query``. ``Jobs.cancel`` on it skips that one run and the
        schedule continues. Any runtime sharing the store which registered the job may run it.

        A definition equal to the stored one - the same job, argument, period and delay -
        changes nothing, so the timing does not move. A change of the period or the delay
        restarts the timing: the first run is due ``delay`` seconds from now. A changed job or
        argument replaces the occurrence which has not started, due at the same time, while an
        occurrence which started finishes with what it started with, and the runs after it use
        the new definition. A schedule whose run was settled without its next one being
        recorded - by a change made directly in the store - gets its next run here,
        whether or not the definition changed: due at the next point of its grid, or ``delay``
        seconds from now when the period or the delay changed.

        The runs are on a fixed grid, a period apart. A run picked up late runs once, and the
        grid points missed meanwhile are skipped. There is at most one unsettled run of a
        schedule: the points falling due while a run is pending or running, retries included,
        are skipped, and the next run is the first point after the one which ended. A run
        cancelled with ``Jobs.cancel`` while running is settled at once and its next run is
        recorded, while the cancelled try is not interrupted and can overlap it. A run which
        fails, retries used up, does not stop the schedule. A runtime which stops in the middle
        of a run gives the try back, and the run is claimed again at once; one which crashes,
        or stops while the store does not take the try back, delays the next run until the
        deadline of the run passes: give scheduled jobs a ``time_limit`` in proportion to their
        period.

        Parameters
        ----------
        job : JobFunction[Argument, Result]
            The job returned by ``Jobs.register``.
        argument : Argument
            The argument of every run, stored as its ``to_json`` text.
        key : str
            The key of the schedule, not empty.
        period : float
            Seconds between the runs, finite, at least ``MINIMUM_SCHEDULE_PERIOD``, 1 second,
            and at most 365 days.
        delay : float, default=0.0
            Seconds from now to the first run, finite, at least 0 and at most 365 days.

        Returns
        -------
        JobSchedule
            The schedule as stored.

        Raises
        ------
        JobsMissing
            When used outside of any ``Jobs.scope``.
        ValueError
            When ``job`` is not the ``JobFunction`` registered under its name, before the
            argument is validated, or when the store rejects the key, the period or the
            delay. Nothing is stored.
        ValidationError
            When the argument is refused by the annotation of the job's argument, its
            validators or verifiers. Nothing is stored.
        JobContentRejected
            When the store cannot hold the argument as JSON, nothing is stored.
        """
        runtime: JobsRuntime | None = JobsRuntime._context.get(None)  # pyright: ignore[reportPrivateUsage]
        if runtime is None:
            raise JobsMissing("Jobs are not available outside of Jobs.scope")

        return await runtime.schedule(
            job,
            argument,
            key=key,
            period=period,
            delay=delay,
        )

    @staticmethod
    async def unschedule(
        key: str,
        /,
    ) -> JobSchedule | Missing:
        """
        Remove a schedule, whichever process created it.

        Its occurrence is cancelled when it has not started. A run which started finishes,
        retries included, and nothing follows it.

        Parameters
        ----------
        key : str
            The key of the schedule.

        Returns
        -------
        JobSchedule | Missing
            The schedule removed, ``Missing`` when the store does not hold the key.

        Raises
        ------
        JobsMissing
            When used outside of any ``Jobs.scope``.
        """
        runtime: JobsRuntime | None = JobsRuntime._context.get(None)  # pyright: ignore[reportPrivateUsage]
        if runtime is None:
            raise JobsMissing("Jobs are not available outside of Jobs.scope")

        return await runtime.unschedule(key)

    @staticmethod
    async def schedules(
        *,
        keys: Collection[str] | None = None,
        pagination: Pagination,
    ) -> Paginated[JobSchedule]:
        """
        List the stored schedules, ordered by key, a page at a time.

        Schedules are listed whether or not their jobs are registered in this process.

        Parameters
        ----------
        keys : Collection[str] | None, default=None
            Keys, any of. Every key by default, an empty collection matches no schedule. Not a
            ``str``.
        pagination : Pagination
            The page requested. Tokens are made by the store and only passed back to it.

        Returns
        -------
        Paginated[JobSchedule]
            The page, as returned by the store.

        Raises
        ------
        JobsMissing
            When used outside of any ``Jobs.scope``.
        TypeError
            When ``keys`` is a single ``str`` instead of a collection.
        ValueError
            When the store rejects the pagination, passed on unchanged.
        """
        if isinstance(keys, str):
            raise TypeError("Jobs schedules keys have to be a collection, not a str")

        runtime: JobsRuntime | None = JobsRuntime._context.get(None)  # pyright: ignore[reportPrivateUsage]
        if runtime is None:
            raise JobsMissing("Jobs are not available outside of Jobs.scope")

        return await runtime.schedules(
            keys=None if keys is None else frozenset(keys),
            pagination=pagination,
        )

    def __init__(self) -> None:
        raise TypeError("Jobs instantiation is forbidden")
