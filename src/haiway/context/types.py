__all__ = (
    "ContextException",
    "ContextMissing",
    "ContextStateMissing",
    "JobDecodeFailure",
    "JobNotFound",
    "JobNotListed",
    "JobStoreFailure",
    "JobsClosed",
    "JobsError",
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


class JobsError(Exception):
    """
    Base of the exceptions the caller-facing API of jobs raises.

    Raised from ``Jobs.spawn``, ``Jobs.lookup`` and ``Jobs.listing`` and from the operations of
    ``Job``. The failure of a job itself is never one of them, it is a ``JobError``.
    """


class JobsMissing(JobsError, ContextException):
    """
    Exception raised when attempting to use jobs outside of a runtime block.
    """


class JobsClosed(JobsError):
    """
    Exception raised when a runtime is closed, or no longer serves, and an operation of it
    cannot be answered.
    """


class JobDecodeFailure(JobsError):
    """
    Exception raised when the stored outcome of a finished job cannot be decoded by this version.

    The message names the job identifier only, never the stored content: the original
    exception is its ``__cause__``.
    """


class JobNotFound(JobsError, LookupError):
    """
    Exception raised when the store no longer holds a job which an operation asks about.
    """


class JobNotListed(JobsError, ValueError):
    """
    Exception raised when a job is not registered, or another job is registered under its
    name, as of the moment the runtime was entered, so what the operation needs of the job is
    unknown.
    """


class JobStoreFailure(JobsError):
    """
    Exception raised when an operation of the job store, called for a caller, failed.

    The message names the operation only, never what the backend reported: the original
    exception is its ``__cause__``.
    """
