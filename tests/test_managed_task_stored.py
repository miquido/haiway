import copy
import json
import math
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

from pytest import approx, mark, raises

from haiway import State
from haiway.attributes import ValidationError
from haiway.context import ObservabilityLink
from haiway.context.managed import (
    AttemptCancelled,
    AttemptCompleted,
    AttemptEnd,
    AttemptFailed,
    AttemptRetried,
    ClaimedAttempt,
    ClaimedInterrupted,
    ClaimedTask,
    LeasedCoordination,
    LeaseRenewal,
    LeaseState,
    LeaseTimings,
    NewTask,
    StoredCancelled,
    StoredCompleted,
    StoredFailed,
    StoredFinished,
    StoredQueued,
    StoredRetryPending,
    StoredRunning,
    StoredStatus,
    StoredTask,
)
from haiway.context.managed.stored import (
    StoredAttemptFailure,
    StoredFailure,
    StoredInterrupted,
    StoredPreparationFailed,
    StoredRaised,
    StoredTimeLimit,
    StoredUnsupported,
)

_TRACEPARENT = "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01"
_RAISED = StoredRaised(exception_type="builtins.ValueError")


def _task() -> NewTask:
    return NewTask(
        identifier=UUID(int=1),
        name="r",
        argument='{"n":1}',
        time_limit=None,
        origin=None,
    )


def _stored(
    status: StoredStatus,
    *failures: StoredAttemptFailure,
) -> StoredTask:
    return StoredTask(task=_task(), status=status, failures=failures)


_FINISHED = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
_COMPLETED = StoredFinished(outcome=StoredCompleted(result="null"), finished=_FINISHED)
_FAILED = StoredFinished(outcome=StoredFailed(failure=_RAISED), finished=_FINISHED)
_CANCELLED = StoredFinished(outcome=StoredCancelled(), finished=_FINISHED)


def test_stored_finished_requires_an_aware_finish_time() -> None:
    with raises(ValueError, match="timezone-aware"):
        StoredFinished(outcome=StoredCancelled(), finished=datetime(2026, 1, 1))
    with raises(ValueError, match="timezone-aware"):
        _CANCELLED.updating(finished=datetime(2026, 1, 1))


def test_stored_finished_round_trips_with_its_finish_time() -> None:
    assert StoredFinished.from_json(_COMPLETED.to_json()) == _COMPLETED


def test_stored_task_rejects_retry_pending_without_failures() -> None:
    with raises(ValueError, match="retry pending"):
        StoredTask(task=_task(), status=StoredRetryPending(), failures=())


def test_stored_task_accepts_the_statuses_which_need_no_failure() -> None:
    for status in (StoredQueued(), StoredRunning(cancel_requested=False), _COMPLETED, _FAILED):
        assert _stored(status).status == status

    assert _stored(_CANCELLED, _RAISED).status == _CANCELLED


def test_stored_task_from_json_rejects_retry_pending_without_failures() -> None:
    payload = json.loads(_stored(StoredRetryPending(), _RAISED).to_json())
    payload["failures"] = []

    with raises(ValueError, match="retry pending"):
        StoredTask.from_json(json.dumps(payload))


def test_stored_task_from_json_status_outside_literal_has_validation_cause() -> None:
    payload = StoredTask(task=_task(), status=StoredQueued(), failures=()).to_json()

    with raises(ValueError) as caught:
        StoredTask.from_json(payload.replace('"queued"', '"waiting"'))

    assert isinstance(caught.value.__cause__, ValidationError)


def test_stored_task_direct_status_outside_literal_is_a_validation_error() -> None:
    bad: Any = "waiting"

    with raises(ValidationError):
        StoredQueued(status=bad)


def test_stored_task_check_holds_when_nested_in_a_decoded_value() -> None:
    class Holder(State):
        task: StoredTask

    valid = Holder(task=_stored(StoredRetryPending(), _RAISED))
    assert Holder.from_json(valid.to_json()) == valid

    payload = json.loads(valid.to_json())
    payload["task"]["failures"] = []
    with raises(ValueError, match="retry pending"):
        Holder.from_json(json.dumps(payload))


def test_stored_task_unsupported_is_carried_by_the_outcome_alone() -> None:
    unsupported = StoredFinished(
        outcome=StoredFailed(failure=StoredUnsupported()), finished=_FINISHED
    )
    task = _stored(unsupported, StoredInterrupted())
    assert StoredTask.from_json(task.to_json()) == task

    unsupported_failure: Any = StoredUnsupported()
    with raises(ValidationError):
        StoredTask(task=_task(), status=StoredQueued(), failures=(unsupported_failure,))


@mark.parametrize(
    "task",
    (
        _stored(StoredQueued()),
        _stored(StoredQueued(), _RAISED, StoredInterrupted()),
        _stored(StoredRunning(cancel_requested=True), StoredTimeLimit(time_limit=1)),
        _stored(StoredRetryPending(), _RAISED),
        _stored(_COMPLETED, _RAISED),
        _stored(_FAILED),
        _stored(_CANCELLED),
        _stored(_CANCELLED, _RAISED),
    ),
)
def test_stored_task_round_trips(task: StoredTask) -> None:
    assert StoredTask.from_json(task.to_json()) == task


@mark.parametrize(
    "status",
    (
        StoredQueued(),
        StoredRunning(cancel_requested=True),
        StoredRetryPending(),
        _COMPLETED,
        _FAILED,
        _CANCELLED,
    ),
)
def test_stored_status_union_round_trip(status: StoredStatus) -> None:
    class Holder(State):
        status: StoredStatus

    decoded = Holder.from_json(Holder(status=status).to_json())

    assert decoded.status == status
    assert type(decoded.status) is type(status)


@mark.parametrize(
    "failure",
    (
        _RAISED,
        StoredPreparationFailed(exception_type="x.Y"),
        StoredTimeLimit(time_limit=0.5),
        StoredInterrupted(),
        StoredUnsupported(),
    ),
)
def test_stored_failed_round_trip(failure: StoredFailure) -> None:
    outcome = StoredFailed(failure=failure)
    decoded = StoredFailed.from_json(outcome.to_json())

    assert decoded == outcome
    assert type(decoded.failure) is type(failure)


@mark.parametrize("build", (AttemptCompleted, StoredCompleted))
@mark.parametrize("result", ("null", "{}", '{"n":1,"nested":{"a":[1,2]}}'))
def test_completed_result_accepts_an_object_or_null(
    build: type[AttemptCompleted] | type[StoredCompleted], result: str
) -> None:
    assert build(result=result).result == result
    assert build.from_json(build(result=result).to_json()).result == result


@mark.parametrize(
    "end",
    (
        AttemptCompleted(result="null"),
        AttemptRetried(failure=_RAISED, delay=0.5),
        AttemptRetried(failure=StoredInterrupted(), delay=0.0),
        AttemptFailed(failure=StoredTimeLimit(time_limit=1.0)),
        AttemptCancelled(),
    ),
)
def test_attempt_end_union_round_trip(end: AttemptEnd) -> None:
    class Holder(State):
        end: AttemptEnd

    decoded = Holder.from_json(Holder(end=end).to_json())

    assert decoded.end == end
    assert type(decoded.end) is type(end)


def test_attempt_end_cannot_carry_unsupported() -> None:
    with raises(ValueError):
        AttemptRetried.from_json('{"end":"retried","failure":{"kind":"unsupported"},"delay":1}')
    with raises(ValueError):
        AttemptFailed.from_json('{"end":"failed","failure":{"kind":"unsupported"}}')


@mark.parametrize(
    "claimed",
    (
        ClaimedAttempt(task=_task(), attempt=1),
        ClaimedInterrupted(task=_task(), attempt=2, cancel_requested=True),
    ),
)
def test_claimed_task_union_round_trip(claimed: ClaimedTask) -> None:
    class Holder(State):
        claimed: ClaimedTask

    decoded = Holder.from_json(Holder(claimed=claimed).to_json())

    assert decoded.claimed == claimed
    assert type(decoded.claimed) is type(claimed)


def test_lease_renewal_round_trip() -> None:
    leases: Mapping[UUID, LeaseState] = {uuid4(): "held", uuid4(): "cancel_requested"}
    renewal = LeaseRenewal(leases=leases)

    assert LeaseRenewal.from_json(renewal.to_json()) == renewal
    with raises(ValueError):
        LeaseRenewal.from_json(f'{{"leases":{{"{uuid4()}":"expired"}}}}')


def test_leased_coordination_round_trip() -> None:
    coordination = LeasedCoordination(timings=LeaseTimings(lease=30, renewal=10, polling=1))

    assert LeasedCoordination.from_json(coordination.to_json()) == coordination
    assert coordination.coordination == "leased"


@mark.parametrize(
    ("lease", "renewal", "polling", "setting"),
    (
        (0, 1, 1, "lease"),
        (math.inf, 1, 1, "lease"),
        (math.nan, 1, 1, "lease"),
        (-1, 1, 1, "lease"),
        (10, 10, 1, "renewal"),
        (10, 11, 1, "renewal"),
        (10, 5.5, 1, "renewal"),
        (10, 0, 1, "renewal"),
        (10, math.nan, 1, "renewal"),
        (10, 5, 0, "polling"),
        (10, 5, math.nan, "polling"),
        (10, 5, math.inf, "polling"),
    ),
)
def test_lease_timings_reject_values_out_of_range(
    lease: float, renewal: float, polling: float, setting: str
) -> None:
    with raises(ValueError, match=setting):
        LeaseTimings(lease=lease, renewal=renewal, polling=polling)


def test_lease_timings_accept_a_renewal_of_at_most_half_the_lease() -> None:
    assert LeaseTimings(lease=10, renewal=5, polling=1).renewal == 5


@mark.parametrize(
    ("lease", "renewal", "call_timeout", "margin", "deadline"),
    (
        (10, 5, 2.5, 1.25, 8.75),
        (1.0, 0.3, 0.3, 0.175, 0.825),
        (8, 1, 1, 1.75, 6.25),
        (0.6, 0.2, 0.2, 0.1, 0.5),
    ),
)
def test_lease_timings_derive_the_call_timeout_the_margin_and_the_deadline(
    lease: float, renewal: float, call_timeout: float, margin: float, deadline: float
) -> None:
    timings = LeaseTimings(lease=lease, renewal=renewal, polling=1)

    assert timings.call_timeout == approx(call_timeout)
    assert timings.margin == approx(margin)
    assert timings.deadline == approx(deadline)
    # the deadline falls inside the lease, and a call times out before it
    assert timings.call_timeout < timings.deadline < timings.lease


def test_lease_timings_are_checked_when_decoded() -> None:
    with raises(ValueError, match="renewal"):
        LeaseTimings.from_json('{"lease":1,"renewal":1,"polling":1}')


def test_new_task_round_trip() -> None:
    task = _task()

    assert NewTask.from_json(task.to_json()) == task


_VALID_TASK = _stored(StoredQueued())
_BAD_UPDATES: tuple[tuple[Any, dict[str, Any]], ...] = (
    (_VALID_TASK, {"status": StoredRetryPending()}),
    (LeaseTimings(lease=10, renewal=5, polling=1), {"renewal": 10}),
    (LeaseTimings(lease=10, renewal=5, polling=1), {"lease": math.nan}),
    (LeaseTimings(lease=10, renewal=5, polling=1), {"polling": 0}),
    (ClaimedAttempt(task=_task(), attempt=1), {"attempt": 0}),
    (ClaimedInterrupted(task=_task(), attempt=1, cancel_requested=False), {"attempt": -1}),
    (AttemptRetried(failure=_RAISED, delay=1), {"delay": math.nan}),
    (AttemptRetried(failure=_RAISED, delay=1), {"delay": -1}),
)


@mark.parametrize(("value", "changes"), _BAD_UPDATES)
def test_updating_and_replace_are_checked(value: Any, changes: dict[str, Any]) -> None:
    with raises(ValueError):
        value.updating(**changes)
    with raises(ValueError):
        copy.replace(value, **changes)


def test_updating_and_replace_accept_valid_values() -> None:
    task = _stored(StoredQueued())

    assert task.updating(status=StoredRunning(cancel_requested=True)).status == StoredRunning(
        cancel_requested=True
    )
    assert copy.replace(task, status=StoredRetryPending(), failures=(_RAISED,)).status == (
        StoredRetryPending()
    )
    assert StoredCompleted(result="null").updating(result="{}").result == "{}"
    assert ClaimedAttempt(task=_task(), attempt=1).updating(attempt=3).attempt == 3


@mark.parametrize("claimed", (0, -1))
def test_claims_reject_attempt_below_one(claimed: int) -> None:
    with raises(ValueError, match="attempt"):
        ClaimedAttempt(task=_task(), attempt=claimed)
    with raises(ValueError, match="attempt"):
        ClaimedInterrupted(task=_task(), attempt=claimed, cancel_requested=False)


@mark.parametrize("delay", (math.nan, math.inf, -0.1))
def test_attempt_retried_rejects_delay_out_of_range(delay: float) -> None:
    with raises(ValueError, match="delay"):
        AttemptRetried(failure=_RAISED, delay=delay)


def test_new_task_round_trip_with_origin() -> None:
    task = _task().updating(
        origin=ObservabilityLink(
            trace_id=UUID(int=3),
            scope_id=UUID(int=4),
            trace_context={
                "traceparent": "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01"
            },
        )
    )
    decoded = NewTask.from_json(task.to_json())

    assert decoded == task
    assert decoded.origin is not None
    assert decoded.origin.trace_id == UUID(int=3)


class _StoredAttemptHolder(State):
    failure: StoredAttemptFailure


class _FailureHolder(State):
    failure: StoredFailure


_ATTEMPT_FAILURES: tuple[StoredAttemptFailure, ...] = (
    StoredRaised(exception_type="builtins.ValueError"),
    StoredPreparationFailed(exception_type="builtins.ValueError"),
    StoredTimeLimit(time_limit=1.5),
    StoredInterrupted(),
)


@mark.parametrize("failure", _ATTEMPT_FAILURES)
def test_stored_attempt_failure_union_round_trip(failure: StoredAttemptFailure) -> None:
    decoded = _StoredAttemptHolder.from_json(_StoredAttemptHolder(failure=failure).to_json())

    assert decoded.failure == failure
    assert type(decoded.failure) is type(failure)


@mark.parametrize("failure", (*_ATTEMPT_FAILURES, StoredUnsupported()))
def test_stored_failure_union_round_trip(failure: StoredFailure) -> None:
    decoded = _FailureHolder.from_json(_FailureHolder(failure=failure).to_json())

    assert decoded.failure == failure
    assert type(decoded.failure) is type(failure)


def test_stored_attempt_failure_does_not_accept_unsupported() -> None:
    with raises(ValueError):
        _StoredAttemptHolder.from_json('{"failure":{"kind":"unsupported"}}')


def test_stored_failure_kind_is_closed() -> None:
    with raises(ValueError):
        _FailureHolder.from_json(
            '{"failure":{"kind":"other","exception_type":"builtins.ValueError"}}'
        )


@mark.parametrize(
    ("payload", "expected"),
    (
        (
            '{"kind":"raised","exception_type":"builtins.ValueError"}',
            StoredRaised(exception_type="builtins.ValueError"),
        ),
        (
            '{"kind":"preparation","exception_type":"builtins.OSError"}',
            StoredPreparationFailed(exception_type="builtins.OSError"),
        ),
        ('{"kind":"time_limit","time_limit":0.5}', StoredTimeLimit(time_limit=0.5)),
        ('{"kind":"interrupted"}', StoredInterrupted()),
        ('{"kind":"unsupported"}', StoredUnsupported()),
    ),
)
def test_stored_failed_decodes_the_recorded_forms(payload: str, expected: StoredFailure) -> None:
    decoded = StoredFailed.from_json(f'{{"failure":{payload}}}')

    assert decoded.failure == expected
    assert type(decoded.failure) is type(expected)
    assert json.loads(decoded.to_json())["failure"] == json.loads(payload)
