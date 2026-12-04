from asyncio import AbstractEventLoop, Event, get_running_loop, timeout
from collections.abc import Generator, Set
from contextlib import contextmanager
from contextvars import ContextVar, Token
from typing import Any, ClassVar, Final, Self, final
from uuid import UUID
from weakref import finalize

from haiway.attributes import State
from haiway.context.jobs.executor import JobsExecutor
from haiway.context.jobs.registration import JobFunction, JobsRegistry
from haiway.context.jobs.store import JobsStoreSession
from haiway.context.jobs.types import JobError, JobResult, JobStatus, JobSummary
from haiway.context.observability import ObservabilityLink
from haiway.context.types import ContextMissing, JobDecodeFailure
from haiway.types import Missing
from haiway.utils.pagination import Paginated, Pagination

__all__ = (
    "Job",
    "JobsRuntime",
)

# seconds between polls of a waited result, doubled after every poll
_WAIT_DELAY_MIN: Final[float] = 0.05
_WAIT_DELAY_MAX: Final[float] = 1.0


@final
class _Retention:
    # held by every copy of a handle: the job is kept by the store for as long as one is alive,
    # which a native State can not tell by itself since it can not be weak referenced
    __slots__ = ("__weakref__",)

    # all alike, so handles of one job compare equal whichever call made them
    def __eq__(self, other: object) -> bool:
        return isinstance(other, _Retention)

    def __hash__(self) -> int:
        return 0


def _forgetting(
    loop: AbstractEventLoop,
    store: JobsStoreSession,
    identifier: UUID,
    /,
) -> None:
    # runs in the thread which dropped the last reference, during a garbage collection
    # maybe, so it only hands the work over to the loop of the handle
    try:
        loop.call_soon_threadsafe(store.forget, identifier)

    except RuntimeError:
        pass  # the loop is closed, nothing is left to be told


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
        origin: ObservabilityLink | Missing
        try:
            origin = ObservabilityLink.current()

        except ContextMissing:
            origin = Missing  # spawned outside of any scope

        identifier: UUID = await self._store_session.record(
            name=job.name,
            argument=argument.to_json(),
            origin=origin,
        )
        self._executor.notify()
        # the recording counted the retention of the handle
        return self._handle(identifier, job.name).typed(job)

    def _handle(
        self,
        identifier: UUID,
        name: str,
        /,
    ) -> Job[State]:
        retention: _Retention = _Retention()
        # the last reference to a handle and its copies is the retention they share
        forgetting = finalize(
            retention,
            _forgetting,
            get_running_loop(),
            self._store_session,
            identifier,
        )
        forgetting.atexit = False
        return Job(
            identifier=identifier,
            name=name,
            _runtime=self,
            _retention=retention,
        )

    async def cancel(
        self,
        identifier: UUID,
        /,
    ) -> None:
        # the store first, so a release made meanwhile is ignored
        if not await self._store_session.cancel(identifier):
            raise LookupError(f"Job {identifier} is not stored")

        self._executor.cancelled(identifier)

    async def fetch(
        self,
        identifier: UUID,
        /,
    ) -> JobResult | JobError | Missing:
        return await self._store_session.fetch(identifier)

    async def settled(
        self,
        identifier: UUID,
        /,
    ) -> JobResult | JobError | Missing:
        delay: float = _WAIT_DELAY_MIN
        while True:
            # taken before the fetch, so a release made while fetching is not missed
            released: Event = self._executor.released
            outcome: JobResult | JobError | Missing = await self._store_session.fetch(identifier)
            if outcome is not Missing:
                return outcome

            # the fetch tells a pending job apart from one the store does not hold only by
            # listing it - a job deleted from the store, or never stored, ends the wait
            listed: Paginated[JobSummary] = await self._store_session.query(
                identifiers={identifier},
                pagination=Pagination.of(limit=1),
            )
            if not listed.items:
                return Missing

            try:  # a release of this runtime wakes it, a release of another one is polled
                async with timeout(delay):
                    await released.wait()

            except TimeoutError:
                delay = min(delay * 2, _WAIT_DELAY_MAX)

    async def handle(
        self,
        identifier: UUID,
        /,
    ) -> Job[State] | Missing:
        # retained before it is looked up, so it can not be removed in between
        self._store_session.retain(identifier)
        try:
            # listed by its identifier, the store knows the job whatever its status
            listed: Paginated[JobSummary] = await self._store_session.query(
                identifiers={identifier},
                pagination=Pagination.of(limit=1),
            )

        except BaseException:
            self._store_session.forget(identifier)
            raise

        if not listed.items:
            self._store_session.forget(identifier)
            return Missing

        return self._handle(listed.items[0].identifier, listed.items[0].name)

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
    handle, and abandoning the handle never affects it. A store which removes settled jobs, such
    as ``InMemoryJobsStore``, does so once the handle, its copies and every other handle to the
    job are gone.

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
    _retention: _Retention

    async def cancel(self) -> None:
        """
        Cancel the job.

        A job which was not settled yet is cancelled whether or not it was claimed: it is never
        claimed or retried again and its status is ``"cancelled"`` from then on. A try running
        in the runtime which created the handle ends at once. One running in another runtime
        sharing the store is noticed by polling the store, at most a second later: the job is
        cancelled with ``asyncio.CancelledError``, and what it returns after is discarded.
        ``result`` raises ``JobException`` with the detail ``"CancelledError"`` for a cancelled
        job. Nothing changes for a job which finished, failed or was cancelled already.

        Raises
        ------
        LookupError
            When the store does not hold the job.
        """
        await self._runtime.cancel(self.identifier)

    async def result(self) -> Result:
        """
        Wait for the job to settle and return its result.

        The job is looked up in the store of the runtime which created the handle, which has
        to stay open meanwhile: its own releases wake the wait at once, those of other
        runtimes are noticed by polling the store, at most a second apart. Waiting has no
        time limit of its own, use ``asyncio.timeout`` to bound it - cancelling the wait
        never affects the job.

        Returns
        -------
        Result
            The result of the job, decoded with the result type of the job registered under
            its name in this process.

        Raises
        ------
        JobException
            When the job failed or was cancelled, with the qualified name of the exception type
            which failed it as its ``detail``, ``"CancelledError"`` for a cancelled one.
        LookupError
            When the store does not hold the job, also once it was deleted while waiting.
        JobDecodeFailure
            When the stored result does not decode as the result type, for example after
            the result type changed.
        RuntimeError
            When no job is registered under its name in this process.
        """
        # self is kept while waiting, and so is the retention: the job is not removed meanwhile
        outcome: JobResult | JobError | Missing = await self._runtime.settled(self.identifier)
        if outcome is Missing:
            raise LookupError(f"Job {self.identifier} is not stored")

        match outcome:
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
