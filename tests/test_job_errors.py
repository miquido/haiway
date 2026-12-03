import pickle
from typing import get_args
from uuid import UUID, uuid4

from pytest import mark, raises

from haiway.context.jobs import (
    JobError,
    JobFailure,
    JobFailureReason,
    JobInterrupted,
    JobPreparationFailed,
    JobRaised,
    JobTimeLimitExceeded,
)
from haiway.context.jobs.errors import job_error
from haiway.types import Missing

IDENTIFIER: UUID = uuid4()


@mark.parametrize(
    ("reason", "error"),
    (
        ("raised", JobRaised),
        ("preparation_failed", JobPreparationFailed),
        ("time_limit_exceeded", JobTimeLimitExceeded),
        ("interrupted", JobInterrupted),
    ),
)
def test_every_reason_gives_its_error(reason: JobFailureReason, error: type[JobError]) -> None:
    converted = job_error(
        JobFailure(
            name="work",
            identifier=IDENTIFIER,
            reason=reason,
            detail="ValueError" if reason == "raised" else Missing,
        )
    )

    assert type(converted) is error
    assert converted.name == "work"
    assert converted.identifier == IDENTIFIER


def test_every_reason_is_covered() -> None:
    # the conversion above is exhaustive over the reasons the store contract names
    assert set(get_args(JobFailureReason.__value__)) == {
        "raised",
        "preparation_failed",
        "time_limit_exceeded",
        "interrupted",
    }


def test_raised_carries_the_type_of_the_exception() -> None:
    converted = job_error(
        JobFailure(name="work", identifier=IDENTIFIER, reason="raised", detail="KeyError")
    )

    assert isinstance(converted, JobRaised)
    assert converted.exception_type == "KeyError"
    assert "KeyError" in str(converted)


@mark.parametrize(
    ("reason", "detail"),
    (
        ("raised", Missing),
        ("interrupted", "KeyError"),
        ("preparation_failed", "KeyError"),
        ("time_limit_exceeded", "KeyError"),
    ),
)
def test_a_failure_has_a_detail_exactly_when_it_raised(
    reason: JobFailureReason,
    detail: str | Missing,
) -> None:
    with raises(ValueError):
        JobFailure(name="work", identifier=IDENTIFIER, reason=reason, detail=detail)

    with raises(ValueError):
        JobFailure.from_mapping(
            {"name": "work", "identifier": IDENTIFIER, "reason": reason}
            | ({} if detail is Missing else {"detail": detail})
        )


def test_errors_share_one_base() -> None:
    for error in (
        JobRaised,
        JobPreparationFailed,
        JobTimeLimitExceeded,
        JobInterrupted,
    ):
        assert issubclass(error, JobError)

    assert issubclass(JobError, Exception)


def test_messages_name_the_job() -> None:
    assert "work" in str(JobInterrupted("work", IDENTIFIER))
    assert str(IDENTIFIER) in str(JobTimeLimitExceeded("work", IDENTIFIER))


def test_errors_survive_pickling() -> None:
    error = pickle.loads(pickle.dumps(JobRaised("work", IDENTIFIER, "KeyError")))

    assert isinstance(error, JobRaised)
    assert error.name == "work"
    assert error.identifier == IDENTIFIER
    assert error.exception_type == "KeyError"


def test_errors_can_be_raised_and_caught_by_base() -> None:
    with raises(JobError):
        raise JobTimeLimitExceeded("work", IDENTIFIER)
