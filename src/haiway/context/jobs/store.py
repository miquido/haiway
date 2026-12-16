from contextlib import AbstractAsyncContextManager
from typing import Protocol, final
from uuid import UUID

from haiway.attributes import State
from haiway.context.jobs.types import (
    JobCancel,
    JobClaim,
    JobClaimWait,
    JobFetch,
    JobFetchOutcome,
    JobOutcomeWait,
    JobQuery,
    JobRelease,
    JobRequest,
    JobSchedule,
    JobScheduleDrop,
    JobSchedulePut,
    JobSchedulesQuery,
    JobSettledOutcome,
    JobSpawn,
    JobSummary,
)
from haiway.helpers.statemethods import statemethod
from haiway.types import Missing
from haiway.utils.pagination import Paginated

__all__ = (
    "JobCancelling",
    "JobClaimAwaiting",
    "JobClaiming",
    "JobFetching",
    "JobOutcomeAwaiting",
    "JobQuerying",
    "JobRecording",
    "JobReleasing",
    "JobSchedulesQuerying",
    "JobScheduling",
    "JobUnscheduling",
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
    """Hands out the job of any of the names claimable the longest to the runner, or ``None``."""

    async def __call__(
        self,
        claim: JobClaim,
        /,
    ) -> JobRequest | None: ...


class JobClaimAwaiting(Protocol):
    """Returns once a job of any of the names may be claimable, at once when one is now."""

    async def __call__(
        self,
        wait: JobClaimWait,
        /,
    ) -> None: ...


class JobReleasing(Protocol):
    """Ends the claim of a job made by the runner, as its outcome tells, also when late."""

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


class JobOutcomeAwaiting(Protocol):
    """Returns the outcome of a job once it is settled, ``Missing`` if unknown."""

    async def __call__(
        self,
        wait: JobOutcomeWait,
        /,
    ) -> JobSettledOutcome: ...


class JobScheduling(Protocol):
    """Stores a schedule, replacing the one of the same key, returns it."""

    async def __call__(
        self,
        put: JobSchedulePut,
        /,
    ) -> JobSchedule: ...


class JobUnscheduling(Protocol):
    """Drops a schedule, returns it, ``Missing`` if unknown."""

    async def __call__(
        self,
        drop: JobScheduleDrop,
        /,
    ) -> JobSchedule | Missing: ...


class JobSchedulesQuerying(Protocol):
    """Lists the schedules matching every given filter, a page at a time."""

    async def __call__(
        self,
        query: JobSchedulesQuery,
        /,
    ) -> Paginated[JobSchedule]: ...


@final
class JobsStoreSession(State):
    """
    The operations of an open job store.

    Stores hold arguments and results as JSON text and never decode them: the text read back is
    equivalent to the one given, a store may normalize it. The origin of a job is kept with it
    and handed out with its request. A job is ``"pending"`` from its recording until a release
    fixes its outcome or it is cancelled. Cancelled, finished and failed jobs are settled, and a
    settled job keeps its outcome: only late releases still end its attempts. A pending job is
    claimable from one time, the ``claimable`` of its summary: its creation until its first
    claim, then the deadline of each claim - its time limit added to the time of the claim -
    unless a release before that deadline gives it back, to the time of its retry or of its
    return. Each time is by the clock of the store. Every operation takes one record, so a field
    with a default can be added to a record later without breaking a store. A time limit and a
    retry delay are at most ``MAXIMUM_TIME_LIMIT`` seconds, 365 days. A wait - ``claim_awaiting``
    and ``outcome_awaiting`` - in progress when its session closes ends at once by raising, as
    does one made after: the runtime raises ``JobsMissing`` instead.

    A schedule holds its definition - key, name, argument as JSON text, period and delay - its
    current occurrence and the time ``following``. The occurrence is a job the schedule
    recorded, its next or running run, which is never settled: a schedule always has one. Its
    grid is ``following`` and every whole number of periods before or after it, exact to the
    microsecond, and ``following`` is the grid point right after the one of the occurrence -
    or the first point of a new grid when the timing changed while the occurrence was running.
    Every step which settles the current occurrence of a schedule - a release which finishes
    or fails it, a late ``JobFinish`` which finishes it, and a cancellation - records its
    successor atomically with the settling, from the definition the schedule holds then: a
    pending job of its name and argument, which becomes the occurrence, claimable from the
    first grid point after the time of the step - ``following`` while the step comes before
    it, otherwise ``following + period * (floor((time - following) / period) + 1)`` - and
    ``following`` becomes the grid point after that one. So the points which passed while the
    occurrence was pending or running, retries included, are skipped, and so is the point of
    an occurrence cancelled before it. A ``JobRetry`` and a ``JobReturn`` settle nothing and
    record no successor, and settling a job which is not the current occurrence of a schedule
    records none.

    Attributes
    ----------
    recording : JobRecording
        Stores a new pending job with the origin it was spawned from, ``Missing`` for none, and
        returns its identifier. It raises ``JobContentRejected`` when the store cannot hold the
        argument.
    claiming : JobClaiming
        Hands out the pending job of any of the names given whose claimable time passed, the
        earliest claimable time first and the smallest identifier among equal times, or
        ``None`` when there is none, without waiting. An empty mapping matches nothing. The
        claim is appended to its attempts, and the claimable time of the job becomes the
        deadline of the claim: the seconds mapped to its name added to the time of the claim.
        A claim past its deadline counts as a try which timed out, and the job is claimable
        again. The request carries the number of tries of the job, this claim included: claims
        which ended returned are not counted. It raises ``ValueError`` for a time limit which is
        not finite, above 0 and at most ``MAXIMUM_TIME_LIMIT``.
    claim_awaiting : JobClaimAwaiting
        Returns once a pending job of any of the names given may be claimable: at once when
        one is claimable now, otherwise once the earliest claimable time among the pending
        jobs of the names passes, also when a change made meanwhile - a recording, a retry, a
        return, a schedule - moves it earlier. It may return earlier, and a claim after it may
        find nothing. A store may notice a change made through another session late, by a
        bound it documents. An empty set matches nothing. It hands out nothing and changes
        nothing, so it can be cancelled at any point. The runtime bounds each wait by a time
        of its own and claims after it.
    releasing : JobReleasing
        Ends the last claim of the job made by the runner, and is ignored when that claim has
        an end already, the runner made none, or the store does not hold the job. Released
        before its deadline, as the last claim of a pending job, its outcome applies: a
        ``JobFinish`` finishes the job with its content, a ``JobFail`` fails it, a ``JobRetry``
        ends the attempt as retried and makes the job claimable from its delay added to the time
        of the release, and a ``JobReturn`` ends the attempt as returned, makes the job
        claimable at once and the attempt is not counted as a try. Any other release is late
        and ends its attempt only, except that a ``JobFinish`` finishes the job while it is
        pending - a newer claim still running is not stopped. A late ``JobFinish`` ends the
        attempt as finished unless the job failed, when nothing is recorded - a store has to
        keep this, ``JobSummary.status`` lists a settled job with an attempt ended as finished
        as finished; a late ``JobFail`` or ``JobRetry`` ends it as failed with its detail,
        without a retry; a late ``JobReturn`` records nothing, the claim stays counted as a
        try. It raises ``JobContentRejected`` when the store cannot hold the content of a
        ``JobFinish``, and ``ValueError`` for a retry delay which is not finite, at least 0 and
        at most ``MAXIMUM_TIME_LIMIT``. A release which settles the current occurrence of a
        schedule records its successor in the same step, as described above.
    fetching : JobFetching
        Returns the outcome of a job: a ``JobResult`` when it finished, a ``JobError`` when it
        failed, a ``JobCancelled`` when it was cancelled, and a ``JobPending`` while the store
        holds it and it is not settled. ``Missing`` when the store does not hold it.
    outcome_awaiting : JobOutcomeAwaiting
        Returns the outcome of a job once it is settled, as ``fetching`` does, at once when it
        is settled already, and ``Missing`` when the store does not hold it. The store
        subscribes to the settling of the job before it reads it, so a job settled between the
        read and the wait is not missed. It changes nothing and can be cancelled at any point,
        which never affects the job. The runtime bounds each wait by a time of its own and
        waits again, so a store may miss a job removed while pending for as long.
    cancelling : JobCancelling
        Cancels a job which is not settled: it records the time of the cancellation, by the
        clock of the store, atomically with the check that the job is not settled yet, and
        returns the summary of the job after the operation. A cancelled job is settled: it is
        never claimed again and the releases of its claims end their attempts only, as late
        ones, a claim running is not interrupted. A job already settled - finished, failed or
        cancelled - is left unchanged, the time of an earlier cancellation does not move. It
        returns ``Missing`` when the store does not hold the job. A cancellation of the current
        occurrence of a schedule records its successor in the same step, as described above.
    querying : JobQuerying
        Lists jobs matching every given filter, oldest first. ``None`` does not filter, an empty
        set matches nothing. Pagination tokens are made by the store and opaque to callers. It
        raises ``ValueError`` for a malformed token or a limit it does not accept: the
        runtime passes it on to the caller. The statuses filtered are the ones
        ``JobSummary.status`` derives, by the clock of the store.
    scheduling : JobScheduling
        Stores a schedule and returns it. For a key the store does not hold, it records a
        pending job of the name and argument whose ``schedule`` is the key and which has no
        origin, claimable from the delay added to the time of the operation, as the occurrence,
        and ``following`` is a period after that time. For a key the store holds with an equal
        definition - the same name, argument, period and delay, the argument compared as the
        store compares JSON - and an occurrence which is not settled, it changes nothing.
        Otherwise it stores the new definition. An occurrence settled already without a successor,
        such as by a change made directly in the database, is left as it is
        and a pending job of the new name and argument becomes the occurrence, recorded in the
        same step: claimable from the first grid point after the time of the operation, by the
        rule of a successor above, when the period and the delay are unchanged, otherwise from
        the delay added to the time of the operation, and ``following`` is a period, the new
        one, after that time. A pending occurrence without attempts is replaced: a pending job
        of the new name and argument becomes the occurrence, then the old one is cancelled,
        without a successor as it is not the occurrence any more. The new one is claimable from
        the time the old one was when the period and the delay are unchanged, otherwise from the
        delay added to the time of the operation, and ``following`` is a period, the new one,
        after that time. A pending occurrence with an attempt runs to its end with what it was
        started with, and when the period or the delay changed ``following`` becomes the delay
        added to the time of the operation, so its successor starts the new grid. It raises
        ``ValueError`` for an empty key, a period which is not finite, at least
        ``MINIMUM_SCHEDULE_PERIOD`` and at most ``MAXIMUM_TIME_LIMIT``, or a delay which is not
        finite, at least 0 and at most ``MAXIMUM_TIME_LIMIT``, and ``JobContentRejected`` when
        the store cannot hold the argument.
    unscheduling : JobUnscheduling
        Removes a schedule and returns it as it was, ``Missing`` when the store does not hold
        the key. Its occurrence is cancelled when it has no attempt; one with an attempt runs
        to its end, retries included, keeps its ``schedule`` and has no successor.
    schedules_querying : JobSchedulesQuerying
        Lists the schedules matching every given filter in the order of their keys, by code
        point. ``None`` does not filter, an empty set matches nothing. Pagination tokens are
        made by the store and opaque to callers. It raises ``ValueError`` for a malformed token
        or a limit outside 1 to 1000.
    """

    recording: JobRecording
    claiming: JobClaiming
    claim_awaiting: JobClaimAwaiting
    releasing: JobReleasing
    fetching: JobFetching
    outcome_awaiting: JobOutcomeAwaiting
    cancelling: JobCancelling
    querying: JobQuerying
    scheduling: JobScheduling
    unscheduling: JobUnscheduling
    schedules_querying: JobSchedulesQuerying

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
        """Hand out the job of any of the names claimable the longest to the runner."""
        return await self.claiming(claim)

    @statemethod
    async def await_claimable(
        self,
        wait: JobClaimWait,
        /,
    ) -> None:
        """Return once a job of any of the names may be claimable, at once when one is now."""
        return await self.claim_awaiting(wait)

    @statemethod
    async def release(
        self,
        release: JobRelease,
        /,
    ) -> None:
        """End the claim of the job made by the runner, also when late."""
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
    async def await_outcome(
        self,
        wait: JobOutcomeWait,
        /,
    ) -> JobSettledOutcome:
        """Return the outcome of the job once it is settled, ``Missing`` if unknown."""
        return await self.outcome_awaiting(wait)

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

    @statemethod
    async def schedule(
        self,
        put: JobSchedulePut,
        /,
    ) -> JobSchedule:
        """Store a schedule, replacing the one of the same key, and return it."""
        return await self.scheduling(put)

    @statemethod
    async def unschedule(
        self,
        drop: JobScheduleDrop,
        /,
    ) -> JobSchedule | Missing:
        """Remove a schedule and return it, ``Missing`` if unknown."""
        return await self.unscheduling(drop)

    @statemethod
    async def schedules(
        self,
        query: JobSchedulesQuery,
        /,
    ) -> Paginated[JobSchedule]:
        """List the schedules matching every given filter, in the order of their keys."""
        return await self.schedules_querying(query)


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
