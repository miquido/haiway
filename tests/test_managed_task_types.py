import copy
import math
import pickle
from datetime import UTC, datetime, timedelta, timezone
from typing import Any, get_args

from pytest import mark, raises

from haiway import State
from haiway.context.managed import (
    StoredInterrupted,
    StoredRaised,
    StoredTimeLimit,
    StoredUnsupported,
    TaskCancelled,
    TaskError,
    TaskFailure,
    TaskInterrupted,
    TaskPreparationFailed,
    TaskRaised,
    TaskResult,
    TaskTimeLimitExceeded,
    TaskUnsupported,
)
from haiway.context.managed.outcomes import cancelled_result, task_error


class Result(State):
    n: int


FINISHED = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)


def result_of(content: Result | TaskFailure | None) -> TaskResult[Result | None]:
    return TaskResult(finished=FINISHED, content=content)


@mark.parametrize(
    "result",
    (
        result_of(Result(n=5)),
        result_of(TaskInterrupted()),
        result_of(TaskCancelled()),
    ),
)
def test_results_reject_attribute_assignment_and_deletion(
    result: TaskResult[Result | None],
) -> None:
    target: Any = result
    with raises(AttributeError):
        target.content = Result(n=6)
    with raises(AttributeError):
        target.finished = FINISHED
    with raises(AttributeError):
        del target.content
    assert copy.copy(result) == result
    assert copy.deepcopy(result) == result
    assert hash(copy.deepcopy(result)) == hash(result)


def test_result_keeps_its_data() -> None:
    failure = TaskRaised("builtins.ValueError")
    result = result_of(failure)

    assert result.finished == FINISHED
    assert result.content == failure
    assert result_of(Result(n=5)).content == Result(n=5)
    assert result_of(None).content is None


def test_result_content_narrows_against_the_error_types() -> None:
    def describe(result: TaskResult[Result]) -> str:
        match result.content:
            case TaskCancelled():
                return "cancelled"

            case TaskInterrupted():
                return "interrupted"

            case Result(n=n):
                return f"completed {n}"

            case _:
                return "failed"

    assert describe(TaskResult(finished=FINISHED, content=Result(n=2))) == "completed 2"
    assert describe(TaskResult(finished=FINISHED, content=TaskCancelled())) == "cancelled"
    assert describe(TaskResult(finished=FINISHED, content=TaskInterrupted())) == "interrupted"
    assert describe(TaskResult(finished=FINISHED, content=TaskUnsupported())) == "failed"


@mark.parametrize(
    "finished",
    (
        datetime(2026, 1, 1, 12, 0),
        datetime(2026, 1, 1, 12, 0, tzinfo=None),
    ),
)
def test_result_rejects_a_naive_finish_time(finished: datetime) -> None:
    with raises(ValueError, match="timezone-aware"):
        TaskResult(finished=finished, content=TaskCancelled())


def test_result_accepts_any_aware_finish_time() -> None:
    zone = timezone(timedelta(hours=2))

    assert TaskResult(finished=FINISHED.astimezone(zone), content=None).finished == FINISHED


@mark.parametrize(
    ("left", "right", "equal"),
    (
        (result_of(Result(n=5)), result_of(Result(n=5)), True),
        (result_of(Result(n=5)), result_of(Result(n=6)), False),
        (result_of(None), result_of(None), True),
        (result_of(None), result_of(TaskCancelled()), False),
        (
            result_of(TaskTimeLimitExceeded(1.0)),
            result_of(TaskTimeLimitExceeded(1.0)),
            True,
        ),
        (result_of(TaskInterrupted()), result_of(TaskUnsupported()), False),
        (result_of(TaskCancelled()), result_of(TaskCancelled()), True),
        (
            result_of(TaskCancelled()),
            TaskResult(finished=FINISHED + timedelta(seconds=1), content=TaskCancelled()),
            False,
        ),
    ),
)
def test_results_compare_by_content_and_finish_time(
    left: object,
    right: object,
    equal: bool,
) -> None:
    assert (left == right) is equal
    if equal:
        assert hash(left) == hash(right)


def test_result_is_not_equal_to_other_types() -> None:
    other: object = TaskCancelled()

    assert result_of(None) != other


@mark.parametrize(
    "result",
    (
        result_of(Result(n=1)),
        result_of(TaskUnsupported()),
        result_of(TaskCancelled()),
    ),
)
def test_results_have_a_readable_form(result: object) -> None:
    assert type(result).__name__ in repr(result)
    assert FINISHED.isoformat(sep=" ") in str(result)


def test_failed_results_which_are_equal_hash_alike() -> None:
    left = result_of(TaskTimeLimitExceeded(0.0))
    right = result_of(TaskTimeLimitExceeded(-0.0))

    assert left == right
    assert hash(left) == hash(right)


def test_failed_result_with_nan_limit_is_hashable() -> None:
    assert isinstance(hash(result_of(TaskTimeLimitExceeded(math.nan))), int)


_ERRORS: tuple[TaskError, ...] = (
    TaskRaised("builtins.ValueError"),
    TaskPreparationFailed("builtins.OSError"),
    TaskTimeLimitExceeded(1.5),
    TaskInterrupted(),
    TaskUnsupported(),
    TaskCancelled(),
)


def test_errors_are_exceptions_of_one_base() -> None:
    assert all(isinstance(error, TaskError) and isinstance(error, Exception) for error in _ERRORS)
    assert isinstance(TaskTimeLimitExceeded(1.0), TimeoutError)
    assert not isinstance(TaskRaised("x.Y"), TimeoutError)


def test_errors_keep_their_fields() -> None:
    assert TaskRaised("a.B").exception_type == "a.B"
    assert TaskPreparationFailed("a.C").exception_type == "a.C"
    assert TaskTimeLimitExceeded(0.25).time_limit == 0.25


@mark.parametrize("error", _ERRORS)
def test_errors_are_immutable(error: TaskError) -> None:
    target: Any = error
    with raises(AttributeError):
        target.args = ("x",)
    for field in ("exception_type", "time_limit"):
        if hasattr(error, field):
            with raises(AttributeError):
                setattr(target, field, "x")
            with raises(AttributeError):
                delattr(target, field)


@mark.parametrize("error", _ERRORS)
def test_errors_survive_being_raised_noted_copied_and_pickled(error: TaskError) -> None:
    try:
        raise error

    except TaskError as raised:
        raised.add_note("noted")
        assert raised is error
        assert raised.__notes__ == ["noted"]

    assert copy.copy(error) == error
    assert copy.deepcopy(error) == error
    assert pickle.loads(pickle.dumps(error)) == error


@mark.parametrize(
    ("left", "right", "equal"),
    (
        (TaskRaised("a.B"), TaskRaised("a.B"), True),
        (TaskRaised("a.B"), TaskRaised("a.C"), False),
        (TaskRaised("a.B"), TaskPreparationFailed("a.B"), False),
        (TaskTimeLimitExceeded(1.0), TaskTimeLimitExceeded(1.0), True),
        (TaskTimeLimitExceeded(1.0), TaskTimeLimitExceeded(2.0), False),
        (TaskInterrupted(), TaskInterrupted(), True),
        (TaskInterrupted(), TaskUnsupported(), False),
        (TaskCancelled(), TaskCancelled(), True),
    ),
)
def test_errors_compare_by_type_and_fields(left: TaskError, right: TaskError, equal: bool) -> None:
    assert (left == right) is equal
    if equal:
        assert hash(left) == hash(right)


@mark.parametrize("error", _ERRORS)
def test_errors_have_a_message_from_their_type_and_fields_only(error: TaskError) -> None:
    assert str(error)
    assert "secret" not in str(error) and "secret" not in repr(error)


def test_error_instances_narrow_the_content_of_a_result() -> None:
    for content in (*_ERRORS, Result(n=1), None):
        narrowed = result_of(content).content
        assert isinstance(narrowed, TaskError) is isinstance(content, TaskError)


def test_task_failure_is_the_closed_union_of_the_errors() -> None:
    assert set(get_args(TaskFailure.__value__)) == {type(error) for error in _ERRORS}
    assert all(issubclass(kind, TaskError) for kind in get_args(TaskFailure.__value__))


@mark.parametrize(
    ("failure", "time_limit", "expected"),
    (
        (StoredRaised(exception_type="x.Error"), None, TaskRaised("x.Error")),
        (StoredTimeLimit(), 2.5, TaskTimeLimitExceeded(2.5)),
        (StoredInterrupted(), None, TaskInterrupted()),
        (StoredUnsupported(), None, TaskUnsupported()),
    ),
)
def test_a_stored_failure_becomes_its_error(
    failure: Any,
    time_limit: float | None,
    expected: TaskError,
) -> None:
    assert task_error(failure, time_limit=time_limit) == expected


def test_a_time_limit_failure_of_a_task_without_a_limit_is_refused() -> None:
    with raises(ValueError):
        task_error(StoredTimeLimit(), time_limit=None)


def test_a_cancelled_result_holds_the_finish_time() -> None:
    assert cancelled_result(FINISHED) == result_of(TaskCancelled())
