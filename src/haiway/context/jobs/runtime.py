from collections.abc import Set
from contextvars import ContextVar, Token
from types import TracebackType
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
        self._token: Token[JobsRuntime] | None = None

    async def spawn[Argument: State, Result: State](
        self,
        job: JobFunction[Argument, Result],
        argument: Argument,
        /,
    ) -> Job[Result]:
        return Job[Result](
            identifier=await self._store_session.record(
                name=job.name,
                argument=argument.to_json(),
            ),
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

    def __enter__(self) -> None:
        assert self._token is None, "Context reentrance is not allowed"  # nosec: B101
        self._token = JobsRuntime._context.set(self)

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        assert self._token is not None, "Unbalanced context enter/exit"  # nosec: B101
        JobsRuntime._context.reset(self._token)
        self._token = None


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
