# FastAPI

Haiway provides a FastAPI variant of the [Starlette](starlette.md) integration. It is the same
integration with a FastAPI base: the request context is declared through the same `ServerContext`,
requests are handled within scopes by the same `ContextMiddleware`, and `haiway.fastapi.application`
wires both into a `FastAPI` application instead of a plain Starlette one.

## Overview

- **FastAPI Base**: returns a regular `FastAPI` application - routers, dependencies, OpenAPI docs
  and everything else work as they always do
- **Shared Context**: `ServerContext` and `ContextMiddleware` are the Starlette ones, re-exported
  from `haiway.fastapi` so a single import is enough
- **Scope per Request**: state declared by the server context is available to endpoints,
  dependencies, background tasks and nested middlewares

## Installation

Install the FastAPI extra, which brings Starlette along with it:

```bash
pip install "haiway[fastapi]"
```

## Quick Start

Declare the application context, then build the application from it:

```python
from fastapi import APIRouter
from haiway import State, ctx
from haiway.fastapi import ServerContext, application
from haiway.httpx import HTTPXClient


class ServiceConfig(State):
    upstream: str = "https://example.com"


router = APIRouter(prefix="/api/v1", tags=["example"])


@router.get("/status")
async def status() -> dict[str, str]:
    # state declared by the server context, resolved from the request scope
    config: ServiceConfig = ctx.state(ServiceConfig)
    ctx.log_info("Checking %s", config.upstream)

    return {"upstream": config.upstream}


app = application(
    ServerContext(
        ServiceConfig(),
        disposables=(HTTPXClient(),),
    ),
    routers=(router,),
    title="Example API",
    version="1.0.0",
    openapi_url="/openapi.json" if __debug__ else None,
    docs_url="/swagger" if __debug__ else None,
)
```

Serve it with any ASGI server:

```bash
uvicorn example:app
```

## Differences from the Starlette Factory

Everything about the request context - state, disposables, presets, observability, scope names and
trace headers - is described on the [Starlette](starlette.md) page and applies here unchanged. Only
the application factory differs:

- `routers` takes `APIRouter` instances, included in order, instead of `routes` taking Starlette
  routes. A router serving under a path prefix carries it itself, as `APIRouter(prefix="/api/v1")`,
  and further routers can be added afterwards through `app.include_router(...)`
- everything FastAPI accepts and Starlette does not - `title`, `version`, `description`,
  `openapi_url`, `docs_url`, global `dependencies`, `root_path` - is passed through as keyword
  arguments
- `exception_handler` answers an unhandled failure - the `500` - within the scope of its request, so
  its response carries the trace headers. It is optional: the plain `500` of the framework answers
  without it. Handlers of other exceptions are passed as `exception_handlers`, and also answer
  within the scope; `Exception` and `500` do not belong there

`ServerContext(jobs_store=...)` works here as it does for Starlette, see [Jobs](starlette.md#jobs):
the lifespan runs the jobs runtime, with an `InMemoryJobsStore` unless a store is given, and
requests use `Jobs.spawn(...)`, `Jobs.handle(...)`, `Jobs.query(...)`, `Jobs.cancel(...)`,
`Jobs.schedule(...)`, `Jobs.unschedule(...)` and `Jobs.schedules(...)`. The in-memory store keeps
every pending job and the 256 which settled last: a persistent store is needed to keep settled jobs
beyond that limit, across restarts, or across processes. Start the job from a `POST` endpoint and
report it from a `GET` one:

```python
from uuid import UUID

from fastapi import APIRouter, HTTPException
from haiway import Job, JobException, JobMissingException, Jobs, Missing, State
from haiway.fastapi import ServerContext, application
from haiway.postgres import PostgresConnectionPool, PostgresJobStore


class ReportRequest(State):
    month: str


class Report(State):
    url: str


@Jobs.register
async def build_report(request: ReportRequest) -> Report: ...


router = APIRouter(prefix="/reports")


@router.post("", status_code=202)
async def start_report(month: str) -> dict[str, str]:
    job = await Jobs.spawn(build_report, ReportRequest(month=month))
    return {"job": str(job.identifier)}  # for trusted callers, a job identifier is not a credential


@router.get("/{identifier}")
async def report_status(identifier: UUID) -> dict[str, str]:
    job: Job[State] | Missing = await Jobs.handle(identifier)
    if job is Missing:
        raise HTTPException(status_code=404)

    try:
        match await job.typed(build_report).result():
            case Report(url=url):
                return {"status": "finished", "url": url}

            case _:  # Missing: pending
                return {"status": "pending"}

    except JobMissingException as exception:  # removed from the store meanwhile
        raise HTTPException(status_code=404) from exception

    except JobException as exception:
        raise HTTPException(status_code=500, detail=str(exception.detail)) from exception


app = application(
    ServerContext(
        jobs_store=PostgresJobStore(
            PostgresConnectionPool(connection_limit=4, connection_reset="minimal"),
        ),
    ),
    routers=(router,),
)
```

A `PostgresJobStore` also lets jobs survive a restart and run in other processes, see
[Web and Worker Processes](../guides/jobs.md#web-and-worker-processes). `jobs_concurrency_limit=0`
makes the process spawn only, and `jobs_concurrency_limit` otherwise sets how many jobs run at once
(2 by default).

In a test, `TestClient` runs the lifespan: entering it with `with TestClient(app) as client:` starts
the runtime, and leaving the client closes it, cancelling the running jobs and giving them back to
the store, see [Closing](../guides/jobs.md#closing).

`middleware` and `debug` work exactly as in the Starlette factory - `debug` included its default of
`__debug__`, see [Starlette](starlette.md#request-handling) - and `ContextMiddleware` is installed
around the whole middleware stack of the application. There is no `max_body_size` here - FastAPI
does not accept one, so passing it through would fail; a body limit takes a middleware of its own.

To schedule a [periodic job](../guides/jobs.md#periodic-jobs) at every start of the application, in
every replica, build the application by hand: the factory installs the lifespan of the context
alone. Enter that lifespan within one of your own and call `Jobs.schedule(...)` inside it, where the
runtime of the jobs is bound - see [Scheduling at Startup](starlette.md#scheduling-at-startup) and
[Existing Applications](#existing-applications):

```python
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager

from fastapi import FastAPI
from haiway import Jobs
from haiway.fastapi import ContextMiddleware, ServerContext
from haiway.postgres import PostgresConnectionPool, PostgresJobStore

# clean_up, Cleanup and Cleaned as in the Starlette example
context = ServerContext(
    jobs_store=PostgresJobStore(
        PostgresConnectionPool(connection_limit=4, connection_reset="minimal"),
    ),
)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator[None]:
    async with context.lifespan(app):
        await Jobs.schedule(clean_up, Cleanup(older_than_days=30), key="cleanup", period=3600.0)
        yield  # suspend until shutdown


app = FastAPI(lifespan=lifespan)
app.add_middleware(ContextMiddleware, context=context)
```

## Distributed Traces

Requests continue the trace they arrive with, which takes passing the OpenTelemetry backend factory
to the context - the W3C trace context of each request is read from its headers and handed to it:

```python
from haiway.opentelemetry import OpenTelemetry

context = ServerContext(observability=OpenTelemetry.observability)
```

Responses then report which trace handled them, through the `trace-id`, `traceparent` and
`tracestate` headers, and an outgoing request carries it onwards when it asks to:

```python
context = ServerContext(
    observability=OpenTelemetry.observability,
    disposables=(HTTPXClient(base_url=INTERNAL_URL),),
)

# within an endpoint - the trace continues into the service you own
response = await HTTPClient.get(url="/users", trace_propagation=True)
```

See [Observability](starlette.md#observability) for what is resolved before the backend sees it, and
for configuring the OpenTelemetry integration itself.

## Dependencies and Endpoints

The context scope is entered before routing, so everything FastAPI runs while handling a request
runs within it:

```python
from typing import Annotated

from fastapi import Depends, Header


class Caller(State):
    identifier: str


async def caller(authorization: Annotated[str, Header()]) -> Caller:
    # state resolved from the scope of the request being handled
    return await Authorization.verify(authorization)


@router.get("/profile")
async def profile(caller: Annotated[Caller, Depends(caller)]) -> dict[str, str]:
    return {"identifier": caller.identifier}
```

That covers dependencies, endpoints, background tasks added through `BackgroundTasks`, and the
generator of a streaming response. Synchronous endpoints are included as well - FastAPI runs them in
a worker thread with the context of the request copied into it, so `ctx.state(...)` resolves there
too. Long blocking work still belongs off the event loop path: prefer async endpoints and Haiway's
`@asynchronous` helper for the calls which cannot be.

## State Responses

`StateResponse` is re-exported here as well. It writes a `State`, or a sequence of them, as the JSON
body through `State.to_json`. Annotate the endpoint with the response itself, since returning a
`Response` skips the serialization of FastAPI:

```python
from haiway.fastapi import StateResponse


@router.get("/profile")
async def profile() -> StateResponse:
    return StateResponse(await Profiles.load())
```

The body carries the actual values of the State, `Sensitive` attributes included. See
[State Responses](starlette.md#state-responses) for details.

## Streaming Responses

`StreamResponse` is re-exported here and returned from an endpoint like any other response. The
scope of the request stays entered until the last chunk was sent, so the producer resolves state and
reports the trace of the request it belongs to:

```python
from collections.abc import AsyncGenerator

from haiway.fastapi import StreamResponse


@router.get("/updates")
async def updates() -> StreamResponse:
    async def content() -> AsyncGenerator[bytes]:
        async for update in Updates.subscribe():  # state of the request
            yield update.payload.encode()

    return StreamResponse(content(), media_type="application/x-ndjson")
```

Returning a `Response` from a FastAPI endpoint skips its serialization, so annotate the return type
with the response itself - or with `Response` - rather than with the model of a chunk. See
[Streaming Responses](starlette.md#streaming-responses) for what closes a stream and for the scope a
producer of its own needs.

## Existing Applications

An application which is already built is plugged in by installing the same two pieces by hand:

```python
from fastapi import FastAPI
from haiway.fastapi import ContextMiddleware, ServerContext

context = ServerContext(disposables=(HTTPXClient(),))

app = FastAPI(lifespan=context.lifespan)
app.add_middleware(ContextMiddleware, context=context)
```

`add_middleware` puts the middleware in front of the ones added before it, so adding it last keeps
it outermost - which is what makes the context available to the other middlewares as well. When the
application already has a lifespan of its own, enter the lifespan of the context within it:

```python
@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator[None]:
    async with context.lifespan(app):
        ...  # startup work, with the disposables of the context prepared
        yield  # suspend until shutdown


app = FastAPI(lifespan=lifespan)
```

A middleware of the application still sits below its server error handling, which Starlette keeps
above every middleware it is given - so the `500` of an unhandled failure is produced outside the
scope of its request and carries none of its trace headers. Nesting that error handling below the
context middleware is what the factory does - see the
[Starlette](starlette.md#existing-applications) page for the arrangement, which applies here
unchanged.

## Testing

An application built this way is tested like any other FastAPI application, entering its lifespan
first so the context is prepared. A context backs a single run, so build the application within the
test - through a factory - rather than entering the lifespan of a shared one more than once.
`TestClient` requires `httpx2`, installed with the `httpx` extra:

```python
from fastapi import FastAPI
from fastapi.testclient import TestClient


def build_application() -> FastAPI:  # a context per run, so an application per test
    return application(
        ServerContext(ServiceConfig(), disposables=(HTTPXClient(),)),
        routers=(router,),
    )


def test_status() -> None:
    with TestClient(build_application()) as client:  # enters the lifespan
        response = client.get("/api/v1/status")

    assert response.status_code == 200
    assert response.headers["trace-id"]
```
