from asyncio import get_running_loop
from base64 import b64decode, urlsafe_b64encode
from collections.abc import AsyncGenerator, Callable, Mapping, Sequence, Set
from contextlib import asynccontextmanager
from contextvars import copy_context
from datetime import datetime
from functools import partial
from json import dumps, loads
from secrets import SystemRandom
from typing import Any, Final, Literal, final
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
from haiway.postgres.jobs.errors import decoding, operation, rejecting
from haiway.postgres.jobs.schema import (
    SchemaComplete,
    SchemaFound,
    SchemaMissing,
    incomplete,
    schema_found,
)
from haiway.postgres.jobs.statements import (
    JOB_CANCEL_STATEMENT,
    JOB_CLAIM_ATTEMPT_STATEMENT,
    JOB_CLAIM_CANDIDATE_STATEMENT,
    JOB_CLAIM_LOCK_STATEMENT,
    JOB_CLAIM_RECHECK_STATEMENT,
    JOB_CLAIMABLE_DELAY_STATEMENT,
    JOB_INSERT_STATEMENT,
    JOB_RELEASE_LOCK_STATEMENT,
    JOB_RELEASE_STATEMENT,
    JOB_RESULT_STATEMENT,
    JOB_SCHEDULE_CHAIN_STATEMENT,
    JOB_SCHEDULE_CREATE_STATEMENT,
    JOB_SCHEDULE_DROP_LOCK_STATEMENT,
    JOB_SCHEDULE_DROP_STATEMENT,
    JOB_SCHEDULE_LOCK_STATEMENT,
    JOB_SCHEDULE_OCCURRENCE_STATEMENT,
    JOB_SCHEDULE_READ_STATEMENT,
    JOB_SCHEDULE_REDEFINE_STATEMENT,
    JOB_SCHEDULE_REPLACE_STATEMENT,
    JOB_SCHEDULES_PAGE_STATEMENT,
    JOBS_CLAIMABLE_CHANNEL,
    JOBS_NOTIFY_STATEMENT,
    JOBS_SCHEMA_CHECK_STATEMENT,
    JOBS_SETTLED_CHANNEL,
    STORED_STATUSES,
    StoredStatus,
    names_page,
    page,
)
from haiway.postgres.jobs.waking import (
    POLL_DELAY_MAX,
    POLL_DELAY_MIN,
    Pacing,
    Wakes,
    Waking,
    claimable_woken,
    paused,
)
from haiway.postgres.state import PostgresConnection
from haiway.postgres.types import PostgresErrorCode, PostgresException, PostgresRow, PostgresValue
from haiway.types import Missing
from haiway.utils.pagination import Paginated, Pagination, PaginationToken

__all__ = ("PostgresJobStore",)

# the least connections of the pool of a listening store: one held by the listening of a session,
# one at least for its other operations, which would wait for the held one otherwise
_LISTENING_CONNECTION_LIMIT_MIN: Final[int] = 2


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


def _stored_status(row: PostgresRow) -> StoredStatus:
    stored: str = row.get_str("status", required=True)
    for status in STORED_STATUSES:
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


@final
class _PostgresJobs:
    __slots__ = ("_pool", "_waking")

    def __init__(
        self,
        pool: PostgresConnectionPool,
        /,
        *,
        waking: Waking,
    ) -> None:
        self._pool: PostgresConnectionPool = pool
        self._waking: Waking = waking

    @asynccontextmanager
    async def open(self) -> AsyncGenerator[JobsStoreSession]:
        async with self._pool:
            # the waits of this session, ended with it
            wakes: Wakes = Wakes(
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
        with operation("schema check"):
            found: SchemaFound = schema_found(await self._run(JOBS_SCHEMA_CHECK_STATEMENT))

        error: PostgresException
        match found:
            case SchemaComplete(relation=relation):
                return relation

            case "blank":
                error = PostgresException(
                    "Job store schema is missing - run migrate_postgres_jobs()"
                )

            case SchemaMissing() as missing:
                # nothing tells how it came to differ from the schema
                error = incomplete(missing)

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
        with rejecting("record"), operation("record"):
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
        wakes: Wakes,
        claim: JobClaim,
    ) -> JobRequest | None:
        runner: UUID = claim.runner
        limits: Mapping[str, float] = claim.limits
        for name, time_limit in limits.items():
            check_time_limit(name, time_limit)

        if not limits:
            return None  # matches nothing, no statement needed

        names: Sequence[str] = sorted(limits)
        with operation("claim"):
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
                            candidate.get_datetime("cutoff", required=True),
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
                            # every job of the name claimable by the cutoff is held, no other name
                            # had one: a job claimable since is left to the next claim
                            break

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
        wakes: Wakes,
        wait: JobClaimWait,
    ) -> None:
        names: Sequence[str] = sorted(wait.names)
        loop = get_running_loop()
        pacing: Pacing = wakes.claim_pacing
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
                    await claimable_woken(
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

                await paused(
                    waiter,
                    max(loop.time() + SystemRandom().uniform(0.0, spread), pacing.ready),
                )

    async def _claimable_delay(
        self,
        names: Sequence[str],
    ) -> float | None:
        with operation("claimable wait"):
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
        wakes: Wakes,
        wait: JobOutcomeWait,
    ) -> JobSettledOutcome:
        identifier: UUID = wait.identifier
        # the reads notifications ask for, and the delay of the reads while not listening
        pacing: Pacing = Pacing()
        delay: float = POLL_DELAY_MIN
        # registered before the first read: a settling committed after it wakes the wait
        with wakes.outcome_waiting(identifier) as waiter:
            while True:
                # terminated when cancelled, as the read of a wait for claimable jobs: the runtime
                # cancels a wait after its bound, and a caller whenever it likes
                outcome: JobFetchOutcome = await self._outcome_of(
                    identifier,
                    "terminate",
                    name="outcome wait",
                )
                if not isinstance(outcome, JobPending):
                    return outcome

                if not wakes.listening(JOBS_SETTLED_CHANNEL):
                    # read again after the backoff, at once once listening
                    await waiter.woken(delay)
                    delay = min(delay * 2, POLL_DELAY_MAX)

                elif await waiter.woken(None) == "notified":
                    # its settling, or a notification which does not parse: the first read at
                    # once, the next by the pacing - a change of the listening reads at once
                    await paused(waiter, pacing.ready)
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

        with rejecting("release"), operation("release"):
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
        with operation("cancel"):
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
            statement, arguments = names_page(names, statuses, after, limit)

        else:
            statement, arguments = page(identifiers, names, statuses, after, limit)

        with operation("query"):
            rows: Sequence[PostgresRow] = await self._run(statement, *arguments)

        with decoding("query"):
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
        with rejecting("schedule"), operation("schedule"):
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
        with operation("unschedule"):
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

        with operation("schedules"):
            rows: Sequence[PostgresRow] = await self._run(
                JOB_SCHEDULES_PAGE_STATEMENT,
                None if keys is None else sorted(keys),
                after,
                limit,
            )

        with decoding("schedules"):
            schedules: Sequence[JobSchedule] = tuple(_schedule_of(row) for row in rows)

        token: str | None = None
        if len(schedules) == limit:
            token = _encode_key_token(schedules[-1].key)

        return Paginated(schedules, pagination=pagination.with_token(token))

    async def _fetch(
        self,
        fetch: JobFetch,
    ) -> JobFetchOutcome:
        return await self._outcome_of(fetch.identifier, "release", name="fetch")

    async def _outcome_of(
        self,
        identifier: UUID,
        # what a cancellation of the read does with its connection, outside of a transaction
        cancelled: Literal["release", "terminate"],
        /,
        *,
        name: str,
    ) -> JobFetchOutcome:
        rows: Sequence[PostgresRow]
        with operation(name):
            connection: PostgresConnection
            async with self._pool.acquire_connection(cancelled_fetch=cancelled) as connection:
                rows = await connection.fetch(JOB_RESULT_STATEMENT, identifier)

        if not rows:
            return Missing

        with decoding(name):
            return _outcome(identifier, rows[0])


def PostgresJobStore(
    pool: PostgresConnectionPool,
    /,
    *,
    waking: Waking = "notifications",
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
