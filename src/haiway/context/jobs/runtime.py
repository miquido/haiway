from collections.abc import Generator, Set
from contextlib import contextmanager
from contextvars import ContextVar, Token
from typing import Any, ClassVar, Self, final
from uuid import UUID

from haiway.attributes import State
from haiway.context.jobs.executor import JobsExecutor
from haiway.context.jobs.registration import JobFunction
from haiway.context.jobs.store import JobsStoreSession
from haiway.context.jobs.types import JobError, JobResult, JobStatus, JobSummary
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

    async def spawn[Argument: State, Result: State](
        self,
        job: JobFunction[Argument, Result],
        argument: Argument,
        /,
    ) -> Job[Result]:
        identifier: UUID = await self._store_session.record(
            name=job.name,
            argument=argument.to_json(),
        )
        self._executor.notify()
        return Job[Result](
            identifier=identifier,
            name=job.name,
            _runtime=self,
        )

    async def fetch(
        self,
        identifier: UUID,
        /,
    ) -> JobResult | JobError | Missing:
        return await self._store_session.fetch(identifier)

    async def handle(
        self,
        identifier: UUID,
        /,
    ) -> Job[State] | Missing:
        fetched: JobResult | JobError | Missing = await self._store_session.fetch(identifier)
        if fetched is Missing:
            return Missing

        else:
            return Job(
                identifier=fetched.identifier,
                name=fetched.name,
                _runtime=self,
            )

    async def query(
        self,
        *,
        names: Set[str] | None,
        statuses: Set[JobStatus] | None,
        pagination: Pagination,
    ) -> Paginated[JobSummary]:
        return await self._store_session.query(
            names=names,
            statuses=statuses,
            pagination=pagination,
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
    handle, and abandoning the handle never affects it.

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

    async def result(self) -> Result: ...  # TODO: FIXME!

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
        """
        assert self.name == job.name  # nosec: B101
        return self  # pyright: ignore[reportReturnType]
