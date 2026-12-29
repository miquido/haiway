from collections.abc import Sequence, Set
from datetime import datetime
from textwrap import indent
from typing import Final, Literal, get_args
from uuid import UUID

from haiway.context.jobs.types import JobStatus
from haiway.postgres.types import PostgresValue

__all__ = (
    "JOBS_CLAIMABLE_CHANNEL",
    "JOBS_NOTIFIED_NAME_LENGTH",
    "JOBS_NOTIFY_STATEMENT",
    "JOBS_SCHEMA",
    "JOBS_SCHEMA_ADVISORY_LOCK_KEY",
    "JOBS_SCHEMA_CHECK_STATEMENT",
    "JOBS_SETTLED_CHANNEL",
    "JOB_CANCEL_STATEMENT",
    "JOB_CLAIMABLE_DELAY_STATEMENT",
    "JOB_CLAIM_ATTEMPT_STATEMENT",
    "JOB_CLAIM_CANDIDATE_STATEMENT",
    "JOB_CLAIM_LOCK_STATEMENT",
    "JOB_CLAIM_RECHECK_STATEMENT",
    "JOB_INSERT_STATEMENT",
    "JOB_RELEASE_LOCK_STATEMENT",
    "JOB_RELEASE_STATEMENT",
    "JOB_RESULT_STATEMENT",
    "JOB_SCHEDULES_PAGE_STATEMENT",
    "JOB_SCHEDULE_CHAIN_STATEMENT",
    "JOB_SCHEDULE_CREATE_STATEMENT",
    "JOB_SCHEDULE_DROP_LOCK_STATEMENT",
    "JOB_SCHEDULE_DROP_STATEMENT",
    "JOB_SCHEDULE_LOCK_STATEMENT",
    "JOB_SCHEDULE_OCCURRENCE_STATEMENT",
    "JOB_SCHEDULE_READ_STATEMENT",
    "JOB_SCHEDULE_REDEFINE_STATEMENT",
    "JOB_SCHEDULE_REPLACE_STATEMENT",
    "STORED_STATUSES",
    "Channel",
    "StoredStatus",
    "names_page",
    "page",
)

# the stored statuses, a job claimed is a pending one by the stored status
type StoredStatus = Literal["pending", "failed", "finished", "cancelled"]
type _SettledStatus = Literal["failed", "finished", "cancelled"]
STORED_STATUSES: Final[tuple[StoredStatus, ...]] = get_args(StoredStatus.__value__)  # ty: ignore[unsound-assignment] - get_args is typed Any


JOBS_SCHEMA_ADVISORY_LOCK_KEY: Final[int] = 1264456024

# the channels of the notifications of the schema
type Channel = Literal["haiway_jobs_claimable", "haiway_jobs_settled"]
JOBS_CLAIMABLE_CHANNEL: Final[Channel] = "haiway_jobs_claimable"
JOBS_SETTLED_CHANNEL: Final[Channel] = "haiway_jobs_settled"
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
# looked up on its own, each by an ordered scan of the claim index. Nothing is locked. The cutoff
# is the time of the statement, which the lock looks at the jobs claimable by: a job of the name
# of the candidate claimable after it is not taken ahead of a job of another name claimable
# before it, which this statement did not see. $1 names, $2 claimable and $3 identifier of the
# first job looked at, NULL for any
JOB_CLAIM_CANDIDATE_STATEMENT: Final[str] = """\
SELECT c.identifier, c.name, c.claimable, statement_timestamp() AS cutoff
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

# locks the first pending job of the name claimable by the cutoff of the candidate query from the
# candidate and before the bound which no other claim, release, cancellation or change of a
# schedule holds, by an ordered scan of the claim index: the jobs held are skipped without a wait,
# and only the job returned is locked - but for a job changed by a commit since the statement
# began, which is locked and left once the conditions are checked again on what was committed.
# $1 name, $2 cutoff, $3 claimable and $4 identifier of the candidate, $5 claimable and
# $6 identifier of the bound, NULL for none
JOB_CLAIM_LOCK_STATEMENT: Final[str] = """\
SELECT j.identifier
FROM haiway_jobs AS j
WHERE j.status = 'pending'
  AND j.name = $1::TEXT
  AND j.claimable <= $2::TIMESTAMPTZ
  AND (j.claimable, j.identifier) >= ($3::TIMESTAMPTZ, $4::UUID)
  AND (j.claimable, j.identifier) < (
      COALESCE($5::TIMESTAMPTZ, 'infinity'),
      COALESCE($6::UUID, 'ffffffff-ffff-ffff-ffff-ffffffffffff')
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
def page(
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
        stored: list[StoredStatus] = sorted(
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
def names_page(
    names: Set[str],
    statuses: Set[JobStatus] | None,
    after: tuple[datetime, UUID] | None,
    limit: int,
) -> tuple[str, list[PostgresValue]]:
    # the stored statuses read by their stored status alone, and the derived status of the jobs
    # stored as 'pending' asked
    stored: list[StoredStatus]
    derived: Literal["pending", "claimed"] | None = None
    if statuses is None:
        stored = [*STORED_STATUSES]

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
