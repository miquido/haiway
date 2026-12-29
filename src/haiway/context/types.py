from typing import final, override
from uuid import UUID

__all__ = (
    "ContextException",
    "ContextMissing",
    "ContextStateMissing",
    "JobDecodeFailure",
    "JobMissingException",
    "JobsMissing",
)


class ContextException(Exception):
    """
    Base exception raised from invalid context interactions.
    """


class ContextMissing(ContextException):
    """
    Exception raised when attempting to access a context that doesn't exist.
    """


class ContextStateMissing(ContextException):
    """
    Exception raised when attempting to access state that doesn't exist.
    """


class JobsMissing(ContextException):
    """
    Exception raised when jobs are used outside of any ``Jobs.scope``.
    """


class JobDecodeFailure(Exception):
    """
    Exception raised by ``Job.result`` when the stored result of a finished job cannot be
    decoded by this version.

    The message names the job identifier only, never the stored content: the original
    exception is its ``__cause__``.
    """


@final
class JobMissingException(Exception):
    """
    Raised by ``Job.result`` when the store does not hold the job.

    A store may remove settled jobs, as ``InMemoryJobsStore`` removes all but the latest ones,
    and a handle may name a job of another store.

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
        return f"Job {self.name} {self.identifier} is not held by the store"
