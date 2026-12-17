"""
Conformance suite of ``JobsStoreSession``, run against every job store implementation.

It exercises the operations of the session directly, clause by clause from its documentation,
so a third-party store can be checked by adding it to the ``kind`` and ``session`` fixtures.
``InMemoryJobsStore`` always runs. ``PostgresJobStore`` runs only when
``HAIWAY_TEST_POSTGRES_DSN`` holds the DSN of a server whose role may create schemas and tables,
for example ``postgresql://postgres:postgres@localhost:5432/postgres``: every test then creates
a schema of its own, points the connections at it through ``search_path`` and drops it at the end.
"""

import asyncio
import json
import os
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from math import inf, nan
from typing import Any, Literal
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from uuid import UUID, uuid4

import pytest
import pytest_asyncio

from haiway import JobException, ObservabilityLink, Pagination, State
from haiway.context.jobs import Job, Jobs, JobsStore
from haiway.context.jobs import memory as memory_module
from haiway.context.jobs.checks import MAXIMUM_TIME_LIMIT, MINIMUM_SCHEDULE_PERIOD
from haiway.context.jobs.memory import InMemoryJobsStore
from haiway.context.jobs.store import JobsStoreSession
from haiway.context.jobs.types import (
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
from haiway.types import Missing
from tests.job_helpers import settled_result

# the Postgres store runs in both of its waking modes
type Kind = Literal["memory", "postgres", "postgres-polling"]

DSN: str | None = os.environ.get("HAIWAY_TEST_POSTGRES_DSN")

NAME = "contract"
ARGUMENT = '{"a": 1}'
CONTENT = '{"b": [1, 2], "a": null}'
LONG = 60.0
# seconds of the short time limits, and the wait which lets one pass with a margin
SHORT = 0.2
EXPIRED = 0.35


@asynccontextmanager
async def postgres_session(
    waking: Literal["notifications", "polling"],
) -> AsyncGenerator[tuple[JobsStoreSession, Any]]:
    # the session, and an admin connection to the schema of the test for direct SQL
    # imported here so the suite runs without the postgres extra
    import asyncpg  # noqa: PLC0415

    from haiway.postgres import (  # noqa: PLC0415
        PostgresConnectionPool,
        PostgresJobStore,
        migrate_postgres_jobs,
    )

    assert DSN is not None
    schema: str = "haiway_contract_" + uuid4().hex
    admin: Any = await asyncpg.connect(DSN)  # asyncpg is untyped
    try:
        await admin.execute(f"CREATE SCHEMA {schema}")
        await admin.execute(f"SET search_path TO {schema}")
        parts = urlsplit(DSN)
        dsn: str = urlunsplit(
            parts._replace(query=urlencode([*parse_qsl(parts.query), ("search_path", schema)]))
        )
        await migrate_postgres_jobs(PostgresConnectionPool.of(dsn, connection_limit=4))
        async with PostgresJobStore(
            PostgresConnectionPool.of(dsn, connection_limit=8),
            waking=waking,
        ).open() as opened:
            yield opened, admin

    finally:
        try:
            await admin.execute(f"DROP SCHEMA IF EXISTS {schema} CASCADE")

        finally:
            await admin.close()


@pytest.fixture(params=("memory", "postgres", "postgres-polling"))
def kind(request: pytest.FixtureRequest) -> Kind:
    match request.param:
        case "postgres" | "postgres-polling" as postgres:
            if DSN is None:
                pytest.skip(
                    "HAIWAY_TEST_POSTGRES_DSN is not set, no PostgreSQL server to test against"
                )

            pytest.importorskip("asyncpg", reason="requires the postgres extra")
            return postgres

        case _:
            return "memory"


def waking(kind: Kind) -> Literal["notifications", "polling"]:
    return "polling" if kind == "postgres-polling" else "notifications"


@pytest_asyncio.fixture
async def session(kind: Kind) -> AsyncGenerator[JobsStoreSession]:
    if kind == "memory":
        async with InMemoryJobsStore().open() as opened:
            yield opened

    else:
        async with postgres_session(waking(kind)) as (opened, _):
            yield opened


# settles a job without recording a successor, as a change made directly in the database does:
# finished ends its running attempt, cancelled is for a job never claimed
type Unchaining = Callable[[UUID, Literal["finished", "cancelled"]], Awaitable[None]]


@pytest_asyncio.fixture
async def unchained(kind: Kind) -> AsyncGenerator[tuple[JobsStoreSession, Unchaining]]:
    if kind == "memory":
        # the in-memory store always records the successor: its internals are changed directly
        jobs = memory_module._InMemoryJobs()

        async def settle_in_memory(
            identifier: UUID,
            status: Literal["finished", "cancelled"],
        ) -> None:
            job = jobs._jobs[identifier]
            now: datetime = datetime.now(UTC)
            match status:
                case "finished":
                    job.attempts[-1] = job.attempts[-1].updating(end=JobAttemptFinished(ended=now))
                    job.state = memory_module._Finished(CONTENT)

                case "cancelled":
                    job.state = memory_module._Cancelled(now)

        async with jobs.open() as opened:
            yield opened, settle_in_memory

    else:
        async with postgres_session(waking(kind)) as (opened, admin):

            async def settle_in_postgres(
                identifier: UUID,
                status: Literal["finished", "cancelled"],
            ) -> None:
                match status:
                    case "finished":
                        await admin.execute(
                            "UPDATE haiway_job_attempts"
                            " SET ended = statement_timestamp(), outcome = 'finished'"
                            " WHERE job = $1 AND ended IS NULL",
                            identifier,
                        )
                        await admin.execute(
                            "UPDATE haiway_jobs SET status = 'finished', result = $2::JSONB,"
                            " claimable = NULL WHERE identifier = $1",
                            identifier,
                            CONTENT,
                        )

                    case "cancelled":
                        await admin.execute(
                            "UPDATE haiway_jobs SET status = 'cancelled',"
                            " cancelled = statement_timestamp(), claimable = NULL"
                            " WHERE identifier = $1",
                            identifier,
                        )

            yield opened, settle_in_postgres


async def record(
    session: JobsStoreSession,
    name: str = NAME,
    argument: str = ARGUMENT,
) -> UUID:
    return await session.record(JobSpawn(name=name, argument=argument))


async def claim(
    session: JobsStoreSession,
    runner: UUID | None = None,
    name: str = NAME,
    limit: float = LONG,
) -> JobRequest | None:
    return await session.claim(JobClaim(runner=runner or uuid4(), limits={name: limit}))


async def claimed(
    session: JobsStoreSession,
    runner: UUID,
    name: str = NAME,
    limit: float = LONG,
) -> JobRequest:
    identifier: UUID = await record(session, name)
    request: JobRequest | None = await claim(session, runner, name, limit)
    assert request is not None
    assert request.identifier == identifier
    return request


async def summary(
    session: JobsStoreSession,
    identifier: UUID,
) -> JobSummary:
    page = await session.query(
        JobQuery(identifiers={identifier}, pagination=Pagination.of(limit=1))
    )
    assert len(page.items) == 1
    return page.items[0]


async def listed(
    session: JobsStoreSession,
    **filters: Any,
) -> list[UUID]:
    page = await session.query(JobQuery(pagination=Pagination.of(limit=1000), **filters))
    return [item.identifier for item in page.items]


# claim


@pytest.mark.asyncio
async def test_claim_of_an_empty_mapping_returns_none(session: JobsStoreSession) -> None:
    await record(session)

    assert await session.claim(JobClaim(runner=uuid4(), limits={})) is None


@pytest.mark.asyncio
async def test_claim_of_no_job_returns_none(session: JobsStoreSession) -> None:
    assert await claim(session) is None


@pytest.mark.asyncio
async def test_claim_hands_out_only_names_of_the_mapping(session: JobsStoreSession) -> None:
    identifier: UUID = await record(session, "other")

    assert await claim(session, name=NAME) is None
    assert (
        await session.claim(JobClaim(runner=uuid4(), limits={NAME: LONG, "unrelated": LONG}))
        is None
    )

    request: JobRequest | None = await session.claim(
        JobClaim(runner=uuid4(), limits={NAME: LONG, "other": LONG})
    )
    assert request is not None
    assert request.identifier == identifier
    assert request.name == "other"


@pytest.mark.asyncio
async def test_claim_hands_out_the_oldest_job_first(session: JobsStoreSession) -> None:
    identifiers: list[UUID] = [await record(session) for _ in range(3)]

    handed: list[UUID] = []
    for _ in identifiers:
        request: JobRequest | None = await claim(session)
        assert request is not None
        handed.append(request.identifier)

    assert handed == identifiers
    assert await claim(session) is None


@pytest.mark.asyncio
async def test_claim_passes_over_older_jobs_of_names_not_requested(
    session: JobsStoreSession,
) -> None:
    older: UUID = await record(session, "other")
    newer: UUID = await record(session)

    request: JobRequest | None = await claim(session)
    assert request is not None
    assert request.identifier == newer

    request = await claim(session, name="other")
    assert request is not None
    assert request.identifier == older


@pytest.mark.asyncio
async def test_claim_hands_out_the_oldest_across_the_names(session: JobsStoreSession) -> None:
    identifiers: list[UUID] = [
        await record(session, "a"),
        await record(session, "b"),
        await record(session, "a"),
    ]

    handed: list[UUID] = []
    for _ in identifiers:
        request: JobRequest | None = await session.claim(
            JobClaim(runner=uuid4(), limits={"a": LONG, "b": LONG})
        )
        assert request is not None
        handed.append(request.identifier)

    assert handed == identifiers


def same_json(left: object, right: object) -> bool:
    # python equates True with 1 and 0 with False, JSON does not
    if type(left) is not type(right):
        return False

    match left, right:
        case list(), list():
            return len(left) == len(right) and all(
                same_json(a, b) for a, b in zip(left, right, strict=True)
            )

        case dict(), dict():
            return left.keys() == right.keys() and all(
                same_json(left[key], right[key]) for key in left
            )

        case _:
            return left == right


@pytest.mark.asyncio
async def test_claim_carries_the_recorded_argument_and_the_first_attempt(
    session: JobsStoreSession,
) -> None:
    identifier: UUID = await record(session, argument=ARGUMENT)

    request: JobRequest | None = await claim(session)

    assert request is not None
    assert request.identifier == identifier
    assert request.name == NAME
    assert request.attempt == 1
    assert same_json(json.loads(request.content), json.loads(ARGUMENT))


@pytest.mark.asyncio
async def test_claimed_job_is_not_claimable_before_its_deadline(
    session: JobsStoreSession,
) -> None:
    await claimed(session, uuid4(), limit=LONG)

    assert await claim(session) is None


@pytest.mark.asyncio
async def test_claimed_job_is_claimable_again_after_its_deadline(
    session: JobsStoreSession,
) -> None:
    first: JobRequest = await claimed(session, uuid4(), limit=SHORT)
    assert await claim(session, limit=SHORT) is None

    await asyncio.sleep(EXPIRED)
    second: JobRequest | None = await claim(session, limit=LONG)

    assert second is not None
    assert second.identifier == first.identifier
    assert second.attempt == 2
    found: JobSummary = await summary(session, first.identifier)
    assert len(found.attempts) == 2
    assert found.status == "claimed"


@pytest.mark.asyncio
async def test_claim_deadline_is_the_time_limit_of_the_name_added_to_the_claim(
    session: JobsStoreSession,
) -> None:
    before: datetime = datetime.now(UTC)
    request: JobRequest = await claimed(session, uuid4(), limit=LONG)

    found: JobSummary = await summary(session, request.identifier)
    (attempt,) = found.attempts

    # the deadline of the claim is the time the job is claimable from
    assert isinstance(found.claimable, datetime)
    assert 59.0 < (found.claimable - attempt.started).total_seconds() < 61.0
    # the clocks of a server may differ a little from the local one
    assert abs((attempt.started - before).total_seconds()) < 5.0


@pytest.mark.asyncio
async def test_retried_job_is_claimable_only_after_its_retry_time(
    session: JobsStoreSession,
) -> None:
    claimer: UUID = uuid4()
    first: JobRequest = await claimed(session, claimer, limit=LONG)
    await session.release(
        JobRelease(
            runner=claimer,
            identifier=first.identifier,
            outcome=JobRetry(delay=SHORT, detail="ValueError"),
        )
    )

    assert await claim(session) is None
    await asyncio.sleep(EXPIRED)
    again: JobRequest | None = await claim(session)

    assert again is not None
    assert again.identifier == first.identifier
    assert again.attempt == 2


@pytest.mark.asyncio
async def test_retry_sets_the_claimable_time_by_its_delay(
    session: JobsStoreSession,
) -> None:
    runner: UUID = uuid4()
    request: JobRequest = await claimed(session, runner)

    await session.release(
        JobRelease(
            runner=runner,
            identifier=request.identifier,
            outcome=JobRetry(delay=30.0, detail="KeyError"),
        )
    )

    found: JobSummary = await summary(session, request.identifier)
    (attempt,) = found.attempts
    assert isinstance(attempt.end, JobAttemptRetried)
    assert attempt.end.detail == "KeyError"
    assert isinstance(found.claimable, datetime)
    assert 29.0 < (found.claimable - attempt.end.ended).total_seconds() < 31.0


@pytest.mark.asyncio
@pytest.mark.parametrize("settle", ["result", "error"])
async def test_settled_job_is_never_claimable(
    session: JobsStoreSession,
    settle: Literal["result", "error"],
) -> None:
    runner: UUID = uuid4()
    request: JobRequest = await claimed(session, runner, limit=SHORT)

    await session.release(
        JobRelease(
            runner=runner,
            identifier=request.identifier,
            outcome=JobFinish(content=CONTENT)
            if settle == "result"
            else JobFail(detail="ValueError"),
        )
    )
    assert await claim(session) is None

    await asyncio.sleep(EXPIRED)  # past the deadline of the claim
    assert await claim(session) is None


@pytest.mark.asyncio
async def test_release_with_a_result_finishes_the_job(session: JobsStoreSession) -> None:
    runner: UUID = uuid4()
    request: JobRequest = await claimed(session, runner)

    await session.release(
        JobRelease(runner=runner, identifier=request.identifier, outcome=JobFinish(content=CONTENT))
    )

    found: JobSummary = await summary(session, request.identifier)
    assert found.status == "finished"
    assert isinstance(found.attempts[-1].end, JobAttemptFinished)


@pytest.mark.asyncio
async def test_release_with_an_error_fails_the_job(session: JobsStoreSession) -> None:
    runner: UUID = uuid4()
    request: JobRequest = await claimed(session, runner)

    await session.release(
        JobRelease(runner=runner, identifier=request.identifier, outcome=JobFail(detail="KeyError"))
    )

    found: JobSummary = await summary(session, request.identifier)
    assert found.status == "failed"
    end = found.attempts[-1].end
    assert isinstance(end, JobAttemptFailed)
    assert end.detail == "KeyError"


@pytest.mark.asyncio
async def test_release_by_a_runner_which_is_not_the_last_claimer_is_ignored(
    session: JobsStoreSession,
) -> None:
    runner: UUID = uuid4()
    request: JobRequest = await claimed(session, runner)

    await session.release(
        JobRelease(
            runner=uuid4(), identifier=request.identifier, outcome=JobFinish(content=CONTENT)
        )
    )

    assert isinstance(await session.fetch(JobFetch(identifier=request.identifier)), JobPending)
    assert (await summary(session, request.identifier)).status == "claimed"
    await session.release(
        JobRelease(runner=runner, identifier=request.identifier, outcome=JobFinish(content=CONTENT))
    )  # its claimer still can
    assert isinstance(await session.fetch(JobFetch(identifier=request.identifier)), JobResult)


@pytest.mark.asyncio
async def test_release_of_a_job_never_claimed_is_ignored(session: JobsStoreSession) -> None:
    identifier: UUID = await record(session)

    await session.release(
        JobRelease(runner=uuid4(), identifier=identifier, outcome=JobFinish(content=CONTENT))
    )

    assert isinstance(await session.fetch(JobFetch(identifier=identifier)), JobPending)
    assert (await summary(session, identifier)).status == "pending"


@pytest.mark.asyncio
async def test_release_of_an_unknown_job_is_ignored(session: JobsStoreSession) -> None:
    await session.release(
        JobRelease(runner=uuid4(), identifier=uuid4(), outcome=JobFinish(content=CONTENT))
    )


@pytest.mark.asyncio
async def test_late_success_after_a_reclaim_finishes_the_job(
    session: JobsStoreSession,
) -> None:
    old: UUID = uuid4()
    first: JobRequest = await claimed(session, old, limit=SHORT)
    await asyncio.sleep(EXPIRED)
    new: UUID = uuid4()
    second: JobRequest | None = await claim(session, new)
    assert second is not None

    await session.release(
        JobRelease(runner=old, identifier=first.identifier, outcome=JobFinish(content=CONTENT))
    )

    outcome = await session.fetch(JobFetch(identifier=first.identifier))
    assert isinstance(outcome, JobResult)
    assert same_json(json.loads(outcome.content), json.loads(CONTENT))
    found: JobSummary = await summary(session, first.identifier)
    assert found.status == "finished"
    assert found.claimable is Missing
    assert isinstance(found.attempts[0].end, JobAttemptFinished)
    assert found.attempts[1].end is Missing  # the newer attempt is not stopped
    assert found.updated == found.attempts[0].end.ended

    # the newer attempt ending later finds the job settled: its end is recorded, nothing else
    await session.release(
        JobRelease(runner=new, identifier=second.identifier, outcome=JobFinish(content='"other"'))
    )
    outcome = await session.fetch(JobFetch(identifier=first.identifier))
    assert isinstance(outcome, JobResult)
    assert same_json(json.loads(outcome.content), json.loads(CONTENT))
    found = await summary(session, first.identifier)
    assert found.status == "finished"
    assert isinstance(found.attempts[1].end, JobAttemptFinished)
    assert found.updated == found.attempts[0].end.ended
    assert await claim(session) is None


@pytest.mark.asyncio
async def test_second_release_is_ignored(session: JobsStoreSession) -> None:
    runner: UUID = uuid4()
    request: JobRequest = await claimed(session, runner)
    await session.release(
        JobRelease(runner=runner, identifier=request.identifier, outcome=JobFinish(content=CONTENT))
    )

    await session.release(
        JobRelease(runner=runner, identifier=request.identifier, outcome=JobFail(detail="KeyError"))
    )

    outcome = await session.fetch(JobFetch(identifier=request.identifier))
    assert isinstance(outcome, JobResult)
    assert (await summary(session, request.identifier)).status == "finished"


@pytest.mark.asyncio
async def test_release_after_the_deadline_by_the_last_claimer_is_accepted(
    session: JobsStoreSession,
) -> None:
    runner: UUID = uuid4()
    request: JobRequest = await claimed(session, runner, limit=SHORT)
    await asyncio.sleep(EXPIRED)

    await session.release(
        JobRelease(runner=runner, identifier=request.identifier, outcome=JobFinish(content=CONTENT))
    )

    assert isinstance(await session.fetch(JobFetch(identifier=request.identifier)), JobResult)
    assert (await summary(session, request.identifier)).status == "finished"


@pytest.mark.asyncio
@pytest.mark.parametrize("second", ["result", "error", "retry"])
async def test_release_after_a_retry_by_the_same_runner_is_ignored(
    session: JobsStoreSession,
    second: Literal["result", "error", "retry"],
) -> None:
    runner: UUID = uuid4()
    request: JobRequest = await claimed(session, runner)
    await session.release(
        JobRelease(
            runner=runner,
            identifier=request.identifier,
            outcome=JobRetry(delay=LONG, detail="ValueError"),
        )
    )

    match second:
        case "result":
            await session.release(
                JobRelease(
                    runner=runner, identifier=request.identifier, outcome=JobFinish(content=CONTENT)
                )
            )

        case "error":
            await session.release(
                JobRelease(
                    runner=runner,
                    identifier=request.identifier,
                    outcome=JobFail(detail="ValueError"),
                )
            )

        case "retry":
            await session.release(
                JobRelease(
                    runner=runner,
                    identifier=request.identifier,
                    outcome=JobRetry(delay=0.0, detail="ValueError"),
                )
            )

    assert isinstance(await session.fetch(JobFetch(identifier=request.identifier)), JobPending)
    found: JobSummary = await summary(session, request.identifier)
    assert found.status == "pending"
    (attempt,) = found.attempts
    assert isinstance(attempt.end, JobAttemptRetried)
    assert isinstance(found.claimable, datetime)
    assert (found.claimable - attempt.end.ended).total_seconds() > 30.0
    assert await claim(session) is None  # still waiting for its retry time


# late releases: past the deadline of their claim, or of a claim which is not the last one


async def expired(
    session: JobsStoreSession,
    runner: UUID,
) -> JobRequest:
    request: JobRequest = await claimed(session, runner, limit=SHORT)
    await asyncio.sleep(EXPIRED)
    return request


@pytest.mark.asyncio
async def test_late_failure_is_recorded_on_its_attempt_and_leaves_the_job_claimable(
    session: JobsStoreSession,
) -> None:
    runner: UUID = uuid4()
    request: JobRequest = await expired(session, runner)
    before: JobSummary = await summary(session, request.identifier)

    await session.release(
        JobRelease(runner=runner, identifier=request.identifier, outcome=JobFail(detail="KeyError"))
    )

    found: JobSummary = await summary(session, request.identifier)
    assert found.status == "pending"
    assert found.claimable == before.claimable
    (attempt,) = found.attempts
    assert isinstance(attempt.end, JobAttemptFailed)
    assert attempt.end.detail == "KeyError"
    assert isinstance(await session.fetch(JobFetch(identifier=request.identifier)), JobPending)
    assert await listed(session, statuses={"pending"}) == [request.identifier]
    again: JobRequest | None = await claim(session)
    assert again is not None
    assert again.identifier == request.identifier
    assert again.attempt == 2


@pytest.mark.asyncio
async def test_late_retry_is_recorded_as_a_failure_and_schedules_no_retry(
    session: JobsStoreSession,
) -> None:
    runner: UUID = uuid4()
    request: JobRequest = await expired(session, runner)
    before: JobSummary = await summary(session, request.identifier)

    await session.release(
        JobRelease(
            runner=runner,
            identifier=request.identifier,
            outcome=JobRetry(delay=LONG, detail="KeyError"),
        )
    )

    found: JobSummary = await summary(session, request.identifier)
    assert found.status == "pending"
    assert found.claimable == before.claimable
    (attempt,) = found.attempts
    assert isinstance(attempt.end, JobAttemptFailed)
    assert attempt.end.detail == "KeyError"
    again: JobRequest | None = await claim(session)  # claimable since its deadline
    assert again is not None
    assert again.attempt == 2


@pytest.mark.asyncio
async def test_late_failure_of_an_older_attempt_leaves_the_newer_claim_running(
    session: JobsStoreSession,
) -> None:
    old: UUID = uuid4()
    first: JobRequest = await expired(session, old)
    new: UUID = uuid4()
    second: JobRequest | None = await claim(session, new)
    assert second is not None

    await session.release(
        JobRelease(runner=old, identifier=first.identifier, outcome=JobFail(detail="KeyError"))
    )

    found: JobSummary = await summary(session, first.identifier)
    assert found.status == "claimed"
    assert isinstance(found.attempts[0].end, JobAttemptFailed)
    assert found.attempts[1].end is Missing
    await session.release(
        JobRelease(runner=new, identifier=second.identifier, outcome=JobFinish(content=CONTENT))
    )
    assert isinstance(await session.fetch(JobFetch(identifier=first.identifier)), JobResult)


@pytest.mark.asyncio
async def test_late_return_records_nothing_and_the_expired_try_counts(
    session: JobsStoreSession,
) -> None:
    runner: UUID = uuid4()
    request: JobRequest = await expired(session, runner)
    before: JobSummary = await summary(session, request.identifier)

    await session.release(
        JobRelease(runner=runner, identifier=request.identifier, outcome=JobReturn())
    )

    after: JobSummary = await summary(session, request.identifier)
    assert after == before
    again: JobRequest | None = await claim(session)
    assert again is not None
    assert again.attempt == 2


@pytest.mark.asyncio
async def test_late_success_on_a_finished_job_is_recorded_on_its_attempt_only(
    session: JobsStoreSession,
) -> None:
    old: UUID = uuid4()
    first: JobRequest = await expired(session, old)
    new: UUID = uuid4()
    assert await claim(session, new) is not None
    await session.release(
        JobRelease(runner=new, identifier=first.identifier, outcome=JobFinish(content=CONTENT))
    )
    before: JobSummary = await summary(session, first.identifier)

    await session.release(
        JobRelease(runner=old, identifier=first.identifier, outcome=JobFinish(content='"late"'))
    )

    outcome = await session.fetch(JobFetch(identifier=first.identifier))
    assert isinstance(outcome, JobResult)
    assert same_json(json.loads(outcome.content), json.loads(CONTENT))
    found: JobSummary = await summary(session, first.identifier)
    assert found.status == "finished"
    assert found.claimable is Missing
    assert isinstance(found.attempts[0].end, JobAttemptFinished)
    assert found.attempts[1] == before.attempts[1]
    assert found.updated == before.updated


@pytest.mark.asyncio
async def test_late_failure_on_a_finished_job_is_recorded_on_its_attempt_only(
    session: JobsStoreSession,
) -> None:
    old: UUID = uuid4()
    first: JobRequest = await expired(session, old)
    new: UUID = uuid4()
    assert await claim(session, new) is not None
    await session.release(
        JobRelease(runner=new, identifier=first.identifier, outcome=JobFinish(content=CONTENT))
    )
    before: JobSummary = await summary(session, first.identifier)

    await session.release(
        JobRelease(runner=old, identifier=first.identifier, outcome=JobFail(detail="KeyError"))
    )

    assert isinstance(await session.fetch(JobFetch(identifier=first.identifier)), JobResult)
    found: JobSummary = await summary(session, first.identifier)
    assert found.status == "finished"
    assert isinstance(found.attempts[0].end, JobAttemptFailed)
    assert found.updated == before.updated


@pytest.mark.asyncio
async def test_late_success_on_a_failed_job_records_nothing(
    session: JobsStoreSession,
) -> None:
    old: UUID = uuid4()
    first: JobRequest = await expired(session, old)
    new: UUID = uuid4()
    assert await claim(session, new) is not None
    await session.release(
        JobRelease(runner=new, identifier=first.identifier, outcome=JobFail(detail="KeyError"))
    )
    before: JobSummary = await summary(session, first.identifier)

    await session.release(
        JobRelease(runner=old, identifier=first.identifier, outcome=JobFinish(content=CONTENT))
    )

    assert await summary(session, first.identifier) == before
    assert before.status == "failed"
    assert await session.fetch(JobFetch(identifier=first.identifier)) == JobError(
        name=NAME, identifier=first.identifier, detail="KeyError"
    )


@pytest.mark.asyncio
async def test_release_of_an_attempt_which_ended_late_is_ignored(
    session: JobsStoreSession,
) -> None:
    runner: UUID = uuid4()
    request: JobRequest = await expired(session, runner)
    await session.release(
        JobRelease(runner=runner, identifier=request.identifier, outcome=JobFail(detail="KeyError"))
    )
    before: JobSummary = await summary(session, request.identifier)

    await session.release(
        JobRelease(runner=runner, identifier=request.identifier, outcome=JobFinish(content=CONTENT))
    )

    assert await summary(session, request.identifier) == before
    assert isinstance(await session.fetch(JobFetch(identifier=request.identifier)), JobPending)


# claim order: the job claimable the longest first


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "outcome",
    [JobRetry(delay=0.0, detail="ValueError"), JobReturn()],
    ids=["retried", "returned"],
)
async def test_job_given_back_queues_by_the_time_it_is_claimable_again(
    session: JobsStoreSession,
    outcome: JobRetry | JobReturn,
) -> None:
    runner: UUID = uuid4()
    first: JobRequest = await claimed(session, runner)
    second: UUID = await record(session)
    await session.release(JobRelease(runner=runner, identifier=first.identifier, outcome=outcome))

    handed: list[UUID] = []
    for _ in range(2):
        request: JobRequest | None = await claim(session)
        assert request is not None
        handed.append(request.identifier)

    assert handed == [second, first.identifier]


@pytest.mark.asyncio
async def test_expired_job_queues_by_its_deadline(session: JobsStoreSession) -> None:
    # both recorded before the short claim starts, so its deadline is always the later one
    recorded: UUID = await record(session)
    second: UUID = await record(session)
    first: JobRequest | None = await claim(session, uuid4(), limit=SHORT)
    assert first is not None
    assert first.identifier == recorded
    await asyncio.sleep(EXPIRED)

    handed: list[UUID] = []
    for _ in range(2):
        request: JobRequest | None = await claim(session)
        assert request is not None
        handed.append(request.identifier)

    assert handed == [second, first.identifier]


@pytest.mark.asyncio
async def test_claim_across_names_hands_out_the_job_claimable_the_longest(
    session: JobsStoreSession,
) -> None:
    runner: UUID = uuid4()
    first: JobRequest = await claimed(session, runner, name="a")
    second: UUID = await record(session, "b")
    await session.release(
        JobRelease(runner=runner, identifier=first.identifier, outcome=JobReturn())
    )

    request: JobRequest | None = await session.claim(
        JobClaim(runner=uuid4(), limits={"a": LONG, "b": LONG})
    )

    assert request is not None
    assert request.identifier == second


@pytest.mark.asyncio
async def test_fetch_is_pending_for_a_pending_job(session: JobsStoreSession) -> None:
    identifier: UUID = await record(session)

    assert await session.fetch(JobFetch(identifier=identifier)) == JobPending(
        name=NAME, identifier=identifier
    )


@pytest.mark.asyncio
async def test_fetch_is_pending_for_a_claimed_job(session: JobsStoreSession) -> None:
    request: JobRequest = await claimed(session, uuid4())

    assert await session.fetch(JobFetch(identifier=request.identifier)) == JobPending(
        name=NAME, identifier=request.identifier
    )


@pytest.mark.asyncio
async def test_fetch_is_missing_for_an_unknown_job(session: JobsStoreSession) -> None:
    assert await session.fetch(JobFetch(identifier=uuid4())) is Missing


@pytest.mark.asyncio
async def test_fetch_is_pending_for_a_retried_job(session: JobsStoreSession) -> None:
    runner: UUID = uuid4()
    request: JobRequest = await claimed(session, runner)
    await session.release(
        JobRelease(
            runner=runner,
            identifier=request.identifier,
            outcome=JobRetry(delay=0.0, detail="ValueError"),
        )
    )

    assert isinstance(await session.fetch(JobFetch(identifier=request.identifier)), JobPending)


@pytest.mark.asyncio
async def test_fetch_gives_the_result_as_equivalent_json(session: JobsStoreSession) -> None:
    runner: UUID = uuid4()
    request: JobRequest = await claimed(session, runner)
    await session.release(
        JobRelease(runner=runner, identifier=request.identifier, outcome=JobFinish(content=CONTENT))
    )

    outcome = await session.fetch(JobFetch(identifier=request.identifier))

    assert isinstance(outcome, JobResult)
    assert outcome.name == NAME
    assert outcome.identifier == request.identifier
    assert same_json(json.loads(outcome.content), json.loads(CONTENT))


@pytest.mark.asyncio
@pytest.mark.parametrize("content", ["null", "0", '"text"', "[]", "[1, {}]", '{"a": {"b": []}}'])
async def test_fetch_keeps_any_json_value_of_a_result(
    session: JobsStoreSession,
    content: str,
) -> None:
    runner: UUID = uuid4()
    request: JobRequest = await claimed(session, runner)
    await session.release(
        JobRelease(runner=runner, identifier=request.identifier, outcome=JobFinish(content=content))
    )

    outcome = await session.fetch(JobFetch(identifier=request.identifier))

    assert isinstance(outcome, JobResult)
    assert same_json(json.loads(outcome.content), json.loads(content))


@pytest.mark.asyncio
async def test_fetch_gives_the_detail_of_a_failure(session: JobsStoreSession) -> None:
    runner: UUID = uuid4()
    request: JobRequest = await claimed(session, runner)
    await session.release(
        JobRelease(runner=runner, identifier=request.identifier, outcome=JobFail(detail="KeyError"))
    )

    outcome = await session.fetch(JobFetch(identifier=request.identifier))

    assert isinstance(outcome, JobError)
    assert outcome.name == NAME
    assert outcome.identifier == request.identifier
    assert outcome.detail == "KeyError"


@pytest.mark.asyncio
async def test_fetch_gives_a_failure_without_detail(session: JobsStoreSession) -> None:
    runner: UUID = uuid4()
    request: JobRequest = await claimed(session, runner)
    await session.release(
        JobRelease(runner=runner, identifier=request.identifier, outcome=JobFail(detail=Missing))
    )

    outcome = await session.fetch(JobFetch(identifier=request.identifier))

    assert isinstance(outcome, JobError)
    assert outcome.detail is Missing


async def make_pending(session: JobsStoreSession) -> UUID:
    return await record(session)


async def make_claimed(session: JobsStoreSession) -> UUID:
    return (await claimed(session, uuid4())).identifier


async def make_finished(session: JobsStoreSession) -> UUID:
    runner: UUID = uuid4()
    request: JobRequest = await claimed(session, runner)
    await session.release(
        JobRelease(runner=runner, identifier=request.identifier, outcome=JobFinish(content=CONTENT))
    )
    return request.identifier


async def make_failed(session: JobsStoreSession) -> UUID:
    runner: UUID = uuid4()
    request: JobRequest = await claimed(session, runner)
    await session.release(
        JobRelease(
            runner=runner, identifier=request.identifier, outcome=JobFail(detail="ValueError")
        )
    )
    return request.identifier


async def make_returned(session: JobsStoreSession) -> UUID:
    runner: UUID = uuid4()
    request: JobRequest = await claimed(session, runner)
    await session.release(
        JobRelease(runner=runner, identifier=request.identifier, outcome=JobReturn())
    )
    return request.identifier


async def make_expired(session: JobsStoreSession) -> UUID:
    request: JobRequest = await claimed(session, uuid4(), limit=SHORT)
    await asyncio.sleep(EXPIRED)
    return request.identifier


async def make_late_failed(session: JobsStoreSession) -> UUID:
    runner: UUID = uuid4()
    request: JobRequest = await claimed(session, runner, limit=SHORT)
    await asyncio.sleep(EXPIRED)
    await session.release(
        JobRelease(runner=runner, identifier=request.identifier, outcome=JobFail(detail="KeyError"))
    )
    return request.identifier


async def make_cancelled(session: JobsStoreSession) -> UUID:
    identifier: UUID = await make_claimed(session)
    await session.cancel(JobCancel(identifier=identifier))
    return identifier


async def make_retried(session: JobsStoreSession) -> UUID:
    runner: UUID = uuid4()
    request: JobRequest = await claimed(session, runner)
    await session.release(
        JobRelease(
            runner=runner,
            identifier=request.identifier,
            outcome=JobRetry(delay=LONG, detail="ValueError"),
        )
    )
    return request.identifier


MAKERS: dict[str, tuple[Callable[[JobsStoreSession], Awaitable[UUID]], JobStatus]] = {
    "pending": (make_pending, "pending"),
    "claimed": (make_claimed, "claimed"),
    "expired": (make_expired, "pending"),
    "retried": (make_retried, "pending"),
    "finished": (make_finished, "finished"),
    "failed": (make_failed, "failed"),
    "returned": (make_returned, "pending"),
    "late_failed": (make_late_failed, "pending"),
    "cancelled": (make_cancelled, "cancelled"),
}


@pytest.mark.asyncio
@pytest.mark.parametrize("state", list(MAKERS))
async def test_summary_status_of_each_state(
    session: JobsStoreSession,
    state: str,
) -> None:
    make, status = MAKERS[state]
    identifier: UUID = await make(session)

    found: JobSummary = await summary(session, identifier)

    assert found.status == status
    assert found.name == NAME
    assert found.identifier == identifier
    # the store filters by the status the summary derives
    assert await listed(session, statuses={status}) == [identifier]


@pytest.mark.asyncio
@pytest.mark.parametrize("state", list(MAKERS))
async def test_claimable_of_each_state(
    session: JobsStoreSession,
    state: str,
) -> None:
    make, status = MAKERS[state]

    found: JobSummary = await summary(session, await make(session))

    # missing exactly when settled
    assert (found.claimable is Missing) == (status in ("finished", "failed", "cancelled"))
    match state:
        case "pending":
            assert found.claimable == found.created

        case "claimed":
            assert isinstance(found.claimable, datetime)
            assert 59.0 < (found.claimable - found.attempts[-1].started).total_seconds() < 61.0

        case "expired" | "late_failed":
            assert isinstance(found.claimable, datetime)
            assert found.claimable <= datetime.now(UTC)

        case "retried":
            end = found.attempts[-1].end
            assert isinstance(end, JobAttemptRetried)
            assert isinstance(found.claimable, datetime)
            assert 59.0 < (found.claimable - end.ended).total_seconds() < 61.0

        case "returned":
            end = found.attempts[-1].end
            assert isinstance(end, JobAttemptReturned)
            assert found.claimable == end.ended

        case _:
            pass


# query


@pytest.mark.asyncio
async def test_query_without_filters_lists_every_job_oldest_first(
    session: JobsStoreSession,
) -> None:
    identifiers: list[UUID] = [await record(session, "a" if n % 2 else "b") for n in range(5)]

    assert await listed(session) == identifiers


@pytest.mark.asyncio
async def test_query_filters_by_identifiers(session: JobsStoreSession) -> None:
    identifiers: list[UUID] = [await record(session) for _ in range(4)]

    assert await listed(session, identifiers={identifiers[1], identifiers[3]}) == [
        identifiers[1],
        identifiers[3],
    ]
    assert await listed(session, identifiers={uuid4()}) == []
    assert await listed(session, identifiers={identifiers[0], uuid4()}) == [identifiers[0]]


@pytest.mark.asyncio
async def test_query_filters_by_names(session: JobsStoreSession) -> None:
    first: UUID = await record(session, "a")
    second: UUID = await record(session, "b")
    third: UUID = await record(session, "c")
    fourth: UUID = await record(session, "a")

    assert await listed(session, names={"a"}) == [first, fourth]
    assert await listed(session, names={"b", "c"}) == [second, third]
    assert await listed(session, names={"unknown"}) == []
    assert await listed(session, names={"a", "unknown"}) == [first, fourth]


@pytest.mark.asyncio
async def test_query_filters_by_statuses(session: JobsStoreSession) -> None:
    states: dict[JobStatus, UUID] = {}
    # a claim takes the oldest claimable job: the pending one is made last
    order: tuple[JobStatus, ...] = ("claimed", "finished", "failed", "pending")
    for status in order:
        states[status] = await MAKERS[status][0](session)

    for status, identifier in states.items():
        assert await listed(session, statuses={status}) == [identifier]

    assert await listed(session, statuses={"pending", "failed"}) == [
        states["failed"],
        states["pending"],
    ]
    # a settled status mixed with one of pending and claimed tells those two apart all the same
    assert await listed(session, statuses={"claimed", "finished"}) == [
        states["claimed"],
        states["finished"],
    ]
    assert await listed(session, statuses={"pending", "finished"}) == [
        states["finished"],
        states["pending"],
    ]
    assert await listed(session, statuses={"pending", "claimed"}) == [
        states["claimed"],
        states["pending"],
    ]
    assert await listed(session, statuses=set(states)) == list(states.values())


@pytest.mark.asyncio
async def test_query_filters_by_status_pending_for_a_retried_job(
    session: JobsStoreSession,
) -> None:
    identifier: UUID = await make_retried(session)

    assert await listed(session, statuses={"pending"}) == [identifier]
    assert await listed(session, statuses={"claimed"}) == []


@pytest.mark.asyncio
async def test_query_filters_by_status_pending_for_an_expired_claim(
    session: JobsStoreSession,
) -> None:
    identifier: UUID = await make_expired(session)

    assert await listed(session, statuses={"pending"}) == [identifier]
    assert await listed(session, statuses={"claimed"}) == []


@pytest.mark.asyncio
async def test_query_combines_the_filters(session: JobsStoreSession) -> None:
    first: UUID = await record(session, "a")
    second: UUID = await record(session, "b")
    third: UUID = await record(session, "a")
    runner: UUID = uuid4()
    request: JobRequest | None = await session.claim(JobClaim(runner=runner, limits={"a": LONG}))
    assert request is not None
    assert request.identifier == first
    await session.release(
        JobRelease(runner=runner, identifier=request.identifier, outcome=JobFinish(content=CONTENT))
    )

    assert await listed(session, names={"a"}, statuses={"finished"}) == [first]
    assert await listed(session, names={"a"}, statuses={"pending"}) == [third]
    assert await listed(session, names={"b"}, statuses={"finished"}) == []
    assert await listed(session, names={"b"}, statuses={"pending"}) == [second]
    assert await listed(session, identifiers={first, second}, names={"a"}) == [first]
    assert (
        await listed(session, identifiers={first, second}, names={"a"}, statuses={"pending"}) == []
    )
    assert await listed(
        session,
        identifiers={first, second, third},
        names={"a", "b"},
        statuses={"pending", "failed"},
    ) == [second, third]


@pytest.mark.asyncio
@pytest.mark.parametrize("filter_name", ["identifiers", "names", "statuses"])
async def test_query_with_an_empty_collection_matches_nothing(
    session: JobsStoreSession,
    filter_name: str,
) -> None:
    await record(session)

    assert await listed(session, **{filter_name: set()}) == []


@pytest.mark.asyncio
async def test_query_summary_carries_the_attempts_and_the_creation_time(
    session: JobsStoreSession,
) -> None:
    before: datetime = datetime.now(UTC)
    identifier: UUID = await record(session)
    await claim(session, uuid4(), limit=SHORT)
    await asyncio.sleep(EXPIRED)
    await claim(session, uuid4(), limit=LONG)

    found: JobSummary = await summary(session, identifier)

    assert found.name == NAME
    assert abs((found.created - before).total_seconds()) < 5.0
    assert len(found.attempts) == 2
    assert found.attempts[0].started <= found.attempts[1].started


@pytest.mark.asyncio
@pytest.mark.parametrize("limit", [1, 2, 1000])
async def test_query_accepts_a_limit_within_the_range(
    session: JobsStoreSession,
    limit: int,
) -> None:
    page = await session.query(JobQuery(pagination=Pagination.of(limit=limit)))

    assert page.items == ()


@pytest.mark.asyncio
@pytest.mark.parametrize("limit", [0, -1, 1001])
async def test_query_refuses_a_limit_out_of_the_range(
    session: JobsStoreSession,
    limit: int,
) -> None:
    with pytest.raises(ValueError):
        await session.query(JobQuery(pagination=Pagination.of(limit=limit)))


@pytest.mark.asyncio
@pytest.mark.parametrize("token", ["garbage", "", "e30=", 5])
async def test_query_refuses_a_malformed_token(
    session: JobsStoreSession,
    token: str | int,
) -> None:
    await record(session)

    with pytest.raises(ValueError):
        await session.query(JobQuery(pagination=Pagination.of(token=token, limit=5)))


@pytest.mark.asyncio
@pytest.mark.parametrize("limit", [1, 2, 3, 7])
async def test_query_pages_walk_every_job_oldest_first_without_repeats(
    session: JobsStoreSession,
    limit: int,
) -> None:
    identifiers: list[UUID] = [await record(session) for _ in range(5)]

    walked: list[UUID] = []
    pagination: Pagination = Pagination.of(limit=limit)
    for _ in range(10):
        page = await session.query(JobQuery(pagination=pagination))
        assert len(page.items) <= limit
        walked.extend(item.identifier for item in page.items)
        if page.pagination.token is None:
            break

        pagination = page.pagination

    else:
        pytest.fail("the pages never ended")

    assert walked == identifiers


@pytest.mark.asyncio
async def test_query_token_of_a_page_continues_after_its_last_job(
    session: JobsStoreSession,
) -> None:
    first: UUID = await record(session)
    second: UUID = await record(session)
    third: UUID = await record(session)
    page = await session.query(JobQuery(pagination=Pagination.of(limit=2)))
    assert [item.identifier for item in page.items] == [first, second]
    assert page.pagination.token is not None

    fourth: UUID = await record(session)  # recorded after the page was taken
    following = await session.query(JobQuery(pagination=page.pagination))

    assert [item.identifier for item in following.items] == [third, fourth]


@pytest.mark.asyncio
async def test_query_token_of_the_last_job_continues_with_an_empty_page(
    session: JobsStoreSession,
) -> None:
    await record(session)
    await record(session)
    page = await session.query(JobQuery(pagination=Pagination.of(limit=2)))
    if page.pagination.token is None:
        return  # the store knows the page was the last one

    following = await session.query(JobQuery(pagination=page.pagination))

    assert following.items == ()
    assert following.pagination.token is None


@pytest.mark.asyncio
async def test_query_pages_keep_the_filters_given_with_each_page(
    session: JobsStoreSession,
) -> None:
    kept: list[UUID] = []
    for _ in range(5):
        kept.append(await record(session, "a"))
        await record(session, "b")

    page = await session.query(JobQuery(names={"a"}, pagination=Pagination.of(limit=2)))
    assert [item.identifier for item in page.items] == kept[:2]
    page = await session.query(JobQuery(names={"a"}, pagination=page.pagination))
    assert [item.identifier for item in page.items] == kept[2:4]
    page = await session.query(JobQuery(names={"a"}, pagination=page.pagination))
    assert [item.identifier for item in page.items] == kept[4:]


@pytest.mark.asyncio
async def test_query_pages_keep_a_mixed_status_filter(session: JobsStoreSession) -> None:
    states: dict[JobStatus, UUID] = {}
    # a claim takes the oldest claimable job: the pending one is made last
    for status in ("claimed", "finished", "failed", "pending"):
        states[status] = await MAKERS[status][0](session)

    statuses: set[JobStatus] = {"claimed", "finished"}
    page = await session.query(JobQuery(statuses=statuses, pagination=Pagination.of(limit=1)))
    assert [item.identifier for item in page.items] == [states["claimed"]]
    page = await session.query(JobQuery(statuses=statuses, pagination=page.pagination))
    assert [item.identifier for item in page.items] == [states["finished"]]
    if page.pagination.token is None:
        return  # the store knows the page was the last one

    page = await session.query(JobQuery(statuses=statuses, pagination=page.pagination))
    assert page.items == ()


# origin


@pytest.mark.asyncio
async def test_origin_is_handed_out_with_the_request(session: JobsStoreSession) -> None:
    origin: ObservabilityLink = ObservabilityLink(
        trace_id=uuid4(),
        scope_id=uuid4(),
        trace_context={
            "traceparent": "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01",
        },
    )
    identifier: UUID = await session.record(JobSpawn(name=NAME, argument=ARGUMENT, origin=origin))

    request: JobRequest | None = await claim(session)

    assert request is not None
    assert request.identifier == identifier
    assert request.origin == origin


@pytest.mark.asyncio
async def test_origin_without_trace_context_is_handed_out_with_the_request(
    session: JobsStoreSession,
) -> None:
    origin: ObservabilityLink = ObservabilityLink(
        trace_id=uuid4(),
        scope_id=uuid4(),
        trace_context={},
    )
    await session.record(JobSpawn(name=NAME, argument=ARGUMENT, origin=origin))

    request: JobRequest | None = await claim(session)

    assert request is not None
    assert request.origin == origin


@pytest.mark.asyncio
async def test_missing_origin_is_handed_out_as_missing(session: JobsStoreSession) -> None:
    await session.record(JobSpawn(name=NAME, argument=ARGUMENT))

    request: JobRequest | None = await claim(session)

    assert request is not None
    assert request.origin is Missing


@pytest.mark.asyncio
async def test_origin_stays_with_the_job_across_its_claims(session: JobsStoreSession) -> None:
    origin: ObservabilityLink = ObservabilityLink(
        trace_id=uuid4(),
        scope_id=uuid4(),
        trace_context={},
    )
    await session.record(JobSpawn(name=NAME, argument=ARGUMENT, origin=origin))
    first: JobRequest | None = await claim(session, limit=SHORT)
    assert first is not None
    await asyncio.sleep(EXPIRED)

    second: JobRequest | None = await claim(session)

    assert second is not None
    assert second.attempt == 2
    assert second.origin == origin


# validation


@pytest.mark.asyncio
@pytest.mark.parametrize("limit", [nan, inf, -inf, 0.0, -1.0, 0, MAXIMUM_TIME_LIMIT + 1.0])
async def test_claim_refuses_a_time_limit_out_of_range(
    session: JobsStoreSession,
    limit: float,
) -> None:
    await record(session)

    with pytest.raises(ValueError):
        await session.claim(JobClaim(runner=uuid4(), limits={NAME: limit}))

    with pytest.raises(ValueError):  # also for a name which matches no job
        await session.claim(JobClaim(runner=uuid4(), limits={NAME: LONG, "other": limit}))

    assert await claim(session) is not None  # nothing was claimed by the refused calls


@pytest.mark.asyncio
@pytest.mark.parametrize("delay", [nan, inf, -inf, -1.0, -0.001, MAXIMUM_TIME_LIMIT + 1.0])
async def test_release_refuses_a_retry_delay_out_of_range(
    session: JobsStoreSession,
    delay: float,
) -> None:
    runner: UUID = uuid4()
    request: JobRequest = await claimed(session, runner)

    with pytest.raises(ValueError):
        await session.release(
            JobRelease(
                runner=runner,
                identifier=request.identifier,
                outcome=JobRetry(delay=delay, detail="ValueError"),
            )
        )

    assert (await summary(session, request.identifier)).attempts[-1].end is Missing


@pytest.mark.asyncio
async def test_release_accepts_a_retry_delay_of_zero(session: JobsStoreSession) -> None:
    runner: UUID = uuid4()
    request: JobRequest = await claimed(session, runner)

    await session.release(
        JobRelease(
            runner=runner,
            identifier=request.identifier,
            outcome=JobRetry(delay=0.0, detail="ValueError"),
        )
    )

    again: JobRequest | None = await claim(session)
    assert again is not None
    assert again.attempt == 2


# per store: what the stores legitimately differ in


@pytest.mark.asyncio
async def test_memory_store_keeps_the_result_text_as_given(
    kind: Kind,
    session: JobsStoreSession,
) -> None:
    if kind != "memory":
        pytest.skip("JSONB normalizes the text, see the postgres test")

    runner: UUID = uuid4()
    request: JobRequest = await claimed(session, runner)
    await session.release(
        JobRelease(runner=runner, identifier=request.identifier, outcome=JobFinish(content=CONTENT))
    )

    outcome = await session.fetch(JobFetch(identifier=request.identifier))

    assert isinstance(outcome, JobResult)
    assert outcome.content == CONTENT


@pytest.mark.asyncio
async def test_postgres_store_normalizes_the_json_text(
    kind: Kind,
    session: JobsStoreSession,
) -> None:
    if kind == "memory":
        pytest.skip("only JSONB normalizes the text")

    identifier: UUID = await record(session, argument='{"b":   [1,2], "a": null,"a": 2}')
    runner: UUID = uuid4()
    request: JobRequest | None = await claim(session, runner)
    assert request is not None
    await session.release(
        JobRelease(
            runner=runner,
            identifier=request.identifier,
            outcome=JobFinish(content='{"b":   [1,2], "a": null}'),
        )
    )

    outcome = await session.fetch(JobFetch(identifier=identifier))

    assert request.content != '{"b":   [1,2], "a": null,"a": 2}'
    assert json.loads(request.content) == {"a": 2, "b": [1, 2]}  # the last duplicate key wins
    assert isinstance(outcome, JobResult)
    assert json.loads(outcome.content) == {"a": None, "b": [1, 2]}


@pytest.mark.asyncio
async def test_postgres_store_keeps_every_settled_job(
    kind: Kind,
    session: JobsStoreSession,
) -> None:
    if kind == "memory":
        pytest.skip("only the in-memory store removes settled jobs, see test_job_prune")

    identifiers: list[UUID] = []
    for _ in range(257):
        runner: UUID = uuid4()
        request: JobRequest = await claimed(session, runner)
        await session.release(
            JobRelease(
                runner=runner, identifier=request.identifier, outcome=JobFail(detail="ValueError")
            )
        )
        identifiers.append(request.identifier)

    assert await listed(session) == identifiers
    assert isinstance(await session.fetch(JobFetch(identifier=identifiers[0])), JobError)


# return


@pytest.mark.asyncio
async def test_return_makes_the_job_claimable_at_once_without_counting_the_try(
    session: JobsStoreSession,
) -> None:
    runner: UUID = uuid4()
    request: JobRequest = await claimed(session, runner)
    assert request.attempt == 1

    await session.release(
        JobRelease(runner=runner, identifier=request.identifier, outcome=JobReturn())
    )

    found: JobSummary = await summary(session, request.identifier)
    assert found.status == "pending"
    (attempt,) = found.attempts
    assert isinstance(attempt.end, JobAttemptReturned)
    assert attempt.end.ended >= attempt.started
    again: JobRequest | None = await claim(session)
    assert again is not None
    assert again.identifier == request.identifier
    assert again.attempt == 1  # the returned claim is not a try
    assert len((await summary(session, request.identifier)).attempts) == 2


@pytest.mark.asyncio
async def test_returns_do_not_count_while_expired_claims_do(
    session: JobsStoreSession,
) -> None:
    first: UUID = uuid4()
    request: JobRequest = await claimed(session, first, limit=SHORT)
    await session.release(
        JobRelease(runner=first, identifier=request.identifier, outcome=JobReturn())
    )
    second: UUID = uuid4()
    again: JobRequest | None = await claim(session, second, limit=SHORT)
    assert again is not None
    assert again.attempt == 1
    await asyncio.sleep(EXPIRED)  # expires without a release

    third: JobRequest | None = await claim(session, uuid4())
    assert third is not None
    assert third.attempt == 2  # the expired claim counts, the returned one does not


@pytest.mark.asyncio
async def test_return_does_not_settle_the_job(session: JobsStoreSession) -> None:
    runner: UUID = uuid4()
    request: JobRequest = await claimed(session, runner)

    await session.release(
        JobRelease(runner=runner, identifier=request.identifier, outcome=JobReturn())
    )

    assert await session.fetch(JobFetch(identifier=request.identifier)) == JobPending(
        name=NAME, identifier=request.identifier
    )
    assert await listed(session, statuses={"pending"}) == [request.identifier]
    assert await listed(session, statuses={"finished", "failed"}) == []
    # nor does it make the job unclaimable for the same runner later
    assert await claim(session, runner) is not None


@pytest.mark.asyncio
async def test_return_by_a_runner_which_does_not_hold_the_job_is_ignored(
    session: JobsStoreSession,
) -> None:
    runner: UUID = uuid4()
    request: JobRequest = await claimed(session, runner)

    await session.release(
        JobRelease(runner=uuid4(), identifier=request.identifier, outcome=JobReturn())
    )
    await session.release(JobRelease(runner=runner, identifier=uuid4(), outcome=JobReturn()))

    found: JobSummary = await summary(session, request.identifier)
    assert found.status == "claimed"
    assert found.attempts[-1].end is Missing
    assert await claim(session) is None


@pytest.mark.asyncio
async def test_return_of_an_ended_attempt_is_ignored(session: JobsStoreSession) -> None:
    runner: UUID = uuid4()
    request: JobRequest = await claimed(session, runner)
    await session.release(
        JobRelease(runner=runner, identifier=request.identifier, outcome=JobFinish(content=CONTENT))
    )

    await session.release(
        JobRelease(runner=runner, identifier=request.identifier, outcome=JobReturn())
    )

    found: JobSummary = await summary(session, request.identifier)
    assert found.status == "finished"
    assert isinstance(found.attempts[-1].end, JobAttemptFinished)


# maximum


@pytest.mark.asyncio
async def test_the_maximum_time_limit_and_retry_delay_are_accepted(
    session: JobsStoreSession,
) -> None:
    runner: UUID = uuid4()
    request: JobRequest = await claimed(session, runner, limit=MAXIMUM_TIME_LIMIT)

    await session.release(
        JobRelease(
            runner=runner,
            identifier=request.identifier,
            outcome=JobRetry(delay=MAXIMUM_TIME_LIMIT),
        )
    )

    found: JobSummary = await summary(session, request.identifier)
    assert found.status == "pending"
    assert isinstance(found.attempts[-1].end, JobAttemptRetried)
    assert await claim(session) is None  # waits for its retry


# content a store cannot hold

UNHOLDABLE = (
    pytest.param('{"s":"a\\u0000b"}', id="nul"),
    pytest.param('{"s":"\\ud800"}', id="lone-surrogate"),
)


@pytest.mark.asyncio
@pytest.mark.parametrize("content", UNHOLDABLE)
async def test_record_of_an_argument_the_store_cannot_hold_is_rejected(
    kind: Kind,
    session: JobsStoreSession,
    content: str,
) -> None:
    if kind == "memory":
        pytest.skip("the in-memory store holds any content")

    with pytest.raises(JobContentRejected) as caught:
        await session.record(JobSpawn(name=NAME, argument=content))

    assert "u0000" not in str(caught.value) and "ud800" not in str(caught.value)
    assert caught.value.__cause__ is None
    assert await claim(session) is None  # nothing was stored
    assert await listed(session) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("content", UNHOLDABLE)
async def test_release_of_a_result_the_store_cannot_hold_is_rejected_and_changes_nothing(
    kind: Kind,
    session: JobsStoreSession,
    content: str,
) -> None:
    if kind == "memory":
        pytest.skip("the in-memory store holds any content")

    runner: UUID = uuid4()
    request: JobRequest = await claimed(session, runner)

    with pytest.raises(JobContentRejected) as caught:
        await session.release(
            JobRelease(
                runner=runner,
                identifier=request.identifier,
                outcome=JobFinish(content=content),
            )
        )

    assert "u0000" not in str(caught.value) and "ud800" not in str(caught.value)
    assert caught.value.__cause__ is None
    found: JobSummary = await summary(session, request.identifier)
    assert found.status == "claimed"
    assert found.attempts[-1].end is Missing

    # the runner can still fail the job, which is what the executor does
    await session.release(
        JobRelease(
            runner=runner,
            identifier=request.identifier,
            outcome=JobFail(detail="JobContentRejected"),
        )
    )
    assert (await summary(session, request.identifier)).status == "failed"


class Text(State):
    text: str = ""


@Jobs.register(name="contract_unholdable_result", retry_limit=2)
async def unholdable(request: Text) -> Text:
    return Text(text="a\u0000b")


@pytest.mark.asyncio
async def test_a_result_the_store_cannot_hold_fails_the_job_once_through_the_runtime(
    kind: Kind,
    session: JobsStoreSession,
) -> None:
    if kind == "memory":
        pytest.skip("the in-memory store holds any content")

    @asynccontextmanager
    async def opening() -> AsyncGenerator[JobsStoreSession]:
        yield session

    async with Jobs.scope(store=JobsStore(opening=opening)):
        job: Job[Text] = await Jobs.spawn(unholdable, Text())
        with pytest.raises(JobException) as caught:
            await settled_result(job, timeout=10)

    assert caught.value.detail == "JobContentRejected"
    found: JobSummary = await summary(session, job.identifier)
    assert found.status == "failed"
    assert len(found.attempts) == 1  # run once, never retried
    assert isinstance(found.attempts[0].end, JobAttemptFailed)
    assert found.attempts[0].end.detail == "JobContentRejected"


# shutdown of the runtime


def stopping_by(session: JobsStoreSession) -> JobsStore:
    @asynccontextmanager
    async def opening() -> AsyncGenerator[JobsStoreSession]:
        yield session

    return JobsStore(opening=opening)


@pytest.mark.asyncio
async def test_try_stopped_by_the_shutdown_past_its_deadline_fails_with_timeout(
    kind: Kind,
    session: JobsStoreSession,
) -> None:
    expired: asyncio.Event = asyncio.Event()

    @Jobs.register(name=f"contract_shutdown_expired_{kind}", retry_limit=0, time_limit=SHORT)
    async def ignoring_the_time_limit(request: Text) -> Text:
        try:
            await asyncio.sleep(LONG)

        except asyncio.CancelledError:  # the time limit, the job keeps waiting
            expired.set()

        await asyncio.sleep(LONG)  # stopped by the shutdown
        return Text()

    # the try holds the only slot: the job, claimable again from its deadline, is not claimed
    # again before the shutdown
    async with Jobs.scope(store=stopping_by(session), concurrency_limit=1):
        job: Job[Text] = await Jobs.spawn(ignoring_the_time_limit, Text())
        await asyncio.wait_for(expired.wait(), 5)

    found: JobSummary = await summary(session, job.identifier)
    # the deadline of the runtime ends no later than the one of the store, so the failure arrives
    # late or just in time: either way the attempt ends as failed and the try is counted
    assert len(found.attempts) == 1
    assert isinstance(found.attempts[0].end, JobAttemptFailed)
    assert found.attempts[0].end.detail == "TimeoutError"


@pytest.mark.asyncio
async def test_result_returned_after_the_shutdown_past_the_deadline_finishes_the_job(
    kind: Kind,
    session: JobsStoreSession,
) -> None:
    expired: asyncio.Event = asyncio.Event()

    @Jobs.register(name=f"contract_shutdown_late_result_{kind}", retry_limit=0, time_limit=SHORT)
    async def returning_late(request: Text) -> Text:
        try:
            await asyncio.sleep(LONG)

        except asyncio.CancelledError:  # the time limit, the job keeps waiting
            expired.set()

        try:
            await asyncio.sleep(LONG)

        except asyncio.CancelledError:  # the shutdown, ignored too
            pass

        return Text(text="late")

    # the try holds the only slot: the job, claimable again from its deadline, is not claimed
    # again before the shutdown
    async with Jobs.scope(store=stopping_by(session), concurrency_limit=1):
        job: Job[Text] = await Jobs.spawn(returning_late, Text())
        await asyncio.wait_for(expired.wait(), 5)

    found: JobSummary = await summary(session, job.identifier)
    # a late result is taken while the job is pending, also once the runtime stopped the try
    assert found.status == "finished"
    assert len(found.attempts) == 1
    assert isinstance(found.attempts[0].end, JobAttemptFinished)
    outcome = await session.fetch(JobFetch(identifier=job.identifier))
    assert isinstance(outcome, JobResult)
    assert json.loads(outcome.content) == {"text": "late"}


@pytest.mark.asyncio
async def test_result_returned_after_the_shutdown_before_the_deadline_finishes_the_job(
    kind: Kind,
    session: JobsStoreSession,
) -> None:
    started: asyncio.Event = asyncio.Event()

    @Jobs.register(name=f"contract_shutdown_result_{kind}", retry_limit=0, time_limit=LONG)
    async def returning_at_shutdown(request: Text) -> Text:
        started.set()
        try:
            await asyncio.sleep(LONG)

        except asyncio.CancelledError:  # the shutdown, ignored
            pass

        return Text(text="kept")

    async with Jobs.scope(store=stopping_by(session)):
        job: Job[Text] = await Jobs.spawn(returning_at_shutdown, Text())
        await asyncio.wait_for(started.wait(), 5)

    found: JobSummary = await summary(session, job.identifier)
    # the result is taken, not given back to run the job and its side effects again
    assert found.status == "finished"
    assert len(found.attempts) == 1
    assert isinstance(found.attempts[0].end, JobAttemptFinished)
    outcome = await session.fetch(JobFetch(identifier=job.identifier))
    assert isinstance(outcome, JobResult)
    assert json.loads(outcome.content) == {"text": "kept"}
    assert await claim(session, name=f"contract_shutdown_result_{kind}") is None


@pytest.mark.asyncio
async def test_try_stopped_by_the_shutdown_past_its_deadline_is_counted_and_retried(
    kind: Kind,
    session: JobsStoreSession,
) -> None:
    expired: asyncio.Event = asyncio.Event()
    name: str = f"contract_shutdown_expired_retried_{kind}"

    @Jobs.register(
        name=name,
        retry_limit=1,
        retry_delay=0.0,
        time_limit=SHORT,
    )
    async def ignoring_the_time_limit(request: Text) -> Text:
        try:
            await asyncio.sleep(LONG)

        except asyncio.CancelledError:  # the time limit, the job keeps waiting
            expired.set()

        await asyncio.sleep(LONG)  # stopped by the shutdown
        return Text()

    # the try holds the only slot: the job, claimable again from its deadline, is not claimed
    # again before the shutdown
    async with Jobs.scope(store=stopping_by(session), concurrency_limit=1):
        job: Job[Text] = await Jobs.spawn(ignoring_the_time_limit, Text())
        await asyncio.wait_for(expired.wait(), 5)

    found: JobSummary = await summary(session, job.identifier)
    assert len(found.attempts) == 1
    # failed when the retry arrives past the deadline of the store, retried when it arrives just
    # before it - which one depends on the clocks, the try is counted either way
    assert isinstance(found.attempts[0].end, JobAttemptFailed | JobAttemptRetried)
    assert found.attempts[0].end.detail == "TimeoutError"
    again: JobRequest | None = await claim(session, name=name)
    assert again is not None
    assert again.attempt == 2


@pytest.mark.asyncio
async def test_try_stopped_by_the_shutdown_before_its_deadline_is_given_back_uncounted(
    kind: Kind,
    session: JobsStoreSession,
) -> None:
    started: asyncio.Event = asyncio.Event()
    name: str = f"contract_shutdown_in_time_{kind}"

    @Jobs.register(name=name, retry_limit=0)
    async def waiting(request: Text) -> Text:
        started.set()
        await asyncio.sleep(LONG)
        return Text()

    async with Jobs.scope(store=stopping_by(session)):
        job: Job[Text] = await Jobs.spawn(waiting, Text())
        await asyncio.wait_for(started.wait(), 5)

    found: JobSummary = await summary(session, job.identifier)
    assert found.status == "pending"
    assert len(found.attempts) == 1
    assert isinstance(found.attempts[0].end, JobAttemptReturned)
    again: JobRequest | None = await claim(session, name=name)
    assert again is not None
    assert again.attempt == 1


# cancel


async def cancel(
    session: JobsStoreSession,
    identifier: UUID,
) -> JobSummary | Missing:
    return await session.cancel(JobCancel(identifier=identifier))


@pytest.mark.asyncio
async def test_cancel_of_a_pending_job_settles_it_and_it_is_never_claimed(
    session: JobsStoreSession,
) -> None:
    identifier: UUID = await record(session)

    cancelled = await cancel(session, identifier)

    assert isinstance(cancelled, JobSummary)
    assert cancelled.status == "cancelled"
    assert cancelled.identifier == identifier
    assert cancelled.cancelled is not Missing
    assert await claim(session) is None
    assert await session.fetch(JobFetch(identifier=identifier)) == JobCancelled(
        name=NAME, identifier=identifier
    )
    assert (await summary(session, identifier)).status == "cancelled"


@pytest.mark.asyncio
async def test_cancel_is_idempotent_and_keeps_the_time_of_the_first(
    session: JobsStoreSession,
) -> None:
    identifier: UUID = await record(session)
    first = await cancel(session, identifier)
    await asyncio.sleep(0.05)

    second = await cancel(session, identifier)

    assert isinstance(first, JobSummary)
    assert isinstance(second, JobSummary)
    assert first.cancelled is not Missing
    assert second.cancelled == first.cancelled
    assert second.status == "cancelled"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("outcome", "recorded"),
    [
        (JobFinish(content=CONTENT), JobAttemptFinished),
        (JobFail(detail="ValueError"), JobAttemptFailed),
        (JobRetry(delay=0.0, detail="ValueError"), JobAttemptFailed),
        (JobReturn(), None),
    ],
    ids=["finish", "fail", "retry", "return"],
)
async def test_release_of_a_cancelled_job_is_recorded_on_its_attempt_only(
    session: JobsStoreSession,
    outcome: JobFinish | JobFail | JobRetry | JobReturn,
    recorded: type[JobAttemptFinished | JobAttemptFailed] | None,
) -> None:
    runner: UUID = uuid4()
    request: JobRequest = await claimed(session, runner)
    cancelled = await cancel(session, request.identifier)

    await session.release(JobRelease(runner=runner, identifier=request.identifier, outcome=outcome))

    found: JobSummary = await summary(session, request.identifier)
    assert found.status == "cancelled"
    assert found.claimable is Missing
    assert isinstance(cancelled, JobSummary)
    assert found.updated == cancelled.updated
    if recorded is None:
        assert found.attempts[-1].end is Missing

    else:
        assert isinstance(found.attempts[-1].end, recorded)
    assert isinstance(
        await session.fetch(JobFetch(identifier=request.identifier)),
        JobCancelled,
    )
    assert await claim(session) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("settle", [make_finished, make_failed], ids=["finished", "failed"])
async def test_cancel_of_a_settled_job_leaves_it_unchanged(
    session: JobsStoreSession,
    settle: Callable[[JobsStoreSession], Awaitable[UUID]],
) -> None:
    identifier: UUID = await settle(session)
    before: JobSummary = await summary(session, identifier)

    after = await cancel(session, identifier)

    assert after == before
    assert isinstance(after, JobSummary)
    assert after.cancelled is Missing
    assert after.status in ("finished", "failed")


@pytest.mark.asyncio
async def test_cancel_of_an_unknown_job_is_missing(session: JobsStoreSession) -> None:
    assert await cancel(session, uuid4()) is Missing


@pytest.mark.asyncio
async def test_query_filters_by_the_cancelled_status(session: JobsStoreSession) -> None:
    kept: UUID = await record(session)
    dropped: UUID = await record(session)
    await cancel(session, dropped)

    assert await listed(session, statuses={"cancelled"}) == [dropped]
    assert await listed(session, statuses={"pending"}) == [kept]
    assert await listed(session, identifiers={kept, dropped}) == [kept, dropped]
    assert await listed(session, identifiers={dropped}) == [dropped]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "state",
    ["pending", "claimed", "expired", "retried", "finished", "failed", "returned", "late_failed"],
)
async def test_updated_of_each_state(
    session: JobsStoreSession,
    state: str,
) -> None:
    make, _ = MAKERS[state]

    found: JobSummary = await summary(session, await make(session))

    if state == "pending":
        assert found.updated == found.created

    elif state == "claimed":
        assert found.updated == found.attempts[-1].started

    elif state == "expired":
        assert found.updated == found.claimable

    else:
        end = found.attempts[-1].end
        assert isinstance(
            end,
            JobAttemptFinished | JobAttemptRetried | JobAttemptFailed | JobAttemptReturned,
        )
        assert found.updated == end.ended


@pytest.mark.asyncio
async def test_updated_of_a_cancelled_job_is_the_time_of_its_cancellation(
    session: JobsStoreSession,
) -> None:
    cancelled = await cancel(session, await make_claimed(session))

    assert isinstance(cancelled, JobSummary)
    assert cancelled.cancelled is not Missing
    assert cancelled.updated == cancelled.cancelled


# schedules

KEY = "every-minute"
PERIOD = 60.0


async def schedule(
    session: JobsStoreSession,
    key: str = KEY,
    *,
    name: str = NAME,
    argument: str = ARGUMENT,
    period: float = PERIOD,
    delay: float = 0.0,
) -> JobSchedule:
    return await session.schedule(
        JobSchedulePut(key=key, name=name, argument=argument, period=period, delay=delay)
    )


async def held(
    session: JobsStoreSession,
    key: str = KEY,
) -> JobSchedule | None:
    page = await session.schedules(JobSchedulesQuery(keys={key}, pagination=Pagination.of(limit=1)))
    return page.items[0] if page.items else None


async def unsettled(
    session: JobsStoreSession,
    key: str = KEY,
) -> list[JobSummary]:
    # the jobs the schedule of the key recorded which are not settled, oldest first
    page = await session.query(
        JobQuery(statuses={"pending", "claimed"}, pagination=Pagination.of(limit=1000))
    )
    return [item for item in page.items if item.schedule == key]


async def successor(
    session: JobsStoreSession,
    key: str = KEY,
) -> JobSummary:
    # the one unsettled job of the schedule, which is its occurrence
    (found,) = await unsettled(session, key)
    current: JobSchedule | None = await held(session, key)
    assert current is not None
    assert current.occurrence == found.identifier
    assert found.status == "pending"
    assert found.attempts == ()
    return found


def claimable_of(found: JobSummary) -> datetime:
    assert isinstance(found.claimable, datetime)
    return found.claimable


async def release(
    session: JobsStoreSession,
    runner: UUID,
    identifier: UUID,
    outcome: JobFinish | JobFail | JobRetry | JobReturn,
) -> None:
    await session.release(JobRelease(runner=runner, identifier=identifier, outcome=outcome))


@pytest.mark.asyncio
async def test_schedule_of_a_new_key_records_a_pending_occurrence_claimable_at_once(
    session: JobsStoreSession,
) -> None:
    before: datetime = datetime.now(UTC)
    stored: JobSchedule = await schedule(session)
    spawned: UUID = await record(session)

    assert stored == JobSchedule(
        key=KEY,
        name=NAME,
        period=PERIOD,
        delay=0.0,
        occurrence=stored.occurrence,
    )
    assert await held(session) == stored
    found: JobSummary = await summary(session, stored.occurrence)
    assert found.status == "pending"
    assert found.name == NAME
    assert found.schedule == KEY
    assert found.attempts == ()
    assert found.claimable == found.created
    # the clocks of a server may differ a little from the local one
    assert abs((found.created - before).total_seconds()) < 5.0
    assert (await summary(session, spawned)).schedule is Missing

    request: JobRequest | None = await claim(session)
    assert request is not None
    assert request.identifier == stored.occurrence
    assert request.attempt == 1
    assert request.origin is Missing
    assert same_json(json.loads(request.content), json.loads(ARGUMENT))


@pytest.mark.asyncio
async def test_schedule_with_a_delay_makes_its_occurrence_claimable_after_it(
    session: JobsStoreSession,
) -> None:
    stored: JobSchedule = await schedule(session, delay=30.0)

    assert stored.delay == 30.0
    found: JobSummary = await summary(session, stored.occurrence)
    assert claimable_of(found) - found.created == timedelta(seconds=30)
    assert await claim(session) is None


@pytest.mark.asyncio
async def test_schedule_with_an_equal_definition_changes_nothing(
    session: JobsStoreSession,
) -> None:
    first: JobSchedule = await schedule(session, delay=30.0)
    before: JobSummary = await summary(session, first.occurrence)

    second: JobSchedule = await schedule(session, delay=30.0)

    assert second == first
    assert await summary(session, first.occurrence) == before
    assert [found.identifier for found in await unsettled(session)] == [first.occurrence]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("name", "argument"),
    [("renamed", ARGUMENT), (NAME, '{"a": 2}')],
    ids=["name", "argument"],
)
async def test_schedule_with_a_changed_name_or_argument_replaces_an_unstarted_occurrence(
    session: JobsStoreSession,
    name: str,
    argument: str,
) -> None:
    first: JobSchedule = await schedule(session)
    due: datetime = claimable_of(await summary(session, first.occurrence))

    second: JobSchedule = await schedule(session, name=name, argument=argument)

    assert second.occurrence != first.occurrence
    assert second.name == name
    old: JobSummary = await summary(session, first.occurrence)
    assert old.status == "cancelled"
    assert old.name == NAME
    # the replaced occurrence keeps its due time, and its cancellation records no successor
    new: JobSummary = await successor(session)
    assert new.identifier == second.occurrence
    assert new.name == name
    assert claimable_of(new) == due
    request: JobRequest | None = await claim(session, name=name)
    assert request is not None
    assert request.identifier == second.occurrence
    assert same_json(json.loads(request.content), json.loads(argument))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("period", "delay"),
    [(120.0, 10.0), (PERIOD, 30.0), (PERIOD, 0.0)],
    ids=["period", "delay", "no-delay"],
)
async def test_schedule_with_a_changed_period_or_delay_retimes_an_unstarted_occurrence(
    session: JobsStoreSession,
    period: float,
    delay: float,
) -> None:
    first: JobSchedule = await schedule(session, delay=10.0)

    second: JobSchedule = await schedule(session, period=period, delay=delay)

    assert second.occurrence != first.occurrence
    assert (second.period, second.delay) == (period, delay)
    assert await held(session) == second
    assert (await summary(session, first.occurrence)).status == "cancelled"
    new: JobSummary = await successor(session)
    assert claimable_of(new) - new.created == timedelta(seconds=delay)
    # cancelled before it is due, the occurrence is skipped: the next point of the new grid
    await cancel(session, new.identifier)
    following: JobSummary = await successor(session)
    assert claimable_of(following) == claimable_of(new) + timedelta(seconds=period)


@pytest.mark.asyncio
async def test_schedule_change_of_the_name_leaves_a_started_occurrence_on_its_grid(
    session: JobsStoreSession,
) -> None:
    first: JobSchedule = await schedule(session)
    due: datetime = claimable_of(await summary(session, first.occurrence))
    runner: UUID = uuid4()
    request: JobRequest | None = await claim(session, runner)
    assert request is not None

    second: JobSchedule = await schedule(session, name="renamed", argument='{"a": 2}')

    assert second.occurrence == first.occurrence
    assert second.name == "renamed"
    running: JobSummary = await summary(session, first.occurrence)
    assert running.status == "claimed"
    assert running.name == NAME
    await release(session, runner, first.occurrence, JobFinish(content=CONTENT))
    following: JobSummary = await successor(session)
    assert following.name == "renamed"
    assert claimable_of(following) == due + timedelta(seconds=PERIOD)


@pytest.mark.asyncio
async def test_schedule_change_of_the_timing_starts_a_new_grid_after_a_started_occurrence(
    session: JobsStoreSession,
) -> None:
    first: JobSchedule = await schedule(session)
    runner: UUID = uuid4()
    request: JobRequest | None = await claim(session, runner)
    assert request is not None

    second: JobSchedule = await schedule(session, period=120.0, delay=5.0)

    assert second.occurrence == first.occurrence
    assert (await summary(session, first.occurrence)).status == "claimed"
    await release(session, runner, first.occurrence, JobFinish(content=CONTENT))
    settled: JobSummary = await summary(session, first.occurrence)
    following: JobSummary = await successor(session)
    # the first point of the new grid: the delay after the change, before the old next point
    assert timedelta(0) < claimable_of(following) - settled.updated <= timedelta(seconds=5)
    await cancel(session, following.identifier)
    assert claimable_of(await successor(session)) == claimable_of(following) + timedelta(
        seconds=120
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("outcome", "status"),
    [(JobFinish(content=CONTENT), "finished"), (JobFail(detail="ValueError"), "failed")],
    ids=["finish", "fail"],
)
async def test_release_which_settles_an_occurrence_records_one_successor(
    session: JobsStoreSession,
    outcome: JobFinish | JobFail,
    status: JobStatus,
) -> None:
    stored: JobSchedule = await schedule(session)
    due: datetime = claimable_of(await summary(session, stored.occurrence))
    runner: UUID = uuid4()
    request: JobRequest | None = await claim(session, runner)
    assert request is not None

    await release(session, runner, stored.occurrence, outcome)

    settled: JobSummary = await summary(session, stored.occurrence)
    assert settled.status == status
    following: JobSummary = await successor(session)
    assert following.name == NAME
    assert following.schedule == KEY
    assert claimable_of(following) == due + timedelta(seconds=PERIOD)
    assert claimable_of(following) > settled.updated
    # the settled job is no occurrence any more: nothing it goes through records another one
    await release(session, runner, stored.occurrence, outcome)
    await cancel(session, stored.occurrence)
    assert await successor(session) == following


@pytest.mark.asyncio
@pytest.mark.parametrize("started", [False, True], ids=["pending", "claimed"])
async def test_cancel_of_an_occurrence_records_one_successor_skipping_its_point(
    session: JobsStoreSession,
    started: bool,
) -> None:
    stored: JobSchedule = await schedule(session, delay=0.0 if started else 30.0)
    due: datetime = claimable_of(await summary(session, stored.occurrence))
    if started:
        assert await claim(session) is not None

    cancelled = await cancel(session, stored.occurrence)

    assert isinstance(cancelled, JobSummary)
    assert cancelled.status == "cancelled"
    following: JobSummary = await successor(session)
    assert claimable_of(following) == due + timedelta(seconds=PERIOD)
    await cancel(session, stored.occurrence)
    assert await successor(session) == following


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "outcome",
    [JobRetry(delay=0.0, detail="ValueError"), JobReturn()],
    ids=["retry", "return"],
)
async def test_release_which_gives_an_occurrence_back_records_no_successor(
    session: JobsStoreSession,
    outcome: JobRetry | JobReturn,
) -> None:
    stored: JobSchedule = await schedule(session)
    runner: UUID = uuid4()
    assert await claim(session, runner) is not None

    await release(session, runner, stored.occurrence, outcome)

    found: JobSummary = await summary(session, stored.occurrence)
    assert found.status == "pending"
    assert [item.identifier for item in await unsettled(session)] == [stored.occurrence]
    assert await held(session) == stored


@pytest.mark.asyncio
async def test_late_finish_of_a_pending_occurrence_records_one_successor(
    session: JobsStoreSession,
) -> None:
    stored: JobSchedule = await schedule(session)
    due: datetime = claimable_of(await summary(session, stored.occurrence))
    runner: UUID = uuid4()
    assert await claim(session, runner, limit=SHORT) is not None
    await asyncio.sleep(EXPIRED)

    await release(session, runner, stored.occurrence, JobFinish(content=CONTENT))

    assert (await summary(session, stored.occurrence)).status == "finished"
    assert claimable_of(await successor(session)) == due + timedelta(seconds=PERIOD)


@pytest.mark.asyncio
async def test_late_failure_of_a_pending_occurrence_records_no_successor(
    session: JobsStoreSession,
) -> None:
    stored: JobSchedule = await schedule(session)
    runner: UUID = uuid4()
    assert await claim(session, runner, limit=SHORT) is not None
    await asyncio.sleep(EXPIRED)

    await release(session, runner, stored.occurrence, JobFail(detail="ValueError"))

    assert (await summary(session, stored.occurrence)).status == "pending"
    assert [item.identifier for item in await unsettled(session)] == [stored.occurrence]


@pytest.mark.asyncio
async def test_successor_of_an_occurrence_settled_past_its_next_point_skips_to_the_grid(
    session: JobsStoreSession,
) -> None:
    period: timedelta = timedelta(seconds=MINIMUM_SCHEDULE_PERIOD)
    stored: JobSchedule = await schedule(session, period=MINIMUM_SCHEDULE_PERIOD)
    due: datetime = claimable_of(await summary(session, stored.occurrence))
    runner: UUID = uuid4()
    assert await claim(session, runner) is not None
    # past the next point of the grid, which the running occurrence covered
    await asyncio.sleep(
        max(0.0, (due + period * 1.1 - datetime.now(UTC)).total_seconds()),
    )

    await release(session, runner, stored.occurrence, JobFinish(content=CONTENT))

    settled: JobSummary = await summary(session, stored.occurrence)
    following: datetime = claimable_of(await successor(session))
    assert settled.updated < following <= settled.updated + period
    assert following >= due + 2 * period
    assert (following - due) % period == timedelta(0)


@pytest.mark.asyncio
async def test_unschedule_removes_the_schedule_and_cancels_an_unstarted_occurrence(
    session: JobsStoreSession,
) -> None:
    stored: JobSchedule = await schedule(session, delay=30.0)

    dropped = await session.unschedule(JobScheduleDrop(key=KEY))

    assert dropped == stored
    assert await held(session) is None
    found: JobSummary = await summary(session, stored.occurrence)
    assert found.status == "cancelled"
    assert found.schedule == KEY
    assert await unsettled(session) == []
    assert await session.unschedule(JobScheduleDrop(key=KEY)) is Missing


@pytest.mark.asyncio
async def test_unschedule_leaves_a_started_occurrence_to_its_end_without_a_successor(
    session: JobsStoreSession,
) -> None:
    stored: JobSchedule = await schedule(session)
    runner: UUID = uuid4()
    assert await claim(session, runner) is not None

    dropped = await session.unschedule(JobScheduleDrop(key=KEY))

    assert dropped == stored
    assert await held(session) is None
    assert (await summary(session, stored.occurrence)).status == "claimed"
    await release(session, runner, stored.occurrence, JobRetry(delay=0.0))
    assert await claim(session, runner) is not None  # its retries included
    await release(session, runner, stored.occurrence, JobFinish(content=CONTENT))
    found: JobSummary = await summary(session, stored.occurrence)
    assert found.status == "finished"
    assert found.schedule == KEY
    assert await unsettled(session) == []


@pytest.mark.asyncio
async def test_unschedule_of_an_unknown_key_is_missing(session: JobsStoreSession) -> None:
    await schedule(session, "other")

    assert await session.unschedule(JobScheduleDrop(key=KEY)) is Missing
    assert await held(session, "other") is not None


@pytest.mark.asyncio
async def test_started_occurrence_of_a_removed_schedule_does_not_chain_into_a_new_one(
    session: JobsStoreSession,
) -> None:
    old: JobSchedule = await schedule(session)
    runner: UUID = uuid4()
    assert await claim(session, runner) is not None
    await session.unschedule(JobScheduleDrop(key=KEY))

    new: JobSchedule = await schedule(session, delay=30.0)
    await release(session, runner, old.occurrence, JobFinish(content=CONTENT))

    assert new.occurrence != old.occurrence
    assert await successor(session) == await summary(session, new.occurrence)


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["cancelled", "finished"])
@pytest.mark.parametrize(
    "changes",
    [
        pytest.param({}, id="equal"),
        pytest.param({"argument": '{"a": 2}'}, id="argument"),
        pytest.param({"argument": '{"a": 2}', "period": 120.0}, id="period"),
        pytest.param({"argument": '{"a": 2}', "delay": 30.0}, id="delay"),
    ],
)
async def test_schedule_records_the_next_run_of_an_occurrence_settled_without_a_successor(
    unchained: tuple[JobsStoreSession, Unchaining],
    status: Literal["finished", "cancelled"],
    changes: dict[str, Any],
) -> None:
    session, settle = unchained
    first: JobSchedule = await schedule(session)
    due: datetime = claimable_of(await summary(session, first.occurrence))
    if status == "finished":
        assert await claim(session) is not None

    await settle(first.occurrence, status)
    old: JobSummary = await summary(session, first.occurrence)
    assert old.status == status

    stored: JobSchedule = await schedule(session, **changes)

    assert stored.occurrence != first.occurrence
    assert await held(session) == stored
    new: JobSummary = await successor(session)
    assert new.identifier == stored.occurrence
    assert new.name == NAME
    assert new.schedule == KEY
    assert await summary(session, first.occurrence) == old
    period: timedelta = timedelta(seconds=stored.period)
    retimed: bool = "period" in changes or "delay" in changes
    if retimed:
        # a new grid from the delay after the operation, exactly: claimable at once without one
        assert claimable_of(new) - new.created == timedelta(seconds=stored.delay)

    else:
        # the grid of the settled occurrence, the first point after the operation
        assert claimable_of(new) == due + period

    if stored.delay == 0.0 and retimed:
        request: JobRequest | None = await claim(session)
        assert request is not None
        assert request.identifier == stored.occurrence
        assert same_json(json.loads(request.content), json.loads('{"a": 2}'))

    # the schedule holds the definition given, and the grid of the run recorded
    assert await schedule(session, **changes) == stored
    await cancel(session, stored.occurrence)
    assert claimable_of(await successor(session)) == claimable_of(new) + period


async def listed_schedules(
    session: JobsStoreSession,
    *,
    keys: set[str] | None = None,
    limit: int = 1000,
) -> list[str]:
    page = await session.schedules(
        JobSchedulesQuery(keys=keys, pagination=Pagination.of(limit=limit))
    )
    return [item.key for item in page.items]


# keys a collation of a language orders otherwise than their code points
KEYS = ("b", "B", "a", "_x", "a-1", "a1", "\u00e9")


@pytest.mark.asyncio
async def test_schedules_are_listed_in_the_order_of_their_keys(
    session: JobsStoreSession,
) -> None:
    stored: dict[str, JobSchedule] = {key: await schedule(session, key) for key in KEYS}

    page = await session.schedules(JobSchedulesQuery(pagination=Pagination.of(limit=1000)))

    assert [item.key for item in page.items] == sorted(KEYS)
    assert list(page.items) == [stored[key] for key in sorted(KEYS)]
    assert page.pagination.token is None


@pytest.mark.asyncio
@pytest.mark.parametrize("limit", [1, 2, 3, 7])
async def test_schedules_pages_walk_every_schedule_without_repeats(
    session: JobsStoreSession,
    limit: int,
) -> None:
    for key in KEYS:
        await schedule(session, key)

    walked: list[str] = []
    pagination: Pagination = Pagination.of(limit=limit)
    while True:
        page = await session.schedules(JobSchedulesQuery(pagination=pagination))
        walked.extend(item.key for item in page.items)
        assert len(page.items) <= limit
        if page.pagination.token is None:
            assert len(page.items) < limit
            break

        assert len(page.items) == limit
        pagination = page.pagination

    assert walked == sorted(KEYS)


@pytest.mark.asyncio
async def test_schedules_filter_by_keys(session: JobsStoreSession) -> None:
    for key in KEYS:
        await schedule(session, key)

    assert await listed_schedules(session, keys={"b", "a", "unknown"}) == ["a", "b"]
    assert await listed_schedules(session, keys=set()) == []
    assert await listed_schedules(session, keys={"unknown"}) == []

    first = await session.schedules(
        JobSchedulesQuery(keys={"b", "a", "B"}, pagination=Pagination.of(limit=2))
    )
    assert [item.key for item in first.items] == ["B", "a"]
    rest = await session.schedules(
        JobSchedulesQuery(keys={"b", "a", "B"}, pagination=first.pagination)
    )
    assert [item.key for item in rest.items] == ["b"]
    assert rest.pagination.token is None


@pytest.mark.asyncio
async def test_schedules_token_of_the_last_schedule_continues_with_an_empty_page(
    session: JobsStoreSession,
) -> None:
    await schedule(session, "a")
    first = await session.schedules(JobSchedulesQuery(pagination=Pagination.of(limit=1)))
    assert first.pagination.token is not None
    await session.unschedule(JobScheduleDrop(key="a"))

    rest = await session.schedules(JobSchedulesQuery(pagination=first.pagination))

    assert list(rest.items) == []
    assert rest.pagination.token is None


@pytest.mark.asyncio
@pytest.mark.parametrize("limit", [0, -1, 1001])
async def test_schedules_refuse_a_limit_out_of_the_range(
    session: JobsStoreSession,
    limit: int,
) -> None:
    with pytest.raises(ValueError):
        await session.schedules(JobSchedulesQuery(pagination=Pagination.of(limit=limit)))


@pytest.mark.asyncio
@pytest.mark.parametrize("token", ["", 5])
async def test_schedules_refuse_a_malformed_token(
    session: JobsStoreSession,
    token: Any,
) -> None:
    with pytest.raises(ValueError):
        await session.schedules(JobSchedulesQuery(pagination=Pagination.of(limit=10, token=token)))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "changes",
    [
        pytest.param({"key": ""}, id="empty-key"),
        *(
            pytest.param({"period": period}, id=f"period-{period}")
            for period in (nan, inf, -inf, 0.0, -1.0, MINIMUM_SCHEDULE_PERIOD / 2)
        ),
        pytest.param({"period": MAXIMUM_TIME_LIMIT + 1.0}, id="period-above-maximum"),
        *(
            pytest.param({"delay": delay}, id=f"delay-{delay}")
            for delay in (nan, inf, -inf, -0.001)
        ),
        pytest.param({"delay": MAXIMUM_TIME_LIMIT + 1.0}, id="delay-above-maximum"),
    ],
)
async def test_schedule_refuses_a_key_period_or_delay_out_of_range(
    session: JobsStoreSession,
    changes: dict[str, Any],
) -> None:
    held_before: JobSchedule = await schedule(session)

    with pytest.raises(ValueError):
        await schedule(session, **changes)

    assert await listed_schedules(session) == [KEY]
    assert await held(session) == held_before
    assert len(await unsettled(session)) == 1


@pytest.mark.asyncio
async def test_schedule_accepts_the_limits_of_its_ranges(session: JobsStoreSession) -> None:
    shortest: JobSchedule = await schedule(session, "shortest", period=MINIMUM_SCHEDULE_PERIOD)
    longest: JobSchedule = await schedule(
        session, "longest", period=MAXIMUM_TIME_LIMIT, delay=MAXIMUM_TIME_LIMIT
    )

    assert shortest.period == MINIMUM_SCHEDULE_PERIOD
    assert (longest.period, longest.delay) == (MAXIMUM_TIME_LIMIT, MAXIMUM_TIME_LIMIT)
    found: JobSummary = await summary(session, longest.occurrence)
    assert claimable_of(found) - found.created == timedelta(seconds=MAXIMUM_TIME_LIMIT)
    await cancel(session, longest.occurrence)
    following: JobSummary = await successor(session, "longest")
    assert claimable_of(following) - claimable_of(found) == timedelta(seconds=MAXIMUM_TIME_LIMIT)


@pytest.mark.asyncio
@pytest.mark.parametrize("content", UNHOLDABLE)
async def test_schedule_of_an_argument_the_store_cannot_hold_is_rejected(
    kind: Kind,
    session: JobsStoreSession,
    content: str,
) -> None:
    if kind == "memory":
        pytest.skip("the in-memory store holds any content")

    with pytest.raises(JobContentRejected) as caught:
        await schedule(session, "new", argument=content)

    assert "u0000" not in str(caught.value) and "ud800" not in str(caught.value)
    assert caught.value.__cause__ is None
    assert await held(session, "new") is None
    stored: JobSchedule = await schedule(session)
    with pytest.raises(JobContentRejected):
        await schedule(session, argument=content)

    assert await held(session) == stored
    assert await listed(session) == [stored.occurrence]


# waits

# seconds a wait may take to notice a change: the Postgres store reads again at least every 2
WOKEN = 2.5


async def waiting_for_claimable(
    session: JobsStoreSession,
    names: frozenset[str] = frozenset((NAME,)),
) -> asyncio.Task[None]:
    # a wait which read the store already and waits
    waiting: asyncio.Task[None] = asyncio.create_task(
        session.await_claimable(JobClaimWait(names=names))
    )
    await asyncio.sleep(0.05)
    assert not waiting.done()
    return waiting


async def waiting_for_outcome(
    session: JobsStoreSession,
    identifier: UUID,
) -> asyncio.Task[JobSettledOutcome]:
    waiting: asyncio.Task[JobSettledOutcome] = asyncio.create_task(
        session.await_outcome(JobOutcomeWait(identifier=identifier))
    )
    await asyncio.sleep(0.05)
    assert not waiting.done()
    return waiting


@pytest.mark.asyncio
async def test_await_claimable_returns_at_once_for_a_claimable_job(
    session: JobsStoreSession,
) -> None:
    await record(session, "other")
    await record(session)

    await asyncio.wait_for(
        session.await_claimable(JobClaimWait(names={"absent", NAME})),
        1,
    )


@pytest.mark.asyncio
async def test_await_claimable_waits_while_no_job_of_the_names_is_claimable(
    session: JobsStoreSession,
) -> None:
    await record(session, "other")
    await claimed(session, uuid4())  # claimable again at its deadline only

    with pytest.raises(TimeoutError):
        await asyncio.wait_for(session.await_claimable(JobClaimWait(names={NAME})), 0.3)


@pytest.mark.asyncio
async def test_await_claimable_of_no_names_matches_nothing(session: JobsStoreSession) -> None:
    await record(session)

    with pytest.raises(TimeoutError):
        await asyncio.wait_for(session.await_claimable(JobClaimWait(names=set())), 0.3)


@pytest.mark.asyncio
async def test_await_claimable_returns_once_a_job_is_recorded(session: JobsStoreSession) -> None:
    waiting: asyncio.Task[None] = await waiting_for_claimable(session, frozenset(("a", NAME)))
    await record(session)

    await asyncio.wait_for(waiting, WOKEN)


@pytest.mark.asyncio
async def test_await_claimable_returns_once_a_job_is_given_back(
    session: JobsStoreSession,
) -> None:
    runner: UUID = uuid4()
    request: JobRequest = await claimed(session, runner)
    waiting: asyncio.Task[None] = await waiting_for_claimable(session)
    await session.release(
        JobRelease(runner=runner, identifier=request.identifier, outcome=JobReturn())
    )

    await asyncio.wait_for(waiting, WOKEN)


@pytest.mark.asyncio
async def test_await_claimable_returns_once_a_retry_is_due(session: JobsStoreSession) -> None:
    runner: UUID = uuid4()
    request: JobRequest = await claimed(session, runner)
    waiting: asyncio.Task[None] = await waiting_for_claimable(session)
    await session.release(
        JobRelease(runner=runner, identifier=request.identifier, outcome=JobRetry(delay=SHORT))
    )

    await asyncio.wait_for(waiting, SHORT + WOKEN)
    assert await claim(session) is not None


@pytest.mark.asyncio
async def test_await_claimable_returns_once_a_claim_passes_its_deadline(
    session: JobsStoreSession,
) -> None:
    await claimed(session, uuid4(), limit=SHORT)
    waiting: asyncio.Task[None] = await waiting_for_claimable(session)

    await asyncio.wait_for(waiting, SHORT + WOKEN)
    assert await claim(session) is not None


@pytest.mark.asyncio
async def test_await_claimable_returns_once_a_delayed_schedule_is_due(
    session: JobsStoreSession,
) -> None:
    await schedule(session, delay=SHORT)
    waiting: asyncio.Task[None] = await waiting_for_claimable(session)

    await asyncio.wait_for(waiting, SHORT + WOKEN)
    assert await claim(session) is not None


@pytest.mark.asyncio
async def test_await_claimable_cancelled_leaves_the_store_as_it_was(
    session: JobsStoreSession,
) -> None:
    waiting: asyncio.Task[None] = await waiting_for_claimable(session)
    waiting.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiting

    identifier: UUID = await record(session)
    await asyncio.wait_for(session.await_claimable(JobClaimWait(names={NAME})), 1)
    request: JobRequest | None = await claim(session)
    assert request is not None
    assert request.identifier == identifier


@pytest.mark.asyncio
async def test_await_outcome_returns_at_once_for_a_settled_job(session: JobsStoreSession) -> None:
    runner: UUID = uuid4()
    request: JobRequest = await claimed(session, runner)
    await session.release(
        JobRelease(runner=runner, identifier=request.identifier, outcome=JobFinish(content=CONTENT))
    )

    outcome = await asyncio.wait_for(
        session.await_outcome(JobOutcomeWait(identifier=request.identifier)),
        1,
    )
    assert isinstance(outcome, JobResult)
    assert same_json(json.loads(outcome.content), json.loads(CONTENT))


@pytest.mark.asyncio
async def test_await_outcome_is_missing_for_an_unknown_job(session: JobsStoreSession) -> None:
    outcome = await asyncio.wait_for(
        session.await_outcome(JobOutcomeWait(identifier=uuid4())),
        1,
    )
    assert outcome is Missing


@pytest.mark.asyncio
async def test_await_outcome_returns_once_the_job_finishes(session: JobsStoreSession) -> None:
    runner: UUID = uuid4()
    request: JobRequest = await claimed(session, runner)
    waiting: asyncio.Task[JobSettledOutcome] = await waiting_for_outcome(
        session, request.identifier
    )
    await session.release(
        JobRelease(runner=runner, identifier=request.identifier, outcome=JobFinish(content=CONTENT))
    )

    outcome = await asyncio.wait_for(waiting, WOKEN)
    assert isinstance(outcome, JobResult)
    assert outcome.identifier == request.identifier
    assert same_json(json.loads(outcome.content), json.loads(CONTENT))


@pytest.mark.asyncio
async def test_await_outcome_returns_once_the_job_fails(session: JobsStoreSession) -> None:
    runner: UUID = uuid4()
    request: JobRequest = await claimed(session, runner)
    waiting: asyncio.Task[JobSettledOutcome] = await waiting_for_outcome(
        session, request.identifier
    )
    await session.release(
        JobRelease(
            runner=runner,
            identifier=request.identifier,
            outcome=JobFail(detail="ValueError"),
        )
    )

    assert await asyncio.wait_for(waiting, WOKEN) == JobError(
        name=NAME,
        identifier=request.identifier,
        detail="ValueError",
    )


@pytest.mark.asyncio
async def test_await_outcome_returns_once_the_job_is_cancelled(
    session: JobsStoreSession,
) -> None:
    identifier: UUID = await record(session)
    waiting: asyncio.Task[JobSettledOutcome] = await waiting_for_outcome(session, identifier)
    await session.cancel(JobCancel(identifier=identifier))

    assert await asyncio.wait_for(waiting, WOKEN) == JobCancelled(name=NAME, identifier=identifier)


@pytest.mark.asyncio
async def test_await_outcome_returns_once_a_late_result_finishes_the_job(
    session: JobsStoreSession,
) -> None:
    runner: UUID = uuid4()
    request: JobRequest = await expired(session, runner)
    waiting: asyncio.Task[JobSettledOutcome] = await waiting_for_outcome(
        session, request.identifier
    )
    await session.release(
        JobRelease(runner=runner, identifier=request.identifier, outcome=JobFinish(content=CONTENT))
    )

    outcome = await asyncio.wait_for(waiting, WOKEN)
    assert isinstance(outcome, JobResult)


@pytest.mark.asyncio
async def test_await_outcome_waits_through_a_retry_and_a_return(
    session: JobsStoreSession,
) -> None:
    runner: UUID = uuid4()
    request: JobRequest = await claimed(session, runner)
    waiting: asyncio.Task[JobSettledOutcome] = await waiting_for_outcome(
        session, request.identifier
    )
    await session.release(
        JobRelease(runner=runner, identifier=request.identifier, outcome=JobRetry(delay=0.0))
    )
    again: UUID = uuid4()
    assert await claim(session, again) is not None
    await session.release(
        JobRelease(runner=again, identifier=request.identifier, outcome=JobReturn())
    )
    await asyncio.sleep(0.3)  # read again meanwhile by a store which polls
    assert not waiting.done()

    waiting.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiting

    assert await session.fetch(JobFetch(identifier=request.identifier)) == JobPending(
        name=NAME, identifier=request.identifier
    )


@pytest.mark.asyncio
async def test_closing_the_session_ends_its_waits_at_once(kind: Kind) -> None:
    @asynccontextmanager
    async def opened() -> AsyncGenerator[JobsStoreSession]:
        if kind == "memory":
            async with InMemoryJobsStore().open() as session:
                yield session

        else:
            async with postgres_session(waking(kind)) as (session, _):
                yield session

    async with opened() as session:
        # claimable again at its deadline only
        request: JobRequest = await claimed(session, uuid4())
        waits: list[asyncio.Task[None] | asyncio.Task[JobSettledOutcome]] = [
            await waiting_for_claimable(session),
            await waiting_for_claimable(session, frozenset()),
            await waiting_for_outcome(session, request.identifier),
        ]

    done, _ = await asyncio.wait(waits, timeout=1)
    assert done == set(waits)
    for wait in waits:
        assert isinstance(wait.exception(), Exception)
