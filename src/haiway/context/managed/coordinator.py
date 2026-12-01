from asyncio import CancelledError
from collections.abc import Callable, Coroutine, Mapping, Sequence, Set
from contextvars import Context
from datetime import datetime
from typing import Literal, Never, Protocol, TypeIs, final, runtime_checkable
from uuid import UUID

from haiway.attributes import State
from haiway.context.managed.attempt import (
    AttemptInterrupted,
    AttemptRaised,
    AttemptResult,
    AttemptReturned,
    AttemptTerminated,
    AttemptTermination,
    TimeLimitTermination,
    is_interpreter_exit,
    raised_failure,
)
from haiway.context.managed.outcomes import (
    cancelled_result,
    exception_type_name,
    stored_result,
    task_error,
    task_result,
)
from haiway.context.managed.registration import RegisteredTask
from haiway.context.managed.store import LocalCoordination, StoreCoordination
from haiway.context.managed.stored import (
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
    LeaseTimings,
    NewTask,
    StoredAttemptFailure,
    StoredCancelled,
    StoredFailed,
    StoredFailure,
    StoredFinished,
    StoredInterrupted,
    StoredQueued,
    StoredRetryPending,
    StoredRunning,
    StoredStatus,
    StoredTask,
    StoredTimeLimit,
)
from haiway.context.managed.types import (
    TaskCancelAnswer,
    TaskResult,
    TaskUnsupportedPolicy,
)
from haiway.context.observability import ContextObservability, ObservabilityLevel

__all__ = (
    "AttemptEnded",
    "Attempting",
    "CallCancelled",
    "CancelAsked",
    "CancelReplied",
    "CancelTask",
    "ChangedReplied",
    "ChangesCancelled",
    "Claim",
    "ClaimReplied",
    "CloseRequested",
    "Coordinator",
    "Discarding",
    "Effect",
    "Entering",
    "Event",
    "ExitHost",
    "Fail",
    "FailUnsupported",
    "GlobalTimer",
    "GraceElapsed",
    "Insert",
    "InsertReplied",
    "InterruptionRecorded",
    "LeaseElapsed",
    "LeaseTimer",
    "Opened",
    "OutcomeAbandoned",
    "OutcomeAsked",
    "Park",
    "Parked",
    "Phase",
    "PollDue",
    "PollTick",
    "Read",
    "ReadReplied",
    "Record",
    "RecordInterruption",
    "RecordReplied",
    "Recording",
    "Release",
    "ReleaseReplied",
    "Releasing",
    "Renew",
    "RenewReplied",
    "RenewalTick",
    "Resolve",
    "RetryDue",
    "RunAttempt",
    "ScopeEntered",
    "ScopeExited",
    "ScopeFailed",
    "SpawnAsked",
    "StartChanges",
    "StartHost",
    "StartTimer",
    "StopAllTimers",
    "StopChanges",
    "StopTimer",
    "StopTimers",
    "StoreCallAsked",
    "StoreCallEffect",
    "StoreCallReplied",
    "StoreFailure",
    "StoreReply",
    "TaskTimer",
    "TimeLimitElapsed",
    "TimerKey",
    "UnsupportedReplied",
)


# --- how the coordinator talks to the world ---------------------------------------------


@runtime_checkable
class Reply(Protocol):
    """Where the coordinator hands what a caller waits for, resolved by the driver."""

    def resolve(
        self,
        value: object,
        /,
    ) -> None: ...

    def fail(
        self,
        exception: Exception,
        /,
    ) -> None: ...


@final
class StoreFailure(State):
    # what a call of the store raised, delivered as the reply of that call
    exception: Exception


type StoreCall = Callable[[], Coroutine[None, None, object]]

type GlobalTimerKind = Literal["poll", "renew", "read", "changes", "round", "grace"]

type TaskTimerKind = Literal["limit", "retry"]

type TimerKind = GlobalTimerKind | TaskTimerKind | Literal["lease"]


@final
class GlobalTimer(State):
    # a timer of the runtime, one at a time
    kind: GlobalTimerKind


@final
class TaskTimer(State):
    # a timer of one task
    kind: TaskTimerKind
    identifier: UUID


@final
class LeaseTimer(State):
    # the deadline of the leases granted by the call issued at this step
    kind: Literal["lease"] = "lease"
    step: int


type TimerKey = GlobalTimer | TaskTimer | LeaseTimer


@final
class ChangesCancelled:
    # the wait for changes of a store ended by a cancellation
    __slots__ = ()


@final
class CallCancelled:
    # a call of the store which ended cancelled, by whatever cancelled it: the group of the
    # session ending, the shutdown of the event loop. It has no result, balances the call and
    # fails what waits for it, but it is not a failure of the store
    __slots__ = ()


# --- lifecycle ---------------------------------------------------------------------------

# open, or closing: running attempts are given the grace period to end, then cut off
type Lifecycle = Literal["open", "grace", "cut_off", "closed"]


# --- runs --------------------------------------------------------------------------------


@final
class Held(State):
    """A claimed attempt this runtime holds the lease of, and when it was granted."""

    claimed: ClaimedAttempt
    # the step of the coordinator which granted, or granted again, the lease
    granted: int
    # the step at which the latest claim or renewal which granted the lease was issued,
    # the lease is given up a deadline after it
    issued: int

    def renewed(
        self,
        issued: int,
        granted: int | None = None,
        /,
    ) -> Held:
        return self.updating(
            granted=self.granted if granted is None else granted,
            issued=max(self.issued, issued),
        )

    @property
    def attempt(self) -> int:
        return self.claimed.attempt


# a call of the store which was started and did not return, or which failed and is started
# again at the next renewal tick
type CallState = Literal["in_flight", "waiting"]

# the same for the record of an attempt, which can be asked again after a failure
type RecordCall = Literal["in_flight", "retrying", "waiting"]


@final
class Entering(State):
    # the host is entering the task scope, no attempt runs
    held: Held
    termination: AttemptTermination


@final
class Attempting(State):
    held: Held
    termination: AttemptTermination


@final
class Successor(State):
    # the attempt the store handed this runtime while another is being discarded: its lease is
    # held and renewed, its termination collects a request made before it starts
    held: Held
    termination: AttemptTermination

    @property
    def attempt(self) -> int:
        return self.held.attempt


@final
class Discarding(State):
    # the lease of the attempt was lost: its function is cancelled, whatever it ends with
    # is discarded. The successor is the attempt the store handed this runtime meanwhile.
    attempt: int
    termination: AttemptTermination
    successor: Successor | None


@final
class Recording(State):
    held: Held
    end: AttemptEnd
    # a record of this attempt failed once it is no more "in_flight": awaiters read the store
    # from then on, and the record is "waiting" for the next renewal tick, or "retrying"
    call: RecordCall = "in_flight"


@final
class Releasing(State):
    held: Held


@final
class Parked(State):
    # the recorded attempt is to be retried, the task scope stays open and holds no slot
    attempts: int


type Phase = Entering | Attempting | Discarding | Recording | Releasing | Parked


@final
class HostLive(State):
    """The host task serves the task scope, its context known once the scope was entered."""

    context: Context | None


@final
class HostGone:
    __slots__ = ()


_HOST_GONE: HostGone = HostGone()


@final
class Run:
    """What the coordinator holds for a task it serves a task scope for."""

    __slots__ = (
        "host",
        "phase",
        "serial",
        "task",
    )

    def __init__(
        self,
        *,
        task: NewTask,
        serial: int,
        host: HostLive | HostGone,
        phase: Phase,
    ) -> None:
        self.task: NewTask = task
        # tells this run from an earlier or later one of the same task
        self.serial: int = serial
        self.host: HostLive | HostGone = host
        self.phase: Phase = phase


@final
class Interruption(State):
    # an interrupted attempt of another runtime, recorded by this one: it has no slot,
    # no scope and no host, and its lease is renewed and its record retried like any
    claimed: ClaimedInterrupted
    end: AttemptRetried | AttemptFailed
    call: CallState = "in_flight"


# --- events ------------------------------------------------------------------------------


@final
class Opened:
    __slots__ = ()


@final
class CloseRequested:
    __slots__ = ()


@final
class SpawnAsked(State):
    task: NewTask
    reply: Reply
    context: Context


@final
class CancelAsked(State):
    identifier: UUID
    reply: Reply
    context: Context


@final
class OutcomeAsked(State):
    identifier: UUID
    reply: Reply


@final
class OutcomeAbandoned(State):
    identifier: UUID
    reply: Reply


@final
class StoreCallAsked(State):
    call: StoreCall
    reply: Reply
    context: Context


@final
class ClaimReplied(State):
    issued: int
    result: Sequence[ClaimedTask] | StoreFailure | CallCancelled


@final
class UnsupportedReplied(State):
    result: Mapping[UUID, str] | StoreFailure | CallCancelled


@final
class RenewReplied(State):
    asked: Mapping[UUID, int]
    issued: int
    result: LeaseRenewal | StoreFailure | CallCancelled


@final
class Park(State):
    # a parked run as a read is asked for it: its serial and attempts
    serial: int
    attempts: int


@final
class ReadReplied(State):
    asked: Set[UUID]
    parks: Mapping[UUID, Park]
    epoch: int | None
    result: Mapping[UUID, StoredTask] | StoreFailure | CallCancelled


@final
class RecordReplied(State):
    identifier: UUID
    serial: int
    attempt: int
    result: StoredStatus | StoreFailure | CallCancelled | None


@final
class InterruptionRecorded(State):
    identifier: UUID
    attempt: int
    result: StoredStatus | StoreFailure | CallCancelled | None


@final
class ReleaseReplied(State):
    identifier: UUID
    serial: int | None
    attempt: int
    result: StoredStatus | StoreFailure | CallCancelled | None


@final
class InsertReplied(State):
    reply: Reply
    result: StoreFailure | CallCancelled | None


@final
class CancelReplied(State):
    identifier: UUID
    reply: Reply
    result: datetime | TaskCancelAnswer | StoreFailure | CallCancelled | None


@final
class StoreCallReplied(State):
    reply: Reply
    result: object | StoreFailure | CallCancelled


type StoreReply = (
    ClaimReplied
    | UnsupportedReplied
    | RenewReplied
    | ReadReplied
    | RecordReplied
    | InterruptionRecorded
    | ReleaseReplied
    | InsertReplied
    | CancelReplied
    | StoreCallReplied
)


@final
class ChangedReplied(State):
    result: int | StoreFailure | ChangesCancelled


@final
class ScopeEntered(State):
    identifier: UUID
    serial: int
    context: Context


@final
class ScopeFailed(State):
    identifier: UUID
    serial: int
    exception: BaseException


@final
class AttemptEnded(State):
    identifier: UUID
    serial: int
    attempt: int
    result: AttemptResult


@final
class ScopeExited(State):
    identifier: UUID
    serial: int
    exception: BaseException | None


@final
class PollTick(State):
    pass


@final
class RenewalTick:
    __slots__ = ()


@final
class RetryDue:
    __slots__ = ()


@final
class PollDue:
    __slots__ = ()


@final
class ChangesRetry:
    __slots__ = ()


@final
class GraceElapsed(State):
    pass


@final
class LeaseElapsed(State):
    # every lease granted by a call issued at this step or before is given up
    issued: int


@final
class TimeLimitElapsed(State):
    identifier: UUID
    serial: int
    attempt: int
    limit: float


type Event = (
    Opened
    | CloseRequested
    | SpawnAsked
    | CancelAsked
    | OutcomeAsked
    | OutcomeAbandoned
    | StoreCallAsked
    | ClaimReplied
    | UnsupportedReplied
    | RenewReplied
    | ReadReplied
    | RecordReplied
    | InterruptionRecorded
    | ReleaseReplied
    | InsertReplied
    | CancelReplied
    | StoreCallReplied
    | ChangedReplied
    | ScopeEntered
    | ScopeFailed
    | AttemptEnded
    | ScopeExited
    | PollTick
    | RenewalTick
    | RetryDue
    | PollDue
    | ChangesRetry
    | GraceElapsed
    | LeaseElapsed
    | TimeLimitElapsed
)


# --- effects -----------------------------------------------------------------------------


@final
class Claim(State):
    limit: int | None
    issued: int


@final
class FailUnsupported(State):
    # the registered names the runtime lists, the tasks of any other are failed
    names: Set[str]


@final
class Renew(State):
    asked: Mapping[UUID, int]
    issued: int


@final
class Read(State):
    identifiers: Set[UUID]
    # the parked runs the read is asked for
    parks: Mapping[UUID, Park]
    # the claim epoch the read was issued at, none when a claim was in flight
    epoch: int | None


@final
class Record(State):
    identifier: UUID
    serial: int
    attempt: int
    end: AttemptEnd
    context: Context | None


@final
class RecordInterruption(State):
    identifier: UUID
    attempt: int
    end: AttemptEnd


@final
class Release(State):
    identifier: UUID
    # none for a release no run waits for
    serial: int | None
    attempt: int
    context: Context | None


@final
class Insert(State):
    task: NewTask
    reply: Reply
    context: Context


@final
class CancelTask(State):
    identifier: UUID
    reply: Reply
    context: Context


@final
class StoreCallEffect(State):
    call: StoreCall
    reply: Reply
    context: Context


@final
class StartChanges(State):
    seen: int | None


@final
class StopChanges:
    __slots__ = ()


@final
class StartHost(State):
    task: NewTask
    serial: int


@final
class RunAttempt(State):
    serial: int
    claimed: ClaimedAttempt
    termination: AttemptTermination


@final
class ExitHost(State):
    serial: int


@final
class StartTimer(State):
    key: TimerKey
    delay: float
    event: Event


@final
class StopTimer(State):
    key: TimerKey


@final
class StopTimers(State):
    kind: TimerKind


@final
class StopAllTimers(State):
    pass


@final
class Resolve(State):
    reply: Reply
    value: object


@final
class Fail(State):
    reply: Reply
    exception: Exception


type Effect = (
    Claim
    | FailUnsupported
    | Renew
    | Read
    | Record
    | RecordInterruption
    | Release
    | Insert
    | CancelTask
    | StoreCallEffect
    | StartChanges
    | StopChanges
    | StartHost
    | RunAttempt
    | ExitHost
    | StartTimer
    | StopTimer
    | StopTimers
    | StopAllTimers
    | Resolve
    | Fail
)


# the renewal of the leases: asked for at a tick and issued by the next pump, in flight, or in
# flight with the next one already asked for
type _Renewal = Literal["idle", "wanted", "inflight", "inflight_wanted"]

# the retry of a failing wait for changes of a store
_CHANGES_RETRY: float = 0.1

# retried at the next tick, or by the timer of a store with no ticks
_ROUND_FAILED: str = "Managed tasks claim round failed: %s"


def _cancelled_call() -> RuntimeError:
    return RuntimeError("A call of the store was cancelled")


def _describe(
    failure: StoredFailure,
    task: NewTask,
    /,
) -> str:
    return str(task_error(failure, time_limit=task.time_limit))


@final
class Coordinator:
    """
    The one writer of the state of a runtime: its runs, phases, slots, awaiters and timers.

    ``handle`` takes one event, changes the state as the transition table says, and returns
    the effects to carry out. It reads no clock, starts nothing and waits for nothing: the
    driver of a runtime posts events and carries effects out, and I/O replies come back as
    events which carry the identity they were issued for. A reply which does not fit the
    state any more is dropped.
    """

    __slots__ = (
        "_awaiters",
        "_changes_inflight",
        "_changes_seen",
        "_claim_epoch",
        "_claim_inflight",
        "_claim_wanted",
        "_coordination",
        "_effects",
        "_elapsed",
        "_grace_period",
        "_hosts",
        "_interruptions",
        "_io",
        "_lifecycle",
        "_limit",
        "_poll_wanted",
        "_read_cooling",
        "_read_inflight",
        "_released",
        "_renewal",
        "_runs",
        "_serials",
        "_step",
        "_tasks",
        "_unsupported",
        "_unsupported_inflight",
    )

    def __init__(
        self,
        *,
        tasks: Mapping[str, RegisteredTask[Never, State | None]],
        limit: int | None,
        grace_period: float,
        coordination: StoreCoordination,
        unsupported: TaskUnsupportedPolicy,
    ) -> None:
        # the registered tasks the runtime lists, which hold the result class and the retry
        # policy of a name. A claim is limited to these names, so every task which reaches a
        # decision has its registration here
        self._tasks: Mapping[str, RegisteredTask[Never, State | None]] = tasks
        self._limit: int | None = limit
        self._grace_period: float = grace_period
        self._coordination: StoreCoordination = coordination
        self._unsupported: TaskUnsupportedPolicy = unsupported
        self._lifecycle: Lifecycle = "open"
        self._runs: dict[UUID, Run] = {}
        self._interruptions: dict[tuple[UUID, int], Interruption] = {}
        self._awaiters: dict[UUID, list[Reply]] = {}
        # the outcomes a close fixed, the only ones handles return once it is done
        self._released: dict[UUID, TaskResult[State | None]] = {}
        self._hosts: set[int] = set()
        self._serials: int = 0
        self._step: int = 0
        # store calls and the wait for changes in flight, which a close waits for
        self._io: int = 0
        self._claim_wanted: bool = False
        self._claim_inflight: bool = False
        # grows at every claim started and every claim reply, see ``_stable``
        self._claim_epoch: int = 0
        # the call failing unsupported tasks, part of the round of a claim
        self._unsupported_inflight: bool = False
        self._poll_wanted: bool = False
        self._read_inflight: bool = False
        self._read_cooling: bool = False
        self._renewal: _Renewal = "idle"
        # the latest issue step whose leases passed their local deadline, none yet
        self._elapsed: int | None = None
        self._changes_inflight: bool = False
        self._changes_seen: int | None = None
        self._effects: list[Effect] = []

    # --- what is visible from outside ----------------------------------------------------

    @property
    def lifecycle(self) -> Lifecycle:
        return self._lifecycle

    @property
    def tasks(self) -> Mapping[str, RegisteredTask[Never, State | None]]:
        return self._tasks

    @property
    def runs(self) -> Set[UUID]:
        return frozenset(self._runs)

    @property
    def slots(self) -> int:
        return sum(self._slots(run) for run in self._runs.values())

    @property
    def pending(self) -> int:
        return self._io

    @property
    def hosts(self) -> int:
        return len(self._hosts)

    @property
    def interruptions(self) -> Set[tuple[UUID, int]]:
        return frozenset(self._interruptions)

    def lapsed(
        self,
        issued: int,
        /,
    ) -> bool:
        return self._elapsed is not None and issued <= self._elapsed

    def phase(
        self,
        identifier: UUID,
        /,
    ) -> Phase | None:
        run: Run | None = self._runs.get(identifier)
        return None if run is None else run.phase

    def released(
        self,
        identifier: UUID,
        /,
    ) -> TaskResult[State | None] | None:
        return self._released.get(identifier)

    # --- the step ------------------------------------------------------------------------

    def handle(
        self,
        event: Event,
        /,
    ) -> Sequence[Effect]:
        if self._lifecycle == "closed":
            return self._refused(event)

        self._step += 1
        self._effects = []
        self._on(event)
        self._pump()
        effects: list[Effect] = self._effects
        self._effects = []
        return effects

    def abort(self) -> Sequence[Effect]:
        # the end of a runtime whose driver failed: nothing is waited for, what waits fails
        if self._lifecycle == "closed":
            return ()

        self._effects = []
        self._finalize()
        effects: list[Effect] = self._effects
        self._effects = []
        return effects

    def _refused(
        self,
        event: Event,
        /,
    ) -> Sequence[Effect]:
        # what a caller posted before the close ended and the driver reads after it
        match event:
            case SpawnAsked(reply=reply) | StoreCallAsked(reply=reply):
                return (
                    Fail(
                        reply=reply,
                        exception=RuntimeError(
                            "ManagedTasks runtime is closed, nothing was served"
                        ),
                    ),
                )

            case CancelAsked(identifier=identifier, reply=reply):
                if identifier in self._released:
                    return (Resolve(reply=reply, value="finished"),)

                return (
                    Fail(
                        reply=reply,
                        exception=RuntimeError(
                            "ManagedTasks runtime is closed, nothing was served"
                        ),
                    ),
                )

            case OutcomeAsked(identifier=identifier, reply=reply):
                released: TaskResult[State | None] | None = self._released.get(identifier)
                if released is not None:
                    return (Resolve(reply=reply, value=released),)

                return (
                    Fail(reply=reply, exception=RuntimeError("ManagedTasks runtime was closed")),
                )

            case _:
                return ()

    def _on(
        self,
        event: Event,
        /,
    ) -> None:
        match event:
            case Opened():
                self._opened()

            case CloseRequested():
                self._close()

            case GraceElapsed():
                self._cut_off()

            case (
                SpawnAsked()
                | CancelAsked()
                | OutcomeAsked()
                | OutcomeAbandoned()
                | StoreCallAsked()
            ):
                self._on_caller(event)

            case (
                ClaimReplied()
                | UnsupportedReplied()
                | RenewReplied()
                | ReadReplied()
                | RecordReplied()
                | InterruptionRecorded()
                | ReleaseReplied()
            ):
                self._on_store(event)

            case InsertReplied() | CancelReplied() | StoreCallReplied() | ChangedReplied():
                self._on_call(event)

            case ScopeEntered() | ScopeFailed() | AttemptEnded() | ScopeExited():
                self._on_host(event)

            case PollTick() | RenewalTick() | RetryDue() | PollDue() | ChangesRetry():
                self._on_tick(event)

            case TimeLimitElapsed() | LeaseElapsed():
                self._on_deadline(event)

    def _on_deadline(
        self,
        event: TimeLimitElapsed | LeaseElapsed,
        /,
    ) -> None:
        match event:
            case TimeLimitElapsed():
                self._time_limit_elapsed(event)

            case LeaseElapsed():
                self._lease_elapsed(event)

    def _on_caller(
        self,
        event: SpawnAsked | CancelAsked | OutcomeAsked | OutcomeAbandoned | StoreCallAsked,
        /,
    ) -> None:
        match event:
            case SpawnAsked():
                self._spawn_asked(event)

            case CancelAsked():
                self._io += 1
                self._emit(
                    CancelTask(
                        identifier=event.identifier, reply=event.reply, context=event.context
                    )
                )

            case OutcomeAsked():
                self._awaiters.setdefault(event.identifier, []).append(event.reply)
                if not self._local(event.identifier):
                    self._poll_wanted = True

            case OutcomeAbandoned():
                self._abandoned(event)

            case StoreCallAsked():
                self._io += 1
                self._emit(
                    StoreCallEffect(call=event.call, reply=event.reply, context=event.context)
                )

    def _on_store(
        self,
        event: ClaimReplied
        | UnsupportedReplied
        | RenewReplied
        | ReadReplied
        | RecordReplied
        | InterruptionRecorded
        | ReleaseReplied,
        /,
    ) -> None:
        match event:
            case ClaimReplied():
                self._claim_replied(event)

            case UnsupportedReplied():
                self._unsupported_replied(event)

            case RenewReplied():
                self._renew_replied(event)

            case ReadReplied():
                self._read_replied(event)

            case RecordReplied():
                self._io -= 1
                self._record_replied(event)

            case InterruptionRecorded():
                self._io -= 1
                self._interruption_recorded(event)

            case ReleaseReplied():
                self._io -= 1
                self._release_replied(event)

    def _on_call(
        self,
        event: InsertReplied | CancelReplied | StoreCallReplied | ChangedReplied,
        /,
    ) -> None:
        match event:
            case InsertReplied():
                self._insert_replied(event)

            case CancelReplied():
                self._cancel_replied(event)

            case StoreCallReplied():
                self._io -= 1
                if not self._failed_call(event.result, event.reply):
                    self._emit(Resolve(reply=event.reply, value=event.result))

            case ChangedReplied():
                self._changed_replied(event)

    def _on_host(
        self,
        event: ScopeEntered | ScopeFailed | AttemptEnded | ScopeExited,
        /,
    ) -> None:
        match event:
            case ScopeEntered():
                self._scope_entered(event)

            case ScopeFailed():
                self._scope_failed(event)

            case AttemptEnded():
                self._attempt_ended(event)

            case ScopeExited():
                self._scope_exited(event)

    def _on_tick(
        self,
        event: PollTick | RenewalTick | RetryDue | PollDue | ChangesRetry,
        /,
    ) -> None:
        match event:
            case PollTick():
                self._poll_tick()

            case RenewalTick():
                self._renewal_tick()

            case RetryDue():
                self._claim_wanted = True

            case PollDue():
                self._read_cooling = False

            case ChangesRetry():
                if self._lifecycle == "open":
                    self._start_changes()

    # --- helpers -------------------------------------------------------------------------

    def _timings(self) -> LeaseTimings | None:
        # none for a store whose runtimes wake on its changes, which has no tick of leases
        match self._coordination:
            case LeasedCoordination(timings=timings):
                return timings

            case LocalCoordination():
                return None

    def _emit(
        self,
        effect: Effect,
        /,
    ) -> None:
        self._effects.append(effect)

    def _log(
        self,
        level: ObservabilityLevel,
        run: Run | None,
        message: str,
        /,
        *arguments: object,
    ) -> None:
        # in the scope context of the run when its host has entered the scope, otherwise in
        # the scope of the runtime, which is the one this is called in
        context: Context | None = None
        if run is not None and isinstance(run.host, HostLive):
            context = run.host.context

        if context is None:
            ContextObservability.record_log(level, message, arguments, exception=None)

        else:
            context.run(
                ContextObservability.record_log,
                level,
                message,
                arguments,
                exception=None,
            )

    def _log_attempt(
        self,
        level: ObservabilityLevel,
        run: Run | None,
        task: NewTask,
        attempt: int,
        message: str,
        /,
        *arguments: object,
    ) -> None:
        # the task and its attempt lead the message and its arguments
        self._log(
            level,
            run,
            f"Managed task %s attempt %d {message}",
            task.name,
            attempt,
            *arguments,
        )

    def _failed_store(
        self,
        result: object,
        message: str,
        /,
        *,
        retry_round: bool = False,
    ) -> TypeIs[StoreFailure | CallCancelled]:
        # a reply which holds no result: the failure of the store is logged, the error itself
        # is for the backend of the store, and a cancelled call has nothing to report
        if isinstance(result, StoreFailure):
            self._log(
                ObservabilityLevel.ERROR,
                None,
                message,
                exception_type_name(result.exception),
            )
            if retry_round:
                self._retry_round()

        return isinstance(result, StoreFailure | CallCancelled)

    def _failed_call(
        self,
        result: object,
        reply: Reply,
        /,
    ) -> TypeIs[StoreFailure | CallCancelled]:
        # a call of the store which holds no result fails what waits for it
        match result:
            case StoreFailure(exception=exception):
                self._emit(Fail(reply=reply, exception=exception))
                return True

            case CallCancelled():
                self._emit(Fail(reply=reply, exception=_cancelled_call()))
                return True

            case _:
                return False

    def _run(
        self,
        identifier: UUID,
        serial: int,
        /,
    ) -> Run | None:
        run: Run | None = self._runs.get(identifier)
        if run is None or run.serial != serial:
            return None

        return run

    def _slots(
        self,
        run: Run,
        /,
    ) -> int:
        match run.phase:
            case Entering() | Attempting() | Recording() | Releasing():
                return 1

            case Discarding(successor=successor):
                return 1 if successor is None else 2

            case Parked():
                return 0

    def _local(
        self,
        identifier: UUID,
        /,
    ) -> bool:
        # the outcome reaches awaiters from the record of this runtime
        run: Run | None = self._runs.get(identifier)
        if run is None:
            return False

        match run.phase:
            case Entering() | Attempting() | Releasing():
                return True

            case Recording(call=call):
                return call == "in_flight"

            case Discarding() | Parked():
                return False

    def _parks(self) -> Mapping[UUID, Park]:
        return {
            identifier: Park(serial=run.serial, attempts=run.phase.attempts)
            for identifier, run in self._runs.items()
            if isinstance(run.phase, Parked)
        }

    def _can_park(
        self,
        run: Run,
        /,
    ) -> bool:
        return self._lifecycle == "open" and isinstance(run.host, HostLive)

    def _resolve(
        self,
        identifier: UUID,
        result: TaskResult[State | None],
        /,
    ) -> None:
        for reply in self._awaiters.pop(identifier, ()):
            self._emit(Resolve(reply=reply, value=result))

    def _fail_awaiters(
        self,
        identifier: UUID,
        exception: Exception,
        /,
    ) -> None:
        for reply in self._awaiters.pop(identifier, ()):
            self._emit(Fail(reply=reply, exception=exception))

    def _abandoned(
        self,
        event: OutcomeAbandoned,
        /,
    ) -> None:
        replies: list[Reply] | None = self._awaiters.get(event.identifier)
        if replies is None:
            return

        remaining: list[Reply] = [waiting for waiting in replies if waiting is not event.reply]
        if remaining:
            self._awaiters[event.identifier] = remaining

        else:
            del self._awaiters[event.identifier]

    def _end(
        self,
        run: Run,
        /,
    ) -> None:
        # the logs of the run are emitted before, none is delivered once its scope exited
        del self._runs[run.task.identifier]
        self._emit(StopTimer(key=TaskTimer(kind="limit", identifier=run.task.identifier)))
        if isinstance(run.phase, Parked):
            self._emit(StopTimer(key=TaskTimer(kind="retry", identifier=run.task.identifier)))

        if isinstance(run.host, HostLive):
            self._emit(ExitHost(serial=run.serial))

        self._claim_wanted = True
        if run.task.identifier in self._awaiters:
            self._poll_wanted = True

    def _orphan_release(
        self,
        task: NewTask,
        attempt: int,
        /,
    ) -> None:
        # a claim which is not run: released by the attempt, no run waits for its reply
        self._io += 1
        self._emit(Release(identifier=task.identifier, serial=None, attempt=attempt, context=None))

    def _impossible(
        self,
        run: Run | None,
        task: NewTask,
        attempt: int,
        what: str,
        /,
    ) -> None:
        self._log_attempt(
            ObservabilityLevel.ERROR,
            run,
            task,
            attempt,
            "impossible state, %s: %s",
            what,
            task.identifier,
        )

    # --- opening, ticks ------------------------------------------------------------------

    def _opened(self) -> None:
        self._claim_wanted = True
        timings: LeaseTimings | None = self._timings()
        if timings is None:
            self._start_changes()

        else:
            self._emit(
                StartTimer(key=GlobalTimer(kind="poll"), delay=timings.polling, event=PollTick())
            )
            self._emit(
                StartTimer(
                    key=GlobalTimer(kind="renew"), delay=timings.renewal, event=RenewalTick()
                )
            )

    def _start_changes(self) -> None:
        if self._changes_inflight:
            return

        self._changes_inflight = True
        self._io += 1
        self._emit(StartChanges(seen=self._changes_seen))

    def _changed_replied(
        self,
        event: ChangedReplied,
        /,
    ) -> None:
        self._io -= 1
        self._changes_inflight = False
        match event.result:
            case ChangesCancelled():
                return

            case StoreFailure(exception=exception):
                self._log(
                    ObservabilityLevel.ERROR,
                    None,
                    "Managed tasks waiting for changes failed: %s",
                    exception_type_name(exception),
                )
                if self._lifecycle == "open":
                    self._emit(
                        StartTimer(
                            key=GlobalTimer(kind="changes"),
                            delay=_CHANGES_RETRY,
                            event=ChangesRetry(),
                        )
                    )

            case int() as counter:
                self._changes_seen = counter
                # every change is the polling and the renewal tick of its store
                self._poll_tick()
                self._renewal_tick()
                if self._lifecycle == "open":
                    self._start_changes()

    def _poll_tick(self) -> None:
        if self._lifecycle == "open":
            self._claim_wanted = True

        self._poll_wanted = True
        timings: LeaseTimings | None = self._timings()
        if timings is not None:
            self._emit(
                StartTimer(key=GlobalTimer(kind="poll"), delay=timings.polling, event=PollTick())
            )

    def _renewal_tick(self) -> None:
        for run in self._runs.values():
            phase: Phase = run.phase
            if isinstance(phase, Recording) and phase.call == "waiting":
                run.phase = phase.updating(call="retrying")
                self._io += 1
                self._emit(
                    Record(
                        identifier=run.task.identifier,
                        serial=run.serial,
                        attempt=phase.held.attempt,
                        end=phase.end,
                        context=self._context(run),
                    )
                )

        for key, interruption in self._interruptions.items():
            if interruption.call == "waiting":
                self._interruptions[key] = interruption.updating(call="in_flight")
                self._io += 1
                self._emit(
                    RecordInterruption(identifier=key[0], attempt=key[1], end=interruption.end)
                )

        # issued by the pump, a renewal in flight is followed by one
        self._renewal = (
            "inflight_wanted" if self._renewal in ("inflight", "inflight_wanted") else "wanted"
        )
        timings: LeaseTimings | None = self._timings()
        if timings is not None:
            # at a fixed rate, whatever the renewals returned
            self._emit(
                StartTimer(
                    key=GlobalTimer(kind="renew"), delay=timings.renewal, event=RenewalTick()
                )
            )

    def _lease_timer(self) -> None:
        # the local deadline of the leases the call issued at this step grants, started before
        # the call so that no lease is relied on past the time the store keeps it
        timings: LeaseTimings | None = self._timings()
        if timings is not None:
            self._emit(
                StartTimer(
                    key=LeaseTimer(step=self._step),
                    delay=timings.deadline,
                    event=LeaseElapsed(issued=self._step),
                )
            )

    def _lease_elapsed(
        self,
        event: LeaseElapsed,
        /,
    ) -> None:
        issued: int = event.issued
        self._elapsed = issued if self._elapsed is None else max(self._elapsed, issued)
        # a recording and the record of an interruption are kept: no body runs under them, and
        # the store fences their records
        for run in tuple(self._runs.values()):
            phase: Phase = run.phase
            if isinstance(phase, Entering | Attempting) and phase.held.issued <= issued:
                self._lease(run, phase, None)

            elif (
                isinstance(phase, Discarding)
                and phase.successor is not None
                and phase.successor.held.issued <= issued
            ):
                self._drop_successor(run, phase, phase.successor)

    def _leases(self) -> Mapping[UUID, int]:
        # the leases this runtime holds: attempts being entered, run and recorded, the next
        # attempt of a discarded one, and the interrupted attempts of others being recorded
        asked: dict[UUID, int] = {
            identifier: run.phase.held.attempt
            for identifier, run in self._runs.items()
            if isinstance(run.phase, Entering | Attempting | Recording)
        }
        for identifier, run in self._runs.items():
            if isinstance(run.phase, Discarding) and run.phase.successor is not None:
                asked[identifier] = run.phase.successor.attempt

        for identifier, attempt in self._interruptions:
            asked.setdefault(identifier, attempt)

        return asked

    def _context(
        self,
        run: Run,
        /,
    ) -> Context | None:
        return run.host.context if isinstance(run.host, HostLive) else None

    # --- the pump ------------------------------------------------------------------------

    def _pump_renewal(self) -> None:
        if self._renewal == "wanted":
            asked: Mapping[UUID, int] = self._leases()
            self._renewal = "idle"
            if asked:
                self._renewal = "inflight"
                self._io += 1
                self._lease_timer()
                self._emit(Renew(asked=asked, issued=self._step))

    def _pump(self) -> None:
        self._pump_renewal()
        if (
            self._lifecycle == "open"
            and self._claim_wanted
            and not self._claim_inflight
            and not self._unsupported_inflight
            and (self._tasks or self._unsupported == "fail")
        ):
            # a round: the claim of the names the runtime lists, when it lists any, and the
            # failing of the tasks of the others, when the runtime was asked to
            self._claim_wanted = False
            if self._tasks:
                self._claim_inflight = True
                self._claim_epoch += 1
                self._io += 1
                free: int | None = None if self._limit is None else max(self._limit - self.slots, 0)
                self._lease_timer()
                self._emit(Claim(limit=free, issued=self._step))

            if self._unsupported == "fail":
                self._unsupported_inflight = True
                self._io += 1
                self._emit(FailUnsupported(names=frozenset(self._tasks)))

        if self._poll_wanted and not self._read_inflight and not self._read_cooling:
            parks: Mapping[UUID, Park] = self._parks()
            wanted: set[UUID] = set(parks) | {
                identifier for identifier in self._awaiters if not self._local(identifier)
            }
            if not wanted:
                self._poll_wanted = False

            elif not (self._claim_inflight and parks):
                # a read held back while a claim is in flight and a run is parked: the claim
                # may be committing the very attempt the run waits for
                self._poll_wanted = False
                self._read_inflight = True
                self._io += 1
                self._emit(
                    Read(identifiers=frozenset(wanted), parks=parks, epoch=self._stable_epoch())
                )
                timings: LeaseTimings | None = self._timings()
                if timings is not None:
                    # one read for each polling interval at most, whoever asks for it
                    self._read_cooling = True
                    self._emit(
                        StartTimer(
                            key=GlobalTimer(kind="read"), delay=timings.polling, event=PollDue()
                        )
                    )

        if (
            self._lifecycle in ("grace", "cut_off")
            and not self._runs
            and not self._interruptions
            and self._io == 0
            and not self._hosts
        ):
            self._finalize()

    def _stable_epoch(self) -> int | None:
        return None if self._claim_inflight else self._claim_epoch

    def _finalize(self) -> None:
        self._lifecycle = "closed"
        self._emit(StopAllTimers())
        for identifier in tuple(self._awaiters):
            self._fail_awaiters(identifier, RuntimeError("ManagedTasks runtime was closed"))

    # --- callers -------------------------------------------------------------------------

    def _spawn_asked(
        self,
        event: SpawnAsked,
        /,
    ) -> None:
        if self._lifecycle != "open":
            self._emit(
                Fail(
                    reply=event.reply,
                    exception=RuntimeError("ManagedTasks runtime is closing, nothing is spawned"),
                )
            )
            return

        self._io += 1
        self._emit(Insert(task=event.task, reply=event.reply, context=event.context))

    def _insert_replied(
        self,
        event: InsertReplied,
        /,
    ) -> None:
        self._io -= 1
        if not self._failed_call(event.result, event.reply):
            self._emit(Resolve(reply=event.reply, value=None))
            self._claim_wanted = True

    def _cancel_replied(
        self,
        event: CancelReplied,
        /,
    ) -> None:
        self._io -= 1
        identifier: UUID = event.identifier
        reply: Reply = event.reply
        result = event.result
        if self._failed_call(result, reply):
            return

        run: Run | None = self._runs.get(identifier)
        match result:
            case None:
                self._emit(
                    Fail(
                        reply=reply,
                        exception=LookupError(
                            f"Managed task {identifier} is not held by the store"
                        ),
                    )
                )

            case "pending":
                self._emit(Resolve(reply=reply, value=result))
                if run is not None and isinstance(run.phase, Entering | Attempting):
                    run.phase.termination.request("cancel")

            case datetime() as finished:
                self._emit(Resolve(reply=reply, value="cancelled"))
                self._resolve(identifier, cancelled_result(finished))
                if run is not None and isinstance(run.phase, Parked):
                    self._end(run)

            case "finished":
                self._emit(Resolve(reply=reply, value=result))

    # --- close ---------------------------------------------------------------------------

    def _close(self) -> None:
        if self._lifecycle != "open":
            return

        self._lifecycle = "grace"
        self._emit(StopTimers(kind="retry"))
        self._emit(StopTimers(kind="round"))
        self._emit(StopTimers(kind="changes"))
        if self._changes_inflight:
            self._emit(StopChanges())

        for run in tuple(self._runs.values()):
            phase: Phase = run.phase
            if isinstance(phase, Parked):
                self._end(run)

            elif isinstance(phase, Entering):
                # nothing was run, the claim is given back
                self._emit(StopTimer(key=TaskTimer(kind="limit", identifier=run.task.identifier)))
                run.phase = Releasing(held=phase.held)
                self._io += 1
                self._emit(
                    Release(
                        identifier=run.task.identifier,
                        serial=run.serial,
                        attempt=phase.held.attempt,
                        context=self._context(run),
                    )
                )

            elif isinstance(phase, Discarding) and phase.successor is not None:
                self._orphan_release(run.task, phase.successor.attempt)
                run.phase = phase.updating(successor=None)

        if self._grace_period <= 0:
            self._cut_off()

        else:
            self._emit(
                StartTimer(
                    key=GlobalTimer(kind="grace"), delay=self._grace_period, event=GraceElapsed()
                )
            )

    def _cut_off(self) -> None:
        if self._lifecycle != "grace":
            return

        self._lifecycle = "cut_off"
        for run in tuple(self._runs.values()):
            phase: Phase = run.phase
            if isinstance(phase, Attempting):
                # delivered to every attempt still running, a time limit requested before
                # included, though only the request which decides the end is reported
                if phase.termination.request("close"):
                    # in the scope of the runtime, as the close itself
                    self._log(
                        ObservabilityLevel.ERROR,
                        None,
                        "Managed task cut off by close: %s, named %s, status running",
                        run.task.identifier,
                        run.task.name,
                    )

            elif isinstance(phase, Discarding):
                phase.termination.deliver()

            elif isinstance(phase, Recording) and phase.call == "waiting":
                self._abandon_record(run.task, phase.held.attempt, run)
                self._end(run)

        for key, interruption in tuple(self._interruptions.items()):
            if interruption.call == "waiting":
                self._abandon_record(interruption.claimed.task, key[1], None)
                del self._interruptions[key]

    def _abandon_record(
        self,
        task: NewTask,
        attempt: int,
        run: Run | None,
        /,
    ) -> None:
        self._log_attempt(
            ObservabilityLevel.ERROR,
            run,
            task,
            attempt,
            "record abandoned by the close: %s",
            task.identifier,
        )

    # --- claims --------------------------------------------------------------------------

    def _claim_replied(
        self,
        event: ClaimReplied,
        /,
    ) -> None:
        self._io -= 1
        self._claim_inflight = False
        self._claim_epoch += 1
        claimed: Sequence[ClaimedTask] | StoreFailure | CallCancelled = event.result
        if self._failed_store(claimed, _ROUND_FAILED, retry_round=True):
            return

        if self.lapsed(event.issued):
            # a reply after the deadline of its own claim: the leases it grants were given up.
            # They are not released, a release is fenced by the runner and the attempt only and
            # could take a newer lease of this runtime on the same attempt: they expire in the
            # store and are claimed as interrupted
            if claimed:
                self._log(
                    ObservabilityLevel.WARNING,
                    None,
                    "Managed tasks %d claimed leases dropped, the claim returned after their"
                    " deadline",
                    len(claimed),
                )
            return

        for task in claimed:
            match task:
                case ClaimedAttempt():
                    self._granted(Held(claimed=task, granted=self._step, issued=event.issued))

                case ClaimedInterrupted():
                    self._interrupted(task, event.issued)

    def _retry_round(self) -> None:
        # a store whose runtimes wake on its changes has no tick to retry a failed round,
        # and a change may never come
        if self._timings() is None and self._lifecycle == "open":
            self._emit(
                StartTimer(key=GlobalTimer(kind="round"), delay=_CHANGES_RETRY, event=RetryDue())
            )

    def _unsupported_replied(
        self,
        event: UnsupportedReplied,
        /,
    ) -> None:
        self._io -= 1
        self._unsupported_inflight = False
        result: Mapping[UUID, str] | StoreFailure | CallCancelled = event.result
        if self._failed_store(result, _ROUND_FAILED, retry_round=True):
            return

        for identifier, name in result.items():
            # in the scope of the runtime, no task scope exists for a task which never ran
            self._log(
                ObservabilityLevel.ERROR,
                None,
                "Managed task failed: %s, named %s, failure unsupported",
                identifier,
                name,
            )

    def _new_attempt(
        self,
        run: Run,
        held: Held,
        /,
    ) -> None:
        termination: AttemptTermination = AttemptTermination()
        run.phase = Attempting(held=held, termination=termination)
        self._arm_limit(run, held)
        self._announce(run, held, termination)

    def _announce(
        self,
        run: Run,
        held: Held,
        termination: AttemptTermination,
        /,
    ) -> None:
        self._log_attempt(
            ObservabilityLevel.DEBUG,
            run,
            run.task,
            held.attempt,
            "started: %s",
            run.task.identifier,
        )
        self._emit(RunAttempt(serial=run.serial, claimed=held.claimed, termination=termination))

    def _begin_successor(
        self,
        run: Run,
        successor: Successor,
        /,
    ) -> None:
        run.phase = Attempting(held=successor.held, termination=successor.termination)
        reason = successor.termination.reason
        if reason is None:
            self._announce(run, successor.held, successor.termination)

        else:
            # asked to end before it started, as an attempt entering is
            self._finish_attempt(
                run, successor.held, AttemptTerminated(reason=reason, discarded=None)
            )

    def _arm_limit(
        self,
        run: Run,
        held: Held,
        /,
    ) -> None:
        # counted from the claim of the attempt
        limit: float | None = run.task.time_limit
        if limit is not None:
            self._emit(
                StartTimer(
                    key=TaskTimer(kind="limit", identifier=run.task.identifier),
                    delay=limit,
                    event=TimeLimitElapsed(
                        identifier=run.task.identifier,
                        serial=run.serial,
                        attempt=held.attempt,
                        limit=limit,
                    ),
                )
            )

    def _granted(
        self,
        held: Held,
        /,
    ) -> None:
        task: NewTask = held.claimed.task
        if self._lifecycle != "open":
            # claimed as the close began, no attempt starts during a close
            self._orphan_release(task, held.attempt)
            return

        run: Run | None = self._runs.get(task.identifier)
        if run is None:
            self._serials += 1
            run = Run(
                task=task,
                serial=self._serials,
                host=HostLive(context=None),
                phase=Entering(held=held, termination=AttemptTermination()),
            )
            self._runs[task.identifier] = run
            self._hosts.add(run.serial)
            self._arm_limit(run, held)
            self._emit(StartHost(task=task, serial=run.serial))
            return

        phase: Phase = run.phase
        if isinstance(phase, Parked):
            self._granted_parked(run, phase, held)

        elif isinstance(phase, Releasing):
            self._orphan_release(task, held.attempt)

        elif isinstance(phase, Discarding):
            if phase.successor is not None:
                self._orphan_release(task, phase.successor.attempt)

            run.phase = phase.updating(
                successor=Successor(held=held, termination=AttemptTermination())
            )
            # counted from the claim
            self._arm_limit(run, held)

        else:
            self._granted_held(run, phase, held)

    def _granted_parked(
        self,
        run: Run,
        phase: Parked,
        held: Held,
        /,
    ) -> None:
        if held.attempt > phase.attempts:
            self._emit(StopTimer(key=TaskTimer(kind="retry", identifier=run.task.identifier)))
            self._new_attempt(run, held)

        else:
            self._impossible(run, run.task, held.attempt, "claimed an attempt already recorded")
            self._orphan_release(run.task, held.attempt)

    def _granted_held(
        self,
        run: Run,
        phase: Entering | Attempting | Recording,
        held: Held,
        /,
    ) -> None:
        task: NewTask = run.task
        if held.attempt == phase.held.attempt:
            # the same lease, granted again
            run.phase = phase.updating(held=phase.held.renewed(held.issued, self._step))

        elif held.attempt < phase.held.attempt:
            self._impossible(run, task, held.attempt, "claimed an older attempt")
            self._orphan_release(task, held.attempt)

        elif isinstance(phase, Entering):
            # the attempt never started
            run.phase = Entering(held=held, termination=AttemptTermination())
            self._arm_limit(run, held)

        elif isinstance(phase, Attempting):
            self._discard_attempt(
                run, phase, Successor(held=held, termination=AttemptTermination())
            )
            self._arm_limit(run, held)

        elif isinstance(run.host, HostLive):
            # the store moved past the attempt which is being recorded
            self._new_attempt(run, held)

        else:
            self._end(run)
            self._granted(held)

    def _interrupted(
        self,
        claimed: ClaimedInterrupted,
        issued: int,
        /,
    ) -> None:
        task: NewTask = claimed.task
        attempt: int = claimed.attempt
        run: Run | None = self._runs.get(task.identifier)
        serving: Successor | Entering | Attempting | Recording | None = None
        if run is not None:
            # the attempt this runtime still serves, or holds next, kept under the renewed lease
            match run.phase:
                case Discarding(successor=successor) if (
                    successor is not None and successor.attempt == attempt
                ):
                    serving = successor

                case Entering() | Attempting() | Recording() as phase if (
                    phase.held.attempt == attempt
                ):
                    serving = phase

                case _:
                    pass

        if run is not None and serving is not None:
            self._hold(run, issued, self._step)
            if claimed.cancel_requested and not isinstance(serving, Recording):
                serving.termination.request("cancel")

            return

        if (task.identifier, attempt) in self._interruptions:
            return

        end: AttemptRetried | AttemptFailed = self._failed_end(
            run, task, attempt, StoredInterrupted()
        )
        self._interruptions[task.identifier, attempt] = Interruption(claimed=claimed, end=end)
        self._io += 1
        self._emit(RecordInterruption(identifier=task.identifier, attempt=attempt, end=end))

    # --- host ----------------------------------------------------------------------------

    def _scope_entered(
        self,
        event: ScopeEntered,
        /,
    ) -> None:
        run: Run | None = self._run(event.identifier, event.serial)
        if run is None:
            return

        run.host = HostLive(context=event.context)
        phase: Phase = run.phase
        if not isinstance(phase, Entering):
            return

        reason = phase.termination.reason
        if reason is None:
            run.phase = Attempting(held=phase.held, termination=phase.termination)
            self._announce(run, phase.held, phase.termination)

        else:
            self._finish_attempt(run, phase.held, AttemptTerminated(reason=reason, discarded=None))

    def _scope_failed(
        self,
        event: ScopeFailed,
        /,
    ) -> None:
        self._hosts.discard(event.serial)
        run: Run | None = self._run(event.identifier, event.serial)
        if run is None:
            return

        run.host = _HOST_GONE
        phase: Phase = run.phase
        if not isinstance(phase, Entering):
            return

        reason = phase.termination.reason
        if reason is not None:
            self._finish_attempt(run, phase.held, AttemptTerminated(reason=reason, discarded=None))
            return

        self._log(
            ObservabilityLevel.ERROR,
            None,
            "Managed task %s scope could not be entered: %s, %s",
            run.task.name,
            event.identifier,
            exception_type_name(event.exception),
        )
        self._finish_attempt(
            run,
            phase.held,
            AttemptRaised(
                stage="preparation",
                exception=event.exception,
            ),
        )

    def _scope_exited(
        self,
        event: ScopeExited,
        /,
    ) -> None:
        exception: BaseException | None = event.exception
        self._hosts.discard(event.serial)
        run: Run | None = self._run(event.identifier, event.serial)
        if run is not None and exception is not None and is_interpreter_exit(exception):
            # an interpreter exit, which records and releases nothing: the lease is left
            # to expire and the attempt is found as interrupted when the store outlives it
            run.host = _HOST_GONE
            self._end(run)
            return

        # a cancelled host is the end of a run which the runtime itself cut short
        if exception is not None and not isinstance(exception, CancelledError):
            self._log(
                ObservabilityLevel.ERROR,
                None,
                "Managed task run failed: %s",
                exception_type_name(exception),
            )

        if run is None:
            return

        run.host = _HOST_GONE
        phase: Phase = run.phase
        if isinstance(phase, Entering | Attempting):
            if isinstance(phase, Attempting):
                phase.termination.deliver()

            self._orphan_release(run.task, phase.held.attempt)
            self._end(run)

        elif isinstance(phase, Discarding):
            phase.termination.deliver()
            if phase.successor is not None:
                self._orphan_release(run.task, phase.successor.attempt)

            self._end(run)

        elif isinstance(phase, Parked):
            self._end(run)

        # recording and releasing go on without the host

    def _attempt_ended(
        self,
        event: AttemptEnded,
        /,
    ) -> None:
        run: Run | None = self._run(event.identifier, event.serial)
        if run is None:
            return

        phase: Phase = run.phase
        attempt: int = event.attempt
        if isinstance(phase, Attempting) and phase.held.attempt == attempt:
            self._finish_attempt(run, phase.held, event.result)

        elif isinstance(phase, Discarding) and phase.attempt == attempt:
            successor: Successor | None = phase.successor
            if successor is not None and self._lifecycle == "open":
                self._begin_successor(run, successor)

            else:
                if successor is not None:
                    self._orphan_release(run.task, successor.attempt)

                self._end(run)

        else:
            self._impossible(run, run.task, attempt, "an attempt ended which is not the current")

    def _finish_attempt(
        self,
        run: Run,
        held: Held,
        result: AttemptResult,
        /,
    ) -> None:
        self._emit(StopTimer(key=TaskTimer(kind="limit", identifier=run.task.identifier)))
        end: AttemptEnd | None = self._attempt_end(run, held, result)
        if end is None:
            run.phase = Releasing(held=held)
            self._io += 1
            self._emit(
                Release(
                    identifier=run.task.identifier,
                    serial=run.serial,
                    attempt=held.attempt,
                    context=self._context(run),
                )
            )
            return

        recording: Recording = Recording(held=held, end=end)
        run.phase = recording
        self._io += 1
        self._emit(
            Record(
                identifier=run.task.identifier,
                serial=run.serial,
                attempt=held.attempt,
                end=end,
                context=self._context(run),
            )
        )

    def _failed_end(
        self,
        run: Run | None,
        task: NewTask,
        attempt: int,
        cause: AttemptRaised | TimeLimitTermination | StoredInterrupted,
        /,
    ) -> AttemptRetried | AttemptFailed:
        # decides by the policy of the registered task, which a retry decision of the user
        # shapes: it is given the original exception of what was raised, otherwise the error
        # of the failure, never recorded, and when it raises or gives a delay which is no
        # finite number of at least 0 the task fails as it did
        failure: StoredAttemptFailure
        error: BaseException
        match cause:
            case AttemptRaised(stage=stage, exception=exception):
                failure = raised_failure(stage, exception)
                error = exception

            case TimeLimitTermination(limit=limit):
                failure = StoredTimeLimit()
                error = task_error(failure, time_limit=limit)

            case StoredInterrupted():
                failure = cause
                error = task_error(failure, time_limit=None)

        registered: RegisteredTask[Never, State | None] = self._tasks[task.name]
        if attempt > registered.retry_limit or not isinstance(error, Exception):
            # an error which is not an `Exception`, a group holding a cancellation, is
            # never caught, as `retry` does
            return AttemptFailed(failure=failure)

        delay: float
        try:
            if not registered.retry_catching(error):
                return AttemptFailed(failure=failure)

            delay = float(registered.retry_delay(attempt, error))

        except Exception as exc:
            self._log(
                ObservabilityLevel.ERROR,
                run,
                "Managed task %s retry decision raised, it is not retried: %s, %s",
                task.name,
                task.identifier,
                exception_type_name(exc),
            )
            return AttemptFailed(failure=failure)

        try:
            return AttemptRetried(failure=failure, delay=delay)

        except ValueError:
            self._log(
                ObservabilityLevel.ERROR,
                run,
                "Managed task %s retry delay is not finite or is negative, it is not retried: %s",
                task.name,
                task.identifier,
            )
            return AttemptFailed(failure=failure)

    def _attempt_end(
        self,
        run: Run,
        held: Held,
        result: AttemptResult,
        /,
    ) -> AttemptEnd | None:
        # none when the attempt is released instead of recorded
        task: NewTask = run.task
        match result:
            case AttemptReturned(text=text):
                return AttemptCompleted(result=text)

            case AttemptRaised() as raised:
                return self._failed_end(run, task, held.attempt, raised)

            case AttemptInterrupted():
                return self._failed_end(run, task, held.attempt, StoredInterrupted())

            case AttemptTerminated(reason=reason, discarded=discarded):
                if discarded is not None:
                    self._log_attempt(
                        ObservabilityLevel.WARNING,
                        run,
                        task,
                        held.attempt,
                        "%s after %s was requested, what it did is discarded: %s",
                        discarded,
                        reason,
                        task.identifier,
                    )

                match reason:
                    case "cancel":
                        return AttemptCancelled()

                    case TimeLimitTermination():
                        return self._failed_end(run, task, held.attempt, reason)

                    case "close":
                        return None

    def _time_limit_elapsed(
        self,
        event: TimeLimitElapsed,
        /,
    ) -> None:
        run: Run | None = self._run(event.identifier, event.serial)
        if run is None:
            return

        phase: Phase = run.phase
        if isinstance(phase, Entering | Attempting) and phase.held.attempt == event.attempt:
            phase.termination.request(TimeLimitTermination(limit=event.limit))

        elif (
            isinstance(phase, Discarding)
            and phase.successor is not None
            and phase.successor.attempt == event.attempt
        ):
            phase.successor.termination.request(TimeLimitTermination(limit=event.limit))

    # --- store replies -------------------------------------------------------------------

    def _record_replied(
        self,
        event: RecordReplied,
        /,
    ) -> None:
        run: Run | None = self._run(event.identifier, event.serial)
        if (
            run is None
            or not isinstance(run.phase, Recording)
            or run.phase.held.attempt != event.attempt
        ):
            return

        result: StoredStatus | StoreFailure | CallCancelled | None = event.result
        if isinstance(result, StoreFailure | CallCancelled):
            self._record_failed(run, run.phase, result)

        elif result is None:
            self._record_unheld(run, run.phase)

        else:
            self._record_stored(run, run.phase, result)

    def _record_failed(
        self,
        run: Run,
        phase: Recording,
        failure: StoreFailure | CallCancelled,
        /,
    ) -> None:
        task: NewTask = run.task
        if isinstance(failure, StoreFailure):
            self._log_attempt(
                ObservabilityLevel.ERROR,
                run,
                task,
                phase.held.attempt,
                "could not be recorded, retrying: %s, %s",
                task.identifier,
                exception_type_name(failure.exception),
            )

        # awaiters read the store from now on, the lease is renewed meanwhile
        self._poll_wanted = True
        if self._lifecycle == "cut_off":
            self._abandon_record(task, phase.held.attempt, run)
            self._end(run)

        else:
            run.phase = phase.updating(call="waiting")

    def _record_unheld(
        self,
        run: Run,
        phase: Recording,
        /,
    ) -> None:
        # another runtime holds the task, or this attempt is not its current one: what this
        # attempt ended with is discarded, the store knows the outcome
        self._log_attempt(
            ObservabilityLevel.WARNING,
            run,
            run.task,
            phase.held.attempt,
            "not recorded, its lease is not held,"
            " the outcome is unknown here and is read from the store: %s",
            run.task.identifier,
        )
        self._poll_wanted = True
        if isinstance(phase.end, AttemptRetried) and self._can_park(run):
            run.phase = Parked(attempts=phase.held.attempt)
            self._claim_wanted = True

        else:
            self._end(run)

    def _record_stored(
        self,
        run: Run,
        phase: Recording,
        status: StoredStatus,
        /,
    ) -> None:
        match status:
            case StoredFinished() as finished:
                self._finished(run, phase, finished)

            case StoredRetryPending():
                self._record_retried(run, phase)

            case StoredQueued() | StoredRunning():
                self._impossible(
                    run,
                    run.task,
                    phase.held.attempt,
                    "a record left the task queued or running",
                )
                self._end(run)

    def _record_retried(
        self,
        run: Run,
        phase: Recording,
        /,
    ) -> None:
        task: NewTask = run.task
        attempt: int = phase.held.attempt
        end: AttemptEnd = phase.end
        if not isinstance(end, AttemptRetried):
            self._impossible(run, task, attempt, "a retry pending after an end without one")
            self._end(run)
            return

        self._log_attempt(
            ObservabilityLevel.WARNING,
            run,
            task,
            attempt,
            "failed, retrying in %s s: %s, %s",
            end.delay,
            _describe(end.failure, task),
            task.identifier,
        )
        if self._can_park(run):
            run.phase = Parked(attempts=attempt)
            self._emit(
                StartTimer(
                    key=TaskTimer(kind="retry", identifier=task.identifier),
                    delay=end.delay,
                    event=RetryDue(),
                )
            )
            self._poll_wanted = True
            self._claim_wanted = True

        else:
            self._end(run)

    def _finished(
        self,
        run: Run,
        phase: Recording,
        finished: StoredFinished,
        /,
    ) -> None:
        task: NewTask = run.task
        attempt: int = phase.held.attempt
        if isinstance(phase.end, AttemptCompleted) and isinstance(
            finished.outcome, StoredCancelled
        ):
            # a cancel the store accepted wins over what the attempt returned
            self._log_attempt(
                ObservabilityLevel.WARNING,
                run,
                task,
                attempt,
                "returned after its cancellation was accepted, what it returned is discarded: %s",
                task.identifier,
            )

        self._fix_result(run, task, finished, attempt)
        self._end(run)

    def _fix_result(
        self,
        run: Run | None,
        task: NewTask,
        finished: StoredFinished,
        attempts: int,
        /,
    ) -> None:
        try:
            result: TaskResult[State | None] = task_result(
                finished,
                result=self._tasks[task.name].result,
                time_limit=task.time_limit,
            )

        except Exception as exc:
            self._fail_awaiters(task.identifier, exc)
            return

        if isinstance(finished.outcome, StoredFailed):
            self._log(
                ObservabilityLevel.ERROR,
                run,
                "Managed task %s failed after %d attempts, last: %s: %s",
                task.name,
                attempts,
                result.content,
                task.identifier,
            )

        self._log(
            ObservabilityLevel.DEBUG,
            run,
            "Managed task %s outcome fixed: %s",
            task.name,
            task.identifier,
        )
        self._resolve(task.identifier, result)

    def _interruption_recorded(
        self,
        event: InterruptionRecorded,
        /,
    ) -> None:
        identifier: UUID = event.identifier
        attempt: int = event.attempt
        interruption: Interruption | None = self._interruptions.get((identifier, attempt))
        if interruption is None:
            return

        task: NewTask = interruption.claimed.task
        result: StoredStatus | StoreFailure | CallCancelled | None = event.result
        if isinstance(result, StoreFailure | CallCancelled):
            if isinstance(result, StoreFailure):
                self._log_attempt(
                    ObservabilityLevel.ERROR,
                    None,
                    task,
                    attempt,
                    "interruption could not be recorded, retrying: %s, %s",
                    identifier,
                    exception_type_name(result.exception),
                )

            if self._lifecycle == "cut_off":
                self._abandon_record(task, attempt, None)
                del self._interruptions[identifier, attempt]

            else:
                self._interruptions[identifier, attempt] = interruption.updating(call="waiting")

            return

        del self._interruptions[identifier, attempt]
        run: Run | None = self._runs.get(identifier)
        parked: Run | None = run if run is not None and isinstance(run.phase, Parked) else None
        match (result, interruption.end):
            case (StoredFinished() as finished, _):
                self._fix_result(None, task, finished, attempt)
                if parked is not None:
                    self._end(parked)

            case (StoredRetryPending(), AttemptRetried() as retried):
                self._interruption_retried(parked, task, retried, attempt)

            case _:
                pass  # taken by another runtime, or nothing to wait for

    def _interruption_retried(
        self,
        parked: Run | None,
        task: NewTask,
        end: AttemptRetried,
        attempt: int,
        /,
    ) -> None:
        self._log_attempt(
            ObservabilityLevel.WARNING,
            None,
            task,
            attempt,
            "failed, retrying in %s s: %s, %s",
            end.delay,
            _describe(end.failure, task),
            task.identifier,
        )
        if parked is not None and isinstance(parked.phase, Parked):
            if parked.phase.attempts == attempt - 1:
                parked.phase = Parked(attempts=attempt)

        if self._lifecycle == "open":
            self._emit(
                StartTimer(
                    key=TaskTimer(kind="retry", identifier=task.identifier),
                    delay=end.delay,
                    event=RetryDue(),
                )
            )

    def _release_replied(
        self,
        event: ReleaseReplied,
        /,
    ) -> None:
        identifier: UUID = event.identifier
        attempt: int = event.attempt
        result: StoredStatus | StoreFailure | CallCancelled | None = event.result
        run: Run | None = None if event.serial is None else self._run(identifier, event.serial)
        if isinstance(result, StoreFailure):
            # the lease is left to expire
            self._log(
                ObservabilityLevel.ERROR,
                run,
                "Managed task attempt %d could not be released: %s, %s",
                attempt,
                identifier,
                exception_type_name(result.exception),
            )

        elif isinstance(result, CallCancelled):
            pass  # the lease is left to expire, nothing the store did

        elif isinstance(result, StoredFinished) and isinstance(result.outcome, StoredCancelled):
            cancelled: TaskResult[State | None] = cancelled_result(result.finished)
            self._released[identifier] = cancelled
            name: str = "?" if run is None else run.task.name
            self._log(
                ObservabilityLevel.DEBUG, run, "Managed task %s outcome fixed: %s", name, identifier
            )
            self._resolve(identifier, cancelled)

        if (
            run is not None
            and isinstance(run.phase, Releasing)
            and run.phase.held.attempt == attempt
        ):
            self._end(run)

    def _renew_replied(
        self,
        event: RenewReplied,
        /,
    ) -> None:
        self._io -= 1
        self._renewal = "wanted" if self._renewal == "inflight_wanted" else "idle"
        result: LeaseRenewal | StoreFailure | CallCancelled = event.result
        if self._failed_store(result, "Managed tasks lease renewal failed: %s"):
            return

        for identifier in event.asked.keys() & result.leases.keys():
            self._refresh(identifier, event.issued)

        for identifier, attempt in event.asked.items():
            run: Run | None = self._runs.get(identifier)
            if run is not None and isinstance(run.phase, Discarding):
                self._successor_lease(run, run.phase, attempt, event.issued, result)

            elif (
                run is not None
                and isinstance(run.phase, Entering | Attempting)
                and run.phase.held.attempt == attempt
                and run.phase.held.granted < event.issued
            ):
                self._lease(run, run.phase, result.leases.get(identifier))

    def _refresh(
        self,
        identifier: UUID,
        issued: int,
        /,
    ) -> None:
        # the store kept the lease on this task, the holds of the run are as young as the call
        run: Run | None = self._runs.get(identifier)
        if run is not None:
            self._hold(run, issued)

    def _hold(
        self,
        run: Run,
        issued: int,
        granted: int | None = None,
        /,
    ) -> None:
        # the lease held for the run: the one of its attempt, or of the successor of a
        # discarded one
        match run.phase:
            case Entering() | Attempting() | Recording() as phase:
                run.phase = phase.updating(held=phase.held.renewed(issued, granted))

            case Discarding(successor=successor) as phase if successor is not None:
                run.phase = phase.updating(
                    successor=successor.updating(held=successor.held.renewed(issued, granted))
                )

            case _:
                pass

    def _successor_lease(
        self,
        run: Run,
        phase: Discarding,
        attempt: int,
        issued: int,
        result: LeaseRenewal,
        /,
    ) -> None:
        successor: Successor | None = phase.successor
        if (
            successor is None
            or successor.attempt != attempt
            or successor.held.granted >= issued
            or run.task.identifier in result.leases
        ):
            return

        self._drop_successor(run, phase, successor)

    def _drop_successor(
        self,
        run: Run,
        phase: Discarding,
        successor: Successor,
        /,
    ) -> None:
        # the lease is gone, nothing is left to release
        self._log_attempt(
            ObservabilityLevel.WARNING,
            run,
            run.task,
            successor.attempt,
            "lease lost before it started, it is dropped: %s",
            run.task.identifier,
        )
        run.phase = phase.updating(successor=None)
        self._emit(StopTimer(key=TaskTimer(kind="limit", identifier=run.task.identifier)))

    def _lease(
        self,
        run: Run,
        phase: Entering | Attempting,
        cancel_requested: bool | None,
        /,
    ) -> None:
        # none when the lease is not held any more
        if cancel_requested is None:
            self._discard_attempt(run, phase, None)

        elif cancel_requested:
            phase.termination.request("cancel")

    def _discard_attempt(
        self,
        run: Run,
        phase: Entering | Attempting,
        successor: Successor | None,
        /,
    ) -> None:
        # the lease of the attempt is lost: an attempt not started is ended, one running is
        # cancelled and discarded
        self._log_attempt(
            ObservabilityLevel.WARNING,
            run,
            run.task,
            phase.held.attempt,
            "lease lost, its attempt is cancelled and discarded: %s",
            run.task.identifier,
        )
        if isinstance(phase, Entering):
            self._end(run)
            return

        phase.termination.deliver()
        self._emit(StopTimer(key=TaskTimer(kind="limit", identifier=run.task.identifier)))
        run.phase = Discarding(
            attempt=phase.held.attempt, termination=phase.termination, successor=successor
        )

    def _read_replied(
        self,
        event: ReadReplied,
        /,
    ) -> None:
        self._io -= 1
        self._read_inflight = False
        result: Mapping[UUID, StoredTask] | StoreFailure | CallCancelled = event.result
        if self._failed_store(result, "Managed tasks outcome poll failed: %s"):
            return

        stable: bool = event.epoch is not None and event.epoch == self._claim_epoch
        for identifier in event.asked:
            item: StoredTask | None = result.get(identifier)
            self._unpark(identifier, event.parks.get(identifier), item, stable)
            if identifier in self._awaiters:
                self._read_outcome(identifier, item)

    def _unpark(
        self,
        identifier: UUID,
        park: Park | None,
        item: StoredTask | None,
        stable: bool,
        /,
    ) -> None:
        run: Run | None = self._runs.get(identifier)
        # only the run still parked as it was when the read was asked for
        if (
            run is None
            or park is None
            or not isinstance(run.phase, Parked)
            or run.serial != park.serial
            or run.phase.attempts != park.attempts
        ):
            return

        if (
            item is None
            or len(item.failures) != park.attempts
            or isinstance(item.status, StoredFinished)
        ):
            self._end(run)  # run elsewhere, finished, or no more

        elif isinstance(item.status, StoredRunning):
            # a read which could have been issued before a claim committed is not trusted
            if stable and not any(key[0] == identifier for key in self._interruptions):
                self._end(run)

    def _read_outcome(
        self,
        identifier: UUID,
        item: StoredTask | None,
        /,
    ) -> None:
        if item is None:
            self._fail_awaiters(
                identifier,
                LookupError(f"Managed task {identifier} is not held by the store"),
            )
            return

        registered: RegisteredTask[Never, State | None] | None = self._tasks.get(item.task.name)
        if registered is None:
            return

        result: type[State] | type[None] = registered.result

        try:
            outcome: TaskResult[State | None] | None = stored_result(item, result=result)

        except Exception as exc:
            self._fail_awaiters(identifier, exc)
            return

        if outcome is not None:
            self._resolve(identifier, outcome)
