from collections.abc import Mapping, Sequence, Set
from datetime import UTC, datetime
from typing import Annotated, Literal, Protocol, final, override
from uuid import UUID

from haiway.attributes import State, Verifier
from haiway.context.jobs.checks import (
    check_page_limit,
    check_retry_delay,
    check_schedule_delay,
    check_schedule_key,
    check_schedule_period,
    check_time_limit,
)
from haiway.context.observability import Observability, ObservabilityLink
from haiway.types import Missing, missing
from haiway.utils.pagination import Pagination

__all__ = (
    "JobAttempt",
    "JobAttemptEnd",
    "JobAttemptFailed",
    "JobAttemptFinished",
    "JobAttemptRetried",
    "JobAttemptReturned",
    "JobCancel",
    "JobCancelled",
    "JobCancelledException",
    "JobClaim",
    "JobClaimWait",
    "JobContentRejected",
    "JobError",
    "JobException",
    "JobFail",
    "JobFetch",
    "JobFetchOutcome",
    "JobFinish",
    "JobObservabilityPreparing",
    "JobOutcomeWait",
    "JobPending",
    "JobQuery",
    "JobRelease",
    "JobReleaseOutcome",
    "JobRequest",
    "JobResult",
    "JobRetry",
    "JobReturn",
    "JobSchedule",
    "JobScheduleDrop",
    "JobSchedulePut",
    "JobSchedulesQuery",
    "JobSettledOutcome",
    "JobSpawn",
    "JobStatus",
    "JobSummary",
)


type JobStatus = Literal["pending", "claimed", "failed", "finished", "cancelled"]


class JobObservabilityPreparing(Protocol):
    """
    Prepare the observability backend recording a single try of a job.

    Called by the jobs runtime once for each try, retries included, right before the scope of
    the try is entered. Preparing it per try lets a backend be configured, and released, for
    each try rather than shared by every try the runtime runs - ``ServerContext`` resolves its
    own ``observability`` through it, as it does for each request.
    """

    def __call__(self) -> Observability: ...


@final
class JobException(Exception):
    """
    Raised by ``Job.result`` for a job which failed.

    Attributes
    ----------
    name : str
        The registered name of the job.
    identifier : UUID
        The identifier of the job.
    detail : str | Missing
        The qualified name of the exception type which failed the job, never its message,
        or ``Missing`` when there is none.
    """

    def __init__(
        self,
        name: str,
        identifier: UUID,
        detail: str | Missing,
        /,
    ) -> None:
        super().__init__(name, identifier, detail)
        self.name: str = name
        self.identifier: UUID = identifier
        self.detail: str | Missing = detail

    @override
    def __str__(self) -> str:
        if self.detail is Missing:
            return f"Job {self.name} {self.identifier} failed"

        return f"Job {self.name} {self.identifier} failed with {self.detail}"


@final
class JobCancelledException(Exception):
    """
    Raised by ``Job.result`` for a job which was cancelled.

    Attributes
    ----------
    name : str
        The registered name of the job.
    identifier : UUID
        The identifier of the job.
    """

    def __init__(
        self,
        name: str,
        identifier: UUID,
        /,
    ) -> None:
        super().__init__(name, identifier)
        self.name: str = name
        self.identifier: UUID = identifier

    @override
    def __str__(self) -> str:
        return f"Job {self.name} {self.identifier} was cancelled"


@final
class JobContentRejected(Exception):
    """
    Raised by a job store when it cannot hold the JSON content given.

    Raised by the recording of a job for its argument and by the releasing of a job for its
    result, when the store cannot represent the text - for example ``PostgresJobStore`` for
    text which ``JSONB`` rejects, such as the escape ``\\u0000`` or an escaped lone surrogate.
    The message names the operation only, never the content.
    """


@final
class JobError(State):
    """
    The failed outcome of a job.

    Attributes
    ----------
    name : str
        The registered name of the job.
    identifier : UUID
        The identifier of the job.
    detail : str | Missing
        The qualified name of the exception type which failed the job, never its message,
        or ``Missing`` when there is none.
    """

    name: str
    identifier: UUID
    detail: str | Missing = Missing

    def exception(self) -> JobException:
        """
        Make the exception ``Job.result`` raises for this outcome.

        Returns
        -------
        JobException
            The exception naming the job and carrying the detail.
        """
        return JobException(self.name, self.identifier, self.detail)


@final
class JobCancelled(State):
    """
    The cancelled outcome of a job.

    Attributes
    ----------
    name : str
        The registered name of the job.
    identifier : UUID
        The identifier of the job.
    """

    name: str
    identifier: UUID

    def exception(self) -> JobCancelledException:
        """
        Make the exception ``Job.result`` raises for this outcome.

        Returns
        -------
        JobCancelledException
            The exception naming the job.
        """
        return JobCancelledException(self.name, self.identifier)


@final
class JobResult(State):
    """
    The finished outcome of a job.

    Attributes
    ----------
    name : str
        The registered name of the job.
    identifier : UUID
        The identifier of the job.
    content : str
        The result of the job as JSON text.
    """

    name: str
    identifier: UUID
    content: str


@final
class JobPending(State):
    """
    A job the store holds which is not settled yet.

    Attributes
    ----------
    name : str
        The registered name of the job.
    identifier : UUID
        The identifier of the job.
    """

    name: str
    identifier: UUID


@final
class JobRequest(State):
    """
    A job handed out by a claim.

    Attributes
    ----------
    name : str
        The registered name of the job.
    identifier : UUID
        The identifier of the job.
    content : str
        An equivalent of the JSON text the job was recorded with.
    attempt : int
        The number of tries of the job, this claim included, ``1`` for the first. Claims which
        passed their deadline count, claims given back with ``JobReturn`` before it do not.
    origin : ObservabilityLink | Missing
        The position of the scope which spawned the job, or ``Missing`` when it was spawned
        outside of any scope or the store does not hold it. The scope of each try is linked to it.
    """

    name: str
    identifier: UUID
    content: str
    attempt: int
    origin: ObservabilityLink | Missing = Missing


@final
class JobSpawn(State):
    """
    A new job to store.

    Attributes
    ----------
    name : str
        The registered name of the job.
    argument : str
        The argument of the job as JSON text.
    origin : ObservabilityLink | Missing
        The position of the scope which spawned the job, ``Missing`` when it was spawned
        outside of any scope.
    """

    name: str
    argument: str
    origin: ObservabilityLink | Missing = Missing


def _verified_limits(value: Mapping[str, float]) -> Mapping[str, float]:
    for name, time_limit in value.items():
        check_time_limit(name, time_limit)

    return value


def _verified_page(value: Pagination) -> Pagination:
    # the exact int an int subclass holds, the one a store writes into its statement
    check_page_limit(int.__index__(value.limit))
    return value


@final
class JobClaim(State):
    """
    A request for the job of any of the names which is claimable the longest.

    Attributes
    ----------
    runner : UUID
        Identifies the claim: only this runner may release it.
    limits : Mapping[str, float]
        The time limit in seconds of each name requested, finite, above 0 and at most
        ``MAXIMUM_TIME_LIMIT``.

    Raises
    ------
    ValidationError
        When a time limit is out of its range.
    """

    runner: UUID
    limits: Annotated[Mapping[str, float], Verifier(_verified_limits)]


@final
class JobClaimWait(State):
    """
    A wait until a job of any of the names may be claimable.

    Attributes
    ----------
    names : Set[str]
        The names of the jobs waited for, an empty set matches nothing.
    """

    names: Set[str]


@final
class JobFinish(State):
    """
    The release of a claim which finished the job.

    Attributes
    ----------
    kind : Literal["finished"]
        Identifies this outcome among the others.
    content : str
        The result of the job as JSON text.
    """

    kind: Literal["finished"] = "finished"
    content: str


@final
class JobFail(State):
    """
    The release of a claim which failed the job.

    Attributes
    ----------
    kind : Literal["failed"]
        Identifies this outcome among the others.
    detail : str | Missing
        The qualified name of the exception type which failed the job, never its message,
        or ``Missing`` when there is none.
    """

    kind: Literal["failed"] = "failed"
    detail: str | Missing = Missing


@final
class JobRetry(State):
    """
    The release of a claim which gives the job back to be claimed again after a failure.

    Attributes
    ----------
    kind : Literal["retried"]
        Identifies this outcome among the others.
    delay : float
        Seconds, by the clock of the store, before the job can be claimed again: finite, at
        least 0 and at most ``MAXIMUM_TIME_LIMIT``.
    detail : str | Missing
        The qualified name of the exception type of the failure being retried, never its
        message, or ``Missing`` when there is none.

    Raises
    ------
    ValidationError
        When the delay is out of its range.
    """

    kind: Literal["retried"] = "retried"
    delay: Annotated[float, Verifier(check_retry_delay)]
    detail: str | Missing = Missing


@final
class JobReturn(State):
    """
    The release of a claim which gives the job back without a failure.

    The job can be claimed again at once and the claim is not counted as a try, as when a
    runtime stops while the job runs. A return after the deadline of the claim is ignored:
    the claim counts as a try which timed out.

    Attributes
    ----------
    kind : Literal["returned"]
        Identifies this outcome among the others.
    """

    kind: Literal["returned"] = "returned"


type JobReleaseOutcome = JobFinish | JobFail | JobRetry | JobReturn


@final
class JobRelease(State):
    """
    The end of a claim, made by its runner.

    Attributes
    ----------
    runner : UUID
        The runner which made the claim.
    identifier : UUID
        The identifier of the job.
    outcome : JobReleaseOutcome
        How the claim ends.
    """

    runner: UUID
    identifier: UUID
    outcome: JobReleaseOutcome


@final
class JobCancel(State):
    """
    A request to cancel a job.

    Attributes
    ----------
    identifier : UUID
        The identifier of the job.
    """

    identifier: UUID


@final
class JobFetch(State):
    """
    A request for the outcome of a job.

    Attributes
    ----------
    identifier : UUID
        The identifier of the job.
    """

    identifier: UUID


@final
class JobOutcomeWait(State):
    """
    A wait until a job is settled.

    Attributes
    ----------
    identifier : UUID
        The identifier of the job.
    """

    identifier: UUID


# the outcome of a settled job, or Missing when the store does not hold it
type JobSettledOutcome = JobResult | JobError | JobCancelled | Missing

type JobFetchOutcome = JobSettledOutcome | JobPending


@final
class JobQuery(State):
    """
    A request for a page of jobs matching every given filter.

    Attributes
    ----------
    identifiers : Set[UUID] | None
        Identifiers, any of. ``None`` does not filter, an empty set matches nothing.
    names : Set[str] | None
        Registered names, any of. ``None`` does not filter, an empty set matches nothing.
    statuses : Set[JobStatus] | None
        Statuses, any of. ``None`` does not filter, an empty set matches nothing.
    pagination : Pagination
        The page requested, its limit from ``MINIMUM_PAGE_LIMIT`` to ``MAXIMUM_PAGE_LIMIT``.

    Raises
    ------
    ValidationError
        When the limit of the page is out of its range.
    """

    identifiers: Set[UUID] | None = None
    names: Set[str] | None = None
    statuses: Set[JobStatus] | None = None
    pagination: Annotated[Pagination, Verifier(_verified_page)]


@final
class JobSchedule(State):
    """
    A schedule held by the job store.

    It runs the job named ``name`` every ``period`` seconds, the first run ``delay`` seconds
    after it was scheduled or re-timed. It carries no argument, as ``JobSummary`` has none.

    Attributes
    ----------
    key : str
        The key of the schedule.
    name : str
        The registered name of the job it runs.
    period : float
        Seconds between the runs.
    delay : float
        Seconds from the time it was scheduled, or re-timed, to its first run.
    occurrence : UUID
        The identifier of its current occurrence: the job which is its next or running run,
        never settled. The time of the next run is the ``claimable`` of that job while it has
        no attempt, read through ``Jobs.query``.
    """

    key: str
    name: str
    period: float
    delay: float
    occurrence: UUID


@final
class JobSchedulePut(State):
    """
    A schedule to store, replacing the one of the same key.

    Attributes
    ----------
    key : str
        The key of the schedule, not empty.
    name : str
        The registered name of the job to run.
    argument : str
        The argument of the job as JSON text.
    period : float
        Seconds between the runs: finite, at least ``MINIMUM_SCHEDULE_PERIOD`` and at most
        ``MAXIMUM_TIME_LIMIT``.
    delay : float
        Seconds before the first run: finite, at least 0 and at most ``MAXIMUM_TIME_LIMIT``.

    Raises
    ------
    ValidationError
        When the key is empty, or the period or the delay is out of its range.
    """

    key: Annotated[str, Verifier(check_schedule_key)]
    name: str
    argument: str
    period: Annotated[float, Verifier(check_schedule_period)]
    delay: Annotated[float, Verifier(check_schedule_delay)] = 0.0


@final
class JobScheduleDrop(State):
    """
    A request to drop a schedule.

    Attributes
    ----------
    key : str
        The key of the schedule.
    """

    key: str


@final
class JobSchedulesQuery(State):
    """
    A request for a page of schedules matching every given filter.

    Attributes
    ----------
    keys : Set[str] | None
        Keys, any of. ``None`` does not filter, an empty set matches nothing.
    pagination : Pagination
        The page requested, its limit from ``MINIMUM_PAGE_LIMIT`` to ``MAXIMUM_PAGE_LIMIT``.

    Raises
    ------
    ValidationError
        When the limit of the page is out of its range.
    """

    keys: Set[str] | None = None
    pagination: Annotated[Pagination, Verifier(_verified_page)]


@final
class JobAttemptFinished(State):
    """
    The end of an attempt released with a result.

    The result finished the job, unless the job was settled already.

    Attributes
    ----------
    kind : Literal["finished"]
        Identifies this end among the others.
    ended : datetime
        When the attempt ended, by the clock of the store.
    """

    kind: Literal["finished"] = "finished"
    ended: datetime


@final
class JobAttemptFailed(State):
    """
    The end of an attempt released with a failure.

    The failure failed the job when the attempt was the last claim of a pending job and its
    deadline had not passed. Otherwise it is recorded on the attempt only, also for a release
    which gave the job back to be retried.

    Attributes
    ----------
    kind : Literal["failed"]
        Identifies this end among the others.
    ended : datetime
        When the attempt ended, by the clock of the store.
    detail : str | Missing
        The qualified name of the exception type of the failure, never its message, or
        ``Missing`` when there is none.
    """

    kind: Literal["failed"] = "failed"
    ended: datetime
    detail: str | Missing = Missing


@final
class JobAttemptRetried(State):
    """
    The end of an attempt which gave the job back to be claimed again after a failure.

    The job is claimable again from the time of its retry, as ``JobSummary.claimable`` holds
    until the next claim.

    Attributes
    ----------
    kind : Literal["retried"]
        Identifies this end among the others.
    ended : datetime
        When the attempt ended, by the clock of the store.
    detail : str | Missing
        The qualified name of the exception type of the failure being retried, never its
        message, or ``Missing`` when there is none.
    """

    kind: Literal["retried"] = "retried"
    ended: datetime
    detail: str | Missing = Missing


@final
class JobAttemptReturned(State):
    """
    The end of an attempt given back without a failure.

    The job could be claimed again at once, and the attempt is not counted as a try.

    Attributes
    ----------
    kind : Literal["returned"]
        Identifies this end among the others.
    ended : datetime
        When the attempt ended, by the clock of the store.
    """

    kind: Literal["returned"] = "returned"
    ended: datetime


type JobAttemptEnd = JobAttemptFinished | JobAttemptFailed | JobAttemptRetried | JobAttemptReturned


@final
class JobAttempt(State):
    """
    One claim of a job.

    The deadline of a claim is its start with the time limit of the name added. It is held
    by ``JobSummary.claimable`` while the claim is the last one of a pending job and has no
    end. A claim released after its deadline, or once a newer claim was made, is late: its
    release is recorded on the attempt, and settles the job only with a result. Two late
    releases record nothing: a return, and a result of a job which already failed.

    Attributes
    ----------
    runner : UUID
        Identifies the claim: a runtime uses a new runner for every claim, and only that
        runner may release it.
    started : datetime
        When the claim was made, by the clock of the store.
    end : JobAttemptEnd | Missing
        How the claim was released, ``Missing`` while it runs and when no release was
        recorded.
    """

    runner: UUID
    started: datetime
    end: JobAttemptEnd | Missing = Missing


@final
class JobSummary(State):
    """
    A stored job as listed, without its argument or outcome.

    Attributes
    ----------
    name : str
        The registered name of the job.
    identifier : UUID
        The identifier of the job.
    attempts : Sequence[JobAttempt]
        The claims of the job, oldest first.
    created : datetime
        When the job was recorded, by the clock of the store.
    claimable : datetime | Missing
        From when the job can be claimed, by the clock of the store, ``Missing`` exactly when
        it is settled - finished, failed or cancelled. Its creation time until its first
        claim, then the deadline of each claim, unless a release before that deadline gives
        the job back: the time of its retry after a ``JobRetry`` and the time it was given
        back after a ``JobReturn``. Claims hand out the job claimable the longest first.
    cancelled : datetime | Missing
        When the job was cancelled, by the clock of the store, ``Missing`` when it was not.
    schedule : str | Missing
        The key of the schedule which created the job, ``Missing`` for a job spawned directly.
    status : JobStatus
        Derived: ``"cancelled"`` when the job was cancelled, otherwise for a settled job
        ``"finished"`` when any attempt ended finished - a failure never settles a job
        through an attempt which is not the last, and a late result never ends an attempt
        of a failed job - and ``"failed"`` when none did. A job which is not settled is
        ``"claimed"`` while its last attempt has no end and ``claimable`` has not passed by
        the local clock, and ``"pending"`` otherwise.
    updated : datetime
        When the job last changed state, by the clock of the store, derived and never stored:
        the time it was cancelled when it was, the end of its first attempt which ended
        finished when it finished, and the end of its last attempt when it failed. For a job
        which is not settled the end of its last attempt, or without an end its deadline when
        it passed by the local clock - as ``status`` reads it - or its start, and the creation
        time of the job without attempts.
    """

    name: str
    identifier: UUID
    attempts: Sequence[JobAttempt]
    created: datetime
    claimable: datetime | Missing
    cancelled: datetime | Missing = Missing
    schedule: str | Missing = Missing

    @property
    def updated(self) -> datetime:
        if self.cancelled is not Missing:
            return self.cancelled

        if not self.attempts:
            return self.created

        last: JobAttempt = self.attempts[-1]
        match self.claimable:
            case missing.Missing:  # finished by its first finished attempt, failed by its last
                return min(
                    (
                        attempt.end.ended
                        for attempt in self.attempts
                        if isinstance(attempt.end, JobAttemptFinished)
                    ),
                    default=last.started if last.end is Missing else last.end.ended,
                )

            case claimable:
                if last.end is not Missing:
                    return last.end.ended

                # the deadline of the last attempt, which passed or not
                return claimable if claimable <= datetime.now(UTC) else last.started

    @property
    def status(self) -> JobStatus:
        if self.cancelled is not Missing:
            return "cancelled"

        match self.claimable:
            case missing.Missing:
                if any(isinstance(attempt.end, JobAttemptFinished) for attempt in self.attempts):
                    return "finished"

                return "failed"

            case claimable:
                if (
                    self.attempts
                    and self.attempts[-1].end is Missing
                    and claimable > datetime.now(UTC)
                ):
                    return "claimed"

                return "pending"
