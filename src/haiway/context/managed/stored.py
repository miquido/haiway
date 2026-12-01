from collections.abc import Mapping, Sequence
from datetime import datetime
from math import isfinite
from typing import TYPE_CHECKING, Literal, final
from uuid import UUID

from haiway.attributes import State
from haiway.context.managed.types import checks, require_aware
from haiway.context.observability import ObservabilityLink

__all__ = (
    "AttemptCancelled",
    "AttemptCompleted",
    "AttemptEnd",
    "AttemptFailed",
    "AttemptRetried",
    "ClaimedAttempt",
    "ClaimedInterrupted",
    "ClaimedTask",
    "LeaseRenewal",
    "LeaseState",
    "LeaseTimings",
    "LeasedCoordination",
    "NewTask",
    "StoredAttemptFailure",
    "StoredCancelled",
    "StoredCompleted",
    "StoredFailed",
    "StoredFailure",
    "StoredFinished",
    "StoredInterrupted",
    "StoredPreparationFailed",
    "StoredQueued",
    "StoredRaised",
    "StoredRetryPending",
    "StoredRunning",
    "StoredStatus",
    "StoredTask",
    "StoredTimeLimit",
    "StoredUnsupported",
)


@final
class StoredRaised(State):
    """
    Failure of an attempt whose function, or the exit of its attempt scope, raised.

    Parameters
    ----------
    exception_type : str
        ``__module__`` and ``__qualname__`` of the exception joined by ``.``. Neither the
        message nor the traceback of the exception is recorded.
    """

    kind: Literal["raised"] = "raised"
    exception_type: str


@final
class StoredPreparationFailed(State):
    """
    Failure of an attempt which could not be prepared.

    Parameters
    ----------
    exception_type : str
        ``__module__`` and ``__qualname__`` of the exception joined by ``.``. Neither the
        message nor the traceback of the exception is recorded.
    """

    kind: Literal["preparation"] = "preparation"
    exception_type: str


@final
class StoredTimeLimit(State):
    """
    Failure of an attempt whose time limit elapsed first.

    Parameters
    ----------
    time_limit : float
        The limit in seconds, as given at spawn.
    """

    kind: Literal["time_limit"] = "time_limit"
    time_limit: float


@final
class StoredInterrupted(State):
    """
    Failure of an attempt which did not end through the task: its runtime stopped without
    closing, or its body was cancelled although no cancel was requested. Carries nothing.
    """

    kind: Literal["interrupted"] = "interrupted"


@final
class StoredUnsupported(State):
    """
    Failure of a task whose registered name the failing runtime does not list.

    Only the attempt recorded by a store when it fails an unsupported task ends with it,
    it is never retried. Carries nothing, the name being the task's.
    """

    kind: Literal["unsupported"] = "unsupported"


type StoredAttemptFailure = (
    StoredRaised | StoredPreparationFailed | StoredTimeLimit | StoredInterrupted
)

type StoredFailure = StoredAttemptFailure | StoredUnsupported


@final
class StoredQueued(State):
    """
    Status of a task waiting for its due moment.
    """

    status: Literal["queued"] = "queued"


@final
class StoredRunning(State):
    """
    Status of a task whose attempt is leased by a runtime.

    Parameters
    ----------
    cancel_requested : bool
        Whether a cancel was requested for the running attempt.
    """

    status: Literal["running"] = "running"
    cancel_requested: bool


@final
class StoredRetryPending(State):
    """
    Status of a task waiting for the due moment of its next attempt.
    """

    status: Literal["retry_pending"] = "retry_pending"


@final
class StoredCompleted(State):
    """
    Completed outcome of a stored task.


    Parameters
    ----------
    result : str
        JSON of the returned ``State``, or ``"null"``.
    """

    outcome: Literal["completed"] = "completed"
    result: str


@final
class StoredFailed(State):
    """
    Failed outcome of a stored task.

    Parameters
    ----------
    failure : StoredFailure
        Why the last attempt failed, ``StoredUnsupported`` for a task failed as unsupported.
    """

    outcome: Literal["failed"] = "failed"
    failure: StoredFailure


@final
class StoredCancelled(State):
    """
    Cancelled outcome of a stored task.
    """

    outcome: Literal["cancelled"] = "cancelled"


def _check_stored_finished(
    checked: StoredFinished,
    /,
) -> None:
    require_aware(checked.finished, name="finished", owner="StoredFinished")


@final
class StoredFinished(State):
    """
    Status of a task which has its outcome.

    Parameters
    ----------
    outcome : StoredCompleted | StoredFailed | StoredCancelled
        The outcome of the task.
    finished : datetime
        Finish time as fixed by the store, timezone-aware.

    Raises
    ------
    ValueError
        When ``finished`` is naive.
    """

    status: Literal["finished"] = "finished"
    outcome: StoredCompleted | StoredFailed | StoredCancelled
    finished: datetime

    if not TYPE_CHECKING:
        __init__, updating, __replace__ = checks(_check_stored_finished)


type StoredStatus = StoredQueued | StoredRunning | StoredRetryPending | StoredFinished


def _check_new_task(
    checked: NewTask,
    /,
) -> None:
    time_limit: float | None = checked.time_limit
    if time_limit is not None and (not isfinite(time_limit) or time_limit <= 0):
        raise ValueError(f"NewTask time_limit has to be finite and above 0: {time_limit}")


@final
class NewTask(State):
    """
    A task as a runtime inserts it into a store.

    Parameters
    ----------
    identifier : UUID
        Identifier of the task.
    name : str
        Registered name of the task.
    argument : str
        JSON of the argument ``State``.
    time_limit : float | None
        Seconds per attempt, ``None`` when not limited, otherwise finite and above 0.
    origin : ObservabilityLink | None
        Position of the spawning scope, ``None`` for a spawn outside any scope.

    Raises
    ------
    ValueError
        When ``time_limit`` is given and is not finite or not above 0.
    """

    identifier: UUID
    name: str
    argument: str
    time_limit: float | None
    origin: ObservabilityLink | None

    if not TYPE_CHECKING:
        __init__, updating, __replace__ = checks(_check_new_task)


def _check_attempt_number(
    attempt: int,
    owner: str,
) -> None:
    if attempt < 1:
        raise ValueError(f"{owner} attempt has to be at least 1: {attempt}")


def _check_stored_task(
    checked: StoredTask,
    /,
) -> None:
    if isinstance(checked.status, StoredRetryPending) and not checked.failures:
        raise ValueError("A retry pending StoredTask has at least 1 failure")


@final
class StoredTask(State):
    """
    What a store holds for a registered task.

    A retry pending task has at least one failure: the check is made at construction, also
    when decoded or nested in another decoded value. Nothing else has to agree, the
    final failure of a failed task being carried by its outcome.

    Parameters
    ----------
    task : NewTask
        The task as inserted.
    status : StoredStatus
        The status of the task.
    failures : Sequence[StoredAttemptFailure]
        The failures of the counted attempts which failed, in number order, not the last
        attempt of a failed task, which its outcome carries. The number of failures is the
        number of counted attempts of a task which is not finished.

    Raises
    ------
    ValueError
        When a retry pending task has no failure.
    """

    task: NewTask
    status: StoredStatus
    failures: Sequence[StoredAttemptFailure]

    if not TYPE_CHECKING:
        __init__, updating, __replace__ = checks(_check_stored_task)


def _check_claimed_attempt(
    checked: ClaimedAttempt,
    /,
) -> None:
    _check_attempt_number(checked.attempt, "ClaimedAttempt")


@final
class ClaimedAttempt(State):
    """
    A due task claimed for a new attempt.

    Parameters
    ----------
    task : NewTask
        The claimed task.
    attempt : int
        Number of the attempt, ``len(attempts) + 1``.
    Raises
    ------
    ValueError
        When ``attempt`` is below 1.
    """

    claim: Literal["attempt"] = "attempt"
    task: NewTask
    attempt: int

    if not TYPE_CHECKING:
        __init__, updating, __replace__ = checks(_check_claimed_attempt)


def _check_claimed_interrupted(
    checked: ClaimedInterrupted,
    /,
) -> None:
    _check_attempt_number(checked.attempt, "ClaimedInterrupted")


@final
class ClaimedInterrupted(State):
    """
    A running task whose lease expired, claimed to record its interrupted attempt.

    Parameters
    ----------
    task : NewTask
        The claimed task.
    attempt : int
        Number of the interrupted attempt, ``len(attempts) + 1``.
    cancel_requested : bool
        Whether a cancel was requested for the task.
    Raises
    ------
    ValueError
        When ``attempt`` is below 1.
    """

    claim: Literal["interrupted"] = "interrupted"
    task: NewTask
    attempt: int
    cancel_requested: bool

    if not TYPE_CHECKING:
        __init__, updating, __replace__ = checks(_check_claimed_interrupted)


type ClaimedTask = ClaimedAttempt | ClaimedInterrupted

type LeaseState = Literal["held", "cancel_requested"]


@final
class LeaseRenewal(State):
    """
    Result of a lease renewal.

    Parameters
    ----------
    leases : Mapping[UUID, LeaseState]
        The requested leases still held, by task identifier. A task which is absent
        is not held.
    """

    leases: Mapping[UUID, LeaseState]


@final
class AttemptCompleted(State):
    """
    End of an attempt which returned.


    Parameters
    ----------
    result : str
        JSON of the returned ``State``, or ``"null"``.
    """

    end: Literal["completed"] = "completed"
    result: str


def _check_attempt_retried(
    checked: AttemptRetried,
    /,
) -> None:
    if not isfinite(checked.delay) or checked.delay < 0:
        raise ValueError(f"AttemptRetried delay has to be finite and at least 0: {checked.delay}")


@final
class AttemptRetried(State):
    """
    End of an attempt which failed, a retry following.

    Parameters
    ----------
    failure : StoredAttemptFailure
        Why the attempt failed.
    delay : float
        Seconds until the next attempt is due.
    Raises
    ------
    ValueError
        When ``delay`` is not finite or is below 0.
    """

    end: Literal["retried"] = "retried"
    failure: StoredAttemptFailure
    delay: float

    if not TYPE_CHECKING:
        __init__, updating, __replace__ = checks(_check_attempt_retried)


@final
class AttemptFailed(State):
    """
    End of an attempt which failed, no retry following.

    Parameters
    ----------
    failure : StoredAttemptFailure
        Why the attempt failed.
    """

    end: Literal["failed"] = "failed"
    failure: StoredAttemptFailure


@final
class AttemptCancelled(State):
    """
    End of an attempt which a cancel requested in the running runtime ended.
    """

    end: Literal["cancelled"] = "cancelled"


type AttemptEnd = AttemptCompleted | AttemptRetried | AttemptFailed | AttemptCancelled


def _check_lease_timings(
    checked: LeaseTimings,
    /,
) -> None:
    lease, renewal, polling = checked.lease, checked.renewal, checked.polling
    if not isfinite(lease) or lease <= 0:
        raise ValueError(f"LeaseTimings lease has to be finite and above 0: {lease}")

    if not isfinite(renewal) or renewal <= 0 or renewal > lease / 2:
        raise ValueError(
            f"LeaseTimings renewal has to be finite, above 0 and at most half of lease: {renewal}"
        )

    if not isfinite(polling) or polling <= 0:
        raise ValueError(f"LeaseTimings polling has to be finite and above 0: {polling}")


@final
class LeaseTimings(State):
    """
    The timings of the leases of a store.


    Parameters
    ----------
    lease : float
        Seconds a claim or renewal holds a lease, finite and above 0.
    renewal : float
        Seconds between renewals, finite, above 0 and at most half of ``lease``.
    polling : float
        Seconds between claim rounds and outcome polls, finite and above 0.

    Raises
    ------
    ValueError
        When a timing is out of its range.
    """

    lease: float
    renewal: float
    polling: float

    @property
    def call_timeout(self) -> float:
        """
        Seconds a call of a lease may take before it is answered as failed.

        At most half of the time left to the lease after a renewal, and at most ``renewal``,
        so that slow renewals which succeed still follow each other closely enough.
        """
        return min((self.lease - self.renewal) / 2, self.renewal)

    @property
    def margin(self) -> float:
        """Seconds before the lease ends, from which a holder stops relying on it."""
        return (self.lease - self.renewal) / 4

    @property
    def deadline(self) -> float:
        """Seconds after a call was issued at which the lease it granted is given up."""
        return self.lease - self.margin

    if not TYPE_CHECKING:
        __init__, updating, __replace__ = checks(_check_lease_timings)


@final
class LeasedCoordination(State):
    """
    Coordination of a store with lease timings.

    Parameters
    ----------
    timings : LeaseTimings
        The lease timings, owned by the store.
    """

    coordination: Literal["leased"] = "leased"
    timings: LeaseTimings
