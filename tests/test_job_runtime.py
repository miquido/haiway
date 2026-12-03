import asyncio
from typing import Any
from uuid import UUID, uuid4

from pytest import mark, raises

from haiway import (
    ContextPresets,
    JobDecodeFailure,
    JobError,
    JobInterrupted,
    JobNotFound,
    JobNotListed,
    JobPreparationFailed,
    JobRaised,
    JobTimeLimitExceeded,
    Pagination,
    State,
    ValidationError,
    ctx,
)
from haiway.context.jobs import (
    InMemoryJobStore,
    Job,
    JobFailure,
    JobFailureReason,
    JobResult,
    Jobs,
    JobsMissing,
    RegisteredJob,
)
from haiway.context.jobs.binding import current_session
from haiway.types import Missing
from tests.job_helpers import Output, Request, eventually, forgetting, wait_for


@Jobs.register(name="rt_double")
async def double(request: Request) -> Output:
    return Output(n=request.n * 2)


@Jobs.register(name="rt_nothing")
async def nothing(request: Request) -> None:
    return None


@mark.asyncio
async def test_spawned_job_returns_its_result() -> None:
    async with Jobs.scope(store=InMemoryJobStore()):
        job: Job[Output] = await Jobs.spawn(double, Request(n=4))

        assert job.name == "rt_double"
        assert isinstance(job.identifier, UUID)
        assert await wait_for(job.outcome()) == Output(n=8)
        assert await job.status() == "finished"


@mark.asyncio
async def test_a_job_returning_none_has_no_value() -> None:
    async with Jobs.scope(store=InMemoryJobStore()):
        job = await Jobs.spawn(nothing, Request())

        assert await wait_for(job.outcome()) is None
        assert await job.status() == "finished"


@mark.asyncio
async def test_outcome_can_be_awaited_again_and_concurrently() -> None:
    async with Jobs.scope(store=InMemoryJobStore()):
        job = await Jobs.spawn(double, Request(n=1))

        outcomes = await wait_for(asyncio.gather(job.outcome(), job.outcome(), job.outcome()))

        assert outcomes == [Output(n=2)] * 3
        assert await job.outcome() == Output(n=2)


@mark.asyncio
async def test_outcome_waits_for_a_running_job() -> None:
    release = asyncio.Event()

    @Jobs.register(name="waiting")
    async def waiting(request: Request) -> Output:
        await release.wait()
        return Output(n=1)

    async with Jobs.scope(store=InMemoryJobStore()):
        job = await Jobs.spawn(waiting, Request())
        outcome = asyncio.ensure_future(job.outcome())
        await asyncio.sleep(0.15)

        assert not outcome.done()
        assert await job.status() == "pending"
        release.set()
        assert await wait_for(outcome) == Output(n=1)


@mark.asyncio
async def test_a_function_which_raises_fails_the_job_with_its_type() -> None:
    @Jobs.register(name="failing")
    async def failing(request: Request) -> Output:
        raise KeyError("do-not-leak")

    async with Jobs.scope(store=InMemoryJobStore()):
        job = await Jobs.spawn(failing, Request())

        with raises(JobRaised) as raised:
            await wait_for(job.outcome())

        assert raised.value.exception_type == "KeyError"
        assert raised.value.name == "failing"
        assert raised.value.identifier == job.identifier
        assert "do-not-leak" not in str(raised.value)
        assert await job.status() == "failed"


@mark.asyncio
async def test_a_timeout_the_function_raised_is_a_raised_failure() -> None:
    @Jobs.register(name="timing_out")
    async def timing_out(request: Request) -> Output:
        raise TimeoutError

    async with Jobs.scope(store=InMemoryJobStore()):
        job = await Jobs.spawn(timing_out, Request())

        with raises(JobRaised) as raised:
            await wait_for(job.outcome())

        assert raised.value.exception_type == "TimeoutError"


@mark.asyncio
async def test_a_result_of_another_class_fails_the_job_as_raised() -> None:
    @Jobs.register(name="wrong")
    async def wrong(request: Request) -> Output:
        result: Any = Request()
        return result

    async with Jobs.scope(store=InMemoryJobStore()):
        job = await Jobs.spawn(wrong, Request())

        with raises(JobRaised) as raised:
            await wait_for(job.outcome())

        assert raised.value.exception_type == "TypeError"


@mark.asyncio
async def test_a_result_which_fails_to_encode_fails_the_job_as_raised() -> None:
    class Floating(State):
        x: float

    @Jobs.register(name="floating")
    async def floating(request: Request) -> Floating:
        return Floating(x=float("nan"))

    async with Jobs.scope(store=InMemoryJobStore()):
        job = await Jobs.spawn(floating, Request())

        with raises(JobRaised) as raised:
            await wait_for(job.outcome())

        assert raised.value.exception_type == "ValueError"


@mark.asyncio
async def test_an_argument_which_cannot_be_decoded_fails_the_preparation() -> None:
    calls: list[int] = []

    @Jobs.register(name="work")
    async def work(request: Request) -> Output:
        calls.append(request.n)
        return Output()

    store = InMemoryJobStore()
    async with store.open() as session:
        identifier = await session.record(name="work", argument='{"n":"not a number"}')

    async with Jobs.scope(store=store):
        job = await Jobs.lookup(identifier)
        assert job is not None

        with raises(JobPreparationFailed):
            await wait_for(job.outcome())

        assert calls == []


@mark.asyncio
async def test_a_preparation_failure_is_not_retried() -> None:
    @Jobs.register(name="work", retry_limit=3)
    async def work(request: Request) -> Output:
        return Output()

    store = InMemoryJobStore()
    async with store.open() as session:
        identifier = await session.record(name="work", argument="{")

    async with Jobs.scope(store=store):
        job = await Jobs.lookup(identifier)
        assert job is not None

        with raises(JobPreparationFailed):
            await wait_for(job.outcome())

        summary = (await Jobs.listing(Pagination.of(limit=10)))[0]
        assert len(summary.attempts) == 1


class Prepared(State):
    value: int = 0


class FailingDisposable:
    def __init__(self, failures: int) -> None:
        self.failures: int = failures
        self.entered: int = 0

    async def __aenter__(self) -> Prepared:
        self.entered += 1
        if self.entered <= self.failures:
            raise ConnectionError("not yet")

        return Prepared(value=self.entered)

    async def __aexit__(self, *_: Any) -> None:
        return None


@mark.asyncio
async def test_a_failing_preparation_of_a_try_is_retried_like_the_function() -> None:
    disposable = FailingDisposable(failures=1)
    preset = ContextPresets.of("work_prepared", disposables=(lambda: disposable,))

    @Jobs.register(name="work_prepared", retry_limit=1)
    async def work(request: Request) -> Output:
        return Output(n=ctx.state(Prepared).value)

    with ctx.presets(preset):
        async with Jobs.scope(store=InMemoryJobStore()):
            job = await Jobs.spawn(work, Request())

            assert await wait_for(job.outcome()) == Output(n=2)
            summary = (await Jobs.listing(Pagination.of(limit=10)))[0]
            assert summary.status == "finished"
            assert len(summary.attempts) == 1


@mark.asyncio
async def test_a_failing_preparation_of_a_try_ends_as_raised_when_not_retried() -> None:
    disposable = FailingDisposable(failures=10)
    preset = ContextPresets.of("work_unprepared", disposables=(lambda: disposable,))

    @Jobs.register(name="work_unprepared")
    async def work(request: Request) -> Output:
        return Output()

    with ctx.presets(preset):
        async with Jobs.scope(store=InMemoryJobStore()):
            job = await Jobs.spawn(work, Request())

            with raises(JobRaised) as raised:
                await wait_for(job.outcome())

            assert raised.value.exception_type == "ConnectionError"
            assert disposable.entered == 1


@mark.asyncio
async def test_unknown_keys_of_a_stored_argument_are_skipped() -> None:
    store = InMemoryJobStore()
    async with store.open() as session:
        identifier = await session.record(name="rt_double", argument='{"n":2,"added_later":true}')

    async with Jobs.scope(store=store):
        job = await Jobs.lookup(identifier)
        assert job is not None

        assert await wait_for(job.outcome()) == Output(n=4)


@mark.asyncio
async def test_the_time_limit_fails_the_job() -> None:
    @Jobs.register(name="slow", time_limit=0.1)
    async def slow(request: Request) -> Output:
        await asyncio.sleep(10)
        return Output()

    async with Jobs.scope(store=InMemoryJobStore()):
        job = await Jobs.spawn(slow, Request())

        with raises(JobTimeLimitExceeded):
            await wait_for(job.outcome())

        assert await job.status() == "failed"


@mark.asyncio
async def test_the_time_limit_covers_every_retry_and_delay() -> None:
    calls: list[float] = []

    @Jobs.register(name="retrying", time_limit=0.25, retry_limit=100, retry_delay=0.1)
    async def retrying(request: Request) -> Output:
        calls.append(asyncio.get_running_loop().time())
        raise ConnectionError

    async with Jobs.scope(store=InMemoryJobStore()):
        job = await Jobs.spawn(retrying, Request())

        with raises(JobTimeLimitExceeded):
            await wait_for(job.outcome())

        assert 2 <= len(calls) < 5
        summary = (await Jobs.listing(Pagination.of(limit=10)))[0]
        assert len(summary.attempts) == 1


@mark.asyncio
async def test_a_failing_function_is_retried_in_process() -> None:
    calls: list[int] = []

    @Jobs.register(name="flaky", retry_limit=2)
    async def flaky(request: Request) -> Output:
        calls.append(request.n)
        if len(calls) < 3:
            raise ConnectionError

        return Output(n=len(calls))

    async with Jobs.scope(store=InMemoryJobStore()):
        job = await Jobs.spawn(flaky, Request(n=7))

        assert await wait_for(job.outcome()) == Output(n=3)
        assert calls == [7, 7, 7]
        # one claim, the retries are not stored
        assert len((await Jobs.listing(Pagination.of(limit=10)))[0].attempts) == 1


@mark.asyncio
async def test_retries_are_limited() -> None:
    calls: list[int] = []

    @Jobs.register(name="flaky", retry_limit=2)
    async def flaky(request: Request) -> Output:
        calls.append(1)
        raise ConnectionError

    async with Jobs.scope(store=InMemoryJobStore()):
        job = await Jobs.spawn(flaky, Request())

        with raises(JobRaised) as raised:
            await wait_for(job.outcome())

        assert raised.value.exception_type == "ConnectionError"
        assert len(calls) == 3


@mark.asyncio
async def test_only_what_the_job_catches_is_retried() -> None:
    calls: list[int] = []

    @Jobs.register(name="flaky", retry_limit=5, retry_catching=ConnectionError)
    async def flaky(request: Request) -> Output:
        calls.append(1)
        raise ValueError

    async with Jobs.scope(store=InMemoryJobStore()):
        job = await Jobs.spawn(flaky, Request())

        with raises(JobRaised):
            await wait_for(job.outcome())

        assert len(calls) == 1


@mark.asyncio
async def test_a_failing_retry_decision_means_no_retry() -> None:
    calls: list[int] = []

    def catching(exception: Exception) -> bool:
        raise RuntimeError

    @Jobs.register(name="flaky", retry_limit=5, retry_catching=catching)
    async def flaky(request: Request) -> Output:
        calls.append(1)
        raise ValueError

    async with Jobs.scope(store=InMemoryJobStore()):
        job = await Jobs.spawn(flaky, Request())

        with raises(JobRaised) as raised:
            await wait_for(job.outcome())

        assert raised.value.exception_type == "ValueError"
        assert len(calls) == 1


@mark.asyncio
@mark.parametrize("delay", (float("nan"), -1.0, 1e12))
async def test_an_unusable_retry_delay_means_no_retry(delay: float) -> None:
    calls: list[int] = []

    @Jobs.register(name="flaky", retry_limit=5, retry_delay=lambda retry, error: delay)
    async def flaky(request: Request) -> Output:
        calls.append(1)
        raise ValueError

    async with Jobs.scope(store=InMemoryJobStore()):
        job = await Jobs.spawn(flaky, Request())

        with raises(JobRaised):
            await wait_for(job.outcome())

        assert len(calls) == 1


@mark.asyncio
async def test_the_delay_of_a_retry_gets_its_number_and_exception() -> None:
    seen: list[tuple[int, type[Exception]]] = []

    def delay(retry: int, exception: Exception) -> float:
        seen.append((retry, type(exception)))
        return 0.0

    @Jobs.register(name="flaky", retry_limit=2, retry_delay=delay)
    async def flaky(request: Request) -> Output:
        raise ConnectionError

    async with Jobs.scope(store=InMemoryJobStore()):
        job = await Jobs.spawn(flaky, Request())

        with raises(JobRaised):
            await wait_for(job.outcome())

        assert seen == [(1, ConnectionError), (2, ConnectionError)]


@mark.asyncio
@mark.parametrize(
    ("reason", "error"),
    (
        ("interrupted", JobInterrupted),
        ("preparation_failed", JobPreparationFailed),
        ("time_limit_exceeded", JobTimeLimitExceeded),
        ("raised", JobRaised),
    ),
)
async def test_every_stored_failure_raises_its_error(
    reason: JobFailureReason,
    error: type[JobError],
) -> None:
    store = InMemoryJobStore()
    runner = uuid4()
    async with store.open() as session:
        identifier = await session.record(name="elsewhere", argument="{}")
        await session.claim(runner=runner, name="elsewhere", time_limit=10)
        await session.release(
            runner=runner,
            result=JobFailure(
                name="elsewhere",
                identifier=identifier,
                reason=reason,
                detail="KeyError" if reason == "raised" else Missing,
            ),
        )

    # the runtime does not list the name, a failure needs no class
    async with Jobs.scope(store=store):
        job = await Jobs.lookup(identifier)
        assert job is not None

        with raises(error):
            await wait_for(job.outcome())


@mark.asyncio
async def test_a_stored_result_which_cannot_be_decoded_raises_a_decode_failure() -> None:
    store = InMemoryJobStore()
    runner = uuid4()
    async with store.open() as session:
        identifier = await session.record(name="rt_double", argument="{}")
        await session.claim(runner=runner, name="rt_double", time_limit=10)
        await session.release(
            runner=runner,
            result=JobResult(name="rt_double", identifier=identifier, content='{"n":"x"}'),
        )

    async with Jobs.scope(store=store):
        job = await Jobs.lookup(identifier)
        assert job is not None

        with raises(JobDecodeFailure) as failure:
            await wait_for(job.outcome())

        assert str(identifier) in str(failure.value)
        assert failure.value.__cause__ is not None


@mark.asyncio
async def test_a_result_of_an_unlisted_name_raises_not_listed() -> None:
    store = InMemoryJobStore()
    async with Jobs.scope(store=store):
        job = await Jobs.spawn(double, Request(n=1))
        await wait_for(job.outcome())

    with forgetting("rt_double"):
        async with Jobs.scope(store=store):
            looked_up = await Jobs.lookup(job.identifier)
            assert looked_up is not None
            assert await looked_up.status() == "finished"

            with raises(JobNotListed):
                await looked_up.outcome()


@mark.asyncio
async def test_spawning_a_job_unknown_to_the_runtime_raises_not_listed() -> None:
    with forgetting("rt_double"):
        async with Jobs.scope(store=InMemoryJobStore()):
            with raises(JobNotListed):
                await Jobs.spawn(double, Request())

            assert len(await Jobs.listing(Pagination.of(limit=10))) == 0


@mark.asyncio
async def test_spawning_validates_the_argument_before_storing() -> None:
    async with Jobs.scope(store=InMemoryJobStore()):
        wrong: Any = Output()
        with raises(ValidationError):
            await Jobs.spawn(double, wrong)

        assert len(await Jobs.listing(Pagination.of(limit=10))) == 0


@mark.asyncio
async def test_spawning_an_argument_which_cannot_be_encoded_raises_before_storing() -> None:
    class Floating(State):
        x: float

    @Jobs.register(name="floating")
    async def floating(request: Floating) -> None:
        return None

    async with Jobs.scope(store=InMemoryJobStore()):
        with raises(ValueError):
            await Jobs.spawn(floating, Floating(x=float("nan")))

        assert len(await Jobs.listing(Pagination.of(limit=10))) == 0


@mark.asyncio
async def test_jobs_outside_a_scope_are_missing() -> None:
    with raises(JobsMissing):
        await Jobs.spawn(double, Request())

    with raises(JobsMissing):
        await Jobs.lookup(uuid4())

    with raises(JobsMissing):
        await Jobs.listing(Pagination.of(limit=1))


@mark.asyncio
async def test_lookup_gives_a_handle_of_a_stored_job_or_none() -> None:
    async with Jobs.scope(store=InMemoryJobStore()):
        job = await Jobs.spawn(double, Request(n=2))

        looked_up = await Jobs.lookup(job.identifier)

        assert looked_up is not None
        assert looked_up.identifier == job.identifier
        assert looked_up.name == "rt_double"
        assert await wait_for(looked_up.outcome()) == Output(n=4)
        assert await Jobs.lookup(uuid4()) is None


@mark.asyncio
async def test_status_and_outcome_of_an_unknown_job_raise_not_found() -> None:
    async with Jobs.scope(store=InMemoryJobStore()):
        unknown: Job[Output] = Job(
            session=current_session(),
            identifier=uuid4(),
            name="rt_double",
        )

        with raises(JobNotFound):
            await unknown.status()

        with raises(JobNotFound):
            await wait_for(unknown.outcome())


@mark.asyncio
async def test_listing_pages_filters_and_describes_jobs() -> None:
    @Jobs.register(name="failing")
    async def failing(request: Request) -> None:
        raise ValueError

    async with Jobs.scope(store=InMemoryJobStore()):
        spawned = [
            await Jobs.spawn(double, Request(n=1)),
            await Jobs.spawn(failing, Request()),
            await Jobs.spawn(double, Request(n=2)),
        ]
        await wait_for(spawned[0].outcome())
        await wait_for(spawned[2].outcome())
        with raises(JobRaised):
            await wait_for(spawned[1].outcome())

        everything = await Jobs.listing(Pagination.of(limit=10))
        assert [summary.identifier for summary in everything] == [job.identifier for job in spawned]
        assert [summary.status for summary in everything] == ["finished", "failed", "finished"]
        assert everything[0].attempts[0].deadline > everything[0].attempts[0].started

        only_failed = await Jobs.listing(Pagination.of(limit=10), statuses={"failed"})
        assert [summary.name for summary in only_failed] == ["failing"]

        only_double = await Jobs.listing(Pagination.of(limit=10), names=["rt_double"])
        assert len(only_double) == 2

        assert len(await Jobs.listing(Pagination.of(limit=10), names=())) == 0

        first = await Jobs.listing(Pagination.of(limit=2))
        second = await Jobs.listing(Pagination.of(limit=2, token=first.token))
        assert len(first) == 2
        assert [summary.identifier for summary in second] == [spawned[2].identifier]


@mark.asyncio
@mark.parametrize("filters", ({"names": "rt_double"}, {"statuses": "pending"}))
async def test_a_bare_string_filter_is_refused(filters: dict[str, Any]) -> None:
    async with Jobs.scope(store=InMemoryJobStore()):
        with raises(ValueError):
            await Jobs.listing(Pagination.of(limit=1), **filters)


@mark.asyncio
async def test_jobs_of_different_names_all_run() -> None:
    async with Jobs.scope(store=InMemoryJobStore()):
        first = await Jobs.spawn(double, Request(n=1))
        second = await Jobs.spawn(nothing, Request())
        third = await Jobs.spawn(double, Request(n=3))

        assert await wait_for(first.outcome()) == Output(n=2)
        assert await wait_for(second.outcome()) is None
        assert await wait_for(third.outcome()) == Output(n=6)


@mark.asyncio
async def test_a_spawn_only_runtime_leaves_the_job_to_a_worker_runtime() -> None:
    store = InMemoryJobStore()
    async with Jobs.scope(store=store):  # the worker
        async with Jobs.scope(store=store, concurrency_limit=0):  # the spawner
            job = await Jobs.spawn(double, Request(n=4))

            assert await wait_for(job.outcome()) == Output(n=8)
            assert await job.status() == "finished"
            assert [summary.identifier for summary in await Jobs.listing(Pagination.of(limit=5))][
                :1
            ] == [job.identifier]


@mark.asyncio
async def test_a_spawn_only_runtime_never_claims() -> None:
    async with Jobs.scope(store=InMemoryJobStore(), concurrency_limit=0):
        job = await Jobs.spawn(double, Request(n=1))
        await asyncio.sleep(0.2)

        assert await job.status() == "pending"
        assert (await Jobs.lookup(job.identifier)) is not None


@mark.asyncio
async def test_a_job_can_spawn_a_job() -> None:
    @Jobs.register(name="parent")
    async def parent(request: Request) -> Output:
        child = await Jobs.spawn(double, Request(n=request.n))
        return await child.outcome()

    async with Jobs.scope(store=InMemoryJobStore()):
        job = await Jobs.spawn(parent, Request(n=5))

        assert await wait_for(job.outcome()) == Output(n=10)


@mark.asyncio
async def test_pending_jobs_wait_for_a_runtime_which_lists_them() -> None:
    store = InMemoryJobStore()
    with forgetting("rt_double"):
        async with Jobs.scope(store=store):
            job = await Jobs.spawn(nothing, Request())
            await wait_for(job.outcome())
            async with store.open() as session:
                identifier = await session.record(name="rt_double", argument='{"n":3}')

            await asyncio.sleep(0.15)
            assert (await Jobs.lookup(identifier)) is not None
            assert [
                summary.status
                for summary in await Jobs.listing(Pagination.of(limit=10), names={"rt_double"})
            ] == ["pending"]

    async with Jobs.scope(store=store):
        waiting = await Jobs.lookup(identifier)
        assert waiting is not None

        assert await wait_for(waiting.outcome()) == Output(n=6)


@mark.parametrize(
    "settings",
    (
        {"concurrency_limit": -1},
        {"concurrency_limit": True},
        {"concurrency_limit": 2.0},
        {"grace_period": -1},
        {"grace_period": float("nan")},
        {"grace_period": float("inf")},
        {"grace_period": True},
    ),
)
def test_scope_settings_are_validated(settings: dict[str, Any]) -> None:
    with raises(ValueError):
        Jobs.scope(store=InMemoryJobStore(), **settings)


@mark.asyncio
async def test_a_scope_is_entered_once() -> None:
    scope = Jobs.scope(store=InMemoryJobStore())
    async with scope:
        pass

    with raises(RuntimeError):
        async with scope:
            pass


@mark.asyncio
async def test_the_session_is_not_usable_from_another_event_loop() -> None:
    async with Jobs.scope(store=InMemoryJobStore()):
        job = await Jobs.spawn(double, Request(n=1))
        await wait_for(job.outcome())

        def other_loop(call: Any) -> None:
            asyncio.run(call())

        for call in (
            lambda: Jobs.spawn(double, Request()),
            lambda: Jobs.lookup(job.identifier),
            lambda: Jobs.listing(Pagination.of(limit=1)),
            job.status,
            job.outcome,
        ):
            with raises(RuntimeError):
                await asyncio.to_thread(other_loop, call)


@mark.asyncio
async def test_the_registered_job_runs_directly_outside_a_runtime() -> None:
    registered: RegisteredJob[Request, Output] = double

    assert await registered(Request(n=2)) == Output(n=4)


@mark.asyncio
async def test_a_slow_job_does_not_hold_back_the_others() -> None:
    release = asyncio.Event()

    @Jobs.register(name="blocking")
    async def blocking(request: Request) -> None:
        await release.wait()

    async with Jobs.scope(store=InMemoryJobStore()):
        held = await Jobs.spawn(blocking, Request())
        quick = await Jobs.spawn(double, Request(n=1))

        assert await wait_for(quick.outcome()) == Output(n=2)
        assert await held.status() == "pending"
        release.set()
        await wait_for(held.outcome())


@mark.asyncio
async def test_a_spawn_wakes_an_idle_dispatcher() -> None:
    async with Jobs.scope(store=InMemoryJobStore()):
        await asyncio.sleep(0.5)  # the dispatcher backed off by now

        job = await Jobs.spawn(double, Request(n=1))

        await wait_for(job.outcome(), timeout=0.3)


@mark.asyncio
async def test_everything_spawned_is_eventually_run() -> None:
    done: list[int] = []

    @Jobs.register(name="counting")
    async def counting(request: Request) -> None:
        done.append(request.n)

    async with Jobs.scope(store=InMemoryJobStore()):
        for index in range(30):
            await Jobs.spawn(counting, Request(n=index))

        await eventually(lambda: len(done) == 30)

        assert sorted(done) == list(range(30))
