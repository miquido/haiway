from contextlib import AbstractAsyncContextManager
from typing import Protocol, final
from uuid import UUID

from haiway.attributes import State
from haiway.context.jobs.types import (
    JobCancel,
    JobClaim,
    JobFetch,
    JobFetchOutcome,
    JobQuery,
    JobRelease,
    JobRequest,
    JobSpawn,
    JobSummary,
)
from haiway.helpers.statemethods import statemethod
from haiway.types import Missing
from haiway.utils.pagination import Paginated

__all__ = (
    "JobCancelling",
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
    """Stores a new pending job of a name with its argument and origin, returns its identifier."""

    async def __call__(
        self,
        spawn: JobSpawn,
        /,
    ) -> UUID: ...


class JobClaiming(Protocol):
    """Hands out the oldest claimable pending job of any of the names to the runner, or ``None``."""

    async def __call__(
        self,
        claim: JobClaim,
        /,
    ) -> JobRequest | None: ...


class JobReleasing(Protocol):
    """Ends the last claim of a pending job made by the runner, as its outcome tells."""

    async def __call__(
        self,
        release: JobRelease,
        /,
    ) -> None: ...


class JobQuerying(Protocol):
    """Lists the jobs matching every given filter, a page at a time."""

    async def __call__(
        self,
        query: JobQuery,
        /,
    ) -> Paginated[JobSummary]: ...


class JobCancelling(Protocol):
    """Cancels a job which is not settled, returns its summary, ``Missing`` if unknown."""

    async def __call__(
        self,
        cancel: JobCancel,
        /,
    ) -> JobSummary | Missing: ...


class JobFetching(Protocol):
    """Returns the outcome of a job, ``JobPending`` while not settled, ``Missing`` if unknown."""

    async def __call__(
        self,
        fetch: JobFetch,
        /,
    ) -> JobFetchOutcome: ...


@final
class JobsStoreSession(State):
    """
    The operations of an open job store.

    Stores hold arguments and results as JSON text and never decode them: the text read back is
    equivalent to the one given, a store may normalize it. The origin of a job is kept with it
    and handed out with its request. A job is ``"pending"`` from its recording until a release
    fixes its outcome or it is cancelled. Cancelled, finished and failed jobs are settled.
    Identifiers have to be unguessable - random, such as ``uuid4`` - so one cannot be guessed
    from another, because callers may hand them out as bearer tokens: whoever knows one can read
    the outcome of the job and cancel it. Haiway does not treat them as secrets, they appear in
    logs and in the summaries listed.
    Every operation takes one record, so a field with a default can
    be added to a record later without breaking a store. A time limit and a retry delay are at
    most ``MAXIMUM_TIME_LIMIT`` seconds, 365 days.

    Attributes
    ----------
    recording : JobRecording
        Stores a new pending job with the origin it was spawned from, ``Missing`` for none, and
        returns its identifier, which is random and unguessable. It raises ``JobContentRejected``
        when the store cannot hold the argument.
    claiming : JobClaiming
        Hands out the oldest claimable pending job of any of the names given, or ``None`` when
        there is none, without waiting. An empty mapping matches nothing. A job is claimable
        when it is not cancelled and has no claim yet, its last claim passed its deadline, its
        last claim gave it back and the time of its retry passed, or its last claim was
        returned. The claim is appended to its attempts with the deadline its time limit gives:
        the seconds mapped to its name added to the time of the claim, by the clock of the store.
        The request carries the number of tries of the job, this claim included: claims
        which ended returned are not counted. It raises ``ValueError`` for a time limit which is
        not finite, above 0 and at most ``MAXIMUM_TIME_LIMIT``.
    releasing : JobReleasing
        Ends the last claim of a pending job, made by the runner, also after its deadline. A
        ``JobFinish`` fixes its outcome as finished with its content, a ``JobFail`` as failed. A
        ``JobRetry`` gives it back: it sets the retry of the last attempt to its delay added to
        the time of the release, by the clock of the store, and the job stays pending. A
        ``JobReturn`` gives it back without a failure: the attempt ends as returned, the job
        stays pending, is claimable at once and the attempt is not counted as a try. It is
        ignored when the job is no longer pending - settled - another runner claimed it since
        or the claim already ended. It raises ``JobContentRejected`` when the store cannot hold
        the content of a ``JobFinish``, and ``ValueError`` for a retry delay which is not
        finite, at least 0 and at most ``MAXIMUM_TIME_LIMIT``.
    fetching : JobFetching
        Returns the outcome of a job: a ``JobResult`` when it finished, a ``JobError`` when it
        failed, a ``JobCancelled`` when it was cancelled, and a ``JobPending`` while the store
        holds it and it is not settled. ``Missing`` when the store does not hold it.
    cancelling : JobCancelling
        Cancels a job which is not settled: it records the time of the cancellation, by the
        clock of the store, atomically with the check that the job is not settled yet, and
        returns the summary of the job after the operation. A cancelled job is settled: it is
        never claimed again and the releases of its claims are ignored, a claim running is not
        interrupted. A job already settled - finished, failed or cancelled - is left unchanged,
        the time of an earlier cancellation does not move. It returns ``Missing`` when the store
        does not hold the job.
    querying : JobQuerying
        Lists jobs matching every given filter, oldest first. ``None`` does not filter, an empty
        set matches nothing. Pagination tokens are made by the store and opaque to callers. It
        raises ``ValueError`` for a malformed token or a limit it does not accept: the
        runtime passes it on to the caller. An attempt which ended returned makes the status
        ``"pending"``, a cancelled job has the status ``"cancelled"`` whatever its attempts.
    """

    recording: JobRecording
    claiming: JobClaiming
    releasing: JobReleasing
    fetching: JobFetching
    cancelling: JobCancelling
    querying: JobQuerying

    @statemethod
    async def record(
        self,
        spawn: JobSpawn,
        /,
    ) -> UUID:
        """Store a new pending job and return its identifier."""
        return await self.recording(spawn)

    @statemethod
    async def claim(
        self,
        claim: JobClaim,
        /,
    ) -> JobRequest | None:
        """Hand out the oldest claimable pending job of any of the names to the runner."""
        return await self.claiming(claim)

    @statemethod
    async def release(
        self,
        release: JobRelease,
        /,
    ) -> None:
        """End the last claim of the pending job made by the runner."""
        return await self.releasing(release)

    @statemethod
    async def fetch(
        self,
        fetch: JobFetch,
        /,
    ) -> JobFetchOutcome:
        """Return the outcome of the job, ``JobPending`` while not settled, ``Missing`` if none."""
        return await self.fetching(fetch)

    @statemethod
    async def cancel(
        self,
        cancel: JobCancel,
        /,
    ) -> JobSummary | Missing:
        """Cancel the job unless settled, return its summary, ``Missing`` if unknown."""
        return await self.cancelling(cancel)

    @statemethod
    async def query(
        self,
        query: JobQuery,
        /,
    ) -> Paginated[JobSummary]:
        """List the jobs matching every given filter, oldest first."""
        return await self.querying(query)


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
