import asyncio
from collections.abc import AsyncGenerator, Set
from datetime import UTC, datetime
from math import inf, nan
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio

from haiway import ObservabilityLink, Pagination
from haiway.context.jobs.memory import InMemoryJobsStore
from haiway.context.jobs.store import JobsStore, JobsStoreSession
from haiway.context.jobs.types import (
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
from haiway.types import Missing

RUNNER = uuid4()
OTHER = uuid4()
LIMITS = {"a": 60.0, "b": 30.0}
SHORT = 0.01  # seconds, a claim or retry which passes within the sleep below
PASSED = 0.03

pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture
async def session() -> AsyncGenerator[JobsStoreSession]:
    async with InMemoryJobsStore().open() as opened:
        yield opened


async def claimed(
    session: JobsStoreSession,
    runner: UUID = RUNNER,
    limits: dict[str, float] = LIMITS,
) -> JobRequest:
    request: JobRequest | None = await session.claim(runner=runner, limits=limits)
    assert request is not None
    return request


def result(
    request: JobRequest | UUID,
    name: str = "a",
) -> JobResult:
    return JobResult(
        name=name,
        identifier=request.identifier if isinstance(request, JobRequest) else request,
        content="1",
    )


def error(identifier: UUID) -> JobError:
    return JobError(name="a", identifier=identifier, detail="ValueError")


async def summaries(
    session: JobsStoreSession,
    *,
    identifiers: Set[UUID] | None = None,
    names: Set[str] | None = None,
    statuses: Set[JobStatus] | None = None,
) -> list[JobSummary]:
    page = await session.query(
        identifiers=identifiers,
        names=names,
        statuses=statuses,
        pagination=Pagination.of(limit=1000),
    )
    return list(page.items)


async def test_a_recorded_job_is_pending_without_outcome(session: JobsStoreSession) -> None:
    identifier: UUID = await session.record(name="a", argument="{}")

    (summary,) = await summaries(session)
    assert summary.identifier == identifier
    assert summary.name == "a"
    assert summary.status == "pending"
    assert summary.attempts == ()
    assert await session.fetch(identifier) is Missing


async def test_claim_hands_out_the_oldest_job_across_names(session: JobsStoreSession) -> None:
    first: UUID = await session.record(name="b", argument="1")
    second: UUID = await session.record(name="a", argument="2")

    one: JobRequest = await claimed(session)
    two: JobRequest = await claimed(session)

    assert (one.identifier, one.name, one.content, one.attempt) == (first, "b", "1", 1)
    assert (two.identifier, two.name, two.content, two.attempt) == (second, "a", "2", 1)
    assert await session.claim(runner=RUNNER, limits=LIMITS) is None


async def test_claim_without_jobs_returns_none(session: JobsStoreSession) -> None:
    assert await session.claim(runner=RUNNER, limits=LIMITS) is None


async def test_names_absent_from_limits_are_never_handed_out(session: JobsStoreSession) -> None:
    await session.record(name="a", argument="1")
    wanted: UUID = await session.record(name="b", argument="2")

    request: JobRequest = await claimed(session, limits={"b": 5.0})

    assert request.identifier == wanted
    assert await session.claim(runner=RUNNER, limits={"b": 5.0}) is None
    assert await session.claim(runner=RUNNER, limits={"c": 5.0}) is None


async def test_empty_limits_match_nothing(session: JobsStoreSession) -> None:
    await session.record(name="a", argument="1")

    assert await session.claim(runner=RUNNER, limits={}) is None


async def test_deadline_is_the_start_plus_the_limit_of_the_claimed_name(
    session: JobsStoreSession,
) -> None:
    await session.record(name="a", argument="1")
    await session.record(name="b", argument="2")
    before: datetime = datetime.now(UTC)

    await claimed(session)
    await claimed(session)

    after: datetime = datetime.now(UTC)
    first, second = await summaries(session)
    for summary, limit in ((first, 60.0), (second, 30.0)):
        (attempt,) = summary.attempts
        assert attempt.runner == RUNNER
        assert before <= attempt.started <= after
        assert (attempt.deadline - attempt.started).total_seconds() == limit
        assert attempt.end is Missing
        assert summary.status == "claimed"


async def test_a_claimed_job_is_not_handed_out_before_its_deadline(
    session: JobsStoreSession,
) -> None:
    await session.record(name="a", argument="1")
    await claimed(session)

    assert await session.claim(runner=OTHER, limits=LIMITS) is None


async def test_a_job_is_reclaimed_after_its_deadline_with_the_next_attempt(
    session: JobsStoreSession,
) -> None:
    identifier: UUID = await session.record(name="a", argument="1")
    first: JobRequest = await claimed(session, limits={"a": SHORT})
    assert first.attempt == 1
    await asyncio.sleep(PASSED)

    (summary,) = await summaries(session)
    assert summary.status == "pending"

    second: JobRequest = await claimed(session, OTHER, {"a": 60.0})

    assert second.identifier == identifier
    assert second.attempt == 2
    (summary,) = await summaries(session)
    assert [attempt.runner for attempt in summary.attempts] == [RUNNER, OTHER]
    assert summary.status == "claimed"


@pytest.mark.parametrize("outcome", ["result", "error"])
async def test_release_fixes_the_outcome_and_fetch_returns_it(
    session: JobsStoreSession,
    outcome: str,
) -> None:
    await session.record(name="a", argument="1")
    request: JobRequest = await claimed(session)
    settled: JobResult | JobError = (
        result(request) if outcome == "result" else error(request.identifier)
    )
    await asyncio.sleep(0.002)

    await session.release(runner=RUNNER, result=settled)

    assert await session.fetch(request.identifier) == settled
    (summary,) = await summaries(session)
    assert summary.status == ("finished" if outcome == "result" else "failed")
    end: JobAttemptEnd | Missing = summary.attempts[-1].end
    assert isinstance(end, JobAttemptFinished if outcome == "result" else JobAttemptFailed)
    assert await session.claim(runner=RUNNER, limits=LIMITS) is None


async def test_release_after_the_deadline_is_accepted(session: JobsStoreSession) -> None:
    await session.record(name="a", argument="1")
    request: JobRequest = await claimed(session, limits={"a": SHORT})
    await asyncio.sleep(PASSED)

    await session.release(runner=RUNNER, result=result(request))

    assert await session.fetch(request.identifier) == result(request)


async def test_release_by_another_runner_is_ignored(session: JobsStoreSession) -> None:
    await session.record(name="a", argument="1")
    request: JobRequest = await claimed(session)

    await session.release(runner=OTHER, result=result(request))

    assert await session.fetch(request.identifier) is Missing
    (summary,) = await summaries(session)
    assert summary.status == "claimed"


async def test_release_of_an_unclaimed_job_is_ignored(session: JobsStoreSession) -> None:
    identifier: UUID = await session.record(name="a", argument="1")

    await session.release(runner=RUNNER, result=result(identifier))
    await session.release(runner=RUNNER, result=JobRetry(identifier=identifier, delay=0))

    assert await session.fetch(identifier) is Missing
    (summary,) = await summaries(session)
    assert summary.status == "pending"
    assert summary.attempts == ()


async def test_release_of_an_unknown_job_is_ignored(session: JobsStoreSession) -> None:
    await session.release(runner=RUNNER, result=result(uuid4()))
    await session.release(runner=RUNNER, result=JobRetry(identifier=uuid4(), delay=0))

    assert await summaries(session) == []


async def test_release_of_a_settled_job_is_ignored(session: JobsStoreSession) -> None:
    await session.record(name="a", argument="1")
    request: JobRequest = await claimed(session)
    await session.release(runner=RUNNER, result=result(request))

    await session.release(runner=RUNNER, result=error(request.identifier))
    await session.release(runner=RUNNER, result=JobRetry(identifier=request.identifier, delay=0))

    assert await session.fetch(request.identifier) == result(request)
    (summary,) = await summaries(session)
    assert summary.status == "finished"


async def test_release_after_a_reclaim_is_ignored(session: JobsStoreSession) -> None:
    await session.record(name="a", argument="1")
    request: JobRequest = await claimed(session, limits={"a": SHORT})
    await asyncio.sleep(PASSED)
    await claimed(session, OTHER)

    await session.release(runner=RUNNER, result=result(request))
    await session.release(runner=RUNNER, result=JobRetry(identifier=request.identifier, delay=0))

    assert await session.fetch(request.identifier) is Missing
    (summary,) = await summaries(session)
    assert len(summary.attempts) == 2
    assert summary.attempts[-1].end is Missing
    assert summary.status == "claimed"


async def test_release_after_the_claim_gave_the_job_back_is_ignored(
    session: JobsStoreSession,
) -> None:
    await session.record(name="a", argument="1")
    request: JobRequest = await claimed(session)
    await session.release(runner=RUNNER, result=JobRetry(identifier=request.identifier, delay=60))
    (before,) = await summaries(session)

    await session.release(runner=RUNNER, result=result(request))
    await session.release(runner=RUNNER, result=JobRetry(identifier=request.identifier, delay=0))

    assert await session.fetch(request.identifier) is Missing
    assert await summaries(session) == [before]


async def test_retry_keeps_the_job_pending_until_the_retry_comes(
    session: JobsStoreSession,
) -> None:
    await session.record(name="a", argument="1")
    request: JobRequest = await claimed(session)
    before: datetime = datetime.now(UTC)

    await session.release(
        runner=RUNNER, result=JobRetry(identifier=request.identifier, delay=SHORT)
    )

    after: datetime = datetime.now(UTC)
    (summary,) = await summaries(session)
    (attempt,) = summary.attempts
    assert isinstance(attempt.end, JobAttemptRetried)
    retry: datetime = attempt.end.retry
    assert before <= attempt.end.ended <= after
    assert before.timestamp() + SHORT <= retry.timestamp() <= after.timestamp() + SHORT
    assert summary.status == "pending"
    assert await session.fetch(request.identifier) is Missing

    await asyncio.sleep(PASSED)

    again: JobRequest = await claimed(session, OTHER)
    assert again.identifier == request.identifier
    assert again.attempt == 2


async def test_a_job_given_back_is_not_claimable_before_its_retry(
    session: JobsStoreSession,
) -> None:
    await session.record(name="a", argument="1")
    request: JobRequest = await claimed(session)

    await session.release(runner=RUNNER, result=JobRetry(identifier=request.identifier, delay=60))

    assert await session.claim(runner=RUNNER, limits=LIMITS) is None


async def test_a_job_given_back_without_delay_is_claimable_at_once(
    session: JobsStoreSession,
) -> None:
    await session.record(name="a", argument="1")
    request: JobRequest = await claimed(session)

    await session.release(runner=RUNNER, result=JobRetry(identifier=request.identifier, delay=0))

    assert (await claimed(session)).attempt == 2


async def test_query_lists_oldest_first(session: JobsStoreSession) -> None:
    identifiers: list[UUID] = [await session.record(name="a", argument="1") for _ in range(4)]

    assert [summary.identifier for summary in await summaries(session)] == identifiers


async def test_query_filters_by_identifiers_and_names(session: JobsStoreSession) -> None:
    one: UUID = await session.record(name="a", argument="1")
    two: UUID = await session.record(name="b", argument="2")
    three: UUID = await session.record(name="a", argument="3")

    assert [s.identifier for s in await summaries(session, identifiers={one, three})] == [
        one,
        three,
    ]
    assert [s.identifier for s in await summaries(session, identifiers={uuid4()})] == []
    assert [s.identifier for s in await summaries(session, names={"b"})] == [two]
    assert [s.identifier for s in await summaries(session, names={"a", "b"})] == [one, two, three]
    assert [
        s.identifier for s in await summaries(session, identifiers={one, two}, names={"a"})
    ] == [one]


async def test_query_filters_by_statuses(session: JobsStoreSession) -> None:
    in_flight: UUID = await session.record(name="a", argument="1")
    failed: UUID = await session.record(name="a", argument="2")
    finished: UUID = await session.record(name="a", argument="3")
    for _ in range(3):
        await claimed(session)
    pending: UUID = await session.record(name="a", argument="4")
    await asyncio.sleep(0.002)
    await session.release(runner=RUNNER, result=error(failed))
    await session.release(runner=RUNNER, result=result(finished))

    async def listed(*statuses: JobStatus) -> list[UUID]:
        return [s.identifier for s in await summaries(session, statuses=set(statuses))]

    assert await listed("pending") == [pending]
    assert await listed("claimed") == [in_flight]
    assert await listed("failed") == [failed]
    assert await listed("finished") == [finished]
    assert await listed("failed", "finished") == [failed, finished]


async def test_query_with_empty_collections_matches_nothing(session: JobsStoreSession) -> None:
    await session.record(name="a", argument="1")

    assert await summaries(session, identifiers=set()) == []
    assert await summaries(session, names=set()) == []
    assert await summaries(session, statuses=set()) == []


async def test_query_gives_a_token_only_on_a_full_page_and_resumes_after_it(
    session: JobsStoreSession,
) -> None:
    identifiers: list[UUID] = [await session.record(name="a", argument="1") for _ in range(5)]

    first = await session.query(pagination=Pagination.of(limit=2))
    assert [s.identifier for s in first.items] == identifiers[:2]
    assert first.token is not None

    second = await session.query(pagination=Pagination.of(limit=2, token=first.token))
    assert [s.identifier for s in second.items] == identifiers[2:4]
    assert second.token is not None

    last = await session.query(pagination=Pagination.of(limit=2, token=second.token))
    assert [s.identifier for s in last.items] == identifiers[4:]
    assert last.token is None


async def test_query_with_an_exactly_full_last_page_gives_a_token_to_an_empty_page(
    session: JobsStoreSession,
) -> None:
    await session.record(name="a", argument="1")
    await session.record(name="a", argument="2")

    page = await session.query(pagination=Pagination.of(limit=2))
    assert page.token is not None
    after = await session.query(pagination=Pagination.of(limit=2, token=page.token))
    assert list(after.items) == []
    assert after.token is None


async def test_query_resumes_with_filters(session: JobsStoreSession) -> None:
    kept: list[UUID] = []
    for index in range(6):
        identifier = await session.record(name="a" if index % 2 == 0 else "b", argument="1")
        if index % 2 == 0:
            kept.append(identifier)

    first = await session.query(names={"a"}, pagination=Pagination.of(limit=2))
    second = await session.query(names={"a"}, pagination=Pagination.of(limit=2, token=first.token))

    assert [s.identifier for s in first.items] == kept[:2]
    assert [s.identifier for s in second.items] == kept[2:]


@pytest.mark.parametrize("limit", [0, -1, 1001])
async def test_query_refuses_a_limit_outside_its_range(
    session: JobsStoreSession,
    limit: Any,
) -> None:
    with pytest.raises(ValueError):
        await session.query(pagination=Pagination.of(limit=limit))


@pytest.mark.parametrize("limit", [1, 1000])
async def test_query_accepts_the_limits_of_its_range(
    session: JobsStoreSession,
    limit: int,
) -> None:
    await session.query(pagination=Pagination.of(limit=limit))


@pytest.mark.parametrize("token", ["not a token", 5])
async def test_query_refuses_a_foreign_token(
    session: JobsStoreSession,
    token: Any,
) -> None:
    await session.record(name="a", argument="1")

    with pytest.raises(ValueError):
        await session.query(pagination=Pagination.of(limit=10, token=token))


@pytest.mark.parametrize("limit", [0, -1.0, inf, -inf, nan, True])
async def test_claim_refuses_an_invalid_time_limit(
    session: JobsStoreSession,
    limit: Any,
) -> None:
    await session.record(name="a", argument="1")

    with pytest.raises(ValueError):
        await session.claim(runner=RUNNER, limits={"a": limit})

    (summary,) = await summaries(session)
    assert summary.attempts == ()


@pytest.mark.parametrize("delay", [-1.0, inf, -inf, nan])
async def test_release_refuses_an_invalid_retry_delay(
    session: JobsStoreSession,
    delay: Any,
) -> None:
    await session.record(name="a", argument="1")
    request: JobRequest = await claimed(session)

    with pytest.raises(ValueError):
        await session.release(
            runner=RUNNER,
            result=JobRetry(identifier=request.identifier, delay=delay),
        )

    (summary,) = await summaries(session)
    assert summary.status == "claimed"


async def test_sessions_of_one_store_share_jobs_and_stores_do_not() -> None:
    store: JobsStore = InMemoryJobsStore()
    async with store.open() as one:
        identifier: UUID = await one.record(name="a", argument="1")

    async with store.open() as two, InMemoryJobsStore().open() as other:
        assert [s.identifier for s in await summaries(two)] == [identifier]
        assert (await claimed(two)).identifier == identifier
        assert await summaries(other) == []
        assert await other.claim(runner=RUNNER, limits=LIMITS) is None


async def test_failed_attempt_carries_the_detail_of_the_error(session: JobsStoreSession) -> None:
    await session.record(name="a", argument="1")
    request: JobRequest = await claimed(session)

    await session.release(runner=RUNNER, result=error(request.identifier))

    (summary,) = await summaries(session)
    assert summary.status == "failed"
    end: JobAttemptEnd | Missing = summary.attempts[-1].end
    assert isinstance(end, JobAttemptFailed)
    assert end.detail == "ValueError"
    assert await session.fetch(request.identifier) == error(request.identifier)


async def test_retried_attempt_carries_the_detail_and_the_retry_time(
    session: JobsStoreSession,
) -> None:
    await session.record(name="a", argument="1")
    request: JobRequest = await claimed(session)

    await session.release(
        runner=RUNNER,
        result=JobRetry(identifier=request.identifier, delay=60, detail="ValueError"),
    )

    (summary,) = await summaries(session)
    end: JobAttemptEnd | Missing = summary.attempts[-1].end
    assert isinstance(end, JobAttemptRetried)
    assert end.detail == "ValueError"
    assert (end.retry - end.ended).total_seconds() == 60
    assert summary.status == "pending"


async def test_release_names_the_job_by_the_store(session: JobsStoreSession) -> None:
    await session.record(name="a", argument="1")
    request: JobRequest = await claimed(session)

    await session.release(runner=RUNNER, result=result(request, name="other"))

    assert await session.fetch(request.identifier) == result(request)


async def test_the_origin_of_a_job_is_handed_out_with_its_request(
    session: JobsStoreSession,
) -> None:
    origin = ObservabilityLink(
        trace_id=uuid4(),
        scope_id=uuid4(),
        trace_context={"traceparent": "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01"},
    )
    await session.record(name="a", argument="1", origin=origin)

    assert (await claimed(session)).origin == origin


async def test_a_job_recorded_without_origin_is_handed_out_without_it(
    session: JobsStoreSession,
) -> None:
    await session.record(name="a", argument="1")

    assert (await claimed(session)).origin is Missing


async def test_cancel_of_a_pending_job_cancels_it_without_an_attempt(
    session: JobsStoreSession,
) -> None:
    identifier: UUID = await session.record(name="a", argument="1")

    assert await session.cancel(identifier) is True

    (listed,) = await summaries(session)
    assert listed.status == "cancelled"
    assert listed.cancelled is not Missing
    assert listed.attempts == ()
    assert await session.fetch(identifier) == JobError(
        name="a", identifier=identifier, detail="CancelledError"
    )
    assert await session.claim(runner=RUNNER, limits=LIMITS) is None


async def test_cancel_of_an_unknown_job_returns_false(session: JobsStoreSession) -> None:
    assert await session.cancel(uuid4()) is False


async def test_cancel_of_a_settled_job_changes_nothing(session: JobsStoreSession) -> None:
    finished: UUID = await session.record(name="a", argument="1")
    await session.release(runner=RUNNER, result=result(await claimed(session)))
    failed: UUID = await session.record(name="a", argument="1")
    await session.release(runner=RUNNER, result=error((await claimed(session)).identifier))

    assert await session.cancel(finished) is True
    assert await session.cancel(failed) is True

    assert [(item.status, item.cancelled) for item in await summaries(session)] == [
        ("finished", Missing),
        ("failed", Missing),
    ]
    assert isinstance(await session.fetch(finished), JobResult)
    assert (await session.fetch(failed)) == error(failed)


async def test_second_cancel_keeps_the_time_of_the_first(session: JobsStoreSession) -> None:
    identifier: UUID = await session.record(name="a", argument="1")
    await session.cancel(identifier)
    (first,) = await summaries(session)

    await session.cancel(identifier)

    (second,) = await summaries(session)
    assert first.cancelled == second.cancelled


async def test_cancel_of_a_claimed_job_ignores_its_release_and_keeps_the_attempt_open(
    session: JobsStoreSession,
) -> None:
    request: JobRequest = await _claim_after_record(session)

    await session.cancel(request.identifier)
    await session.release(runner=RUNNER, result=result(request))
    await session.release(
        runner=RUNNER,
        result=JobRetry(identifier=request.identifier, delay=0),
    )
    await session.release(runner=OTHER, result=error(request.identifier))

    (listed,) = await summaries(session)
    assert listed.status == "cancelled"
    assert listed.attempts[-1].end is Missing
    assert await session.fetch(request.identifier) == JobError(
        name="a", identifier=request.identifier, detail="CancelledError"
    )


async def test_cancelled_job_given_back_is_never_claimed_again(session: JobsStoreSession) -> None:
    request: JobRequest = await _claim_after_record(session)
    await session.release(runner=RUNNER, result=JobRetry(identifier=request.identifier, delay=0))

    await session.cancel(request.identifier)

    assert await session.claim(runner=OTHER, limits=LIMITS) is None


async def test_query_filters_cancelled_jobs_by_status(session: JobsStoreSession) -> None:
    kept: UUID = await session.record(name="a", argument="1")
    cancelled: UUID = await session.record(name="a", argument="1")
    await session.cancel(cancelled)

    assert [item.identifier for item in await summaries(session, statuses={"cancelled"})] == [
        cancelled
    ]
    assert [item.identifier for item in await summaries(session, statuses={"pending"})] == [kept]


async def _claim_after_record(session: JobsStoreSession) -> JobRequest:
    await session.record(name="a", argument="1")
    return await claimed(session)


async def test_release_of_an_error_ends_the_open_attempt_of_a_cancelled_job(
    session: JobsStoreSession,
) -> None:
    request: JobRequest = await _claim_after_record(session)
    await session.cancel(request.identifier)

    await session.release(
        runner=RUNNER,
        result=JobError(name="a", identifier=request.identifier, detail="ValueError"),
    )

    (listed,) = await summaries(session)
    assert listed.status == "cancelled"
    end = listed.attempts[-1].end
    assert isinstance(end, JobAttemptFailed)
    assert end.detail == "CancelledError"
    assert end.ended >= listed.attempts[-1].started
    # nothing else changes, and the attempt does not end twice
    await session.release(runner=RUNNER, result=result(request))
    (again,) = await summaries(session)
    assert again.attempts[-1].end == end


async def test_cancelled_job_with_an_open_attempt_is_kept_until_it_released_or_expired(
    session: JobsStoreSession,
) -> None:
    await session.record(name="a", argument="1")
    request: JobRequest = await claimed(session, limits={"a": SHORT})
    await session.cancel(request.identifier)
    session.forget(request.identifier)  # the retention of the recording

    assert len(await summaries(session)) == 1  # its runner may still release it

    await asyncio.sleep(PASSED)
    assert await session.claim(runner=OTHER, limits=LIMITS) is None  # sweeps it

    assert await summaries(session) == []


async def test_cancelled_job_is_pruned_once_its_attempt_released(
    session: JobsStoreSession,
) -> None:
    request: JobRequest = await _claim_after_record(session)
    await session.cancel(request.identifier)
    session.forget(request.identifier)
    assert len(await summaries(session)) == 1

    await session.release(runner=RUNNER, result=error(request.identifier))

    assert await summaries(session) == []


async def test_query_pagination_survives_the_removal_of_the_last_job_listed(
    session: JobsStoreSession,
) -> None:
    identifiers: list[UUID] = [await session.record(name="a", argument="1") for _ in range(5)]
    first = await session.query(pagination=Pagination.of(limit=2))
    assert [item.identifier for item in first.items] == identifiers[:2]

    await session.cancel(identifiers[1])
    session.forget(identifiers[1])  # pruned: the job of the token is gone
    second = await session.query(pagination=Pagination.of(limit=2, token=first.token))

    assert [item.identifier for item in second.items] == identifiers[2:4]
