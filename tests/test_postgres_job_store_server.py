"""
Acceptance tests of ``PostgresJobStore`` against a PostgreSQL server.

They run only when ``HAIWAY_TEST_POSTGRES_DSN`` holds the DSN of a server whose role may
create schemas and tables, for example
``HAIWAY_TEST_POSTGRES_DSN=postgresql://postgres:postgres@localhost:5432/postgres``. Every test
creates a schema of its own, points every connection at it through ``search_path`` and drops
it at the end, so nothing else in the database is touched.
"""

import json
import os
from asyncio import gather
from collections.abc import AsyncGenerator, Sequence, Set
from datetime import timedelta
from typing import Any, Literal
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from uuid import UUID, uuid4

import pytest
import pytest_asyncio

pytest.importorskip("asyncpg", reason="requires the postgres extra")

import asyncpg

from haiway import ObservabilityLink, Pagination
from haiway.context.jobs.store import JobsStore, JobsStoreSession
from haiway.context.jobs.types import (
    JobAttemptFailed,
    JobAttemptFinished,
    JobAttemptRetried,
    JobError,
    JobRequest,
    JobResult,
    JobRetry,
    JobStatus,
)
from haiway.postgres import (
    PostgresConnectionPool,
    PostgresException,
    PostgresJobStore,
    migrate_postgres_jobs,
)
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
        # the last claim was made an hour ago and passed its deadline
        await self.admin.execute(
            "UPDATE haiway_job_attempts"
            " SET started = started - interval '1 hour',"
            "     deadline = statement_timestamp() - interval '1 second'"
            " WHERE job = $1 AND number = (SELECT max(number) FROM haiway_job_attempts"
            " WHERE job = $1)",
            identifier,
        )

    async def give_back(self, identifier: UUID) -> None:
        # the retry of the last attempt came
        await self.admin.execute(
            "UPDATE haiway_job_attempts SET retry = ended"
            " WHERE job = $1 AND number = (SELECT max(number) FROM haiway_job_attempts"
            " WHERE job = $1)",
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
    return await session.claim(runner=runner, limits={name: time_limit})


async def claimed(
    database: Database,
    session: JobsStoreSession,
    runner: UUID = RUNNER,
    name: str = "job",
) -> UUID:
    identifier = await session.record(name=name, argument=ARGUMENT)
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
    assert await blank.versions() == [1]
    tables = {
        row["tablename"]
        for row in await blank.admin.fetch(
            "SELECT tablename FROM pg_tables WHERE schemaname = $1",
            blank.schema,
        )
    }
    assert tables == {"haiway_jobs", "haiway_job_attempts", "haiway_jobs_migrations"}
    indexes = {
        row["indexname"]
        for row in await blank.admin.fetch(
            "SELECT indexname FROM pg_indexes WHERE schemaname = $1",
            blank.schema,
        )
    }
    assert {"haiway_jobs_claim", "haiway_jobs_created", "haiway_jobs_names"} <= indexes
    # it never touches the table of execute_migrations
    legacy = await blank.admin.fetchval("SELECT to_regclass($1)", f"{blank.schema}.migrations")
    assert legacy is None


@pytest.mark.asyncio
async def test_concurrent_migrations_record_each_version_once(blank: Database) -> None:
    await gather(blank.migrate(), blank.migrate())
    assert await blank.versions() == [1]


@pytest.mark.asyncio
async def test_migrate_on_an_open_store_raises_and_changes_nothing(database: Database) -> None:
    pool = database.pool()
    async with PostgresJobStore(pool).open():
        with pytest.raises(PostgresException):
            await migrate_postgres_jobs(pool)

    assert await database.versions() == [1]


@pytest.mark.asyncio
async def test_open_checks_the_schema_version(blank: Database) -> None:
    store = blank.store()
    with pytest.raises(PostgresException):
        async with store.open():
            pass

    await blank.migrate()
    async with store.open():
        pass

    await blank.admin.execute("INSERT INTO haiway_jobs_migrations (version) VALUES (2)")
    async with store.open():
        pass


# record


@pytest.mark.asyncio
async def test_record_stores_a_pending_job_with_the_argument_as_json(
    database: Database,
    session: JobsStoreSession,
) -> None:
    identifier = await session.record(name="job", argument='{"b": [1, 2], "a": null}')
    row = await database.job(identifier)
    assert row["name"] == "job"
    assert row["status"] == "pending"
    assert json.loads(row["argument"]) == {"a": None, "b": [1, 2]}
    assert row["result"] is None
    assert "updated" not in row
    assert "failure_detail" not in row
    assert await database.attempts(identifier) == []
    assert await session.record(name="job", argument=ARGUMENT) != identifier


@pytest.mark.asyncio
async def test_record_of_text_which_is_not_json_raises_without_the_argument(
    database: Database,
    session: JobsStoreSession,
) -> None:
    with pytest.raises(PostgresException) as caught:
        await session.record(name="job", argument="{secret-not-json")

    assert "secret" not in str(caught.value)
    assert await database.admin.fetchval("SELECT count(*) FROM haiway_jobs") == 0


@pytest.mark.asyncio
async def test_record_of_an_argument_jsonb_cannot_hold_raises_without_the_argument(
    database: Database,
    session: JobsStoreSession,
) -> None:
    # JSONB refuses the NUL character, even escaped
    with pytest.raises(PostgresException) as caught:
        await session.record(name="job", argument='{"secret": "\\u0000"}')

    assert "secret" not in str(caught.value)
    assert await database.admin.fetchval("SELECT count(*) FROM haiway_jobs") == 0


# claim


@pytest.mark.asyncio
async def test_claim_hands_out_the_oldest_job_of_the_name_first(
    database: Database,
    session: JobsStoreSession,
) -> None:
    first = await session.record(name="job", argument='{"n": 1}')
    other_name = await session.record(name="other", argument=ARGUMENT)
    second = await session.record(name="job", argument='{"n": 2}')
    third = await session.record(name="job", argument='{"n": 3}')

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
    with_origin = await session.record(name="job", argument=ARGUMENT, origin=origin)
    without_origin = await session.record(name="job", argument=ARGUMENT)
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
    identifier = await session.record(name="job", argument=ARGUMENT)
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
    identifier = await session.record(name="job", argument=ARGUMENT)
    created = (await database.job(identifier))["created"]
    await claim(session, time_limit=12.5)
    (attempt,) = await database.attempts(identifier)
    assert attempt["number"] == 1
    assert attempt["runner"] == RUNNER
    assert attempt["deadline"] - attempt["started"] == timedelta(seconds=12.5)
    assert attempt["started"] >= created
    assert attempt["ended"] is None
    assert attempt["outcome"] is None
    assert attempt["retry"] is None
    row = await database.job(identifier)
    assert row["status"] == "pending"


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
            *(session.record(name="job", argument=f'{{"n": {n}}}') for n in range(25))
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
        recorded = await gather(*(one.record(name="job", argument=ARGUMENT) for _ in range(15)))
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
    b1 = await session.record(name="b", argument=ARGUMENT)
    a1 = await session.record(name="a", argument=ARGUMENT)
    b2 = await session.record(name="b", argument=ARGUMENT)
    c1 = await session.record(name="c", argument=ARGUMENT)
    limits = {"a": 60.0, "b": 60.0}
    requests = [await session.claim(runner=RUNNER, limits=limits) for _ in range(4)]
    assert [request.identifier if request else None for request in requests] == [
        b1,
        a1,
        b2,
        None,
    ]
    assert [request.name if request else None for request in requests] == ["b", "a", "b", None]
    # a name which is not in the limits is never handed out
    other = await session.claim(runner=RUNNER, limits={"c": 60.0})
    assert other is not None
    assert other.identifier == c1


@pytest.mark.asyncio
async def test_claim_never_hands_out_a_name_absent_from_the_limits(
    database: Database,
    session: JobsStoreSession,
) -> None:
    identifier = await session.record(name="job", argument=ARGUMENT)
    assert await session.claim(runner=RUNNER, limits={"other": 60.0}) is None
    assert await session.claim(runner=RUNNER, limits={}) is None
    assert await database.attempts(identifier) == []


@pytest.mark.asyncio
async def test_claim_gives_the_deadline_of_the_limit_of_the_name_claimed(
    database: Database,
    session: JobsStoreSession,
) -> None:
    short = await session.record(name="short", argument=ARGUMENT)
    long = await session.record(name="long", argument=ARGUMENT)
    limits = {"short": 5.0, "long": 600.0}
    assert (await session.claim(runner=RUNNER, limits=limits)) is not None
    assert (await session.claim(runner=RUNNER, limits=limits)) is not None
    for identifier, seconds in ((short, 5), (long, 600)):
        (attempt,) = await database.attempts(identifier)
        assert attempt["deadline"] - attempt["started"] == timedelta(seconds=seconds)


@pytest.mark.asyncio
async def test_concurrent_claims_across_names_never_hand_out_a_job_twice(
    database: Database,
) -> None:
    async with database.store(connections=8).open() as session:
        recorded = await gather(
            *(session.record(name=("a", "b", "c")[n % 3], argument=ARGUMENT) for n in range(24))
        )
        results = await gather(
            *(session.claim(runner=uuid4(), limits={"a": 60.0, "b": 60.0}) for _ in range(40))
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
    identifier = await session.record(name="job", argument=ARGUMENT)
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
    identifier = await session.record(name="job", argument=ARGUMENT)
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
        runner=RUNNER,
        result=JobResult(name="job", identifier=identifier, content='{"ok": true}'),
    )
    row = await database.job(identifier)
    assert row["status"] == "finished"
    assert json.loads(row["result"]) == {"ok": True}
    (attempt,) = await database.attempts(identifier)
    assert attempt["outcome"] == "finished"
    assert attempt["ended"] >= attempt["started"]
    assert attempt["detail"] is None
    assert attempt["retry"] is None
    assert await session.fetch(identifier) == JobResult(
        name="job", identifier=identifier, content='{"ok": true}'
    )


@pytest.mark.asyncio
async def test_release_keeps_a_null_result_apart_from_no_result(
    database: Database,
    session: JobsStoreSession,
) -> None:
    identifier = await claimed(database, session)
    await session.release(
        runner=RUNNER,
        result=JobResult(name="job", identifier=identifier, content="null"),
    )
    assert (await database.job(identifier))["status"] == "finished"
    assert await session.fetch(identifier) == JobResult(
        name="job", identifier=identifier, content="null"
    )


@pytest.mark.asyncio
async def test_release_with_a_failure_fails_the_job(
    database: Database,
    session: JobsStoreSession,
) -> None:
    detail = "ValueError"
    identifier = await claimed(database, session)
    failure = JobError(name="job", identifier=identifier, detail=detail)
    await session.release(runner=RUNNER, result=failure)
    row = await database.job(identifier)
    assert row["status"] == "failed"
    assert row["result"] is None
    (attempt,) = await database.attempts(identifier)
    assert attempt["outcome"] == "failed"
    assert attempt["detail"] == detail
    assert attempt["ended"] >= attempt["started"]
    assert attempt["retry"] is None
    assert await session.fetch(identifier) == failure


@pytest.mark.asyncio
async def test_release_after_the_deadline_applies_while_nobody_reclaimed(
    database: Database,
    session: JobsStoreSession,
) -> None:
    identifier = await claimed(database, session)
    await database.expire(identifier)
    await session.release(
        runner=RUNNER,
        result=JobResult(name="job", identifier=identifier, content="1"),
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
        runner=OTHER,
        result=JobResult(name="job", identifier=identifier, content="1"),
    )
    assert await database.job(identifier) == before


@pytest.mark.asyncio
async def test_release_of_an_unclaimed_or_unknown_job_is_ignored(
    database: Database,
    session: JobsStoreSession,
) -> None:
    identifier = await session.record(name="job", argument=ARGUMENT)
    await session.release(
        runner=RUNNER, result=JobResult(name="job", identifier=identifier, content="1")
    )
    assert (await database.job(identifier))["status"] == "pending"
    unknown = uuid4()
    await session.release(
        runner=RUNNER,
        result=JobError(name="job", identifier=unknown, detail="KeyError"),
    )
    assert await database.admin.fetchval("SELECT count(*) FROM haiway_jobs") == 1


@pytest.mark.asyncio
async def test_release_by_a_runner_which_lost_the_job_to_a_reclaim_is_ignored(
    database: Database,
    session: JobsStoreSession,
) -> None:
    identifier = await claimed(database, session)
    await database.expire(identifier)
    assert await claim(session, OTHER) is not None
    await session.release(
        runner=RUNNER,
        result=JobResult(name="job", identifier=identifier, content="1"),
    )
    assert (await database.job(identifier))["status"] == "pending"
    await session.release(
        runner=OTHER,
        result=JobResult(name="job", identifier=identifier, content="2"),
    )
    row = await database.job(identifier)
    assert row["status"] == "finished"
    assert row["result"] == "2"


@pytest.mark.asyncio
async def test_release_of_a_finished_job_changes_nothing(
    database: Database,
    session: JobsStoreSession,
) -> None:
    identifier = await claimed(database, session)
    await session.release(
        runner=RUNNER,
        result=JobResult(name="job", identifier=identifier, content="1"),
    )
    before = await database.job(identifier)
    await session.release(
        runner=RUNNER,
        result=JobError(name="job", identifier=identifier, detail="KeyError"),
    )
    await session.release(
        runner=RUNNER,
        result=JobResult(name="job", identifier=identifier, content="2"),
    )
    assert await database.job(identifier) == before


@pytest.mark.asyncio
async def test_released_job_is_not_claimed_again(
    database: Database,
    session: JobsStoreSession,
) -> None:
    identifier = await claimed(database, session)
    await session.release(
        runner=RUNNER,
        result=JobError(name="job", identifier=identifier),
    )
    await database.expire(identifier)
    assert await claim(session, OTHER) is None


@pytest.mark.asyncio
async def test_release_racing_a_reclaim_never_overwrites_the_reclaimer(
    database: Database,
) -> None:
    async with database.store(connections=8).open() as session:
        for _ in range(10):
            identifier = await claimed(database, session)
            await database.expire(identifier)
            await gather(
                session.release(
                    runner=RUNNER,
                    result=JobResult(name="job", identifier=identifier, content="1"),
                ),
                claim(session, OTHER),
            )
            row = await database.job(identifier)
            attempts = await database.attempts(identifier)
            # either the release won the lock and finished the job before the claim saw it,
            # or the claim won and the release was fenced out
            if row["status"] == "finished":
                assert len(attempts) == 1
            else:
                assert row["status"] == "pending"
                assert len(attempts) == 2


# retry


async def retried(
    database: Database,
    session: JobsStoreSession,
    delay: float,
) -> UUID:
    identifier = await claimed(database, session)
    await session.release(runner=RUNNER, result=JobRetry(identifier=identifier, delay=delay))
    return identifier


@pytest.mark.asyncio
async def test_retry_gives_the_job_back_and_keeps_it_pending(
    database: Database,
    session: JobsStoreSession,
) -> None:
    identifier = await claimed(database, session)
    await session.release(
        runner=RUNNER,
        result=JobRetry(identifier=identifier, delay=3600, detail="ValueError"),
    )
    row = await database.job(identifier)
    assert row["status"] == "pending"
    assert row["result"] is None
    (attempt,) = await database.attempts(identifier)
    assert attempt["outcome"] == "retried"
    assert attempt["detail"] == "ValueError"
    # the end and the retry are the time of one statement
    assert attempt["retry"] - attempt["ended"] == timedelta(seconds=3600)
    assert await session.fetch(identifier) is Missing
    (summary,) = await session.query(pagination=Pagination.of(limit=10))
    assert summary.status == "pending"
    assert summary.attempts[0].end == JobAttemptRetried(
        ended=attempt["ended"], detail="ValueError", retry=attempt["retry"]
    )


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
    assert attempts[0]["retry"] is not None
    assert attempts[1]["retry"] is None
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
async def test_job_given_back_is_handed_out_in_its_place_of_creation(
    database: Database,
    session: JobsStoreSession,
) -> None:
    first = await retried(database, session, 0)
    second = await session.record(name="job", argument=ARGUMENT)
    request = await claim(session, OTHER)
    assert request is not None
    assert request.identifier == first
    request = await claim(session, OTHER)
    assert request is not None
    assert request.identifier == second


@pytest.mark.asyncio
async def test_retry_by_another_runner_is_ignored(
    database: Database,
    session: JobsStoreSession,
) -> None:
    identifier = await claimed(database, session)
    row = await database.job(identifier)
    attempts = await database.attempts(identifier)
    await session.release(runner=OTHER, result=JobRetry(identifier=identifier, delay=0))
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
        runner=RUNNER, result=JobResult(name="job", identifier=finished, content="1")
    )
    unclaimed = await session.record(name="job", argument=ARGUMENT)
    await session.release(runner=RUNNER, result=JobRetry(identifier=unclaimed, delay=0))
    await session.release(runner=RUNNER, result=JobRetry(identifier=uuid4(), delay=0))
    assert await database.attempts(unclaimed) == []
    row = await database.job(finished)
    await session.release(runner=RUNNER, result=JobRetry(identifier=finished, delay=0))
    assert await database.job(finished) == row
    (attempt,) = await database.attempts(finished)
    assert attempt["retry"] is None


@pytest.mark.asyncio
async def test_second_retry_by_the_same_runner_is_ignored(
    database: Database,
    session: JobsStoreSession,
) -> None:
    identifier = await retried(database, session, 3600)
    row = await database.job(identifier)
    attempts = await database.attempts(identifier)
    await session.release(runner=RUNNER, result=JobRetry(identifier=identifier, delay=0))
    assert await database.job(identifier) == row
    assert await database.attempts(identifier) == attempts


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "outcome",
    [
        JobResult(name="job", identifier=UUID(int=0), content="1"),
        JobError(name="job", identifier=UUID(int=0), detail="KeyError"),
    ],
)
async def test_outcome_after_a_retry_by_the_same_runner_is_ignored(
    database: Database,
    session: JobsStoreSession,
    outcome: JobResult | JobError,
) -> None:
    identifier = await retried(database, session, 3600)
    row = await database.job(identifier)
    attempts = await database.attempts(identifier)
    await session.release(runner=RUNNER, result=outcome.updating(identifier=identifier))
    assert await database.job(identifier) == row
    assert await database.attempts(identifier) == attempts
    assert await session.fetch(identifier) is Missing


@pytest.mark.asyncio
async def test_runner_which_lost_the_job_to_a_reclaim_cannot_retry_it(
    database: Database,
    session: JobsStoreSession,
) -> None:
    identifier = await claimed(database, session)
    await database.expire(identifier)
    assert await claim(session, OTHER) is not None
    attempts = await database.attempts(identifier)
    await session.release(runner=RUNNER, result=JobRetry(identifier=identifier, delay=0))
    assert await database.attempts(identifier) == attempts
    await session.release(runner=OTHER, result=JobRetry(identifier=identifier, delay=0))
    assert (await database.attempts(identifier))[1]["retry"] is not None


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
        await session.release(runner=RUNNER, result=JobRetry(identifier=identifier, delay=delay))

    assert await database.attempts(identifier) == attempts


# query


async def recorded(session: JobsStoreSession, count: int, name: str = "job") -> list[UUID]:
    return [await session.record(name=name, argument=ARGUMENT) for _ in range(count)]


@pytest.mark.asyncio
async def test_query_lists_oldest_first_with_attempts_ordered_by_number(
    database: Database,
    session: JobsStoreSession,
) -> None:
    first, second = await recorded(session, 2)
    await claim(session, RUNNER)
    await database.expire(first)
    await claim(session, OTHER)

    page = await session.query(pagination=Pagination.of(limit=10))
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
    await session.release(runner=RUNNER, result=JobResult(name="a", identifier=a1, content="1"))
    await claim(session, name="b")
    await session.release(
        runner=RUNNER,
        result=JobError(name="b", identifier=b1, detail="KeyError"),
    )

    async def identifiers(
        *,
        identifiers: Set[UUID] | None = None,
        names: Set[str] | None = None,
        statuses: Set[JobStatus] | None = None,
    ) -> list[UUID]:
        page = await session.query(
            identifiers=identifiers,
            names=names,
            statuses=statuses,
            pagination=Pagination.of(limit=10),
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


@pytest.mark.asyncio
async def test_query_separates_claimed_from_given_back_expired_and_unclaimed(
    database: Database,
    session: JobsStoreSession,
) -> None:
    held, given_back, expired, unclaimed = await recorded(session, 4)
    for _ in range(3):
        assert await claim(session, OTHER) is not None

    await session.release(runner=OTHER, result=JobRetry(identifier=given_back, delay=3600))
    await database.expire(expired)

    async def listed(*statuses: JobStatus) -> list[UUID]:
        page = await session.query(statuses=set(statuses), pagination=Pagination.of(limit=10))
        return [summary.identifier for summary in page]

    assert await listed("claimed") == [held]
    assert await listed("pending") == [given_back, expired, unclaimed]
    assert await listed("claimed", "pending") == [held, given_back, expired, unclaimed]
    page = await session.query(pagination=Pagination.of(limit=10))
    assert [summary.status for summary in page] == ["claimed", "pending", "pending", "pending"]


@pytest.mark.asyncio
async def test_query_derives_the_status_from_the_end_of_the_last_attempt(
    database: Database,
    session: JobsStoreSession,
) -> None:
    done = await claimed(database, session)
    await session.release(runner=RUNNER, result=JobResult(name="job", identifier=done, content="1"))
    failed = await claimed(database, session)
    await session.release(runner=RUNNER, result=JobError(name="job", identifier=failed))
    held = await claimed(database, session)
    pending = await session.record(name="job", argument=ARGUMENT)

    page = await session.query(pagination=Pagination.of(limit=10))
    by_identifier = {summary.identifier: summary for summary in page}
    assert by_identifier[done].status == "finished"
    assert isinstance(by_identifier[done].attempts[-1].end, JobAttemptFinished)
    assert by_identifier[failed].status == "failed"
    assert by_identifier[failed].attempts[-1].end == JobAttemptFailed(
        ended=(await database.attempts(failed))[-1]["ended"]
    )
    assert by_identifier[pending].status == "pending"
    assert by_identifier[held].status == "claimed"
    page = await session.query(statuses={"failed"}, pagination=Pagination.of(limit=10))
    assert [summary.identifier for summary in page] == [failed]


@pytest.mark.asyncio
async def test_query_lists_a_failed_job_as_failed_whatever_its_timestamps(
    database: Database,
    session: JobsStoreSession,
) -> None:
    identifier = await claimed(database, session)
    await session.release(runner=RUNNER, result=JobError(name="job", identifier=identifier))
    await database.admin.execute(
        "UPDATE haiway_job_attempts SET ended = started WHERE job = $1", identifier
    )

    page = await session.query(statuses={"failed"}, pagination=Pagination.of(limit=10))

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
        page = await session.query(pagination=pagination)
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
    first = await session.query(pagination=Pagination.of(limit=2))
    assert first.token is not None
    second = await session.query(pagination=Pagination.of(token=first.token, limit=2))
    assert [summary.identifier for summary in second] == created[2:]
    assert second.token is not None
    third = await session.query(pagination=Pagination.of(token=second.token, limit=2))
    assert len(third) == 0
    assert third.token is None


@pytest.mark.asyncio
async def test_query_pagination_survives_jobs_recorded_in_between(
    session: JobsStoreSession,
) -> None:
    created = await recorded(session, 3)
    page = await session.query(pagination=Pagination.of(limit=2))
    assert page.token is not None
    newer = await recorded(session, 1)
    rest = await session.query(pagination=Pagination.of(token=page.token, limit=5))
    assert [summary.identifier for summary in rest] == [created[2], *newer]


@pytest.mark.asyncio
@pytest.mark.parametrize("limit", [0, -1, 1001])
async def test_query_refuses_a_limit_out_of_range(
    session: JobsStoreSession,
    limit: int,
) -> None:
    with pytest.raises(ValueError, match="limit"):
        await session.query(pagination=Pagination.of(limit=limit))


@pytest.mark.asyncio
@pytest.mark.parametrize("limit", [1, 1000])
async def test_query_accepts_the_limits_of_the_range(
    session: JobsStoreSession,
    limit: int,
) -> None:
    await session.query(pagination=Pagination.of(limit=limit))


@pytest.mark.asyncio
@pytest.mark.parametrize("token", ["garbage", "", "e30=", 5])
async def test_query_refuses_a_token_the_store_did_not_make(
    session: JobsStoreSession,
    token: str | int,
) -> None:
    with pytest.raises(ValueError, match="token"):
        await session.query(pagination=Pagination.of(token=token, limit=5))


# fetch


@pytest.mark.asyncio
async def test_fetch_is_missing_for_pending_and_unknown_jobs(
    session: JobsStoreSession,
) -> None:
    identifier = await session.record(name="job", argument=ARGUMENT)
    assert await session.fetch(identifier) is Missing
    await claim(session)
    assert await session.fetch(identifier) is Missing
    assert await session.fetch(uuid4()) is Missing


# constraints


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "assignment",
    [
        "status = 'finished'",
        "status = 'failed', result = '1'",
        "result = '1'",
        "status = 'running'",
        "status = 'cancelled'",  # a cancellation without its time
        "cancelled = statement_timestamp()",  # a time without the cancellation
        "status = 'cancelled', cancelled = statement_timestamp(), result = '1'",
    ],
)
async def test_outcome_columns_are_kept_consistent_by_checks(
    database: Database,
    session: JobsStoreSession,
    assignment: str,
) -> None:
    identifier = await session.record(name="job", argument=ARGUMENT)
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
        "UPDATE haiway_jobs SET status = 'finished', result = 'null' WHERE identifier = $1", done
    )
    await database.admin.execute(
        "UPDATE haiway_jobs SET status = 'failed' WHERE identifier = $1", failed
    )


@pytest.mark.asyncio
async def test_cancellation_checks_accept_the_consistent_cancellation(
    database: Database,
    session: JobsStoreSession,
) -> None:
    (identifier,) = await recorded(session, 1)
    await database.admin.execute(
        "UPDATE haiway_jobs SET status = 'cancelled', cancelled = statement_timestamp()"
        " WHERE identifier = $1",
        identifier,
    )


@pytest.mark.asyncio
async def test_attempts_are_checked(database: Database, session: JobsStoreSession) -> None:
    identifier = await claimed(database, session)
    with pytest.raises(asyncpg.CheckViolationError):
        await database.admin.execute(
            "UPDATE haiway_job_attempts SET deadline = started - interval '1 second'"
            " WHERE job = $1",
            identifier,
        )

    with pytest.raises(asyncpg.UniqueViolationError):
        await database.admin.execute(
            "INSERT INTO haiway_job_attempts (job, number, runner, started, deadline)"
            " VALUES ($1, 1, $2, now(), now())",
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
        "ended = started, outcome = 'finished', retry = started",
        "ended = started, outcome = 'failed', retry = started",
        "ended = started, outcome = 'retried'",  # a retry without its time
        "ended = started, outcome = 'finished', detail = 'ValueError'",
        "ended = started + interval '1 minute', outcome = 'retried',"
        " retry = started + interval '1 second'",
        "detail = 'ValueError'",
        "retry = started",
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
        "ended = started, outcome = 'retried', retry = started",
        "ended = started, outcome = 'retried', detail = 'ValueError', retry = started",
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
        "UPDATE haiway_jobs SET status = 'paused' WHERE identifier = $1", paused
    )
    with pytest.raises(PostgresException, match="paused"):
        await session.fetch(paused)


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
        await session.query(pagination=Pagination.of(limit=10))


# cancellation


@pytest.mark.asyncio
async def test_cancel_of_a_pending_job_cancels_it_by_the_clock_of_the_database(
    database: Database,
    session: JobsStoreSession,
) -> None:
    (identifier,) = await recorded(session, 1)

    assert await session.cancel(identifier) is True

    row = await database.job(identifier)
    assert row["status"] == "cancelled"
    assert row["cancelled"] >= row["created"]
    (listed,) = await session.query(pagination=Pagination.of(limit=10))
    assert listed.status == "cancelled"
    assert listed.cancelled == row["cancelled"]
    assert listed.attempts == ()
    assert await session.fetch(identifier) == JobError(
        name="job", identifier=identifier, detail="CancelledError"
    )
    assert await claim(session) is None
    page = await session.query(statuses={"cancelled"}, pagination=Pagination.of(limit=10))
    assert [summary.identifier for summary in page] == [identifier]
    page = await session.query(statuses={"pending"}, pagination=Pagination.of(limit=10))
    assert list(page) == []


@pytest.mark.asyncio
async def test_cancel_of_a_running_job_fences_its_release_and_keeps_the_attempt_open(
    database: Database,
    session: JobsStoreSession,
) -> None:
    identifier = await claimed(database, session)

    assert await session.cancel(identifier) is True
    await session.release(
        runner=RUNNER, result=JobResult(name="job", identifier=identifier, content="1")
    )
    await session.release(runner=RUNNER, result=JobRetry(identifier=identifier, delay=0))
    await session.release(runner=OTHER, result=JobError(name="job", identifier=identifier))

    row = await database.job(identifier)
    assert row["status"] == "cancelled"
    assert row["result"] is None
    (attempt,) = await database.attempts(identifier)
    assert attempt["ended"] is None
    (listed,) = await session.query(pagination=Pagination.of(limit=10))
    assert listed.status == "cancelled"
    assert listed.attempts[-1].end is Missing


@pytest.mark.asyncio
async def test_release_of_an_error_ends_the_open_attempt_of_a_cancelled_job_only(
    database: Database,
    session: JobsStoreSession,
) -> None:
    identifier = await claimed(database, session)
    await session.cancel(identifier)

    await session.release(
        runner=RUNNER, result=JobError(name="job", identifier=identifier, detail="ValueError")
    )

    row = await database.job(identifier)
    assert row["status"] == "cancelled"
    assert row["result"] is None
    (attempt,) = await database.attempts(identifier)
    assert attempt["outcome"] == "failed"
    assert attempt["detail"] == "CancelledError"
    assert attempt["ended"] is not None
    (listed,) = await session.query(pagination=Pagination.of(limit=10))
    assert listed.status == "cancelled"
    assert isinstance(listed.attempts[-1].end, JobAttemptFailed)
    assert await session.fetch(identifier) == JobError(
        name="job", identifier=identifier, detail="CancelledError"
    )
    # not twice
    await session.release(runner=RUNNER, result=JobError(name="job", identifier=identifier))
    assert (await database.attempts(identifier))[0]["detail"] == "CancelledError"


@pytest.mark.asyncio
async def test_cancelled_job_is_not_claimed_again_after_its_deadline_or_a_give_back(
    database: Database,
    session: JobsStoreSession,
) -> None:
    expired = await claimed(database, session)
    await session.cancel(expired)
    await database.expire(expired)
    given_back = await claimed(database, session)
    await session.release(runner=RUNNER, result=JobRetry(identifier=given_back, delay=0))
    await session.cancel(given_back)
    await database.give_back(given_back)

    assert await claim(session, OTHER) is None


@pytest.mark.asyncio
async def test_cancel_of_a_settled_job_changes_nothing(
    database: Database,
    session: JobsStoreSession,
) -> None:
    done = await claimed(database, session)
    await session.release(runner=RUNNER, result=JobResult(name="job", identifier=done, content="1"))
    failed = await claimed(database, session)
    await session.release(runner=RUNNER, result=JobError(name="job", identifier=failed))

    assert await session.cancel(done) is True
    assert await session.cancel(failed) is True

    assert (await database.job(done))["status"] == "finished"
    assert (await database.job(failed))["status"] == "failed"
    assert (await database.job(done))["cancelled"] is None
    assert isinstance(await session.fetch(done), JobResult)
    assert await session.fetch(failed) == JobError(name="job", identifier=failed)


@pytest.mark.asyncio
async def test_second_cancel_keeps_the_time_of_the_first(
    database: Database,
    session: JobsStoreSession,
) -> None:
    (identifier,) = await recorded(session, 1)
    await session.cancel(identifier)
    first = (await database.job(identifier))["cancelled"]

    assert await session.cancel(identifier) is True

    assert (await database.job(identifier))["cancelled"] == first


@pytest.mark.asyncio
async def test_cancel_of_an_unknown_job_returns_false(session: JobsStoreSession) -> None:
    assert await session.cancel(uuid4()) is False


@pytest.mark.asyncio
async def test_cancelled_job_reports_the_cancellation_not_the_detail_of_an_earlier_attempt(
    database: Database,
    session: JobsStoreSession,
) -> None:
    identifier = await claimed(database, session)
    await session.release(
        runner=RUNNER, result=JobRetry(identifier=identifier, delay=0, detail="ValueError")
    )

    await session.cancel(identifier)

    assert await session.fetch(identifier) == JobError(
        name="job", identifier=identifier, detail="CancelledError"
    )


@pytest.mark.asyncio
async def test_concurrent_cancels_and_claims_leave_every_job_cancelled(
    database: Database,
) -> None:
    async with database.store().open() as session:
        identifiers = await recorded(session, 20)
        results = await gather(
            *(session.cancel(identifier) for identifier in identifiers),
            *(claim(session, uuid4()) for _ in identifiers),
        )

    assert results[: len(identifiers)] == [True] * len(identifiers)
    for identifier in identifiers:
        row = await database.job(identifier)
        # either claimed before the cancellation or never, and cancelled in the end
        assert row["status"] == "cancelled"
        assert row["result"] is None


# retention


@pytest.mark.asyncio
async def test_retaining_and_forgetting_are_harmless(
    database: Database,
    session: JobsStoreSession,
) -> None:
    done = await claimed(database, session)
    await session.release(runner=RUNNER, result=JobResult(name="job", identifier=done, content="1"))

    session.retain(done)
    session.forget(done)
    session.forget(done)
    session.retain(uuid4())
    session.forget(uuid4())

    assert (await database.job(done))["status"] == "finished"
    assert isinstance(await session.fetch(done), JobResult)
