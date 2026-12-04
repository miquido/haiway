from base64 import b64decode, urlsafe_b64encode
from collections.abc import AsyncGenerator, Collection, Generator, Mapping, Sequence, Set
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
    JOB_CANCELLED_DETAIL,
    JobAttempt,
    JobAttemptEnd,
    JobAttemptFailed,
    JobAttemptFinished,
    JobAttemptRetried,
    JobError,
    JobRequest,
    JobResult,
    JobRetry,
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
    -- only the filter of the claim index: 'pending' until a release finishes or fails the job
    -- or it is cancelled, the status listed is derived from the cancellation and the last attempt
    status TEXT NOT NULL CHECK (status IN ('pending', 'failed', 'finished', 'cancelled')),
    result JSONB,
    created TIMESTAMPTZ NOT NULL,
    cancelled TIMESTAMPTZ,
    CHECK ((status = 'finished') = (result IS NOT NULL)),
    CHECK ((status = 'cancelled') = (cancelled IS NOT NULL))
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
    outcome TEXT CHECK (outcome IN ('finished', 'failed', 'retried')),
    detail TEXT,
    retry TIMESTAMPTZ,
    PRIMARY KEY (job, number),
    CHECK ((ended IS NULL) = (outcome IS NULL)),
    CHECK ((retry IS NOT NULL) = (outcome IS NOT DISTINCT FROM 'retried')),
    CHECK (detail IS NULL OR COALESCE(outcome IN ('failed', 'retried'), FALSE)),
    CHECK (retry >= ended)
);\
"""

# every schema version by number, the latest one is the highest
JOBS_MIGRATIONS: Final[Mapping[int, str]] = {1: JOBS_SCHEMA_VERSION_1}
JOBS_LATEST_VERSION: Final[int] = max(JOBS_MIGRATIONS)

# the database clock is the only clock: every time is a statement time of the server
# $1 identifier, $2 name, $3 argument, $4 origin, NULL for none
JOB_INSERT_STATEMENT: Final[str] = """\
INSERT INTO haiway_jobs (identifier, name, argument, origin, status, created)
VALUES ($1::UUID, $2::TEXT, $3::JSONB, $4::JSONB, 'pending', statement_timestamp());\
"""

# the oldest claimable pending job of any of the names after the keyset: one with no attempt,
# whose last attempt is open and expired, or whose last attempt gave it back and its retry came.
# The oldest of each name is looked up on its own, each by an ordered scan of the claim index.
# Nothing is locked yet. $1 names, $2 created and $3 identifier of the last candidate looked at,
# NULL for none
JOB_CLAIM_CANDIDATE_STATEMENT: Final[str] = """\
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
      AND COALESCE(
          (
              SELECT CASE
                  WHEN a.outcome = 'retried' THEN a.retry <= statement_timestamp()
                  WHEN a.ended IS NULL THEN a.deadline <= statement_timestamp()
                  ELSE FALSE
              END
              FROM haiway_job_attempts AS a
              WHERE a.job = j.identifier
              ORDER BY a.number DESC
              LIMIT 1
          ),
          TRUE
      )
    ORDER BY j.created, j.identifier
    LIMIT 1
) AS c
ORDER BY c.created, c.identifier
LIMIT 1;\
"""

# locks a candidate unless another claim or release holds it. $1 identifier
JOB_CLAIM_LOCK_STATEMENT: Final[str] = """\
SELECT identifier FROM haiway_jobs
WHERE identifier = $1::UUID
FOR UPDATE SKIP LOCKED;\
"""

# the state of a locked candidate as of a new statement: the claim which made it a candidate
# may have been overtaken by a commit it did not see. $1 identifier
JOB_CLAIM_RECHECK_STATEMENT: Final[str] = """\
SELECT j.status, j.argument::TEXT AS argument, j.origin::TEXT AS origin,
    (SELECT count(*) FROM haiway_job_attempts AS a WHERE a.job = j.identifier) AS attempts,
    COALESCE(
        (
            SELECT CASE
                WHEN a.outcome = 'retried' THEN a.retry <= statement_timestamp()
                WHEN a.ended IS NULL THEN a.deadline <= statement_timestamp()
                ELSE FALSE
            END
            FROM haiway_job_attempts AS a
            WHERE a.job = j.identifier
            ORDER BY a.number DESC
            LIMIT 1
        ),
        TRUE
    ) AS claimable
FROM haiway_jobs AS j
WHERE j.identifier = $1::UUID;\
"""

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
# which follows reads what the claim committed. A cancelled job is locked as well, for its
# attempt to be ended
JOB_RELEASE_LOCK_STATEMENT: Final[str] = """\
SELECT status FROM haiway_jobs
WHERE identifier = $1::UUID AND status IN ('pending', 'cancelled')
FOR UPDATE;\
"""

# $1 runner, $2 identifier, $3 outcome, $4 detail, $5 delay seconds, $6 result. Ends the last
# attempt, only while it is the runner's and has no end, and settles the job when the outcome is
# not a retry: the retry time is the end time plus the delay. The job of a cancelled one is left
# as it is, since it is not pending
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
SET status = CASE WHEN $3::TEXT = 'retried' THEN 'pending' ELSE $3::TEXT END,
    result = $6::JSONB
FROM attempt
WHERE j.identifier = attempt.job
  AND j.status = 'pending';\
"""

# $1 identifier. Cancels the job while it is pending - the row lock a claim or a release holds
# is waited for, and the claim and release which follow find the job not pending. Selects
# whether the job is held by the snapshot of the statement, whatever the update did
JOB_CANCEL_STATEMENT: Final[str] = """\
WITH cancelling AS (
    UPDATE haiway_jobs
    SET status = 'cancelled',
        cancelled = statement_timestamp()
    WHERE identifier = $1::UUID AND status = 'pending'
    RETURNING identifier
)
SELECT EXISTS (SELECT 1 FROM haiway_jobs WHERE identifier = $1::UUID) AS held;\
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
    WHEN j.cancelled IS NOT NULL THEN 'cancelled'
    WHEN last.started IS NULL THEN 'pending'
    WHEN last.outcome IS NULL THEN
        CASE WHEN last.deadline > statement_timestamp() THEN 'claimed' ELSE 'pending' END
    WHEN last.outcome = 'retried' THEN 'pending'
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
) -> JobResult | JobError | Missing:
    name: str = row.get_str("name", required=True)
    match _stored_status(row):
        case "pending":
            return Missing

        case "finished":
            return JobResult(
                name=name,
                identifier=identifier,
                content=row.get_str("result", required=True),
            )

        case "failed":
            detail: str | None = row.get_str("detail")
            return JobError(
                name=name,
                identifier=identifier,
                detail=Missing if detail is None else detail,
            )

        case "cancelled":  # not the detail of an attempt which ended before
            return JobError(
                name=name,
                identifier=identifier,
                detail=JOB_CANCELLED_DETAIL,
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


def _keep(identifier: UUID) -> None:
    # rows are never deleted by the store, so no handle has anything to keep
    pass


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
                retaining=_keep,
                forgetting=_keep,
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
        name: str,
        argument: str,
        origin: ObservabilityLink | Missing,
    ) -> UUID:
        identifier: UUID = uuid4()
        with _operation("record"):
            await self._run(
                JOB_INSERT_STATEMENT,
                identifier,
                name,
                argument,
                None if origin is Missing else origin.to_json(),
            )

        return identifier

    async def _claim(
        self,
        runner: UUID,
        limits: Mapping[str, float],
    ) -> JobRequest | None:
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
                        attempt: int = state.get_int("attempts", required=True) + 1
                        await connection.execute(
                            JOB_CLAIM_ATTEMPT_STATEMENT,
                            identifier,
                            attempt,
                            runner,
                            limits[name],
                        )
                        return JobRequest(
                            name=name,
                            identifier=identifier,
                            content=state.get_str("argument", required=True),
                            attempt=attempt,
                            origin=_origin(identifier, state.get_str("origin")),
                        )

    async def _release(
        self,
        runner: UUID,
        result: JobResult | JobError | JobRetry,
    ) -> None:
        arguments: tuple[PostgresValue, ...]
        match result:
            case JobResult(content=content):
                arguments = ("finished", None, None, content)

            case JobError(detail=detail):
                arguments = ("failed", None if detail is Missing else detail, None, None)

            case JobRetry(delay=delay, detail=detail):
                check_retry_delay(delay)
                arguments = ("retried", None if detail is Missing else detail, delay, None)

        with _operation("release"):
            connection: PostgresConnection
            async with self._pool.acquire_connection() as connection:
                async with connection.transaction(isolation="read_committed"):
                    locked: Sequence[PostgresRow] = await connection.fetch(
                        JOB_RELEASE_LOCK_STATEMENT, result.identifier
                    )
                    if not locked:
                        return

                    if locked[0].get_str("status") == "cancelled":
                        if not isinstance(result, JobError):
                            return  # nothing but the end of its attempt changes

                        arguments = ("failed", JOB_CANCELLED_DETAIL, None, None)

                    await connection.execute(
                        JOB_RELEASE_STATEMENT,
                        runner,
                        result.identifier,
                        *arguments,
                    )

    async def _cancel(
        self,
        identifier: UUID,
    ) -> bool:
        with _operation("cancel"):
            rows: Sequence[PostgresRow] = await self._run(JOB_CANCEL_STATEMENT, identifier)

        return rows[0].get_bool("held", required=True)

    async def _query(
        self,
        identifiers: Set[UUID] | None,
        names: Collection[str] | None,
        statuses: Collection[JobStatus] | None,
        pagination: Pagination,
    ) -> Paginated[JobSummary]:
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
        identifier: UUID,
    ) -> JobResult | JobError | Missing:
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
    as an equivalent JSON text, never decoded. Rows are never deleted by the store: retaining and
    forgetting a handle do nothing, how long settled jobs are kept is up to the deployment, for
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
    release ends the last attempt as finished, failed or retried, with the failure detail of
    the last two. A retried attempt sets the time of its retry, and the job is claimable
    again once it came. A cancellation of a job which is not settled records its time, and
    the job is never claimed again: a release of it only ends the attempt running as failed
    with ``"CancelledError"``, when it is a ``JobError`` of the runner of that attempt. The
    status listed is derived from the cancellation and the last attempt, ``"claimed"`` and
    ``"pending"`` after a deadline included by the clock of the database. Later schema
    versions are additive and compatible with stores of earlier versions: a store opens a
    schema of a higher version than its own. PostgreSQL 16 is the minimum verified version.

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
        From the operations of its session: for a time limit which is not finite and above 0
        in ``claim``, for a retry delay which is not finite and at least 0 in ``release``, and
        for a limit outside 1 to 1000 or a malformed pagination token in
        ``query``.
    PostgresException
        From opening when the pool cannot be created, is entered already, or the schema is
        missing or older than the store's, from every operation when a statement fails or no
        connection is acquired in time, and from a value of a column this version does not
        know.
    """
    return JobsStore(opening=_PostgresJobs(pool).open)
