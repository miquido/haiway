import json
from asyncio import Semaphore
from collections.abc import AsyncGenerator, Generator, Iterable, Mapping, Sequence, Set
from contextlib import AbstractAsyncContextManager, asynccontextmanager, contextmanager
from datetime import datetime
from functools import partial
from re import sub
from typing import Any, Final, Literal, Never, cast, final
from uuid import UUID

from haiway.attributes import State
from haiway.context import ctx
from haiway.context.managed.listing import (
    TaskFilter,
    TaskKeyset,
    TasksFinished,
    TaskStatusFilter,
    TaskSummary,
    TaskSummaryFinished,
    TaskSummaryUnfinished,
    TasksUnfinished,
    TaskTimeBefore,
    TaskTimeBetween,
    TaskTimeFrom,
    TaskTimeRange,
)
from haiway.context.managed.outcomes import exception_type_name
from haiway.context.managed.registration import RegisteredTask, registered_tasks_by_name
from haiway.context.managed.store import TaskStoreSession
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
    LeaseState,
    LeaseTimings,
    NewTask,
    StoredAttemptFailure,
    StoredCancelled,
    StoredCompleted,
    StoredFailed,
    StoredFailure,
    StoredFinished,
    StoredInterrupted,
    StoredPreparationFailed,
    StoredQueued,
    StoredRaised,
    StoredRetryPending,
    StoredRunning,
    StoredStatus,
    StoredTask,
    StoredTimeLimit,
    StoredUnsupported,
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

__all__ = ("PostgresTaskStore",)

TASKS_MIGRATIONS_ADVISORY_LOCK_KEY: Final[int] = 1264456024

TASKS_MIGRATIONS_TABLE_CREATE_STATEMENT: Final[str] = """\
CREATE TABLE IF NOT EXISTS haiway_managed_tasks_migrations (
    version INTEGER PRIMARY KEY CHECK (version >= 0),
    executed_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp()
);\
"""
TASKS_MIGRATIONS_VERSIONS_STATEMENT: Final[str] = """\
SELECT version FROM haiway_managed_tasks_migrations ORDER BY version;\
"""
TASKS_MIGRATIONS_LATEST_STATEMENT: Final[str] = """\
SELECT max(version) AS version FROM haiway_managed_tasks_migrations;\
"""
TASKS_MIGRATION_COMPLETION_STATEMENT: Final[str] = """\
INSERT INTO haiway_managed_tasks_migrations (version) VALUES ($1::INTEGER);\
"""

# the version table is created by `migrate` itself, before any of these run
TASKS_SCHEMA_VERSION_1: Final[str] = """\
CREATE TABLE haiway_managed_tasks (
    id UUID PRIMARY KEY,
    name TEXT NOT NULL CHECK (name <> ''),
    argument JSONB NOT NULL CHECK (jsonb_typeof(argument) = 'object'),
    time_limit DOUBLE PRECISION CHECK (time_limit > 0 AND time_limit < 'Infinity'),
    origin JSONB CHECK (jsonb_typeof(origin) = 'object'),
    attempts INTEGER NOT NULL DEFAULT 0 CHECK (attempts >= 0),
    status TEXT NOT NULL CHECK (status IN ('queued', 'running', 'retry_pending', 'finished')),
    due_at TIMESTAMPTZ,
    lease_owner UUID,
    lease_expires_at TIMESTAMPTZ,
    started_at TIMESTAMPTZ,
    cancel_requested_at TIMESTAMPTZ,
    outcome TEXT CHECK (outcome IN ('completed', 'failed', 'cancelled')),
    result JSONB,
    created_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    finished_at TIMESTAMPTZ,
    CHECK ((status = 'finished') = (due_at IS NULL)),
    CHECK ((status = 'running') = (lease_owner IS NOT NULL)),
    CHECK ((status = 'running') = (lease_expires_at IS NOT NULL)),
    CHECK ((status = 'running') = (started_at IS NOT NULL)),
    CHECK (cancel_requested_at IS NULL OR status = 'running'),
    CHECK ((status = 'finished') = (outcome IS NOT NULL)),
    CHECK ((status = 'finished') = (finished_at IS NOT NULL)),
    CHECK ((outcome IS NOT DISTINCT FROM 'completed') = (result IS NOT NULL))
);

CREATE INDEX haiway_managed_tasks_open ON haiway_managed_tasks (name, due_at, created_at)
    WHERE status IN ('queued', 'retry_pending');

CREATE INDEX haiway_managed_tasks_leases ON haiway_managed_tasks (lease_expires_at)
    WHERE status = 'running';

CREATE INDEX haiway_managed_tasks_created ON haiway_managed_tasks (created_at, id);

CREATE INDEX haiway_managed_tasks_names ON haiway_managed_tasks (name, created_at, id);

CREATE INDEX haiway_managed_tasks_unfinished ON haiway_managed_tasks (created_at, id)
    WHERE status <> 'finished';

CREATE INDEX haiway_managed_tasks_finished ON haiway_managed_tasks (finished_at)
    WHERE status = 'finished';

CREATE TABLE haiway_managed_task_attempts (
    task_id UUID NOT NULL REFERENCES haiway_managed_tasks (id) ON DELETE CASCADE,
    number INTEGER NOT NULL CHECK (number >= 1),
    started_at TIMESTAMPTZ NOT NULL,
    ended_at TIMESTAMPTZ NOT NULL CHECK (ended_at >= started_at),
    result TEXT NOT NULL CHECK (result IN ('completed', 'failed', 'cancelled')),
    failure_kind TEXT
        CHECK (
            failure_kind IN ('raised', 'preparation', 'time_limit', 'interrupted', 'unsupported')
        ),
    exception_type TEXT,
    time_limit DOUBLE PRECISION,
    PRIMARY KEY (task_id, number),
    CHECK ((result = 'failed') = (failure_kind IS NOT NULL)),
    CHECK (((failure_kind IN ('raised', 'preparation')) IS TRUE) = (exception_type IS NOT NULL)),
    CHECK (((failure_kind = 'time_limit') IS TRUE) = (time_limit IS NOT NULL))
);\
"""

# every schema version by number, the latest one is the highest
TASKS_MIGRATIONS: Final[Mapping[int, str]] = {1: TASKS_SCHEMA_VERSION_1}
TASKS_LATEST_VERSION: Final[int] = max(TASKS_MIGRATIONS)


_INTERVAL: Final[str] = "make_interval(secs => $@parameter::DOUBLE PRECISION)"


def _sql(template: str) -> str:
    # expands `@interval(n)`, the duration in seconds given as the numbered parameter
    return sub(
        r"@interval\((\d+)\)",
        lambda match: _INTERVAL.replace("@parameter", match.group(1)),
        template,
    )


# $1 id, $2 name, $3 argument, $4 time limit, $5 origin
TASK_INSERT_STATEMENT: Final[str] = """\
INSERT INTO haiway_managed_tasks (
    id, name, argument, time_limit, origin, status, due_at, created_at
)
VALUES (
    $1::UUID, $2::TEXT, $3::JSONB, $4::DOUBLE PRECISION, $5::JSONB,
    'queued', statement_timestamp(), statement_timestamp()
);\
"""

# one connection is reserved for the renewals, which no other operation may delay
_MINIMUM_CONNECTIONS: Final[int] = 2

# the most a statement takes of the interrupted attempts, the ones expired the longest first, or
# of the unsupported tasks, the ones due the longest first
TASKS_BATCH_LIMIT: Final[int] = 100

# $1 names, $2 limit (NULL: all), $3 runner, $4 lease seconds, $5 limit of expired
TASK_CLAIM_STATEMENT: Final[str] = _sql("""\
WITH due AS (
    SELECT d.id
    FROM unnest($1::TEXT[]) AS n(name)
    CROSS JOIN LATERAL (
        SELECT id, due_at, created_at FROM haiway_managed_tasks
        WHERE status IN ('queued', 'retry_pending')
          AND due_at <= statement_timestamp()
          AND name = n.name
        ORDER BY due_at, created_at
        LIMIT $2::BIGINT
        FOR UPDATE SKIP LOCKED
    ) AS d
    ORDER BY d.due_at, d.created_at
    LIMIT $2::BIGINT
),
expired AS (
    SELECT id FROM haiway_managed_tasks
    WHERE status = 'running'
      AND lease_expires_at < statement_timestamp()
      AND name = ANY($1::TEXT[])
    ORDER BY lease_expires_at
    LIMIT $5::BIGINT
    FOR UPDATE SKIP LOCKED
),
claimed AS (
    SELECT id, 'attempt' AS claim FROM due
    UNION
    SELECT id, 'interrupted' FROM expired
)
UPDATE haiway_managed_tasks AS t
SET status = 'running',
    lease_owner = $3::UUID,
    lease_expires_at = statement_timestamp() + @interval(4),
    started_at = CASE
        WHEN claimed.claim = 'attempt' THEN statement_timestamp() ELSE t.started_at
    END,
    cancel_requested_at = CASE
        WHEN claimed.claim = 'attempt' THEN NULL ELSE t.cancel_requested_at
    END
FROM claimed
WHERE t.id = claimed.id
RETURNING claimed.claim, t.id, t.name, t.argument::TEXT AS argument, t.time_limit,
    t.origin::TEXT AS origin,
    t.cancel_requested_at IS NOT NULL AS cancel_requested,
    t.attempts + 1 AS attempt;\
""")

# $1 runner, $2 identifiers, $3 lease seconds
TASK_RENEW_STATEMENT: Final[str] = _sql("""\
UPDATE haiway_managed_tasks
SET lease_expires_at = statement_timestamp() + @interval(3)
WHERE status = 'running'
  AND lease_owner = $1::UUID
  AND id = ANY($2::UUID[])
RETURNING id, cancel_requested_at IS NOT NULL AS cancel_requested;\
""")

# $1 runner, $2 identifier, $3 attempt, $4 end ('completed', 'retried', 'failed', 'cancelled'),
# $5 result JSON, $6 retry delay seconds, $7 failure kind, $8 exception type, $9 failure time limit
TASK_RECORD_STATEMENT: Final[str] = _sql("""\
WITH held AS (
    SELECT id, started_at, cancel_requested_at, attempts FROM haiway_managed_tasks
    WHERE id = $2::UUID
      AND status = 'running'
      AND lease_owner = $1::UUID
      AND attempts + 1 = $3::BIGINT
    FOR UPDATE
),
updated AS (
    UPDATE haiway_managed_tasks AS t
    SET status = CASE
            WHEN held.cancel_requested_at IS NULL AND $4::TEXT = 'retried' THEN 'retry_pending'
            ELSE 'finished'
        END,
        due_at = CASE
            WHEN held.cancel_requested_at IS NULL AND $4::TEXT = 'retried'
                THEN statement_timestamp() + @interval(6)
            ELSE NULL
        END,
        attempts = held.attempts + 1,
        lease_owner = NULL,
        lease_expires_at = NULL,
        started_at = NULL,
        cancel_requested_at = NULL,
        outcome = CASE
            WHEN held.cancel_requested_at IS NOT NULL THEN 'cancelled'
            WHEN $4::TEXT = 'retried' THEN NULL
            ELSE $4::TEXT
        END,
        result = CASE
            WHEN held.cancel_requested_at IS NULL AND $4::TEXT = 'completed' THEN $5::JSONB
            ELSE NULL
        END,
        finished_at = CASE
            WHEN held.cancel_requested_at IS NULL AND $4::TEXT = 'retried' THEN NULL
            ELSE statement_timestamp()
        END
    FROM held
    WHERE t.id = held.id
    RETURNING t.status, t.outcome, t.result::TEXT AS result, t.finished_at
),
attempt AS (
    INSERT INTO haiway_managed_task_attempts (
        task_id, number, started_at, ended_at, result, failure_kind, exception_type, time_limit
    )
    SELECT held.id,
        held.attempts + 1,
        held.started_at,
        greatest(statement_timestamp(), held.started_at),
        CASE
            WHEN held.cancel_requested_at IS NOT NULL THEN 'cancelled'
            WHEN $4::TEXT IN ('retried', 'failed') THEN 'failed'
            ELSE $4::TEXT
        END,
        CASE
            WHEN held.cancel_requested_at IS NULL AND $4::TEXT IN ('retried', 'failed')
                THEN $7::TEXT
            ELSE NULL
        END,
        CASE
            WHEN held.cancel_requested_at IS NULL AND $4::TEXT IN ('retried', 'failed')
                THEN $8::TEXT
            ELSE NULL
        END,
        CASE
            WHEN held.cancel_requested_at IS NULL AND $4::TEXT IN ('retried', 'failed')
                THEN $9::DOUBLE PRECISION
            ELSE NULL
        END
    FROM held
)
SELECT status, outcome, result, finished_at FROM updated;\
""")

# $1 runner, $2 identifiers, $3 attempts, $4 exception types, one of each for every row, each
# row fenced by its own attempt. Ends the attempts as the record statement does for a failure of
# kind 'preparation'
TASK_FAIL_REJECTED_STATEMENT: Final[str] = _sql("""\
WITH rejected AS (
    SELECT r.id, r.attempt, r.exception_type
    FROM unnest($2::UUID[], $3::BIGINT[], $4::TEXT[]) AS r(id, attempt, exception_type)
),
held AS (
    SELECT t.id, t.started_at, t.cancel_requested_at, t.attempts, rejected.exception_type
    FROM haiway_managed_tasks AS t
    JOIN rejected ON rejected.id = t.id
    WHERE t.status = 'running'
      AND t.lease_owner = $1::UUID
      AND t.attempts + 1 = rejected.attempt
    ORDER BY t.id
    FOR UPDATE OF t
),
updated AS (
    UPDATE haiway_managed_tasks AS t
    SET status = 'finished',
        due_at = NULL,
        attempts = held.attempts + 1,
        lease_owner = NULL,
        lease_expires_at = NULL,
        started_at = NULL,
        cancel_requested_at = NULL,
        outcome = CASE WHEN held.cancel_requested_at IS NOT NULL THEN 'cancelled' ELSE 'failed' END,
        result = NULL,
        finished_at = statement_timestamp()
    FROM held
    WHERE t.id = held.id
    RETURNING t.id
),
attempt AS (
    INSERT INTO haiway_managed_task_attempts (
        task_id, number, started_at, ended_at, result, failure_kind, exception_type
    )
    SELECT held.id,
        held.attempts + 1,
        held.started_at,
        greatest(statement_timestamp(), held.started_at),
        CASE WHEN held.cancel_requested_at IS NOT NULL THEN 'cancelled' ELSE 'failed' END,
        CASE WHEN held.cancel_requested_at IS NULL THEN 'preparation' END,
        CASE WHEN held.cancel_requested_at IS NULL THEN held.exception_type END
    FROM held
)
SELECT id FROM updated;\
""")

# $1 runner, $2 identifier, $3 attempt
TASK_RELEASE_STATEMENT: Final[str] = _sql("""\
UPDATE haiway_managed_tasks
SET status = CASE WHEN cancel_requested_at IS NOT NULL THEN 'finished' ELSE 'queued' END,
    due_at = CASE WHEN cancel_requested_at IS NOT NULL THEN NULL ELSE statement_timestamp() END,
    lease_owner = NULL,
    lease_expires_at = NULL,
    started_at = NULL,
    cancel_requested_at = NULL,
    outcome = CASE WHEN cancel_requested_at IS NOT NULL THEN 'cancelled' ELSE NULL END,
    finished_at = CASE WHEN cancel_requested_at IS NOT NULL THEN statement_timestamp() ELSE NULL END
WHERE id = $2::UUID
  AND status = 'running'
  AND lease_owner = $1::UUID
  AND attempts + 1 = $3::BIGINT
RETURNING status, outcome, finished_at;\
""")

# $1 identifier
TASK_CANCEL_STATEMENT: Final[str] = """\
WITH target AS (
    SELECT id, status FROM haiway_managed_tasks WHERE id = $1::UUID FOR UPDATE
),
updated AS (
    UPDATE haiway_managed_tasks AS t
    SET status = CASE
            WHEN t.status IN ('queued', 'retry_pending') THEN 'finished' ELSE t.status
        END,
        due_at = CASE WHEN t.status IN ('queued', 'retry_pending') THEN NULL ELSE t.due_at END,
        outcome = CASE
            WHEN t.status IN ('queued', 'retry_pending') THEN 'cancelled' ELSE t.outcome
        END,
        finished_at = CASE
            WHEN t.status IN ('queued', 'retry_pending') THEN statement_timestamp()
            ELSE t.finished_at
        END,
        cancel_requested_at = CASE
            WHEN t.status = 'running' THEN COALESCE(t.cancel_requested_at, statement_timestamp())
            ELSE t.cancel_requested_at
        END
    FROM target
    WHERE t.id = target.id AND t.status <> 'finished'
    RETURNING t.id, t.finished_at
)
SELECT CASE
    WHEN target.status IN ('queued', 'retry_pending') THEN 'cancelled'
    WHEN target.status = 'running' THEN 'pending'
    ELSE 'finished'
END AS cancellation, updated.finished_at
FROM target
LEFT JOIN updated ON updated.id = target.id;\
"""

# $1 identifiers
TASK_READ_STATEMENT: Final[str] = """\
SELECT t.id, t.name, t.argument::TEXT AS argument, t.time_limit,
    t.origin::TEXT AS origin, t.status, t.outcome, t.finished_at,
    t.cancel_requested_at IS NOT NULL AS cancel_requested, t.result::TEXT AS result,
    a.number AS attempt_number, a.result AS attempt_result, a.failure_kind,
    a.exception_type, a.time_limit AS attempt_time_limit
FROM haiway_managed_tasks AS t
LEFT JOIN haiway_managed_task_attempts AS a ON a.task_id = t.id
WHERE t.id = ANY($1::UUID[])
ORDER BY t.id, a.number;\
"""

# $1 names, always an array, never NULL, $2 limit
TASK_FAIL_UNSUPPORTED_STATEMENT: Final[str] = _sql("""\
WITH unsupported AS (
    SELECT id, attempts FROM haiway_managed_tasks
    WHERE status IN ('queued', 'retry_pending')
      AND due_at <= statement_timestamp()
      AND NOT (name = ANY($1::TEXT[]))
    ORDER BY due_at
    LIMIT $2::BIGINT
    FOR UPDATE SKIP LOCKED
),
failed AS (
    UPDATE haiway_managed_tasks AS t
    SET status = 'finished',
        due_at = NULL,
        attempts = t.attempts + 1,
        outcome = 'failed',
        finished_at = statement_timestamp()
    FROM unsupported
    WHERE t.id = unsupported.id
    RETURNING t.id, t.name
),
attempt AS (
    INSERT INTO haiway_managed_task_attempts (
        task_id, number, started_at, ended_at, result, failure_kind
    )
    SELECT u.id,
        u.attempts + 1,
        statement_timestamp(), statement_timestamp(), 'failed', 'unsupported'
    FROM unsupported AS u
)
SELECT id, name FROM failed;\
""")

# the listing statement is built from these fragments and the given filter parts only
TASK_QUERY_SELECT: Final[str] = """\
SELECT t.id, t.name, t.status, t.outcome, t.created_at, t.finished_at,
    t.attempts
FROM haiway_managed_tasks AS t\
"""
TASK_QUERY_ORDER: Final[str] = "ORDER BY t.created_at, t.id"


class _Query:
    # the statement text and its parameters, numbered as they are added
    __slots__ = (
        "arguments",
        "conditions",
    )

    def __init__(self) -> None:
        self.conditions: list[str] = []
        self.arguments: list[PostgresValue] = []

    def bind(
        self,
        value: PostgresValue,
        type_name: str,
    ) -> str:
        self.arguments.append(value)
        return "$" + str(len(self.arguments)) + "::" + type_name

    def require(
        self,
        column: str,
        operator: Literal["=", ">=", "<"],
        value: PostgresValue,
        type_name: str,
    ) -> None:
        self.conditions.append(column + " " + operator + " " + self.bind(value, type_name))

    def require_any(
        self,
        column: str,
        values: Sequence[str],
    ) -> None:
        self.conditions.append(column + " = ANY(" + self.bind(list(values), "TEXT[]") + ")")


def _require_time_range(
    query: _Query,
    column: str,
    bounds: TaskTimeRange,
) -> None:
    match bounds:
        case TaskTimeFrom(start=start):
            query.require(column, ">=", start, "TIMESTAMPTZ")

        case TaskTimeBefore(end=end):
            query.require(column, "<", end, "TIMESTAMPTZ")

        case TaskTimeBetween(start=start, end=end):
            query.require(column, ">=", start, "TIMESTAMPTZ")
            query.require(column, "<", end, "TIMESTAMPTZ")


def _require_status(
    query: _Query,
    matching: TaskStatusFilter,
) -> None:
    match matching:
        case TasksUnfinished(statuses=statuses):
            # the literal condition lets the planner prove the partial index of the unfinished
            # tasks applies, which it cannot from the bound statuses of a generic plan
            query.conditions.append("t.status <> 'finished'")
            query.require_any("t.status", sorted(statuses))

        case TasksFinished(outcomes=outcomes, finished=finished):
            query.conditions.append("t.status = 'finished'")
            query.require_any("t.outcome", sorted(outcomes))
            if finished is not None:
                _require_time_range(query, "t.finished_at", finished)


def _query_statement(
    matching: TaskFilter,
    after: TaskKeyset | None,
    limit: int,
) -> tuple[str, Sequence[PostgresValue]]:
    query = _Query()
    if matching.names is not None:
        if len(matching.names) == 1:
            (name,) = matching.names
            query.require("t.name", "=", name, "TEXT")

        else:
            query.require_any("t.name", sorted(matching.names))

    if matching.status is not None:
        _require_status(query, matching.status)

    if matching.created is not None:
        _require_time_range(query, "t.created_at", matching.created)

    if after is not None:
        created: str = query.bind(after.created, "TIMESTAMPTZ")
        identifier: str = query.bind(after.identifier, "UUID")
        query.conditions.append("(t.created_at, t.id) > (" + created + ", " + identifier + ")")

    parts: list[str] = [TASK_QUERY_SELECT]
    if query.conditions:
        parts.append("WHERE " + "\n  AND ".join(query.conditions))

    parts.append(TASK_QUERY_ORDER)
    parts.append("LIMIT " + query.bind(limit, "BIGINT") + ";")
    return "\n".join(parts), query.arguments


def _unexpected(
    what: str,
    value: object,
) -> PostgresException:
    # the value is a column of the task tables, never an argument or a result
    return PostgresException(f"Unexpected {what} in the stored tasks: {value!r}")


def _failure(
    kind: str | None,
    exception_type: str | None,
    time_limit: float | None,
) -> StoredFailure:
    match kind:
        case "raised" if exception_type is not None:
            return StoredRaised(exception_type=exception_type)

        case "preparation" if exception_type is not None:
            return StoredPreparationFailed(exception_type=exception_type)

        case "time_limit" if time_limit is not None:
            return StoredTimeLimit(time_limit=time_limit)

        case "interrupted":
            return StoredInterrupted()

        case "unsupported":
            return StoredUnsupported()

        case _:
            raise _unexpected("failure kind", kind)


def _attempt_failure(
    failure: StoredAttemptFailure,
) -> tuple[str, str | None, float | None]:
    match failure:
        case StoredRaised(kind=kind, exception_type=exception_type):
            return kind, exception_type, None

        case StoredPreparationFailed(kind=kind, exception_type=exception_type):
            return kind, exception_type, None

        case StoredTimeLimit(time_limit=time_limit):
            return "time_limit", None, time_limit

        case StoredInterrupted():
            return "interrupted", None, None


def _unstorable(text: str) -> bool:
    # what JSONB refuses in a string: U+0000 and a surrogate without its pair. Checks the
    # decoded strings, not the text, so the six characters backslash-u-0-0-0-0 stay valid
    pending: list[Any] = [json.loads(text)]
    while pending:
        element: Any = pending.pop()
        if isinstance(element, str):
            if "\x00" in element:
                return True

            try:
                element.encode("utf-8")

            except UnicodeEncodeError:
                return True

        elif isinstance(element, dict):
            pending.extend(cast(dict[Any, Any], element).keys())
            pending.extend(cast(dict[Any, Any], element).values())

        elif isinstance(element, list):
            pending.extend(cast(list[Any], element))

    return False


def _end_arguments(
    end: AttemptEnd,
) -> tuple[PostgresValue, ...]:
    # end, result, delay, failure kind, exception type, failure time limit
    match end:
        case AttemptCompleted(result=result):
            return "completed", result, None, None, None, None

        case AttemptRetried(failure=failure, delay=delay):
            kind, exception_type, time_limit = _attempt_failure(failure)
            return "retried", None, delay, kind, exception_type, time_limit

        case AttemptFailed(failure=failure):
            kind, exception_type, time_limit = _attempt_failure(failure)
            return "failed", None, None, kind, exception_type, time_limit

        case AttemptCancelled():
            return "cancelled", None, None, None, None, None


def _outcome(
    outcome: str | None,
    result: str | None,
    failure: StoredFailure | None,
) -> StoredCompleted | StoredFailed | StoredCancelled:
    match outcome:
        case "completed" if result is not None:
            return StoredCompleted(result=result)

        case "failed" if failure is not None:
            return StoredFailed(failure=failure)

        case "cancelled":
            return StoredCancelled()

        case _:
            raise _unexpected("outcome", outcome)


def _status(
    status: str | None,
    *,
    outcome: str | None,
    result: str | None,
    finished: datetime | None,
    cancel_requested: bool,
    failure: StoredFailure | None,
) -> StoredStatus:
    match status:
        case "queued":
            return StoredQueued()

        case "running":
            return StoredRunning(cancel_requested=cancel_requested)

        case "retry_pending":
            return StoredRetryPending()

        case "finished":
            if finished is None:
                raise _unexpected("finish time", finished)

            return StoredFinished(
                outcome=_outcome(outcome, result, failure),
                finished=finished,
            )

        case _:
            raise _unexpected("status", status)


def _new_task(row: PostgresRow) -> NewTask:
    identifier: UUID = row.get_uuid("id", required=True)
    return NewTask(
        identifier=identifier,
        name=row.get_str("name", required=True),
        argument=row.get_str("argument", required=True),
        time_limit=row.get_float("time_limit"),
        origin=_origin(identifier, row.get_str("origin")),
    )


def _origin(
    identifier: UUID,
    origin: str | None,
) -> ObservabilityLink | None:
    if origin is None:
        return None

    # the origin only links observability, a task is as runnable without it
    try:
        return ObservabilityLink.from_json(origin)

    except Exception as exc:
        ctx.log_warning(
            f"Task store dropped the origin of task {identifier} which cannot be decoded:"
            f" {exception_type_name(exc)}"
        )
        return None


def _claimed(row: PostgresRow) -> ClaimedTask:
    task: NewTask = _new_task(row)
    attempt: int = row.get_int("attempt", required=True)
    match row.get_str("claim"):
        case "attempt":
            return ClaimedAttempt(task=task, attempt=attempt)

        case "interrupted":
            return ClaimedInterrupted(
                task=task,
                attempt=attempt,
                cancel_requested=row.get_bool("cancel_requested", required=True),
            )

        case claim:
            raise _unexpected("claim", claim)


def _ended_failure(row: PostgresRow) -> StoredFailure | None:
    # none for an attempt which completed or was cancelled
    match row.get_str("attempt_result"):
        case "completed" | "cancelled":
            return None

        case "failed":
            return _failure(
                row.get_str("failure_kind"),
                row.get_str("exception_type"),
                row.get_float("attempt_time_limit"),
            )

        case result:
            raise _unexpected("attempt result", result)


def _stored_tasks(rows: Sequence[PostgresRow]) -> Mapping[UUID, StoredTask]:
    # rows of one task are adjacent, its attempts in number order
    grouped: dict[UUID, list[PostgresRow]] = {}
    for row in rows:
        grouped.setdefault(row.get_uuid("id", required=True), []).append(row)

    stored: dict[UUID, StoredTask] = {}
    for identifier, task_rows in grouped.items():
        # a task which cannot be decoded is left out as an unknown one is, it must not fail
        # the read of the others. Names the task and the type of the error, never what it holds
        try:
            ended: Sequence[StoredFailure | None] = [
                _ended_failure(row)
                for row in task_rows
                if row.get_int("attempt_number") is not None
            ]
            failed: list[StoredFailure] = [failure for failure in ended if failure is not None]
            # the outcome of a failed task carries the failure of its last attempt
            final: StoredFailure | None = None
            if task_rows[0].get_str("outcome") == "failed":
                if not ended or ended[-1] is None:
                    raise _unexpected("last attempt of a failed task", None)

                final = failed.pop()

            failures: list[StoredAttemptFailure] = []
            for failure in failed:
                if isinstance(failure, StoredUnsupported):
                    raise _unexpected(
                        "unsupported failure of an attempt which is not the last", None
                    )

                failures.append(failure)

            stored[identifier] = StoredTask(
                task=_new_task(task_rows[0]),
                status=_status(
                    task_rows[0].get_str("status"),
                    outcome=task_rows[0].get_str("outcome"),
                    result=task_rows[0].get_str("result"),
                    finished=task_rows[0].get_datetime("finished_at"),
                    cancel_requested=task_rows[0].get_bool("cancel_requested", required=True),
                    failure=final,
                ),
                failures=failures,
            )

        except Exception as exc:
            ctx.log_error(
                f"Task store read task {identifier} which cannot be decoded, it is left out:"
                f" {exception_type_name(exc)}"
            )

    return stored


def _summary(row: PostgresRow) -> TaskSummary:
    status: TaskSummaryUnfinished | TaskSummaryFinished
    match row.get_str("status"):
        case "queued" | "running" | "retry_pending" as unfinished:
            status = TaskSummaryUnfinished(status=unfinished)

        case "finished":
            match row.get_str("outcome"):
                case "completed" | "failed" | "cancelled" as outcome:
                    status = TaskSummaryFinished(
                        outcome=outcome,
                        finished=row.get_datetime("finished_at", required=True),
                    )

                case other:
                    raise _unexpected("outcome", other)

        case other:
            raise _unexpected("status", other)

    return TaskSummary(
        identifier=row.get_uuid("id", required=True),
        name=row.get_str("name", required=True),
        status=status,
        attempts=row.get_int("attempts", required=True),
        created=row.get_datetime("created_at", required=True),
    )


@contextmanager
def _operation(
    name: str,
    identifier: UUID | None = None,
) -> Generator[None]:
    # names the operation and the task, never an argument or a result: a driver error keeps
    # its sqlstate, and a value which cannot be decoded is reported as a storage failure
    subject: str = "" if identifier is None else f" of {identifier}"
    try:
        yield

    except PostgresException as exc:
        raise PostgresException(
            f"Task store {name}{subject} failed",
            sqlstate=exc.sqlstate,
        ) from exc

    except (ValueError, TypeError) as exc:
        raise PostgresException(
            f"Task store {name}{subject} read a value it cannot decode",
        ) from exc


@final
class PostgresTaskStore:
    """
    Task store keeping tasks in PostgreSQL, shared by every runtime opening the same database.

    Every runtime using one database is a worker of one shared work queue: any open runtime
    claims any due task whose registered name its store lists, so registered names have to be
    unique per database. Store objects on one database may list different tasks. Tasks survive
    a restart of the process. Leases are columns of the task row, compared with the clock of the
    database server, which is also the clock of every stored time and of the creation and finish
    times a listing returns. The coordination is
    ``LeasedCoordination``. Rows are never deleted by the store.

    The store owns ``pool``: ``open`` enters it and the session's exit exits it. The pool
    needs at least 2 connections: one is reserved for lease renewals, which no other
    operation of the runtime may delay, and with 3 or more one more is kept from the inserts,
    cancels and listings of callers, so that these cannot starve claims, records and polls.
    Status and task reads of callers share the gate of the runtime's own operations, and can
    occupy it. It has to be used by nothing else: neither entered by the caller, nor shared with
    task bodies. The store never uses a connection found in the context. Create the pool with
    ``connection_reset="minimal"``: every operation of the store leaves no session state, so
    the reset query of each release is a round trip spent for nothing. Use one store object
    for each runtime.

    Every operation is one statement on one connection, and so one transaction. Later schema
    versions are additive and compatible with stores of earlier versions: a store opens a
    schema of a higher version than its own. PostgreSQL 16 is the minimum verified version.

    Parameters
    ----------
    pool : PostgresConnectionPool
        The pool of the store, with at least 2 connections.
    tasks : Iterable[RegisteredTask[Never, State | None]], default=()
        The registered tasks the store serves. A runtime opening it spawns and runs these
        only. No two may share a registered name.
    lease : float
        Seconds a claim or renewal holds a lease, finite and above 0.
    lease_renewal : float
        Seconds between renewals, finite, above 0 and at most half of ``lease``.
    polling : float
        Seconds between claim rounds and outcome polls, finite and above 0.

    Raises
    ------
    ValueError
        When a timing is out of its range or ``tasks`` holds two tasks of one registered
        name, and from ``claim`` and ``query`` for a negative
        limit.
    PostgresException
        From ``open`` when the pool has less than 2 connections, cannot be created, is entered
        already, or the schema is
        missing or older than the store's, from every operation when a statement fails or no
        connection is acquired in time, and from ``insert`` of an identifier the table holds.
    """

    __slots__ = (
        "_pool",
        "_registered",
        "_timings",
    )

    def __init__(
        self,
        pool: PostgresConnectionPool,
        /,
        *,
        tasks: Iterable[RegisteredTask[Never, State | None]] = (),
        lease: float,
        lease_renewal: float,
        polling: float,
    ) -> None:
        self._pool: PostgresConnectionPool = pool
        self._registered: Mapping[str, RegisteredTask[Never, State | None]] = (
            registered_tasks_by_name(tasks)
        )
        self._timings: LeaseTimings = LeaseTimings(
            lease=lease,
            renewal=lease_renewal,
            polling=polling,
        )

    @property
    def tasks(self) -> Mapping[str, RegisteredTask[Never, State | None]]:
        """The registered tasks the store serves, by registered name."""
        return self._registered

    def open(self) -> AbstractAsyncContextManager[TaskStoreSession]:
        """
        Open the store for a runtime.

        Returns
        -------
        AbstractAsyncContextManager[TaskStoreSession]
            Enters the pool, checks the schema version and yields the session of the
            runtime; exits the pool on exit.

        Raises
        ------
        PostgresException
            On entry, when the pool has less than 2 connections, cannot be created or is
            entered already, or when the schema is missing or its version is below the store's
            latest.
        """
        return self._session()

    async def migrate(
        self,
        *,
        timeout: int = 300,
    ) -> None:
        """
        Install or upgrade the schema of the store.

        Enters the store's own pool, runs every migration not recorded yet under an advisory
        lock, each in its own transaction, and exits the pool. It needs no ``Postgres`` in the
        context and records nothing in the ``migrations`` table of ``execute_migrations``.

        Parameters
        ----------
        timeout : int, default=300
            Seconds any statement may wait for a lock, as PostgreSQL ``lock_timeout``.
            ``0`` disables the bound.

        Raises
        ------
        PostgresException
            When a statement fails, the lock is not acquired within ``timeout``, or the
            store is open. A failed migration is rolled back.
        """
        async with self._pool, self._pool.acquire_connection() as connection:
            ctx.log_info("Preparing task store migrations...")
            try:
                with _operation("migrate"):
                    await connection.execute(MIGRATIONS_LOCK_TIMEOUT_STATEMENT, f"{int(timeout)}s")
                    await connection.execute(
                        MIGRATIONS_ADVISORY_LOCK_STATEMENT,
                        TASKS_MIGRATIONS_ADVISORY_LOCK_KEY,
                    )
                    await connection.execute(TASKS_MIGRATIONS_TABLE_CREATE_STATEMENT)
                    recorded: Set[int] = {
                        row.get_int("version", required=True)
                        for row in await connection.fetch(TASKS_MIGRATIONS_VERSIONS_STATEMENT)
                    }
                    pending: Sequence[int] = [
                        version for version in sorted(TASKS_MIGRATIONS) if version not in recorded
                    ]
                    ctx.log_info(
                        f"...current schema version: {max(recorded, default=0)},"
                        f" migrations to apply: {len(pending)}..."
                    )
                    for version in pending:
                        ctx.log_info(f"...executing task store migration {version}...")
                        try:
                            async with connection.transaction():
                                await connection.execute(TASKS_MIGRATIONS[version])
                                await connection.execute(
                                    TASKS_MIGRATION_COMPLETION_STATEMENT,
                                    version,
                                )

                        except Exception as exc:
                            ctx.log_error(
                                f"...task store migration {version} failed...",
                                exception=exc,
                            )
                            raise

                        ctx.log_info(f"...task store migration {version} completed...")

                    ctx.log_info("...task store migrations completed successfully!")

            finally:
                # best effort: the pool is closed at the end of the migration, which ends the
                # session holding both, and a failure here must not replace the failure of the
                # migration
                try:
                    await connection.execute(
                        MIGRATIONS_ADVISORY_UNLOCK_STATEMENT,
                        TASKS_MIGRATIONS_ADVISORY_LOCK_KEY,
                    )

                except Exception as exc:
                    ctx.log_error("Failed to release task store migration lock", exception=exc)

                try:
                    await connection.execute(MIGRATIONS_LOCK_TIMEOUT_RESET_STATEMENT)

                except Exception as exc:
                    ctx.log_error("Failed to reset task store lock timeout", exception=exc)

    @asynccontextmanager
    async def _session(self) -> AsyncGenerator[TaskStoreSession]:
        if self._pool.connection_limit < _MINIMUM_CONNECTIONS:
            message: str = (
                f"Task store needs a pool of at least {_MINIMUM_CONNECTIONS} connections, one is"
                f" reserved for renewals: {self._pool.connection_limit}"
            )
            ctx.log_error(message)
            raise PostgresException(message)

        async with self._pool:
            await self._check_schema()
            # every operation but the renewal waits here, so that one connection is always free
            # for it. Owned by the session, nothing is shared between sessions
            gate: Semaphore = Semaphore(self._pool.connection_limit - 1)
            # what callers ask for waits here as well, so that the claims, records and polls of
            # the runtime keep a connection when the pool has 3 or more
            callers: Semaphore = Semaphore(max(1, self._pool.connection_limit - 2))
            yield TaskStoreSession(
                insert=partial(self._insert, gate, callers),
                claim=partial(self._claim, gate),
                renew=self._renew,
                record=partial(self._record, gate),
                release=partial(self._release, gate),
                cancel=partial(self._cancel, gate, callers),
                read=partial(self._read, gate),
                fail_unsupported=partial(self._fail_unsupported, gate),
                query=partial(self._query, gate, callers),
                coordination=LeasedCoordination(timings=self._timings),
            )

    async def _check_schema(self) -> None:
        recorded: int | None
        with _operation("schema check"):
            try:
                rows: Sequence[PostgresRow] = await self._run(TASKS_MIGRATIONS_LATEST_STATEMENT)
                recorded = rows[0].get_int("version") if rows else None

            except PostgresException as exc:
                if exc.sqlstate != PostgresErrorCode.undefined_table:
                    raise

                recorded = None

        if recorded is None or recorded < TASKS_LATEST_VERSION:
            message: str = (
                "Task store schema version is "
                f"{'missing' if recorded is None else recorded}, the store needs"
                f" {TASKS_LATEST_VERSION} - run migrate()"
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

    async def _fetch(
        self,
        gate: Semaphore,
        statement: str,
        /,
        *args: PostgresValue,
    ) -> Sequence[PostgresRow]:
        async with gate:
            return await self._run(statement, *args)

    async def _insert(
        self,
        gate: Semaphore,
        callers: Semaphore,
        task: NewTask,
        /,
    ) -> None:
        with _operation("insert", task.identifier):
            connection: PostgresConnection
            async with callers, gate, self._pool.acquire_connection() as connection:
                await connection.execute(
                    TASK_INSERT_STATEMENT,
                    task.identifier,
                    task.name,
                    task.argument,
                    task.time_limit,
                    None if task.origin is None else task.origin.to_json(),
                )

    async def _claim(
        self,
        gate: Semaphore,
        runner: UUID,
        names: Set[str],
        *,
        limit: int | None,
    ) -> Sequence[ClaimedTask]:
        if limit is not None and limit < 0:
            raise ValueError(f"PostgresTaskStore claim limit cannot be negative: {limit}")

        with _operation("claim"):
            claimed: list[ClaimedTask] = []
            rejected: list[tuple[PostgresRow, Exception]] = []
            for row in await self._fetch(
                gate,
                TASK_CLAIM_STATEMENT,
                sorted(names),
                limit,
                runner,
                self._timings.lease,
                TASKS_BATCH_LIMIT,
            ):
                try:
                    claimed.append(_claimed(row))

                except Exception as exc:
                    rejected.append((row, exc))

            if rejected:
                await self._reject(gate, runner, rejected)

            return tuple(claimed)

    async def _reject(
        self,
        gate: Semaphore,
        runner: UUID,
        rejected: Sequence[tuple[PostgresRow, Exception]],
        /,
    ) -> None:
        # rows which cannot be decoded are failed at once, they would be claimed again and again
        # otherwise. Names the tasks and the types of the errors, never what the rows hold
        identifiers: list[UUID] = []
        attempts: list[int] = []
        exception_types: list[str] = []
        for row, exception in rejected:
            exception_type: str = exception_type_name(exception)
            try:
                identifier: UUID = row.get_uuid("id", required=True)
                attempt: int = row.get_int("attempt", required=True)

            except Exception as failure:
                ctx.log_error(
                    "Task store claimed a task which cannot be decoded and has no identifier"
                    f" or attempt, its lease is left to expire: {exception_type},"
                    f" {exception_type_name(failure)}"
                )
                continue

            ctx.log_error(
                f"Task store claimed task {identifier} which cannot be decoded,"
                f" it is failed: {exception_type}"
            )
            identifiers.append(identifier)
            attempts.append(attempt)
            exception_types.append(exception_type)

        if not identifiers:
            return

        try:
            with _operation("reject"):
                await self._fetch(
                    gate,
                    TASK_FAIL_REJECTED_STATEMENT,
                    runner,
                    identifiers,
                    attempts,
                    exception_types,
                )

        except Exception as failure:
            ctx.log_error(
                "Task store could not fail claimed tasks which cannot be decoded,"
                f" their leases are left to expire: {exception_type_name(failure)}"
            )

    async def _renew(
        self,
        runner: UUID,
        identifiers: Set[UUID],
    ) -> LeaseRenewal:
        with _operation("renew"):
            leases: dict[UUID, LeaseState] = {}
            for row in await self._run(
                TASK_RENEW_STATEMENT,
                runner,
                sorted(identifiers),
                self._timings.lease,
            ):
                leases[row.get_uuid("id", required=True)] = (
                    "cancel_requested"
                    if row.get_bool("cancel_requested", required=True)
                    else "held"
                )

            return LeaseRenewal(leases=leases)

    async def _record(
        self,
        gate: Semaphore,
        runner: UUID,
        identifier: UUID,
        attempt: int,
        end: AttemptEnd,
        /,
    ) -> StoredStatus | None:
        with _operation("record", identifier):
            if isinstance(end, AttemptCompleted) and _unstorable(end.result):
                # a record JSONB would refuse can never be written, so it would be retried
                # until the lease is lost: the attempt is recorded as the failure it is
                ctx.log_error(
                    f"Task store refused the result of task {identifier}, which holds"
                    " a string JSONB cannot keep: it is recorded as failed"
                )
                end = AttemptFailed(failure=StoredRaised(exception_type="builtins.ValueError"))

            rows: Sequence[PostgresRow] = await self._fetch(
                gate,
                TASK_RECORD_STATEMENT,
                runner,
                identifier,
                attempt,
                *_end_arguments(end),
            )
            if not rows:
                return None

            return _status(
                rows[0].get_str("status"),
                outcome=rows[0].get_str("outcome"),
                result=rows[0].get_str("result"),
                finished=rows[0].get_datetime("finished_at"),
                cancel_requested=False,
                # a task is recorded as failed by the failure of the attempt which ended it
                failure=end.failure if isinstance(end, AttemptFailed) else None,
            )

    async def _release(
        self,
        gate: Semaphore,
        runner: UUID,
        identifier: UUID,
        attempt: int,
        /,
    ) -> StoredStatus | None:
        with _operation("release", identifier):
            rows: Sequence[PostgresRow] = await self._fetch(
                gate,
                TASK_RELEASE_STATEMENT,
                runner,
                identifier,
                attempt,
            )
            if not rows:
                return None

            return _status(
                rows[0].get_str("status"),
                outcome=rows[0].get_str("outcome"),
                result=None,
                finished=rows[0].get_datetime("finished_at"),
                cancel_requested=False,
                failure=None,
            )

    async def _cancel(
        self,
        gate: Semaphore,
        callers: Semaphore,
        identifier: UUID,
        /,
    ) -> datetime | Literal["pending", "finished"] | None:
        with _operation("cancel", identifier):
            async with callers:
                rows: Sequence[PostgresRow] = await self._fetch(
                    gate, TASK_CANCEL_STATEMENT, identifier
                )

            if not rows:
                return None

            match rows[0].get_str("cancellation"):
                case "cancelled":
                    return rows[0].get_datetime("finished_at", required=True)

                case "pending" | "finished" as cancellation:
                    return cancellation

                case other:
                    raise _unexpected("cancellation", other)

    async def _read(
        self,
        gate: Semaphore,
        identifiers: Set[UUID],
        /,
    ) -> Mapping[UUID, StoredTask]:
        with _operation("read"):
            return _stored_tasks(await self._fetch(gate, TASK_READ_STATEMENT, sorted(identifiers)))

    async def _fail_unsupported(
        self,
        gate: Semaphore,
        names: Set[str],
        /,
    ) -> Mapping[UUID, str]:
        with _operation("fail_unsupported"):
            return {
                row.get_uuid("id", required=True): row.get_str("name", required=True)
                for row in await self._fetch(
                    gate, TASK_FAIL_UNSUPPORTED_STATEMENT, sorted(names), TASKS_BATCH_LIMIT
                )
            }

    async def _query(
        self,
        gate: Semaphore,
        callers: Semaphore,
        matching: TaskFilter,
        /,
        *,
        after: TaskKeyset | None,
        limit: int,
    ) -> Sequence[TaskSummary]:
        if limit < 0:
            raise ValueError(f"PostgresTaskStore query limit cannot be negative: {limit}")

        with _operation("query"):
            statement, arguments = _query_statement(matching, after, limit)
            async with callers:
                rows: Sequence[PostgresRow] = await self._fetch(gate, statement, *arguments)

            return tuple(_summary(row) for row in rows)
