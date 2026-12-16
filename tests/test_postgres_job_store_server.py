"""
Acceptance tests of ``PostgresJobStore`` against a PostgreSQL server.

They run only when ``HAIWAY_TEST_POSTGRES_DSN`` holds the DSN of a server whose role may
create schemas and tables, for example
``HAIWAY_TEST_POSTGRES_DSN=postgresql://postgres:postgres@localhost:5432/postgres``. Every test
creates a schema of its own, points every connection at it through ``search_path`` and drops
it at the end, so nothing else in the database is touched.
"""

import asyncio
import json
import os
from asyncio import gather
from collections.abc import AsyncGenerator, Sequence, Set
from datetime import UTC, datetime, timedelta
from typing import Any, Literal
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from uuid import UUID, uuid4

import pytest
import pytest_asyncio

pytest.importorskip("asyncpg", reason="requires the postgres extra")

import asyncpg

from haiway import JobCancelledException, Jobs, ObservabilityLink, Pagination, State
from haiway.context.jobs.checks import MAXIMUM_TIME_LIMIT
from haiway.context.jobs.store import JobsStore, JobsStoreSession
from haiway.context.jobs.types import (
    JobAttemptFailed,
    JobAttemptFinished,
    JobAttemptRetried,
    JobCancel,
    JobClaim,
    JobContentRejected,
    JobError,
    JobFail,
    JobFetch,
    JobFinish,
    JobPending,
    JobQuery,
    JobRelease,
    JobReleaseOutcome,
    JobRequest,
    JobResult,
    JobRetry,
    JobReturn,
    JobSchedule,
    JobScheduleDrop,
    JobSchedulePut,
    JobSchedulesQuery,
    JobSpawn,
    JobStatus,
)
from haiway.postgres import (
    PostgresConnectionPool,
    PostgresException,
    PostgresJobStore,
    migrate_postgres_jobs,
)
from haiway.postgres import jobs as jobs_module
from haiway.types import Missing

DSN: str | None = os.environ.get("HAIWAY_TEST_POSTGRES_DSN")

pytestmark = pytest.mark.skipif(
    DSN is None,
    reason="HAIWAY_TEST_POSTGRES_DSN is not set, no PostgreSQL server to test against",
)

RUNNER = uuid4()
OTHER = uuid4()
ARGUMENT = '{"a": 1}'


class Database:
    """A schema of its own, with an admin connection for direct SQL."""

    def __init__(
        self,
        dsn: str,
        schema: str,
        admin: Any,  # asyncpg is untyped
    ) -> None:
        self.schema: str = schema
        self.admin: Any = admin
        parts = urlsplit(dsn)
        query = [*parse_qsl(parts.query), ("search_path", schema)]
        self.dsn: str = urlunsplit(parts._replace(query=urlencode(query)))

    def pool(
        self,
        *,
        connections: int = 8,
        connection_reset: Literal["full", "minimal"] = "minimal",
    ) -> PostgresConnectionPool:
        return PostgresConnectionPool.of(
            self.dsn,
            connection_limit=connections,
            connection_reset=connection_reset,
        )

    def store(
        self,
        *,
        connections: int = 8,
    ) -> JobsStore:
        return PostgresJobStore(self.pool(connections=connections))

    async def migrate(self) -> None:
        await migrate_postgres_jobs(self.pool())

    async def job(self, identifier: UUID) -> asyncpg.Record:
        row = await self.admin.fetchrow(
            "SELECT * FROM haiway_jobs WHERE identifier = $1",
            identifier,
        )
        assert row is not None
        return row

    async def attempts(self, identifier: UUID) -> Sequence[asyncpg.Record]:
        return await self.admin.fetch(
            "SELECT * FROM haiway_job_attempts WHERE job = $1 ORDER BY number",
            identifier,
        )

    async def expire(self, identifier: UUID) -> None:
        # the last claim was made an hour ago and passed its deadline, the claimable time - which
        # only a pending job has
        await self.admin.execute(
            "UPDATE haiway_job_attempts SET started = started - interval '1 hour'"
            " WHERE job = $1 AND number = (SELECT max(number) FROM haiway_job_attempts"
            " WHERE job = $1)",
            identifier,
        )
        await self.admin.execute(
            "UPDATE haiway_jobs SET claimable = statement_timestamp() - interval '1 second'"
            " WHERE identifier = $1 AND status = 'pending'",
            identifier,
        )

    async def give_back(self, identifier: UUID) -> None:
        # the retry of the last attempt came: claimable since the attempt ended
        await self.admin.execute(
            "UPDATE haiway_jobs SET claimable = ("
            "    SELECT ended FROM haiway_job_attempts WHERE job = $1 ORDER BY number DESC LIMIT 1"
            ") WHERE identifier = $1",
            identifier,
        )

    async def versions(self) -> list[int]:
        return [
            row["version"]
            for row in await self.admin.fetch(
                "SELECT version FROM haiway_jobs_migrations ORDER BY version"
            )
        ]


@pytest_asyncio.fixture
async def blank() -> AsyncGenerator[Database]:
    assert DSN is not None
    schema = "haiway_test_" + uuid4().hex
    admin: Any = await asyncpg.connect(DSN)
    try:
        await admin.execute(f"CREATE SCHEMA {schema}")
        await admin.execute(f"SET search_path TO {schema}")
        yield Database(DSN, schema, admin)

    finally:
        try:
            await admin.execute(f"DROP SCHEMA IF EXISTS {schema} CASCADE")

        finally:
            await admin.close()


@pytest_asyncio.fixture
async def database(blank: Database) -> Database:
    await blank.migrate()
    return blank


@pytest_asyncio.fixture
async def session(database: Database) -> AsyncGenerator[JobsStoreSession]:
    async with database.store().open() as opened:
        yield opened


async def claim(
    session: JobsStoreSession,
    runner: UUID = RUNNER,
    name: str = "job",
    time_limit: float = 60.0,
) -> JobRequest | None:
    return await session.claim(JobClaim(runner=runner, limits={name: time_limit}))


async def claimed(
    database: Database,
    session: JobsStoreSession,
    runner: UUID = RUNNER,
    name: str = "job",
) -> UUID:
    identifier = await session.record(JobSpawn(name=name, argument=ARGUMENT))
    request = await claim(session, runner, name)
    assert request is not None
    assert request.identifier == identifier
    return identifier


def summarize(page: Sequence[object]) -> list[object]:
    return list(page)


# schema


@pytest.mark.asyncio
async def test_migrate_creates_schema_and_is_idempotent(blank: Database) -> None:
    await blank.migrate()
    await blank.migrate()
    assert await blank.versions() == [1, 2]
    tables = {
        row["tablename"]
        for row in await blank.admin.fetch(
            "SELECT tablename FROM pg_tables WHERE schemaname = $1",
            blank.schema,
        )
    }
    assert tables == {
        "haiway_jobs",
        "haiway_job_attempts",
        "haiway_job_schedules",
        "haiway_jobs_migrations",
    }
    indexes = {
        row["indexname"]
        for row in await blank.admin.fetch(
            "SELECT indexname FROM pg_indexes WHERE schemaname = $1",
            blank.schema,
        )
    }
    assert {
        "haiway_jobs_claim",
        "haiway_jobs_created",
        "haiway_jobs_name_statuses",
        "haiway_jobs_statuses",
    } <= indexes
    assert "haiway_jobs_names" not in indexes
    # pending jobs are rare in the sample of the planner, which a coarse one misses
    assert (
        await blank.admin.fetchval(
            "SELECT attstattarget FROM pg_attribute"
            " WHERE attrelid = 'haiway_jobs'::regclass AND attname = 'status'"
        )
        == 1000
    )
    # it never touches the table of execute_migrations
    legacy = await blank.admin.fetchval("SELECT to_regclass($1)", f"{blank.schema}.migrations")
    assert legacy is None


@pytest.mark.asyncio
async def test_concurrent_migrations_record_each_version_once(blank: Database) -> None:
    await gather(blank.migrate(), blank.migrate())
    assert await blank.versions() == [1, 2]


@pytest.mark.asyncio
async def test_migrate_on_an_open_store_raises_and_changes_nothing(database: Database) -> None:
    pool = database.pool()
    async with PostgresJobStore(pool).open():
        with pytest.raises(PostgresException):
            await migrate_postgres_jobs(pool)

    assert await database.versions() == [1, 2]


@pytest.mark.asyncio
async def test_open_checks_the_schema_version(blank: Database) -> None:
    store = blank.store()
    with pytest.raises(PostgresException):
        async with store.open():
            pass

    await blank.migrate()
    async with store.open():
        pass

    await blank.admin.execute("INSERT INTO haiway_jobs_migrations (version) VALUES (3)")
    async with store.open():
        pass


# record


@pytest.mark.asyncio
async def test_record_stores_a_pending_job_with_the_argument_as_json(
    database: Database,
    session: JobsStoreSession,
) -> None:
    identifier = await session.record(JobSpawn(name="job", argument='{"b": [1, 2], "a": null}'))
    row = await database.job(identifier)
    assert row["name"] == "job"
    assert row["status"] == "pending"
    assert json.loads(row["argument"]) == {"a": None, "b": [1, 2]}
    assert row["result"] is None
    assert "updated" not in row
    assert "failure_detail" not in row
    assert await database.attempts(identifier) == []
    assert await session.record(JobSpawn(name="job", argument=ARGUMENT)) != identifier


@pytest.mark.asyncio
async def test_record_of_text_which_is_not_json_raises_without_the_argument(
    database: Database,
    session: JobsStoreSession,
) -> None:
    with pytest.raises(JobContentRejected) as caught:
        await session.record(JobSpawn(name="job", argument="{secret-not-json"))

    assert "secret" not in str(caught.value)
    assert caught.value.__cause__ is None
    assert await database.admin.fetchval("SELECT count(*) FROM haiway_jobs") == 0


@pytest.mark.asyncio
async def test_record_of_an_argument_jsonb_cannot_hold_raises_without_the_argument(
    database: Database,
    session: JobsStoreSession,
) -> None:
    # JSONB refuses the NUL character, even escaped
    with pytest.raises(JobContentRejected) as caught:
        await session.record(JobSpawn(name="job", argument='{"secret": "\\u0000"}'))

    assert "secret" not in str(caught.value)
    assert caught.value.__cause__ is None
    assert await database.admin.fetchval("SELECT count(*) FROM haiway_jobs") == 0


# claim


@pytest.mark.asyncio
async def test_claim_hands_out_the_oldest_job_of_the_name_first(
    database: Database,
    session: JobsStoreSession,
) -> None:
    first = await session.record(JobSpawn(name="job", argument='{"n": 1}'))
    other_name = await session.record(JobSpawn(name="other", argument=ARGUMENT))
    second = await session.record(JobSpawn(name="job", argument='{"n": 2}'))
    third = await session.record(JobSpawn(name="job", argument='{"n": 3}'))

    requests = [await claim(session) for _ in range(4)]
    assert [request.identifier if request else None for request in requests] == [
        first,
        second,
        third,
        None,
    ]
    assert requests[0] == JobRequest(name="job", identifier=first, content='{"n": 1}', attempt=1)
    other = await claim(session, name="other")
    assert other is not None
    assert other.identifier == other_name


@pytest.mark.asyncio
async def test_claim_hands_out_the_origin_recorded_with_the_job(
    database: Database,
    session: JobsStoreSession,
) -> None:
    origin = ObservabilityLink(
        trace_id=uuid4(),
        scope_id=uuid4(),
        trace_context={"traceparent": "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01"},
    )
    with_origin = await session.record(JobSpawn(name="job", argument=ARGUMENT, origin=origin))
    without_origin = await session.record(JobSpawn(name="job", argument=ARGUMENT))
    row = await database.job(with_origin)
    assert ObservabilityLink.from_json(row["origin"]) == origin
    assert (await database.job(without_origin))["origin"] is None

    first = await claim(session)
    second = await claim(session)

    assert first is not None and first.origin == origin
    assert second is not None and second.origin is Missing


@pytest.mark.asyncio
async def test_claim_treats_an_undecodable_origin_as_missing_and_never_logs_it(
    database: Database,
    session: JobsStoreSession,
    caplog: pytest.LogCaptureFixture,
) -> None:
    identifier = await session.record(JobSpawn(name="job", argument=ARGUMENT))
    await database.admin.execute(
        "UPDATE haiway_jobs SET origin = '{\"secret\": 1}'::jsonb WHERE identifier = $1",
        identifier,
    )

    with caplog.at_level("WARNING"):
        request = await claim(session)

    assert request is not None
    assert request.identifier == identifier
    assert request.origin is Missing
    warnings = [record for record in caplog.records if record.levelname == "WARNING"]
    assert len(warnings) == 1
    assert "secret" not in warnings[0].getMessage()
    assert str(identifier) in warnings[0].getMessage()


@pytest.mark.asyncio
async def test_claim_without_a_pending_job_returns_none(session: JobsStoreSession) -> None:
    assert await claim(session) is None


@pytest.mark.asyncio
async def test_claim_appends_an_attempt_by_the_clock_of_the_database(
    database: Database,
    session: JobsStoreSession,
) -> None:
    identifier = await session.record(JobSpawn(name="job", argument=ARGUMENT))
    created = (await database.job(identifier))["created"]
    await claim(session, time_limit=12.5)
    (attempt,) = await database.attempts(identifier)
    assert attempt["number"] == 1
    assert attempt["runner"] == RUNNER
    assert attempt["started"] >= created
    assert attempt["ended"] is None
    assert attempt["outcome"] is None
    row = await database.job(identifier)
    assert row["status"] == "pending"
    # the deadline of the claim, from the one time of the statement
    assert row["claimable"] - attempt["started"] == timedelta(seconds=12.5)


@pytest.mark.asyncio
async def test_claimed_job_is_not_handed_out_again_before_its_deadline(
    database: Database,
    session: JobsStoreSession,
) -> None:
    await claimed(database, session)
    assert await claim(session, OTHER) is None


@pytest.mark.asyncio
async def test_concurrent_claims_never_hand_out_a_job_twice(database: Database) -> None:
    store = database.store(connections=8)
    async with store.open() as session:
        recorded = await gather(
            *(session.record(JobSpawn(name="job", argument=f'{{"n": {n}}}')) for n in range(25))
        )
        results = await gather(*(claim(session, uuid4()) for _ in range(60)))

    identifiers = [request.identifier for request in results if request is not None]
    assert len(identifiers) == 25
    assert set(identifiers) == set(recorded)
    for identifier in recorded:
        assert len(await database.attempts(identifier)) == 1


@pytest.mark.asyncio
async def test_concurrent_claims_of_separate_stores_never_hand_out_a_job_twice(
    database: Database,
) -> None:
    first, second = database.store(connections=4), database.store(connections=4)
    async with first.open() as one, second.open() as two:
        recorded = await gather(
            *(one.record(JobSpawn(name="job", argument=ARGUMENT)) for _ in range(15))
        )
        results = await gather(
            *(claim(one, uuid4()) for _ in range(20)),
            *(claim(two, uuid4()) for _ in range(20)),
        )

    identifiers = [request.identifier for request in results if request is not None]
    assert sorted(identifiers) == sorted(recorded)


@pytest.mark.asyncio
async def test_expired_job_is_claimed_again_by_any_runner(
    database: Database,
    session: JobsStoreSession,
) -> None:
    identifier = await claimed(database, session)
    await database.expire(identifier)
    request = await claim(session, OTHER)
    assert request is not None
    assert request.identifier == identifier
    attempts = await database.attempts(identifier)
    assert [attempt["number"] for attempt in attempts] == [1, 2]
    assert [attempt["runner"] for attempt in attempts] == [RUNNER, OTHER]
    assert await claim(session, uuid4()) is None


@pytest.mark.asyncio
async def test_claim_across_names_hands_out_the_oldest_overall(
    session: JobsStoreSession,
) -> None:
    b1 = await session.record(JobSpawn(name="b", argument=ARGUMENT))
    a1 = await session.record(JobSpawn(name="a", argument=ARGUMENT))
    b2 = await session.record(JobSpawn(name="b", argument=ARGUMENT))
    c1 = await session.record(JobSpawn(name="c", argument=ARGUMENT))
    limits = {"a": 60.0, "b": 60.0}
    requests = [await session.claim(JobClaim(runner=RUNNER, limits=limits)) for _ in range(4)]
    assert [request.identifier if request else None for request in requests] == [
        b1,
        a1,
        b2,
        None,
    ]
    assert [request.name if request else None for request in requests] == ["b", "a", "b", None]
    # a name which is not in the limits is never handed out
    other = await session.claim(JobClaim(runner=RUNNER, limits={"c": 60.0}))
    assert other is not None
    assert other.identifier == c1


@pytest.mark.asyncio
async def test_claim_never_hands_out_a_name_absent_from_the_limits(
    database: Database,
    session: JobsStoreSession,
) -> None:
    identifier = await session.record(JobSpawn(name="job", argument=ARGUMENT))
    assert await session.claim(JobClaim(runner=RUNNER, limits={"other": 60.0})) is None
    assert await session.claim(JobClaim(runner=RUNNER, limits={})) is None
    assert await database.attempts(identifier) == []


@pytest.mark.asyncio
async def test_claim_gives_the_deadline_of_the_limit_of_the_name_claimed(
    database: Database,
    session: JobsStoreSession,
) -> None:
    short = await session.record(JobSpawn(name="short", argument=ARGUMENT))
    long = await session.record(JobSpawn(name="long", argument=ARGUMENT))
    limits = {"short": 5.0, "long": 600.0}
    assert (await session.claim(JobClaim(runner=RUNNER, limits=limits))) is not None
    assert (await session.claim(JobClaim(runner=RUNNER, limits=limits))) is not None
    for identifier, seconds in ((short, 5), (long, 600)):
        (attempt,) = await database.attempts(identifier)
        claimable = (await database.job(identifier))["claimable"]
        assert claimable - attempt["started"] == timedelta(seconds=seconds)


@pytest.mark.asyncio
async def test_concurrent_claims_across_names_never_hand_out_a_job_twice(
    database: Database,
) -> None:
    async with database.store(connections=8).open() as session:
        recorded = await gather(
            *(
                session.record(JobSpawn(name=("a", "b", "c")[n % 3], argument=ARGUMENT))
                for n in range(24)
            )
        )
        results = await gather(
            *(
                session.claim(JobClaim(runner=uuid4(), limits={"a": 60.0, "b": 60.0}))
                for _ in range(40)
            )
        )

    identifiers = [request.identifier for request in results if request is not None]
    assert len(identifiers) == 16
    assert len(set(identifiers)) == 16
    assert set(identifiers) <= set(recorded)
    assert {request.name for request in results if request is not None} == {"a", "b"}


@pytest.mark.asyncio
async def test_request_counts_every_claim_of_the_job(
    database: Database,
    session: JobsStoreSession,
) -> None:
    identifier = await session.record(JobSpawn(name="job", argument=ARGUMENT))
    first = await claim(session)
    assert first is not None
    assert first.attempt == 1
    await database.expire(identifier)
    second = await claim(session, OTHER)
    assert second is not None
    assert second.identifier == identifier
    assert second.attempt == 2


@pytest.mark.asyncio
async def test_a_job_whose_claims_keep_expiring_is_handed_out_every_time(
    database: Database,
    session: JobsStoreSession,
) -> None:
    identifier = await session.record(JobSpawn(name="job", argument=ARGUMENT))
    for expected in (1, 2, 3, 4):
        request = await claim(session)
        assert request is not None
        assert request.attempt == expected
        await database.expire(identifier)

    assert (await database.job(identifier))["status"] == "pending"


# release


@pytest.mark.asyncio
async def test_release_with_a_result_finishes_the_job(
    database: Database,
    session: JobsStoreSession,
) -> None:
    identifier = await claimed(database, session)
    await session.release(
        JobRelease(runner=RUNNER, identifier=identifier, outcome=JobFinish(content='{"ok": true}'))
    )
    row = await database.job(identifier)
    assert row["status"] == "finished"
    assert json.loads(row["result"]) == {"ok": True}
    (attempt,) = await database.attempts(identifier)
    assert attempt["outcome"] == "finished"
    assert attempt["ended"] >= attempt["started"]
    assert attempt["detail"] is None
    assert row["claimable"] is None
    assert await session.fetch(JobFetch(identifier=identifier)) == JobResult(
        name="job", identifier=identifier, content='{"ok": true}'
    )


@pytest.mark.asyncio
async def test_release_keeps_a_null_result_apart_from_no_result(
    database: Database,
    session: JobsStoreSession,
) -> None:
    identifier = await claimed(database, session)
    await session.release(
        JobRelease(runner=RUNNER, identifier=identifier, outcome=JobFinish(content="null"))
    )
    assert (await database.job(identifier))["status"] == "finished"
    assert await session.fetch(JobFetch(identifier=identifier)) == JobResult(
        name="job", identifier=identifier, content="null"
    )


@pytest.mark.asyncio
async def test_release_with_a_failure_fails_the_job(
    database: Database,
    session: JobsStoreSession,
) -> None:
    detail = "ValueError"
    identifier = await claimed(database, session)
    await session.release(
        JobRelease(runner=RUNNER, identifier=identifier, outcome=JobFail(detail=detail))
    )
    row = await database.job(identifier)
    assert row["status"] == "failed"
    assert row["result"] is None
    (attempt,) = await database.attempts(identifier)
    assert attempt["outcome"] == "failed"
    assert attempt["detail"] == detail
    assert attempt["ended"] >= attempt["started"]
    assert row["claimable"] is None
    assert await session.fetch(JobFetch(identifier=identifier)) == JobError(
        name="job", identifier=identifier, detail=detail
    )


@pytest.mark.asyncio
async def test_release_after_the_deadline_applies_while_nobody_reclaimed(
    database: Database,
    session: JobsStoreSession,
) -> None:
    identifier = await claimed(database, session)
    await database.expire(identifier)
    await session.release(
        JobRelease(runner=RUNNER, identifier=identifier, outcome=JobFinish(content="1"))
    )
    assert (await database.job(identifier))["status"] == "finished"


@pytest.mark.asyncio
async def test_release_by_another_runner_is_ignored(
    database: Database,
    session: JobsStoreSession,
) -> None:
    identifier = await claimed(database, session)
    before = await database.job(identifier)
    await session.release(
        JobRelease(runner=OTHER, identifier=identifier, outcome=JobFinish(content="1"))
    )
    assert await database.job(identifier) == before


@pytest.mark.asyncio
async def test_release_of_an_unclaimed_or_unknown_job_is_ignored(
    database: Database,
    session: JobsStoreSession,
) -> None:
    identifier = await session.record(JobSpawn(name="job", argument=ARGUMENT))
    await session.release(
        JobRelease(runner=RUNNER, identifier=identifier, outcome=JobFinish(content="1"))
    )
    assert (await database.job(identifier))["status"] == "pending"
    unknown = uuid4()
    await session.release(
        JobRelease(runner=RUNNER, identifier=unknown, outcome=JobFail(detail="KeyError"))
    )
    assert await database.admin.fetchval("SELECT count(*) FROM haiway_jobs") == 1


@pytest.mark.asyncio
async def test_late_result_of_a_runner_which_lost_the_job_to_a_reclaim_finishes_it(
    database: Database,
    session: JobsStoreSession,
) -> None:
    identifier = await claimed(database, session)
    await database.expire(identifier)
    assert await claim(session, OTHER) is not None
    await session.release(
        JobRelease(runner=RUNNER, identifier=identifier, outcome=JobFinish(content="1"))
    )
    row = await database.job(identifier)
    assert row["status"] == "finished"
    assert row["result"] == "1"
    assert row["claimable"] is None
    assert [attempt["outcome"] for attempt in await database.attempts(identifier)] == [
        "finished",
        None,
    ]
    # the claim still running finds the job settled: its end is recorded, the result is not
    await session.release(
        JobRelease(runner=OTHER, identifier=identifier, outcome=JobFinish(content="2"))
    )
    assert await database.job(identifier) == row
    assert [attempt["outcome"] for attempt in await database.attempts(identifier)] == [
        "finished",
        "finished",
    ]


@pytest.mark.asyncio
async def test_late_failure_is_recorded_on_its_attempt_and_leaves_the_job_row_alone(
    database: Database,
    session: JobsStoreSession,
) -> None:
    identifier = await claimed(database, session)
    await database.expire(identifier)
    row = await database.job(identifier)
    await session.release(
        JobRelease(runner=RUNNER, identifier=identifier, outcome=JobRetry(delay=0, detail="E"))
    )
    assert await database.job(identifier) == row
    (attempt,) = await database.attempts(identifier)
    assert attempt["outcome"] == "failed"
    assert attempt["detail"] == "E"
    request = await claim(session, OTHER)
    assert request is not None
    assert request.attempt == 2


@pytest.mark.asyncio
async def test_late_result_for_a_failed_job_records_nothing(
    database: Database,
    session: JobsStoreSession,
) -> None:
    identifier = await claimed(database, session)
    await database.expire(identifier)
    assert await claim(session, OTHER) is not None
    await session.release(
        JobRelease(runner=OTHER, identifier=identifier, outcome=JobFail(detail="E"))
    )
    row = await database.job(identifier)
    attempts = await database.attempts(identifier)
    await session.release(
        JobRelease(runner=RUNNER, identifier=identifier, outcome=JobFinish(content="1"))
    )
    assert await database.job(identifier) == row
    assert await database.attempts(identifier) == attempts
    assert row["status"] == "failed"


@pytest.mark.asyncio
async def test_release_of_a_finished_job_changes_nothing(
    database: Database,
    session: JobsStoreSession,
) -> None:
    identifier = await claimed(database, session)
    await session.release(
        JobRelease(runner=RUNNER, identifier=identifier, outcome=JobFinish(content="1"))
    )
    before = await database.job(identifier)
    await session.release(
        JobRelease(runner=RUNNER, identifier=identifier, outcome=JobFail(detail="KeyError"))
    )
    await session.release(
        JobRelease(runner=RUNNER, identifier=identifier, outcome=JobFinish(content="2"))
    )
    assert await database.job(identifier) == before


@pytest.mark.asyncio
async def test_released_job_is_not_claimed_again(
    database: Database,
    session: JobsStoreSession,
) -> None:
    identifier = await claimed(database, session)
    await session.release(JobRelease(runner=RUNNER, identifier=identifier, outcome=JobFail()))
    await database.expire(identifier)
    assert await claim(session, OTHER) is None


@pytest.mark.asyncio
async def test_release_racing_a_reclaim_finishes_the_job_either_way(
    database: Database,
) -> None:
    async with database.store(connections=8).open() as session:
        for _ in range(10):
            identifier = await claimed(database, session)
            await database.expire(identifier)
            await gather(
                session.release(
                    JobRelease(
                        runner=RUNNER,
                        identifier=identifier,
                        outcome=JobFinish(content="1"),
                    )
                ),
                claim(session, OTHER),
            )
            row = await database.job(identifier)
            attempts = await database.attempts(identifier)
            # either the release won the lock and finished the job before the claim saw it, or
            # the claim won and the late result still finished it, the new claim left running
            assert row["status"] == "finished"
            assert row["result"] == "1"
            assert row["claimable"] is None
            assert attempts[0]["outcome"] == "finished"
            assert len(attempts) in (1, 2)
            assert [attempt["outcome"] for attempt in attempts[1:]] in ([], [None])


# retry


async def retried(
    database: Database,
    session: JobsStoreSession,
    delay: float,
) -> UUID:
    identifier = await claimed(database, session)
    await session.release(
        JobRelease(runner=RUNNER, identifier=identifier, outcome=JobRetry(delay=delay))
    )
    return identifier


@pytest.mark.asyncio
async def test_retry_gives_the_job_back_and_keeps_it_pending(
    database: Database,
    session: JobsStoreSession,
) -> None:
    identifier = await claimed(database, session)
    await session.release(
        JobRelease(
            runner=RUNNER, identifier=identifier, outcome=JobRetry(delay=3600, detail="ValueError")
        )
    )
    row = await database.job(identifier)
    assert row["status"] == "pending"
    assert row["result"] is None
    (attempt,) = await database.attempts(identifier)
    assert attempt["outcome"] == "retried"
    assert attempt["detail"] == "ValueError"
    # the end and the claimable time are the time of one statement
    assert row["claimable"] - attempt["ended"] == timedelta(seconds=3600)
    assert await session.fetch(JobFetch(identifier=identifier)) == JobPending(
        name="job", identifier=identifier
    )
    (summary,) = await session.query(JobQuery(pagination=Pagination.of(limit=10)))
    assert summary.status == "pending"
    assert summary.claimable == row["claimable"]
    assert summary.attempts[0].end == JobAttemptRetried(ended=attempt["ended"], detail="ValueError")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "outcome",
    (JobRetry(delay=0), JobReturn()),
    ids=("retried", "returned"),
)
async def test_release_which_keeps_the_job_pending_makes_it_claimable_from_its_end(
    database: Database,
    session: JobsStoreSession,
    outcome: JobReleaseOutcome,
) -> None:
    identifier = await claimed(database, session)
    await session.release(JobRelease(runner=RUNNER, identifier=identifier, outcome=outcome))
    (attempt,) = await database.attempts(identifier)
    row = await database.job(identifier)
    assert row["status"] == "pending"
    assert row["result"] is None
    # a delay of 0 and a return are claimable from the end, the time of the one statement
    assert row["claimable"] == attempt["ended"]


@pytest.mark.asyncio
async def test_job_given_back_is_not_claimable_before_its_retry(
    database: Database,
    session: JobsStoreSession,
) -> None:
    identifier = await retried(database, session, 3600)
    assert await claim(session, OTHER) is None
    assert await claim(session, RUNNER) is None
    assert len(await database.attempts(identifier)) == 1


@pytest.mark.asyncio
async def test_job_given_back_is_claimable_once_its_retry_came(
    database: Database,
    session: JobsStoreSession,
) -> None:
    identifier = await retried(database, session, 3600)
    await database.give_back(identifier)
    request = await claim(session, OTHER)
    assert request is not None
    assert request.identifier == identifier
    assert request.attempt == 2
    attempts = await database.attempts(identifier)
    assert [attempt["runner"] for attempt in attempts] == [RUNNER, OTHER]
    assert attempts[0]["outcome"] == "retried"
    assert attempts[1]["outcome"] is None
    assert await claim(session, uuid4()) is None


@pytest.mark.asyncio
async def test_job_given_back_without_a_delay_is_claimable_at_once(
    database: Database,
    session: JobsStoreSession,
) -> None:
    identifier = await retried(database, session, 0)
    request = await claim(session, RUNNER)
    assert request is not None
    assert request.identifier == identifier
    assert request.attempt == 2


@pytest.mark.asyncio
async def test_job_given_back_is_handed_out_by_the_time_it_became_claimable(
    database: Database,
    session: JobsStoreSession,
) -> None:
    first = await retried(database, session, 0)
    second = await session.record(JobSpawn(name="job", argument=ARGUMENT))
    # claimable since its retry, before the creation of the second
    request = await claim(session, OTHER)
    assert request is not None
    assert request.identifier == first
    request = await claim(session, OTHER)
    assert request is not None
    assert request.identifier == second

    third = await session.record(JobSpawn(name="job", argument=ARGUMENT))
    assert await claim(session, RUNNER) is not None  # the third
    await session.release(JobRelease(runner=RUNNER, identifier=third, outcome=JobReturn()))
    fourth = await session.record(JobSpawn(name="job", argument=ARGUMENT))
    # created after the third was returned, the fourth is claimable from its creation only
    request = await claim(session, OTHER)
    assert request is not None
    assert request.identifier == third
    request = await claim(session, OTHER)
    assert request is not None
    assert request.identifier == fourth


@pytest.mark.asyncio
async def test_retry_by_another_runner_is_ignored(
    database: Database,
    session: JobsStoreSession,
) -> None:
    identifier = await claimed(database, session)
    row = await database.job(identifier)
    attempts = await database.attempts(identifier)
    await session.release(
        JobRelease(runner=OTHER, identifier=identifier, outcome=JobRetry(delay=0))
    )
    assert await database.job(identifier) == row
    assert await database.attempts(identifier) == attempts
    assert await claim(session, OTHER) is None


@pytest.mark.asyncio
async def test_retry_of_an_unclaimed_unknown_or_settled_job_is_ignored(
    database: Database,
    session: JobsStoreSession,
) -> None:
    finished = await claimed(database, session)
    await session.release(
        JobRelease(runner=RUNNER, identifier=finished, outcome=JobFinish(content="1"))
    )
    unclaimed = await session.record(JobSpawn(name="job", argument=ARGUMENT))
    await session.release(
        JobRelease(runner=RUNNER, identifier=unclaimed, outcome=JobRetry(delay=0))
    )
    await session.release(JobRelease(runner=RUNNER, identifier=uuid4(), outcome=JobRetry(delay=0)))
    assert await database.attempts(unclaimed) == []
    row = await database.job(finished)
    await session.release(JobRelease(runner=RUNNER, identifier=finished, outcome=JobRetry(delay=0)))
    assert await database.job(finished) == row
    (attempt,) = await database.attempts(finished)
    assert attempt["outcome"] == "finished"


@pytest.mark.asyncio
async def test_second_retry_by_the_same_runner_is_ignored(
    database: Database,
    session: JobsStoreSession,
) -> None:
    identifier = await retried(database, session, 3600)
    row = await database.job(identifier)
    attempts = await database.attempts(identifier)
    await session.release(
        JobRelease(runner=RUNNER, identifier=identifier, outcome=JobRetry(delay=0))
    )
    assert await database.job(identifier) == row
    assert await database.attempts(identifier) == attempts


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "outcome",
    [
        JobFinish(content="1"),
        JobFail(detail="KeyError"),
        JobReturn(),
    ],
)
async def test_outcome_after_a_retry_by_the_same_runner_is_ignored(
    database: Database,
    session: JobsStoreSession,
    outcome: JobReleaseOutcome,
) -> None:
    identifier = await retried(database, session, 3600)
    row = await database.job(identifier)
    attempts = await database.attempts(identifier)
    await session.release(JobRelease(runner=RUNNER, identifier=identifier, outcome=outcome))
    assert await database.job(identifier) == row
    assert await database.attempts(identifier) == attempts
    assert isinstance(await session.fetch(JobFetch(identifier=identifier)), JobPending)


@pytest.mark.asyncio
async def test_runner_which_lost_the_job_to_a_reclaim_cannot_retry_it(
    database: Database,
    session: JobsStoreSession,
) -> None:
    identifier = await claimed(database, session)
    await database.expire(identifier)
    assert await claim(session, OTHER) is not None
    row = await database.job(identifier)
    await session.release(
        JobRelease(runner=RUNNER, identifier=identifier, outcome=JobRetry(delay=0))
    )
    # recorded as a failure of its attempt, the job and the newer claim are left alone
    assert await database.job(identifier) == row
    attempts = await database.attempts(identifier)
    assert [attempt["outcome"] for attempt in attempts] == ["failed", None]
    await session.release(
        JobRelease(runner=OTHER, identifier=identifier, outcome=JobRetry(delay=0))
    )
    attempts = await database.attempts(identifier)
    assert [attempt["outcome"] for attempt in attempts] == ["failed", "retried"]
    assert (await database.job(identifier))["claimable"] == attempts[1]["ended"]


@pytest.mark.asyncio
@pytest.mark.parametrize("delay", [-1.0, float("inf"), float("nan")])
async def test_retry_with_an_invalid_delay_raises_and_changes_nothing(
    database: Database,
    session: JobsStoreSession,
    delay: float,
) -> None:
    identifier = await claimed(database, session)
    attempts = await database.attempts(identifier)
    with pytest.raises(ValueError, match="retry delay"):
        await session.release(
            JobRelease(runner=RUNNER, identifier=identifier, outcome=JobRetry(delay=delay))
        )

    assert await database.attempts(identifier) == attempts


# query


async def recorded(session: JobsStoreSession, count: int, name: str = "job") -> list[UUID]:
    return [await session.record(JobSpawn(name=name, argument=ARGUMENT)) for _ in range(count)]


@pytest.mark.asyncio
async def test_query_lists_oldest_first_with_attempts_ordered_by_number(
    database: Database,
    session: JobsStoreSession,
) -> None:
    first, second = await recorded(session, 2)
    await claim(session, RUNNER)
    await database.expire(first)
    await claim(session, OTHER)

    page = await session.query(JobQuery(pagination=Pagination.of(limit=10)))
    assert [summary.identifier for summary in page] == [first, second]
    assert page.token is None
    summary = page[0]
    assert summary.name == "job"
    assert summary.status == "claimed"
    assert [attempt.runner for attempt in summary.attempts] == [RUNNER, OTHER]
    stored = await database.job(first)
    assert summary.created == stored["created"]
    assert page[1].attempts == ()


@pytest.mark.asyncio
async def test_query_filters_are_combined(
    database: Database,
    session: JobsStoreSession,
) -> None:
    a1, a2 = await recorded(session, 2, "a")
    (b1,) = await recorded(session, 1, "b")
    await claim(session, name="a")
    await session.release(JobRelease(runner=RUNNER, identifier=a1, outcome=JobFinish(content="1")))
    await claim(session, name="b")
    await session.release(
        JobRelease(runner=RUNNER, identifier=b1, outcome=JobFail(detail="KeyError"))
    )

    async def identifiers(
        *,
        identifiers: Set[UUID] | None = None,
        names: Set[str] | None = None,
        statuses: Set[JobStatus] | None = None,
    ) -> list[UUID]:
        page = await session.query(
            JobQuery(
                identifiers=identifiers,
                names=names,
                statuses=statuses,
                pagination=Pagination.of(limit=10),
            )
        )
        return [summary.identifier for summary in page]

    assert await identifiers() == [a1, a2, b1]
    assert await identifiers(names={"a"}) == [a1, a2]
    assert await identifiers(names={"a", "b"}) == [a1, a2, b1]
    assert await identifiers(statuses={"pending"}) == [a2]
    assert await identifiers(statuses={"finished", "failed"}) == [a1, b1]
    assert await identifiers(statuses={"failed"}) == [b1]
    assert await identifiers(names={"a"}, statuses={"finished"}) == [a1]
    assert await identifiers(identifiers={a2, b1}) == [a2, b1]
    assert await identifiers(identifiers={a2}, names={"b"}) == []
    assert await identifiers(identifiers={uuid4()}) == []
    assert await identifiers(names=set()) == []
    assert await identifiers(statuses=set()) == []
    assert await identifiers(identifiers=set()) == []
    assert await identifiers(names={"nothing"}) == []


type _Kind = JobStatus | Literal["expired", "given back"]


async def _recorded_as(
    database: Database,
    session: JobsStoreSession,
    name: str,
    kind: _Kind,
) -> tuple[UUID, str, JobStatus]:
    # the job, its name and the status it is listed with
    identifier = await session.record(JobSpawn(name=name, argument=ARGUMENT))
    match kind:
        case "finished" | "failed":
            await database.admin.execute(
                "INSERT INTO haiway_job_attempts (job, number, runner, started, ended, outcome)"
                " VALUES ($1, 1, $2, statement_timestamp(), statement_timestamp(), $3)",
                identifier,
                RUNNER,
                kind,
            )
            await database.admin.execute(
                "UPDATE haiway_jobs SET status = $2, claimable = NULL,"
                " result = CASE WHEN $2 = 'finished' THEN '1'::JSONB END"
                " WHERE identifier = $1",
                identifier,
                kind,
            )
            return identifier, name, kind

        case "cancelled":
            await session.cancel(JobCancel(identifier=identifier))
            return identifier, name, kind

        case "claimed" | "expired" | "given back":
            # an attempt open or retried, until an hour from now or since an hour ago
            await database.admin.execute(
                "INSERT INTO haiway_job_attempts (job, number, runner, started, ended, outcome)"
                " VALUES ($1, 1, $2, statement_timestamp(),"
                " CASE WHEN $3 THEN statement_timestamp() END, CASE WHEN $3 THEN 'retried' END)",
                identifier,
                RUNNER,
                kind == "given back",
            )
            await database.admin.execute(
                "UPDATE haiway_jobs SET claimable = statement_timestamp()"
                " + CASE WHEN $2 THEN interval '-1 hour' ELSE interval '1 hour' END"
                " WHERE identifier = $1",
                identifier,
                kind == "expired",
            )
            return identifier, name, "claimed" if kind == "claimed" else "pending"

        case "pending":
            return identifier, name, kind


async def _every_page(
    session: JobsStoreSession,
    names: Set[str],
    statuses: Set[JobStatus] | None,
    limit: int,
) -> list[tuple[UUID, JobStatus]]:
    listed: list[tuple[UUID, JobStatus]] = []
    pagination = Pagination.of(limit=limit)
    while True:
        page = await session.query(JobQuery(names=names, statuses=statuses, pagination=pagination))
        listed.extend((summary.identifier, summary.status) for summary in page)
        if page.token is None:
            assert len(page) < limit
            return listed

        assert len(page) == limit
        pagination = Pagination.of(token=page.token, limit=limit)


@pytest.mark.asyncio
async def test_query_by_names_and_statuses_pages_every_match_in_creation_order(
    database: Database,
    session: JobsStoreSession,
) -> None:
    # every name holds every status twice, recorded round robin: the order of recording is the
    # order of creation
    kinds: tuple[_Kind, ...] = (
        "finished",
        "failed",
        "cancelled",
        "claimed",
        "pending",
        "expired",
        "given back",
    )
    jobs = [
        await _recorded_as(database, session, name, kind)
        for _ in range(2)
        for kind in kinds
        for name in ("a", "b", "c")
    ]
    every_name: Set[str] = {"a", "b", "c", *(f"absent.{number}" for number in range(150))}
    for names in ({"a"}, {"c", "a"}, {"b", "absent"}, every_name):
        for statuses in (
            None,
            {"pending"},
            {"claimed"},
            {"pending", "claimed"},
            {"cancelled"},
            {"finished", "claimed"},
            {"pending", "failed", "cancelled"},
            {"pending", "claimed", "finished", "failed", "cancelled"},
        ):
            expected = [
                (identifier, status)
                for identifier, name, status in jobs
                if name in names and (statuses is None or status in statuses)
            ]
            for limit in (1, 4, 1000):
                listed = await _every_page(session, names, statuses, limit)
                assert listed == expected, (names, statuses, limit)


@pytest.mark.asyncio
async def test_query_separates_claimed_from_given_back_expired_and_unclaimed(
    database: Database,
    session: JobsStoreSession,
) -> None:
    held, given_back, expired, unclaimed = await recorded(session, 4)
    for _ in range(3):
        assert await claim(session, OTHER) is not None

    await session.release(
        JobRelease(runner=OTHER, identifier=given_back, outcome=JobRetry(delay=3600))
    )
    await database.expire(expired)

    async def listed(*statuses: JobStatus) -> list[UUID]:
        page = await session.query(
            JobQuery(statuses=set(statuses), pagination=Pagination.of(limit=10))
        )
        return [summary.identifier for summary in page]

    assert await listed("claimed") == [held]
    assert await listed("pending") == [given_back, expired, unclaimed]
    assert await listed("claimed", "pending") == [held, given_back, expired, unclaimed]
    page = await session.query(JobQuery(pagination=Pagination.of(limit=10)))
    assert [summary.status for summary in page] == ["claimed", "pending", "pending", "pending"]


@pytest.mark.asyncio
async def test_query_derives_the_status_from_the_end_of_the_last_attempt(
    database: Database,
    session: JobsStoreSession,
) -> None:
    done = await claimed(database, session)
    await session.release(
        JobRelease(runner=RUNNER, identifier=done, outcome=JobFinish(content="1"))
    )
    failed = await claimed(database, session)
    await session.release(JobRelease(runner=RUNNER, identifier=failed, outcome=JobFail()))
    held = await claimed(database, session)
    pending = await session.record(JobSpawn(name="job", argument=ARGUMENT))

    page = await session.query(JobQuery(pagination=Pagination.of(limit=10)))
    by_identifier = {summary.identifier: summary for summary in page}
    assert by_identifier[done].status == "finished"
    assert isinstance(by_identifier[done].attempts[-1].end, JobAttemptFinished)
    assert by_identifier[failed].status == "failed"
    assert by_identifier[failed].attempts[-1].end == JobAttemptFailed(
        ended=(await database.attempts(failed))[-1]["ended"]
    )
    assert by_identifier[pending].status == "pending"
    assert by_identifier[held].status == "claimed"
    page = await session.query(JobQuery(statuses={"failed"}, pagination=Pagination.of(limit=10)))
    assert [summary.identifier for summary in page] == [failed]


@pytest.mark.asyncio
async def test_query_lists_a_failed_job_as_failed_whatever_its_timestamps(
    database: Database,
    session: JobsStoreSession,
) -> None:
    identifier = await claimed(database, session)
    await session.release(JobRelease(runner=RUNNER, identifier=identifier, outcome=JobFail()))
    await database.admin.execute(
        "UPDATE haiway_job_attempts SET ended = started WHERE job = $1", identifier
    )

    page = await session.query(JobQuery(statuses={"failed"}, pagination=Pagination.of(limit=10)))

    assert [summary.identifier for summary in page] == [identifier]
    assert page[0].status == "failed"


@pytest.mark.asyncio
async def test_query_pages_with_a_token_given_only_for_a_full_page(
    session: JobsStoreSession,
) -> None:
    created = await recorded(session, 5)
    seen: list[UUID] = []
    pagination = Pagination.of(limit=2)
    sizes: list[int] = []
    while True:
        page = await session.query(JobQuery(pagination=pagination))
        sizes.append(len(page))
        seen.extend(summary.identifier for summary in page)
        if page.token is None:
            break

        assert isinstance(page.token, str)
        assert len(page) == 2
        pagination = Pagination.of(token=page.token, limit=2)

    assert seen == created
    assert sizes == [2, 2, 1]


@pytest.mark.asyncio
async def test_query_of_an_exact_multiple_ends_with_an_empty_page(
    session: JobsStoreSession,
) -> None:
    created = await recorded(session, 4)
    first = await session.query(JobQuery(pagination=Pagination.of(limit=2)))
    assert first.token is not None
    second = await session.query(JobQuery(pagination=Pagination.of(token=first.token, limit=2)))
    assert [summary.identifier for summary in second] == created[2:]
    assert second.token is not None
    third = await session.query(JobQuery(pagination=Pagination.of(token=second.token, limit=2)))
    assert len(third) == 0
    assert third.token is None


@pytest.mark.asyncio
async def test_query_pagination_survives_jobs_recorded_in_between(
    session: JobsStoreSession,
) -> None:
    created = await recorded(session, 3)
    page = await session.query(JobQuery(pagination=Pagination.of(limit=2)))
    assert page.token is not None
    newer = await recorded(session, 1)
    rest = await session.query(JobQuery(pagination=Pagination.of(token=page.token, limit=5)))
    assert [summary.identifier for summary in rest] == [created[2], *newer]


@pytest.mark.asyncio
@pytest.mark.parametrize("limit", [0, -1, 1001])
async def test_query_refuses_a_limit_out_of_range(
    session: JobsStoreSession,
    limit: int,
) -> None:
    with pytest.raises(ValueError, match="limit"):
        await session.query(JobQuery(pagination=Pagination.of(limit=limit)))


@pytest.mark.asyncio
@pytest.mark.parametrize("limit", [1, 1000])
async def test_query_accepts_the_limits_of_the_range(
    session: JobsStoreSession,
    limit: int,
) -> None:
    await session.query(JobQuery(pagination=Pagination.of(limit=limit)))


@pytest.mark.asyncio
@pytest.mark.parametrize("token", ["garbage", "", "e30=", 5])
async def test_query_refuses_a_token_the_store_did_not_make(
    session: JobsStoreSession,
    token: str | int,
) -> None:
    with pytest.raises(ValueError, match="token"):
        await session.query(JobQuery(pagination=Pagination.of(token=token, limit=5)))


# fetch


@pytest.mark.asyncio
async def test_fetch_is_pending_for_pending_jobs_and_missing_for_unknown_ones(
    session: JobsStoreSession,
) -> None:
    identifier = await session.record(JobSpawn(name="job", argument=ARGUMENT))
    pending = JobPending(name="job", identifier=identifier)
    assert await session.fetch(JobFetch(identifier=identifier)) == pending
    await claim(session)
    assert await session.fetch(JobFetch(identifier=identifier)) == pending
    assert await session.fetch(JobFetch(identifier=uuid4())) is Missing


# constraints


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "assignment",
    [
        "status = 'finished'",
        "status = 'failed', result = '1'",
        "result = '1'",
        "status = 'running'",
        "claimable = NULL",  # pending without its claimable time
        "status = 'finished', result = '1'",  # settled with a claimable time
        "status = 'cancelled', cancelled = now()",
    ],
)
async def test_outcome_columns_are_kept_consistent_by_checks(
    database: Database,
    session: JobsStoreSession,
    assignment: str,
) -> None:
    identifier = await session.record(JobSpawn(name="job", argument=ARGUMENT))
    with pytest.raises(asyncpg.CheckViolationError):
        await database.admin.execute(
            f"UPDATE haiway_jobs SET {assignment} WHERE identifier = $1", identifier
        )

    assert (await database.job(identifier))["status"] == "pending"


@pytest.mark.asyncio
async def test_outcome_checks_accept_the_consistent_outcomes(
    database: Database,
    session: JobsStoreSession,
) -> None:
    done, failed = await recorded(session, 2)
    await database.admin.execute(
        "UPDATE haiway_jobs SET status = 'finished', result = 'null', claimable = NULL"
        " WHERE identifier = $1",
        done,
    )
    await database.admin.execute(
        "UPDATE haiway_jobs SET status = 'failed', claimable = NULL WHERE identifier = $1", failed
    )


@pytest.mark.asyncio
async def test_attempts_are_checked(database: Database, session: JobsStoreSession) -> None:
    identifier = await claimed(database, session)
    with pytest.raises(asyncpg.CheckViolationError):
        await database.admin.execute(
            "UPDATE haiway_job_attempts SET number = 0 WHERE job = $1",
            identifier,
        )

    with pytest.raises(asyncpg.UniqueViolationError):
        await database.admin.execute(
            "INSERT INTO haiway_job_attempts (job, number, runner, started)"
            " VALUES ($1, 1, $2, now())",
            identifier,
            RUNNER,
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "assignment",
    [
        "ended = started",  # an end without an outcome
        "outcome = 'finished'",  # an outcome without an end
        "outcome = 'paused', ended = started",
        "ended = started - interval '1 second', outcome = 'finished'",
        "ended = started, outcome = 'finished', detail = 'ValueError'",
        "ended = started, outcome = 'returned', detail = 'ValueError'",
        "detail = 'ValueError'",
    ],
)
async def test_attempt_end_columns_are_kept_consistent_by_checks(
    database: Database,
    session: JobsStoreSession,
    assignment: str,
) -> None:
    identifier = await claimed(database, session)
    with pytest.raises(asyncpg.CheckViolationError):
        await database.admin.execute(
            f"UPDATE haiway_job_attempts SET {assignment} WHERE job = $1", identifier
        )

    (attempt,) = await database.attempts(identifier)
    assert attempt["ended"] is None
    assert attempt["outcome"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "assignment",
    [
        "ended = started, outcome = 'finished'",
        "ended = started, outcome = 'failed'",
        "ended = started, outcome = 'failed', detail = 'ValueError'",
        "ended = started, outcome = 'retried'",
        "ended = started, outcome = 'retried', detail = 'ValueError'",
        "ended = started, outcome = 'returned'",
    ],
)
async def test_attempt_end_checks_accept_the_consistent_ends(
    database: Database,
    session: JobsStoreSession,
    assignment: str,
) -> None:
    identifier = await claimed(database, session)
    await database.admin.execute(
        f"UPDATE haiway_job_attempts SET {assignment} WHERE job = $1", identifier
    )


# values of a newer version


@pytest.mark.asyncio
async def test_unknown_status_raises_naming_the_value(
    database: Database,
    session: JobsStoreSession,
) -> None:
    (paused,) = await recorded(session, 1)
    await database.admin.execute("ALTER TABLE haiway_jobs DROP CONSTRAINT haiway_jobs_status_check")
    await database.admin.execute(
        "UPDATE haiway_jobs SET status = 'paused', claimable = NULL WHERE identifier = $1", paused
    )
    with pytest.raises(PostgresException, match="paused"):
        await session.fetch(JobFetch(identifier=paused))


@pytest.mark.asyncio
async def test_unknown_outcome_raises_naming_the_value(
    database: Database,
    session: JobsStoreSession,
) -> None:
    identifier = await claimed(database, session)
    await database.admin.execute(
        "ALTER TABLE haiway_job_attempts DROP CONSTRAINT haiway_job_attempts_outcome_check"
    )
    await database.admin.execute(
        "UPDATE haiway_job_attempts SET ended = started, outcome = 'paused' WHERE job = $1",
        identifier,
    )
    with pytest.raises(PostgresException, match="paused"):
        await session.query(JobQuery(pagination=Pagination.of(limit=10)))


class CancelArgument(State):
    n: int = 0


class CancelResult(State):
    n: int = 0


@pytest.mark.asyncio
async def test_runtime_cancel_during_a_running_attempt_records_its_end_only(
    database: Database,
) -> None:
    started = asyncio.Event()
    proceed = asyncio.Event()
    observed: list[bool] = []

    @Jobs.register(name="pg_cancel_running")
    async def running(argument: CancelArgument) -> CancelResult:
        observed.append(await Jobs.cancel_requested())
        started.set()
        await asyncio.wait_for(proceed.wait(), timeout=10)
        observed.append(await Jobs.cancel_requested())
        return CancelResult(n=argument.n)

    async with Jobs.scope(store=database.store()):
        job = await Jobs.spawn(running, CancelArgument(n=1))
        await asyncio.wait_for(started.wait(), timeout=10)

        summary = await Jobs.cancel(job.identifier)
        assert summary is not Missing
        assert summary.status == "cancelled"
        assert summary.cancelled is not Missing

        proceed.set()
        async with asyncio.timeout(10):
            while len(observed) < 2:
                await asyncio.sleep(0.01)

        await asyncio.sleep(0.2)  # the release of the finished attempt, recorded on it only

        with pytest.raises(JobCancelledException):
            await job.result()

        again = await Jobs.cancel(job.identifier)
        assert again is not Missing
        assert again.cancelled == summary.cancelled

    assert observed == [False, True]
    row = await database.job(job.identifier)
    assert row["status"] == "cancelled"
    assert row["result"] is None
    assert row["claimable"] is None
    assert (await database.attempts(job.identifier))[-1]["outcome"] == "finished"


# schedules


def put(
    key: str = "k",
    *,
    name: str = "job",
    argument: str = ARGUMENT,
    period: float = 60.0,
    delay: float = 0.0,
) -> JobSchedulePut:
    return JobSchedulePut(key=key, name=name, argument=argument, period=period, delay=delay)


async def unsettled_of(database: Database, key: str) -> list[UUID]:
    return [
        row["identifier"]
        for row in await database.admin.fetch(
            "SELECT identifier FROM haiway_jobs WHERE schedule = $1 AND status = 'pending'"
            " ORDER BY identifier",
            key,
        )
    ]


async def occurrence_of(database: Database, key: str) -> UUID:
    occurrence = await database.admin.fetchval(
        "SELECT occurrence FROM haiway_job_schedules WHERE key = $1", key
    )
    assert isinstance(occurrence, UUID)
    return occurrence


async def check_invariants(database: Database) -> None:
    # every schedule has a pending occurrence, recorded by it, and every pending job a schedule
    # recorded which never started is the occurrence of the schedule of its key
    broken = await database.admin.fetch(
        "SELECT s.key FROM haiway_job_schedules AS s"
        " JOIN haiway_jobs AS j ON j.identifier = s.occurrence"
        " WHERE j.status <> 'pending' OR j.schedule IS DISTINCT FROM s.key"
    )
    assert broken == []
    orphaned = await database.admin.fetch(
        "SELECT j.identifier FROM haiway_jobs AS j"
        " WHERE j.schedule IS NOT NULL AND j.status = 'pending'"
        " AND NOT EXISTS (SELECT FROM haiway_job_attempts AS a WHERE a.job = j.identifier)"
        " AND NOT EXISTS ("
        "     SELECT FROM haiway_job_schedules AS s WHERE s.occurrence = j.identifier"
        " )"
    )
    assert orphaned == []


@pytest.mark.asyncio
async def test_concurrent_schedules_of_a_new_key_record_one_schedule_and_one_job(
    database: Database,
) -> None:
    async with (
        database.store(connections=16).open() as first,
        database.store(connections=16).open() as second,
    ):
        for key in ("a", "b", "c"):
            stored: list[JobSchedule] = await gather(
                *((first if index % 2 else second).schedule(put(key)) for index in range(24))
            )

            assert len({item.occurrence for item in stored}) == 1
            assert await unsettled_of(database, key) == [stored[0].occurrence]
            assert (
                await database.admin.fetchval(
                    "SELECT count(*) FROM haiway_jobs WHERE schedule = $1", key
                )
                == 1
            )

    assert (await database.admin.fetchval("SELECT count(*) FROM haiway_job_schedules")) == 3
    await check_invariants(database)


@pytest.mark.asyncio
async def test_schedule_compares_the_argument_as_jsonb(session: JobsStoreSession) -> None:
    first: JobSchedule = await session.schedule(put(argument='{"a": 1, "b": [2]}'))

    second: JobSchedule = await session.schedule(put(argument='{"b":[2],"a":1}'))

    assert second == first


@pytest.mark.asyncio
async def test_release_racing_a_cancel_of_an_occurrence_records_one_successor(
    database: Database,
) -> None:
    async with database.store(connections=8).open() as session:
        for index in range(20):
            key: str = f"k{index}"
            stored: JobSchedule = await session.schedule(put(key))
            assert await claim(session) is not None
            await gather(
                session.release(
                    JobRelease(
                        runner=RUNNER,
                        identifier=stored.occurrence,
                        outcome=JobFinish(content="1"),
                    )
                ),
                session.cancel(JobCancel(identifier=stored.occurrence)),
            )

            row = await database.job(stored.occurrence)
            assert row["status"] in ("finished", "cancelled")
            (successor,) = await unsettled_of(database, key)
            assert successor == await occurrence_of(database, key)

    await check_invariants(database)


def running(finish: float) -> bool:
    return asyncio.get_running_loop().time() < finish


async def settle_occurrences(session: JobsStoreSession, finish: float) -> None:
    while running(finish):
        runner: UUID = uuid4()
        request = await session.claim(JobClaim(runner=runner, limits={"job": 60.0}))
        if request is None:
            await asyncio.sleep(0.001)
            continue

        outcome: JobReleaseOutcome = (
            JobFinish(content="1"),
            JobFail(detail="ValueError"),
            JobRetry(delay=0.0),
            JobReturn(),
        )[request.identifier.int % 4]
        await session.release(
            JobRelease(runner=runner, identifier=request.identifier, outcome=outcome)
        )


async def change_schedule(session: JobsStoreSession, key: str, finish: float) -> None:
    index: int = 0
    while running(finish):
        index += 1
        match index % 4:
            case 0:
                await session.unschedule(JobScheduleDrop(key=key))

            case 1:
                current = await session.schedules(
                    JobSchedulesQuery(keys={key}, pagination=Pagination.of(limit=1))
                )
                if current.items:
                    await session.cancel(JobCancel(identifier=current.items[0].occurrence))

            case _:
                pass

        await session.schedule(put(key, argument=f'{{"v": {index % 3}}}', period=1.0 + index % 2))


async def hurry_occurrences(database: Database, finish: float) -> None:
    # occurrences due at once, so they are settled while they are changed
    while running(finish):
        await database.admin.execute(
            "UPDATE haiway_jobs SET claimable = statement_timestamp()"
            " WHERE schedule IS NOT NULL AND status = 'pending'"
            " AND claimable > statement_timestamp()"
            " AND NOT EXISTS (SELECT FROM haiway_job_attempts AS a WHERE a.job = identifier)"
        )
        await asyncio.sleep(0.01)


@pytest.mark.asyncio
async def test_schedule_changes_racing_settles_under_load_keep_the_invariants(
    database: Database,
) -> None:
    finish: float = asyncio.get_running_loop().time() + 2.0
    async with (
        database.store(connections=16).open() as first,
        database.store(connections=16).open() as second,
    ):
        # a deadlock or any other failure of a statement fails the test
        await gather(
            *(settle_occurrences(first if index % 2 else second, finish) for index in range(6)),
            *(
                change_schedule(first if index % 2 else second, key, finish)
                for index, key in enumerate(("a", "b", "c", "d") * 2)
            ),
            hurry_occurrences(database, finish),
        )

    await check_invariants(database)
    settled = await database.admin.fetchval(
        "SELECT count(*) FROM haiway_jobs WHERE schedule IS NOT NULL AND status <> 'pending'"
    )
    assert settled > 20  # the changes raced settles indeed


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "period",
    [1.0, 1.000001, 7.333333, 3600.0, MAXIMUM_TIME_LIMIT],
)
@pytest.mark.parametrize("zone", ["UTC", "Europe/Warsaw"])
async def test_due_expression_is_exact_one_microsecond_around_grid_points(
    database: Database,
    period: float,
    zone: str,
) -> None:
    await database.admin.execute(f"SET TimeZone TO '{zone}'")
    # due as the chain computes it, for a time given instead of the time of the statement
    statement: str = (
        "SELECT "
        + jobs_module.JOB_SCHEDULE_DUE_EXPRESSION.replace(
            "statement_timestamp()", "$1::TIMESTAMPTZ"
        )
        + " AS due FROM (VALUES ($2::TIMESTAMPTZ, $3::DOUBLE PRECISION)) AS s (following, period)"
    )
    interval: timedelta = await database.admin.fetchval(
        "SELECT make_interval(secs => $1::DOUBLE PRECISION)", period
    )
    microsecond: timedelta = timedelta(microseconds=1)
    # a daylight saving time switch of the zone lies within the first periods
    following: datetime = datetime(2026, 10, 25, 0, 59, 59, 999_999, tzinfo=UTC)
    for passed in (0, 1, 2, 3, 1_000, 100_000):
        if interval.total_seconds() * passed > 5_000 * 365 * 86_400:
            continue  # beyond the dates a datetime holds

        point: datetime = following + interval * passed
        for now, expected in (
            (point - microsecond, point if passed else following),
            (point, point + interval),
            (point + microsecond, point + interval),
        ):
            due: datetime = await database.admin.fetchval(statement, now, following, period)
            assert due == expected, (passed, now)


@pytest.mark.asyncio
async def test_occurrence_settled_after_many_grid_points_has_one_successor_on_the_grid(
    database: Database,
    session: JobsStoreSession,
) -> None:
    stored: JobSchedule = await session.schedule(put())
    due: datetime = (await database.job(stored.occurrence))["claimable"]
    assert await claim(session) is not None
    # sixty points of the grid passed while it ran
    await database.admin.execute(
        "UPDATE haiway_job_schedules SET following = following - interval '1 hour'"
    )
    following: datetime = due + timedelta(seconds=60) - timedelta(hours=1)

    await session.release(
        JobRelease(runner=RUNNER, identifier=stored.occurrence, outcome=JobFinish(content="1"))
    )

    (successor,) = await unsettled_of(database, "k")
    claimable: datetime = (await database.job(successor))["claimable"]
    ended: datetime = (await database.attempts(stored.occurrence))[0]["ended"]
    assert ended < claimable <= ended + timedelta(seconds=60)
    assert (claimable - following) % timedelta(seconds=60) == timedelta(0)
    assert await database.admin.fetchval(
        "SELECT following FROM haiway_job_schedules WHERE key = 'k'"
    ) == claimable + timedelta(seconds=60)


@pytest.mark.asyncio
async def test_open_refuses_the_first_version_and_migrate_upgrades_it(blank: Database) -> None:
    await blank.admin.execute(jobs_module.JOBS_MIGRATIONS_TABLE_CREATE_STATEMENT)
    await blank.admin.execute(jobs_module.JOBS_SCHEMA_VERSION_1)
    await blank.admin.execute("INSERT INTO haiway_jobs_migrations (version) VALUES (1)")
    kept: UUID = uuid4()
    await blank.admin.execute(
        "INSERT INTO haiway_jobs (identifier, name, argument, status, created, claimable)"
        " VALUES ($1, 'job', '{}', 'pending', statement_timestamp(), statement_timestamp())",
        kept,
    )
    store: JobsStore = blank.store()
    with pytest.raises(PostgresException, match="version is 1, the store needs 2"):
        async with store.open():
            pass

    await blank.migrate()

    assert await blank.versions() == [1, 2]
    async with store.open() as session:
        page = await session.query(JobQuery(pagination=Pagination.of(limit=10)))
        assert [(item.identifier, item.schedule) for item in page.items] == [(kept, Missing)]
        stored: JobSchedule = await session.schedule(put())
        assert (await database_job_schedule(blank, stored.occurrence)) == "k"


async def database_job_schedule(database: Database, identifier: UUID) -> str | None:
    return (await database.job(identifier))["schedule"]


@pytest.mark.asyncio
async def test_occurrence_rows_are_not_deleted_while_the_retention_delete_passes(
    database: Database,
    session: JobsStoreSession,
) -> None:
    stored: JobSchedule = await session.schedule(put())
    assert await claim(session) is not None
    await session.release(
        JobRelease(runner=RUNNER, identifier=stored.occurrence, outcome=JobFinish(content="1"))
    )
    occurrence: UUID = await occurrence_of(database, "k")

    with pytest.raises(asyncpg.ForeignKeyViolationError):
        await database.admin.execute("DELETE FROM haiway_jobs WHERE identifier = $1", occurrence)

    # the retention of the documentation deletes the settled ones only
    await database.admin.execute(
        "DELETE FROM haiway_jobs AS j"
        " WHERE j.status IN ('finished', 'failed', 'cancelled')"
        "   AND j.created < $1",
        datetime.now(UTC) + timedelta(hours=1),
    )
    assert await unsettled_of(database, "k") == [occurrence]
    assert (
        await database.admin.fetchval("SELECT count(*) FROM haiway_jobs WHERE schedule = 'k'")
    ) == 1
    await check_invariants(database)


@pytest.mark.asyncio
async def test_schedule_table_refuses_a_period_of_a_zero_interval(database: Database) -> None:
    identifier: UUID = uuid4()
    await database.admin.execute(
        "INSERT INTO haiway_jobs (identifier, name, argument, status, created, claimable)"
        " VALUES ($1, 'job', '{}', 'pending', statement_timestamp(), statement_timestamp())",
        identifier,
    )
    with pytest.raises(asyncpg.CheckViolationError):
        await database.admin.execute(
            "INSERT INTO haiway_job_schedules"
            " (key, name, argument, period, delay, following, occurrence)"
            " VALUES ('k', 'job', '{}', 0.0000001, 0, statement_timestamp(), $1)",
            identifier,
        )


@pytest.mark.asyncio
async def test_schedule_table_refuses_a_negative_delay(database: Database) -> None:
    identifier: UUID = uuid4()
    await database.admin.execute(
        "INSERT INTO haiway_jobs (identifier, name, argument, status, created, claimable)"
        " VALUES ($1, 'job', '{}', 'pending', statement_timestamp(), statement_timestamp())",
        identifier,
    )
    with pytest.raises(asyncpg.CheckViolationError):
        await database.admin.execute(
            "INSERT INTO haiway_job_schedules"
            " (key, name, argument, period, delay, following, occurrence)"
            " VALUES ('k', 'job', '{}', 60, -1, statement_timestamp(), $1)",
            identifier,
        )

    await database.admin.execute(
        "INSERT INTO haiway_job_schedules"
        " (key, name, argument, period, delay, following, occurrence)"
        " VALUES ('k', 'job', '{}', 60, 0, statement_timestamp(), $1)",
        identifier,
    )
    with pytest.raises(asyncpg.CheckViolationError):
        await database.admin.execute("UPDATE haiway_job_schedules SET delay = -0.5")


@pytest.mark.asyncio
async def test_concurrent_schedules_record_one_next_run_of_an_occurrence_settled_by_an_old_release(
    database: Database,
) -> None:
    async with (
        database.store(connections=16).open() as first,
        database.store(connections=16).open() as second,
    ):
        stored: JobSchedule = await first.schedule(put())
        assert await claim(first) is not None
        # finished as an earlier release sharing the database does it, which records no
        # successor, after sixty points of the grid passed while it ran
        await database.admin.execute(
            "UPDATE haiway_job_attempts SET ended = statement_timestamp(), outcome = 'finished'"
            " WHERE job = $1",
            stored.occurrence,
        )
        await database.admin.execute(
            "UPDATE haiway_jobs SET status = 'finished', result = '1', claimable = NULL"
            " WHERE identifier = $1",
            stored.occurrence,
        )
        await database.admin.execute(
            "UPDATE haiway_job_schedules SET following = following - interval '1 hour'"
        )
        following: datetime = await database.admin.fetchval(
            "SELECT following FROM haiway_job_schedules WHERE key = 'k'"
        )
        settled = await database.job(stored.occurrence)

        repaired: list[JobSchedule] = await gather(
            *((first if index % 2 else second).schedule(put()) for index in range(24))
        )

    assert len({item.occurrence for item in repaired}) == 1
    (successor,) = await unsettled_of(database, "k")
    assert successor == repaired[0].occurrence != stored.occurrence
    assert await occurrence_of(database, "k") == successor
    assert (
        await database.admin.fetchval("SELECT count(*) FROM haiway_jobs WHERE schedule = 'k'")
    ) == 2
    assert await database.job(stored.occurrence) == settled
    job = await database.job(successor)
    assert (job["status"], job["name"], job["schedule"]) == ("pending", "job", "k")
    # the first point of the grid after the operation
    assert job["created"] < job["claimable"] <= job["created"] + timedelta(seconds=60)
    assert (job["claimable"] - following) % timedelta(seconds=60) == timedelta(0)
    assert await database.admin.fetchval(
        "SELECT following FROM haiway_job_schedules WHERE key = 'k'"
    ) == job["claimable"] + timedelta(seconds=60)
    await check_invariants(database)
