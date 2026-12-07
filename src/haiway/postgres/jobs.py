from base64 import b64decode, urlsafe_b64encode
from collections.abc import AsyncGenerator, Generator, Mapping, Sequence, Set
from contextlib import asynccontextmanager, contextmanager
from datetime import datetime
from json import dumps, loads
from math import ceil, isfinite
from typing import Final, Literal, final, get_args
from uuid import UUID, uuid4

from haiway.context import ctx
from haiway.context.jobs.checks import check_page_limit, check_retry_delay, check_time_limit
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
    JobContentRejected,
    JobError,
    JobFail,
    JobFetch,
    JobFetchOutcome,
    JobFinish,
    JobPending,
    JobQuery,
    JobRelease,
    JobRequest,
    JobResult,
    JobRetry,
    JobReturn,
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
from haiway.utils.pagination import Paginated, Pagination

__all__ = (
    "PostgresJobStore",
    "migrate_postgres_jobs",
)

JOBS_MIGRATIONS_ADVISORY_LOCK_KEY: Final[int] = 1264456024

JOBS_MIGRATIONS_TABLE_CREATE_STATEMENT: Final[str] = """\
CREATE TABLE IF NOT EXISTS haiway_jobs_migrations (
    version INTEGER PRIMARY KEY CHECK (version >= 0),
    executed_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp()
);\
"""
JOBS_MIGRATIONS_VERSIONS_STATEMENT: Final[str] = """\
SELECT version FROM haiway_jobs_migrations ORDER BY version;\
"""
JOBS_MIGRATIONS_LATEST_STATEMENT: Final[str] = """\
SELECT max(version) AS version FROM haiway_jobs_migrations;\
"""
JOBS_MIGRATION_COMPLETION_STATEMENT: Final[str] = """\
INSERT INTO haiway_jobs_migrations (version) VALUES ($1::INTEGER);\
"""

# the version table is created by `migrate` itself, before any of these run
JOBS_SCHEMA_VERSION_1: Final[str] = """\
CREATE TABLE haiway_jobs (
    identifier UUID PRIMARY KEY,
    name TEXT NOT NULL CHECK (name <> ''),
    argument JSONB NOT NULL,
    -- where the job was spawned from, only to link the scopes of its tries
    origin JSONB CHECK (jsonb_typeof(origin) = 'object'),
    -- only the filter of the claim index: 'pending' until a release finishes or fails the job,
    -- the status listed is derived from the last attempt
    status TEXT NOT NULL CHECK (status IN ('pending', 'failed', 'finished')),
    result JSONB,
    created TIMESTAMPTZ NOT NULL,
    CHECK ((status = 'finished') = (result IS NOT NULL))
);

CREATE INDEX haiway_jobs_claim ON haiway_jobs (name, created, identifier)
    WHERE status = 'pending';

CREATE INDEX haiway_jobs_created ON haiway_jobs (created, identifier);

CREATE INDEX haiway_jobs_names ON haiway_jobs (name, created, identifier);

CREATE TABLE haiway_job_attempts (
    job UUID NOT NULL REFERENCES haiway_jobs (identifier) ON DELETE CASCADE,
    number INTEGER NOT NULL CHECK (number >= 1),
    runner UUID NOT NULL,
    started TIMESTAMPTZ NOT NULL,
    deadline TIMESTAMPTZ NOT NULL CHECK (deadline >= started),
    ended TIMESTAMPTZ CHECK (ended >= started),
    outcome TEXT CHECK (outcome IN ('finished', 'failed', 'retried', 'returned')),
    detail TEXT,
    retry TIMESTAMPTZ,
    PRIMARY KEY (job, number),
    CHECK ((ended IS NULL) = (outcome IS NULL)),
    CHECK ((retry IS NOT NULL) = (outcome IS NOT DISTINCT FROM 'retried')),
    CHECK (detail IS NULL OR COALESCE(outcome IN ('failed', 'retried'), FALSE)),
    CHECK (retry >= ended)
);\
"""

# a cancelled job is stored with the status 'cancelled' and the time of its cancellation: every
# 'pending' filter of the claim and the release leaves it out, and a runtime of version 1 reads its
# status as one it does not know.
# Both checks are added NOT VALID so no scan of the table runs under the lock of the statement: the
# rows of version 1 satisfy them by construction - the column is NULL and the status is never
# 'cancelled' - and the rows written from now on are checked
JOBS_SCHEMA_VERSION_2: Final[str] = """\
ALTER TABLE haiway_jobs
    DROP CONSTRAINT haiway_jobs_status_check,
    ADD CONSTRAINT haiway_jobs_status_check
        CHECK (status IN ('pending', 'failed', 'finished', 'cancelled')) NOT VALID,
    ADD COLUMN cancelled TIMESTAMPTZ,
    ADD CONSTRAINT haiway_jobs_cancelled_check
        CHECK ((status = 'cancelled') = (cancelled IS NOT NULL)) NOT VALID;\
"""

# every schema version by number, the latest one is the highest
JOBS_MIGRATIONS: Final[Mapping[int, str]] = {
    1: JOBS_SCHEMA_VERSION_1,
    2: JOBS_SCHEMA_VERSION_2,
}
JOBS_LATEST_VERSION: Final[int] = max(JOBS_MIGRATIONS)

# the database clock is the only clock: every time is a statement time of the server
# $1 identifier, $2 name, $3 argument, $4 origin, NULL for none
JOB_INSERT_STATEMENT: Final[str] = """\
INSERT INTO haiway_jobs (identifier, name, argument, origin, status, created)
VALUES ($1::UUID, $2::TEXT, $3::JSONB, $4::JSONB, 'pending', statement_timestamp());\
"""

# whether the last attempt of a job leaves it claimable, by the clock of the database: it has no
# end and its deadline passed, its retry time came, or it was returned. Selects from the last
# attempt, aliased `a` - a job without attempts is claimable as well
JOB_CLAIMABLE_EXPRESSION: Final[str] = """\
COALESCE(
    (
        SELECT CASE
            WHEN a.outcome = 'retried' THEN a.retry <= statement_timestamp()
            WHEN a.outcome = 'returned' THEN TRUE
            WHEN a.ended IS NULL THEN a.deadline <= statement_timestamp()
            ELSE FALSE
        END
        FROM haiway_job_attempts AS a
        WHERE a.job = j.identifier
        ORDER BY a.number DESC
        LIMIT 1
    ),
    TRUE
)\
"""

# the tries of a job: its attempts which were not returned
JOB_TRIES_EXPRESSION: Final[str] = """\
(
    SELECT count(*) FROM haiway_job_attempts AS a
    WHERE a.job = j.identifier AND a.outcome IS DISTINCT FROM 'returned'
)\
"""

# the oldest claimable pending job of any of the names after the keyset: one with no attempt,
# whose last attempt is open and expired, whose last attempt gave it back and its retry came,
# or whose last attempt was returned.
# The oldest of each name is looked up on its own, each by an ordered scan of the claim index.
# Nothing is locked yet. $1 names, $2 created and $3 identifier of the last candidate looked at,
# NULL for none
JOB_CLAIM_CANDIDATE_STATEMENT: Final[str] = "\n".join(
    (
        """\
SELECT c.identifier, c.name, c.created
FROM unnest($1::TEXT[]) AS n (name)
CROSS JOIN LATERAL (
    SELECT j.identifier, j.name, j.created
    FROM haiway_jobs AS j
    WHERE j.status = 'pending'
      AND j.name = n.name
      AND (j.created, j.identifier) > (
          COALESCE($2::TIMESTAMPTZ, '-infinity'),
          COALESCE($3::UUID, '00000000-0000-0000-0000-000000000000')
      )
      AND""",
        JOB_CLAIMABLE_EXPRESSION,
        """\
    ORDER BY j.created, j.identifier
    LIMIT 1
) AS c
ORDER BY c.created, c.identifier
LIMIT 1;\
""",
    )
)

# locks a candidate unless another claim or release holds it. $1 identifier
JOB_CLAIM_LOCK_STATEMENT: Final[str] = """\
SELECT identifier FROM haiway_jobs
WHERE identifier = $1::UUID
FOR UPDATE SKIP LOCKED;\
"""

# the state of a locked candidate as of a new statement: the claim which made it a candidate
# may have been overtaken by a commit it did not see. The attempts are all of them, which number
# the next one, the tries leave out those returned. $1 identifier
JOB_CLAIM_RECHECK_STATEMENT: Final[str] = "\n".join(
    (
        """\
SELECT j.status, j.argument::TEXT AS argument, j.origin::TEXT AS origin,
    (SELECT count(*) FROM haiway_job_attempts AS a WHERE a.job = j.identifier) AS attempts,""",
        JOB_TRIES_EXPRESSION + " AS tries,",
        JOB_CLAIMABLE_EXPRESSION + " AS claimable",
        """\
FROM haiway_jobs AS j
WHERE j.identifier = $1::UUID;\
""",
    )
)

# $1 identifier, $2 attempt number, $3 runner, $4 time limit seconds
JOB_CLAIM_ATTEMPT_STATEMENT: Final[str] = """\
INSERT INTO haiway_job_attempts (job, number, runner, started, deadline)
VALUES (
    $1::UUID,
    $2::INTEGER,
    $3::UUID,
    statement_timestamp(),
    statement_timestamp() + make_interval(secs => $4::DOUBLE PRECISION)
);\
"""

# $1 identifier. Takes the lock which orders a release against a claim, the fenced update
# which follows reads what the claim committed
JOB_RELEASE_LOCK_STATEMENT: Final[str] = """\
SELECT status FROM haiway_jobs
WHERE identifier = $1::UUID AND status = 'pending'
FOR UPDATE;\
"""

# $1 runner, $2 identifier, $3 outcome, $4 detail, $5 delay seconds, $6 result. Ends the last
# attempt, only while it is the runner's and has no end, and settles the job when the outcome is
# finished or failed - a retried or returned job stays pending, the retry time is the end time plus
# the delay
JOB_RELEASE_STATEMENT: Final[str] = """\
WITH attempt AS (
    UPDATE haiway_job_attempts AS a
    SET ended = statement_timestamp(),
        outcome = $3::TEXT,
        detail = $4::TEXT,
        retry = CASE
            WHEN $3::TEXT = 'retried'
            THEN statement_timestamp() + make_interval(secs => $5::DOUBLE PRECISION)
        END
    WHERE a.job = $2::UUID
      AND a.number = (SELECT max(b.number) FROM haiway_job_attempts AS b WHERE b.job = $2::UUID)
      AND a.runner = $1::UUID
      AND a.ended IS NULL
    RETURNING a.job
)
UPDATE haiway_jobs AS j
SET status = CASE WHEN $3::TEXT IN ('retried', 'returned') THEN 'pending' ELSE $3::TEXT END,
    result = $6::JSONB
FROM attempt
WHERE j.identifier = attempt.job
  AND j.status = 'pending';\
"""

# $1 identifier. Cancels the job unless it is settled or cancelled already, the status is the fence
# of every claim and release which follow
JOB_CANCEL_STATEMENT: Final[str] = """\
UPDATE haiway_jobs
SET status = 'cancelled',
    cancelled = statement_timestamp()
WHERE identifier = $1::UUID
  AND status = 'pending';\
"""

# $1 identifier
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

# the status of a job as JobSummary derives it, by the clock of the database
JOB_STATUS_EXPRESSION: Final[str] = """\
CASE
    WHEN j.status = 'cancelled' THEN 'cancelled'
    WHEN last.started IS NULL THEN 'pending'
    WHEN last.outcome IS NULL THEN
        CASE WHEN last.deadline > statement_timestamp() THEN 'claimed' ELSE 'pending' END
    WHEN last.outcome IN ('retried', 'returned') THEN 'pending'
    ELSE last.outcome
END\
"""

# the page is cut before its attempts are joined, one statement reads both
JOB_QUERY_HEAD: Final[str] = """\
WITH page AS (
    SELECT j.identifier, j.name, j.created, j.cancelled
    FROM haiway_jobs AS j
    LEFT JOIN LATERAL (
        SELECT a.started, a.deadline, a.outcome FROM haiway_job_attempts AS a
        WHERE a.job = j.identifier
        ORDER BY a.number DESC
        LIMIT 1
    ) AS last ON TRUE\
"""
JOB_QUERY_TAIL: Final[str] = """\
)
SELECT page.identifier, page.name, page.created, page.cancelled,
    a.runner AS attempt_runner, a.started AS attempt_started, a.deadline AS attempt_deadline,
    a.ended AS attempt_ended, a.outcome AS attempt_outcome, a.detail AS attempt_detail,
    a.retry AS attempt_retry
FROM page
LEFT JOIN haiway_job_attempts AS a ON a.job = page.identifier
ORDER BY page.created, page.identifier, a.number;\
"""

# the stored statuses, a job claimed is a pending one by the stored status
type _StoredStatus = Literal["pending", "failed", "finished", "cancelled"]
_STORED_STATUSES: Final[tuple[_StoredStatus, ...]] = get_args(_StoredStatus.__value__)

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


def _decode_token(token: object) -> tuple[datetime, UUID]:
    # never echoes the token: it is caller input
    try:
        if not isinstance(token, str):
            raise TypeError("not a string")

        match loads(b64decode(token, altchars=b"-_", validate=True)):
            case {"created": str() as created, "identifier": str() as identifier, **rest} if (
                not rest
            ):
                position: datetime = datetime.fromisoformat(created)
                if position.tzinfo is None:
                    raise ValueError("no time zone")

                return position, UUID(identifier)

            case _:
                raise ValueError("unexpected shape")

    except (ValueError, TypeError) as exc:
        raise ValueError("Invalid job pagination token") from exc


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
                    deadline=row.get_datetime("attempt_deadline", required=True),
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
                retry=row.get_datetime("attempt_retry", required=True),
            )

        case "returned":
            return JobAttemptReturned(ended=ended)

        case _:  # an outcome a newer version stored
            raise _unexpected("outcome", outcome)


def _summary(
    row: PostgresRow,
    attempts: Sequence[JobAttempt],
) -> JobSummary:
    cancelled: datetime | None = row.get_datetime("cancelled")
    return JobSummary(
        name=row.get_str("name", required=True),
        identifier=row.get_uuid("identifier", required=True),
        attempts=tuple(attempts),
        created=row.get_datetime("created", required=True),
        cancelled=Missing if cancelled is None else cancelled,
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
def _operation(name: str) -> Generator[None]:
    # names the operation only, never an argument or a result: a driver error keeps its
    # sqlstate, and a value which cannot be decoded is reported as a storage failure
    try:
        yield

    except PostgresException as exc:
        raise PostgresException(
            f"Job store {name} failed",
            sqlstate=exc.sqlstate,
        ) from exc

    except (ValueError, TypeError) as exc:
        raise PostgresException(f"Job store {name} read a value it cannot decode") from exc


@contextmanager
def _rejecting(name: str) -> Generator[None]:
    # the driver error is dropped with its sqlstate: its context quotes the JSON given
    try:
        yield

    except PostgresException as exc:
        if exc.sqlstate not in _REJECTING_ERROR_CODES:
            raise

        raise JobContentRejected(f"Job store {name} cannot hold the content given") from None


@contextmanager
def _decoding(name: str) -> Generator[None]:
    # a value this version does not know keeps the error which names it
    try:
        yield

    except (ValueError, TypeError) as exc:
        raise PostgresException(f"Job store {name} read a value it cannot decode") from exc


async def migrate_postgres_jobs(
    pool: PostgresConnectionPool,
    /,
    *,
    timeout: float = 300.0,
) -> None:
    """
    Install or upgrade the schema of the Postgres job store.

    Enters ``pool``, runs every migration not recorded yet under an advisory lock, each in its
    own transaction, and exits the pool. It needs no ``Postgres`` in the context and records
    nothing in the ``migrations`` table of ``execute_migrations``.

    Parameters
    ----------
    pool : PostgresConnectionPool
        The pool to migrate through. It must not be entered, nor be the pool of an open
        store.
    timeout : float, default=300.0
        Seconds any statement may wait for a lock, as PostgreSQL ``lock_timeout``.
        ``0`` disables the bound, a positive value is rounded up to whole milliseconds.

    Raises
    ------
    ValueError
        When ``timeout`` is not finite, is negative or is a ``bool``.
    PostgresException
        When a statement fails, the lock is not acquired within ``timeout``, or the pool is
        entered already. A failed migration is rolled back.
    """
    if isinstance(timeout, bool) or not isfinite(timeout) or timeout < 0:
        raise ValueError(f"Migration timeout has to be finite and not below 0: {timeout!r}")

    # whole milliseconds, a bound under one never becomes the 0 which disables it
    lock_timeout: str = f"{ceil(timeout * 1000)}ms"
    async with pool, pool.acquire_connection() as connection:
        ctx.log_info("Preparing job store migrations...")
        try:
            with _operation("migrate"):
                await connection.execute(MIGRATIONS_LOCK_TIMEOUT_STATEMENT, lock_timeout)
                await connection.execute(
                    MIGRATIONS_ADVISORY_LOCK_STATEMENT,
                    JOBS_MIGRATIONS_ADVISORY_LOCK_KEY,
                )
                await connection.execute(JOBS_MIGRATIONS_TABLE_CREATE_STATEMENT)
                recorded: Set[int] = {
                    row.get_int("version", required=True)
                    for row in await connection.fetch(JOBS_MIGRATIONS_VERSIONS_STATEMENT)
                }
                pending: Sequence[int] = [
                    version for version in sorted(JOBS_MIGRATIONS) if version not in recorded
                ]
                ctx.log_info(
                    f"...current schema version: {max(recorded, default=0)},"
                    f" migrations to apply: {len(pending)}..."
                )
                for version in pending:
                    ctx.log_info(f"...executing job store migration {version}...")
                    try:
                        async with connection.transaction():
                            await connection.execute(JOBS_MIGRATIONS[version])
                            await connection.execute(
                                JOBS_MIGRATION_COMPLETION_STATEMENT,
                                version,
                            )

                    except Exception as exc:
                        ctx.log_error(
                            f"...job store migration {version} failed...",
                            exception=exc,
                        )
                        raise

                    ctx.log_info(f"...job store migration {version} completed...")

                ctx.log_info("...job store migrations completed successfully!")

        finally:
            # best effort: the pool is closed at the end of the migration, which ends the
            # session holding both, and a failure here must not replace the failure of the
            # migration
            try:
                await connection.execute(
                    MIGRATIONS_ADVISORY_UNLOCK_STATEMENT,
                    JOBS_MIGRATIONS_ADVISORY_LOCK_KEY,
                )

            except Exception as exc:
                ctx.log_error("Failed to release job store migration lock", exception=exc)

            try:
                await connection.execute(MIGRATIONS_LOCK_TIMEOUT_RESET_STATEMENT)

            except Exception as exc:
                ctx.log_error("Failed to reset job store lock timeout", exception=exc)


@final
class _PostgresJobs:
    __slots__ = ("_pool",)

    def __init__(
        self,
        pool: PostgresConnectionPool,
        /,
    ) -> None:
        self._pool: PostgresConnectionPool = pool

    @asynccontextmanager
    async def open(self) -> AsyncGenerator[JobsStoreSession]:
        async with self._pool:
            await self._check_schema()
            yield JobsStoreSession(
                recording=self._record,
                claiming=self._claim,
                releasing=self._release,
                querying=self._query,
                fetching=self._fetch,
                cancelling=self._cancel,
            )

    async def _check_schema(self) -> None:
        recorded: int | None
        with _operation("schema check"):
            try:
                rows: Sequence[PostgresRow] = await self._run(JOBS_MIGRATIONS_LATEST_STATEMENT)
                recorded = rows[0].get_int("version") if rows else None

            except PostgresException as exc:
                if exc.sqlstate != PostgresErrorCode.undefined_table:
                    raise

                recorded = None

        if recorded is None or recorded < JOBS_LATEST_VERSION:
            message: str = (
                "Job store schema version is "
                f"{'missing' if recorded is None else recorded}, the store needs"
                f" {JOBS_LATEST_VERSION} - run migrate_postgres_jobs()"
            )
            ctx.log_error(message)
            raise PostgresException(message)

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
        identifier: UUID = uuid4()
        with _rejecting("record"), _operation("record"):
            await self._run(
                JOB_INSERT_STATEMENT,
                identifier,
                spawn.name,
                spawn.argument,
                None if spawn.origin is Missing else spawn.origin.to_json(),
            )

        return identifier

    async def _claim(
        self,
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
            async with self._pool.acquire_connection() as connection:
                created: datetime | None = None
                identifier: UUID | None = None
                while True:
                    # one transaction for each candidate: a candidate which is skipped does not
                    # keep its lock while the next ones are looked at
                    async with connection.transaction(isolation="read_committed"):
                        candidates: Sequence[PostgresRow] = await connection.fetch(
                            JOB_CLAIM_CANDIDATE_STATEMENT,
                            names,
                            created,
                            identifier,
                        )
                        if not candidates:
                            return None

                        candidate: PostgresRow = candidates[0]
                        created = candidate.get_datetime("created", required=True)
                        identifier = candidate.get_uuid("identifier", required=True)
                        if not await connection.fetch(JOB_CLAIM_LOCK_STATEMENT, identifier):
                            continue  # held by another claim or a release

                        state: PostgresRow = (
                            await connection.fetch(JOB_CLAIM_RECHECK_STATEMENT, identifier)
                        )[0]
                        if state.get_str("status") != "pending" or not state.get_bool(
                            "claimable", required=True
                        ):
                            # taken between the candidate query and the lock
                            continue

                        name: str = candidate.get_str("name", required=True)
                        await connection.execute(
                            JOB_CLAIM_ATTEMPT_STATEMENT,
                            identifier,
                            state.get_int("attempts", required=True) + 1,
                            runner,
                            limits[name],
                        )
                        return JobRequest(
                            name=name,
                            identifier=identifier,
                            content=state.get_str("argument", required=True),
                            attempt=state.get_int("tries", required=True) + 1,
                            origin=_origin(identifier, state.get_str("origin")),
                        )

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

                    await connection.execute(
                        JOB_RELEASE_STATEMENT,
                        release.runner,
                        release.identifier,
                        *arguments,
                    )

    async def _cancel(
        self,
        cancel: JobCancel,
    ) -> JobSummary | Missing:
        identifier: UUID = cancel.identifier
        with _operation("cancel"):
            await self._run(JOB_CANCEL_STATEMENT, identifier)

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
        limit: int = pagination.limit
        check_page_limit(limit)
        after: tuple[datetime, UUID] | None = (
            None if pagination.token is None else _decode_token(pagination.token)
        )
        if any(
            matching is not None and not matching for matching in (identifiers, names, statuses)
        ):
            return Paginated((), pagination=pagination.with_token(None))

        conditions: list[str] = []
        arguments: list[PostgresValue] = []
        for column, type_name, values in (
            ("j.identifier", "UUID[]", identifiers),
            ("j.name", "TEXT[]", names),
            (f"({JOB_STATUS_EXPRESSION})", "TEXT[]", statuses),
        ):
            if values is not None:
                arguments.append(sorted(set(values), key=str))
                conditions.append(f"{column} = ANY(${len(arguments)}::{type_name})")

        if after is not None:
            arguments.extend(after)
            conditions.append(
                f"(j.created, j.identifier) > (${len(arguments) - 1}::TIMESTAMPTZ,"
                f" ${len(arguments)}::UUID)"
            )

        arguments.append(limit)
        statement: str = "\n".join(
            (
                JOB_QUERY_HEAD,
                *(("    WHERE " + "\n      AND ".join(conditions),) if conditions else ()),
                "    ORDER BY j.created, j.identifier",
                f"    LIMIT ${len(arguments)}::BIGINT",
                JOB_QUERY_TAIL,
            )
        )
        with _operation("query"):
            rows: Sequence[PostgresRow] = await self._run(statement, *arguments)

        with _decoding("query"):
            summaries: Sequence[JobSummary] = _summaries(rows)

        token: str | None = None
        if len(summaries) == limit:
            token = _encode_token(summaries[-1].created, summaries[-1].identifier)

        return Paginated(summaries, pagination=pagination.with_token(token))

    async def _fetch(
        self,
        fetch: JobFetch,
    ) -> JobFetchOutcome:
        identifier: UUID = fetch.identifier
        with _operation("fetch"):
            rows: Sequence[PostgresRow] = await self._run(JOB_RESULT_STATEMENT, identifier)

        if not rows:
            return Missing

        with _decoding("fetch"):
            return _outcome(identifier, rows[0])


def PostgresJobStore(
    pool: PostgresConnectionPool,
    /,
) -> JobsStore:
    """
    Create a job store keeping jobs in PostgreSQL, shared by every runtime using the database.

    Every runtime using one database is a worker of one shared work queue: any open runtime
    claims any pending job of a name it runs, so registered names have to be unique per
    database. Jobs survive a restart of the process. Every time stored or compared - creation,
    claim, deadline, end and retry - is read from the clock of the database server.
    Arguments and results are kept as JSON text in ``JSONB``, which normalizes it, and returned
    as an equivalent JSON text, never decoded. Rows are never deleted by the store: how long settled
    jobs are kept is up to the deployment, for
    example a scheduled ``DELETE`` of the old ones.

    The store owns ``pool``: opening the store enters it and the session's exit exits it. It has
    to be used by nothing else: neither entered by the caller, nor shared with job bodies. The
    store never uses a connection found in the context. Create the pool with
    ``connection_reset="minimal"``: no operation of the store leaves session state, so the reset
    query of each release is a round trip spent for nothing. Use one store for each runtime.
    Install the schema first with ``migrate_postgres_jobs``; opening the store checks its
    version.

    The ``statuses`` filter of ``query`` is evaluated by the clock of the database server,
    while ``JobSummary.status`` is derived by the local clock, so a row listed as claimed can
    report pending.

    A claim looks up the oldest claimable job of each name and locks the oldest of them with
    ``FOR UPDATE SKIP LOCKED``, so concurrent claims, of one runtime or of many, never hand out
    one job twice. A claim gives the attempt the deadline of the time limit of its name. A
    release ends the last attempt as finished, failed, retried or returned, with the failure
    detail of the middle two. A retried attempt sets the time of its retry, and the job is
    claimable again once it came. A returned attempt leaves the job claimable at once and is
    not counted in the ``attempt`` of the next request. The status listed is derived from the
    last attempt, ``"claimed"`` and
    ``"pending"`` after a deadline included by the clock of the database, and ``"cancelled"``
    for a cancelled job. A cancellation sets the stored status of a pending job to
    ``'cancelled'`` and records its time in one statement, so claims and releases, which take
    pending jobs only, leave it alone. A store opens a schema of a higher version than its
    own. PostgreSQL 16 is the minimum verified version.

    Schema version 2 works with runtimes of version 1 until the first cancellation. Upgrade in
    this order: migrate the schema, roll out every runtime, and only then call ``Jobs.cancel``.
    A runtime of version 1 meeting a cancelled job fails ``Job.result`` and ``Jobs.handle``
    with ``PostgresException`` naming the status it does not know, and lists the job through
    ``Jobs.query`` as pending or claimed, silently.

    A row holding a status or an attempt outcome which a newer version wrote and this one does
    not know raises ``PostgresException`` naming the value when it is read.

    Parameters
    ----------
    pool : PostgresConnectionPool
        The pool of the store.

    Returns
    -------
    JobsStore
        A store whose opening enters the pool and checks the schema version.

    Raises
    ------
    ValueError
        From the operations of its session: for a time limit which is not finite, above 0 and
        at most ``MAXIMUM_TIME_LIMIT`` (365 days) in ``claim``, for a retry delay which is not
        finite, at least 0 and at most ``MAXIMUM_TIME_LIMIT`` in ``release``, and for a limit
        outside 1 to 1000 or a malformed pagination token in ``query``.
    JobContentRejected
        From ``record`` and ``release`` when ``JSONB`` cannot hold the JSON text given, for
        example an escaped ``\\u0000`` or an escaped lone surrogate, text which is not JSON, or
        a value over the size limits of ``JSONB``. Its message never holds the content.
    PostgresException
        From opening when the pool cannot be created, is entered already, or the schema is
        missing or older than the store's, from every operation when a statement fails or no
        connection is acquired in time, and from a value of a column this version does not
        know.
    """
    return JobsStore(opening=_PostgresJobs(pool).open)
