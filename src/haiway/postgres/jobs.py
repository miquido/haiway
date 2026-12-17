from asyncio import (
    FIRST_COMPLETED,
    CancelledError,
    Future,
    Task,
    get_running_loop,
    sleep,
    timeout,
    wait,
)
from base64 import b64decode, urlsafe_b64encode
from collections.abc import (
    AsyncGenerator,
    Callable,
    Collection,
    Coroutine,
    Generator,
    Mapping,
    Sequence,
    Set,
)
from contextlib import asynccontextmanager, contextmanager
from contextvars import Context, copy_context
from datetime import datetime
from functools import partial
from json import dumps, loads
from math import ceil, inf, isfinite
from secrets import SystemRandom
from textwrap import indent
from typing import Any, Final, Literal, Protocol, final, get_args
from uuid import UUID, uuid7

from haiway.context import ctx
from haiway.context.jobs.checks import (
    check_page_limit,
    check_retry_delay,
    check_schedule_delay,
    check_schedule_key,
    check_schedule_period,
    check_time_limit,
)
from haiway.context.jobs.store import JobsStore, JobsStoreSession
from haiway.context.jobs.types import (
    JobAttempt,
    JobAttemptEnd,
    JobAttemptFailed,
    JobAttemptFinished,
    JobAttemptRetried,
    JobAttemptReturned,
    JobCancel,
    JobCancelled,
    JobClaim,
    JobClaimWait,
    JobContentRejected,
    JobError,
    JobFail,
    JobFetch,
    JobFetchOutcome,
    JobFinish,
    JobOutcomeWait,
    JobPending,
    JobQuery,
    JobRelease,
    JobRequest,
    JobResult,
    JobRetry,
    JobReturn,
    JobSchedule,
    JobScheduleDrop,
    JobSchedulePut,
    JobSchedulesQuery,
    JobSettledOutcome,
    JobSpawn,
    JobStatus,
    JobSummary,
)
from haiway.context.observability import ObservabilityLink
from haiway.postgres.client import PostgresConnectionPool
from haiway.postgres.state import (
    MIGRATIONS_ADVISORY_LOCK_STATEMENT,
    MIGRATIONS_ADVISORY_UNLOCK_STATEMENT,
    MIGRATIONS_LOCK_TIMEOUT_RESET_STATEMENT,
    MIGRATIONS_LOCK_TIMEOUT_STATEMENT,
    PostgresConnection,
)
from haiway.postgres.types import (
    PostgresErrorCode,
    PostgresException,
    PostgresRow,
    PostgresValue,
)
from haiway.types import Missing
from haiway.utils.pagination import Paginated, Pagination, PaginationToken

__all__ = (
    "PostgresJobStore",
    "migrate_postgres_jobs",
)

# the stored statuses, a job claimed is a pending one by the stored status
type _StoredStatus = Literal["pending", "failed", "finished", "cancelled"]
type _SettledStatus = Literal["failed", "finished", "cancelled"]
_STORED_STATUSES: Final[tuple[_StoredStatus, ...]] = get_args(_StoredStatus.__value__)

# seconds before a wait reads the store again while it has nothing to return and is not woken by
# notifications, doubled after every read
_POLL_DELAY_MIN: Final[float] = 0.05
_POLL_DELAY_MAX: Final[float] = 2.0
# seconds between the probes of a listening connection, and seconds a probe may take: the driver
# never notices a connection dropped silently, so a probe which does not answer replaces it - the
# notifications it would miss are missed for both at most, a third of the bound of every wait
_PROBE_INTERVAL: Final[float] = 15.0
_PROBE_TIMEOUT: Final[float] = 5.0
_PROBE_STATEMENT: Final[str] = "SELECT 1"
# seconds before a listening connection is made again once it was lost or could not be made,
# doubled after every failure and back to the least once a probe answered
_RECONNECT_DELAY_MIN: Final[float] = 0.1
_RECONNECT_DELAY_MAX: Final[float] = 5.0
# the least connections of the pool of a listening store: one held by the listening of a session,
# one at least for its other operations, which would wait for the held one otherwise
_LISTENING_CONNECTION_LIMIT_MIN: Final[int] = 2
# seconds over which a wait spreads the read of a job due now once claims of its session lost a
# job to other sessions: none while its claims win, at least the least once one lost, doubled
# after each one lost up to the most - every session woken for one job reads at once otherwise,
# and all but one lose it
_SPREAD_MIN: Final[float] = 0.01
_SPREAD_MAX: Final[float] = 0.25

# the sqlstates of JSON text JSONB cannot hold: characters it refuses, text which is not JSON, and
# values over its size limits
_REJECTING_ERROR_CODES: Final[frozenset[str]] = frozenset(
    (
        PostgresErrorCode.untranslatable_character,
        PostgresErrorCode.invalid_text_representation,
        PostgresErrorCode.program_limit_exceeded,
    )
)


def _encode_token(
    created: datetime,
    identifier: UUID,
) -> str:
    return urlsafe_b64encode(
        dumps({"created": created.isoformat(), "identifier": str(identifier)}).encode()
    ).decode()


def _decoded[Decoded](
    token: PaginationToken,
    decoding: Callable[[Any], Decoded],  # given the JSON as loads returns it, untyped
    /,
    *,
    invalid: str,
) -> Decoded:
    # never echoes the token: it is caller input
    if not isinstance(token, str):  # a token of another store
        raise ValueError(invalid)

    try:
        return decoding(loads(b64decode(token, altchars=b"-_", validate=True)))

    # RecursionError: a nesting too deep for the stack of the decoder
    except (ValueError, TypeError, RecursionError) as exc:
        raise ValueError(invalid) from exc


def _keyset(payload: Any) -> tuple[datetime, UUID]:
    match payload:
        case {"created": str() as created, "identifier": str() as identifier, **rest} if not rest:
            position: datetime = datetime.fromisoformat(created)
            if position.tzinfo is None:
                raise ValueError("no time zone")

            return position, UUID(identifier)

        case _:
            raise ValueError("unexpected shape")


def _encode_key_token(key: str) -> str:
    return urlsafe_b64encode(dumps({"key": key}).encode()).decode()


def _schedule_key(payload: Any) -> str:
    match payload:
        # a key with NUL is none this store handed out: PostgreSQL TEXT cannot hold it
        case {"key": str() as key, **rest} if key and "\x00" not in key and not rest:
            return key

        case _:
            raise ValueError("unexpected shape")


def _unexpected(
    what: str,
    value: object,
) -> PostgresException:
    # the value is a column of the job tables, never an argument or a result
    return PostgresException(f"Unexpected {what} in the stored jobs: {value!r}")


def _stored_status(row: PostgresRow) -> _StoredStatus:
    stored: str = row.get_str("status", required=True)
    for status in _STORED_STATUSES:
        if status == stored:
            return status

    # a status a newer version stored
    raise _unexpected("status", stored)


def _outcome(
    identifier: UUID,
    row: PostgresRow,
) -> JobResult | JobError | JobCancelled | JobPending:
    name: str = row.get_str("name", required=True)
    match _stored_status(row):
        case "pending":
            return JobPending(name=name, identifier=identifier)

        case "finished":
            return JobResult(
                name=name,
                identifier=identifier,
                content=row.get_str("result", required=True),
            )

        case "cancelled":
            return JobCancelled(name=name, identifier=identifier)

        case "failed":
            detail: str | None = row.get_str("detail")
            return JobError(
                name=name,
                identifier=identifier,
                detail=Missing if detail is None else detail,
            )


def _summaries(rows: Sequence[PostgresRow]) -> Sequence[JobSummary]:
    # rows of one job are adjacent, its attempts in number order
    summaries: list[JobSummary] = []
    attempts: list[JobAttempt] = []
    current: PostgresRow | None = None
    for row in rows:
        if current is None or row.get_uuid("identifier", required=True) != current.get_uuid(
            "identifier", required=True
        ):
            if current is not None:
                summaries.append(_summary(current, attempts))

            current = row
            attempts = []

        runner: UUID | None = row.get_uuid("attempt_runner")
        if runner is not None:
            attempts.append(
                JobAttempt(
                    runner=runner,
                    started=row.get_datetime("attempt_started", required=True),
                    end=_attempt_end(row),
                )
            )

    if current is not None:
        summaries.append(_summary(current, attempts))

    return summaries


def _attempt_end(row: PostgresRow) -> JobAttemptEnd | Missing:
    outcome: str | None = row.get_str("attempt_outcome")
    if outcome is None:
        return Missing

    ended: datetime = row.get_datetime("attempt_ended", required=True)
    detail: str | None = row.get_str("attempt_detail")
    match outcome:
        case "finished":
            return JobAttemptFinished(ended=ended)

        case "failed":
            return JobAttemptFailed(
                ended=ended,
                detail=Missing if detail is None else detail,
            )

        case "retried":
            return JobAttemptRetried(
                ended=ended,
                detail=Missing if detail is None else detail,
            )

        case "returned":
            return JobAttemptReturned(ended=ended)

        case _:  # an outcome a newer version stored
            raise _unexpected("outcome", outcome)


def _summary(
    row: PostgresRow,
    attempts: Sequence[JobAttempt],
) -> JobSummary:
    claimable: datetime | None = row.get_datetime("claimable")
    cancelled: datetime | None = row.get_datetime("cancelled")
    schedule: str | None = row.get_str("schedule")
    return JobSummary(
        name=row.get_str("name", required=True),
        identifier=row.get_uuid("identifier", required=True),
        attempts=tuple(attempts),
        created=row.get_datetime("created", required=True),
        claimable=Missing if claimable is None else claimable,
        cancelled=Missing if cancelled is None else cancelled,
        schedule=Missing if schedule is None else schedule,
    )


def _schedule_of(row: PostgresRow) -> JobSchedule:
    return JobSchedule(
        key=row.get_str("key", required=True),
        name=row.get_str("name", required=True),
        period=row.get_float("period", required=True),
        delay=row.get_float("delay", required=True),
        occurrence=row.get_uuid("occurrence", required=True),
    )


def _origin(
    identifier: UUID,
    origin: str | None,
) -> ObservabilityLink | Missing:
    if origin is None:
        return Missing

    # the origin only links observability, a job is as runnable without it
    try:
        return ObservabilityLink.from_json(origin)

    except Exception as exc:
        ctx.log_warning(
            "Job store dropped the origin of job %s which cannot be decoded: %s",
            identifier,
            exc.__class__.__qualname__,
        )
        return Missing


@contextmanager
def _decoding(name: str) -> Generator[None]:
    # a value this version does not know keeps the error which names it
    try:
        yield

    except (ValueError, TypeError) as exc:
        raise PostgresException(f"Job store {name} read a value it cannot decode") from exc


@contextmanager
def _operation(name: str) -> Generator[None]:
    # names the operation only, never an argument or a result: a driver error keeps its
    # sqlstate, and a value which cannot be decoded is reported as a storage failure
    with _decoding(name):
        try:
            yield

        except PostgresException as exc:
            raise PostgresException(
                f"Job store {name} failed",
                sqlstate=exc.sqlstate,
            ) from exc


@contextmanager
def _rejecting(name: str) -> Generator[None]:
    # the driver error is dropped with its sqlstate: its context quotes the JSON given
    try:
        yield

    except PostgresException as exc:
        if exc.sqlstate not in _REJECTING_ERROR_CODES:
            raise

        raise JobContentRejected(f"Job store {name} cannot hold the content given") from None


async def _chained(
    connection: PostgresConnection,
    changed: Sequence[PostgresRow],
    identifier: UUID,
) -> Sequence[PostgresRow]:
    # the jobs changed and the successor the chain records, in the transaction of the settling,
    # when the statement finds the job settled and still the occurrence of its schedule
    return (
        *changed,
        *await connection.fetch(JOB_SCHEDULE_CHAIN_STATEMENT, identifier, uuid7()),
    )


async def _notify(
    connection: PostgresConnection,
    changed: Sequence[PostgresRow],
) -> None:
    # after the commit of the write which returned the jobs changed, on its connection. The write
    # stands whatever happens here: a failure is logged, by its type only as the statement carries
    # names, and the waits notice the change by their bound. A cancellation is raised as from any
    # statement of the operation, and the change is noticed the same way
    if not changed:
        return  # nothing the waits are told of

    identifiers: list[UUID] = [row.get_uuid("identifier", required=True) for row in changed]
    names: list[str] = [row.get_str("name", required=True) for row in changed]
    claimable: list[datetime | None] = [row.get_datetime("claimable") for row in changed]
    try:
        await connection.execute(JOBS_NOTIFY_STATEMENT, identifiers, names, claimable)

    except PostgresException as exc:
        ctx.log_error(
            "Job store failed to notify the waits of a change, they notice it by their bound: %s",
            exc.__class__.__qualname__,
        )


# what woke a wait since it last looked: the store has to be read again at once - the listening
# changed, nothing is replayed - a job of its names is claimable now, a notification asks for a
# read - the settling of its job, or one which does not parse, which anyone can send, so it is
# read by the pacing - or a job of its names is claimable sooner, from the loop time given
type _Woken = Literal["read", "due", "notified"] | float
# what a waiter holds: what woke it, or the closing of its session, which it keeps from then on
type _Wake = _Woken | Literal["closed"]


def _merged(
    earlier: _Wake,
    later: _Wake,
) -> _Wake:
    # the closing covers every other cause, a read any but it, a job due now a read by the pacing
    # - the claim made then reads the store - and a read by the pacing any job due later
    if "closed" in (earlier, later):
        return "closed"

    if "read" in (earlier, later):
        return "read"

    if "due" in (earlier, later):
        return "due"

    if "notified" in (earlier, later):
        return "notified"

    return min(earlier, later)


def _resolve(future: Future[None]) -> None:
    if not future.done():  # resolved already, or cancelled
        future.set_result(None)


def _closed() -> PostgresException:
    return PostgresException("Job store session is closed")


@final
class _Waiter:
    # a wait in progress, registered for as long as it lasts, which looks at what woke it between
    # its reads of the store
    __slots__ = ("_waiting", "_woken")

    def __init__(self) -> None:
        self._woken: _Wake | None = None  # None when nothing woke it since it last looked
        self._waiting: Future[None] | None = None  # set while it waits

    def wake(
        self,
        woken: _Wake,
        /,
    ) -> None:
        self._woken = woken if self._woken is None else _merged(self._woken, woken)
        if self._waiting is not None:
            _resolve(self._waiting)

    async def woken(
        self,
        after: float | None,
        /,
    ) -> _Woken | None:
        # what woke it since it last looked, waited for when nothing did yet - None once `after`
        # seconds passed first, when given - raising once its session closed
        if self._woken is None:
            loop = get_running_loop()
            waiting: Future[None] = loop.create_future()
            timer = None if after is None else loop.call_later(after, _resolve, waiting)
            self._waiting = waiting
            try:
                await waiting

            finally:
                self._waiting = None
                if timer is not None:
                    timer.cancel()

        match self._woken:
            case "closed":
                raise _closed()

            case woken:
                self._woken = None
                return woken


@final
class _Pacing:
    # the reads of the store by waits which found nothing they wait for: the next one no sooner
    # than the delay after the last, doubled after every one, back to the least once it is found
    # - however often notifications, forged ones included, wake the waits
    __slots__ = ("_delay", "_ready")

    def __init__(self) -> None:
        self._delay: float = _POLL_DELAY_MIN
        self._ready: float = -inf  # the loop time from which the next read is made

    @property
    def ready(self) -> float:
        return self._ready

    def missed(self) -> None:
        self._ready = get_running_loop().time() + self._delay
        self._delay = min(self._delay * 2, _POLL_DELAY_MAX)

    def found(self) -> None:
        self._delay = _POLL_DELAY_MIN
        self._ready = -inf


async def _paused(
    waiter: _Waiter,
    until: float,
    /,
) -> None:
    # until the loop time, raising once the session closes - what wakes the wait meanwhile is
    # covered by the read which follows
    loop = get_running_loop()
    while (left := until - loop.time()) > 0:
        await waiter.woken(left)


async def _claimable_woken(
    wakes: _Wakes,
    waiter: _Waiter,
    /,
    *,
    deadline: float | None,
    reading: float | None,
) -> Literal["due", "read"]:
    # how a wait for claimable jobs ends: a job of its names is due - by a notification, or by
    # the loop time of the deadline - or the store is to be read again: at once once the
    # listening changed, otherwise from the loop time of reading, None for not until a
    # notification asks for it
    loop = get_running_loop()
    while True:
        ending: float | None = deadline
        ended: Literal["due", "read"] = "due"
        if reading is not None and (deadline is None or reading < deadline):
            ending = reading
            ended = "read"

        woken: _Woken | None = await waiter.woken(None if ending is None else ending - loop.time())
        match woken:
            case None:
                return ended

            case "due" | "read":
                return woken

            case "notified":
                reading = wakes.claim_pacing.ready if reading is None else reading

            case sooner:
                deadline = sooner if deadline is None else min(deadline, sooner)


class _ListeningConnection(Protocol):
    # what the supervisor uses of the connection asyncpg makes, which it does not annotate

    def add_termination_listener(
        self,
        callback: Callable[[object], None],
        /,
    ) -> None: ...

    def remove_termination_listener(
        self,
        callback: Callable[[object], None],
        /,
    ) -> None: ...

    async def add_listener(
        self,
        channel: str,
        callback: Callable[[object, int, str, str], None],
        /,
    ) -> None: ...

    async def remove_listener(
        self,
        channel: str,
        callback: Callable[[object, int, str, str], None],
        /,
    ) -> None: ...

    async def execute(
        self,
        query: str,
        /,
    ) -> str: ...


@final
class _Reconnection:
    # the failures of the listening connection of a session since it last listened - only the
    # first of a run is an error, never with its message - and the delay before it is made again
    __slots__ = ("_delay", "_failures")

    def __init__(self) -> None:
        self._delay: float = _RECONNECT_DELAY_MIN
        self._failures: int = 0

    def failed(
        self,
        cause: str,
        /,
    ) -> None:
        self._failures += 1
        if self._failures == 1:
            ctx.log_error(
                "Job store stopped listening: %s, waits read the store periodically until it"
                " listens again",
                cause,
            )

        else:
            ctx.log_debug("Job store listening failed again: %s", cause)

    def listening(self) -> None:
        if self._failures:
            ctx.log_info("Job store listening again after %d failures", self._failures)
            self._failures = 0

    def answered(self) -> None:
        self._delay = _RECONNECT_DELAY_MIN  # the connection answered for a whole interval

    async def paused(self) -> None:
        await sleep(self._delay)
        self._delay = min(self._delay * 2, _RECONNECT_DELAY_MAX)


@final
class _Supervised:
    # the task keeping the listening connection of a session, the channels its waits need and the
    # channels the connection listens to now - none while it is not connected
    __slots__ = ("closing", "listening", "needed", "needing", "supervisor")

    def __init__(
        self,
        needed: _Channel,
        supervising: Callable[[_Supervised], Coroutine[None, None, None]],
        context: Context,
    ) -> None:
        self.needed: set[_Channel] = {needed}
        self.listening: frozenset[_Channel] = frozenset()
        # set while the supervisor waits, resolved once a channel is needed which it does not
        # listen to
        self.needing: Future[None] | None = None
        # set while the supervisor holds a connection, resolved by the closing of the session to
        # have it return the connection to the pool - with none held, the closing cancels it
        self.closing: Future[None] | None = None
        self.supervisor: Task[None] = get_running_loop().create_task(
            supervising(self),
            context=context,
        )


def _claimable_notified(notified: str, /) -> tuple[str, _Woken] | None:
    # the name and the wake of a notification of a job claimable, None when the delay or the
    # name does not parse
    milliseconds, separator, name = notified.partition(" ")
    try:
        delay: int = int(milliseconds)
        woken: _Woken = "due" if delay <= 0 else get_running_loop().time() + delay / 1000

    except ValueError, OverflowError:  # not a number, or none a float holds
        return None

    if not separator:
        return None

    return name, woken


def _settled_notified(notified: str, /) -> tuple[UUID, _Woken] | None:
    # the job of a notification of a settling, None when the identifier does not parse
    try:
        return UUID(notified), "notified"

    except ValueError:
        return None


@final
class _Channeled[Key]:
    # the waits of a session woken by the notifications of one channel, under the key its
    # payloads name, and how a payload names it
    __slots__ = ("_parsed", "_unparsed", "channel", "waiters")

    def __init__(
        self,
        channel: _Channel,
        parsed: Callable[[str], tuple[Key, _Woken] | None],
    ) -> None:
        self.channel: _Channel = channel
        self._parsed: Callable[[str], tuple[Key, _Woken] | None] = parsed
        # kept in step by the registration of a wait
        self.waiters: dict[Key, set[_Waiter]] = {}
        # whether its waits are to be woken by a notification which did not parse, once for
        # every one received until they are
        self._unparsed: bool = False

    def add(
        self,
        waiter: _Waiter,
        keys: Collection[Key],
    ) -> None:
        for key in keys:
            self.waiters.setdefault(key, set()).add(waiter)

    def discard(
        self,
        waiter: _Waiter,
        keys: Collection[Key],
    ) -> None:
        for key in keys:
            registered: set[_Waiter] = self.waiters[key]
            registered.discard(waiter)
            if not registered:
                del self.waiters[key]

    def notified(
        self,
        notified: str,
        /,
    ) -> None:
        match self._parsed(notified):
            case None:
                self.wake_unparsed()

            case (key, woken):
                for waiter in self.waiters.get(key, ()):
                    waiter.wake(woken)

    def wake_unparsed(self) -> None:
        # once for all of the notifications which do not parse received until the waits are
        # woken: each one costs no more than a lookup
        if self._unparsed:
            return

        self._unparsed = True
        get_running_loop().call_soon(self._wake_all)

    def _wake_all(self) -> None:
        self._unparsed = False
        for registered in self.waiters.values():
            for waiter in registered:
                waiter.wake("notified")


# how the waits of the store learn about changes: notifications on a connection listening to the
# channels of the schema, or reading the store again after a backoff alone
type _Waking = Literal["notifications", "polling"]

# how the waits of a session are woken: by reading the store periodically alone, by notifications
# of a listening connection made by the first wait, then supervised, until the session closes
type _WakingState = Literal["polling", "unstarted", "closed"] | _Supervised


@final
class _Wakes:
    # the waits of a session in progress and what wakes them, used on the loop of the session only
    __slots__ = (
        "_claimable",
        "_context",
        "_pool",
        "_relation",
        "_settled",
        "_spread",
        "_state",
        "_waiters",
        "claim_pacing",
    )

    def __init__(
        self,
        pool: PostgresConnectionPool,
        waking: _Waking,
        relation: int,
        context: Context,
    ) -> None:
        self._pool: PostgresConnectionPool = pool
        # the oid of the jobs table of the session, which the notifications of its changes
        # carry: the channels are shared by every table of the store in the database
        self._relation: int = relation
        # the context of the opening of the session, where the supervisor runs and logs
        self._context: Context = context
        self._state: _WakingState
        match waking:
            case "polling":
                self._state = "polling"

            case "notifications":
                self._state = "unstarted"

        # every wait in progress, and the waits for claimable jobs under each name, cut as the
        # notifications cut it, and the waits for an outcome under its job - kept in step by
        # the registration of a wait
        self._waiters: set[_Waiter] = set()
        self._claimable: _Channeled[str] = _Channeled(JOBS_CLAIMABLE_CHANNEL, _claimable_notified)
        self._settled: _Channeled[UUID] = _Channeled(JOBS_SETTLED_CHANNEL, _settled_notified)
        self._spread: float = 0.0
        # the reads of the waits for claimable jobs, kept from one wait to the next: the runtime
        # waits again after a bound of its own
        self.claim_pacing: _Pacing = _Pacing()

    @property
    def spread(self) -> float:
        return self._spread

    def claimed(self) -> None:
        self._spread = 0.0
        if not self.listening(JOBS_CLAIMABLE_CHANNEL):
            # while polling, the reads are back to the least once a claim gets a job, not once a
            # read finds one due: every session polling reads the same job, all but one lose it
            self.claim_pacing.found()

    def contended(self) -> None:
        self._spread = min(max(self._spread * 2, _SPREAD_MIN), _SPREAD_MAX)

    def unclaimed(self) -> None:
        # a claim which got no job
        if not self.listening(JOBS_CLAIMABLE_CHANNEL):
            # while polling, counted as a read of the waits finding nothing: the read after it by
            # the pacing, not at once
            self.claim_pacing.missed()

    def due(self) -> None:
        # a read of a wait found a job due: while listening, the read was asked for by a
        # notification and the reads are back to the least - while polling, a claim getting a
        # job resets them
        if self.listening(JOBS_CLAIMABLE_CHANNEL):
            self.claim_pacing.found()

    def listening(
        self,
        channel: _Channel,
        /,
    ) -> bool:
        return isinstance(self._state, _Supervised) and channel in self._state.listening

    @contextmanager
    def claim_waiting(
        self,
        names: Collection[str],
        /,
    ) -> Generator[_Waiter]:
        with self._waiting(
            self._claimable,
            {name[:JOBS_NOTIFIED_NAME_LENGTH] for name in names},
        ) as waiter:
            yield waiter

    @contextmanager
    def outcome_waiting(
        self,
        identifier: UUID,
        /,
    ) -> Generator[_Waiter]:
        with self._waiting(self._settled, (identifier,)) as waiter:
            yield waiter

    @contextmanager
    def _waiting[Key](
        self,
        channeled: _Channeled[Key],
        keys: Collection[Key],
    ) -> Generator[_Waiter]:
        if self._state == "closed":
            raise _closed()

        waiter: _Waiter = _Waiter()
        self._waiters.add(waiter)
        channeled.add(waiter, keys)
        if keys:
            self._need(channeled.channel)

        try:
            yield waiter

        finally:
            self._waiters.discard(waiter)
            channeled.discard(waiter, keys)

    def _need(
        self,
        channel: _Channel,
    ) -> None:
        match self._state:
            case "unstarted":
                self._state = _Supervised(channel, self._supervise, self._context)
                self._state.supervisor.add_done_callback(
                    partial(self._stopped, self._state),
                    context=self._context,
                )

            case _Supervised(needed=needed, needing=needing) if channel not in needed:
                needed.add(channel)
                if needing is not None:
                    _resolve(needing)

            case _Supervised() | "polling" | "closed":
                pass

    def _wake_every(self) -> None:
        # every wait reads the store again: nothing is replayed after a change of the listening
        for waiter in self._waiters:
            waiter.wake("read")

    async def close(self) -> None:
        state: _WakingState = self._state
        self._state = "closed"
        for waiter in self._waiters:  # each one raises from now on
            waiter.wake("closed")

        if not isinstance(state, _Supervised):
            return

        match state.closing:
            case None:  # acquiring a connection or pausing before it: none to return
                state.supervisor.cancel()

            case closing:  # it stops listening and returns its connection to the pool
                _resolve(closing)

        try:
            await wait((state.supervisor,))

        except CancelledError:
            # the cancellation terminates the connection instead, the pool replaces it
            state.supervisor.cancel()
            await wait((state.supervisor,))
            raise

    def _stopped(
        self,
        supervised: _Supervised,
        supervisor: Task[None],
    ) -> None:
        # it ends only by the closing, returning or cancelled - anything else leaves the waits
        # reading the store periodically
        if supervisor.cancelled() or supervisor.exception() is None:
            return

        ctx.log_error(
            "Job store listening stopped unexpectedly, waits read the store periodically",
            exception=supervisor.exception(),
        )
        supervised.listening = frozenset()
        self._wake_every()

    async def _supervise(
        self,
        supervised: _Supervised,
    ) -> None:
        loop = get_running_loop()
        reconnection: _Reconnection = _Reconnection()
        while True:  # until the closing
            closing: Future[None] = loop.create_future()
            try:
                # a connection of the pool, kept while it listens: returned to it listening to
                # nothing once the closing asks for it, terminated when it is left by a failure
                # or a cancellation, so the pool replaces it
                async with self._pool.acquire_listening_connection() as connection:
                    supervised.closing = closing
                    await self._listen(supervised, connection, reconnection, closing)

                if closing.done():
                    return

                reconnection.failed("connection closed")

            except Exception as exc:
                if closing.done():
                    ctx.log_warning(
                        "Job store failed to stop listening on closing: %s, terminated the"
                        " connection instead",
                        exc.__class__.__qualname__,
                    )
                    return

                reconnection.failed(exc.__class__.__qualname__)

            finally:
                supervised.closing = None
                if supervised.listening:
                    # the waits read the store periodically until it listens again
                    supervised.listening = frozenset()
                    self._wake_every()

            await reconnection.paused()

    async def _listen(
        self,
        supervised: _Supervised,
        connection: _ListeningConnection,
        reconnection: _Reconnection,
        closing: Future[None],
    ) -> None:
        # listens to the channels needed and probes the connection until it closes or the
        # closing, which leaves it listening to nothing, raises when a statement fails or a probe
        # is not answered in time
        loop = get_running_loop()
        lost: Future[None] = loop.create_future()

        def terminated(_connection: object) -> None:
            _resolve(lost)

        connection.add_termination_listener(terminated)
        probing: float = loop.time() + _PROBE_INTERVAL
        while not lost.done():
            if closing.done():
                # asyncpg keeps the callbacks of a connection returned to the pool, for its next
                # holder - bounded as a probe, as the listening is
                async with timeout(_PROBE_TIMEOUT):
                    for channel in sorted(supervised.listening):
                        await connection.remove_listener(channel, self._notified)

                connection.remove_termination_listener(terminated)
                return

            if supervised.needed - supervised.listening:
                for channel in sorted(supervised.needed - supervised.listening):
                    # bounded as a probe: a connection dropped silently does not answer it either
                    async with timeout(_PROBE_TIMEOUT):
                        await connection.add_listener(channel, self._notified)

                    listened: frozenset[_Channel] = frozenset((channel,))
                    supervised.listening = supervised.listening | listened

                reconnection.listening()
                # the waits read the store again: what changed before is not replayed
                self._wake_every()
                continue  # a channel needed meanwhile is listened to before the wait

            needing: Future[None] = loop.create_future()
            supervised.needing = needing
            try:
                await wait(
                    (lost, needing, closing),
                    timeout=probing - loop.time(),
                    return_when=FIRST_COMPLETED,
                )

            finally:
                supervised.needing = None

            if lost.done() or needing.done() or closing.done():
                continue

            async with timeout(_PROBE_TIMEOUT):
                await connection.execute(_PROBE_STATEMENT)

            reconnection.answered()
            probing = loop.time() + _PROBE_INTERVAL

    def _notified(
        self,
        connection: object,
        pid: int,
        channel: str,
        payload: str,
        /,
    ) -> None:
        # anyone may notify on the channels, and the stores of every table in the database do: a
        # payload of another table is dropped, and one which does not parse wakes every wait of
        # the channel to read the store - which costs a read, paced as every read a wake makes,
        # and never misses a change
        head, _, notified = payload.partition(" ")
        relation: int | None = None
        try:
            relation = int(head)

        except ValueError:
            pass

        if relation is not None and relation != self._relation:
            return  # of another table

        for channeled in (self._claimable, self._settled):
            if channeled.channel == channel:
                match relation:
                    case None:
                        channeled.wake_unparsed()

                    case int():
                        channeled.notified(notified)


@final
class _SchemaComplete:
    # every part of the schema, and the oid of its jobs table
    __slots__ = ("relation",)

    def __init__(
        self,
        relation: int,
    ) -> None:
        self.relation: int = relation


@final
class _SchemaMissing:
    # the parts of the schema missing next to some which exist, named in the order of the schema
    __slots__ = ("parts",)

    def __init__(
        self,
        parts: str,
    ) -> None:
        self.parts: str = parts


# what the schema check found: every part, no table of it, or some parts only
type _SchemaFound = _SchemaComplete | Literal["blank"] | _SchemaMissing


def _schema_found(rows: Sequence[PostgresRow]) -> _SchemaFound:
    row: PostgresRow = rows[0]
    missing: str | None = row.get_str("missing")
    if missing is None:
        return _SchemaComplete(row.get_int("relation", required=True))

    if row.get_bool("blank", required=True):
        return "blank"

    return _SchemaMissing(missing)


def _incomplete(missing: _SchemaMissing) -> PostgresException:
    return PostgresException(f"Job store schema is incomplete, missing {missing.parts}")


async def migrate_postgres_jobs(
    pool: PostgresConnectionPool,
    /,
    *,
    timeout: float = 300.0,
) -> None:
    """
    Install the schema of the Postgres job store.

    Enters ``pool``, creates the tables and indexes of the store in one transaction under an
    advisory lock when none of the tables exists, and exits the pool. When every table exists it
    changes nothing and takes no lock on the tables, so running it again, or from several
    processes at once, is safe. When only some tables exist it creates nothing and raises
    ``PostgresException`` naming the missing ones. It needs no ``Postgres`` in the context and
    does not use the ``migrations`` table of ``execute_migrations``.

    The schema holds no trigger: the stores send the notifications their waits listen to
    themselves, after the commit of each write, so a write made to the tables by SQL outside of a
    store notifies nobody: a listening wait notices it when it reads again for another reason,
    at the latest at the bound of 60 seconds of the runtime.

    Parameters
    ----------
    pool : PostgresConnectionPool
        The pool to set the schema up through. It must not be entered, nor be the pool of an
        open store.
    timeout : float, default=300.0
        Seconds any statement may wait for a lock, as PostgreSQL ``lock_timeout``.
        ``0`` disables the bound, a positive value is rounded up to whole milliseconds.

    Raises
    ------
    ValueError
        When ``timeout`` is not finite, is negative or is a ``bool``.
    PostgresException
        When a statement fails, the lock is not acquired within ``timeout``, or the pool is
        entered already. A failed setup is rolled back.
    """
    if isinstance(timeout, bool) or not isfinite(timeout) or timeout < 0:
        raise ValueError(f"Schema setup timeout has to be finite and not below 0: {timeout!r}")

    # whole milliseconds, a bound under one never becomes the 0 which disables it
    lock_timeout: str = f"{ceil(timeout * 1000)}ms"
    async with pool, pool.acquire_connection() as connection:
        ctx.log_info("Setting up the job store schema...")
        cancelled: bool = False
        try:
            with _operation("schema setup"):
                await connection.execute(MIGRATIONS_LOCK_TIMEOUT_STATEMENT, lock_timeout)
                await connection.execute(
                    MIGRATIONS_ADVISORY_LOCK_STATEMENT,
                    JOBS_SCHEMA_ADVISORY_LOCK_KEY,
                )
                found: _SchemaFound
                try:
                    async with connection.transaction():
                        # a schema set up already is left alone: creating an index which exists
                        # still takes a SHARE lock on its table, holding up the writes of stores
                        found = _schema_found(await connection.fetch(JOBS_SCHEMA_CHECK_STATEMENT))
                        if found == "blank":
                            await connection.execute(JOBS_SCHEMA)

                except Exception as exc:
                    ctx.log_error("...job store schema setup failed...", exception=exc)
                    raise

            match found:
                case _SchemaComplete() | "blank":
                    ctx.log_info("...job store schema set up successfully!")

                case _SchemaMissing() as missing:
                    # no part is created next to parts which exist: nothing tells how they came
                    # to differ from the schema
                    error: PostgresException = _incomplete(missing)
                    ctx.log_error("...job store schema setup failed: %s", error)
                    raise error

        except CancelledError:
            # a transaction cancelled meanwhile terminated the connection, and closing the
            # pool ends the session anyway - nothing more is awaited on it
            cancelled = True
            raise

        finally:
            # best effort: the pool is closed at the end of the setup, which ends the session
            # holding both, and a failure here must not replace the failure of the setup
            if not cancelled:
                try:
                    await connection.execute(
                        MIGRATIONS_ADVISORY_UNLOCK_STATEMENT,
                        JOBS_SCHEMA_ADVISORY_LOCK_KEY,
                    )

                except Exception as exc:
                    ctx.log_error("Failed to release job store schema lock", exception=exc)

                try:
                    await connection.execute(MIGRATIONS_LOCK_TIMEOUT_RESET_STATEMENT)

                except Exception as exc:
                    ctx.log_error("Failed to reset job store lock timeout", exception=exc)


@final
class _PostgresJobs:
    __slots__ = ("_pool", "_waking")

    def __init__(
        self,
        pool: PostgresConnectionPool,
        /,
        *,
        waking: _Waking,
    ) -> None:
        self._pool: PostgresConnectionPool = pool
        self._waking: _Waking = waking

    @asynccontextmanager
    async def open(self) -> AsyncGenerator[JobsStoreSession]:
        async with self._pool:
            # the waits of this session, ended with it
            wakes: _Wakes = _Wakes(
                self._pool,
                self._waking,
                await self._check_schema(),
                copy_context(),
            )
            try:
                yield JobsStoreSession(
                    recording=self._record,
                    claiming=partial(self._claim, wakes),
                    claim_awaiting=partial(self._await_claimable, wakes),
                    releasing=self._release,
                    querying=self._query,
                    fetching=self._fetch,
                    outcome_awaiting=partial(self._await_outcome, wakes),
                    cancelling=self._cancel,
                    scheduling=self._schedule,
                    unscheduling=self._unschedule,
                    schedules_querying=self._schedules,
                )

            finally:
                await wakes.close()

    async def _check_schema(self) -> int:
        # the oid of the jobs table of a complete schema
        with _operation("schema check"):
            found: _SchemaFound = _schema_found(await self._run(JOBS_SCHEMA_CHECK_STATEMENT))

        error: PostgresException
        match found:
            case _SchemaComplete(relation=relation):
                return relation

            case "blank":
                error = PostgresException(
                    "Job store schema is missing - run migrate_postgres_jobs()"
                )

            case _SchemaMissing() as missing:
                # nothing tells how it came to differ from the schema
                error = _incomplete(missing)

        ctx.log_error(str(error))
        raise error

    async def _run(
        self,
        statement: str,
        /,
        *args: PostgresValue,
    ) -> Sequence[PostgresRow]:
        connection: PostgresConnection
        async with self._pool.acquire_connection() as connection:
            return await connection.fetch(statement, *args)

    async def _record(
        self,
        spawn: JobSpawn,
    ) -> UUID:
        identifier: UUID = uuid7()
        with _rejecting("record"), _operation("record"):
            connection: PostgresConnection
            async with self._pool.acquire_connection() as connection:
                # outside of a transaction block: committed once it returns
                recorded: Sequence[PostgresRow] = await connection.fetch(
                    JOB_INSERT_STATEMENT,
                    identifier,
                    spawn.name,
                    spawn.argument,
                    None if spawn.origin is Missing else spawn.origin.to_json(),
                )
                await _notify(connection, recorded)

        return identifier

    async def _claim(
        self,
        wakes: _Wakes,
        claim: JobClaim,
    ) -> JobRequest | None:
        runner: UUID = claim.runner
        limits: Mapping[str, float] = claim.limits
        for name, time_limit in limits.items():
            check_time_limit(name, time_limit)

        if not limits:
            return None  # matches nothing, no statement needed

        names: Sequence[str] = sorted(limits)
        with _operation("claim"):
            connection: PostgresConnection
            # the candidate query runs outside of a transaction block, so nothing else bounds
            # its cancellation on a connection the server no longer answers
            async with self._pool.acquire_connection(cancelled_fetch="terminate") as connection:
                # the keyset of the first job looked at, in the order of the claim index
                claimable: datetime | None = None
                identifier: UUID | None = None
                lost: bool = False  # whether a candidate was taken by another claim
                while True:
                    # the candidate query locks nothing, so it runs on its own: a claim finding
                    # nothing opens no transaction. The lock and the recheck under it decide
                    candidates: Sequence[PostgresRow] = await connection.fetch(
                        JOB_CLAIM_CANDIDATE_STATEMENT,
                        names,
                        claimable,
                        identifier,
                    )
                    if not candidates:
                        break

                    candidate: PostgresRow = candidates[0]
                    name: str = candidate.get_str("name", required=True)
                    # the first job of another name: no job of the name of the candidate from the
                    # bound on is claimed before it, which keeps the order across the names
                    bound: tuple[datetime, UUID] | None = (
                        (
                            candidates[1].get_datetime("claimable", required=True),
                            candidates[1].get_uuid("identifier", required=True),
                        )
                        if len(candidates) > 1
                        else None
                    )
                    # every claim woken at once has the same candidate: the lock skips the jobs
                    # other claims hold, and locks the one it claims only
                    async with connection.transaction(isolation="read_committed"):
                        locked: Sequence[PostgresRow] = await connection.fetch(
                            JOB_CLAIM_LOCK_STATEMENT,
                            name,
                            candidate.get_datetime("claimable", required=True),
                            candidate.get_uuid("identifier", required=True),
                            *((None, None) if bound is None else bound),
                        )
                        if locked:
                            claimed: UUID = locked[0].get_uuid("identifier", required=True)
                            state: PostgresRow = (
                                await connection.fetch(JOB_CLAIM_RECHECK_STATEMENT, claimed)
                            )[0]
                            if state.get_bool("ready", required=True):
                                await connection.execute(
                                    JOB_CLAIM_ATTEMPT_STATEMENT,
                                    claimed,
                                    state.get_int("attempts", required=True) + 1,
                                    runner,
                                    limits[name],
                                )
                                wakes.claimed()
                                return JobRequest(
                                    name=name,
                                    identifier=claimed,
                                    content=state.get_str("argument", required=True),
                                    attempt=state.get_int("tries", required=True) + 1,
                                    origin=_origin(claimed, state.get_str("origin")),
                                )

                    lost = True
                    if not locked:
                        if bound is None:
                            break  # every job of the name is held, no other name has one

                        # every job of the name before the bound is held: looked for from the
                        # bound on, the first job of another name
                        claimable, identifier = bound

                    # otherwise not ready on the recheck, which the lock checked already on what
                    # was committed - only a clock of the server going back leads here: looked for
                    # again from the same keyset, which no longer finds it

                if lost:
                    # every candidate was taken by another claim: the waits of this session
                    # spread their reads of jobs due now
                    wakes.contended()

                wakes.unclaimed()
                return None

    async def _await_claimable(
        self,
        wakes: _Wakes,
        wait: JobClaimWait,
    ) -> None:
        names: Sequence[str] = sorted(wait.names)
        loop = get_running_loop()
        pacing: _Pacing = wakes.claim_pacing
        # registered before the first read: a change committed after it wakes the wait
        with wakes.claim_waiting(names) as waiter:
            # while polling, the first read by the pacing as well, as a claim finding nothing
            # counts as a read - sooner once a change of the listening wakes the wait
            pause: float = pacing.ready - loop.time()
            if pause > 0 and not wakes.listening(JOBS_CLAIMABLE_CHANNEL):
                await waiter.woken(pause)

            while True:
                if not names:  # matches nothing, no statement needed: until the session closes
                    await waiter.woken(None)
                    continue

                # seconds by the clock of the server, None when no job of the names is pending
                due: float | None = await self._claimable_delay(names)
                if due is not None and due <= 0:
                    wakes.due()
                    return

                pacing.missed()
                # until the earliest job is due, sooner when a notification tells of a job
                # claimable sooner - the time of the server crosses the wire as a duration only
                if (
                    await _claimable_woken(
                        wakes,
                        waiter,
                        deadline=None if due is None else loop.time() + due,
                        # read again by the pacing while not listening, and otherwise only once a
                        # wake asks for it: a change of the listening, a notification which does
                        # not parse
                        reading=None if wakes.listening(JOBS_CLAIMABLE_CHANNEL) else pacing.ready,
                    )
                    == "read"
                ):
                    continue

                # a job of the names is due: claimed at once, unless claims of this session lost
                # jobs to other sessions - then read again after a random part of the spread,
                # by the pacing at the soonest, and claimed only when one is still due
                spread: float = wakes.spread
                if not spread:
                    return

                await _paused(
                    waiter,
                    max(loop.time() + SystemRandom().uniform(0.0, spread), pacing.ready),
                )

    async def _claimable_delay(
        self,
        names: Sequence[str],
    ) -> float | None:
        with _operation("claimable wait"):
            connection: PostgresConnection
            # outside of a transaction block, as the candidate query of a claim: nothing else
            # bounds the cancellation of a wait - by the runtime and the shutdown - on a
            # connection the server no longer answers
            async with self._pool.acquire_connection(cancelled_fetch="terminate") as connection:
                rows: Sequence[PostgresRow] = await connection.fetch(
                    JOB_CLAIMABLE_DELAY_STATEMENT,
                    names,
                )

            return rows[0].get_float("due")

    async def _await_outcome(
        self,
        wakes: _Wakes,
        wait: JobOutcomeWait,
    ) -> JobSettledOutcome:
        identifier: UUID = wait.identifier
        # the reads notifications ask for, and the delay of the reads while not listening
        pacing: _Pacing = _Pacing()
        delay: float = _POLL_DELAY_MIN
        # registered before the first read: a settling committed after it wakes the wait
        with wakes.outcome_waiting(identifier) as waiter:
            while True:
                # terminated when cancelled, as the read of a wait for claimable jobs: the runtime
                # cancels a wait after its bound, and a caller whenever it likes
                outcome: JobFetchOutcome = await self._outcome_of(
                    identifier,
                    "terminate",
                    operation="outcome wait",
                )
                if not isinstance(outcome, JobPending):
                    return outcome

                if not wakes.listening(JOBS_SETTLED_CHANNEL):
                    # read again after the backoff, at once once listening
                    await waiter.woken(delay)
                    delay = min(delay * 2, _POLL_DELAY_MAX)

                elif await waiter.woken(None) == "notified":
                    # its settling, or a notification which does not parse: the first read at
                    # once, the next by the pacing - a change of the listening reads at once
                    await _paused(waiter, pacing.ready)
                    pacing.missed()

    async def _release(
        self,
        release: JobRelease,
    ) -> None:
        arguments: tuple[PostgresValue, ...]
        match release.outcome:
            case JobFinish(content=content):
                arguments = ("finished", None, None, content)

            case JobFail(detail=detail):
                arguments = ("failed", None if detail is Missing else detail, None, None)

            case JobRetry(delay=delay, detail=detail):
                check_retry_delay(delay)
                arguments = ("retried", None if detail is Missing else detail, delay, None)

            case JobReturn():
                arguments = ("returned", None, None, None)

        with _rejecting("release"), _operation("release"):
            connection: PostgresConnection
            async with self._pool.acquire_connection() as connection:
                async with connection.transaction(isolation="read_committed"):
                    locked: Sequence[PostgresRow] = await connection.fetch(
                        JOB_RELEASE_LOCK_STATEMENT, release.identifier
                    )
                    if not locked:
                        return

                    changed: Sequence[PostgresRow] = await connection.fetch(
                        JOB_RELEASE_STATEMENT,
                        release.runner,
                        release.identifier,
                        *arguments,
                    )
                    # a job recorded by a schedule which a finish or a failure may have settled:
                    # the chain checks whether it did and whether it is the occurrence still
                    if locked[0].get_str("schedule") is not None and isinstance(
                        release.outcome, JobFinish | JobFail
                    ):
                        changed = await _chained(connection, changed, release.identifier)

                await _notify(connection, changed)

    async def _cancel(
        self,
        cancel: JobCancel,
    ) -> JobSummary | Missing:
        identifier: UUID = cancel.identifier
        with _operation("cancel"):
            connection: PostgresConnection
            async with self._pool.acquire_connection() as connection:
                async with connection.transaction(isolation="read_committed"):
                    changed: Sequence[PostgresRow] = await connection.fetch(
                        JOB_CANCEL_STATEMENT, identifier
                    )
                    # cancelled now, by this statement, and recorded by a schedule
                    if changed and changed[0].get_str("schedule") is not None:
                        changed = await _chained(connection, changed, identifier)

                await _notify(connection, changed)

        # a job is settled by now, whichever statement settled it, and no operation unsettles it
        page: Paginated[JobSummary] = await self._query(
            JobQuery(
                identifiers=frozenset((identifier,)),
                pagination=Pagination.of(limit=1),
            )
        )
        return page[0] if page else Missing

    async def _query(
        self,
        query: JobQuery,
    ) -> Paginated[JobSummary]:
        identifiers: Set[UUID] | None = query.identifiers
        names: Set[str] | None = query.names
        statuses: Set[JobStatus] | None = query.statuses
        pagination: Pagination = query.pagination
        # the limit is written into the statement, as the exact int it holds: a subclass of int
        # could compare and render otherwise. A bool is left as it is for the check to refuse
        # the exact int an int subclass holds, which is written into the statement
        limit: int = int.__index__(pagination.limit)
        check_page_limit(limit)
        after: tuple[datetime, UUID] | None = (
            None
            if pagination.token is None
            else _decoded(pagination.token, _keyset, invalid="Invalid job pagination token")
        )
        if any(
            matching is not None and not matching for matching in (identifiers, names, statuses)
        ):
            return Paginated((), pagination=pagination.with_token(None))

        statement: str
        arguments: list[PostgresValue]
        # identifiers bound the rows read by themselves, names do not
        if names is not None and identifiers is None:
            statement, arguments = _names_page(names, statuses, after, limit)

        else:
            statement, arguments = _page(identifiers, names, statuses, after, limit)

        with _operation("query"):
            rows: Sequence[PostgresRow] = await self._run(statement, *arguments)

        with _decoding("query"):
            summaries: Sequence[JobSummary] = _summaries(rows)

        token: str | None = None
        if len(summaries) == limit:
            token = _encode_token(summaries[-1].created, summaries[-1].identifier)

        return Paginated(summaries, pagination=pagination.with_token(token))

    async def _schedule(
        self,
        put: JobSchedulePut,
    ) -> JobSchedule:
        key: str = put.key
        check_schedule_key(key)
        check_schedule_period(put.period)
        check_schedule_delay(put.delay)
        definition: tuple[PostgresValue, ...] = (key, put.name, put.argument, put.period, put.delay)
        # every lock is taken in one order: the job of the occurrence, then the schedule
        with _rejecting("schedule"), _operation("schedule"):
            connection: PostgresConnection
            async with self._pool.acquire_connection() as connection:
                # the jobs the step which ends the loop changed, committed once it ends
                changed: Sequence[PostgresRow] = ()
                while True:  # until a step finds the schedule as it read it
                    read: Sequence[PostgresRow] = await connection.fetch(
                        JOB_SCHEDULE_READ_STATEMENT, *definition
                    )
                    occurrence: UUID
                    if not read:
                        occurrence = uuid7()
                        try:
                            # one statement: the job is not kept when the key is taken
                            changed = await connection.fetch(
                                JOB_SCHEDULE_CREATE_STATEMENT,
                                *definition,
                                occurrence,
                            )

                        except PostgresException as exc:
                            if exc.sqlstate != PostgresErrorCode.unique_violation:
                                raise

                            continue  # created by another step since the read

                        break

                    occurrence = read[0].get_uuid("occurrence", required=True)
                    if read[0].get_bool("kept", required=True):
                        break

                    async with connection.transaction(isolation="read_committed"):
                        await connection.fetch(JOB_RELEASE_LOCK_STATEMENT, occurrence)
                        # a new statement after the lock: it reads the attempts committed
                        # while it waited
                        locked: Sequence[PostgresRow] = await connection.fetch(
                            JOB_SCHEDULE_LOCK_STATEMENT, *definition
                        )
                        if not locked or locked[0].get_uuid("occurrence") != occurrence:
                            continue  # removed or chained since the read

                        if locked[0].get_bool("kept", required=True):
                            break

                        if locked[0].get_bool("running", required=True):
                            await connection.execute(JOB_SCHEDULE_REDEFINE_STATEMENT, *definition)
                            break

                        # not started, or settled by a store which records no successor
                        replaced: UUID = uuid7()
                        changed = await connection.fetch(
                            JOB_SCHEDULE_REPLACE_STATEMENT,
                            *definition,
                            occurrence,
                            replaced,
                        )
                        occurrence = replaced
                        break

                await _notify(connection, changed)

        return JobSchedule(
            key=key,
            name=put.name,
            period=put.period,
            delay=put.delay,
            occurrence=occurrence,
        )

    async def _unschedule(
        self,
        drop: JobScheduleDrop,
    ) -> JobSchedule | Missing:
        key: str = drop.key
        # every lock is taken in one order: the job of the occurrence, then the schedule
        with _operation("unschedule"):
            connection: PostgresConnection
            async with self._pool.acquire_connection() as connection:
                while True:  # until the lock finds the occurrence it read
                    read: Sequence[PostgresRow] = await connection.fetch(
                        JOB_SCHEDULE_OCCURRENCE_STATEMENT, key
                    )
                    if not read:
                        return Missing

                    occurrence: UUID = read[0].get_uuid("occurrence", required=True)
                    async with connection.transaction(isolation="read_committed"):
                        await connection.fetch(JOB_RELEASE_LOCK_STATEMENT, occurrence)
                        locked: Sequence[PostgresRow] = await connection.fetch(
                            JOB_SCHEDULE_DROP_LOCK_STATEMENT, key
                        )
                        if not locked:
                            return Missing  # removed since the read

                        if locked[0].get_uuid("occurrence") != occurrence:
                            continue  # chained or replaced since the read

                        # a new statement after the lock: it reads the attempts committed while
                        # it waited
                        changed: Sequence[PostgresRow] = await connection.fetch(
                            JOB_SCHEDULE_DROP_STATEMENT, key
                        )

                    await _notify(connection, changed)
                    return _schedule_of(locked[0])

    async def _schedules(
        self,
        query: JobSchedulesQuery,
    ) -> Paginated[JobSchedule]:
        keys: Set[str] | None = query.keys
        pagination: Pagination = query.pagination
        # the exact int an int subclass holds, as the query of jobs takes it
        limit: int = int.__index__(pagination.limit)
        check_page_limit(limit)
        after: str | None = (
            None
            if pagination.token is None
            else _decoded(
                pagination.token,
                _schedule_key,
                invalid="Invalid job schedule pagination token",
            )
        )
        if keys is not None and not keys:
            return Paginated((), pagination=pagination.with_token(None))

        with _operation("schedules"):
            rows: Sequence[PostgresRow] = await self._run(
                JOB_SCHEDULES_PAGE_STATEMENT,
                None if keys is None else sorted(keys),
                after,
                limit,
            )

        with _decoding("schedules"):
            schedules: Sequence[JobSchedule] = tuple(_schedule_of(row) for row in rows)

        token: str | None = None
        if len(schedules) == limit:
            token = _encode_key_token(schedules[-1].key)

        return Paginated(schedules, pagination=pagination.with_token(token))

    async def _fetch(
        self,
        fetch: JobFetch,
    ) -> JobFetchOutcome:
        return await self._outcome_of(fetch.identifier, "release", operation="fetch")

    async def _outcome_of(
        self,
        identifier: UUID,
        # what a cancellation of the read does with its connection, outside of a transaction
        cancelled: Literal["release", "terminate"],
        /,
        *,
        operation: str,
    ) -> JobFetchOutcome:
        rows: Sequence[PostgresRow]
        with _operation(operation):
            connection: PostgresConnection
            async with self._pool.acquire_connection(cancelled_fetch=cancelled) as connection:
                rows = await connection.fetch(JOB_RESULT_STATEMENT, identifier)

        if not rows:
            return Missing

        with _decoding(operation):
            return _outcome(identifier, rows[0])


def PostgresJobStore(
    pool: PostgresConnectionPool,
    /,
    *,
    waking: _Waking = "notifications",
) -> JobsStore:
    """
    Create a job store keeping jobs in PostgreSQL, shared by every runtime using the database.

    Every runtime using one database is a worker of one shared work queue: any open runtime
    claims any pending job of a name it runs, so registered names have to be unique per
    database. Jobs survive a restart of the process. Every time stored or compared - creation,
    claim, claimable time, end and cancellation - is read from the clock of the database server.
    Arguments and results are kept as JSON text in ``JSONB``, which normalizes it, and returned
    as an equivalent JSON text, never decoded. Rows are never deleted by the store: how long settled
    jobs are kept is up to the deployment, for
    example a scheduled ``DELETE`` of the old ones.

    The store owns ``pool``: opening the store enters it and the session's exit exits it. It has
    to be used by nothing else: neither entered by the caller, nor shared with job bodies. The
    store never uses a connection found in the context. Create the pool with
    ``connection_reset="minimal"``: no operation of the store leaves session state, so the reset
    query of each release is a round trip spent for nothing. Use one store for each runtime.
    Install the schema first with ``migrate_postgres_jobs``; opening the store checks that it
    exists.

    The ``statuses`` filter of ``query`` is evaluated by the clock of the database server,
    while ``JobSummary.status`` is derived by the local clock, so a row listed as claimed can
    report pending.

    Each job row holds the time it is claimable from, ``NULL`` exactly when it is settled: its
    creation, the deadline of its last claim, the time of its retry or of its return. A claim looks
    up the job of each name claimable the longest and locks the first of them with ``FOR UPDATE SKIP
    LOCKED``, so concurrent claims, of one runtime or of many, never hand out one job twice. A claim
    sets the claimable time to its deadline, the time limit of its name added to the claim. A
    release before that deadline ends the last attempt as finished, failed, retried or returned,
    with the failure detail of the middle two: a retried attempt sets the claimable time to its
    retry, a returned one to the time of the release and is not counted in the ``attempt`` of the
    next request. A release past the deadline, or of an attempt which is not the last, is late: a
    result finishes the job while it is pending and is recorded on the attempt of any job which did
    not fail, a failure or a retry is recorded on the attempt as failed, and a return is ignored. A
    release of an attempt which ended is ignored. A wait for claimable jobs reads the time until the
    earliest pending job of its names is claimable, by the clock of the database, and returns at
    that time. Every store, with either ``waking``, notifies the channel ``haiway_jobs_claimable``
    when it records a pending job or makes one claimable sooner, and ``haiway_jobs_settled`` when
    it settles a job, in a statement of its own on the connection of the write once the write
    committed - a notification sent inside the writing transaction would serialize the commits of
    every notifying transaction of the cluster. A crash or a lost connection between the commit
    and the notification, and a write made to the tables by SQL outside of a store, notify nobody:
    a listening wait notices such a change when it reads again for another reason, at the latest
    at the bound of 60 seconds of the runtime, a polling one at its next read. A notification
    which fails is logged, by the type of its error only, and not raised, as the write committed
    already. With ``waking="notifications"`` each session holds one connection of its pool from
    its first wait until it closes, listening on it, probed for liveness and replaced by another
    one of the pool when lost, returned to it listening to nothing on closing (terminated when that
    fails or is cancelled), and every wait reads again after a reconnect - so a listening
    store's pool needs a ``connection_limit`` of at least 2. While that connection is down, and with
    ``waking="polling"``, a wait reads again after 0.05 seconds, doubling up to 2 seconds, or at
    the claimable time when it comes sooner, so a job recorded or given back meanwhile is noticed
    up to 2 seconds late. A wait for an outcome reads the job once, then again on its notification,
    or as often as a wait for claimable jobs while polling. The status listed is derived from the
    stored status, the claimable time and the last attempt, ``"claimed"`` and ``"pending"`` after a
    deadline included by the clock of the database. A cancellation sets the stored status of a
    pending job to ``'cancelled'``, clears its claimable time and records the time of the
    cancellation, in one transaction with the next occurrence when the job is the occurrence of a
    schedule. PostgreSQL 16 is the minimum verified version.

    A row holding a status or an attempt outcome which the store does not know raises
    ``PostgresException`` naming the value when it is read.

    Parameters
    ----------
    pool : PostgresConnectionPool
        The pool of the store.
    waking : Literal["notifications", "polling"], default "notifications"
        How waits learn about changes: through ``LISTEN`` on a connection held from the pool, or
        by reading again after a backoff, for a pooler which does not support ``LISTEN`` such as
        PgBouncer in transaction mode.

    Returns
    -------
    JobsStore
        A store whose opening enters the pool and checks that the schema exists.

    Raises
    ------
    ValueError
        When ``waking`` is ``"notifications"`` and the ``connection_limit`` of ``pool`` is below
        2: the connection held for listening would leave none for the operations of the store.
        Use a larger pool, or ``waking="polling"``, which works with a single connection. Also
        from the operations of its session: for a time limit which is not finite, above 0 and
        at most ``MAXIMUM_TIME_LIMIT`` (365 days) in ``claim``, for a retry delay which is not
        finite, at least 0 and at most ``MAXIMUM_TIME_LIMIT`` in ``release``, for a limit
        outside 1 to 1000 or a malformed pagination token in ``query`` and ``schedules``, and
        for an empty key, a period or a delay out of its range in ``schedule``.
    JobContentRejected
        From ``record``, ``release`` and ``schedule`` when ``JSONB`` cannot hold the JSON text
        given, for example an escaped ``\\u0000`` or an escaped lone surrogate, text which is not
        JSON, or a value over the size limits of ``JSONB``. Its message never holds the content.
    PostgresException
        From opening when the pool cannot be created, is entered already, or the schema is
        missing, from every operation when a statement fails or no connection is acquired in
        time, and from a value of a column the store does not know.
    """
    match waking:
        case "notifications":
            # a policy of the store: the pool raises nothing, its acquisitions only wait
            if pool.connection_limit < _LISTENING_CONNECTION_LIMIT_MIN:
                raise ValueError(
                    "PostgresJobStore with waking='notifications' needs a pool with a"
                    f" connection_limit of at least {_LISTENING_CONNECTION_LIMIT_MIN}, one of them"
                    f" listening, got {pool.connection_limit} - use a larger pool or"
                    " waking='polling'"
                )

        case "polling":
            pass

    return JobsStore(opening=_PostgresJobs(pool, waking=waking).open)


JOBS_SCHEMA_ADVISORY_LOCK_KEY: Final[int] = 1264456024

# the channels of the notifications of the schema
type _Channel = Literal["haiway_jobs_claimable", "haiway_jobs_settled"]
JOBS_CLAIMABLE_CHANNEL: Final[_Channel] = "haiway_jobs_claimable"
JOBS_SETTLED_CHANNEL: Final[_Channel] = "haiway_jobs_settled"
# the characters of a name a notification carries: 4000 bytes at most in UTF-8, below the limit of
# 8000 bytes of a payload
JOBS_NOTIFIED_NAME_LENGTH: Final[int] = 1000

# the whole schema, see JOB_SCHEDULE_CHAIN_STATEMENT for the schedules, created by a setup on a
# database holding none of its tables
JOBS_SCHEMA: Final[str] = """\
CREATE TABLE IF NOT EXISTS haiway_jobs (
    identifier UUID PRIMARY KEY,
    name TEXT NOT NULL CHECK (name <> ''),
    argument JSONB NOT NULL,
    -- where the job was spawned from, only to link the scopes of its tries
    origin JSONB CHECK (jsonb_typeof(origin) = 'object'),
    -- the filter of the claim index and a key of the status indexes: 'pending' until a release
    -- finishes or fails the job or it is cancelled. The status listed is derived from it, the
    -- claimable time and the last attempt
    status TEXT NOT NULL CHECK (status IN ('pending', 'failed', 'finished', 'cancelled')),
    result JSONB,
    created TIMESTAMPTZ NOT NULL,
    -- from when a pending job can be claimed: its creation, the deadline of its last claim, the
    -- time of its retry or of its return, set exactly while it is pending
    claimable TIMESTAMPTZ,
    -- when the job was cancelled, set exactly for the status 'cancelled'
    cancelled TIMESTAMPTZ,
    -- the key of the schedule which recorded the job, kept when the schedule is gone
    schedule TEXT,
    CHECK ((status = 'finished') = (result IS NOT NULL)),
    CONSTRAINT haiway_jobs_cancelled_check CHECK ((status = 'cancelled') = (cancelled IS NOT NULL)),
    CONSTRAINT haiway_jobs_claimable_check CHECK ((status = 'pending') = (claimable IS NOT NULL))
);

CREATE INDEX IF NOT EXISTS haiway_jobs_claim ON haiway_jobs (name, claimable, identifier)
    WHERE status = 'pending';

CREATE INDEX IF NOT EXISTS haiway_jobs_created ON haiway_jobs (created, identifier);

-- a query by names reads each name and stored status on its own, in the order of the page
CREATE INDEX IF NOT EXISTS haiway_jobs_name_statuses
    ON haiway_jobs (name, status, created, identifier);

CREATE INDEX IF NOT EXISTS haiway_jobs_statuses ON haiway_jobs (status, created, identifier);

-- the pending jobs are few against the settled history: a sample of the default size can miss
-- them all, and the claim would leave its index for the status index
ALTER TABLE haiway_jobs ALTER COLUMN status SET STATISTICS 1000;

CREATE TABLE IF NOT EXISTS haiway_job_attempts (
    job UUID NOT NULL REFERENCES haiway_jobs (identifier) ON DELETE CASCADE,
    number INTEGER NOT NULL CHECK (number >= 1),
    runner UUID NOT NULL,
    started TIMESTAMPTZ NOT NULL,
    -- the end of a release, on time or late: its deadline is the claimable time of the job
    -- while it is the last attempt of a pending job without an end
    ended TIMESTAMPTZ CHECK (ended >= started),
    outcome TEXT CHECK (outcome IN ('finished', 'failed', 'retried', 'returned')),
    detail TEXT,
    PRIMARY KEY (job, number),
    CHECK ((ended IS NULL) = (outcome IS NULL)),
    CHECK (detail IS NULL OR COALESCE(outcome IN ('failed', 'retried'), FALSE))
);

CREATE TABLE IF NOT EXISTS haiway_job_schedules (
    key TEXT PRIMARY KEY CHECK (key <> ''),
    name TEXT NOT NULL CHECK (name <> ''),
    argument JSONB NOT NULL,
    -- seconds: a period which rounds to a zero interval has no grid
    period DOUBLE PRECISION NOT NULL CHECK (make_interval(secs => period) > INTERVAL '0'),
    delay DOUBLE PRECISION NOT NULL CHECK (delay >= 0),
    -- the grid point right after the one of the occurrence, or the first point of a new grid
    following TIMESTAMPTZ NOT NULL,
    -- the job which is the next or running run, never settled: a schedule always has one, and
    -- the job is not deleted while it is the occurrence
    occurrence UUID NOT NULL UNIQUE REFERENCES haiway_jobs (identifier)
);\
"""

# the tables of the schema it lacks, in the order of the schema, NULL for none, whether it lacks
# every table - which a setup creates - and the oid of the jobs table. Found through the search
# path as every statement finds them
JOBS_SCHEMA_CHECK_STATEMENT: Final[str] = """\
WITH f AS (
    SELECT
        to_regclass('haiway_jobs') AS jobs,
        to_regclass('haiway_job_attempts') AS attempts,
        to_regclass('haiway_job_schedules') AS schedules
)
SELECT
    f.jobs::OID AS relation,
    f.jobs IS NULL AND f.attempts IS NULL AND f.schedules IS NULL AS blank,
    (
        SELECT string_agg(p.part, ', ' ORDER BY p.position) FILTER (WHERE NOT p.present)
        FROM (
            VALUES
                (1, 'table haiway_jobs', f.jobs IS NOT NULL),
                (2, 'table haiway_job_attempts', f.attempts IS NOT NULL),
                (3, 'table haiway_job_schedules', f.schedules IS NOT NULL)
        ) AS p (position, part, present)
    ) AS missing
FROM f;\
"""

# the notifications the waits of the stores listen to, sent by every store after the commit of
# each write which changed a job the waits are told of, in a statement of its own: a NOTIFY in the
# writing transaction holds a lock of the cluster through the flush of its commit, which
# serializes the commits of every notifying transaction. Each write statement returns the jobs it
# recorded pending, made claimable sooner or settled, as $1 identifiers, $2 names and $3 claimable
# times, NULL for a job which settled. Each payload starts with the oid of the table, as the
# channels are shared by the tables of every schema of the database: on the claimable channel the
# milliseconds until a pending job is claimable, by the clock of the server at this statement, and
# the first characters of its name follow, on the settled channel the identifier of the job
JOBS_NOTIFY_STATEMENT: Final[str] = "\n".join(
    (
        "SELECT pg_notify(",
        "    CASE WHEN n.claimable IS NULL THEN '"
        + JOBS_SETTLED_CHANNEL
        + "' ELSE '"
        + JOBS_CLAIMABLE_CHANNEL
        + "' END,",
        """\
    'haiway_jobs'::REGCLASS::OID::TEXT || ' ' || CASE
        WHEN n.claimable IS NULL THEN n.identifier::TEXT
        ELSE ceil(extract(epoch FROM n.claimable - statement_timestamp()) * 1000)::BIGINT::TEXT""",
        "            || ' ' || left(n.name, " + str(JOBS_NOTIFIED_NAME_LENGTH) + ")",
        """\
    END
)
FROM unnest($1::UUID[], $2::TEXT[], $3::TIMESTAMPTZ[]) AS n (identifier, name, claimable);\
""",
    )
)

# the database clock is the only clock: every time is a statement time of the server
# $1 identifier, $2 name, $3 argument, $4 origin, NULL for none. Claimable from its creation
JOB_INSERT_STATEMENT: Final[str] = """\
INSERT INTO haiway_jobs (identifier, name, argument, origin, status, created, claimable)
VALUES (
    $1::UUID,
    $2::TEXT,
    $3::JSONB,
    $4::JSONB,
    'pending',
    statement_timestamp(),
    statement_timestamp()
)
RETURNING identifier, name, claimable;\
"""

# the tries of a job: its attempts which were not returned
JOB_TRIES_EXPRESSION: Final[str] = """\
(
    SELECT count(*) FROM haiway_job_attempts AS a
    WHERE a.job = j.identifier AND a.outcome IS DISTINCT FROM 'returned'
)\
"""

# the pending jobs claimable now of the two names whose first one from the keyset is claimable the
# longest, the first of each, the smallest identifier first among equal times: the first is the
# candidate, the second bounds the jobs of its name the lock looks at. The first of each name is
# looked up on its own, each by an ordered scan of the claim index. Nothing is locked.
# $1 names, $2 claimable and $3 identifier of the first job looked at, NULL for any
JOB_CLAIM_CANDIDATE_STATEMENT: Final[str] = """\
SELECT c.identifier, c.name, c.claimable
FROM unnest($1::TEXT[]) AS n (name)
CROSS JOIN LATERAL (
    SELECT j.identifier, j.name, j.claimable
    FROM haiway_jobs AS j
    WHERE j.status = 'pending'
      AND j.name = n.name
      AND j.claimable <= statement_timestamp()
      AND (j.claimable, j.identifier) >= (
          COALESCE($2::TIMESTAMPTZ, '-infinity'),
          COALESCE($3::UUID, '00000000-0000-0000-0000-000000000000')
      )
    ORDER BY j.claimable, j.identifier
    LIMIT 1
) AS c
ORDER BY c.claimable, c.identifier
LIMIT 2;\
"""

# seconds until the pending job of any of the names claimable the soonest is claimable, by the
# clock of the server: not above 0 when one is claimable now, NULL when none is pending. The first
# of each name is looked up on its own, by an ordered scan of the claim index. $1 names
JOB_CLAIMABLE_DELAY_STATEMENT: Final[str] = """\
SELECT extract(epoch FROM min(c.claimable) - statement_timestamp())::DOUBLE PRECISION AS due
FROM unnest($1::TEXT[]) AS n (name)
CROSS JOIN LATERAL (
    SELECT j.claimable
    FROM haiway_jobs AS j
    WHERE j.status = 'pending' AND j.name = n.name
    ORDER BY j.claimable
    LIMIT 1
) AS c;\
"""

# locks the first pending job of the name claimable now from the candidate and before the bound
# which no other claim, release, cancellation or change of a schedule holds, by an ordered scan of
# the claim index: the jobs held are skipped without a wait, and only the job returned is locked -
# but for a job changed by a commit since the statement began, which is locked and left once the
# conditions are checked again on what was committed. $1 name, $2 claimable and $3 identifier of
# the candidate, $4 claimable and $5 identifier of the bound, NULL for none
JOB_CLAIM_LOCK_STATEMENT: Final[str] = """\
SELECT j.identifier
FROM haiway_jobs AS j
WHERE j.status = 'pending'
  AND j.name = $1::TEXT
  AND j.claimable <= statement_timestamp()
  AND (j.claimable, j.identifier) >= ($2::TIMESTAMPTZ, $3::UUID)
  AND (j.claimable, j.identifier) < (
      COALESCE($4::TIMESTAMPTZ, 'infinity'),
      COALESCE($5::UUID, 'ffffffff-ffff-ffff-ffff-ffffffffffff')
  )
ORDER BY j.claimable, j.identifier
LIMIT 1
FOR UPDATE SKIP LOCKED;\
"""

# the state of a locked candidate as of a new statement: the claim which made it a candidate
# may have been overtaken by a commit it did not see. The attempts are all of them, which number
# the next one, the tries leave out those returned. A settled job has no claimable time, which
# haiway_jobs_claimable_check holds, so ready alone tells a pending job claimable now.
# $1 identifier
JOB_CLAIM_RECHECK_STATEMENT: Final[str] = "\n".join(
    (
        """\
SELECT j.argument::TEXT AS argument, j.origin::TEXT AS origin,
    (SELECT count(*) FROM haiway_job_attempts AS a WHERE a.job = j.identifier) AS attempts,""",
        JOB_TRIES_EXPRESSION + " AS tries,",
        """\
    COALESCE(j.claimable <= statement_timestamp(), FALSE) AS ready
FROM haiway_jobs AS j
WHERE j.identifier = $1::UUID;\
""",
    )
)

# $1 identifier, $2 attempt number, $3 runner, $4 time limit seconds. Appends the attempt and makes
# its deadline the claimable time of the job, both from the one time of the statement
JOB_CLAIM_ATTEMPT_STATEMENT: Final[str] = """\
WITH attempt AS (
    INSERT INTO haiway_job_attempts (job, number, runner, started)
    VALUES ($1::UUID, $2::INTEGER, $3::UUID, statement_timestamp())
    RETURNING job
)
UPDATE haiway_jobs AS j
SET claimable = statement_timestamp() + make_interval(secs => $4::DOUBLE PRECISION)
FROM attempt
WHERE j.identifier = attempt.job;\
"""

# $1 identifier. Takes the lock which orders a release against a claim and a cancellation, of a
# settled job as well, whose attempts a late release still ends: the statement which follows
# reads what they committed. The schedule tells a job a schedule recorded, which may be its
# occurrence. Changes of a schedule take it as well on its occurrence, before the schedule
JOB_RELEASE_LOCK_STATEMENT: Final[str] = """\
SELECT identifier, schedule FROM haiway_jobs
WHERE identifier = $1::UUID
FOR UPDATE;\
"""

# $1 runner, $2 identifier, $3 outcome, $4 detail, $5 delay seconds, $6 result. Ends the last
# attempt of the runner while it has no end. On time - the last attempt of a pending job before its
# deadline, the claimable time - the outcome is applied: finished or failed settles the job,
# retried makes it claimable after the delay and returned at once. Late, the attempt records a
# result as finished, a failure or a retry as failed, and nothing for a return. A late result
# finishes a pending job and is not recorded for a failed one, so a failed job has no finished
# attempt. The decision and the end read one statement time, and the attempt is updated whether
# or not the job is, as PostgreSQL runs a data-modifying WITH to completion. Returns the job when
# it settled or became claimable sooner than the deadline of the attempt, for JOBS_NOTIFY_STATEMENT
JOB_RELEASE_STATEMENT: Final[str] = """\
WITH target AS (
    SELECT a.job, a.number, a.ended, j.status, j.claimable,
        COALESCE(
            j.status = 'pending'
                AND j.claimable > statement_timestamp()
                AND a.number = (
                    SELECT max(b.number) FROM haiway_job_attempts AS b WHERE b.job = a.job
                ),
            FALSE
        ) AS on_time
    FROM haiway_job_attempts AS a
    JOIN haiway_jobs AS j ON j.identifier = a.job
    WHERE a.job = $2::UUID
      AND a.runner = $1::UUID
    ORDER BY a.number DESC
    LIMIT 1
),
attempt AS (
    UPDATE haiway_job_attempts AS a
    SET ended = statement_timestamp(),
        outcome = CASE
            WHEN target.on_time OR $3::TEXT = 'finished' THEN $3::TEXT
            ELSE 'failed'
        END,
        detail = $4::TEXT
    FROM target
    WHERE a.job = target.job
      AND a.number = target.number
      AND target.ended IS NULL
      AND (
          target.on_time
          OR $3::TEXT IN ('failed', 'retried')
          OR ($3::TEXT = 'finished' AND target.status <> 'failed')
      )
    RETURNING target.on_time, target.claimable
),
released AS (
    UPDATE haiway_jobs AS j
    SET status = CASE WHEN $3::TEXT IN ('retried', 'returned') THEN 'pending' ELSE $3::TEXT END,
        result = $6::JSONB,
        claimable = CASE $3::TEXT
            WHEN 'retried' THEN statement_timestamp() + make_interval(secs => $5::DOUBLE PRECISION)
            WHEN 'returned' THEN statement_timestamp()
        END
    FROM attempt
    WHERE j.identifier = $2::UUID
      AND j.status = 'pending'
      AND (attempt.on_time OR $3::TEXT = 'finished')
    RETURNING j.identifier, j.name, j.claimable, attempt.claimable AS deadline
)
SELECT identifier, name, claimable FROM released
WHERE claimable IS NULL OR claimable < deadline;\
"""

# what a cancellation sets on a pending job, in the SET clause of an update of haiway_jobs
JOB_CANCEL_ASSIGNMENT: Final[str] = """\
status = 'cancelled', cancelled = statement_timestamp(), claimable = NULL\
"""

# $1 identifier. Cancels the job unless it is settled or cancelled already, the status is the fence
# of every claim and release which follow. Returns the job it cancelled, for JOBS_NOTIFY_STATEMENT
# as well
JOB_CANCEL_STATEMENT: Final[str] = "\n".join(
    (
        "UPDATE haiway_jobs",
        "SET " + JOB_CANCEL_ASSIGNMENT,
        """\
WHERE identifier = $1::UUID
  AND status = 'pending'
RETURNING schedule, identifier, name, claimable;\
""",
    )
)

# the lock order of every statement which changes a schedule is the job of its occurrence first,
# then the schedule: a settling holds the job already, and a change of a schedule locks the
# occurrence it read, then the schedule, and starts over when the schedule moved on meanwhile

# the first point of the grid of the following point and the period of the schedule s strictly
# after the time of the statement: whole microseconds, an integer division of the time passed
# since the following point by the period, which is never a zero interval
JOB_SCHEDULE_DUE_EXPRESSION: Final[str] = """\
CASE WHEN statement_timestamp() < s.following THEN s.following
ELSE s.following + make_interval(secs => s.period) * (
    (extract(epoch FROM statement_timestamp() - s.following) * 1000000)::BIGINT
    / (extract(epoch FROM make_interval(secs => s.period)) * 1000000)::BIGINT
    + 1
)
END\
"""

# $1 settled job, $2 identifier of the next occurrence. Records the successor of the job when it
# is settled and the occurrence of a schedule, by the definition the schedule holds: claimable
# from the first grid point after the time of the statement, and the point after it becomes the
# following one. Anything else changes nothing, so it can follow every release and cancellation
# of a job a schedule recorded, and the lock of the schedule is taken after the one of the job.
# Returns the successor recorded, for JOBS_NOTIFY_STATEMENT
JOB_SCHEDULE_CHAIN_STATEMENT: Final[str] = "\n".join(
    (
        """\
WITH s AS (
    SELECT s.key, s.name, s.argument, s.period,""",
        indent(JOB_SCHEDULE_DUE_EXPRESSION, "        ") + " AS due",
        """\
    FROM haiway_job_schedules AS s
    JOIN haiway_jobs AS j ON j.identifier = s.occurrence
    WHERE s.occurrence = $1::UUID
      AND j.status <> 'pending'
    FOR UPDATE OF s
),
next AS (
    INSERT INTO haiway_jobs (identifier, name, argument, status, created, claimable, schedule)
    SELECT $2::UUID, s.name, s.argument, 'pending', statement_timestamp(), s.due, s.key
    FROM s
    RETURNING identifier, name, claimable
)
UPDATE haiway_job_schedules AS t
SET occurrence = next.identifier,
    following = next.claimable + make_interval(secs => s.period)
FROM s, next
WHERE t.key = s.key
RETURNING next.identifier, next.name, next.claimable;\
""",
    )
)

# whether the schedule s has the timing given, $4 period and $5 delay
JOB_SCHEDULE_TIMING_EXPRESSION: Final[str] = """\
(s.period = $4::DOUBLE PRECISION AND s.delay = $5::DOUBLE PRECISION)\
"""

# whether the schedule s holds the definition given, $2 name, $3 argument, $4 period, $5 delay
JOB_SCHEDULE_SAME_EXPRESSION: Final[str] = "\n".join(
    (
        "(s.name = $2::TEXT AND s.argument = $3::JSONB",
        "    AND " + JOB_SCHEDULE_TIMING_EXPRESSION + ")",
    )
)

# whether the occurrence of the schedule s has an attempt: it started
JOB_SCHEDULE_ATTEMPTED_EXPRESSION: Final[str] = """\
EXISTS (SELECT FROM haiway_job_attempts AS a WHERE a.job = s.occurrence)\
"""

# $1 key, $2 name, $3 argument, $4 period, $5 delay. The occurrence of the schedule, and whether
# the schedule is kept as it is - it holds the definition given and its occurrence is pending - read
# without a lock
JOB_SCHEDULE_READ_STATEMENT: Final[str] = "\n".join(
    (
        "SELECT s.occurrence,",
        indent(JOB_SCHEDULE_SAME_EXPRESSION, "    ") + " AND j.status = 'pending' AS kept",
        """\
FROM haiway_job_schedules AS s
JOIN haiway_jobs AS j ON j.identifier = s.occurrence
WHERE s.key = $1::TEXT;\
""",
    )
)

# $1 key, $2 name, $3 argument, $4 period, $5 delay, $6 identifier of the occurrence. Records the
# schedule with its first occurrence, claimable after the delay; a key taken already fails the
# whole statement with a unique violation, so no job is kept. Returns the occurrence, for
# JOBS_NOTIFY_STATEMENT
JOB_SCHEDULE_CREATE_STATEMENT: Final[str] = """\
WITH first AS (
    INSERT INTO haiway_jobs (identifier, name, argument, status, created, claimable, schedule)
    VALUES ($6::UUID, $2::TEXT, $3::JSONB, 'pending', statement_timestamp(),
        statement_timestamp() + make_interval(secs => $5::DOUBLE PRECISION), $1::TEXT)
    RETURNING identifier, name, claimable
),
created AS (
    INSERT INTO haiway_job_schedules (key, name, argument, period, delay, following, occurrence)
    SELECT $1::TEXT, $2::TEXT, $3::JSONB, $4::DOUBLE PRECISION, $5::DOUBLE PRECISION,
        first.claimable + make_interval(secs => $4::DOUBLE PRECISION), first.identifier
    FROM first
)
SELECT identifier, name, claimable FROM first;\
"""

# $1 key, $2 name, $3 argument, $4 period, $5 delay. Locks the schedule after its occurrence, and
# reads as a new statement whether the schedule is kept as it is and whether its occurrence is
# running - pending with an attempt: a claim or a settling committed while the lock of the
# occurrence was awaited is seen, and the lock held keeps the occurrence as read
JOB_SCHEDULE_LOCK_STATEMENT: Final[str] = "\n".join(
    (
        "SELECT s.occurrence,",
        indent(JOB_SCHEDULE_SAME_EXPRESSION, "    ") + " AND j.status = 'pending' AS kept,",
        "    j.status = 'pending' AND " + JOB_SCHEDULE_ATTEMPTED_EXPRESSION + " AS running",
        """\
FROM haiway_job_schedules AS s
JOIN haiway_jobs AS j ON j.identifier = s.occurrence
WHERE s.key = $1::TEXT
FOR UPDATE OF s;\
""",
    )
)

# $1 key, $2 name, $3 argument, $4 period, $5 delay, $6 the locked occurrence, without attempts
# or settled, $7 identifier of the new occurrence. Replaces the occurrence by a job of the new
# definition, claimable after the delay when the timing changed. Otherwise a pending occurrence
# is replaced from its own time, and one settled without its successor is followed from the first
# grid point after the time of the statement, as the chain does. The old one is cancelled while it
# is pending, which is no occurrence any more to chain, and a settled one is left as it is. Every
# part reads the jobs as they were before the statement, so the time of the new one follows the
# status the lock found. Returns the job cancelled and the new one, for JOBS_NOTIFY_STATEMENT
JOB_SCHEDULE_REPLACE_STATEMENT: Final[str] = "\n".join(
    (
        """\
WITH cancelled AS (
    UPDATE haiway_jobs""",
        "    SET " + JOB_CANCEL_ASSIGNMENT,
        """\
    WHERE identifier = $6::UUID AND status = 'pending'
    RETURNING identifier, name, claimable
),
next AS (
    INSERT INTO haiway_jobs (identifier, name, argument, status, created, claimable, schedule)
    SELECT $7::UUID, $2::TEXT, $3::JSONB, 'pending', statement_timestamp(),
        CASE""",
        "            WHEN NOT " + JOB_SCHEDULE_TIMING_EXPRESSION,
        """\
                THEN statement_timestamp() + make_interval(secs => $5::DOUBLE PRECISION)
            WHEN j.status = 'pending' THEN s.following - make_interval(secs => s.period)
            ELSE""",
        indent(JOB_SCHEDULE_DUE_EXPRESSION, "                "),
        """\
        END,
        s.key
    FROM haiway_job_schedules AS s
    JOIN haiway_jobs AS j ON j.identifier = s.occurrence
    WHERE s.key = $1::TEXT
    RETURNING identifier, name, claimable
),
replaced AS (
    UPDATE haiway_job_schedules AS t
    SET name = $2::TEXT, argument = $3::JSONB, period = $4::DOUBLE PRECISION,
        delay = $5::DOUBLE PRECISION, occurrence = next.identifier,
        following = next.claimable + make_interval(secs => $4::DOUBLE PRECISION)
    FROM next
    WHERE t.key = $1::TEXT
)
SELECT identifier, name, claimable FROM cancelled
UNION ALL
SELECT identifier, name, claimable FROM next;\
""",
    )
)

# $1 key, $2 name, $3 argument, $4 period, $5 delay. Redefines a schedule whose occurrence
# started, which runs to its end: a new timing starts a new grid after the delay
JOB_SCHEDULE_REDEFINE_STATEMENT: Final[str] = "\n".join(
    (
        """\
UPDATE haiway_job_schedules AS s
SET name = $2::TEXT, argument = $3::JSONB,
    following = CASE""",
        "        WHEN " + JOB_SCHEDULE_TIMING_EXPRESSION + " THEN s.following",
        """\
        ELSE statement_timestamp() + make_interval(secs => $5::DOUBLE PRECISION)
    END,
    period = $4::DOUBLE PRECISION, delay = $5::DOUBLE PRECISION
WHERE s.key = $1::TEXT;\
""",
    )
)

# $1 key. The occurrence of the schedule, read without a lock
JOB_SCHEDULE_OCCURRENCE_STATEMENT: Final[str] = """\
SELECT occurrence FROM haiway_job_schedules
WHERE key = $1::TEXT;\
"""

# $1 key. Locks the schedule after its occurrence
JOB_SCHEDULE_DROP_LOCK_STATEMENT: Final[str] = """\
SELECT key, name, period, delay, occurrence FROM haiway_job_schedules
WHERE key = $1::TEXT
FOR UPDATE;\
"""

# $1 key. Removes the locked schedule and cancels its occurrence unless it started, as a new
# statement after the lock of the occurrence: a claim committed while it was awaited is seen. The
# schedule is gone, so the cancellation does not chain and a started occurrence has no successor.
# Returns the occurrence cancelled, for JOBS_NOTIFY_STATEMENT
JOB_SCHEDULE_DROP_STATEMENT: Final[str] = "\n".join(
    (
        """\
WITH s AS (
    DELETE FROM haiway_job_schedules WHERE key = $1::TEXT RETURNING occurrence
)
UPDATE haiway_jobs AS j""",
        "SET " + JOB_CANCEL_ASSIGNMENT,
        """\
FROM s
WHERE j.identifier = s.occurrence
  AND j.status = 'pending'""",
        "  AND NOT " + JOB_SCHEDULE_ATTEMPTED_EXPRESSION,
        "RETURNING j.identifier, j.name, j.claimable;",
    )
)

# $1 keys, NULL for any, $2 the key of the last schedule listed, NULL for none, $3 limit. Keys
# are ordered by code point whatever the collation of the database
JOB_SCHEDULES_PAGE_STATEMENT: Final[str] = """\
SELECT key, name, period, delay, occurrence
FROM haiway_job_schedules
WHERE ($1::TEXT[] IS NULL OR key = ANY($1::TEXT[]))
  AND ($2::TEXT IS NULL OR key COLLATE "C" > $2::TEXT)
ORDER BY key COLLATE "C"
LIMIT $3::INTEGER;\
"""

# $1 identifier. The detail of a failed job is the one of its last attempt, the only one which
# fails a job
JOB_RESULT_STATEMENT: Final[str] = """\
SELECT j.name, j.status, j.result::TEXT AS result,
    (
        SELECT a.detail FROM haiway_job_attempts AS a
        WHERE a.job = j.identifier
        ORDER BY a.number DESC
        LIMIT 1
    ) AS detail
FROM haiway_jobs AS j
WHERE j.identifier = $1::UUID;\
"""

# the status of a job as JobSummary derives it, by the clock of the database: a settled job is
# finished exactly when it has a finished attempt, which the stored status holds. A settled status
# is the stored one, so a query compares this only to tell pending from claimed
JOB_STATUS_EXPRESSION: Final[str] = """\
CASE
    WHEN j.status <> 'pending' THEN j.status
    WHEN last.started IS NOT NULL
        AND last.ended IS NULL
        AND j.claimable > statement_timestamp()
    THEN 'claimed'
    ELSE 'pending'
END\
"""


# the settled statuses asked and which of the jobs stored as 'pending' are asked: a settled status
# is the stored one, while pending and claimed are both stored as 'pending' and only
# JOB_STATUS_EXPRESSION tells them apart, so asking for both takes any of them
def _status_filter(
    statuses: Set[JobStatus],
) -> tuple[list[_SettledStatus], Literal["pending", "claimed", "any"] | None]:
    settled: list[_SettledStatus] = []
    pending: set[Literal["pending", "claimed"]] = set()
    for status in statuses:
        match status:
            case "pending" | "claimed":
                pending.add(status)

            case "finished" | "failed" | "cancelled":
                settled.append(status)

    match sorted(pending):
        case []:
            return settled, None

        case [exact]:
            return settled, exact

        case _:
            return settled, "any"


# the page of the jobs matching the filters, read by one scan in the order of the page
def _page(
    identifiers: Set[UUID] | None,
    names: Set[str] | None,
    statuses: Set[JobStatus] | None,
    after: tuple[datetime, UUID] | None,
    limit: int,
) -> tuple[str, list[PostgresValue]]:
    joins: list[str] = []
    conditions: list[str] = []
    arguments: list[PostgresValue] = []
    for column, type_name, values in (
        ("j.identifier", "UUID[]", identifiers),
        ("j.name", "TEXT[]", names),
    ):
        if values is not None:
            arguments.append(sorted(set(values), key=str))
            conditions.append(f"{column} = ANY(${len(arguments)}::{type_name})")

    if statuses is not None:
        settled, pending = _status_filter(statuses)
        stored: list[_StoredStatus] = sorted(
            [*settled, "pending"] if pending is not None else settled
        )
        # one stored status is compared by equality, which the index scans in the order of
        # the page
        match stored:
            case [single]:
                arguments.append(single)
                conditions.append(f"j.status = ${len(arguments)}::TEXT")

            case many:
                arguments.append(many)
                conditions.append(f"j.status = ANY(${len(arguments)}::TEXT[])")

        match pending:
            case "pending" | "claimed":
                joins.append(JOB_QUERY_LAST_ATTEMPT_JOIN)
                arguments.append(pending)
                derived: str = f"({JOB_STATUS_EXPRESSION}) = ${len(arguments)}::TEXT"
                # a settled row asked for matches by its stored status, which the status
                # expression returns as is, so the expression is compared only for pending
                # rows: the planner cannot estimate it and would take the settled rows as rare
                # as well
                conditions.append(f"(j.status <> 'pending' OR {derived})" if settled else derived)

            case "any" | None:
                pass

    if after is not None:
        arguments.extend(after)
        conditions.append(
            f"(j.created, j.identifier) > (${len(arguments) - 1}::TIMESTAMPTZ,"
            f" ${len(arguments)}::UUID)"
        )

    statement: str = "\n".join(
        (
            JOB_QUERY_HEAD,
            *joins,
            *(("    WHERE " + "\n      AND ".join(conditions),) if conditions else ()),
            "    ORDER BY j.created, j.identifier",
            f"    LIMIT {limit}",
            JOB_QUERY_TAIL,
        )
    )
    return statement, arguments


# the page of the jobs of the names given, whatever else it is filtered by: the jobs of each name
# and stored status are read on their own, by a scan of haiway_jobs_name_statuses in the order of
# the page cut at its limit, and the page is cut from all of them. It reads at most names x
# statuses x limit index entries however long the history - and the pending jobs of the names
# when pending or claimed is asked alone - while one scan filtering by name and
# status reads the whole history of a combination which is rare. The branches read only columns of
# the index, which an index only scan returns in order: a scan of the table would be sorted, and
# would read every row of its name and status when the planner expects fewer than the limit. The
# page cut is read from the table afterwards. Pending or claimed asked alone are told apart in a
# branch of their own, the only one reading the table and last attempts, of pending jobs only
def _names_page(
    names: Set[str],
    statuses: Set[JobStatus] | None,
    after: tuple[datetime, UUID] | None,
    limit: int,
) -> tuple[str, list[PostgresValue]]:
    # the stored statuses read by their stored status alone, and the derived status of the jobs
    # stored as 'pending' asked
    stored: list[_StoredStatus]
    derived: Literal["pending", "claimed"] | None = None
    if statuses is None:
        stored = [*_STORED_STATUSES]

    else:
        settled, pending = _status_filter(statuses)
        match pending:
            case "pending" | "claimed":
                stored = [*settled]
                derived = pending

            case "any":
                stored = [*settled, "pending"]

            case None:
                stored = [*settled]

    arguments: list[PostgresValue] = [sorted(names)]
    keyset: tuple[str, ...] = ()
    if after is not None:
        arguments.extend(after)
        keyset = (
            f"(j.created, j.identifier) > (${len(arguments) - 1}::TIMESTAMPTZ,"
            f" ${len(arguments)}::UUID)",
        )

    # each branch: what is joined to the names, what to the jobs, and the conditions of the jobs
    branches: list[tuple[Sequence[str], Sequence[str], Sequence[str]]] = []
    if stored:
        arguments.append(sorted(stored))
        branches.append(
            (
                (f"        CROSS JOIN unnest(${len(arguments)}::TEXT[]) AS s (status)",),
                (),
                ("j.name = n.name", "j.status = s.status", *keyset),
            )
        )

    if derived is not None:
        arguments.append(derived)
        branches.append(
            (
                (),
                (indent(JOB_QUERY_LAST_ATTEMPT_JOIN, "        "),),
                (
                    "j.name = n.name",
                    "j.status = 'pending'",
                    f"({JOB_STATUS_EXPRESSION}) = ${len(arguments)}::TEXT",
                    *keyset,
                ),
            )
        )

    statement: str = "\n".join(
        (
            JOB_QUERY_NAMES_HEAD,
            "\n        UNION ALL\n".join(
                "\n".join(
                    (
                        JOB_QUERY_NAMES_BRANCH_HEAD,
                        *joined,
                        JOB_QUERY_NAMES_BRANCH_JOBS,
                        *join,
                        "            WHERE " + "\n              AND ".join(branch_conditions),
                        "            ORDER BY j.created, j.identifier",
                        f"            LIMIT {limit}",
                        "        ) AS p",
                    )
                )
                for joined, join, branch_conditions in branches
            ),
            "        ORDER BY created, identifier",
            f"        LIMIT {limit}",
            JOB_QUERY_NAMES_PAGE_JOIN,
            JOB_QUERY_TAIL,
        )
    )
    return statement, arguments


# the page is cut before its attempts are joined, one statement reads both
JOB_QUERY_HEAD: Final[str] = """\
WITH page AS (
    SELECT j.identifier, j.name, j.created, j.claimable, j.cancelled, j.schedule
    FROM haiway_jobs AS j\
"""
# the last attempt of each job, which JOB_STATUS_EXPRESSION reads
JOB_QUERY_LAST_ATTEMPT_JOIN: Final[str] = """\
    LEFT JOIN LATERAL (
        SELECT a.started, a.ended FROM haiway_job_attempts AS a
        WHERE a.job = j.identifier
        ORDER BY a.number DESC
        LIMIT 1
    ) AS last ON TRUE\
"""
# the page of names is cut from what its branches read of the index, then read from the table
JOB_QUERY_NAMES_HEAD: Final[str] = """\
WITH page AS (
    SELECT j.identifier, j.name, j.created, j.claimable, j.cancelled, j.schedule
    FROM (\
"""
# a branch reads the index of names and statuses only, for each name given
JOB_QUERY_NAMES_BRANCH_HEAD: Final[str] = """\
        SELECT p.identifier, p.created
        FROM unnest($1::TEXT[]) AS n (name)\
"""
JOB_QUERY_NAMES_BRANCH_JOBS: Final[str] = """\
        CROSS JOIN LATERAL (
            SELECT j.identifier, j.created
            FROM haiway_jobs AS j\
"""
JOB_QUERY_NAMES_PAGE_JOIN: Final[str] = """\
    ) AS p
    JOIN haiway_jobs AS j ON j.identifier = p.identifier\
"""
JOB_QUERY_TAIL: Final[str] = """\
)
SELECT page.identifier, page.name, page.created, page.claimable, page.cancelled, page.schedule,
    a.runner AS attempt_runner, a.started AS attempt_started, a.ended AS attempt_ended,
    a.outcome AS attempt_outcome, a.detail AS attempt_detail
FROM page
LEFT JOIN haiway_job_attempts AS a ON a.job = page.identifier
ORDER BY page.created, page.identifier, a.number;\
"""
