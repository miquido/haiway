from collections.abc import Collection, Mapping, Set
from contextlib import AbstractAsyncContextManager
from typing import Protocol, final
from uuid import UUID

from haiway.attributes import State
from haiway.context.jobs.types import (
    JobError,
    JobRequest,
    JobResult,
    JobRetry,
    JobStatus,
    JobSummary,
)
from haiway.context.observability import ObservabilityLink
from haiway.helpers.statemethods import statemethod
from haiway.types import Missing
from haiway.utils.pagination import Paginated, Pagination

__all__ = (
    "JobCancelling",
    "JobClaiming",
    "JobFetching",
    "JobForgetting",
    "JobQuerying",
    "JobRecording",
    "JobReleasing",
    "JobRetaining",
    "JobsStore",
    "JobsStoreOpening",
    "JobsStoreSession",
)


class JobRecording(Protocol):
    """Stores a new pending job of a name with its argument and origin, returns its identifier."""

    async def __call__(
        self,
        name: str,
        argument: str,
        origin: ObservabilityLink | Missing,
    ) -> UUID: ...


class JobClaiming(Protocol):
    """Hands out the oldest claimable pending job of any of the names to the runner, or ``None``."""

    async def __call__(
        self,
        runner: UUID,
        limits: Mapping[str, float],
    ) -> JobRequest | None: ...


class JobReleasing(Protocol):
    """Settles a pending job whose last claim was made by the runner."""

    async def __call__(
        self,
        runner: UUID,
        result: JobResult | JobError | JobRetry,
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


class JobCancelling(Protocol):
    """Cancels a job unless it settled, returns whether the store holds the job."""

    async def __call__(
        self,
        identifier: UUID,
    ) -> bool: ...


class JobRetaining(Protocol):
    """Counts one more handle kept to a job, without waiting."""

    def __call__(
        self,
        identifier: UUID,
    ) -> None: ...


class JobForgetting(Protocol):
    """Counts one handle less kept to a job, without waiting."""

    def __call__(
        self,
        identifier: UUID,
    ) -> None: ...


@final
class JobsStoreSession(State):
    """
    The operations of an open job store.

    Stores hold arguments and results as JSON text and never decode them: the text read back is
    equivalent to the one given, a store may normalize it. The origin of a job is kept with it
    and handed out with its request. A job is ``"pending"`` from its recording until a release
    fixes its outcome or it is cancelled.

    Attributes
    ----------
    recording : JobRecording
        Stores a new pending job with the origin it was spawned from, ``Missing`` for none, and
        returns its identifier.
    claiming : JobClaiming
        Hands out the oldest claimable pending job of any of the names given, or ``None`` when
        there is none, without waiting. An empty mapping matches nothing. A cancelled job is
        never claimable. A job is claimable when it has no claim yet, its last claim passed its
        deadline, or its last claim gave it back and the time of its retry passed. The claim is
        appended to its attempts with the deadline its time limit gives: the seconds mapped to
        its name added to the time of the claim, by the clock of the store. The request carries
        the number of the claim.
    releasing : JobReleasing
        Settles a pending job whose last claim was made by the runner, also after its
        deadline. A ``JobResult`` or ``JobError`` fixes its outcome. A ``JobRetry`` gives it
        back: it sets the retry of the last attempt to its delay added to the time of the
        release, by the clock of the store, and the job stays pending. It is ignored when the
        job is no longer pending - settled or cancelled - another runner claimed it since or
        the claim already gave it back. The one exception is a cancelled job: a ``JobError`` of
        the runner of its open last attempt ends that attempt as failed with the detail
        ``"CancelledError"``, whatever its own detail, and changes nothing else.
    fetching : JobFetching
        Returns the outcome of a job, ``Missing`` while it is pending or when the store does not
        hold it. A cancelled job has the ``JobError`` with the detail ``"CancelledError"``.
    querying : JobQuerying
        Lists jobs matching every given filter, oldest first. ``None`` does not filter, an empty
        set matches nothing. Pagination tokens are made by the store and opaque to callers. It
        raises ``ValueError`` for a malformed token or a limit it does not accept: the
        runtime passes it on to the caller.
    cancelling : JobCancelling
        Cancels a job which is not settled yet, whether or not it was claimed: it records the
        time of the cancellation, by the clock of the store, and the job is ``"cancelled"``
        from then on. A running attempt keeps no end until its runner releases a ``JobError``.
        Returns ``True`` when the store holds the job, also when it was settled or cancelled
        already and nothing changed, ``False`` when it does not.
    retaining : JobRetaining
        Counts one more handle kept to a job: a store which removes settled jobs does so only
        once no handle is kept. Does nothing for a job the store does not hold, and for stores
        keeping jobs regardless.
    forgetting : JobForgetting
        Counts one handle less, undoing a ``retaining`` or the retention of ``recording``: the
        recording counts as the retention of the handle it returns. Called by the runtime once
        the handle is gone, from the event loop it created the handle in.
    """

    recording: JobRecording
    claiming: JobClaiming
    releasing: JobReleasing
    fetching: JobFetching
    querying: JobQuerying
    cancelling: JobCancelling
    retaining: JobRetaining
    forgetting: JobForgetting

    @statemethod
    async def record(
        self,
        *,
        name: str,
        argument: str,
        origin: ObservabilityLink | Missing = Missing,
    ) -> UUID:
        """Store a new pending job and return its identifier."""
        return await self.recording(
            name=name,
            argument=argument,
            origin=origin,
        )

    @statemethod
    async def claim(
        self,
        *,
        runner: UUID,
        limits: Mapping[str, float],
    ) -> JobRequest | None:
        """Hand out the oldest claimable pending job of any of the names to the runner."""
        return await self.claiming(
            runner=runner,
            limits=limits,
        )

    @statemethod
    async def release(
        self,
        *,
        runner: UUID,
        result: JobResult | JobError | JobRetry,
    ) -> None:
        """Fix the outcome of, or give back, the pending job claimed last by the runner."""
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
    async def cancel(
        self,
        identifier: UUID,
        /,
    ) -> bool:
        """Cancel the job unless settled, return whether the store holds it."""
        return await self.cancelling(identifier)

    @statemethod
    def retain(
        self,
        identifier: UUID,
        /,
    ) -> None:
        """Count one more handle kept to the job."""
        self.retaining(identifier)

    @statemethod
    def forget(
        self,
        identifier: UUID,
        /,
    ) -> None:
        """Count one handle less kept to the job."""
        self.forgetting(identifier)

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
