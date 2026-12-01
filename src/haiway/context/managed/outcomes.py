from datetime import datetime

from haiway.attributes import State
from haiway.context.managed.stored import (
    StoredCancelled,
    StoredCompleted,
    StoredFailed,
    StoredFailure,
    StoredFinished,
    StoredInterrupted,
    StoredPreparationFailed,
    StoredQueued,
    StoredRaised,
    StoredRetryPending,
    StoredRunning,
    StoredTask,
    StoredTimeLimit,
    StoredUnsupported,
)
from haiway.context.managed.types import (
    TaskCancelled,
    TaskFailure,
    TaskInterrupted,
    TaskPreparationFailed,
    TaskRaised,
    TaskResult,
    TaskTimeLimitExceeded,
    TaskUnsupported,
)

__all__ = (
    "cancelled_result",
    "exception_type_name",
    "stored_result",
    "task_error",
    "task_result",
)


def exception_type_name(
    exception: BaseException,
    /,
) -> str:
    return f"{type(exception).__module__}.{type(exception).__qualname__}"


def task_error(
    failure: StoredFailure,
    /,
    *,
    time_limit: float | None,
) -> TaskFailure:
    # the one place where a stored failure becomes the error of a result. The time limit is
    # the one of the task, which a time limit failure is of
    match failure:
        case StoredRaised(exception_type=exception_type):
            return TaskRaised(exception_type)

        case StoredPreparationFailed(exception_type=exception_type):
            return TaskPreparationFailed(exception_type)

        case StoredTimeLimit():
            if time_limit is None:
                raise ValueError("A time limit failure is stored for a task without a time limit")

            return TaskTimeLimitExceeded(time_limit)

        case StoredInterrupted():
            return TaskInterrupted()

        case StoredUnsupported():
            return TaskUnsupported()


def cancelled_result(
    finished: datetime,
    /,
) -> TaskResult[State | None]:
    return TaskResult(
        finished=finished,
        content=TaskCancelled(),
    )


def task_result(
    finished: StoredFinished,
    /,
    *,
    result: type[State] | type[None],
    time_limit: float | None,
) -> TaskResult[State | None]:
    # derives the result of a finished task from what its store fixed, the one place results
    # are built, so that every handle sees equal ones
    content: State | TaskFailure | None
    match finished.outcome:
        case StoredCompleted(result=text):
            if result is type(None):
                if text != "null":
                    raise ValueError("The stored result of a task returning None has to be null")

                content = None

            else:
                content = result.from_json(text)

        case StoredFailed(failure=failure):
            content = task_error(failure, time_limit=time_limit)

        case StoredCancelled():
            return cancelled_result(finished.finished)

    return TaskResult(
        finished=finished.finished,
        content=content,
    )


def stored_result(
    stored: StoredTask,
    /,
    *,
    result: type[State] | type[None],
) -> TaskResult[State | None] | None:
    # none while the task is not finished
    match stored.status:
        case StoredFinished() as finished:
            return task_result(finished, result=result, time_limit=stored.task.time_limit)

        case StoredQueued() | StoredRunning() | StoredRetryPending():
            return None
