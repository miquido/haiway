from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Literal, final
from uuid import UUID

from haiway.attributes import State
from haiway.types import Missing

__all__ = (
    "JobAttempt",
    "JobError",
    "JobRequest",
    "JobResult",
    "JobStatus",
    "JobSummary",
)


type JobStatus = Literal["pending", "claimed", "failed", "finished"]


class JobException(Exception):
    def __init__(
        self,
        name: str,
        identifier: UUID,
        /,
        *details: str,
    ) -> None:
        super().__init__(name, identifier, *details)
        self.name: str = name
        self.identifier: UUID = identifier

    def __str__(self) -> str:
        return f"Job {self.name} {self.identifier} failed"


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
        if self.detail is Missing:
            return JobException(self.name, self.identifier)

        else:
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
        The result of the job as JSON text, ``"null"`` for a job returning ``None``.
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
    """

    name: str
    identifier: UUID
    content: str


@final
class JobAttempt(State):
    """
    One claim of a job.

    Attributes
    ----------
    runner : UUID
        Identifies the runtime which made the claim.
    started : datetime
        When the claim was made, by the clock of the store.
    deadline : datetime
        When the claim expires, by the clock of the store. Once it passed without a release
        the job can be claimed again.
    """

    runner: UUID
    started: datetime
    deadline: datetime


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
    updated : datetime
        When the job was last changed, by the clock of the store.
    finished : datetime | Missing
        When the job finished, by the clock of the store, ``Missing`` until then.
    status : JobStatus
        Derived from the other attributes: ``"finished"`` once ``finished`` is set,
        ``"pending"`` without attempts, ``"failed"`` when the job changed after its last
        attempt started, ``"claimed"`` while the deadline of its last attempt has not passed
        by the local clock, and ``"pending"`` again once it has.
    """

    name: str
    identifier: UUID
    attempts: Sequence[JobAttempt]
    created: datetime
    updated: datetime
    finished: datetime | Missing = Missing

    @property
    def status(self) -> JobStatus:
        if self.finished is not Missing:
            return "finished"

        if not self.attempts:
            return "pending"

        attempt: JobAttempt = self.attempts[-1]
        if self.updated > attempt.started:
            return "failed"

        if attempt.deadline > datetime.now(UTC):
            return "claimed"

        return "pending"
