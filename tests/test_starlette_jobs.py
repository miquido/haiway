import asyncio
from collections.abc import Iterable, MutableSequence
from typing import Any

import pytest

pytest.importorskip("starlette")

from pytest import MonkeyPatch, mark
from starlette.applications import Starlette
from starlette.requests import Request as HTTPRequest
from starlette.responses import PlainTextResponse, Response
from starlette.routing import Mount, Route

from haiway import (
    ContextMissing,
    ContextPresets,
    JobsMissing,
    Observability,
    Pagination,
    State,
    ctx,
)
from haiway.context.jobs import (
    InMemoryJobStore,
    Job,
    Jobs,
    RegisteredJob,
)
from haiway.starlette import ServerContext, application
from haiway.starlette import context as server_context_module
from tests.asgi import LogCapture, Result, running, send_request
from tests.job_helpers import Output, Recording, Request, wait_for


class Config(State):
    value: str = "config"


class PoolState(State):
    value: str = "pool"


class PresetState(State):
    value: str = "preset"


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


@Jobs.register(name="sl_preset")
async def with_preset(request: Request) -> Output:
    seen.values.append(ctx.state(PresetState).value)

    return Output()


@Jobs.register(name="sl_logs")
async def logs(request: Request) -> Output:
    ctx.log_info("from-the-job")
    return Output()


@pytest.fixture(autouse=True)
def fresh_seen() -> None:
    seen.reset()


handles: list[Job[Any]] = []


async def outcome_of[Argument: State, Result: State | None](
    context: ServerContext,
    job: RegisteredJob[Argument, Result],
    argument: Argument,
) -> Result:
    # as a request of the server does
    with context.request_jobs, ctx.presets(*context.presets):
        async with ctx.scope("request", *context.request_state):
            return await (await Jobs.spawn(job, argument)).outcome()


async def spawning(request: HTTPRequest) -> Response:
    handles.append(await Jobs.spawn(work, Request()))
    return PlainTextResponse("spawned")


async def reachable() -> bool:
    # whether the context of the request holds the jobs of a runtime
    try:
        await Jobs.listing(Pagination.of(limit=1))

    except JobsMissing:
        return False

    return True


async def reachability(request: HTTPRequest) -> Response:
    return PlainTextResponse(str(await reachable()))


def test_jobs_not_returned_by_jobs_scope_are_rejected() -> None:
    class Block:
        async def __aenter__(self) -> None:
            return None

        async def __aexit__(self, *exc: object) -> None:
            return None

    with pytest.raises(TypeError, match=r"Jobs\.scope"):
        ServerContext(jobs=Block())


@mark.asyncio
async def test_a_request_spawns_a_job_which_runs_in_the_state_of_the_server() -> None:
    handles.clear()
    log: MutableSequence[str] = []
    app: Starlette = application(
        ServerContext(
            Config(),
            disposables=(Pool(log),),
            jobs=Jobs.scope(store=InMemoryJobStore()),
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
        assert await wait_for(handles[0].outcome()) == Output(n=1)

    assert seen.values == ["config/pool"]


@mark.asyncio
async def test_a_job_still_running_at_shutdown_is_cut_off_before_the_disposables_exit() -> None:
    handles.clear()
    log: MutableSequence[str] = []
    app: Starlette = application(
        ServerContext(
            Config(),
            disposables=(Pool(log),),
            jobs=Jobs.scope(grace_period=0.0, store=InMemoryJobStore()),
        ),
        routes=[Route("/example", spawning)],
    )

    async with running(app):
        await send_request(app)
        await wait_for(seen.started.wait())
        seen.log = log

    assert log == ["pool enter", "job ended", "pool exit"]


@mark.asyncio
async def test_a_route_of_a_mounted_sub_application_reaches_the_jobs() -> None:
    sub = Starlette(routes=[Route("/reachable", reachability)])
    app: Starlette = application(
        ServerContext(jobs=Jobs.scope(store=InMemoryJobStore())),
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
        ServerContext(jobs=Jobs.scope(store=InMemoryJobStore())),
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
    context = ServerContext(Config(), jobs=Jobs.scope(store=InMemoryJobStore()))

    async with context.lifespan():
        assert [type(element) for element in context.request_state] == [Config]


def test_the_request_jobs_of_an_unprepared_context_raise_context_missing() -> None:
    with pytest.raises(ContextMissing):
        ServerContext().request_jobs  # noqa: B018


@mark.asyncio
async def test_without_a_runtime_no_jobs_are_reachable() -> None:
    app: Starlette = application(
        ServerContext(),
        routes=[Route("/reachable", reachability)],
    )

    async with running(app):
        result: Result = await send_request(app, path="/reachable")

    assert result.body == b"False"


@mark.asyncio
async def test_a_preset_of_the_server_is_entered_by_the_attempt_scope_of_a_job() -> None:
    runtime = Jobs.scope(store=InMemoryJobStore())
    context = ServerContext(
        presets=(ContextPresets.of("sl_preset", PresetState(value="from preset")),),
        jobs=runtime,
    )

    async with context.lifespan():
        await outcome_of(context, with_preset, Request())

    assert seen.values == ["from preset"]


@mark.asyncio
async def test_the_backend_a_preparing_returns_without_trace_headers_records_the_jobs() -> None:
    recordings: list[tuple[Recording, str | None, str | None]] = []

    def preparing(*, traceparent: str | None, tracestate: str | None) -> Observability:
        recording = Recording()
        recordings.append((recording, traceparent, tracestate))
        return recording.observability

    context = ServerContext(observability=preparing, jobs=Jobs.scope(store=InMemoryJobStore()))
    async with context.lifespan():
        await outcome_of(context, logs, Request())

    assert len(recordings) == 1
    recording, traceparent, tracestate = recordings[0]
    assert (traceparent, tracestate) == (None, None)
    assert recording.messages(containing="from-the-job") == ["from-the-job"]


@mark.asyncio
async def test_the_backend_of_the_runtime_wins_over_the_one_of_the_server() -> None:
    own, declared = Recording(), Recording()
    context = ServerContext(
        observability=declared.observability,
        jobs=Jobs.scope(store=InMemoryJobStore(), observability=own.observability),
    )
    async with context.lifespan():
        await outcome_of(context, logs, Request())

    assert own.messages(containing="from-the-job") == ["from-the-job"]
    assert declared.records == []


@mark.asyncio
async def test_the_default_observability_gives_the_jobs_one_backend_without_a_summary(
    monkeypatch: MonkeyPatch,
) -> None:
    created: list[bool] = []
    original = server_context_module.LoggerObservability

    def spy(*args: Any, debug_context: bool = True) -> Any:
        created.append(debug_context)
        return original(*args, debug_context=debug_context)

    monkeypatch.setattr(server_context_module, "LoggerObservability", spy)
    context = ServerContext(jobs=Jobs.scope(store=InMemoryJobStore()))
    with LogCapture(server_context_module.DEFAULT_LOGGER) as captured:
        async with context.lifespan():
            await outcome_of(context, logs, Request())
            await outcome_of(context, logs, Request())

    # one backend for both jobs, the one of the lifespan, and no summary of a tree
    assert created == [False]
    assert len([message for message in captured if "from-the-job" in message]) == 2
    assert [message for message in captured if "Observability summary" in message] == []
