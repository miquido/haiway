from asyncio import Task, Timeout, current_task, timeout
from collections.abc import Set
from contextvars import ContextVar, Token
from types import TracebackType
from typing import Any, ClassVar, Literal, Self, final
from uuid import UUID

from haiway.attributes import State
from haiway.context.jobs.executor import STORE_WAIT_MAX, JobsExecutor
from haiway.context.jobs.registration import JobFunction, JobsRegistry
from haiway.context.jobs.store import JobsStoreSession
from haiway.context.jobs.types import (
    JobCancel,
    JobCancelled,
    JobError,
    JobFetch,
    JobFetchOutcome,
    JobObservabilityPreparing,
    JobOutcomeWait,
    JobPending,
    JobQuery,
    JobResult,
    JobSchedule,
    JobScheduleDrop,
    JobSchedulePut,
    JobSchedulesQuery,
    JobSettledOutcome,
    JobSpawn,
    JobStatus,
    JobSummary,
)
from haiway.context.observability import ObservabilityLink
from haiway.context.types import (
    ContextMissing,
    JobDecodeFailure,
    JobMissingException,
    JobsMissing,
)
from haiway.types import Missing
from haiway.utils.pagination import Paginated, Pagination

__all__ = (
    "Job",
    "JobsBinding",
    "JobsRuntime",
)


@final
class _Stopping:
    __slots__ = ("interruption",)

    def __init__(
        self,
        interruption: KeyboardInterrupt | SystemExit | None,
    ) -> None:
        # the exit raised by a job, None when the scope ended otherwise
        self.interruption: KeyboardInterrupt | SystemExit | None = interruption


@final
class _Closed:
    __slots__ = ("interruption",)

    def __init__(
        self,
        interruption: KeyboardInterrupt | SystemExit | None,
    ) -> None:
        # the exit raised by a job, raised by Jobs.scope once closed, None when none was raised
        # or once Jobs.scope raised it
        self.interruption: KeyboardInterrupt | SystemExit | None = interruption


# open until Jobs.scope exits or a job raises an exit, stopping until its shutdown completes:
# the store is open for the tries still running and the bindings entered already, no new binding
# enters. Closed once the shutdown completed
type _RuntimeState = Literal["open"] | _Stopping | _Closed


@final
class JobsRuntime:
    _context: ClassVar[ContextVar[Self]] = ContextVar("JobsRuntime")

    def __init__(
        self,
        *,
        store: JobsStoreSession,
        concurrency_limit: int,
        observability: JobObservabilityPreparing | None,
    ) -> None:
        self._store_session: JobsStoreSession = store
        self._state: _RuntimeState = "open"
        # the task which entered Jobs.scope, cancelled to end it when a job raises an exit
        owner: Task[Any] | None = current_task()
        assert owner is not None  # nosec: B101
        self._owner: Task[Any] = owner
        self._executor: JobsExecutor = JobsExecutor(
            store=store,
            concurrency_limit=concurrency_limit,
            observability=observability,
        )

    @property
    def open(self) -> bool:
        return self._state == "open"

    def interrupt(
        self,
        signal: KeyboardInterrupt | SystemExit,
        /,
    ) -> None:
        # raised only by tries, which all end before the shutdown completes
        assert not isinstance(self._state, _Closed)  # nosec: B101
        match self._state:
            case "open":
                # stopping at once: nothing is claimed any more and the running tries are given
                # back, also the ones ending before the shutdown begins
                self._state = _Stopping(signal)
                self._executor.stop()

            case _Stopping(interruption=None):
                self._state = _Stopping(signal)  # the shutdown stops the executor already

            case _Stopping():
                return  # the first one ends the scope

        # cancelled also when the scope exits already, the cancellation is taken back when the
        # signal is raised instead
        self._owner.cancel()

    def raise_interruption(self) -> None:
        match self._state:
            case _Closed(interruption=KeyboardInterrupt() | SystemExit() as interruption):
                self._owner.uncancel()
                # raised once and not kept - its traceback holds the frames of the try and of
                # the scope, which hold this runtime, so kept here it would keep itself
                self._state = _Closed(None)
                try:
                    raise interruption

                finally:
                    del interruption

            case "open" | _Stopping() | _Closed():
                return  # no job raised an exit

    def _ensure_store_open(self) -> None:
        if isinstance(self._state, _Closed):
            raise JobsMissing("Jobs are not available after the end of Jobs.scope")

    def _argument_json[Argument: State, Result: State](
        self,
        job: JobFunction[Argument, Result],
        argument: Argument,
    ) -> str:
        if not JobsRegistry.registered(job):
            # its name would run the registered one, or nothing at all
            raise ValueError(f"Job {job.name!r} is not the job registered under its name")

        # refused right here rather than by the run, which would never accept it - what
        # is stored is the argument as given, the run validates it again
        job._validated_argument(argument)  # noqa: SLF001
        return argument.to_json()

    async def spawn[Argument: State, Result: State](
        self,
        job: JobFunction[Argument, Result],
        argument: Argument,
        /,
    ) -> Job[Result]:
        self._ensure_store_open()
        argument_json: str = self._argument_json(job, argument)
        origin: ObservabilityLink | Missing
        try:
            origin = ObservabilityLink.current()

        except ContextMissing:
            origin = Missing  # spawned outside of any scope

        return Job(
            identifier=await self._store_session.record(
                JobSpawn(
                    name=job.name,
                    argument=argument_json,
                    origin=origin,
                )
            ),
            name=job.name,
            _runtime=self,
        )

    async def schedule[Argument: State, Result: State](
        self,
        job: JobFunction[Argument, Result],
        argument: Argument,
        *,
        key: str,
        period: float,
        delay: float,
    ) -> JobSchedule:
        self._ensure_store_open()
        return await self._store_session.schedule(
            JobSchedulePut(
                key=key,
                name=job.name,
                argument=self._argument_json(job, argument),
                period=period,
                delay=delay,
            )
        )

    async def unschedule(
        self,
        key: str,
        /,
    ) -> JobSchedule | Missing:
        self._ensure_store_open()
        return await self._store_session.unschedule(JobScheduleDrop(key=key))

    async def schedules(
        self,
        *,
        keys: Set[str] | None,
        pagination: Pagination,
    ) -> Paginated[JobSchedule]:
        self._ensure_store_open()
        return await self._store_session.schedules(
            JobSchedulesQuery(keys=keys, pagination=pagination)
        )

    async def fetch(
        self,
        identifier: UUID,
        /,
    ) -> JobFetchOutcome:
        self._ensure_store_open()
        return await self._store_session.fetch(JobFetch(identifier=identifier))

    async def outcome(
        self,
        identifier: UUID,
        /,
    ) -> JobSettledOutcome:
        while True:
            self._ensure_store_open()
            # waited for again after a while, which reads the job again - a store which missed
            # its settling or its removal delays the wait no longer
            limit: Timeout = timeout(STORE_WAIT_MAX)
            try:
                async with limit:
                    return await self._store_session.await_outcome(
                        JobOutcomeWait(identifier=identifier)
                    )

            except Exception as exc:
                if not (isinstance(exc, TimeoutError) and limit.expired()):
                    # the store closing with Jobs.scope ends its waits
                    self._ensure_store_open()
                    raise  # raised by the store

            finally:
                # the limit holds the waiting task, and what it raised holds this frame
                del limit

    async def handle(
        self,
        identifier: UUID,
        /,
    ) -> Job[State] | Missing:
        self._ensure_store_open()
        match await self._store_session.fetch(JobFetch(identifier=identifier)):
            case (
                JobResult(name=name)
                | JobError(name=name)
                | JobCancelled(name=name)
                | JobPending(name=name)
            ):
                return Job(
                    identifier=identifier,
                    name=name,
                    _runtime=self,
                )

            case _:  # the store does not hold the job
                return Missing

    async def cancel(
        self,
        identifier: UUID,
        /,
    ) -> JobSummary | Missing:
        self._ensure_store_open()
        return await self._store_session.cancel(JobCancel(identifier=identifier))

    async def cancel_requested(
        self,
        identifier: UUID,
        /,
    ) -> bool:
        # a job the store does not hold any more has nothing to take its result either
        outcome: JobFetchOutcome = await self.fetch(identifier)
        return outcome is Missing or isinstance(outcome, JobCancelled)

    async def query(
        self,
        *,
        identifiers: Set[UUID] | None,
        names: Set[str] | None,
        statuses: Set[JobStatus] | None,
        pagination: Pagination,
    ) -> Paginated[JobSummary]:
        self._ensure_store_open()
        return await self._store_session.query(
            JobQuery(
                identifiers=identifiers,
                names=names,
                statuses=statuses,
                pagination=pagination,
            )
        )

    async def _startup(self) -> None:
        await self._executor.startup(self)

    async def _shutdown(self) -> None:
        if self._state == "open":  # or stopping already for the exit a job raised
            self._state = _Stopping(None)

        try:
            await self._executor.shutdown()

        finally:
            # an exit raised by a job until now is kept for Jobs.scope to raise
            assert isinstance(self._state, _Stopping)  # nosec: B101
            self._state = _Closed(self._state.interruption)

    def bind(self) -> Token[JobsRuntime]:
        if not self.open:
            raise JobsMissing("Jobs are not available after the end of Jobs.scope")

        return JobsRuntime._context.set(self)


@final
class JobsBinding:
    """
    Binds the runtime of an open ``Jobs.scope`` to the current context.

    Made by ``Jobs.binding``. It is a synchronous context manager: inside ``with binding:``
    the jobs interface - ``Jobs.spawn``, ``Jobs.handle``, ``Jobs.query``, ``Jobs.cancel``,
    ``Jobs.schedule``, ``Jobs.unschedule``, ``Jobs.schedules`` - is
    available as inside the scope which made it, and the previous state of the context is
    restored on exit. It holds the runtime and shows nothing of it. It can be entered any
    number of times, nested and by many tasks at once, each use restores exactly what it
    replaced.

    Entering it once the ``Jobs.scope`` which made it began to exit raises ``JobsMissing``, a
    use entered before works until the shutdown of the scope completes.
    """

    _tokens: ClassVar[ContextVar[tuple[Token[JobsRuntime], ...]]] = ContextVar(
        "JobsBinding",
        default=(),
    )

    __slots__ = ("_runtime",)

    def __init__(
        self,
        runtime: JobsRuntime,
        /,
    ) -> None:
        self._runtime: JobsRuntime = runtime

    def __enter__(self) -> None:
        # the tokens of the uses entered in this context, the last one is the innermost
        JobsBinding._tokens.set((*JobsBinding._tokens.get(), self._runtime.bind()))

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        tokens: tuple[Token[JobsRuntime], ...] = JobsBinding._tokens.get()
        if not tokens:
            raise RuntimeError("JobsBinding exited in a context it was not entered in")

        try:
            JobsRuntime._context.reset(tokens[-1])  # noqa: SLF001

        except ValueError as exc:  # a token of another context
            raise RuntimeError("JobsBinding exited in a context it was not entered in") from exc

        JobsBinding._tokens.set(tokens[:-1])


@final
class Job[Result: State = State](State, serializable=False):
    """
    Handle of a job, returned by ``Jobs.spawn`` or ``Jobs.handle``.

    The handle owns nothing: the job lives in the job store of the runtime which created the
    handle, and abandoning the handle never affects it. A store may remove settled jobs, as
    ``InMemoryJobsStore`` removes all but the latest ones, after which ``result`` raises
    ``JobMissingException``.

    Attributes
    ----------
    identifier : UUID
        The identifier of the job.
    name : str
        The registered name of the job.
    """

    identifier: UUID
    name: str
    _runtime: JobsRuntime

    async def result(self) -> Result | Missing:
        """
        Return the result of the job as the store holds it now, without waiting.

        The job is looked up in the store of the runtime which created the handle, which has
        to be open. Use ``wait`` to wait for a job running elsewhere.

        Returns
        -------
        Result | Missing
            The result of the job, decoded with the result type of the job registered under
            its name in this process, or ``Missing`` when there is no outcome yet - the job is
            pending.

        Raises
        ------
        JobMissingException
            When the store does not hold the job: it removed the settled job, or the handle
            names a job of another store.
        JobException
            When the job failed, with the qualified name of the exception type which failed it
            as its ``detail``.
        JobCancelledException
            When the job was cancelled.
        JobDecodeFailure
            When the stored result does not decode as the result type, for example after
            the result type changed.
        RuntimeError
            When no job is registered under its name in this process.
        JobsMissing
            When the ``Jobs.scope`` of the runtime which created the handle ended.
        Exception
            Other errors of the store pass through unchanged, for example
            ``PostgresException`` when the database cannot be reached.
        """
        outcome: JobFetchOutcome = await self._runtime.fetch(self.identifier)
        if isinstance(outcome, JobPending):
            return Missing

        return self._settled(outcome)

    async def wait(self) -> Result:
        """
        Wait until the job is settled and return its result.

        The job is waited for through the store of the runtime which created the handle, which
        has to be open: it returns at once when the job is settled already, and once the store
        sees it settled otherwise - how soon depends on the store, the runtime reads the job
        again at least every 60 seconds. The wait has no timeout of its own: bound it with
        ``asyncio.timeout``. Cancelling the wait never affects the job.

        Returns
        -------
        Result
            The result of the job, decoded as ``result`` decodes it.

        Raises
        ------
        JobMissingException
            When the store does not hold the job.
        JobException
            When the job failed.
        JobCancelledException
            When the job was cancelled.
        JobDecodeFailure
            When the stored result does not decode as the result type.
        RuntimeError
            When no job is registered under its name in this process.
        JobsMissing
            When the ``Jobs.scope`` of the runtime which created the handle ended, or ends
            during the wait - its store closing ends the wait.
        Exception
            Other errors of the store pass through unchanged, for example
            ``PostgresException`` when the database cannot be reached during the wait.
        """
        return self._settled(await self._runtime.outcome(self.identifier))

    def _settled(
        self,
        outcome: JobSettledOutcome,
        /,
    ) -> Result:
        if outcome is Missing:
            raise JobMissingException(self.name, self.identifier)

        match outcome:
            case JobResult(content=content):
                job: JobFunction[Any, Result] = JobsRegistry.job(self.name)
                try:
                    return job._result.from_json(  # noqa: SLF001
                        content,
                        ignore_extra=True,
                    )

                except Exception as exc:
                    raise JobDecodeFailure(
                        f"Result of job {self.identifier} could not be decoded"
                    ) from exc

            case JobError() as error:
                raise error.exception()

            case JobCancelled() as cancelled:
                raise cancelled.exception()

    def typed[R: State](
        self,
        job: JobFunction[Any, R],
    ) -> Job[R]:
        """
        Narrow the result type of the handle to the one of a registered job.

        Parameters
        ----------
        job : JobFunction[Any, R]
            The registered job the handle belongs to, of the same name.

        Returns
        -------
        Job[R]
            The same handle, typed with the result of ``job``.

        Raises
        ------
        TypeError
            When the name of the handle differs from the one of ``job``.
        """
        if self.name != job.name:
            raise TypeError(f"Job {self.identifier} is {self.name!r}, not {job.name!r}")

        # the same name is the same registered job, so its result is the one of this handle
        return self  # ty: ignore[invalid-explicit-return]
