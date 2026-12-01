from collections.abc import Callable
from datetime import datetime
from math import isfinite
from typing import TYPE_CHECKING, Any, Generic, Literal, TypeVar, cast, final

from haiway.attributes import State

__all__ = (
    "TaskCancelAnswer",
    "TaskCancellation",
    "TaskCancelled",
    "TaskError",
    "TaskFailure",
    "TaskInterrupted",
    "TaskOutcomeKind",
    "TaskPreparationFailed",
    "TaskRaised",
    "TaskResult",
    "TaskStatus",
    "TaskTimeLimitExceeded",
    "TaskUnfinishedStatus",
    "TaskUnsupported",
    "TaskUnsupportedPolicy",
)


def require_aware(
    value: datetime,
    *,
    name: str,
    owner: str,
) -> None:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{owner} {name} has to be timezone-aware")


def require_delay(
    value: float,
    *,
    name: str,
    owner: str,
) -> None:
    if not isfinite(value) or value < 0:
        raise ValueError(f"{owner} {name} has to be finite and at least 0: {value}")


def require_time_limit(
    value: float,
    *,
    name: str,
    owner: str,
) -> None:
    if isinstance(value, bool) or not isfinite(value) or value <= 0:
        raise ValueError(f"{owner} {name} has to be finite and above 0: {value}")


def checks[Checked: State](
    check: Callable[[Checked], None],
    /,
) -> tuple[Callable[..., None], Callable[..., Checked], Callable[..., Checked]]:
    # the `__init__`, `updating` and `__replace__` of a State which has to hold something
    # across its attributes: checked when constructed, also when decoded or nested in a
    # decoded value, and when copied by `updating` or `copy.replace`
    def __init__(self: Checked, **kwargs: Any) -> None:
        State.__init__(self, **kwargs)
        check(self)

    def updating(self: Checked, **kwargs: Any) -> Checked:
        updated: Checked = cast(Checked, State.updating(self, **kwargs))
        check(updated)
        return updated

    return (__init__, updating, updating)


type TaskUnfinishedStatus = Literal["queued", "running", "retry_pending"]

type TaskOutcomeKind = Literal["completed", "failed", "cancelled"]

# what a store answers to a cancel which did not finish the task at once
type TaskCancelAnswer = Literal["pending", "finished"]

type TaskUnsupportedPolicy = Literal["leave", "fail"]

type TaskStatus = TaskUnfinishedStatus | Literal["finished"]

type TaskCancellation = Literal["cancelled"] | TaskCancelAnswer


class TaskError(Exception):
    """
    Base of the errors a managed task ends with.

    ``TaskResult.content`` holds one when the task did not return a value. Instances are
    immutable and equal when they have the same type and the same fields, so the results
    of one task built by different handles and runtimes are equal. A message built from
    them never contains the message or the arguments of an exception the task raised.
    """

    __slots__ = ()

    def __eq__(
        self,
        other: object,
    ) -> bool:
        if not isinstance(other, TaskError) or type(other) is not type(self):
            return NotImplemented

        return self.args == other.args

    def __hash__(self) -> int:
        return hash((type(self), self.args))

    def __setattr__(
        self,
        name: str,
        value: Any,
    ) -> None:
        if name == "args":
            raise AttributeError("A task error is immutable")

        super().__setattr__(name, value)


@final
class TaskRaised(TaskError):
    """
    Error of an attempt whose function, or the exit of its attempt scope, raised.

    Parameters
    ----------
    exception_type : str
        ``__module__`` and ``__qualname__`` of the exception joined by ``.``. Neither the
        message nor the traceback of the exception is kept.
    """

    def __init__(
        self,
        exception_type: str,
    ) -> None:
        super().__init__(exception_type)

    @property
    def exception_type(self) -> str:
        """Type of the exception which was raised."""
        return self.args[0]

    def __str__(self) -> str:
        return f"Managed task raised {self.exception_type}"


@final
class TaskPreparationFailed(TaskError):
    """
    Error of an attempt which could not be prepared.

    Parameters
    ----------
    exception_type : str
        ``__module__`` and ``__qualname__`` of the exception raised while preparing the
        attempt, joined by ``.``. Neither the message nor the traceback is kept.
    """

    def __init__(
        self,
        exception_type: str,
    ) -> None:
        super().__init__(exception_type)

    @property
    def exception_type(self) -> str:
        """Type of the exception which was raised."""
        return self.args[0]

    def __str__(self) -> str:
        return f"Managed task preparation raised {self.exception_type}"


@final
class TaskTimeLimitExceeded(TaskError, TimeoutError):
    """
    Error of an attempt whose time limit elapsed first.

    Parameters
    ----------
    time_limit : float
        The limit in seconds, as given at spawn.
    """

    def __init__(
        self,
        time_limit: float,
    ) -> None:
        super().__init__(time_limit)

    @property
    def time_limit(self) -> float:
        """The limit in seconds."""
        return self.args[0]

    def __str__(self) -> str:
        return f"Managed task exceeded its time limit of {self.time_limit} s"


@final
class TaskInterrupted(TaskError):
    """
    Error of an attempt which did not end through the task: its runtime stopped without
    closing, its lease expired, or its body was cancelled although no cancel was requested.
    Carries nothing.
    """

    def __str__(self) -> str:
        return "Managed task attempt was interrupted"


@final
class TaskUnsupported(TaskError):
    """
    Error of a task whose registered name the failing runtime does not list.

    Only the attempt recorded by a store when it fails an unsupported task ends with it,
    it is never retried. Carries nothing, the name being the task's.
    """

    def __str__(self) -> str:
        return "Managed task is not supported by the runtime"


@final
class TaskCancelled(TaskError):
    """Error of a task cancelled through ``cancel()``. Carries nothing."""

    def __str__(self) -> str:
        return "Managed task was cancelled"


type TaskFailure = (
    TaskRaised
    | TaskPreparationFailed
    | TaskTimeLimitExceeded
    | TaskInterrupted
    | TaskUnsupported
    | TaskCancelled
)
"""
The errors a task ends with, closed, for an exhaustive ``match`` over ``TaskResult.content``.
Every one is a ``TaskError``.
"""

Result_co = TypeVar("Result_co", bound=State | None, covariant=True)


def _check_task_result(
    checked: TaskResult[State | None],
    /,
) -> None:
    require_aware(checked.finished, name="finished", owner="TaskResult")


@final
class TaskResult(State, Generic[Result_co]):  # noqa: UP046 - PEP 695 parameters are inferred invariant (pyright #9351)
    """
    Result of a finished task: when it finished and what it ended with.

    Narrow ``content`` with ``isinstance(content, TaskError)``: an instance is the error the
    task ended with, anything else is the value the task returned.

    Parameters
    ----------
    finished : datetime
        Finish time of the task as fixed by its store, timezone-aware.
    content : Result_co | TaskFailure
        The value decoded from the store, or the error the task ended with: the error
        of its last attempt, or ``TaskCancelled``. Read only, which keeps the result type
        covariant.

    Raises
    ------
    ValueError
        When ``finished`` is naive.
    """

    finished: datetime
    content: Result_co | TaskFailure

    if not TYPE_CHECKING:
        __init__, updating, __replace__ = checks(_check_task_result)
