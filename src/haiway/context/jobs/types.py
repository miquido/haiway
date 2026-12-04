from asyncio import CancelledError
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Final, Literal, final
from uuid import UUID

from haiway.attributes import State
from haiway.context.observability import ObservabilityLink
from haiway.types import Missing

__all__ = (
    "JobAttempt",
    "JobAttemptEnd",
    "JobAttemptFailed",
    "JobAttemptFinished",
    "JobAttemptRetried",
    "JobError",
    "JobException",
    "JobRequest",
    "JobResult",
    "JobRetry",
    "JobStatus",
    "JobSummary",
)


type JobStatus = Literal["pending", "claimed", "failed", "finished", "cancelled"]

# the detail of the outcome of a cancelled job, the same as of a job cancelled by the shutdown
JOB_CANCELLED_DETAIL: Final[str] = CancelledError.__qualname__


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
        The argument of the job as the JSON text it was recorded with.
    attempt : int
        The number of this claim of the job, ``1`` for the first. Claims which passed their
        deadline without a release count as well.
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
class JobRetry(State):
    """
    A job given back to its store by the runner of its last claim, to be claimed again.

    Attributes
    ----------
    identifier : UUID
        The identifier of the job.
    delay : float
        Seconds, by the clock of the store, before the job can be claimed again.
    detail : str | Missing
        The qualified name of the exception type of the failure being retried, never its
        message, or ``Missing`` when there is none.
    """

    identifier: UUID
    delay: float
    detail: str | Missing = Missing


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


type JobAttemptEnd = JobAttemptFinished | JobAttemptFailed | JobAttemptRetried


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
        When the job was cancelled, by the clock of the store, whether or not any attempt
        started, ``Missing`` for a job which was not. Only a job which was neither finished nor
        failed can be cancelled. The attempt running at that time ends only when its runner
        releases it, as failed with ``"CancelledError"``.
    status : JobStatus
        Derived: ``"cancelled"`` when ``cancelled`` is set. Otherwise from the last attempt:
        ``"pending"`` without attempts, ``"claimed"`` while the last attempt has no end and its
        deadline has not passed by the local clock, and ``"pending"`` once it has,
        ``"finished"`` when it ended finished, ``"failed"`` when it ended failed and
        ``"pending"`` when it ended retried.
    """

    name: str
    identifier: UUID
    attempts: Sequence[JobAttempt]
    created: datetime
    cancelled: datetime | Missing = Missing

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

            case _:  # retried, or still running
                if attempt.end is Missing and attempt.deadline > datetime.now(UTC):
                    return "claimed"

                return "pending"
