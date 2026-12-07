from collections.abc import Set
from contextvars import ContextVar, Token
from types import TracebackType
from typing import Any, ClassVar, Self, final
from uuid import UUID

from haiway.attributes import State
from haiway.context.jobs.executor import JobsExecutor
from haiway.context.jobs.registration import JobFunction, JobsRegistry
from haiway.context.jobs.store import JobsStoreSession
from haiway.context.jobs.types import (
    JobCancel,
    JobCancelled,
    JobError,
    JobFetch,
    JobFetchOutcome,
    JobPending,
    JobQuery,
    JobResult,
    JobSpawn,
    JobStatus,
    JobSummary,
)
from haiway.context.observability import ObservabilityLink
from haiway.context.types import ContextMissing, JobDecodeFailure, JobsMissing
from haiway.types import Missing
from haiway.utils.pagination import Paginated, Pagination

__all__ = (
    "Job",
    "JobsBinding",
    "JobsRuntime",
)


@final
class JobsRuntime:
    _context: ClassVar[ContextVar[Self]] = ContextVar("JobsRuntime")

    def __init__(
        self,
        *,
        store: JobsStoreSession,
        executor: JobsExecutor,
    ) -> None:
        self._store_session: JobsStoreSession = store
        self._executor: JobsExecutor = executor
        self._closed: bool = False
        executor._runtime = self  # pyright: ignore[reportPrivateUsage]

    @classmethod
    def current(cls) -> JobsRuntime | None:
        return cls._context.get(None)

    def _ensure_open(self) -> None:
        if self._closed:
            raise JobsMissing("Jobs are not available after the end of Jobs.scope")

    async def spawn[Argument: State, Result: State](
        self,
        job: JobFunction[Argument, Result],
        argument: Argument,
        /,
    ) -> Job[Result]:
        self._ensure_open()
        # refused right here rather than by the run, which would never accept it - what
        # is stored is the argument as given, the run validates it again
        job._validated_argument(argument)  # pyright: ignore[reportPrivateUsage]
        origin: ObservabilityLink | Missing
        try:
            origin = ObservabilityLink.current()

        except ContextMissing:
            origin = Missing  # spawned outside of any scope

        return Job(
            identifier=await self._store_session.record(
                JobSpawn(
                    name=job.name,
                    argument=argument.to_json(),
                    origin=origin,
                )
            ),
            name=job.name,
            _runtime=self,
        )

    async def fetch(
        self,
        identifier: UUID,
        /,
    ) -> JobFetchOutcome:
        self._ensure_open()
        return await self._store_session.fetch(JobFetch(identifier=identifier))

    async def handle(
        self,
        identifier: UUID,
        /,
    ) -> Job[State] | Missing:
        self._ensure_open()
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
        self._ensure_open()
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
        self._ensure_open()
        return await self._store_session.query(
            JobQuery(
                identifiers=identifiers,
                names=names,
                statuses=statuses,
                pagination=pagination,
            )
        )

    async def _startup(self) -> None:
        await self._executor.startup()

    async def _shutdown(self) -> None:
        await self._executor.shutdown()

    def close(self) -> None:
        self._closed = True

    def bind(self) -> Token[JobsRuntime]:
        if self._closed:
            raise JobsMissing("Jobs are not available after the end of Jobs.scope")

        return JobsRuntime._context.set(self)


@final
class JobsBinding:
    """
    Binds the runtime of an open ``Jobs.scope`` to the current context.

    Made by ``Jobs.binding``. It is a synchronous context manager: inside ``with binding:``
    the jobs interface - ``Jobs.spawn``, ``Jobs.handle``, ``Jobs.query``, ``Jobs.cancel`` - is
    available as inside the scope which made it, and the previous state of the context is
    restored on exit. It holds the runtime and shows nothing of it. It can be entered any
    number of times, nested and by many tasks at once, each use restores exactly what it
    replaced.

    Entering it after the ``Jobs.scope`` which made it ended raises ``JobsMissing``.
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
            JobsRuntime._context.reset(tokens[-1])  # pyright: ignore[reportPrivateUsage]

        except ValueError as exc:  # a token of another context
            raise RuntimeError("JobsBinding exited in a context it was not entered in") from exc

        JobsBinding._tokens.set(tokens[:-1])


@final
class Job[Result: State = State](State, serializable=False):
    """
    Handle of a job, returned by ``Jobs.spawn`` or ``Jobs.handle``.

    The handle owns nothing: the job lives in the job store of the runtime which created the
    handle, and abandoning the handle never affects it. A store may remove settled jobs, as
    ``InMemoryJobsStore`` removes all but the latest ones, after which the handle finds nothing.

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
        to be open. Poll it to wait for a job running elsewhere.

        Returns
        -------
        Result | Missing
            The result of the job, decoded with the result type of the job registered under
            its name in this process, or ``Missing`` when there is no outcome yet - the job is
            pending - or the store does not hold the job.

        Raises
        ------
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
        """
        match await self._runtime.fetch(self.identifier):
            case JobResult(content=content):
                job: JobFunction[Any, Result] = JobsRegistry.job(self.name)
                try:
                    return job._result.from_json(  # pyright: ignore[reportPrivateUsage]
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

            case _:
                return Missing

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

        return self  # pyright: ignore[reportReturnType]
