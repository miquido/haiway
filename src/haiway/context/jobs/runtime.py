from collections.abc import Generator, Set
from contextlib import contextmanager
from contextvars import ContextVar, Token
from typing import Any, ClassVar, Self, final
from uuid import UUID

from haiway.attributes import State
from haiway.context.jobs.executor import JobsExecutor
from haiway.context.jobs.registration import JobFunction, JobsRegistry
from haiway.context.jobs.store import JobsStoreSession
from haiway.context.jobs.types import (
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
from haiway.context.types import ContextMissing, JobDecodeFailure
from haiway.types import Missing
from haiway.utils.pagination import Paginated, Pagination

__all__ = (
    "Job",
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

    @classmethod
    def current(cls) -> JobsRuntime | None:
        return cls._context.get(None)

    async def spawn[Argument: State, Result: State](
        self,
        job: JobFunction[Argument, Result],
        argument: Argument,
        /,
    ) -> Job[Result]:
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
        return await self._store_session.fetch(JobFetch(identifier=identifier))

    async def handle(
        self,
        identifier: UUID,
        /,
    ) -> Job[State] | Missing:
        match await self._store_session.fetch(JobFetch(identifier=identifier)):
            case JobResult(name=name) | JobError(name=name) | JobPending(name=name):
                return Job(
                    identifier=identifier,
                    name=name,
                    _runtime=self,
                )

            case _:  # the store does not hold the job
                return Missing

    async def query(
        self,
        *,
        names: Set[str] | None,
        statuses: Set[JobStatus] | None,
        pagination: Pagination,
    ) -> Paginated[JobSummary]:
        return await self._store_session.query(
            JobQuery(
                names=names,
                statuses=statuses,
                pagination=pagination,
            )
        )

    async def _startup(self) -> None:
        await self._executor.startup()

    async def _shutdown(self) -> None:
        await self._executor.shutdown()

    @contextmanager
    def binding(self) -> Generator[None]:
        # a token of its own for each use, so one runtime binds concurrent request scopes
        token: Token[JobsRuntime] = JobsRuntime._context.set(self)
        try:
            yield

        finally:
            JobsRuntime._context.reset(token)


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
