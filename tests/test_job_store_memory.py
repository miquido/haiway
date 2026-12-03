import asyncio
from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

from pytest import mark, raises

from haiway import Pagination
from haiway.context.jobs import (
    InMemoryJobStore,
    JobFailure,
    JobResult,
    JobStoreSession,
)
from haiway.context.jobs.store import JobStore
from haiway.types import Missing

RUNNER: UUID = uuid4()
OTHER: UUID = uuid4()


async def opened(store: JobStore | None = None) -> JobStoreSession:
    # the store lives as long as the test, a session is nothing but its handle
    async with (store or InMemoryJobStore()).open() as session:
        return session


def page(limit: int = 100, token: Any = None) -> Pagination:
    return Pagination.of(limit=limit, token=token)


@mark.asyncio
async def test_record_gives_a_pending_job() -> None:
    session = await opened()

    identifier = await session.record(name="a", argument='{"n":1}')

    summaries = await session.query(pagination=page())
    assert [summary.identifier for summary in summaries] == [identifier]
    assert summaries[0].name == "a"
    assert summaries[0].status == "pending"
    assert summaries[0].attempts == ()
    assert summaries[0].created.tzinfo is not None
    assert summaries[0].updated == summaries[0].created


@mark.asyncio
async def test_claim_hands_out_the_argument_with_its_attempt() -> None:
    session = await opened()
    identifier = await session.record(name="a", argument='{"n":1}')

    request = await session.claim(runner=RUNNER, name="a", time_limit=10)

    assert request is not None
    assert (request.name, request.identifier, request.content) == ("a", identifier, '{"n":1}')
    summary = (await session.query(pagination=page()))[0]
    assert len(summary.attempts) == 1
    assert summary.attempts[0].runner == RUNNER
    assert (summary.attempts[0].deadline - summary.attempts[0].started).total_seconds() == 10
    assert summary.updated == summary.attempts[0].started
    assert summary.status == "pending"


@mark.asyncio
async def test_claim_of_nothing_gives_none() -> None:
    session = await opened()
    await session.record(name="a", argument="{}")

    assert await session.claim(runner=RUNNER, name="b", time_limit=1) is None


@mark.asyncio
async def test_claims_go_oldest_first() -> None:
    session = await opened()
    identifiers = [await session.record(name="a", argument=str(index)) for index in range(5)]

    claimed = [
        (await session.claim(runner=RUNNER, name="a", time_limit=10)).identifier  # pyright: ignore[reportOptionalMemberAccess]
        for _ in identifiers
    ]

    assert claimed == identifiers
    assert await session.claim(runner=RUNNER, name="a", time_limit=10) is None


@mark.asyncio
async def test_a_job_is_not_handed_out_twice_while_claimed() -> None:
    session = await opened()
    await session.record(name="a", argument="{}")

    results = await asyncio.gather(
        *(session.claim(runner=uuid4(), name="a", time_limit=10) for _ in range(10))
    )

    assert len([result for result in results if result is not None]) == 1


@mark.asyncio
async def test_an_expired_claim_is_claimed_again() -> None:
    session = await opened()
    identifier = await session.record(name="a", argument="{}")
    await session.claim(runner=RUNNER, name="a", time_limit=0.02)
    await asyncio.sleep(0.05)

    request = await session.claim(runner=OTHER, name="a", time_limit=10)

    assert request is not None
    assert request.identifier == identifier
    attempts = (await session.query(pagination=page()))[0].attempts
    assert [attempt.runner for attempt in attempts] == [RUNNER, OTHER]


@mark.asyncio
async def test_a_job_is_failed_as_interrupted_after_the_limit() -> None:
    session = await opened(InMemoryJobStore(interruption_limit=2))
    identifier = await session.record(name="a", argument="{}")
    for _ in range(2):
        assert await session.claim(runner=RUNNER, name="a", time_limit=0.01) is not None
        await asyncio.sleep(0.03)

    assert await session.claim(runner=RUNNER, name="a", time_limit=10) is None

    summary = (await session.query(pagination=page()))[0]
    assert summary.status == "failed"
    assert len(summary.attempts) == 2
    assert await session.fetch_result(identifier) == JobFailure(
        name="a",
        identifier=identifier,
        reason="interrupted",
    )


@mark.asyncio
async def test_an_interrupted_job_is_skipped_for_the_next_candidate() -> None:
    session = await opened(InMemoryJobStore(interruption_limit=1))
    first = await session.record(name="a", argument="1")
    second = await session.record(name="a", argument="2")
    await session.claim(runner=RUNNER, name="a", time_limit=0.01)
    await asyncio.sleep(0.03)

    request = await session.claim(runner=RUNNER, name="a", time_limit=10)

    assert request is not None
    assert request.identifier == second
    assert isinstance(await session.fetch_result(first), JobFailure)


@mark.parametrize("limit", (0, -1, True, 2.5))
def test_interruption_limit_is_validated(limit: Any) -> None:
    with raises(ValueError):
        InMemoryJobStore(interruption_limit=limit)


@mark.asyncio
async def test_release_fixes_the_result() -> None:
    session = await opened()
    identifier = await session.record(name="a", argument="{}")
    await session.claim(runner=RUNNER, name="a", time_limit=10)
    result = JobResult(name="a", identifier=identifier, content='{"x":1}')

    await session.release(runner=RUNNER, result=result)

    assert await session.fetch_result(identifier) == result
    summary = (await session.query(pagination=page()))[0]
    assert summary.status == "finished"
    assert summary.updated >= summary.attempts[0].started
    assert await session.claim(runner=RUNNER, name="a", time_limit=10) is None


@mark.asyncio
async def test_release_fixes_a_failure() -> None:
    session = await opened()
    identifier = await session.record(name="a", argument="{}")
    await session.claim(runner=RUNNER, name="a", time_limit=10)
    failure = JobFailure(name="a", identifier=identifier, reason="raised", detail="KeyError")

    await session.release(runner=RUNNER, result=failure)

    assert await session.fetch_result(identifier) == failure
    assert (await session.query(pagination=page()))[0].status == "failed"


@mark.asyncio
async def test_release_is_accepted_after_the_deadline_while_nobody_reclaimed() -> None:
    session = await opened()
    identifier = await session.record(name="a", argument="{}")
    await session.claim(runner=RUNNER, name="a", time_limit=0.01)
    await asyncio.sleep(0.03)
    result = JobResult(name="a", identifier=identifier, content="null")

    await session.release(runner=RUNNER, result=result)

    assert await session.fetch_result(identifier) == result


@mark.asyncio
async def test_release_of_another_runner_is_ignored() -> None:
    session = await opened()
    identifier = await session.record(name="a", argument="{}")
    await session.claim(runner=RUNNER, name="a", time_limit=10)

    await session.release(
        runner=OTHER,
        result=JobResult(name="a", identifier=identifier, content="null"),
    )

    assert await session.fetch_result(identifier) is Missing
    assert (await session.query(pagination=page()))[0].status == "pending"


@mark.asyncio
async def test_release_after_a_reclaim_is_ignored() -> None:
    session = await opened()
    identifier = await session.record(name="a", argument="{}")
    await session.claim(runner=RUNNER, name="a", time_limit=0.01)
    await asyncio.sleep(0.03)
    await session.claim(runner=OTHER, name="a", time_limit=10)

    await session.release(
        runner=RUNNER,
        result=JobResult(name="a", identifier=identifier, content="null"),
    )

    assert await session.fetch_result(identifier) is Missing


@mark.asyncio
async def test_release_is_ignored_once_the_job_ended() -> None:
    session = await opened()
    identifier = await session.record(name="a", argument="{}")
    await session.claim(runner=RUNNER, name="a", time_limit=10)
    first = JobResult(name="a", identifier=identifier, content='{"x":1}')
    await session.release(runner=RUNNER, result=first)

    await session.release(
        runner=RUNNER,
        result=JobFailure(name="a", identifier=identifier, reason="raised", detail="KeyError"),
    )

    assert await session.fetch_result(identifier) == first


@mark.asyncio
async def test_release_of_an_unclaimed_or_unknown_job_is_ignored() -> None:
    session = await opened()
    identifier = await session.record(name="a", argument="{}")

    await session.release(
        runner=RUNNER,
        result=JobResult(name="a", identifier=identifier, content="null"),
    )
    await session.release(
        runner=RUNNER,
        result=JobResult(name="a", identifier=uuid4(), content="null"),
    )

    assert await session.fetch_result(identifier) is Missing


@mark.asyncio
async def test_fetch_result_of_pending_and_unknown_is_missing() -> None:
    session = await opened()
    identifier = await session.record(name="a", argument="{}")

    assert await session.fetch_result(identifier) is Missing
    assert await session.fetch_result(uuid4()) is Missing


@mark.asyncio
async def test_sessions_of_one_store_share_its_jobs() -> None:
    store = InMemoryJobStore()
    first = await opened(store)
    second = await opened(store)

    identifier = await first.record(name="a", argument="{}")

    assert [summary.identifier for summary in await second.query(pagination=page())] == [identifier]


@mark.asyncio
async def test_stores_are_independent() -> None:
    await (await opened()).record(name="a", argument="{}")

    assert len(await (await opened()).query(pagination=page())) == 0


@mark.asyncio
async def test_query_filters_are_combined() -> None:
    session = await opened()
    a1 = await session.record(name="a", argument="{}")
    b1 = await session.record(name="b", argument="{}")
    a2 = await session.record(name="a", argument="{}")
    await session.claim(runner=RUNNER, name="a", time_limit=10)
    await session.release(
        runner=RUNNER,
        result=JobResult(name="a", identifier=a1, content="null"),
    )

    async def found(**filters: Any) -> list[UUID]:
        return [summary.identifier for summary in await session.query(pagination=page(), **filters)]

    assert await found() == [a1, b1, a2]
    assert await found(identifiers=frozenset((b1, a2))) == [b1, a2]
    assert await found(names=frozenset(("a",))) == [a1, a2]
    assert await found(statuses=frozenset(("pending",))) == [b1, a2]
    assert await found(statuses=frozenset(("finished",))) == [a1]
    assert await found(statuses=frozenset(("failed",))) == []
    assert await found(names=frozenset(("a",)), statuses=frozenset(("pending",))) == [a2]
    assert await found(identifiers=frozenset((a1,)), names=frozenset(("b",))) == []


@mark.asyncio
async def test_empty_filters_match_nothing() -> None:
    session = await opened()
    await session.record(name="a", argument="{}")

    for filters in (
        {"identifiers": frozenset()},
        {"names": frozenset()},
        {"statuses": frozenset()},
    ):
        assert len(await session.query(pagination=page(), **filters)) == 0


@mark.asyncio
async def test_pages_are_walked_by_tokens() -> None:
    session = await opened()
    identifiers = [await session.record(name="a", argument="{}") for _ in range(5)]

    seen: list[UUID] = []
    pagination = page(limit=2)
    pages = 0
    while True:
        current = await session.query(pagination=pagination)
        pages += 1
        seen.extend(summary.identifier for summary in current)
        if current.token is None:
            break

        pagination = pagination.with_token(current.token)

    assert seen == identifiers
    assert pages == 3


@mark.asyncio
async def test_token_is_given_for_a_full_page_only() -> None:
    session = await opened()
    for _ in range(4):
        await session.record(name="a", argument="{}")

    full = await session.query(pagination=page(limit=4))
    partial = await session.query(pagination=page(limit=5))

    assert full.token is not None
    assert partial.token is None
    assert not partial.has_next_page
    last = await session.query(pagination=page(limit=4, token=full.token))
    assert len(last) == 0
    assert last.token is None


@mark.asyncio
async def test_token_can_be_used_with_another_filter() -> None:
    session = await opened()
    await session.record(name="a", argument="{}")
    await session.record(name="b", argument="{}")
    second = await session.record(name="b", argument="{}")
    first_page = await session.query(pagination=page(limit=1))

    rest = await session.query(
        names=frozenset(("b",)),
        pagination=page(limit=5, token=first_page.token),
    )

    assert [summary.name for summary in rest] == ["b", "b"]
    assert rest[1].identifier == second


@mark.asyncio
@mark.parametrize("token", ("garbage", "a|b", "|", 5, uuid4(), f"nodate|{uuid4()}"))
async def test_unknown_tokens_are_rejected(token: Any) -> None:
    session = await opened()
    await session.record(name="a", argument="{}")

    with raises(ValueError):
        await session.query(pagination=page(limit=1, token=token))


@mark.asyncio
async def test_a_token_without_a_time_zone_is_rejected() -> None:
    session = await opened()
    await session.record(name="a", argument="{}")

    with raises(ValueError):
        await session.query(pagination=page(limit=1, token=f"2026-01-01T00:00:00|{uuid4()}"))


@mark.asyncio
@mark.parametrize("limit", (0, -1, 1001))
async def test_page_size_is_bounded(limit: int) -> None:
    session = await opened()

    with raises(ValueError):
        await session.query(pagination=page(limit=limit))


@mark.asyncio
async def test_page_size_of_the_bounds_is_accepted() -> None:
    session = await opened()

    assert len(await session.query(pagination=page(limit=1))) == 0
    assert len(await session.query(pagination=page(limit=1000))) == 0


@mark.asyncio
async def test_created_is_strictly_increasing() -> None:
    session = await opened()
    for _ in range(50):
        await session.record(name="a", argument="{}")

    created = [summary.created for summary in await session.query(pagination=page())]

    assert created == sorted(set(created))
    assert all(isinstance(stamp, datetime) and stamp.tzinfo is UTC for stamp in created)
