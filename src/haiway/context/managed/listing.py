from collections.abc import Set
from datetime import datetime
from typing import TYPE_CHECKING, Literal, final
from uuid import UUID

from haiway.attributes import State
from haiway.context.managed.types import checks, require_aware

__all__ = (
    "TaskFilter",
    "TaskKeyset",
    "TaskStatusFilter",
    "TaskSummary",
    "TaskSummaryFinished",
    "TaskSummaryUnfinished",
    "TaskTimeBefore",
    "TaskTimeBetween",
    "TaskTimeFrom",
    "TaskTimeRange",
    "TasksFinished",
    "TasksUnfinished",
)


def _check_task_time_from(
    checked: TaskTimeFrom,
    /,
) -> None:
    require_aware(checked.start, name="start", owner="TaskTimeFrom")


@final
class TaskTimeFrom(State):
    """
    Time range from a moment on.


    Parameters
    ----------
    start : datetime
        Inclusive bound, timezone-aware.

    Raises
    ------
    ValueError
        When ``start`` is naive.
    """

    bound: Literal["from"] = "from"
    start: datetime

    if not TYPE_CHECKING:
        __init__, updating, __replace__ = checks(_check_task_time_from)


def _check_task_time_before(
    checked: TaskTimeBefore,
    /,
) -> None:
    require_aware(checked.end, name="end", owner="TaskTimeBefore")


@final
class TaskTimeBefore(State):
    """
    Time range up to a moment.


    Parameters
    ----------
    end : datetime
        Exclusive bound, timezone-aware.

    Raises
    ------
    ValueError
        When ``end`` is naive.
    """

    bound: Literal["before"] = "before"
    end: datetime

    if not TYPE_CHECKING:
        __init__, updating, __replace__ = checks(_check_task_time_before)


def _check_task_time_between(
    checked: TaskTimeBetween,
    /,
) -> None:
    require_aware(checked.start, name="start", owner="TaskTimeBetween")
    require_aware(checked.end, name="end", owner="TaskTimeBetween")
    if checked.start >= checked.end:
        raise ValueError("TaskTimeBetween start has to be earlier than end")


@final
class TaskTimeBetween(State):
    """
    Time range between two moments.


    Parameters
    ----------
    start : datetime
        Inclusive bound, timezone-aware.
    end : datetime
        Exclusive bound, timezone-aware, later than ``start``.

    Raises
    ------
    ValueError
        When a bound is naive or ``start`` is not earlier than ``end``.
    """

    bound: Literal["between"] = "between"
    start: datetime
    end: datetime

    if not TYPE_CHECKING:
        __init__, updating, __replace__ = checks(_check_task_time_between)


type TaskTimeRange = TaskTimeFrom | TaskTimeBefore | TaskTimeBetween


@final
class TasksUnfinished(State):
    """
    Filter for tasks which are not finished.

    Parameters
    ----------
    statuses : Set[Literal["queued", "running", "retry_pending"]]
        The statuses to match. An empty set matches no task.
    """

    status: Literal["unfinished"] = "unfinished"
    statuses: Set[Literal["queued", "running", "retry_pending"]]


@final
class TasksFinished(State):
    """
    Filter for finished tasks.

    Parameters
    ----------
    outcomes : Set[Literal["completed", "failed", "cancelled"]]
        The outcomes to match. An empty set matches no task.
    finished : TaskTimeRange | None, default=None
        Range of the finish time. When absent, any finish time matches.
    """

    status: Literal["finished"] = "finished"
    outcomes: Set[Literal["completed", "failed", "cancelled"]]
    finished: TaskTimeRange | None = None


type TaskStatusFilter = TasksUnfinished | TasksFinished


@final
class TaskFilter(State):
    """
    Conditions a listed task has to meet, every given part at once.

    Creation and finish times are the listing timestamps of the store, which with a
    database store is the clock of the database server and can differ from the caller's.

    Parameters
    ----------
    names : Set[str] | None, default=None
        Registered names. When absent, every name matches.
    status : TaskStatusFilter | None, default=None
        Status or outcome. When absent, every status matches.
    created : TaskTimeRange | None, default=None
        Creation time. When absent, any time matches.

    Notes
    -----
    An empty set in ``names``, ``statuses`` or ``outcomes`` matches no task.
    """

    names: Set[str] | None = None
    status: TaskStatusFilter | None = None
    created: TaskTimeRange | None = None


@final
class TaskSummaryUnfinished(State):
    """
    Status of a listed task which is not finished.

    Parameters
    ----------
    status : Literal["queued", "running", "retry_pending"]
        The status of the task.
    """

    status: Literal["queued", "running", "retry_pending"]


def _check_task_summary_finished(
    checked: TaskSummaryFinished,
    /,
) -> None:
    require_aware(checked.finished, name="finished", owner="TaskSummaryFinished")


@final
class TaskSummaryFinished(State):
    """
    Finished status of a listed task.


    Parameters
    ----------
    outcome : Literal["completed", "failed", "cancelled"]
        The kind of the outcome.
    finished : datetime
        Finish time as the listing timestamp of the store, timezone-aware.

    Raises
    ------
    ValueError
        When ``finished`` is naive.
    """

    status: Literal["finished"] = "finished"
    outcome: Literal["completed", "failed", "cancelled"]
    finished: datetime

    if not TYPE_CHECKING:
        __init__, updating, __replace__ = checks(_check_task_summary_finished)


def _check_task_summary(
    checked: TaskSummary,
    /,
) -> None:
    require_aware(checked.created, name="created", owner="TaskSummary")
    if checked.attempts < 0:
        raise ValueError(f"TaskSummary attempts has to be at least 0: {checked.attempts}")

    if checked.attempts == 0:
        match checked.status:
            case TaskSummaryUnfinished() as status:
                if status.status == "retry_pending":
                    raise ValueError("A retry pending TaskSummary has at least 1 attempt")

            case TaskSummaryFinished() as status:
                if status.outcome != "cancelled":
                    raise ValueError("A completed or failed TaskSummary has at least 1 attempt")


@final
class TaskSummary(State):
    """
    What a listing returns per task, and nothing else of the task.


    Parameters
    ----------
    identifier : UUID
        Identifier of the task.
    name : str
        Registered name of the task.
    status : TaskSummaryUnfinished | TaskSummaryFinished
        Status, with the outcome kind and the finish time when finished.
    attempts : int
        The number of counted attempts, at least 0.
    created : datetime
        Creation time as the listing timestamp of the store, timezone-aware.

    Raises
    ------
    ValueError
        When ``created`` is naive, ``attempts`` is below 0, or ``attempts`` is 0 with a
        status of ``retry_pending`` or finished with outcome ``completed`` or ``failed``.
    """

    identifier: UUID
    name: str
    status: TaskSummaryUnfinished | TaskSummaryFinished
    attempts: int
    created: datetime

    if not TYPE_CHECKING:
        __init__, updating, __replace__ = checks(_check_task_summary)


def _check_task_keyset(
    checked: TaskKeyset,
    /,
) -> None:
    require_aware(checked.created, name="created", owner="TaskKeyset")


@final
class TaskKeyset(State):
    """
    Position of a task in the listing order, which as JSON is the page token.


    Parameters
    ----------
    created : datetime
        Creation time of the task, timezone-aware.
    identifier : UUID
        Identifier of the task.

    Raises
    ------
    ValueError
        When ``created`` is naive.
    """

    created: datetime
    identifier: UUID

    if not TYPE_CHECKING:
        __init__, updating, __replace__ = checks(_check_task_keyset)
