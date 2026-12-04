__all__ = (
    "ContextException",
    "ContextMissing",
    "ContextStateMissing",
    "JobDecodeFailure",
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
