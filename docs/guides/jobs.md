# Jobs

`ctx.spawn(...)` ties a task to the scope it was spawned in: the scope waits for it, and cancelling
the scope cancels it. Work which has to outlive the scope needs another owner. Jobs are that owner.
A job is a registered coroutine function with one `State` argument, stored in a job store and run by
a runtime you enter with `async with Jobs.scope(...)`. It has its own identifier, status and
outcome, in-process retries and a time limit, and - with a database store - it survives a restart of
the process and can be run by any process sharing the database.

## When to Use Jobs

| need                                                      | use                                  |
| --------------------------------------------------------- | ------------------------------------ |
| work belonging to the current scope, joined when it exits | `ctx.spawn(...)`                     |
| fan-out within a scope                                    | `concurrently`, `gather` and friends |
| work which outlives the spawning scope                    | jobs                                 |
| work which survives a restart, or is picked up elsewhere  | jobs with a database store           |
| work to retry, time-limit or inspect by identifier        | jobs                                 |

Haiway has no detached spawn: fire-and-forget work which is not a job runs in loop tasks the caller
owns. See [Concurrent Processing](concurrent.md) for the scope-bound tools.

## Quick Start

```python
from haiway import InMemoryJobStore, Jobs, JobError, State, ctx


class ReportRequest(State):
    month: str


class Report(State):
    url: str


@Jobs.register
async def build_report(request: ReportRequest) -> Report:
    ctx.log_info("Building the report of %s", request.month)
    return Report(url=f"https://example.com/reports/{request.month}.pdf")


async def main() -> None:
    async with ctx.scope("app"), Jobs.scope(store=InMemoryJobStore()):
        job = await Jobs.spawn(build_report, ReportRequest(month="2026-11"))
        try:
            report = await job.outcome()

        except JobError as error:
            ctx.log_error("Report failed: %s", error)

        else:
            ctx.log_info("Report ready: %s", report.url)
```

`Jobs.scope(...)` returns an async context manager which yields nothing. Entering it opens the
runtime and binds it for the body; leaving it closes the runtime, see [Closing](#closing). Inside
the block, `Jobs.spawn(...)`, `Jobs.lookup(...)` and `Jobs.listing(...)` work from any scope at any
depth, and from inside a job. `Jobs` is not part of the state of a context: the runtime binds it
through a context variable of its own, so `ctx.state(...)` and `ctx.updating(...)` neither carry nor
hide it. Outside a block they raise `JobsMissing`, see
[Errors of the Caller API](#errors-of-the-caller-api). A block is entered once.

## Registering Jobs

`@Jobs.register` registers a coroutine function, bare with the defaults or as `@Jobs.register(...)`
with the settings below:

- `name` (default `None`) - the registered name, the `__name__` of the function when absent
- `time_limit` (`3600.0`) - seconds one claim of the job may take, retries included
- `retry_limit` (`0`) - retries after the first try, within one claim
- `retry_delay` (`None`) - seconds, or a callable, before a retry; `None` retries at once
- `retry_catching` (`Exception`) - exception type, or predicate, deciding which failures are retried

The function takes exactly one positional parameter without a default, annotated with a `State`
class, and returns a `State` class or `None`. The argument and the result are stored as JSON, so
they have to survive `to_json` and `from_json`. The argument is the only data a job receives from
the code which spawned it.

```python
from haiway import Jobs, State


class CleanupRequest(State):
    older_than_days: int


@Jobs.register(name="maintenance.cleanup", time_limit=600.0, retry_limit=2, retry_delay=5.0)
async def cleanup(request: CleanupRequest) -> None: ...
```

Calling the registered job runs the function directly, in the current context, as a plain call: the
argument is validated, a dict is converted to its class, and then the function runs. Nothing is
stored, and no retry or time limit applies. `Jobs.spawn(...)` runs it as a job.

### Names and the Registry

The registered name is `name`, or else the `__name__` of the function, read once when the decorator
is applied - never its qualified name or a module path. Renaming the function therefore changes the
name, and the stored jobs of the old one are claimed by no runtime of the new code until one
registers it. An explicit `name` keeps the identity stable across renames and moves. Processes
sharing one store share the registered names.

Registration adds the job to a registry of the process:

- a name is registered once: a duplicate raises `ValueError`
- registering while any `Jobs.scope` is open raises `RuntimeError`, so modules defining jobs are
  imported before a scope is entered
- each runtime takes a snapshot of the registry when it is entered and runs, spawns and decodes
  results of exactly those jobs
- there is no public reset, so tests register jobs under unique names

## The Runtime

```python
Jobs.scope(
    *,
    store,                  # where jobs are recorded and claimed from
    grace_period=30.0,      # seconds running jobs get to end when the block exits
    concurrency_limit=16,   # how many jobs run at once
    observability=None,     # what records the runtime and its jobs
)
```

Entering the block opens the store and starts claiming and running its pending jobs of the
registered names, up to `concurrency_limit` at once. An idle runtime polls the store, with a pause
growing from 50 milliseconds to 1 second, and a spawn made through the runtime wakes it at once.

Jobs run in a context built from the state and the presets current when the block is entered, and
from nothing else. Enter `ctx.scope(...)` with the state and disposables the jobs need around
`Jobs.scope(...)`: state merged or presets entered later in its body never reach a job.

`concurrency_limit=0` makes the runtime spawn-only: it never claims. Use it in processes which only
start jobs, such as web processes, while worker processes run them, see
[Web and Worker Processes](#web-and-worker-processes). The jobs a spawn-only runtime spawns are run
by any worker runtime sharing the store, also one in the same process. The in-memory store works
within one process only, so a spawn-only runtime on it needs a worker runtime in that process.

## Spawning

`await Jobs.spawn(job, argument)` takes the registered job and its argument, as `ctx.spawn` takes a
function and its arguments, and returns a `Job` handle. The argument is validated as a call
validates it and stored as JSON before `spawn` returns, so the job is tied to no scope: the exit of
the spawning scope neither waits for it, cancels it, nor fails it. Nothing of the spawning scope
reaches the job but its argument.

- An argument which does not validate as the parameter's class raises `ValidationError`.
- An argument which cannot be encoded, or holds a string with `U+0000` or a lone surrogate, raises
  `ValueError`. Nothing is stored.
- A job which was not registered when the runtime was entered raises `JobNotListed`.

The store records the job through its own connections: a job spawned inside an application
transaction is stored at once, can start before that transaction commits and survives its rollback.
Spawn after the commit.

## The Job Handle

`Job` is the handle of a stored job, returned by `Jobs.spawn(...)` and `Jobs.lookup(...)`. It owns
nothing: its status and outcome are read from the store, so every handle of one job, in any runtime,
sees the same. Awaiting or abandoning a handle never affects the job.

- `identifier` - the `UUID` of the job
- `name` - its registered name
- `await status()` - `"pending"` until the job ends, then `"finished"` or `"failed"`
- `await outcome()` - waits for the end of the job and returns its result, or raises the failure

```python
from uuid import UUID

from haiway import Job, JobError, Jobs, State, ctx


async def report_of(identifier: UUID) -> State | None:
    job: Job[State | None] | None = await Jobs.lookup(identifier)
    if job is None:
        return None  # the store holds no such job

    match await job.status():
        case "pending":
            return None  # not ready yet

        case "finished":
            return await job.outcome()

        case "failed":
            try:
                await job.outcome()

            except JobError as error:
                ctx.log_error("Job failed: %s", error)

            return None
```

`outcome()` returns the value the job returned, `None` for a job returning `None`. It polls the
store, so it also waits for a job run by another process. Cancelling the awaiting coroutine does not
affect the job. `Jobs.lookup(...)` returns a `Job[State | None]`: match on the class of the result.

The identifier is a random `UUID`, but it is an identifier, not a credential: it appears in the
records of the runtime, in listings and in the store. Code exposing jobs to remote callers has to
check the access of the caller itself.

### Failures

A job which did not return a value raises from `outcome()` a subclass of `JobError`. A `JobError`
carries the `name` and `identifier` of the job. Its message never holds the argument, the result or
the message of an exception the job raised.

- `"raised"` - `JobRaised`: the function raised, after its retries, or its result failed to encode,
  for example a wrong return class or a string with `\u0000`. `exception_type` holds the name of the
  type, never the message.
- `"preparation_failed"` - `JobPreparationFailed`: the stored argument does not decode. The function
  was not called, and there is no retry.
- `"time_limit_exceeded"` - `JobTimeLimitExceeded`: the claim did not finish within `time_limit`.
- `"interrupted"` - `JobInterrupted`: the claim expired `interruption_limit` times. The process
  crashed, the body was cut off at shutdown, a release failed, or the body blocked the event loop or
  ignored its cancellation past the deadline.

A failed job has the status `"failed"`.

## Errors of the Caller API

The `JobsError` family covers the state of the runtime and the store as callers see it, none of them
a `RuntimeError`. The failure of a job itself is a `JobError`, never a `JobsError`. Spawning and
listing also raise `ValidationError` or `ValueError` for bad input, and a call on the wrong event
loop raises `RuntimeError`.

- `JobsMissing` - the context holds no runtime, also outside any scope.
- `JobsClosed` - the runtime is closed, or closed before the outcome was fixed.
- `JobNotFound` - the store no longer holds the job. Also a `LookupError`.
- `JobNotListed` - the job is not registered, or another job is registered under its name, as of the
  moment the runtime was entered; also raised when a finished job of an unregistered name is read.
  Also a `ValueError`.
- `JobStoreFailure` - the store failed an operation of a caller. The error of the store is its
  `__cause__`.
- `JobDecodeFailure` - the stored result of a finished job cannot be decoded by this version. The
  decoding error is its `__cause__`.

`JobStoreFailure` and `JobDecodeFailure` name the operation or the job identifier only, never stored
content. A call on another event loop than the one the block was entered on raises `RuntimeError`.
`Jobs.lookup(...)` returns a handle for a job of an unregistered name: its `status()` works, a
failure raises its error, and its result raises `JobNotListed`.

## Retries and Time Limits

A job is not retried by default: it runs once. With `retry_limit`, the function runs at most
`retry_limit + 1` times within one claim.

- `retry_delay` is a number of seconds, fixed for every retry, or a callable receiving the number of
  the retry, starting at 1, and the exception, and returning seconds. `None` retries at once.
- `retry_catching` is an exception type or a predicate on the exception. An exception it does not
  accept ends the job. A cancellation is never retried.
- A callable which raises, or returns a delay which is not finite, is negative or is above 10 years,
  means no retry: the job fails. A number outside those bounds raises `ValueError` at registration.

Retries run in-process and are not stored: a runtime which stops loses them, and the job is claimed
again once its claim expired, with its retries counted anew.

`time_limit` bounds the whole claim, every retry and every retry delay included. The runtime
enforces it and releases the job as `JobTimeLimitExceeded`. The claim expires in the store a few
seconds after `time_limit`, so that this release reaches the store first.

## Execution Guarantees

Execution is at-least-once. A body which runs past the claim deadline, or a crash, leads to a
reclaim, so a job can run more than once, and an old run can overlap with the new one. Write job
bodies to be idempotent.

The outcome of a job is fixed once. A release is accepted only from the claim that is current: the
runtime uses a new runner identifier for every claim, so the release of an expired claim never fixes
the outcome of a later one, and a release for a job which is no longer pending is ignored. A job
claimed `interruption_limit` times (3 by default) with every claim expired is failed as
`JobInterrupted` instead of being handed out again.

## Closing

Leaving the block closes the runtime:

1. Claiming stops. Spawning still works during the grace period: the job is recorded and claimed
   later by any runtime sharing the store.
1. The running jobs get `grace_period` seconds to finish.
1. The rest are cancelled without a release, so another runtime reclaims them after the claim
   deadline. A job which was cut off this way counts one expired claim towards `interruption_limit`.

After the block exits, `Jobs.spawn`, `Jobs.lookup` and `Jobs.listing` in the code which entered it
raise `JobsMissing`, because the binding is reset first. `Job` handles, and contexts captured inside
the block, raise `JobsClosed`, and so does a pending `outcome()`. A job cut off at shutdown is not
failed: with a store shared by other processes it runs again elsewhere.

A job cut off at shutdown, or abandoned by a crash, becomes claimable again only after its claim
deadline, which is `time_limit` plus about 5 seconds from the claim. With the default
`time_limit=3600.0` it can wait up to about an hour, and so can its `outcome()` waiters. Each such
expiry counts toward `interruption_limit`. Set `time_limit` close to the real duration of a job, and
a `grace_period` which lets typical jobs finish.

## Listing Jobs

`Jobs.listing(pagination, /, *, names=None, statuses=None)` lists stored jobs, oldest first, a page
at a time. It lists every job of the store, whether or not the runtime registered its name.

```python
from haiway import Jobs, Pagination, ctx


async def log_pending() -> None:
    page = await Jobs.listing(Pagination.of(limit=50), statuses=("pending",))
    for summary in page:
        ctx.log_info("%s %s %s", summary.name, summary.identifier, summary.status)

    if page.pagination.token is not None:
        page = await Jobs.listing(page.pagination, statuses=("pending",))
```

- A `JobSummary` holds `name`, `identifier`, `status`, `attempts` and `created`, never the argument
  or the outcome. Each attempt is a claim with its `runner`, `started`, `deadline` and `end`:
  `Missing` while it runs or after it expired without a release, otherwise a `JobAttemptFinished`,
  `JobAttemptFailed` or `JobAttemptRetried` (with its `retry` time), the last two with the `detail`
  of the failure. The `status` is derived from the last attempt only. The times are the clock of the
  store.
- `names` and `statuses` keep the jobs matching any of the given values; both given, both have to
  match. `None` does not filter, an empty collection matches nothing, a bare `str` raises
  `ValueError`.
- `limit` is from 1 to 1000. A limit outside it, or a malformed token, raises `ValueError`. Tokens
  are opaque; the pagination of a page holds a token only for a full page.

## Changing Argument and Result Classes

Stored arguments and results are decoded when they are used, with the classes of the running code.
Keys the class does not define are skipped, so a class may drop fields across deploys. A required
field added without a default breaks decoding of older data: an argument ends the job as
`JobPreparationFailed`, a result makes `outcome()` raise `JobDecodeFailure`. Give added fields a
default while older jobs are stored.

## Web and Worker Processes

With a database store the work is shared by every process using the database. A common split is web
processes which only spawn, and worker processes which run. Both import the modules defining the
jobs before any scope is entered, and both use `PostgresJobStore`, see
[Postgres](../features/postgres.md#job-store). Install the schema first, once per deployment, with
`migrate_postgres_jobs`.

```python
# jobs.py
from haiway import Jobs, State


class ReportRequest(State):
    month: str


class Report(State):
    url: str


@Jobs.register(time_limit=900.0)
async def build_report(request: ReportRequest) -> Report: ...
```

The web process passes a runtime with `concurrency_limit=0` to its server context:

```python
from haiway import Jobs
from haiway.postgres import PostgresConnectionPool, PostgresJobStore
from haiway.starlette import ServerContext, application

from jobs import ReportRequest, build_report  # noqa: F401 - registers the jobs

context = ServerContext(
    jobs=Jobs.scope(
        store=PostgresJobStore(
            PostgresConnectionPool(connection_limit=8, connection_reset="minimal"),
        ),
        concurrency_limit=0,
    ),
)
app = application(context, routes=[...])  # routes call Jobs.spawn(build_report, ...)
```

The pool needs connections for the processes using it. A worker needs about `concurrency_limit` plus
a couple of connections: each running job releases through the pool, and the dispatcher and the
`outcome()` pollers share it. A web process needs enough for its concurrent spawns and polls.

The worker process runs the jobs and stays up until it is stopped:

```python
from asyncio import Event, get_running_loop, run
from signal import SIGINT, SIGTERM

from haiway import Jobs, ctx
from haiway.postgres import PostgresConnectionPool, PostgresJobStore

import jobs  # noqa: F401 - registers the jobs


async def main() -> None:
    stopped = Event()
    for signal in (SIGINT, SIGTERM):
        get_running_loop().add_signal_handler(signal, stopped.set)

    async with (
        ctx.scope("worker"),  # state and disposables of the jobs go here
        Jobs.scope(
            store=PostgresJobStore(
                PostgresConnectionPool(connection_limit=10, connection_reset="minimal"),
            ),
            concurrency_limit=8,
            grace_period=60.0,
        ),
    ):
        await stopped.wait()


run(main())
```

The schema is installed by a deploy step, through a pool of its own:

```python
from asyncio import run

from haiway import ctx
from haiway.postgres import PostgresConnectionPool, migrate_postgres_jobs


async def migrate() -> None:
    async with ctx.scope("migrate"):
        await migrate_postgres_jobs(PostgresConnectionPool())


run(migrate())
```

Leaving `Jobs.scope(...)` on a signal gives the running jobs `grace_period` to finish, and the rest
run again on another worker after their claim deadline, which is `time_limit` plus about 5 seconds
from the claim, see [Closing](#closing).

## Observability

Entering the block records through the `observability` it was given: a `Logger` becomes a logging
backend, and the default logs through a logger named after each root scope: `jobs` for the runtime,
and the registered name of each job, because jobs run as root scopes in a fresh context. Levels and
filters set on those named loggers apply. Starlette and FastAPI apply the observability of the
`ServerContext` when none is given, so under `ServerContext` it is the backend of the server. The
runtime runs under a scope named `jobs`. Each job runs under a scope named after it, and each try
inside it under another one, so a job which raises is recorded like any failing `ctx.scope`, with
its message and traceback. The records of the runtime itself - a failed claim or release, a retry -
carry the type of the exception only, and never an argument, a result or an exception message.

## Starlette and FastAPI

`ServerContext(jobs=Jobs.scope(...))` of `haiway.starlette` and `haiway.fastapi` enters the runtime
in the lifespan, after the disposables are prepared, and closes it before they are released. Routes
call `Jobs.spawn(...)`, see [Starlette](../features/starlette.md#jobs) and
[FastAPI](../features/fastapi.md).

## Stores

A job store holds the jobs and hands them to runtimes. Arguments and results are kept as the JSON
text the runtime gives them and are never decoded by a store. `InMemoryJobStore` and
`PostgresJobStore` keep the same contract.

### In-Memory Store

`InMemoryJobStore(*, interruption_limit=3)` keeps jobs in memory, as long as the returned store
lives. It is shared by every runtime opening it within one process, and nothing is persisted. Use it
for tests, development and applications which do not need their jobs to survive a restart.

### PostgreSQL Store

`PostgresJobStore(pool, /, *, interruption_limit=3)` keeps jobs in PostgreSQL, see
[Postgres](../features/postgres.md#job-store). Install its schema with
`await migrate_postgres_jobs(pool, /, *, timeout=300.0)`. Both come from `haiway.postgres`.

### Custom Stores

A custom store is a `JobStore(opening=...)`, typed by `JobStoreOpening`: `opening` returns an async
context manager yielding a `JobStoreSession`, opened by a runtime for as long as it runs. The types
of this interface are for store authors, are imported from `haiway.context.jobs` and may change in
minor versions: `JobStore`, `JobStoreOpening`, `JobStoreSession`, `JobRecording`, `JobClaiming`,
`JobReleasing`, `JobQuerying`, `JobResultFetching`, `JobRequest`, `JobResult`, `JobFailure`,
`JobAttempt`, `JobFailureReason`, `JobSummary`, `JobStatus`, `check_interruption_limit`,
`check_page_limit`, `MINIMUM_PAGE_LIMIT` and `MAXIMUM_PAGE_LIMIT`.

An author constructs the session from five functions, each typed by a protocol:

- `recording=` (`JobRecording`) stores a new pending job and returns its identifier.
- `claiming=` (`JobClaiming`) returns the oldest claimable pending job of the name as a
  `JobRequest`, or `None` when there is none, without waiting. A job is claimable when it has no
  claim yet or its last claim passed its deadline. The claim is appended to the attempts of the job
  with the deadline `now + time_limit`, by the clock of the store. Once a job has as many expired
  claims as the interruption limit of the store, the store fails it with the reason `"interrupted"`
  instead of handing it out.
- `releasing=` (`JobReleasing`) fixes the outcome, a `JobResult` or a `JobFailure`, of a pending job
  whose last claim was made by the runner, also after its deadline. It is ignored when the job is no
  longer pending or another runner claimed it since.
- `querying=` (`JobQuerying`) lists the matching jobs as `JobSummary` values, oldest first. `None`
  does not filter, an empty set matches nothing. Tokens are made by the store and opaque to callers.
  It raises `ValueError` for a token it did not make or a limit outside `check_page_limit`, and the
  runtime passes that on to the caller.
- `result_fetching=` (`JobResultFetching`) returns the `JobResult` or `JobFailure` of a job,
  `Missing` while it is pending or when the store does not hold it.

The runtime calls them through the methods of `JobStoreSession`: `record(name=, argument=)`,
`claim(runner=, name=, time_limit=)`, `release(runner=, result=)`,
`query(identifiers=, names=, statuses=, pagination=)` and `fetch_result(identifier)`.

```python
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager

from haiway.context.jobs import JobStore, JobStoreSession


@asynccontextmanager
async def opening() -> AsyncGenerator[JobStoreSession]:
    # open connections here, close them after the yield
    yield JobStoreSession(
        recording=record,  # each of the five is an async function of the matching protocol
        claiming=claim,
        releasing=release,
        querying=query,
        result_fetching=fetch_result,
    )


store = JobStore(opening=opening)
```

A `JobFailure` holds the `name` and `identifier` of the job, a `reason` and, for `"raised"`, the
`detail`: the name of the exception type, never its message. `check_interruption_limit` and
`check_page_limit` validate the settings a store takes, `MINIMUM_PAGE_LIMIT` and
`MAXIMUM_PAGE_LIMIT` are 1 and 1000.
