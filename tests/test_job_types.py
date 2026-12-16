from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest

from haiway.context.jobs.checks import (
    MAXIMUM_TIME_LIMIT,
    MINIMUM_SCHEDULE_PERIOD,
    check_schedule_delay,
    check_schedule_key,
    check_schedule_period,
)
from haiway.context.jobs.types import (
    JobAttempt,
    JobAttemptEnd,
    JobAttemptFailed,
    JobAttemptFinished,
    JobAttemptRetried,
    JobAttemptReturned,
    JobSchedule,
    JobScheduleDrop,
    JobSchedulePut,
    JobSchedulesQuery,
    JobStatus,
    JobSummary,
)
from haiway.types import Missing
from haiway.utils.pagination import Pagination

NOW = datetime(2026, 12, 4, 12, 0, tzinfo=UTC)
LATER = NOW + timedelta(seconds=5)


def summary(
    *attempts: JobAttempt,
    claimable: datetime | Missing = NOW,
    cancelled: datetime | Missing = Missing,
) -> JobSummary:
    return JobSummary(
        name="a",
        identifier=uuid4(),
        attempts=attempts,
        created=NOW,
        claimable=claimable,
        cancelled=cancelled,
    )


def attempt(
    end: JobAttemptEnd | Missing = Missing,
    *,
    started: datetime = NOW,
) -> JobAttempt:
    return JobAttempt(runner=uuid4(), started=started, end=end)


def test_status_without_attempts_is_pending() -> None:
    assert summary().status == "pending"


def test_status_of_an_open_attempt_follows_the_claimable_time() -> None:
    now: datetime = datetime.now(UTC)
    assert summary(attempt(), claimable=now + timedelta(hours=1)).status == "claimed"
    assert summary(attempt(), claimable=now - timedelta(hours=1)).status == "pending"


def test_status_of_a_job_waiting_for_its_retry_is_pending() -> None:
    later: datetime = datetime.now(UTC) + timedelta(hours=1)
    retried: JobAttempt = attempt(JobAttemptRetried(ended=NOW))

    assert summary(retried, claimable=later).status == "pending"


def test_status_of_a_pending_job_whose_last_attempt_failed_late_is_pending() -> None:
    # a failure released after the deadline is recorded on the attempt only
    assert summary(attempt(JobAttemptFailed(ended=LATER)), claimable=NOW).status == "pending"


@pytest.mark.parametrize(
    ("end", "status"),
    [
        (JobAttemptFinished(ended=NOW), "finished"),
        (JobAttemptFailed(ended=NOW, detail="ValueError"), "failed"),
    ],
)
def test_status_of_a_settled_job_follows_its_attempts(
    end: JobAttemptEnd,
    status: JobStatus,
) -> None:
    assert summary(attempt(end), claimable=Missing).status == status


def test_status_of_a_settled_job_is_finished_when_any_attempt_finished() -> None:
    # a late success finishes the job while a newer attempt may still end failed
    finished: JobAttempt = attempt(JobAttemptFinished(ended=LATER))
    failed: JobAttempt = attempt(JobAttemptFailed(ended=NOW, detail="ValueError"))

    assert summary(finished, failed, claimable=Missing).status == "finished"
    assert summary(finished, attempt(), claimable=Missing).status == "finished"


def test_status_of_a_cancelled_job_is_cancelled_whatever_its_attempts() -> None:
    assert (
        summary(attempt(JobAttemptFinished(ended=NOW)), claimable=Missing, cancelled=LATER).status
        == "cancelled"
    )


def test_updated_follows_the_state_of_the_job() -> None:
    now: datetime = datetime.now(UTC)
    later: datetime = now + timedelta(hours=1)
    earlier: datetime = now - timedelta(hours=1)
    assert summary().updated == NOW
    assert summary(attempt(started=earlier), claimable=later).updated == earlier
    assert summary(attempt(started=earlier - timedelta(hours=1)), claimable=earlier).updated == (
        earlier
    )
    assert summary(attempt(JobAttemptRetried(ended=earlier)), claimable=later).updated == earlier
    assert summary(claimable=Missing, cancelled=LATER).updated == LATER


def test_updated_of_a_finished_job_is_the_end_of_its_first_finished_attempt() -> None:
    first: JobAttempt = attempt(JobAttemptFinished(ended=NOW))
    second: JobAttempt = attempt(JobAttemptFinished(ended=LATER))
    assert summary(second, first, claimable=Missing).updated == NOW
    assert summary(first, attempt(JobAttemptFailed(ended=LATER)), claimable=Missing).updated == (
        NOW
    )


def test_updated_of_a_failed_job_is_the_end_of_its_last_attempt() -> None:
    failed: JobAttempt = attempt(JobAttemptFailed(ended=LATER, detail="ValueError"))

    assert summary(attempt(JobAttemptFailed(ended=NOW)), failed, claimable=Missing).updated == (
        LATER
    )


@pytest.mark.parametrize(
    "end",
    [
        Missing,
        JobAttemptFinished(ended=NOW),
        JobAttemptFailed(ended=NOW),
        JobAttemptFailed(ended=NOW, detail="ValueError"),
        JobAttemptRetried(ended=NOW),
        JobAttemptRetried(ended=NOW, detail="TimeoutError"),
        JobAttemptReturned(ended=NOW),
    ],
)
@pytest.mark.parametrize("claimable", [NOW, Missing], ids=["pending", "settled"])
def test_summary_round_trips_through_json(
    end: JobAttemptEnd | Missing,
    claimable: datetime | Missing,
) -> None:
    original: JobSummary = summary(
        attempt(end),
        attempt(JobAttemptFinished(ended=NOW)),
        claimable=claimable,
    )

    restored: JobSummary = JobSummary.from_json(original.to_json())

    assert restored == original
    assert restored.attempts[0].end == end
    assert restored.claimable == claimable


def test_summary_round_trips_through_json_ignoring_extra() -> None:
    original: JobSummary = summary(
        attempt(JobAttemptRetried(ended=NOW, detail="ValueError")),
        attempt(JobAttemptFailed(ended=NOW)),
        attempt(JobAttemptFinished(ended=NOW)),
        claimable=Missing,
    )

    restored: JobSummary = JobSummary.from_json(original.to_json(), ignore_extra=True)

    assert restored == original


def test_status_of_a_job_whose_last_attempt_was_returned_is_pending() -> None:
    returned: JobAttempt = attempt(JobAttemptReturned(ended=NOW))

    assert summary(returned).status == "pending"
    assert summary(attempt(JobAttemptFailed(ended=NOW)), returned).status == "pending"


def test_summary_schedule_defaults_to_missing_and_is_kept() -> None:
    assert summary().schedule is Missing

    scheduled: JobSummary = JobSummary(
        name="a",
        identifier=uuid4(),
        attempts=(),
        created=NOW,
        claimable=NOW,
        schedule="nightly",
    )

    assert scheduled.schedule == "nightly"
    assert JobSummary.from_json(scheduled.to_json()) == scheduled


def test_schedule_records_round_trip_through_json() -> None:
    schedule: JobSchedule = JobSchedule(
        key="nightly",
        name="a",
        period=60.0,
        delay=5.0,
        occurrence=uuid4(),
    )
    put: JobSchedulePut = JobSchedulePut(key="nightly", name="a", argument="{}", period=60.0)
    drop: JobScheduleDrop = JobScheduleDrop(key="nightly")
    query: JobSchedulesQuery = JobSchedulesQuery(pagination=Pagination.of(limit=10))

    assert put.delay == 0.0
    assert query.keys is None
    assert JobSchedule.from_json(schedule.to_json()) == schedule
    assert JobSchedulePut.from_json(put.to_json()) == put
    assert JobScheduleDrop.from_json(drop.to_json()) == drop
    assert JobSchedulesQuery.from_json(query.to_json()) == query


def test_schedule_key_check_rejects_an_empty_key() -> None:
    check_schedule_key("a")

    with pytest.raises(ValueError):
        check_schedule_key("")


@pytest.mark.parametrize("period", [MINIMUM_SCHEDULE_PERIOD, 60.0, MAXIMUM_TIME_LIMIT])
def test_schedule_period_check_accepts(period: float) -> None:
    check_schedule_period(period)


@pytest.mark.parametrize(
    "period",
    [
        MINIMUM_SCHEDULE_PERIOD / 2,
        0.0,
        -1.0,
        MAXIMUM_TIME_LIMIT + 1,
        float("nan"),
        float("inf"),
        float("-inf"),
        True,
    ],
)
def test_schedule_period_check_rejects(period: float) -> None:
    with pytest.raises(ValueError):
        check_schedule_period(period)


@pytest.mark.parametrize("delay", [0.0, 60.0, MAXIMUM_TIME_LIMIT])
def test_schedule_delay_check_accepts(delay: float) -> None:
    check_schedule_delay(delay)


@pytest.mark.parametrize(
    "delay",
    [-0.001, MAXIMUM_TIME_LIMIT + 1, float("nan"), float("inf"), float("-inf"), True],
)
def test_schedule_delay_check_rejects(delay: float) -> None:
    with pytest.raises(ValueError):
        check_schedule_delay(delay)
