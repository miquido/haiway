from collections.abc import Mapping, Sequence, Set
from datetime import UTC, datetime
from typing import Literal, final
from uuid import UUID

from haiway.attributes import State
from haiway.context.observability import ObservabilityLink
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
    "JobContentRejected",
    "JobError",
    "JobException",
    "JobFail",
    "JobFetch",
    "JobFetchOutcome",
    "JobFinish",
    "JobPending",
    "JobQuery",
    "JobRelease",
    "JobReleaseOutcome",
    "JobRequest",
    "JobResult",
    "JobRetry",
    "JobReturn",
    "JobSpawn",
    "JobStatus",
    "JobSummary",
)


type JobStatus = Literal["pending", "claimed", "failed", "finished", "cancelled"]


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
        passed their deadline without a release count, claims given back with ``JobReturn`` do
        not.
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


@final
class JobClaim(State):
    """
    A request for the oldest claimable job of any of the names.

    Attributes
    ----------
    runner : UUID
        Identifies the claim: only this runner may release it.
    limits : Mapping[str, float]
        The time limit in seconds of each name requested, finite, above 0 and at most
        ``MAXIMUM_TIME_LIMIT``.
    """

    runner: UUID
    limits: Mapping[str, float]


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
    """

    kind: Literal["retried"] = "retried"
    delay: float
    detail: str | Missing = Missing


@final
class JobReturn(State):
    """
    The release of a claim which gives the job back without a failure.

    The job can be claimed again at once and the claim is not counted as a try, as when a
    runtime stops while the job runs.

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
        The runner which made the last claim of the job.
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


type JobFetchOutcome = JobResult | JobError | JobCancelled | JobPending | Missing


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
        The page requested.
    """

    identifiers: Set[UUID] | None = None
    names: Set[str] | None = None
    statuses: Set[JobStatus] | None = None
    pagination: Pagination


@final
class JobAttemptFinished(State):
    """
    The end of an attempt which finished the job.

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
    The end of an attempt which failed the job.

    Attributes
    ----------
    kind : Literal["failed"]
        Identifies this end among the others.
    ended : datetime
        When the attempt ended, by the clock of the store.
    detail : str | Missing
        The qualified name of the exception type which failed the job, never its message,
        or ``Missing`` when there is none.
    """

    kind: Literal["failed"] = "failed"
    ended: datetime
    detail: str | Missing = Missing


@final
class JobAttemptRetried(State):
    """
    The end of an attempt which gave the job back to be claimed again.

    Attributes
    ----------
    kind : Literal["retried"]
        Identifies this end among the others.
    ended : datetime
        When the attempt ended, by the clock of the store.
    detail : str | Missing
        The qualified name of the exception type of the failure being retried, never its
        message, or ``Missing`` when there is none.
    retry : datetime
        When the job can be claimed again, by the clock of the store.
    """

    kind: Literal["retried"] = "retried"
    ended: datetime
    detail: str | Missing = Missing
    retry: datetime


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

    Attributes
    ----------
    runner : UUID
        Identifies the claim: a runtime uses a new runner for every claim, and only that
        runner may release it.
    started : datetime
        When the claim was made, by the clock of the store.
    deadline : datetime
        When the claim expires, by the clock of the store. Once it passed without a release
        the job can be claimed again.
    end : JobAttemptEnd | Missing
        How the claim ended, ``Missing`` while it runs and after it expired without a release.
    """

    runner: UUID
    started: datetime
    deadline: datetime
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
    cancelled : datetime | Missing
        When the job was cancelled, by the clock of the store, ``Missing`` when it was not.
    status : JobStatus
        ``"cancelled"`` when the job was cancelled, otherwise derived from the last attempt:
        ``"pending"`` without attempts, ``"claimed"`` while
        the last attempt has no end and its deadline has not passed by the local clock, and
        ``"pending"`` once
        it has, ``"finished"`` when it ended finished, ``"failed"`` when it ended failed and
        ``"pending"`` when it ended retried or returned.
    updated : datetime
        When the job last changed state, by the clock of the store, derived and never stored:
        the time it was cancelled when it was, otherwise for the last attempt the time it
        ended, or its deadline when it has no end and the deadline has passed by the local
        clock - as ``status`` reads it - or the time it started, and the creation time of the
        job without attempts.
    """

    name: str
    identifier: UUID
    attempts: Sequence[JobAttempt]
    created: datetime
    cancelled: datetime | Missing = Missing

    @property
    def updated(self) -> datetime:
        if self.cancelled is not Missing:
            return self.cancelled

        if not self.attempts:
            return self.created

        attempt: JobAttempt = self.attempts[-1]
        if attempt.end is not Missing:
            return attempt.end.ended

        return attempt.deadline if attempt.deadline <= datetime.now(UTC) else attempt.started

    @property
    def status(self) -> JobStatus:
        if self.cancelled is not Missing:
            return "cancelled"

        if not self.attempts:
            return "pending"

        attempt: JobAttempt = self.attempts[-1]
        match attempt.end:
            case JobAttemptFinished():
                return "finished"

            case JobAttemptFailed():
                return "failed"

            case JobAttemptRetried() | JobAttemptReturned():
                return "pending"

            case missing.Missing:
                return "claimed" if attempt.deadline > datetime.now(UTC) else "pending"
