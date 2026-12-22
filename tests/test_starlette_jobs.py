import asyncio
from collections.abc import AsyncGenerator, Iterable, MutableSequence
from contextlib import asynccontextmanager, nullcontext
from logging import Logger, getLogger
from typing import Any
from uuid import UUID, uuid4

import pytest

pytest.importorskip("starlette")

from pytest import mark
from starlette.applications import Starlette
from starlette.requests import Request as HTTPRequest
from starlette.responses import PlainTextResponse, Response
from starlette.routing import Mount, Route

from haiway import ContextPresets, JobsMissing, LoggerObservability, Observability, State, ctx
from haiway.context import ContextIdentifier
from haiway.context.jobs import (
    Job,
    JobError,
    JobFunction,
    JobResult,
    Jobs,
    JobsStore,
    JobsStoreSession,
)
from haiway.starlette import ObservabilityPreparing, ServerContext, application
from haiway.utils.pagination import Pagination
from tests.asgi import LogCapture, Result, running, send_request
from tests.job_helpers import MemoryStore, Output, Request, settled, settled_result, wait_for


class Config(State):
    value: str = "config"


class PoolState(State):
    value: str = "pool"


class Pool:
    def __init__(self, log: MutableSequence[str]) -> None:
        self.log: MutableSequence[str] = log

    async def __aenter__(self) -> Iterable[State]:
        self.log.append("pool enter")
        return (PoolState(),)

    async def __aexit__(self, *_: Any) -> None:
        self.log.append("pool exit")


class Seen:
    release: asyncio.Event
    started: asyncio.Event
    values: list[str]
    log: MutableSequence[str]

    def __init__(self) -> None:
        self.reset()

    def reset(self) -> None:
        self.release = asyncio.Event()
        self.started = asyncio.Event()
        self.values = []
        self.log = []


seen = Seen()


@Jobs.register(name="sl_work")
async def work(request: Request) -> Output:
    seen.values.append(f"{ctx.state(Config).value}/{ctx.state(PoolState).value}")
    seen.started.set()
    try:
        await seen.release.wait()

    finally:
        seen.log.append("job ended")

    return Output(n=1)


@pytest.fixture(autouse=True)
def fresh_seen() -> None:
    seen.reset()


handles: list[Job[Output]] = []


async def spawning(request: HTTPRequest) -> Response:
    handles.append(await Jobs.spawn(work, Request()))
    return PlainTextResponse("spawned")


async def reachable() -> bool:
    # whether the context of the request holds the runtime of the jobs
    try:
        await Jobs.handle(uuid4())

    except JobsMissing:
        return False

    return True


async def reachability(request: HTTPRequest) -> Response:
    return PlainTextResponse(str(await reachable()))


@mark.asyncio
async def test_a_request_spawns_a_job_which_runs_in_the_state_of_the_server() -> None:
    handles.clear()
    store: MemoryStore = MemoryStore()
    log: MutableSequence[str] = []
    app: Starlette = application(
        ServerContext(
            Config(),
            disposables=(Pool(log),),
            jobs_store=JobsStore(opening=store.open),
        ),
        routes=[Route("/example", spawning)],
    )

    async with running(app):
        result: Result = await send_request(app)
        assert result.status == 200 and result.body == b"spawned"
        # the response came back while the job was still held
        await wait_for(seen.started.wait())
        assert not seen.release.is_set()
        seen.release.set()
        outcome: JobResult | JobError = await settled(store, handles[0].identifier)

    assert isinstance(outcome, JobResult)
    assert Output.from_json(outcome.content) == Output(n=1)
    assert seen.values == ["config/pool"]


@mark.asyncio
async def test_a_job_still_running_at_shutdown_is_given_back_before_the_disposables_exit() -> None:
    handles.clear()
    store: MemoryStore = MemoryStore()
    log: MutableSequence[str] = []
    app: Starlette = application(
        ServerContext(
            Config(),
            disposables=(Pool(log),),
            jobs_store=JobsStore(opening=store.open),
        ),
        routes=[Route("/example", spawning)],
    )

    async with running(app):
        await send_request(app)
        await wait_for(seen.started.wait())
        seen.log = log

    stored = store.jobs[handles[0].identifier]
    assert log == ["pool enter", "job ended", "pool exit"]
    assert stored.outcome is None  # given back, not failed
    assert stored.returns == 1


@mark.asyncio
async def test_a_route_of_a_mounted_sub_application_reaches_the_jobs() -> None:
    sub = Starlette(routes=[Route("/reachable", reachability)])
    app: Starlette = application(
        ServerContext(jobs_store=JobsStore(opening=MemoryStore().open)),
        routes=[Mount("/sub", app=sub)],
    )

    async with running(app):
        result: Result = await send_request(app, path="/sub/reachable")

    assert result.body == b"True"


@mark.asyncio
async def test_concurrent_requests_all_reach_the_jobs() -> None:
    arrived = asyncio.Event()
    release = asyncio.Event()
    count = 0

    async def waiting(request: HTTPRequest) -> Response:
        nonlocal count
        count += 1
        if count == 2:
            arrived.set()

        await release.wait()
        return PlainTextResponse(str(await reachable()))

    app: Starlette = application(
        ServerContext(jobs_store=JobsStore(opening=MemoryStore().open)),
        routes=[Route("/waiting", waiting)],
    )

    async with running(app):
        requests = [
            asyncio.ensure_future(send_request(app, path="/waiting")),
            asyncio.ensure_future(send_request(app, path="/waiting")),
        ]
        await wait_for(arrived.wait())
        release.set()
        results: list[Result] = list(await wait_for(asyncio.gather(*requests)))

    assert [result.body for result in results] == [b"True", b"True"]


@mark.asyncio
async def test_the_request_state_does_not_carry_the_jobs() -> None:
    context = ServerContext(Config(), jobs_store=JobsStore(opening=MemoryStore().open))

    async with context.lifespan():
        assert [type(element) for element in context.request_state] == [Config]


@mark.asyncio
async def test_the_jobs_runtime_is_available_only_while_the_lifespan_lasts() -> None:
    context = ServerContext(jobs_store=JobsStore(opening=MemoryStore().open))
    assert isinstance(context.request_jobs_runtime, nullcontext)

    async with context.lifespan():
        assert not isinstance(context.request_jobs_runtime, nullcontext)

    assert isinstance(context.request_jobs_runtime, nullcontext)


@mark.asyncio
async def test_the_store_is_opened_by_the_lifespan_and_closed_with_it() -> None:
    log: MutableSequence[str] = []
    store: MemoryStore = MemoryStore()

    @asynccontextmanager
    async def opening() -> AsyncGenerator[JobsStoreSession]:
        log.append("open")
        async with store.open() as session:
            yield session

        log.append("close")

    context = ServerContext(jobs_store=JobsStore(opening=opening))
    assert log == []

    async with context.lifespan():
        assert log == ["open"]

    assert log == ["open", "close"]


@mark.asyncio
async def test_a_store_failing_to_open_ends_the_lifespan_for_good() -> None:
    log: MutableSequence[str] = []
    failure = OSError("store unavailable")
    context: ServerContext

    @asynccontextmanager
    async def opening() -> AsyncGenerator[JobsStoreSession]:
        # the state of the disposables is prepared before the store is opened
        log.append(f"{[type(element) for element in context.request_state]}")
        assert isinstance(context.request_jobs_runtime, nullcontext)
        raise failure
        yield  # pragma: no cover

    context = ServerContext(
        Config(),
        disposables=(Pool(log),),
        jobs_store=JobsStore(opening=opening),
    )

    with pytest.raises(OSError) as failed:
        async with context.lifespan():
            pass  # pragma: no cover

    assert failed.value is failure
    assert log == ["pool enter", f"{[PoolState, Config]}", "pool exit"]
    assert [type(element) for element in context.state] == [PoolState, Config]
    assert isinstance(context.request_jobs_runtime, nullcontext)
    # the disposables it was declared with are released - a single context serves one run
    with pytest.raises(AssertionError):
        async with context.lifespan():
            pass  # pragma: no cover

    assert log == ["pool enter", f"{[PoolState, Config]}", "pool exit"]


@mark.asyncio
async def test_the_request_jobs_runtime_of_an_unprepared_context_binds_nothing() -> None:
    context = ServerContext(jobs_store=JobsStore(opening=MemoryStore().open))

    with context.request_jobs_runtime:
        assert not await reachable()


@mark.asyncio
async def test_the_request_jobs_runtime_binds_the_runtime_of_the_lifespan() -> None:
    context = ServerContext(jobs_store=JobsStore(opening=MemoryStore().open))

    async with context.lifespan():
        with context.request_jobs_runtime:
            assert await reachable()


@mark.asyncio
async def test_without_a_store_jobs_run_in_memory() -> None:
    app: Starlette = application(
        ServerContext(),
        routes=[Route("/reachable", reachability)],
    )

    async with running(app):
        result: Result = await send_request(app, path="/reachable")

    assert result.body == b"True"


async def settledness(request: HTTPRequest) -> Response:
    finished = await Jobs.query(statuses={"finished"}, pagination=Pagination.of(limit=10))
    identifier: UUID = UUID(request.query_params["id"])
    return PlainTextResponse(str(any(job.identifier == identifier for job in finished.items)))


@mark.asyncio
async def test_a_request_spawns_a_job_which_runs_to_a_result_in_memory() -> None:
    handles.clear()
    app: Starlette = application(
        ServerContext(Config()),
        routes=[Route("/example", spawning), Route("/settled", settledness)],
    )

    async with running(app):
        result: Result = await send_request(app)
        assert result.status == 200 and result.body == b"spawned"
        await wait_for(seen.started.wait())
        query: str = f"id={handles[0].identifier}"
        assert (await send_request(app, path="/settled", query=query)).body == b"False"
        seen.release.set()
        async with asyncio.timeout(3):
            while (await send_request(app, path="/settled", query=query)).body != b"True":
                await asyncio.sleep(0.005)


class Flavor(State):
    value: str = "plain"


@Jobs.register(name="sl_flavored")
async def flavored(request: Request) -> Output:
    return Output(n=len(ctx.state(Flavor).value))


@mark.asyncio
async def test_a_preset_named_after_a_job_prepares_its_tries() -> None:
    context = ServerContext(
        presets=(ContextPresets.of("sl_flavored", Flavor(value="seasoned")),),
    )
    async with context.lifespan():
        with context.request_jobs_runtime:
            job: Job[Output] = await Jobs.spawn(flavored, Request())
            result: Output = await settled_result(job, timeout=5)

    assert result == Output(n=len("seasoned"))


@mark.asyncio
async def test_a_spawn_only_server_context_never_runs_jobs() -> None:
    store: MemoryStore = MemoryStore()
    context = ServerContext(
        jobs_store=JobsStore(opening=store.open),
        jobs_concurrency_limit=0,
    )
    async with context.lifespan():
        with context.request_jobs_runtime:
            job: Job[Output] = await Jobs.spawn(flavored, Request())

        await asyncio.sleep(0.1)

    assert store.jobs[job.identifier].claims == []


# the job spawned by a request, with the trace and the scope it was spawned in
type Spawned = tuple[Job[Output], str, ContextIdentifier]


def observed_job(name: str) -> JobFunction[Request, Output]:
    tries: list[None] = []

    # fails its first `request.n` tries
    async def observed(request: Request) -> Output:
        ctx.log_info("observed job ran")
        tries.append(None)
        if len(tries) <= request.n:
            raise ValueError("flaky")

        return Output()

    return Jobs.register(name=name, retry_limit=2, retry_delay=0)(observed)


def observed_application(
    context: ServerContext,
    job: JobFunction[Request, Output],
    spawned: list[Spawned],
) -> Starlette:
    async def spawning(request: HTTPRequest) -> Response:
        argument: Request = Request(n=int(request.query_params.get("n", "0")))
        spawned.append(
            (
                await Jobs.spawn(job, argument),
                ctx.trace_id(),
                ContextIdentifier.current(),
            )
        )
        return PlainTextResponse("spawned")

    return application(context, routes=[Route("/example", spawning)])


@mark.asyncio
@mark.parametrize("form", ["instance", "logger", "preparing"])
async def test_a_try_is_recorded_through_the_observability_of_the_server(form: str) -> None:
    logger: Logger = getLogger(f"tests.starlette_jobs.{form}")
    store: MemoryStore = MemoryStore()
    spawned: list[Spawned] = []

    def preparing(*, traceparent: str | None, tracestate: str | None) -> Observability:
        return LoggerObservability(logger)

    observability: Observability | Logger | ObservabilityPreparing = {
        "instance": LoggerObservability(logger),
        "logger": logger,
        "preparing": preparing,
    }[form]
    app: Starlette = observed_application(
        ServerContext(
            observability=observability,
            jobs_store=JobsStore(opening=store.open),
        ),
        observed_job(f"sl_observed_{form}"),
        spawned,
    )

    with LogCapture(logger) as records:
        async with running(app):
            assert (await send_request(app)).status == 200
            ((job, trace, scope),) = spawned
            outcome: JobResult | JobError = await settled(store, job.identifier)

    assert isinstance(outcome, JobResult)
    assert any("observed job ran" in record for record in records)
    assert any(f"Entering scope: sl_observed_{form}" in record for record in records)
    assert any(
        f"Linked to: trace {trace} scope {scope.scope_id.hex}" in record for record in records
    )


@mark.asyncio
async def test_the_preparing_observability_is_called_for_the_try_without_trace_context() -> None:
    prepared: list[tuple[str | None, str | None]] = []

    def preparing(*, traceparent: str | None, tracestate: str | None) -> Observability:
        prepared.append((traceparent, tracestate))
        return LoggerObservability(getLogger("tests.starlette_jobs.context"))

    store: MemoryStore = MemoryStore()
    spawned: list[Spawned] = []
    app: Starlette = observed_application(
        ServerContext(observability=preparing, jobs_store=JobsStore(opening=store.open)),
        observed_job("sl_observed_context"),
        spawned,
    )

    traceparent: str = "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01"
    async with running(app):
        await send_request(
            app,
            headers=(
                (b"traceparent", traceparent.encode()),
                (b"tracestate", b"vendor=value"),
            ),
        )
        ((job, _, _),) = spawned
        await settled(store, job.identifier)

    assert prepared == [(traceparent, "vendor=value"), (None, None)]


@mark.asyncio
async def test_the_preparing_observability_is_called_for_each_try_of_a_retried_job() -> None:
    prepared: list[tuple[str | None, str | None]] = []

    def preparing(*, traceparent: str | None, tracestate: str | None) -> Observability:
        prepared.append((traceparent, tracestate))
        return LoggerObservability(getLogger("tests.starlette_jobs.retried"))

    store: MemoryStore = MemoryStore()
    spawned: list[Spawned] = []
    app: Starlette = observed_application(
        ServerContext(observability=preparing, jobs_store=JobsStore(opening=store.open)),
        observed_job("sl_observed_retried"),
        spawned,
    )

    async with running(app):
        await send_request(app, query="n=2")
        ((job, _, _),) = spawned
        outcome: JobResult | JobError = await settled(store, job.identifier)

    assert isinstance(outcome, JobResult)
    assert len(store.jobs[job.identifier].claims) == 3
    assert prepared == [(None, None)] * 4  # the request and the three tries


@mark.asyncio
async def test_a_lifespan_wrapping_the_one_of_the_server_schedules_a_job_which_runs() -> None:
    scheduled_runs: asyncio.Event = asyncio.Event()

    @Jobs.register(name="sl_scheduled")
    async def scheduled(request: Request) -> Output:
        scheduled_runs.set()
        return Output(n=1)

    context = ServerContext(Config())

    @asynccontextmanager
    async def lifespan(app: Starlette) -> AsyncGenerator[None]:
        async with context.lifespan(app):
            # the runtime of the jobs is bound inside the lifespan of the server
            await Jobs.schedule(scheduled, Request(), key="sl_start", period=1.0)
            yield

    app: Starlette = Starlette(lifespan=lifespan)

    async with running(app):
        await wait_for(scheduled_runs.wait(), timeout=5)
        with context.request_jobs_runtime:
            held = await Jobs.schedules(pagination=Pagination.of(limit=10))

    assert [(schedule.key, schedule.name) for schedule in held.items] == [
        ("sl_start", scheduled.name)
    ]
