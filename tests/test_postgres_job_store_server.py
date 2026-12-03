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

from haiway import Pagination
from haiway.context.jobs.store import JobStore, JobStoreSession
from haiway.context.jobs.types import JobFailure, JobRequest, JobResult, JobStatus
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
        interruption_limit: int = 3,
        connections: int = 8,
    ) -> JobStore:
        return PostgresJobStore(
            self.pool(connections=connections),
            interruption_limit=interruption_limit,
        )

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
        # the last claim passed its deadline
        await self.admin.execute(
            "UPDATE haiway_job_attempts"
            " SET started = started - interval '1 hour',"
            "     deadline = statement_timestamp() - interval '1 second'"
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
async def session(database: Database) -> AsyncGenerator[JobStoreSession]:
    async with database.store().open() as opened:
        yield opened


async def claim(
    session: JobStoreSession,
    runner: UUID = RUNNER,
    name: str = "job",
    time_limit: float = 60.0,
) -> JobRequest | None:
    return await session.claim(runner=runner, name=name, time_limit=time_limit)


async def claimed(
    database: Database,
    session: JobStoreSession,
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
    session: JobStoreSession,
) -> None:
    identifier = await session.record(name="job", argument='{"b": [1, 2], "a": null}')
    row = await database.job(identifier)
    assert row["name"] == "job"
    assert row["status"] == "pending"
    assert json.loads(row["argument"]) == {"a": None, "b": [1, 2]}
    assert row["result"] is None
    assert row["failure_reason"] is None
    assert row["created"] == row["updated"]
    assert await database.attempts(identifier) == []
    assert await session.record(name="job", argument=ARGUMENT) != identifier


@pytest.mark.asyncio
async def test_record_of_text_which_is_not_json_raises_without_the_argument(
    database: Database,
    session: JobStoreSession,
) -> None:
    with pytest.raises(PostgresException) as caught:
        await session.record(name="job", argument="{secret-not-json")

    assert "secret" not in str(caught.value)
    assert await database.admin.fetchval("SELECT count(*) FROM haiway_jobs") == 0


@pytest.mark.asyncio
async def test_record_of_an_argument_jsonb_cannot_hold_raises_without_the_argument(
    database: Database,
    session: JobStoreSession,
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
    session: JobStoreSession,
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
    assert requests[0] == JobRequest(name="job", identifier=first, content='{"n": 1}')
    other = await claim(session, name="other")
    assert other is not None
    assert other.identifier == other_name


@pytest.mark.asyncio
async def test_claim_without_a_pending_job_returns_none(session: JobStoreSession) -> None:
    assert await claim(session) is None


@pytest.mark.asyncio
async def test_claim_appends_an_attempt_by_the_clock_of_the_database(
    database: Database,
    session: JobStoreSession,
) -> None:
    identifier = await session.record(name="job", argument=ARGUMENT)
    created = (await database.job(identifier))["created"]
    await claim(session, time_limit=12.5)
    (attempt,) = await database.attempts(identifier)
    assert attempt["number"] == 1
    assert attempt["runner"] == RUNNER
    assert attempt["deadline"] - attempt["started"] == timedelta(seconds=12.5)
    assert attempt["started"] >= created
    row = await database.job(identifier)
    assert row["status"] == "pending"
    assert row["updated"] == attempt["started"]


@pytest.mark.asyncio
async def test_claimed_job_is_not_handed_out_again_before_its_deadline(
    database: Database,
    session: JobStoreSession,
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
    session: JobStoreSession,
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
async def test_job_reaching_the_interruption_limit_is_failed_and_the_claim_moves_on(
    database: Database,
) -> None:
    async with database.store(interruption_limit=2).open() as session:
        doomed = await claimed(database, session)
        await database.expire(doomed)
        assert (request := await claim(session)) is not None
        assert request.identifier == doomed
        await database.expire(doomed)

        later = await session.record(name="job", argument=ARGUMENT)
        request = await claim(session)
        assert request is not None
        assert request.identifier == later

        row = await database.job(doomed)
        assert row["status"] == "failed"
        assert row["failure_reason"] == "interrupted"
        assert row["failure_detail"] is None
        assert row["result"] is None
        assert len(await database.attempts(doomed)) == 2
        assert await session.fetch_result(doomed) == JobFailure(
            name="job", identifier=doomed, reason="interrupted"
        )
        assert await claim(session) is None


@pytest.mark.asyncio
async def test_interruption_with_nothing_behind_it_claims_nothing(database: Database) -> None:
    async with database.store(interruption_limit=1).open() as session:
        identifier = await claimed(database, session)
        await database.expire(identifier)
        assert await claim(session) is None
        assert (await database.job(identifier))["status"] == "failed"


@pytest.mark.asyncio
async def test_a_job_runs_at_most_interruption_limit_times(database: Database) -> None:
    async with database.store(interruption_limit=3).open() as session:
        identifier = await session.record(name="job", argument=ARGUMENT)
        handed = 0
        while await claim(session) is not None:
            handed += 1
            await database.expire(identifier)

        assert handed == 3
        assert (await database.job(identifier))["failure_reason"] == "interrupted"


# release


@pytest.mark.asyncio
async def test_release_with_a_result_finishes_the_job(
    database: Database,
    session: JobStoreSession,
) -> None:
    identifier = await claimed(database, session)
    before = (await database.job(identifier))["updated"]
    await session.release(
        runner=RUNNER,
        result=JobResult(name="job", identifier=identifier, content='{"ok": true}'),
    )
    row = await database.job(identifier)
    assert row["status"] == "finished"
    assert json.loads(row["result"]) == {"ok": True}
    assert row["failure_reason"] is None
    assert row["updated"] > before
    assert await session.fetch_result(identifier) == JobResult(
        name="job", identifier=identifier, content='{"ok": true}'
    )


@pytest.mark.asyncio
async def test_release_keeps_a_null_result_apart_from_no_result(
    database: Database,
    session: JobStoreSession,
) -> None:
    identifier = await claimed(database, session)
    await session.release(
        runner=RUNNER,
        result=JobResult(name="job", identifier=identifier, content="null"),
    )
    assert (await database.job(identifier))["status"] == "finished"
    assert await session.fetch_result(identifier) == JobResult(
        name="job", identifier=identifier, content="null"
    )


@pytest.mark.asyncio
async def test_release_with_a_failure_fails_the_job(
    database: Database,
    session: JobStoreSession,
) -> None:
    detail = "ValueError"
    identifier = await claimed(database, session)
    failure = JobFailure(name="job", identifier=identifier, reason="raised", detail=detail)
    await session.release(runner=RUNNER, result=failure)
    row = await database.job(identifier)
    assert row["status"] == "failed"
    assert row["failure_reason"] == "raised"
    assert row["failure_detail"] == detail
    assert row["result"] is None
    assert await session.fetch_result(identifier) == failure


@pytest.mark.asyncio
async def test_release_after_the_deadline_applies_while_nobody_reclaimed(
    database: Database,
    session: JobStoreSession,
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
    session: JobStoreSession,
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
    session: JobStoreSession,
) -> None:
    identifier = await session.record(name="job", argument=ARGUMENT)
    await session.release(
        runner=RUNNER, result=JobResult(name="job", identifier=identifier, content="1")
    )
    assert (await database.job(identifier))["status"] == "pending"
    unknown = uuid4()
    await session.release(
        runner=RUNNER,
        result=JobFailure(name="job", identifier=unknown, reason="raised", detail="KeyError"),
    )
    assert await database.admin.fetchval("SELECT count(*) FROM haiway_jobs") == 1


@pytest.mark.asyncio
async def test_release_by_a_runner_which_lost_the_job_to_a_reclaim_is_ignored(
    database: Database,
    session: JobStoreSession,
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
    session: JobStoreSession,
) -> None:
    identifier = await claimed(database, session)
    await session.release(
        runner=RUNNER,
        result=JobResult(name="job", identifier=identifier, content="1"),
    )
    before = await database.job(identifier)
    await session.release(
        runner=RUNNER,
        result=JobFailure(name="job", identifier=identifier, reason="raised", detail="KeyError"),
    )
    await session.release(
        runner=RUNNER,
        result=JobResult(name="job", identifier=identifier, content="2"),
    )
    assert await database.job(identifier) == before


@pytest.mark.asyncio
async def test_released_job_is_not_claimed_again(
    database: Database,
    session: JobStoreSession,
) -> None:
    identifier = await claimed(database, session)
    await session.release(
        runner=RUNNER,
        result=JobFailure(name="job", identifier=identifier, reason="time_limit_exceeded"),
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


# query


async def recorded(session: JobStoreSession, count: int, name: str = "job") -> list[UUID]:
    return [await session.record(name=name, argument=ARGUMENT) for _ in range(count)]


@pytest.mark.asyncio
async def test_query_lists_oldest_first_with_attempts_ordered_by_number(
    database: Database,
    session: JobStoreSession,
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
    assert summary.status == "pending"
    assert [attempt.runner for attempt in summary.attempts] == [RUNNER, OTHER]
    stored = await database.job(first)
    assert summary.created == stored["created"]
    assert summary.updated == stored["updated"]
    assert page[1].attempts == ()


@pytest.mark.asyncio
async def test_query_filters_are_combined(
    database: Database,
    session: JobStoreSession,
) -> None:
    a1, a2 = await recorded(session, 2, "a")
    (b1,) = await recorded(session, 1, "b")
    await claim(session, name="a")
    await session.release(runner=RUNNER, result=JobResult(name="a", identifier=a1, content="1"))
    await claim(session, name="b")
    await session.release(
        runner=RUNNER,
        result=JobFailure(name="b", identifier=b1, reason="raised", detail="KeyError"),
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
async def test_query_pages_with_a_token_given_only_for_a_full_page(
    session: JobStoreSession,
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
    session: JobStoreSession,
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
    session: JobStoreSession,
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
    session: JobStoreSession,
    limit: int,
) -> None:
    with pytest.raises(ValueError, match="limit"):
        await session.query(pagination=Pagination.of(limit=limit))


@pytest.mark.asyncio
@pytest.mark.parametrize("limit", [1, 1000])
async def test_query_accepts_the_limits_of_the_range(
    session: JobStoreSession,
    limit: int,
) -> None:
    await session.query(pagination=Pagination.of(limit=limit))


@pytest.mark.asyncio
@pytest.mark.parametrize("token", ["garbage", "", "e30=", 5])
async def test_query_refuses_a_token_the_store_did_not_make(
    session: JobStoreSession,
    token: str | int,
) -> None:
    with pytest.raises(ValueError, match="token"):
        await session.query(pagination=Pagination.of(token=token, limit=5))


# fetch_result


@pytest.mark.asyncio
async def test_fetch_result_is_missing_for_pending_and_unknown_jobs(
    session: JobStoreSession,
) -> None:
    identifier = await session.record(name="job", argument=ARGUMENT)
    assert await session.fetch_result(identifier) is Missing
    await claim(session)
    assert await session.fetch_result(identifier) is Missing
    assert await session.fetch_result(uuid4()) is Missing


# constraints


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "assignment",
    [
        "status = 'finished'",
        "status = 'failed'",
        "status = 'failed', failure_reason = 'raised', result = '1'",
        "status = 'finished', result = '1', failure_reason = 'raised'",
        "result = '1'",
        "failure_reason = 'raised'",
        "status = 'failed', failure_reason = 'raised'",
        "status = 'failed', failure_reason = 'interrupted', failure_detail = 'ValueError'",
        "failure_detail = 'ValueError'",
        "status = 'running'",
    ],
)
async def test_outcome_columns_are_kept_consistent_by_checks(
    database: Database,
    session: JobStoreSession,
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
    session: JobStoreSession,
) -> None:
    done, failed = await recorded(session, 2)
    await database.admin.execute(
        "UPDATE haiway_jobs SET status = 'finished', result = 'null' WHERE identifier = $1", done
    )
    await database.admin.execute(
        "UPDATE haiway_jobs SET status = 'failed', failure_reason = 'raised',"
        " failure_detail = 'X' WHERE identifier = $1",
        failed,
    )


@pytest.mark.asyncio
async def test_attempts_are_checked(database: Database, session: JobStoreSession) -> None:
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


# values of a newer version


@pytest.mark.asyncio
async def test_unknown_status_and_failure_reason_raise_naming_the_value(
    database: Database,
    session: JobStoreSession,
) -> None:
    paused, odd = await recorded(session, 2)
    await database.admin.execute("ALTER TABLE haiway_jobs DROP CONSTRAINT haiway_jobs_status_check")
    await database.admin.execute("ALTER TABLE haiway_jobs DROP CONSTRAINT haiway_jobs_check")
    await database.admin.execute(
        "UPDATE haiway_jobs SET status = 'paused' WHERE identifier = $1", paused
    )
    await database.admin.execute(
        "UPDATE haiway_jobs SET status = 'failed', failure_reason = 'teleported'"
        " WHERE identifier = $1",
        odd,
    )
    with pytest.raises(PostgresException, match="paused"):
        await session.fetch_result(paused)

    with pytest.raises(PostgresException, match="teleported"):
        await session.fetch_result(odd)

    with pytest.raises(PostgresException, match="paused"):
        await session.query(pagination=Pagination.of(limit=10))
