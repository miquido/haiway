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
from datetime import UTC, datetime
from math import inf, nan
from typing import Any, Literal
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from uuid import UUID, uuid4

import pytest
import pytest_asyncio

from haiway import ObservabilityLink, Pagination
from haiway.context.jobs.memory import InMemoryJobsStore
from haiway.context.jobs.store import JobsStoreSession
from haiway.context.jobs.types import (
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
from haiway.types import Missing

type Kind = Literal["memory", "postgres"]

DSN: str | None = os.environ.get("HAIWAY_TEST_POSTGRES_DSN")

NAME = "contract"
ARGUMENT = '{"a": 1}'
CONTENT = '{"b": [1, 2], "a": null}'
LONG = 60.0
# seconds of the short time limits, and the wait which lets one pass with a margin
SHORT = 0.2
EXPIRED = 0.35


@asynccontextmanager
async def postgres_session() -> AsyncGenerator[JobsStoreSession]:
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
        parts = urlsplit(DSN)
        dsn: str = urlunsplit(
            parts._replace(query=urlencode([*parse_qsl(parts.query), ("search_path", schema)]))
        )
        await migrate_postgres_jobs(PostgresConnectionPool.of(dsn, connection_limit=4))
        async with PostgresJobStore(PostgresConnectionPool.of(dsn, connection_limit=8)).open() as (
            opened
        ):
            yield opened

    finally:
        try:
            await admin.execute(f"DROP SCHEMA IF EXISTS {schema} CASCADE")

        finally:
            await admin.close()


@pytest.fixture(params=("memory", "postgres"))
def kind(request: pytest.FixtureRequest) -> Kind:
    if request.param == "postgres":
        if DSN is None:
            pytest.skip("HAIWAY_TEST_POSTGRES_DSN is not set, no PostgreSQL server to test against")

        pytest.importorskip("asyncpg", reason="requires the postgres extra")
        return "postgres"

    return "memory"


@pytest_asyncio.fixture
async def session(kind: Kind) -> AsyncGenerator[JobsStoreSession]:
    if kind == "memory":
        async with InMemoryJobsStore().open() as opened:
            yield opened

    else:
        async with postgres_session() as opened:
            yield opened


async def record(
    session: JobsStoreSession,
    name: str = NAME,
    argument: str = ARGUMENT,
) -> UUID:
    return await session.record(name=name, argument=argument)


async def claim(
    session: JobsStoreSession,
    runner: UUID | None = None,
    name: str = NAME,
    limit: float = LONG,
) -> JobRequest | None:
    return await session.claim(runner=runner or uuid4(), limits={name: limit})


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


def result(
    request: JobRequest,
    content: str = CONTENT,
) -> JobResult:
    return JobResult(name=request.name, identifier=request.identifier, content=content)


def error(
    request: JobRequest,
    detail: str | Missing = "ValueError",
) -> JobError:
    return JobError(name=request.name, identifier=request.identifier, detail=detail)


def retry(
    request: JobRequest,
    delay: float = LONG,
    detail: str | Missing = "ValueError",
) -> JobRetry:
    return JobRetry(identifier=request.identifier, delay=delay, detail=detail)


async def summary(
    session: JobsStoreSession,
    identifier: UUID,
) -> JobSummary:
    page = await session.query(
        identifiers={identifier},
        pagination=Pagination.of(limit=1),
    )
    assert len(page.items) == 1
    return page.items[0]


async def listed(
    session: JobsStoreSession,
    **filters: Any,
) -> list[UUID]:
    page = await session.query(pagination=Pagination.of(limit=1000), **filters)
    return [item.identifier for item in page.items]


# claim


@pytest.mark.asyncio
async def test_claim_of_an_empty_mapping_returns_none(session: JobsStoreSession) -> None:
    await record(session)

    assert await session.claim(runner=uuid4(), limits={}) is None


@pytest.mark.asyncio
async def test_claim_of_no_job_returns_none(session: JobsStoreSession) -> None:
    assert await claim(session) is None


@pytest.mark.asyncio
async def test_claim_hands_out_only_names_of_the_mapping(session: JobsStoreSession) -> None:
    identifier: UUID = await record(session, "other")

    assert await claim(session, name=NAME) is None
    assert await session.claim(runner=uuid4(), limits={NAME: LONG, "unrelated": LONG}) is None

    request: JobRequest | None = await session.claim(
        runner=uuid4(),
        limits={NAME: LONG, "other": LONG},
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
async def test_claim_hands_out_the_oldest_across_the_names(session: JobsStoreSession) -> None:
    identifiers: list[UUID] = [
        await record(session, "a"),
        await record(session, "b"),
        await record(session, "a"),
    ]

    handed: list[UUID] = []
    for _ in identifiers:
        request: JobRequest | None = await session.claim(
            runner=uuid4(),
            limits={"a": LONG, "b": LONG},
        )
        assert request is not None
        handed.append(request.identifier)

    assert handed == identifiers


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
    assert json.loads(request.content) == json.loads(ARGUMENT)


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

    (attempt,) = (await summary(session, request.identifier)).attempts

    assert attempt.deadline > attempt.started
    assert 59.0 < (attempt.deadline - attempt.started).total_seconds() < 61.0
    # the clocks of a server may differ a little from the local one
    assert abs((attempt.started - before).total_seconds()) < 5.0


@pytest.mark.asyncio
async def test_retried_job_is_claimable_only_after_its_retry_time(
    session: JobsStoreSession,
) -> None:
    claimer: UUID = uuid4()
    first: JobRequest = await claimed(session, claimer, limit=LONG)
    await session.release(runner=claimer, result=retry(first, delay=SHORT))

    assert await claim(session) is None
    await asyncio.sleep(EXPIRED)
    again: JobRequest | None = await claim(session)

    assert again is not None
    assert again.identifier == first.identifier
    assert again.attempt == 2


@pytest.mark.asyncio
async def test_retry_sets_the_retry_of_the_attempt_by_its_delay(
    session: JobsStoreSession,
) -> None:
    runner: UUID = uuid4()
    request: JobRequest = await claimed(session, runner)

    await session.release(runner=runner, result=retry(request, delay=30.0, detail="KeyError"))

    (attempt,) = (await summary(session, request.identifier)).attempts
    assert isinstance(attempt.end, JobAttemptRetried)
    assert attempt.end.detail == "KeyError"
    assert 29.0 < (attempt.end.retry - attempt.end.ended).total_seconds() < 31.0


@pytest.mark.asyncio
@pytest.mark.parametrize("settle", ["result", "error"])
async def test_settled_job_is_never_claimable(
    session: JobsStoreSession,
    settle: Literal["result", "error"],
) -> None:
    runner: UUID = uuid4()
    request: JobRequest = await claimed(session, runner, limit=SHORT)

    await session.release(
        runner=runner,
        result=result(request) if settle == "result" else error(request),
    )
    assert await claim(session) is None

    await asyncio.sleep(EXPIRED)  # past the deadline of the claim
    assert await claim(session) is None


@pytest.mark.asyncio
async def test_cancelled_job_without_attempts_is_never_claimable(
    session: JobsStoreSession,
) -> None:
    identifier: UUID = await record(session)

    assert await session.cancel(identifier) is True

    assert await claim(session) is None


@pytest.mark.asyncio
async def test_cancelled_job_with_attempts_is_never_claimable(
    session: JobsStoreSession,
) -> None:
    request: JobRequest = await claimed(session, uuid4(), limit=SHORT)

    assert await session.cancel(request.identifier) is True
    await asyncio.sleep(EXPIRED)  # its claim expired

    assert await claim(session) is None


@pytest.mark.asyncio
async def test_cancelled_job_given_back_is_never_claimable(session: JobsStoreSession) -> None:
    runner: UUID = uuid4()
    request: JobRequest = await claimed(session, runner)
    await session.release(runner=runner, result=retry(request, delay=0.0))

    await session.cancel(request.identifier)

    assert await claim(session) is None


# release


@pytest.mark.asyncio
async def test_release_with_a_result_finishes_the_job(session: JobsStoreSession) -> None:
    runner: UUID = uuid4()
    request: JobRequest = await claimed(session, runner)

    await session.release(runner=runner, result=result(request))

    found: JobSummary = await summary(session, request.identifier)
    assert found.status == "finished"
    assert isinstance(found.attempts[-1].end, JobAttemptFinished)


@pytest.mark.asyncio
async def test_release_with_an_error_fails_the_job(session: JobsStoreSession) -> None:
    runner: UUID = uuid4()
    request: JobRequest = await claimed(session, runner)

    await session.release(runner=runner, result=error(request, "KeyError"))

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

    await session.release(runner=uuid4(), result=result(request))

    assert await session.fetch(request.identifier) is Missing
    assert (await summary(session, request.identifier)).status == "claimed"
    await session.release(runner=runner, result=result(request))  # its claimer still can
    assert isinstance(await session.fetch(request.identifier), JobResult)


@pytest.mark.asyncio
async def test_release_of_a_job_never_claimed_is_ignored(session: JobsStoreSession) -> None:
    identifier: UUID = await record(session)

    await session.release(
        runner=uuid4(),
        result=JobResult(name=NAME, identifier=identifier, content=CONTENT),
    )

    assert await session.fetch(identifier) is Missing
    assert (await summary(session, identifier)).status == "pending"


@pytest.mark.asyncio
async def test_release_of_an_unknown_job_is_ignored(session: JobsStoreSession) -> None:
    await session.release(
        runner=uuid4(),
        result=JobResult(name=NAME, identifier=uuid4(), content=CONTENT),
    )


@pytest.mark.asyncio
async def test_release_after_a_reclaim_by_the_old_runner_is_ignored(
    session: JobsStoreSession,
) -> None:
    old: UUID = uuid4()
    first: JobRequest = await claimed(session, old, limit=SHORT)
    await asyncio.sleep(EXPIRED)
    new: UUID = uuid4()
    second: JobRequest | None = await claim(session, new)
    assert second is not None

    await session.release(runner=old, result=result(first))

    assert await session.fetch(first.identifier) is Missing
    assert (await summary(session, first.identifier)).status == "claimed"
    await session.release(runner=new, result=result(second))
    assert isinstance(await session.fetch(first.identifier), JobResult)


@pytest.mark.asyncio
async def test_second_release_is_ignored(session: JobsStoreSession) -> None:
    runner: UUID = uuid4()
    request: JobRequest = await claimed(session, runner)
    await session.release(runner=runner, result=result(request))

    await session.release(runner=runner, result=error(request, "KeyError"))

    outcome = await session.fetch(request.identifier)
    assert isinstance(outcome, JobResult)
    assert (await summary(session, request.identifier)).status == "finished"


@pytest.mark.asyncio
async def test_release_after_the_deadline_by_the_last_claimer_is_accepted(
    session: JobsStoreSession,
) -> None:
    runner: UUID = uuid4()
    request: JobRequest = await claimed(session, runner, limit=SHORT)
    await asyncio.sleep(EXPIRED)

    await session.release(runner=runner, result=result(request))

    assert isinstance(await session.fetch(request.identifier), JobResult)
    assert (await summary(session, request.identifier)).status == "finished"


@pytest.mark.asyncio
@pytest.mark.parametrize("second", ["result", "error", "retry"])
async def test_release_after_a_retry_by_the_same_runner_is_ignored(
    session: JobsStoreSession,
    second: Literal["result", "error", "retry"],
) -> None:
    runner: UUID = uuid4()
    request: JobRequest = await claimed(session, runner)
    await session.release(runner=runner, result=retry(request, delay=LONG))

    match second:
        case "result":
            await session.release(runner=runner, result=result(request))

        case "error":
            await session.release(runner=runner, result=error(request))

        case "retry":
            await session.release(runner=runner, result=retry(request, delay=0.0))

    assert await session.fetch(request.identifier) is Missing
    found: JobSummary = await summary(session, request.identifier)
    assert found.status == "pending"
    (attempt,) = found.attempts
    assert isinstance(attempt.end, JobAttemptRetried)
    assert (attempt.end.retry - attempt.end.ended).total_seconds() > 30.0
    assert await claim(session) is None  # still waiting for its retry time


@pytest.mark.asyncio
@pytest.mark.parametrize("detail", ["ValueError", Missing])
async def test_error_release_of_a_cancelled_job_ends_the_attempt_as_cancelled(
    session: JobsStoreSession,
    detail: str | Missing,
) -> None:
    runner: UUID = uuid4()
    request: JobRequest = await claimed(session, runner)
    await session.cancel(request.identifier)

    await session.release(runner=runner, result=error(request, detail))

    found: JobSummary = await summary(session, request.identifier)
    assert found.status == "cancelled"
    (attempt,) = found.attempts
    assert isinstance(attempt.end, JobAttemptFailed)
    assert attempt.end.detail == "CancelledError"
    outcome = await session.fetch(request.identifier)
    assert isinstance(outcome, JobError)
    assert outcome.detail == "CancelledError"


@pytest.mark.asyncio
@pytest.mark.parametrize("release", ["result", "retry"])
async def test_result_or_retry_release_of_a_cancelled_job_is_ignored(
    session: JobsStoreSession,
    release: Literal["result", "retry"],
) -> None:
    runner: UUID = uuid4()
    request: JobRequest = await claimed(session, runner)
    await session.cancel(request.identifier)

    await session.release(
        runner=runner,
        result=result(request) if release == "result" else retry(request, delay=0.0),
    )

    found: JobSummary = await summary(session, request.identifier)
    assert found.status == "cancelled"
    assert found.attempts[-1].end is Missing
    outcome = await session.fetch(request.identifier)
    assert isinstance(outcome, JobError)
    assert outcome.detail == "CancelledError"
    assert await claim(session) is None


@pytest.mark.asyncio
async def test_error_release_of_a_cancelled_job_by_another_runner_is_ignored(
    session: JobsStoreSession,
) -> None:
    request: JobRequest = await claimed(session, uuid4())
    await session.cancel(request.identifier)

    await session.release(runner=uuid4(), result=error(request))

    assert (await summary(session, request.identifier)).attempts[-1].end is Missing


@pytest.mark.asyncio
async def test_error_release_of_a_cancelled_job_ends_only_the_attempt(
    session: JobsStoreSession,
) -> None:
    runner: UUID = uuid4()
    request: JobRequest = await claimed(session, runner)
    await session.cancel(request.identifier)
    before: JobSummary = await summary(session, request.identifier)

    await session.release(runner=runner, result=error(request))
    await session.release(runner=runner, result=error(request, "KeyError"))  # ended, ignored

    after: JobSummary = await summary(session, request.identifier)
    assert after.cancelled == before.cancelled
    assert after.created == before.created
    assert len(after.attempts) == 1
    assert isinstance(after.attempts[0].end, JobAttemptFailed)
    assert after.attempts[0].end.detail == "CancelledError"


# fetch


@pytest.mark.asyncio
async def test_fetch_is_missing_for_a_pending_job(session: JobsStoreSession) -> None:
    identifier: UUID = await record(session)

    assert await session.fetch(identifier) is Missing


@pytest.mark.asyncio
async def test_fetch_is_missing_for_a_claimed_job(session: JobsStoreSession) -> None:
    request: JobRequest = await claimed(session, uuid4())

    assert await session.fetch(request.identifier) is Missing


@pytest.mark.asyncio
async def test_fetch_is_missing_for_an_unknown_job(session: JobsStoreSession) -> None:
    assert await session.fetch(uuid4()) is Missing


@pytest.mark.asyncio
async def test_fetch_is_missing_for_a_retried_job(session: JobsStoreSession) -> None:
    runner: UUID = uuid4()
    request: JobRequest = await claimed(session, runner)
    await session.release(runner=runner, result=retry(request, delay=0.0))

    assert await session.fetch(request.identifier) is Missing


@pytest.mark.asyncio
async def test_fetch_gives_the_result_as_equivalent_json(session: JobsStoreSession) -> None:
    runner: UUID = uuid4()
    request: JobRequest = await claimed(session, runner)
    await session.release(runner=runner, result=result(request, CONTENT))

    outcome = await session.fetch(request.identifier)

    assert isinstance(outcome, JobResult)
    assert outcome.name == NAME
    assert outcome.identifier == request.identifier
    assert json.loads(outcome.content) == json.loads(CONTENT)


@pytest.mark.asyncio
@pytest.mark.parametrize("content", ["null", "0", '"text"', "[]", "[1, {}]", '{"a": {"b": []}}'])
async def test_fetch_keeps_any_json_value_of_a_result(
    session: JobsStoreSession,
    content: str,
) -> None:
    runner: UUID = uuid4()
    request: JobRequest = await claimed(session, runner)
    await session.release(runner=runner, result=result(request, content))

    outcome = await session.fetch(request.identifier)

    assert isinstance(outcome, JobResult)
    assert json.loads(outcome.content) == json.loads(content)


@pytest.mark.asyncio
async def test_fetch_gives_the_detail_of_a_failure(session: JobsStoreSession) -> None:
    runner: UUID = uuid4()
    request: JobRequest = await claimed(session, runner)
    await session.release(runner=runner, result=error(request, "KeyError"))

    outcome = await session.fetch(request.identifier)

    assert isinstance(outcome, JobError)
    assert outcome.name == NAME
    assert outcome.identifier == request.identifier
    assert outcome.detail == "KeyError"


@pytest.mark.asyncio
async def test_fetch_gives_a_failure_without_detail(session: JobsStoreSession) -> None:
    runner: UUID = uuid4()
    request: JobRequest = await claimed(session, runner)
    await session.release(runner=runner, result=error(request, Missing))

    outcome = await session.fetch(request.identifier)

    assert isinstance(outcome, JobError)
    assert outcome.detail is Missing


@pytest.mark.asyncio
async def test_fetch_of_a_cancelled_job_is_a_cancelled_error(session: JobsStoreSession) -> None:
    identifier: UUID = await record(session)
    await session.cancel(identifier)

    outcome = await session.fetch(identifier)

    assert isinstance(outcome, JobError)
    assert outcome.name == NAME
    assert outcome.identifier == identifier
    assert outcome.detail == "CancelledError"


@pytest.mark.asyncio
async def test_fetch_of_a_cancelled_running_job_is_a_cancelled_error(
    session: JobsStoreSession,
) -> None:
    request: JobRequest = await claimed(session, uuid4())
    await session.cancel(request.identifier)

    outcome = await session.fetch(request.identifier)

    assert isinstance(outcome, JobError)
    assert outcome.detail == "CancelledError"


# cancel


async def make_pending(session: JobsStoreSession) -> UUID:
    return await record(session)


async def make_claimed(session: JobsStoreSession) -> UUID:
    return (await claimed(session, uuid4())).identifier


async def make_finished(session: JobsStoreSession) -> UUID:
    runner: UUID = uuid4()
    request: JobRequest = await claimed(session, runner)
    await session.release(runner=runner, result=result(request))
    return request.identifier


async def make_failed(session: JobsStoreSession) -> UUID:
    runner: UUID = uuid4()
    request: JobRequest = await claimed(session, runner)
    await session.release(runner=runner, result=error(request))
    return request.identifier


async def make_cancelled(session: JobsStoreSession) -> UUID:
    identifier: UUID = await record(session)
    await session.cancel(identifier)
    return identifier


async def make_expired(session: JobsStoreSession) -> UUID:
    request: JobRequest = await claimed(session, uuid4(), limit=SHORT)
    await asyncio.sleep(EXPIRED)
    return request.identifier


async def make_retried(session: JobsStoreSession) -> UUID:
    runner: UUID = uuid4()
    request: JobRequest = await claimed(session, runner)
    await session.release(runner=runner, result=retry(request, delay=LONG))
    return request.identifier


MAKERS: dict[str, tuple[Callable[[JobsStoreSession], Awaitable[UUID]], JobStatus]] = {
    "pending": (make_pending, "pending"),
    "claimed": (make_claimed, "claimed"),
    "expired": (make_expired, "pending"),
    "retried": (make_retried, "pending"),
    "finished": (make_finished, "finished"),
    "failed": (make_failed, "failed"),
    "cancelled": (make_cancelled, "cancelled"),
}


@pytest.mark.asyncio
@pytest.mark.parametrize("state", list(MAKERS))
async def test_cancel_returns_true_for_a_held_job(
    session: JobsStoreSession,
    state: str,
) -> None:
    make, status = MAKERS[state]
    identifier: UUID = await make(session)
    before: JobSummary = await summary(session, identifier)
    assert before.status == status

    assert await session.cancel(identifier) is True

    after: JobSummary = await summary(session, identifier)
    if status in {"finished", "failed", "cancelled"}:
        assert after == before  # nothing changed
    else:
        assert after.status == "cancelled"
        assert after.cancelled is not Missing


@pytest.mark.asyncio
async def test_cancel_returns_false_for_an_unknown_job(session: JobsStoreSession) -> None:
    assert await session.cancel(uuid4()) is False


@pytest.mark.asyncio
async def test_cancelling_twice_keeps_the_first_time(session: JobsStoreSession) -> None:
    identifier: UUID = await record(session)
    await session.cancel(identifier)
    first: JobSummary = await summary(session, identifier)
    await asyncio.sleep(0.05)

    assert await session.cancel(identifier) is True

    assert (await summary(session, identifier)).cancelled == first.cancelled


@pytest.mark.asyncio
async def test_cancelling_a_finished_job_keeps_its_result(session: JobsStoreSession) -> None:
    identifier: UUID = await make_finished(session)

    await session.cancel(identifier)

    assert isinstance(await session.fetch(identifier), JobResult)


# summary status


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
    assert (found.cancelled is not Missing) == (status == "cancelled")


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
    order: tuple[JobStatus, ...] = ("claimed", "finished", "failed", "cancelled", "pending")
    for status in order:
        states[status] = await MAKERS[status][0](session)

    for status, identifier in states.items():
        assert await listed(session, statuses={status}) == [identifier]

    assert await listed(session, statuses={"pending", "failed"}) == [
        states["failed"],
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
    await session.cancel(third)
    runner: UUID = uuid4()
    request: JobRequest | None = await session.claim(runner=runner, limits={"a": LONG})
    assert request is not None
    assert request.identifier == first
    await session.release(runner=runner, result=result(request))

    assert await listed(session, names={"a"}, statuses={"finished"}) == [first]
    assert await listed(session, names={"a"}, statuses={"cancelled"}) == [third]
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
        statuses={"pending", "cancelled"},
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
    assert found.cancelled is Missing


@pytest.mark.asyncio
@pytest.mark.parametrize("limit", [1, 2, 1000])
async def test_query_accepts_a_limit_within_the_range(
    session: JobsStoreSession,
    limit: int,
) -> None:
    page = await session.query(pagination=Pagination.of(limit=limit))

    assert page.items == ()


@pytest.mark.asyncio
@pytest.mark.parametrize("limit", [0, -1, 1001])
async def test_query_refuses_a_limit_out_of_the_range(
    session: JobsStoreSession,
    limit: int,
) -> None:
    with pytest.raises(ValueError):
        await session.query(pagination=Pagination.of(limit=limit))


@pytest.mark.asyncio
@pytest.mark.parametrize("token", ["garbage", "", "e30=", 5])
async def test_query_refuses_a_malformed_token(
    session: JobsStoreSession,
    token: str | int,
) -> None:
    await record(session)

    with pytest.raises(ValueError):
        await session.query(pagination=Pagination.of(token=token, limit=5))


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
        page = await session.query(pagination=pagination)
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
    page = await session.query(pagination=Pagination.of(limit=2))
    assert [item.identifier for item in page.items] == [first, second]
    assert page.pagination.token is not None

    third: UUID = await record(session)  # recorded after the page was taken
    following = await session.query(pagination=page.pagination)

    assert [item.identifier for item in following.items] == [third]
    assert following.pagination.token is None


@pytest.mark.asyncio
async def test_query_token_of_the_last_job_continues_with_an_empty_page(
    session: JobsStoreSession,
) -> None:
    await record(session)
    await record(session)
    page = await session.query(pagination=Pagination.of(limit=2))
    assert page.pagination.token is not None

    following = await session.query(pagination=page.pagination)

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

    page = await session.query(names={"a"}, pagination=Pagination.of(limit=2))
    assert [item.identifier for item in page.items] == kept[:2]
    page = await session.query(names={"a"}, pagination=page.pagination)
    assert [item.identifier for item in page.items] == kept[2:4]
    page = await session.query(names={"a"}, pagination=page.pagination)
    assert [item.identifier for item in page.items] == kept[4:]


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
    identifier: UUID = await session.record(name=NAME, argument=ARGUMENT, origin=origin)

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
    await session.record(name=NAME, argument=ARGUMENT, origin=origin)

    request: JobRequest | None = await claim(session)

    assert request is not None
    assert request.origin == origin


@pytest.mark.asyncio
async def test_missing_origin_is_handed_out_as_missing(session: JobsStoreSession) -> None:
    await session.record(name=NAME, argument=ARGUMENT)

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
    await session.record(name=NAME, argument=ARGUMENT, origin=origin)
    first: JobRequest | None = await claim(session, limit=SHORT)
    assert first is not None
    await asyncio.sleep(EXPIRED)

    second: JobRequest | None = await claim(session)

    assert second is not None
    assert second.attempt == 2
    assert second.origin == origin


# validation


@pytest.mark.asyncio
@pytest.mark.parametrize("limit", [nan, inf, -inf, 0.0, -1.0, 0, True])
async def test_claim_refuses_a_time_limit_which_is_not_finite_and_above_zero(
    session: JobsStoreSession,
    limit: float,
) -> None:
    await record(session)

    with pytest.raises(ValueError):
        await session.claim(runner=uuid4(), limits={NAME: limit})

    with pytest.raises(ValueError):  # also for a name which matches no job
        await session.claim(runner=uuid4(), limits={NAME: LONG, "other": limit})

    assert await claim(session) is not None  # nothing was claimed by the refused calls


@pytest.mark.asyncio
@pytest.mark.parametrize("delay", [nan, inf, -inf, -1.0, -0.001])
async def test_release_refuses_a_retry_delay_which_is_not_finite_and_not_below_zero(
    session: JobsStoreSession,
    delay: float,
) -> None:
    runner: UUID = uuid4()
    request: JobRequest = await claimed(session, runner)

    with pytest.raises(ValueError):
        await session.release(runner=runner, result=retry(request, delay=delay))

    assert (await summary(session, request.identifier)).attempts[-1].end is Missing


@pytest.mark.asyncio
async def test_release_accepts_a_retry_delay_of_zero(session: JobsStoreSession) -> None:
    runner: UUID = uuid4()
    request: JobRequest = await claimed(session, runner)

    await session.release(runner=runner, result=retry(request, delay=0.0))

    again: JobRequest | None = await claim(session)
    assert again is not None
    assert again.attempt == 2


# retain and forget


@pytest.mark.asyncio
async def test_retaining_and_forgetting_an_unknown_job_do_nothing(
    session: JobsStoreSession,
) -> None:
    unknown: UUID = uuid4()

    session.retain(unknown)
    session.forget(unknown)
    session.forget(unknown)

    assert await session.fetch(unknown) is Missing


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
    await session.release(runner=runner, result=result(request, CONTENT))

    outcome = await session.fetch(request.identifier)

    assert isinstance(outcome, JobResult)
    assert outcome.content == CONTENT


@pytest.mark.asyncio
async def test_postgres_store_normalizes_the_json_text(
    kind: Kind,
    session: JobsStoreSession,
) -> None:
    if kind != "postgres":
        pytest.skip("only JSONB normalizes the text")

    identifier: UUID = await record(session, argument='{"b":   [1,2], "a": null,"a": 2}')
    runner: UUID = uuid4()
    request: JobRequest | None = await claim(session, runner)
    assert request is not None
    await session.release(runner=runner, result=result(request, '{"b":   [1,2], "a": null}'))

    outcome = await session.fetch(identifier)

    assert request.content != '{"b":   [1,2], "a": null,"a": 2}'
    assert json.loads(request.content) == {"a": 2, "b": [1, 2]}  # the last duplicate key wins
    assert isinstance(outcome, JobResult)
    assert json.loads(outcome.content) == {"a": None, "b": [1, 2]}


@pytest.mark.asyncio
async def test_memory_store_removes_a_settled_job_once_the_last_handle_is_forgotten(
    kind: Kind,
    session: JobsStoreSession,
) -> None:
    if kind != "memory":
        pytest.skip("only the in-memory store removes settled jobs")

    identifier: UUID = await make_finished(session)
    session.retain(identifier)  # a second handle

    session.forget(identifier)  # the recording is still kept by the other
    assert isinstance(await session.fetch(identifier), JobResult)

    session.forget(identifier)
    assert await session.fetch(identifier) is Missing
    assert await listed(session) == []
    assert await session.cancel(identifier) is False


@pytest.mark.asyncio
async def test_memory_store_keeps_a_job_which_is_not_settled_whatever_the_handles(
    kind: Kind,
    session: JobsStoreSession,
) -> None:
    if kind != "memory":
        pytest.skip("only the in-memory store removes settled jobs")

    identifier: UUID = await record(session)

    session.forget(identifier)

    assert await listed(session) == [identifier]
    assert await claim(session) is not None


@pytest.mark.asyncio
async def test_postgres_store_keeps_settled_jobs_whatever_the_handles(
    kind: Kind,
    session: JobsStoreSession,
) -> None:
    if kind != "postgres":
        pytest.skip("only the in-memory store removes settled jobs")

    identifier: UUID = await make_finished(session)

    session.forget(identifier)
    session.forget(identifier)

    assert isinstance(await session.fetch(identifier), JobResult)
    assert await listed(session) == [identifier]
    assert await session.cancel(identifier) is True


@pytest.mark.asyncio
@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason=(
        "JSONB rejects the NUL character, so the release of a result holding \\u0000 raises"
        " PostgresException and the attempt stays open until its deadline - the executor only"
        " logs it and the job later fails as TimeoutError, the real cause lost"
    ),
)
async def test_postgres_release_of_a_result_jsonb_cannot_hold_does_not_leave_the_attempt_open(
    kind: Kind,
    session: JobsStoreSession,
) -> None:
    if kind != "postgres":
        pytest.skip("the in-memory store keeps the text, JSONB refuses the NUL character")

    from haiway.postgres import PostgresException  # noqa: PLC0415

    runner: UUID = uuid4()
    request: JobRequest = await claimed(session, runner)

    try:
        await session.release(runner=runner, result=result(request, '{"s":"a\\u0000b"}'))

    except PostgresException:
        pass  # observed by the state of the job below

    found: JobSummary = await summary(session, request.identifier)
    assert isinstance(found.attempts[-1].end, JobAttemptFinished | JobAttemptFailed)
    assert found.status in {"finished", "failed"}
