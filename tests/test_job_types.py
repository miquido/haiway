from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest

from haiway.context.jobs.types import (
    JobAttempt,
    JobAttemptEnd,
    JobAttemptFailed,
    JobAttemptFinished,
    JobAttemptRetried,
    JobStatus,
    JobSummary,
)
from haiway.types import Missing

NOW = datetime(2026, 12, 4, 12, 0, tzinfo=UTC)


def summary(*attempts: JobAttempt) -> JobSummary:
    return JobSummary(name="a", identifier=uuid4(), attempts=attempts, created=NOW)


def attempt(
    end: JobAttemptEnd | Missing = Missing,
    *,
    deadline: datetime = NOW,
) -> JobAttempt:
    return JobAttempt(runner=uuid4(), started=NOW, deadline=deadline, end=end)


def test_status_without_attempts_is_pending() -> None:
    assert summary().status == "pending"


def test_status_of_an_open_attempt_follows_its_deadline() -> None:
    now: datetime = datetime.now(UTC)
    assert summary(attempt(deadline=now + timedelta(hours=1))).status == "claimed"
    assert summary(attempt(deadline=now - timedelta(hours=1))).status == "pending"


@pytest.mark.parametrize(
    ("end", "status"),
    [
        (JobAttemptFinished(ended=NOW), "finished"),
        (JobAttemptFailed(ended=NOW, detail="ValueError"), "failed"),
        (JobAttemptRetried(ended=NOW, retry=NOW), "pending"),
    ],
)
def test_status_of_an_ended_attempt_follows_its_end(
    end: JobAttemptEnd,
    status: JobStatus,
) -> None:
    # the end is the only input: every instant of the attempt is equal
    assert summary(attempt(end)).status == status


def test_status_follows_the_last_attempt_only() -> None:
    now: datetime = datetime.now(UTC)
    retried: JobAttempt = attempt(JobAttemptRetried(ended=NOW, retry=NOW))
    assert summary(retried, attempt(JobAttemptFailed(ended=NOW))).status == "failed"
    assert summary(attempt(JobAttemptFailed(ended=NOW)), retried).status == "pending"
    assert summary(retried, attempt(deadline=now + timedelta(hours=1))).status == "claimed"


@pytest.mark.parametrize(
    "end",
    [
        Missing,
        JobAttemptFinished(ended=NOW),
        JobAttemptFailed(ended=NOW),
        JobAttemptFailed(ended=NOW, detail="ValueError"),
        JobAttemptRetried(ended=NOW, retry=NOW + timedelta(seconds=5)),
        JobAttemptRetried(ended=NOW, detail="TimeoutError", retry=NOW + timedelta(seconds=5)),
    ],
)
def test_summary_round_trips_through_json(end: JobAttemptEnd | Missing) -> None:
    original: JobSummary = summary(attempt(end), attempt(JobAttemptFinished(ended=NOW)))

    restored: JobSummary = JobSummary.from_json(original.to_json())

    assert restored == original
    assert restored.attempts[0].end == end


def test_summary_round_trips_through_json_ignoring_extra() -> None:
    original: JobSummary = summary(
        attempt(JobAttemptRetried(ended=NOW, detail="ValueError", retry=NOW)),
        attempt(JobAttemptFailed(ended=NOW)),
        attempt(JobAttemptFinished(ended=NOW)),
    )

    restored: JobSummary = JobSummary.from_json(original.to_json(), ignore_extra=True)

    assert restored == original


def test_status_of_a_cancelled_job_is_cancelled_whatever_its_attempts() -> None:
    now: datetime = datetime.now(UTC)
    running: JobAttempt = attempt(deadline=now + timedelta(hours=1))

    assert summary().updating(cancelled=NOW).status == "cancelled"
    assert summary(running).updating(cancelled=NOW).status == "cancelled"
    assert (
        summary(attempt(JobAttemptRetried(ended=NOW, retry=NOW))).updating(cancelled=NOW).status
        == "cancelled"
    )
