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
import logging
import os
from asyncio import gather
from collections.abc import AsyncGenerator, Sequence, Set
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Any, Literal
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from uuid import UUID, uuid4

import pytest
import pytest_asyncio

pytest.importorskip("asyncpg", reason="requires the postgres extra")

import asyncpg

from haiway import JobCancelledException, Jobs, JobsMissing, ObservabilityLink, Pagination, State
from haiway.context.jobs.checks import MAXIMUM_TIME_LIMIT
from haiway.context.jobs.store import JobsStore, JobsStoreSession
from haiway.context.jobs.types import (
    JobAttemptFailed,
    JobAttemptFinished,
    JobAttemptRetried,
    JobCancel,
    JobCancelled,
    JobClaim,
    JobClaimWait,
    JobContentRejected,
    JobError,
    JobFail,
    JobFetch,
    JobFinish,
    JobOutcomeWait,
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
        # the application name tells the connections of the test apart in pg_stat_activity
        query = [*parse_qsl(parts.query), ("search_path", schema), ("application_name", schema)]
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
        waking: Literal["notifications", "polling"] = "notifications",
    ) -> JobsStore:
        return PostgresJobStore(self.pool(connections=connections), waking=waking)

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

    async def tables(self) -> set[str]:
        return {
            row["tablename"]
            for row in await self.admin.fetch(
                "SELECT tablename FROM pg_tables WHERE schemaname = $1",
                self.schema,
            )
        }


@asynccontextmanager
async def schema_of_its_own() -> AsyncGenerator[Database]:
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
async def blank() -> AsyncGenerator[Database]:
    async with schema_of_its_own() as database:
        yield database


@pytest_asyncio.fixture
async def database(blank: Database) -> Database:
    await blank.migrate()
    return blank


@pytest_asyncio.fixture
async def elsewhere() -> AsyncGenerator[Database]:
    # another schema of the same database, with tables of the same names
    async with schema_of_its_own() as database:
        await database.migrate()
        yield database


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
    assert await blank.tables() == {"haiway_jobs", "haiway_job_attempts", "haiway_job_schedules"}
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
    # the stores send the notifications themselves, after their commits
    assert (
        await blank.admin.fetchval(
            "SELECT count(*) FROM pg_trigger WHERE tgrelid = 'haiway_jobs'::regclass"
            " AND NOT tgisinternal"
        )
        == 0
    )
    assert await blank.admin.fetchval("SELECT to_regprocedure('haiway_jobs_notify()')") is None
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
async def test_setup_of_a_schema_in_use_waits_for_no_writes(blank: Database) -> None:
    await blank.migrate()
    async with blank.admin.transaction():
        # an uncommitted write of a store holds its lock on the table until the end
        await blank.admin.execute(
            "INSERT INTO haiway_jobs (identifier, name, argument, status, created, claimable)"
            " VALUES ($1, 'held', '{}', 'pending', now(), now())",
            uuid4(),
        )
        await migrate_postgres_jobs(blank.pool(), timeout=0.3)


@pytest.mark.asyncio
async def test_concurrent_setups_create_the_schema_once(blank: Database) -> None:
    await gather(*(blank.migrate() for _ in range(4)))
    assert await blank.tables() == {"haiway_jobs", "haiway_job_attempts", "haiway_job_schedules"}
    async with blank.store().open():
        pass


@pytest.mark.asyncio
async def test_migrate_on_an_open_store_raises_and_changes_nothing(database: Database) -> None:
    pool = database.pool()
    async with PostgresJobStore(pool).open():
        with pytest.raises(PostgresException):
            await migrate_postgres_jobs(pool)

    assert await database.tables() == {
        "haiway_jobs",
        "haiway_job_attempts",
        "haiway_job_schedules",
    }


@pytest.mark.asyncio
async def test_open_checks_the_schema_exists(blank: Database) -> None:
    store = blank.store()
    with pytest.raises(
        PostgresException,
        match=r"^Job store schema is missing - run migrate_postgres_jobs\(\)$",
    ):
        async with store.open():
            pass

    await blank.migrate()
    async with store.open():
        pass

    # a schema missing one of its tables is incomplete, which the setup does not repair
    await blank.admin.execute("DROP TABLE haiway_job_schedules")
    with pytest.raises(
        PostgresException,
        match=r"^Job store schema is incomplete, missing table haiway_job_schedules$",
    ):
        async with store.open():
            pass

    with pytest.raises(PostgresException) as caught:
        await blank.migrate()

    assert str(caught.value) == "Job store schema is incomplete, missing table haiway_job_schedules"
    assert await blank.tables() == {"haiway_jobs", "haiway_job_attempts"}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("dropped", "missing"),
    (
        ("DROP TABLE haiway_jobs CASCADE", "table haiway_jobs"),
        ("DROP TABLE haiway_job_attempts", "table haiway_job_attempts"),
        (
            "DROP TABLE haiway_job_attempts, haiway_job_schedules",
            "table haiway_job_attempts, table haiway_job_schedules",
        ),
    ),
)
async def test_schema_missing_some_of_its_tables_fails_to_open_and_is_not_repaired(
    database: Database,
    dropped: str,
    missing: str,
) -> None:
    await database.admin.execute(dropped)
    with pytest.raises(PostgresException) as opening:
        async with database.store().open():
            pass

    assert str(opening.value) == f"Job store schema is incomplete, missing {missing}"
    with pytest.raises(PostgresException) as setup:
        await database.migrate()

    assert str(setup.value) == f"Job store schema is incomplete, missing {missing}"
    with pytest.raises(PostgresException, match="incomplete"):
        async with database.store().open():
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


def counted_claim_round_trips(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    # the candidate queries of the claims and the transaction blocks they open, in order
    counted: list[str] = []
    fetching: Any = asyncpg.Connection.fetch
    opening: Any = asyncpg.Connection.transaction

    async def fetch(self: Any, query: str, *args: Any, **kwargs: Any) -> Any:
        if query == jobs_module.JOB_CLAIM_CANDIDATE_STATEMENT:
            counted.append("candidates")

        return await fetching(self, query, *args, **kwargs)

    def transaction(self: Any, **options: Any) -> Any:
        counted.append("transaction")
        return opening(self, **options)

    monkeypatch.setattr(asyncpg.Connection, "fetch", fetch)
    monkeypatch.setattr(asyncpg.Connection, "transaction", transaction)
    return counted


async def held(database: Database, *identifiers: UUID) -> None:
    # locked as a claim of another session locks them, until the transaction of the admin ends
    await database.admin.execute(
        "SELECT 1 FROM haiway_jobs WHERE identifier = ANY($1::UUID[]) FOR UPDATE",
        list(identifiers),
    )


@pytest.mark.asyncio
async def test_claim_skips_the_jobs_other_claims_hold_within_one_transaction(
    database: Database,
    session: JobsStoreSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    recorded = [await session.record(JobSpawn(name="job", argument=ARGUMENT)) for _ in range(4)]
    async with database.admin.transaction():
        await held(database, *recorded[:3])
        counted = counted_claim_round_trips(monkeypatch)
        request = await claim(session)

    assert request is not None
    assert request.identifier == recorded[3]
    # every claim at once gets the same first candidate: the rows held are skipped by the lock
    # of the one transaction, not one transaction and candidate query after another
    assert counted == ["candidates", "transaction"]
    for identifier in recorded[:3]:
        assert await database.attempts(identifier) == []


@pytest.mark.asyncio
async def test_claim_skipping_the_jobs_other_claims_hold_keeps_the_order_across_names(
    database: Database,
    session: JobsStoreSession,
) -> None:
    a1 = await session.record(JobSpawn(name="a", argument=ARGUMENT))
    b1 = await session.record(JobSpawn(name="b", argument=ARGUMENT))
    a2 = await session.record(JobSpawn(name="a", argument=ARGUMENT))
    a3 = await session.record(JobSpawn(name="a", argument=ARGUMENT))
    limits = {"a": 60.0, "b": 60.0}
    async with database.admin.transaction():
        await held(database, a1, a2)
        requests = [await session.claim(JobClaim(runner=RUNNER, limits=limits)) for _ in range(3)]
        # every job claimable is held or claimed: the claim lost to other claims
        assert wakes_of(session).spread == 0.01

    assert [request.identifier if request else None for request in requests] == [b1, a3, None]
    request = await session.claim(JobClaim(runner=RUNNER, limits=limits))
    assert request is not None
    assert request.identifier == a1


@pytest.mark.asyncio
async def test_claim_never_takes_a_job_taken_after_its_candidate_query(
    database: Database,
    session: JobsStoreSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    first = await session.record(JobSpawn(name="job", argument=ARGUMENT))
    second = await session.record(JobSpawn(name="job", argument=ARGUMENT))
    fetching: Any = asyncpg.Connection.fetch
    taken: list[UUID] = []

    async def fetch(self: Any, query: str, *args: Any, **kwargs: Any) -> Any:
        rows = await fetching(self, query, *args, **kwargs)
        if query == jobs_module.JOB_CLAIM_CANDIDATE_STATEMENT and not taken:
            # claimed by another session and committed before the lock of this claim
            taken.append(rows[0]["identifier"])
            await database.admin.execute(
                "UPDATE haiway_jobs SET claimable = statement_timestamp() + interval '1 hour'"
                " WHERE identifier = $1",
                taken[0],
            )

        return rows

    monkeypatch.setattr(asyncpg.Connection, "fetch", fetch)
    request = await claim(session)

    assert taken == [first]
    assert request is not None
    assert request.identifier == second
    assert await database.attempts(first) == []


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
    async with (
        database.store(connections=16).open() as first,
        database.store(connections=16).open() as second,
    ):
        # the window of the load starts once both stores are open
        finish: float = asyncio.get_running_loop().time() + 2.0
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
    released = await database.admin.fetchval(
        "SELECT count(*) FROM haiway_jobs"
        " WHERE schedule IS NOT NULL AND status IN ('finished', 'failed')"
    )
    assert released > 0  # releases settled occurrences, not only the cancels of the changes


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


# waking


CLAIMABLE = "haiway_jobs_claimable"
SETTLED = "haiway_jobs_settled"


def wakes_of(session: JobsStoreSession) -> Any:
    # the waking of the session, which its waits are bound to
    awaiting: Any = session.claim_awaiting
    return awaiting.args[0]


async def listening_turns(
    session: JobsStoreSession,
    listening: bool,
    *,
    channel: str = CLAIMABLE,
) -> None:
    async with asyncio.timeout(5):
        while wakes_of(session).listening(channel) != listening:
            await asyncio.sleep(0.005)


def completed_reads(
    monkeypatch: pytest.MonkeyPatch,
    session: JobsStoreSession,
) -> dict[bool, asyncio.Event]:
    # set once a read of a wait for claimable jobs has completed, by whether the session listened
    # as it began: a change recorded after it is not seen until a wake asks for a read
    completed: dict[bool, asyncio.Event] = {True: asyncio.Event(), False: asyncio.Event()}
    reading: Any = jobs_module._PostgresJobs._claimable_delay

    async def read(self: Any, names: Sequence[str]) -> float | None:
        listening: bool = wakes_of(session).listening(CLAIMABLE)
        due: float | None = await reading(self, names)
        completed[listening].set()
        return due

    monkeypatch.setattr(jobs_module._PostgresJobs, "_claimable_delay", read)
    return completed


async def listener_pids(database: Database) -> list[int]:
    return [
        row["pid"]
        for row in await database.admin.fetch(
            "SELECT pid FROM pg_stat_activity WHERE application_name = $1"
            " AND query LIKE 'LISTEN %'",
            database.schema,
        )
    ]


async def relation_of(database: Database) -> int:
    # the oid of the jobs table of the schema of the test
    return await database.admin.fetchval("SELECT 'haiway_jobs'::regclass::oid")


def delay_of(payload: str, name: str) -> int:
    # the milliseconds of a claimable notification of the name
    milliseconds, _, notified = payload.partition(" ")
    assert notified == name
    return int(milliseconds)


def due_now(payload: str, name: str) -> bool:
    # claimable since the write, by the clock of the server as the notification was sent
    return -1000 < delay_of(payload, name) <= 0


class Notifications:
    """
    What the stores notify of the table of the test, without its oid, taken step by step
    through a listening connection of its own.
    """

    def __init__(self, listener: Any, session: JobsStoreSession, relation: int) -> None:
        self.listener: Any = listener
        self.session: JobsStoreSession = session
        self.relation: int = relation
        self.received: list[tuple[str, str]] = []

    def received_one(self, _connection: Any, _pid: int, channel: str, payload: str) -> None:
        # the tests running at the same time in other schemas notify the same channels, some of
        # them with payloads which do not parse
        relation, _, notified = payload.partition(" ")
        if relation == str(self.relation):
            self.received.append((channel, notified))

    async def of(self, *steps: Any) -> list[tuple[str, str]]:
        for step in steps:
            await step

        # the notifications committed are sent before the answer to a later statement
        await self.listener.execute("SELECT 1")
        await asyncio.sleep(0.05)
        taken: list[tuple[str, str]] = sorted(self.received)
        self.received.clear()
        return taken

    async def spawned(self, name: str = "job") -> UUID:
        identifier: UUID = await self.session.record(JobSpawn(name=name, argument=ARGUMENT))
        ((channel, payload),) = await self.of()
        assert channel == CLAIMABLE
        assert due_now(payload, name)
        return identifier

    async def claimed(self, identifier: UUID, runner: UUID, **limits: float) -> None:
        request = await self.session.claim(JobClaim(runner=runner, limits=limits or {"job": 60}))
        assert request is not None
        assert request.identifier == identifier
        assert await self.of() == []  # a claim makes the job claimable later only

    async def released(
        self,
        identifier: UUID,
        runner: UUID,
        outcome: JobReleaseOutcome,
    ) -> list[tuple[str, str]]:
        return await self.of(
            self.session.release(JobRelease(runner=runner, identifier=identifier, outcome=outcome))
        )


@pytest_asyncio.fixture
async def notifications(
    database: Database,
    session: JobsStoreSession,
) -> AsyncGenerator[Notifications]:
    listener: Any = await asyncpg.connect(database.dsn)
    try:
        notifications = Notifications(listener, session, await relation_of(database))
        for channel in (CLAIMABLE, SETTLED):
            await listener.add_listener(channel, notifications.received_one)

        yield notifications

    finally:
        await listener.close()


@pytest.mark.asyncio
async def test_store_notifies_a_recorded_job_and_its_settling_and_never_a_claim(
    notifications: Notifications,
) -> None:
    finished = await notifications.spawned()
    await notifications.claimed(finished, RUNNER)
    assert await notifications.released(finished, RUNNER, JobFinish(content="1")) == [
        (SETTLED, str(finished))
    ]
    failed = await notifications.spawned()
    await notifications.claimed(failed, RUNNER)
    assert await notifications.released(failed, RUNNER, JobFail(detail="E")) == [
        (SETTLED, str(failed))
    ]
    cancelled = await notifications.spawned()
    cancel = JobCancel(identifier=cancelled)
    assert await notifications.of(notifications.session.cancel(cancel)) == [
        (SETTLED, str(cancelled))
    ]
    assert await notifications.of(notifications.session.cancel(cancel)) == []


@pytest.mark.asyncio
async def test_store_notifies_a_job_claimable_sooner_and_never_later(
    database: Database,
    notifications: Notifications,
) -> None:
    sooner = await notifications.spawned()
    await notifications.claimed(sooner, RUNNER)
    ((channel, payload),) = await notifications.released(sooner, RUNNER, JobRetry(delay=0.5))
    assert channel == CLAIMABLE
    assert 0 < delay_of(payload, "job") <= 500
    later = await notifications.spawned("later")
    await notifications.claimed(later, OTHER, later=1.0)
    assert await notifications.released(later, OTHER, JobRetry(delay=30.0)) == []
    returned = await notifications.spawned("returned")
    await notifications.claimed(returned, RUNNER, returned=60.0)
    ((channel, payload),) = await notifications.released(returned, RUNNER, JobReturn())
    assert channel == CLAIMABLE
    assert due_now(payload, "returned")

    # a claim past its deadline - made earlier by SQL, which notifies nobody: only a store sends
    # notifications - claimed again and finished late
    late = await notifications.spawned("late")
    await notifications.claimed(late, RUNNER, late=60.0)
    assert await notifications.of(database.expire(late)) == []
    await notifications.claimed(late, OTHER, late=60.0)
    assert await notifications.released(late, RUNNER, JobFinish(content="1")) == [
        (SETTLED, str(late))
    ]


@pytest.mark.asyncio
async def test_store_notifies_the_occurrences_of_schedules(
    notifications: Notifications,
) -> None:
    session: JobsStoreSession = notifications.session
    created = await session.schedule(put("k", name="timed", delay=5.0))
    ((channel, payload),) = await notifications.of()
    assert channel == CLAIMABLE
    assert 4000 < delay_of(payload, "timed") <= 5000
    assert await notifications.of(session.schedule(put("k", name="timed", delay=5.0))) == []

    replaced = await session.schedule(put("k", name="timed", argument='{"a": 2}', delay=5.0))
    assert replaced.occurrence != created.occurrence
    ((channel, payload), cancelled) = await notifications.of()
    assert cancelled == (SETTLED, str(created.occurrence))
    assert channel == CLAIMABLE
    assert 4000 < delay_of(payload, "timed") <= 5000

    chained = await session.schedule(put("c", name="chained", period=60.0))
    ((channel, payload),) = await notifications.of()
    assert channel == CLAIMABLE
    assert due_now(payload, "chained")
    await notifications.claimed(chained.occurrence, RUNNER, chained=60.0)
    ((channel, payload), settled) = await notifications.released(
        chained.occurrence, RUNNER, JobFinish(content="1")
    )
    assert settled == (SETTLED, str(chained.occurrence))
    assert channel == CLAIMABLE
    assert 50_000 < delay_of(payload, "chained") <= 60_000

    # a cancellation of the occurrence records its successor as well, at the grid point after
    (successor,) = await session.schedules(
        JobSchedulesQuery(keys={"c"}, pagination=Pagination.of(limit=1))
    )
    ((channel, payload), settled) = await notifications.of(
        session.cancel(JobCancel(identifier=successor.occurrence))
    )
    assert settled == (SETTLED, str(successor.occurrence))
    assert channel == CLAIMABLE
    assert 60_000 < delay_of(payload, "chained") <= 120_000
    assert await notifications.of(session.cancel(JobCancel(identifier=successor.occurrence))) == []

    assert await notifications.of(session.unschedule(JobScheduleDrop(key="k"))) == [
        (SETTLED, str(replaced.occurrence))
    ]
    assert await notifications.of(session.unschedule(JobScheduleDrop(key="k"))) == []


@pytest.mark.asyncio
async def test_failed_notification_keeps_the_write_and_logs_the_error_type_only(
    database: Database,
    notifications: Notifications,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # fails with an error whose message quotes the name it was given
    monkeypatch.setattr(
        jobs_module,
        "JOBS_NOTIFY_STATEMENT",
        "SELECT n.name::INTEGER FROM unnest($1::UUID[], $2::TEXT[], $3::TIMESTAMPTZ[])"
        " AS n (identifier, name, claimable)",
    )
    session: JobsStoreSession = notifications.session
    identifier = await session.record(JobSpawn(name="secret-name", argument=ARGUMENT))
    assert (await database.job(identifier))["status"] == "pending"
    await session.cancel(JobCancel(identifier=identifier))
    assert (await database.job(identifier))["status"] == "cancelled"
    assert await notifications.of() == []

    failures = [
        record.getMessage()
        for record in caplog.records
        if record.getMessage().startswith("Job store failed to notify")
    ]
    assert (
        failures
        == [
            "Job store failed to notify the waits of a change, they notice it by their bound:"
            " PostgresException"
        ]
        * 2
    )
    assert not any("secret" in record.getMessage() for record in caplog.records)
    assert all(record.exc_info is None for record in caplog.records)


@pytest.mark.asyncio
async def test_writes_of_a_polling_store_wake_the_waits_of_a_listening_one(
    database: Database,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # stores of either waking share the database: each one notifies whatever it listens to
    monkeypatch.setattr(jobs_module, "_POLL_DELAY_MIN", 60.0)
    monkeypatch.setattr(jobs_module, "_POLL_DELAY_MAX", 60.0)
    async with (
        database.store().open() as session,
        database.store(waking="polling").open() as polling,
    ):
        identifier = await polling.record(JobSpawn(name="other", argument=ARGUMENT))
        claiming = asyncio.create_task(session.await_claimable(JobClaimWait(names={"job"})))
        waiting = asyncio.create_task(session.await_outcome(JobOutcomeWait(identifier=identifier)))
        await listening_turns(session, True)
        await listening_turns(session, True, channel=SETTLED)
        await asyncio.sleep(0.1)  # the reads once listening
        assert not claiming.done()
        assert not waiting.done()

        await polling.cancel(JobCancel(identifier=identifier))
        assert await asyncio.wait_for(waiting, 2) == JobCancelled(
            name="other", identifier=identifier
        )
        await polling.record(JobSpawn(name="job", argument=ARGUMENT))
        await asyncio.wait_for(claiming, 2)


@pytest.mark.asyncio
async def test_wait_reads_again_once_listening_again_and_finds_a_job_recorded_meanwhile(
    database: Database,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO)
    # reads only when woken: a job recorded while the connection is lost notifies nobody, and
    # nothing is replayed once it listens again
    monkeypatch.setattr(jobs_module, "_POLL_DELAY_MIN", 60.0)
    monkeypatch.setattr(jobs_module, "_POLL_DELAY_MAX", 60.0)
    monkeypatch.setattr(jobs_module, "_RECONNECT_DELAY_MIN", 0.5)
    async with database.store().open() as session:
        reads = completed_reads(monkeypatch, session)
        waiting = asyncio.create_task(session.await_claimable(JobClaimWait(names={"job"})))
        await listening_turns(session, True)
        await asyncio.wait_for(reads[True].wait(), 5)
        reads[False].clear()  # the first read, before it listened
        (pid,) = await listener_pids(database)
        assert await database.admin.fetchval("SELECT pg_terminate_backend($1)", pid)
        await listening_turns(session, False)
        # the read the loss asks for is over: the job recorded after it is found by the one once
        # it listens again only
        await asyncio.wait_for(reads[False].wait(), 5)
        identifier = await database.admin.fetchval(
            "INSERT INTO haiway_jobs (identifier, name, argument, status, created, claimable)"
            " VALUES ($1, 'job', '{}', 'pending', now(), now()) RETURNING identifier",
            uuid4(),
        )
        await asyncio.sleep(0.1)
        assert not waiting.done()

        await asyncio.wait_for(waiting, 5)
        assert wakes_of(session).listening(CLAIMABLE)
        assert await listener_pids(database) != [pid]
        request = await claim(session)
        assert request is not None
        assert request.identifier == identifier

    logged = [record.getMessage() for record in caplog.records]
    assert (
        "Job store stopped listening: connection closed, waits read the store periodically until"
        " it listens again" in logged
    )
    assert "Job store listening again after 1 failures" in logged


async def connections_of(database: Database) -> int:
    # the connections of the stores and pools of the test, the admin connection aside
    return await database.admin.fetchval(
        "SELECT count(*) FROM pg_stat_activity WHERE application_name = $1",
        database.schema,
    )


async def exhausted(pool: PostgresConnectionPool) -> None:
    # one more connection is taken from the pool and no other is left meanwhile
    async with pool.acquire_connection():
        with pytest.raises(PostgresException, match="Failed to acquire Postgres connection"):
            async with pool.acquire_connection():
                pass


@pytest.mark.asyncio
async def test_listening_connection_is_one_of_the_pool(
    database: Database,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pool = PostgresConnectionPool.of(
        database.dsn,
        connection_limit=2,
        acquire_timeout=0.5,
        connection_reset="minimal",
    )
    async with PostgresJobStore(pool).open() as session:
        reads = completed_reads(monkeypatch, session)
        waiting = asyncio.create_task(session.await_claimable(JobClaimWait(names={"job"})))
        await listening_turns(session, True)
        await asyncio.wait_for(reads[True].wait(), 5)  # the read of the wait once it listens
        await exhausted(pool)
        assert len(await listener_pids(database)) == 1
        assert await connections_of(database) <= 2

        await session.record(JobSpawn(name="job", argument=ARGUMENT))
        await asyncio.wait_for(waiting, 2)


@pytest.mark.asyncio
async def test_listening_connection_lost_is_replaced_by_one_of_the_pool(
    database: Database,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(jobs_module, "_POLL_DELAY_MIN", 60.0)
    monkeypatch.setattr(jobs_module, "_POLL_DELAY_MAX", 60.0)
    monkeypatch.setattr(jobs_module, "_RECONNECT_DELAY_MIN", 0.05)
    pool = PostgresConnectionPool.of(
        database.dsn,
        connection_limit=2,
        acquire_timeout=0.5,
        connection_reset="minimal",
    )
    async with PostgresJobStore(pool).open() as session:
        reads = completed_reads(monkeypatch, session)
        waiting = asyncio.create_task(session.await_claimable(JobClaimWait(names={"job"})))
        await listening_turns(session, True)
        await asyncio.wait_for(reads[True].wait(), 5)
        reads[True].clear()
        (pid,) = await listener_pids(database)
        assert await database.admin.fetchval("SELECT pg_terminate_backend($1)", pid)
        await listening_turns(session, False)
        await listening_turns(session, True)
        await asyncio.wait_for(reads[True].wait(), 5)  # the read once it listens again
        assert await listener_pids(database) != [pid]
        await exhausted(pool)
        assert await connections_of(database) <= 2
        assert not waiting.done()

        await session.record(JobSpawn(name="job", argument=ARGUMENT))
        await asyncio.wait_for(waiting, 2)  # notified through the new connection


@pytest.mark.asyncio
async def test_listening_connection_returns_to_the_pool_listening_to_nothing(
    database: Database,
) -> None:
    # a minimal reset keeps what a session listens to, so the release has to end it
    pool = PostgresConnectionPool.of(database.dsn, connection_limit=1, connection_reset="minimal")
    async with pool:
        listening: Any
        async with pool.acquire_listening_connection() as listening:
            await listening.execute('LISTEN "haiway_test"')
            listened: int = await listening.fetchval("SELECT pg_backend_pid()")

        async with pool.acquire_connection() as connection:
            (row,) = await connection.fetch(
                "SELECT pg_backend_pid() AS pid, array(SELECT pg_listening_channels()) AS channels"
            )

    assert row["pid"] == listened
    assert row["channels"] == []


def terminations(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    # the backends of the connections terminated from now on, rather than closed gracefully
    terminated: list[int] = []
    terminating: Any = asyncpg.Connection.terminate

    def terminate(self: Any) -> None:
        terminated.append(self.get_server_pid())
        terminating(self)

    monkeypatch.setattr(asyncpg.Connection, "terminate", terminate)
    return terminated


@pytest.mark.asyncio
async def test_closing_a_session_returns_its_listening_connection_listening_to_nothing(
    database: Database,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    recwarn: pytest.WarningsRecorder,
) -> None:
    # what the server last ran on the listening connection once its context was left normally
    returned: list[asyncpg.Record] = []
    acquiring: Any = PostgresConnectionPool.acquire_listening_connection

    @asynccontextmanager
    async def acquire(self: PostgresConnectionPool) -> AsyncGenerator[Any]:
        async with acquiring(self) as connection:
            pid: int = connection.get_server_pid()
            yield connection

        returned.append(
            await database.admin.fetchrow(
                "SELECT pid, state, query FROM pg_stat_activity WHERE pid = $1", pid
            )
        )

    monkeypatch.setattr(PostgresConnectionPool, "acquire_listening_connection", acquire)
    terminated = terminations(monkeypatch)
    async with database.store().open() as session:
        identifier = await session.record(JobSpawn(name="other", argument=ARGUMENT))
        claiming = asyncio.create_task(session.await_claimable(JobClaimWait(names={"job"})))
        waiting = asyncio.create_task(session.await_outcome(JobOutcomeWait(identifier=identifier)))
        await listening_turns(session, True)
        await listening_turns(session, True, channel=SETTLED)
        (pid,) = await listener_pids(database)
        for task in (claiming, waiting):
            task.cancel()

        await asyncio.gather(claiming, waiting, return_exceptions=True)

    # alive and idle after UNLISTEN *, then closed with the pool: a terminated backend is gone
    assert [(row["pid"], row["state"], row["query"]) for row in returned] == [
        (pid, "idle", "UNLISTEN *")
    ]
    assert pid not in terminated
    assert not [record for record in caplog.records if record.levelno >= logging.WARNING]
    assert not [warning for warning in recwarn if "listener" in str(warning.message)]


@pytest.mark.asyncio
async def test_closing_a_session_cancelled_terminates_its_listening_connection(
    database: Database,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    unlistening = asyncio.Event()

    class _Unanswered:
        """A listening connection whose UNLISTEN of a channel is never answered."""

        def __init__(self, connection: Any) -> None:
            self.connection: Any = connection

        def __getattr__(self, name: str) -> Any:
            return getattr(self.connection, name)

        async def remove_listener(self, channel: str, callback: Any) -> None:
            unlistening.set()
            await asyncio.Event().wait()

    acquiring: Any = PostgresConnectionPool.acquire_listening_connection

    @asynccontextmanager
    async def acquire(self: PostgresConnectionPool) -> AsyncGenerator[Any]:
        async with acquiring(self) as connection:
            yield _Unanswered(connection)

    monkeypatch.setattr(PostgresConnectionPool, "acquire_listening_connection", acquire)
    terminated = terminations(monkeypatch)
    listening: asyncio.Future[int] = asyncio.get_running_loop().create_future()
    ending = asyncio.Event()

    async def opened() -> None:
        async with database.store().open() as session:
            claiming = asyncio.create_task(session.await_claimable(JobClaimWait(names={"job"})))
            await listening_turns(session, True)
            (pid,) = await listener_pids(database)
            claiming.cancel()
            await asyncio.gather(claiming, return_exceptions=True)
            listening.set_result(pid)
            await ending.wait()

    running = asyncio.create_task(opened())
    try:
        async with asyncio.timeout(10):
            await asyncio.wait((listening, running), return_when=asyncio.FIRST_COMPLETED)

        if running.done():  # ended before it listened: its exception, not a wait
            running.result()

        pid: int = listening.result()
        ending.set()
        await asyncio.wait_for(unlistening.wait(), 5)  # the session closing
        running.cancel()
        with pytest.raises(asyncio.CancelledError):
            await running

    finally:
        running.cancel()
        await asyncio.gather(running, return_exceptions=True)

    assert pid in terminated


@pytest.mark.asyncio
async def test_listening_cancelled_from_outside_terminates_its_connection(
    database: Database,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    terminated = terminations(monkeypatch)
    async with database.store().open() as session:
        claiming = asyncio.create_task(session.await_claimable(JobClaimWait(names={"job"})))
        await listening_turns(session, True)
        (pid,) = await listener_pids(database)
        supervisor = wakes_of(session)._state.supervisor
        supervisor.cancel()
        await asyncio.wait((supervisor,))
        assert pid in terminated
        claiming.cancel()
        await asyncio.gather(claiming, return_exceptions=True)


class _Proxy:
    """Forwards connections to the database, and stops forwarding those listening when frozen."""

    def __init__(self, database: Database) -> None:
        self.database: Database = database
        # the proxy is plain TCP, transparent to the protocol: whatever host the tests run against
        parts = urlsplit(database.dsn)
        self.host: str = parts.hostname or "localhost"
        self.port: int = parts.port or 5432
        self.listening: list[asyncio.Event] = []  # the freezes of the connections which listen
        self.tasks: set[asyncio.Task[None]] = set()
        self.writers: list[asyncio.StreamWriter] = []

    async def started(self) -> str:
        # the dsn of the database through the proxy
        self.server = await asyncio.start_server(self.connected, "127.0.0.1", 0)
        port: int = self.server.sockets[0].getsockname()[1]
        parts = urlsplit(self.database.dsn)
        query = [*parse_qsl(parts.query), ("sslmode", "disable")]  # what the proxy reads
        return urlunsplit(
            parts._replace(
                netloc=f"{parts.username}:{parts.password}@127.0.0.1:{port}",
                query=urlencode(query),
            )
        )

    async def connected(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        upstream_reader, upstream_writer = await asyncio.open_connection(self.host, self.port)
        self.writers.extend((writer, upstream_writer))
        frozen = asyncio.Event()
        for source, target, watching in (
            (reader, upstream_writer, True),
            (upstream_reader, writer, False),
        ):
            task = asyncio.create_task(self.pump(source, target, frozen, watching=watching))
            self.tasks.add(task)
            task.add_done_callback(self.tasks.discard)

    async def pump(
        self,
        source: asyncio.StreamReader,
        target: asyncio.StreamWriter,
        frozen: asyncio.Event,
        *,
        watching: bool,
    ) -> None:
        while data := await source.read(65536):
            if watching and b'LISTEN "haiway' in data and frozen not in self.listening:
                self.listening.append(frozen)

            if frozen.is_set():
                await asyncio.Event().wait()  # silently dropped: nothing passes any more

            target.write(data)
            await target.drain()

        target.close()

    def freeze(self) -> None:
        for frozen in self.listening:
            frozen.set()

    async def close(self) -> None:
        self.server.close()
        for task in self.tasks:
            task.cancel()

        for writer in self.writers:
            writer.close()


@pytest.mark.asyncio
async def test_listening_connection_dropped_silently_is_replaced_once_a_probe_times_out(
    database: Database,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO)
    monkeypatch.setattr(jobs_module, "_POLL_DELAY_MIN", 60.0)
    monkeypatch.setattr(jobs_module, "_POLL_DELAY_MAX", 60.0)
    monkeypatch.setattr(jobs_module, "_PROBE_INTERVAL", 0.2)
    monkeypatch.setattr(jobs_module, "_PROBE_TIMEOUT", 0.2)
    monkeypatch.setattr(jobs_module, "_RECONNECT_DELAY_MIN", 0.05)
    proxy = _Proxy(database)
    dsn = await proxy.started()
    try:
        async with PostgresJobStore(PostgresConnectionPool.of(dsn, connection_limit=2)).open() as (
            session
        ):
            waiting = asyncio.create_task(session.await_claimable(JobClaimWait(names={"job"})))
            await listening_turns(session, True)
            await asyncio.sleep(0.5)  # probes answered meanwhile keep it
            assert wakes_of(session).listening(CLAIMABLE)
            assert len(proxy.listening) == 1

            proxy.freeze()
            await listening_turns(session, False)
            await listening_turns(session, True)
            assert len(proxy.listening) == 2
            assert not waiting.done()

            await session.record(JobSpawn(name="job", argument=ARGUMENT))
            await asyncio.wait_for(waiting, 2)  # notified through the new connection

    finally:
        await proxy.close()

    logged = [record.getMessage() for record in caplog.records]
    assert (
        "Job store stopped listening: TimeoutError, waits read the store periodically until"
        " it listens again" in logged
    )
    assert "Job store listening again after 1 failures" in logged


@pytest.mark.asyncio
async def test_listening_connection_dropped_silently_while_it_listens_is_replaced(
    database: Database,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # a LISTEN which is never answered holds up no probe: bounded as a probe is
    monkeypatch.setattr(jobs_module, "_POLL_DELAY_MIN", 60.0)
    monkeypatch.setattr(jobs_module, "_POLL_DELAY_MAX", 60.0)
    monkeypatch.setattr(jobs_module, "_PROBE_TIMEOUT", 0.2)
    monkeypatch.setattr(jobs_module, "_RECONNECT_DELAY_MIN", 0.05)
    proxy = _Proxy(database)
    dsn = await proxy.started()
    try:
        async with PostgresJobStore(PostgresConnectionPool.of(dsn, connection_limit=2)).open() as (
            session
        ):
            claiming = asyncio.create_task(session.await_claimable(JobClaimWait(names={"job"})))
            await listening_turns(session, True)
            proxy.freeze()
            identifier = await session.record(JobSpawn(name="other", argument=ARGUMENT))
            waiting = asyncio.create_task(
                session.await_outcome(JobOutcomeWait(identifier=identifier))
            )
            await listening_turns(session, True, channel=SETTLED)
            assert len(proxy.listening) == 2
            assert wakes_of(session).listening(CLAIMABLE)

            await session.cancel(JobCancel(identifier=identifier))
            await asyncio.wait_for(waiting, 2)  # notified through the new connection
            await session.record(JobSpawn(name="job", argument=ARGUMENT))
            await asyncio.wait_for(claiming, 2)

    finally:
        await proxy.close()


@pytest.mark.asyncio
async def test_notification_which_does_not_parse_wakes_a_wait_to_read(
    database: Database,
    session: JobsStoreSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # listening: the store is read again only once a notification asks for it
    reads = completed_reads(monkeypatch, session)
    waiting = asyncio.create_task(session.await_claimable(JobClaimWait(names={"job"})))
    await listening_turns(session, True)
    await asyncio.wait_for(reads[True].wait(), 5)  # the read once it listens is over
    # recorded by SQL outside of a store, which notifies nobody: only a forged notification tells
    await database.admin.execute(
        "INSERT INTO haiway_jobs (identifier, name, argument, status, created, claimable)"
        " VALUES ($1, 'job', '{}', 'pending', now(), now())",
        uuid4(),
    )

    await asyncio.sleep(0.2)
    assert not waiting.done()

    # of its own table, which the waits of the tests running at the same time in other schemas
    # drop - one without the oid of a table, which wakes every wait, is tested without a server
    await database.admin.execute(f"NOTIFY {CLAIMABLE}, '{await relation_of(database)} forged'")
    await asyncio.wait_for(waiting, 2)


@pytest.mark.asyncio
async def test_outcome_wait_listens_to_the_settled_channel_only_when_needed(
    database: Database,
    session: JobsStoreSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(jobs_module, "_POLL_DELAY_MIN", 60.0)
    monkeypatch.setattr(jobs_module, "_POLL_DELAY_MAX", 60.0)
    identifier = await session.record(JobSpawn(name="job", argument=ARGUMENT))
    waiting = asyncio.create_task(session.await_outcome(JobOutcomeWait(identifier=identifier)))
    await listening_turns(session, True, channel=SETTLED)
    assert not wakes_of(session).listening(CLAIMABLE)

    claiming = asyncio.create_task(session.await_claimable(JobClaimWait(names={"other"})))
    await listening_turns(session, True)
    assert wakes_of(session).listening(SETTLED)
    assert len(await listener_pids(database)) == 1  # one connection listens to both

    await session.cancel(JobCancel(identifier=identifier))
    assert await asyncio.wait_for(waiting, 2) == JobCancelled(name="job", identifier=identifier)
    await session.record(JobSpawn(name="other", argument=ARGUMENT))
    await asyncio.wait_for(claiming, 2)


@pytest.mark.asyncio
async def test_polling_store_never_listens(database: Database) -> None:
    async with database.store(waking="polling").open() as session:
        identifier = await session.record(JobSpawn(name="job", argument=ARGUMENT))
        await asyncio.wait_for(session.await_claimable(JobClaimWait(names={"job"})), 2)
        waiting = asyncio.create_task(session.await_outcome(JobOutcomeWait(identifier=identifier)))
        await asyncio.sleep(0.2)
        await session.cancel(JobCancel(identifier=identifier))
        await asyncio.wait_for(waiting, 3)
        assert await listener_pids(database) == []
        assert not wakes_of(session).listening(CLAIMABLE)


@pytest.mark.parametrize("delay", [0.001 * step for step in range(20)])
@pytest.mark.asyncio
async def test_closing_the_session_while_connecting_leaves_no_connection(
    database: Database,
    delay: float,
) -> None:
    # closed at a point of the connecting: the delay of the case
    async with database.store().open() as session:
        waiting = asyncio.create_task(session.await_claimable(JobClaimWait(names={"job"})))
        await asyncio.sleep(delay)

    with pytest.raises(PostgresException, match=r"^Job store session is closed$"):
        await waiting

    async with asyncio.timeout(5):
        while await database.admin.fetchval(
            "SELECT count(*) FROM pg_stat_activity WHERE application_name = $1",
            database.schema,
        ):
            await asyncio.sleep(0.01)


@pytest.mark.parametrize("waking", ("notifications", "polling"))
@pytest.mark.asyncio
async def test_job_wait_outliving_its_scope_raises_jobs_missing_at_once(
    database: Database,
    waking: Literal["notifications", "polling"],
) -> None:
    async with Jobs.scope(store=database.store(waking=waking), concurrency_limit=0):
        job = await Jobs.spawn(waited, WaitArgument())
        waiting = asyncio.create_task(job.wait())
        await asyncio.sleep(0.2)
        assert not waiting.done()

    with pytest.raises(JobsMissing):
        await asyncio.wait_for(waiting, 1)


class WaitArgument(State):
    n: int = 0


@Jobs.register(name="pg_waited")
async def waited(argument: WaitArgument) -> WaitArgument:
    return argument


@pytest.mark.asyncio
async def test_claim_losing_its_candidates_spreads_the_reads_until_a_claim_wins(
    database: Database,
    session: JobsStoreSession,
) -> None:
    identifier = await session.record(JobSpawn(name="job", argument=ARGUMENT))
    async with database.admin.transaction():
        # held by a claim of another session
        await database.admin.execute(
            "SELECT 1 FROM haiway_jobs WHERE identifier = $1 FOR UPDATE", identifier
        )
        assert await claim(session) is None
        assert wakes_of(session).spread == 0.01
        assert await claim(session) is None
        assert wakes_of(session).spread == 0.02

    assert await claim(session, name="none") is None  # nothing there is no contention
    assert wakes_of(session).spread == 0.02
    request = await claim(session)
    assert request is not None
    assert wakes_of(session).spread == 0.0


class _FixedRandom:
    # the part of every spread a wait reads after, and the spreads it was drawn from
    def __init__(self) -> None:
        self.spreads: list[float] = []

    def uniform(self, low: float, high: float) -> float:
        self.spreads.append(high)
        return 0.3


@pytest.mark.asyncio
async def test_wait_of_a_session_losing_claims_reads_after_a_part_of_the_spread(
    database: Database,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    random = _FixedRandom()
    monkeypatch.setattr(jobs_module, "SystemRandom", lambda: random)
    async with database.store().open() as session, database.store().open() as winning:
        reads = completed_reads(monkeypatch, session)
        wakes_of(session).contended()
        waiting = asyncio.create_task(session.await_claimable(JobClaimWait(names={"job"})))
        await listening_turns(session, True)
        await asyncio.wait_for(reads[True].wait(), 5)  # the read of the wait once it listens

        # taken by another session before the read: the wait goes on - recorded by SQL, which
        # notifies nobody, and told of once claimed, so the claim comes first however long it takes
        await database.admin.execute(
            "INSERT INTO haiway_jobs (identifier, name, argument, status, created, claimable)"
            " VALUES ($1, 'job', '{}', 'pending', now(), now())",
            uuid4(),
        )
        assert await claim(winning) is not None
        await database.admin.execute(f"NOTIFY {CLAIMABLE}, '{await relation_of(database)} 0 job'")
        async with asyncio.timeout(5):  # woken, and pausing for its part of the spread
            while not random.spreads:
                await asyncio.sleep(0.005)

        await asyncio.sleep(0.5)  # read after the part of the spread
        assert random.spreads == [0.01]
        assert not waiting.done()

        # still due at the read
        loop = asyncio.get_running_loop()
        recorded = loop.time()
        await winning.record(JobSpawn(name="job", argument=ARGUMENT))
        await asyncio.wait_for(waiting, 2)
        assert loop.time() - recorded >= 0.3

        # a session whose claims win waits for no spread: no part of one is drawn, which a
        # bound of the time would tell only on an idle machine
        drawn: int = len(random.spreads)
        leading = asyncio.create_task(winning.await_claimable(JobClaimWait(names={"next"})))
        await listening_turns(winning, True)
        await session.record(JobSpawn(name="next", argument=ARGUMENT))
        await asyncio.wait_for(leading, 2)
        assert len(random.spreads) == drawn


@pytest.mark.asyncio
async def test_wait_of_a_session_losing_claims_reads_after_a_part_of_the_spread_at_a_due_time(
    database: Database,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(jobs_module, "SystemRandom", _FixedRandom)
    async with database.store().open() as session:
        other = asyncio.create_task(session.await_claimable(JobClaimWait(names={"other"})))
        await listening_turns(session, True)
        await session.record(JobSpawn(name="job", argument=ARGUMENT))
        loop = asyncio.get_running_loop()
        # before the claim: its deadline is set by the server, whose answer may come late
        claimed: float = loop.time()
        assert await claim(session, time_limit=0.3) is not None  # claimable again at its deadline
        wakes_of(session).contended()
        # every session waiting for the job is woken by the same timer
        await asyncio.wait_for(session.await_claimable(JobClaimWait(names={"job"})), 3)
        assert loop.time() - claimed >= 0.3 + 0.3
        other.cancel()


def backed_off(session: JobsStoreSession) -> None:
    # as after reads finding nothing for a while: the next read 0.8 seconds on, then 1.6 after it
    for _ in range(5):
        wakes_of(session).claim_pacing.missed()


@pytest.mark.asyncio
async def test_wait_of_a_closed_polling_session_backed_off_raises_at_once(
    database: Database,
) -> None:
    async with database.store(waking="polling").open() as session:
        backed_off(session)

    async with asyncio.timeout(0.5):  # not after the backoff of 0.8 seconds
        with pytest.raises(PostgresException, match=r"^Job store session is closed$"):
            await session.await_claimable(JobClaimWait(names={"job"}))


@pytest.mark.asyncio
async def test_wait_seeing_a_job_due_which_its_claim_loses_keeps_the_backoff_of_its_reads(
    database: Database,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with (
        database.store(waking="polling").open() as session,
        database.store(waking="polling").open() as winning,
    ):
        backed_off(session)
        await session.record(JobSpawn(name="job", argument=ARGUMENT))
        # read by the backoff, 0.8 seconds on, which sees the job due
        await asyncio.wait_for(session.await_claimable(JobClaimWait(names={"job"})), 2)
        assert await claim(winning) is not None  # taken by another session
        reads: list[str] = counted_reads(monkeypatch)
        assert await claim(session) is None
        waiting = asyncio.create_task(session.await_claimable(JobClaimWait(names={"job"})))
        await asyncio.sleep(0.5)
        # the claim alone, counted as a read finding nothing: the next read 1.6 seconds after it -
        # not at once and 0.05, 0.15 and 0.35 seconds after
        assert len(reads) == 1
        assert not waiting.done()
        waiting.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiting


@pytest.mark.asyncio
async def test_claim_getting_a_job_resets_the_backoff_of_the_reads_of_the_waits(
    database: Database,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with database.store(waking="polling").open() as session:
        backed_off(session)
        await session.record(JobSpawn(name="job", argument=ARGUMENT))
        reads: list[str] = counted_reads(monkeypatch)
        assert await claim(session) is not None
        waiting = asyncio.create_task(session.await_claimable(JobClaimWait(names={"job"})))
        await asyncio.sleep(0.7)
        # the claim, then reads at once and 0.05, 0.15 and 0.35 seconds after - backed off, the
        # next read would come 1.6 seconds on
        assert len(reads) >= 4
        assert not waiting.done()
        waiting.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiting


@pytest.mark.asyncio
async def test_claim_getting_a_job_while_listening_keeps_the_backoff_of_the_reads_asked_for(
    database: Database,
    session: JobsStoreSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    waiting = asyncio.create_task(session.await_claimable(JobClaimWait(names={"other"})))
    await listening_turns(session, True)
    await asyncio.sleep(0.1)  # the read once listening
    backed_off(session)
    await session.record(JobSpawn(name="job", argument=ARGUMENT))
    assert await claim(session) is not None
    reads: list[str] = counted_reads(monkeypatch)
    relation: int = await relation_of(database)
    assert await flooded(database, CLAIMABLE, str(relation)) > 50
    # 0.8 seconds after the backoff began, then 1.6 seconds after it - not at once and 0.05,
    # 0.15, 0.35 and 0.75 seconds after the claim
    assert len(reads) <= 1
    assert not waiting.done()
    waiting.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiting


@pytest.mark.asyncio
async def test_notifications_of_another_schema_neither_wake_nor_end_the_waits(
    database: Database,
    elsewhere: Database,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    woken: list[Any] = []
    waking: Any = jobs_module._Waiter.wake

    def wake(self: Any, cause: Any, /) -> None:
        woken.append(cause)
        waking(self, cause)

    monkeypatch.setattr(jobs_module._Waiter, "wake", wake)
    # the notifications of runs of the tests in other schemas which do not parse, which wake
    # every wait - those of other tables, which parse, are what this test is about
    monkeypatch.setattr(jobs_module._Wakes, "_wake_unparsed", lambda self, channel: None)
    async with database.store().open() as session, elsewhere.store().open() as other:
        identifier = await session.record(JobSpawn(name="other", argument=ARGUMENT))
        claiming = asyncio.create_task(session.await_claimable(JobClaimWait(names={"job"})))
        waiting = asyncio.create_task(session.await_outcome(JobOutcomeWait(identifier=identifier)))
        await listening_turns(session, True)
        await listening_turns(session, True, channel=SETTLED)
        await asyncio.sleep(0.1)  # the reads once listening
        woken.clear()

        # the name waited for and the job waited for, in a table of the same name elsewhere
        await other.record(JobSpawn(name="job", argument=ARGUMENT))
        await elsewhere.admin.execute(
            "INSERT INTO haiway_jobs (identifier, name, argument, status, created, claimable)"
            " VALUES ($1, 'other', '{}', 'pending', now(), now())",
            identifier,
        )
        await other.cancel(JobCancel(identifier=identifier))
        await asyncio.sleep(0.3)
        assert woken == []
        assert not claiming.done()
        assert not waiting.done()

        await session.cancel(JobCancel(identifier=identifier))
        assert await asyncio.wait_for(waiting, 2) == JobCancelled(
            name="other", identifier=identifier
        )
        await session.record(JobSpawn(name="job", argument=ARGUMENT))
        await asyncio.wait_for(claiming, 2)


def counted_reads(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    # the connections acquired for a read of a wait, a claim or another operation
    reads: list[str] = []
    acquiring: Any = PostgresConnectionPool.acquire_connection

    def acquire(self: Any, *, cancelled_fetch: str = "release") -> Any:
        reads.append(cancelled_fetch)
        return acquiring(self, cancelled_fetch=cancelled_fetch)

    monkeypatch.setattr(PostgresConnectionPool, "acquire_connection", acquire)
    return reads


async def flooded(database: Database, channel: str, *payloads: str) -> int:
    # sends the payloads in turn for a second, returns how many were sent
    loop = asyncio.get_running_loop()
    ending: float = loop.time() + 1.0
    sent: int = 0
    while loop.time() < ending:
        payload: str = payloads[sent % len(payloads)].format(sent)
        await database.admin.execute("SELECT pg_notify($1, $2)", channel, payload)
        sent += 1
        await asyncio.sleep(0.005)

    return sent


@pytest.mark.asyncio
async def test_notifications_asking_for_reads_read_a_claimable_wait_by_the_backoff(
    database: Database,
    session: JobsStoreSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reads: list[str] = counted_reads(monkeypatch)
    waiting = asyncio.create_task(session.await_claimable(JobClaimWait(names={"job"})))
    await listening_turns(session, True)
    await asyncio.sleep(0.1)  # the read once listening
    reads.clear()

    relation: int = await relation_of(database)
    # of its own table, which the waits of the tests running at the same time drop
    sent: int = await flooded(database, CLAIMABLE, str(relation), f"{relation} soon job")
    assert sent > 50
    # 0.05, 0.1, 0.2 and 0.4 seconds after the read before at the least
    assert len(reads) <= 4
    assert not waiting.done()

    await session.record(JobSpawn(name="job", argument=ARGUMENT))
    await asyncio.wait_for(waiting, 2)  # due now, by its notification


@pytest.mark.asyncio
async def test_notifications_asking_for_reads_read_an_outcome_wait_by_the_backoff(
    database: Database,
    session: JobsStoreSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    identifier = await session.record(JobSpawn(name="job", argument=ARGUMENT))
    reads: list[str] = counted_reads(monkeypatch)
    waiting = asyncio.create_task(session.await_outcome(JobOutcomeWait(identifier=identifier)))
    await listening_turns(session, True, channel=SETTLED)
    await asyncio.sleep(0.1)  # the read once listening
    reads.clear()

    relation: int = await relation_of(database)
    sent: int = await flooded(
        database,
        SETTLED,
        f"{relation} forged{{}}",
        f"{relation} {identifier}",
    )
    assert sent > 50
    # the first at once, the next 0.05, 0.1, 0.2 and 0.4 seconds after the one before at the least
    assert len(reads) <= 5
    assert not waiting.done()

    await session.cancel(JobCancel(identifier=identifier))
    assert await asyncio.wait_for(waiting, 3) == JobCancelled(name="job", identifier=identifier)


class _SlowListening:
    """A listening connection whose LISTEN takes a while."""

    def __init__(self, connection: Any) -> None:
        self.connection: Any = connection

    def __getattr__(self, name: str) -> Any:
        return getattr(self.connection, name)

    async def add_listener(self, channel: str, callback: Any) -> None:
        await asyncio.sleep(0.2)
        await self.connection.add_listener(channel, callback)


@pytest.mark.asyncio
async def test_channel_needed_while_listening_to_another_begins_is_listened_to_at_once(
    database: Database,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    acquiring: Any = PostgresConnectionPool.acquire_listening_connection

    @asynccontextmanager
    async def acquire(self: PostgresConnectionPool) -> AsyncGenerator[Any]:
        async with acquiring(self) as connection:
            yield _SlowListening(connection)

    monkeypatch.setattr(PostgresConnectionPool, "acquire_listening_connection", acquire)
    async with database.store().open() as session:
        claiming = asyncio.create_task(session.await_claimable(JobClaimWait(names={"job"})))
        await asyncio.sleep(0.1)  # its LISTEN in flight
        identifier = await session.record(JobSpawn(name="other", argument=ARGUMENT))
        waiting = asyncio.create_task(session.await_outcome(JobOutcomeWait(identifier=identifier)))
        # not after the next probe, 15 seconds later
        await listening_turns(session, True, channel=SETTLED)
        for task in (claiming, waiting):
            task.cancel()
