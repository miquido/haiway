from collections.abc import Collection, Set
from contextlib import AbstractAsyncContextManager
from typing import Protocol, final
from uuid import UUID

from haiway.attributes import State
from haiway.context.jobs.types import JobError, JobRequest, JobResult, JobStatus, JobSummary
from haiway.helpers.statemethods import statemethod
from haiway.types import Missing
from haiway.utils.pagination import Paginated, Pagination

__all__ = (
    "JobClaiming",
    "JobFetching",
    "JobQuerying",
    "JobRecording",
    "JobReleasing",
    "JobsStore",
    "JobsStoreOpening",
    "JobsStoreSession",
)


class JobRecording(Protocol):
    """Stores a new pending job of a name with its argument and returns its identifier."""

    async def __call__(
        self,
        name: str,
        argument: str,
    ) -> UUID: ...


class JobClaiming(Protocol):
    """Hands out the oldest claimable pending job of any of the names to the runner, or ``None``."""

    async def __call__(
        self,
        runner: UUID,
        names: Collection[str] | None,
    ) -> JobRequest | None: ...


class JobReleasing(Protocol):
    """Fixes the outcome of a pending job whose last claim was made by the runner."""

    async def __call__(
        self,
        runner: UUID,
        result: JobResult | JobError | Missing,
    ) -> None: ...


class JobQuerying(Protocol):
    """Lists the jobs matching every given filter, a page at a time."""

    async def __call__(
        self,
        identifiers: Set[UUID] | None,
        names: Collection[str] | None,
        statuses: Collection[JobStatus] | None,
        pagination: Pagination,
    ) -> Paginated[JobSummary]: ...


class JobFetching(Protocol):
    """Returns the outcome of a job, ``Missing`` while it is pending or unknown."""

    async def __call__(
        self,
        identifier: UUID,
    ) -> JobResult | JobError | Missing: ...


@final
class JobsStoreSession(State):
    """
    The operations of an open job store.

    Stores hold arguments and results as the JSON text the runtime gives them and never
    decode them. A job is ``"pending"`` from its recording until a release fixes its outcome.

    Attributes
    ----------
    recording : JobRecording
        Stores a new pending job and returns its identifier.
    claiming : JobClaiming
        Hands out the oldest claimable pending job of any of the names, ``None`` for any name,
        or ``None`` when there is none, without waiting. A job is claimable when it has no
        claim yet or its last claim passed its deadline. The claim is appended to its attempts
        with a deadline the store sets, by its own clock.
    releasing : JobReleasing
        Fixes the outcome of a pending job whose last claim was made by the runner, also after
        its deadline. It is ignored when the job is no longer pending or another runner
        claimed it since.
    fetching : JobFetching
        Returns the outcome of a job, ``Missing`` while it is pending or when the store does not
        hold it.
    querying : JobQuerying
        Lists jobs matching every given filter, oldest first. ``None`` does not filter, an empty
        set matches nothing. Pagination tokens are made by the store and opaque to callers. It
        raises ``ValueError`` for a token it did not make or a limit it does not accept: the
        runtime passes it on to the caller.
    """

    recording: JobRecording
    claiming: JobClaiming
    releasing: JobReleasing
    fetching: JobFetching
    querying: JobQuerying

    @statemethod
    async def record(
        self,
        *,
        name: str,
        argument: str,
    ) -> UUID:
        """Store a new pending job and return its identifier."""
        return await self.recording(
            name=name,
            argument=argument,
        )

    @statemethod
    async def claim(
        self,
        *,
        runner: UUID,
        names: Collection[str] | None = None,
    ) -> JobRequest | None:
        """Hand out the oldest claimable pending job of any of the names to the runner."""
        return await self.claiming(
            runner=runner,
            names=names,
        )

    @statemethod
    async def release(
        self,
        *,
        runner: UUID,
        result: JobResult | JobError | Missing = Missing,
    ) -> None:
        """Fix the outcome of the pending job claimed last by the runner."""
        return await self.releasing(
            runner=runner,
            result=result,
        )

    @statemethod
    async def fetch(
        self,
        identifier: UUID,
        /,
    ) -> JobResult | JobError | Missing:
        """Return the outcome of the job, ``Missing`` while it is pending or unknown."""
        return await self.fetching(identifier)

    @statemethod
    async def query(
        self,
        *,
        identifiers: Set[UUID] | None = None,
        names: Set[str] | None = None,
        statuses: Set[JobStatus] | None = None,
        pagination: Pagination,
    ) -> Paginated[JobSummary]:
        """List the jobs matching every given filter, oldest first."""
        return await self.querying(
            identifiers=identifiers,
            names=names,
            statuses=statuses,
            pagination=pagination,
        )


class JobsStoreOpening(Protocol):
    """Opens a session of a job store, closed when the context manager exits."""

    def __call__(self) -> AbstractAsyncContextManager[JobsStoreSession]: ...


@final
class JobsStore(State):
    """
    A job store, opened by ``Jobs.scope`` for as long as the scope lasts.

    Attributes
    ----------
    opening : JobsStoreOpening
        Opens a session of the store.
    """

    opening: JobsStoreOpening

    @statemethod
    def open(self) -> AbstractAsyncContextManager[JobsStoreSession]:
        """Open a session of the store, closed when the context manager exits."""
        return self.opening()
