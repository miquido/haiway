# Jobs

`ctx.spawn(...)` ties a task to the scope it was spawned in: the scope waits for it, and cancelling
the scope cancels it. Work which has to outlive the scope needs another owner. Jobs are that owner.
A job is a coroutine function registered by name, taking one `State` argument and returning a
`State` result. It is stored in a job store and run by a runtime you enter with
`async with Jobs.scope(...)`. It has its own identifier, status and result, retries and a time
limit, and - with a database store - it survives a restart of the process and can be run by any
process sharing the database.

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
from haiway import InMemoryJobsStore, JobException, Jobs, State, ctx


class ReportRequest(State):
    month: str


class Report(State):
    url: str


@Jobs.register
async def build_report(request: ReportRequest) -> Report:
    ctx.log_info("Building the report of %s", request.month)
    return Report(url=f"https://example.com/reports/{request.month}.pdf")


async def main() -> None:
    async with ctx.scope("app"), Jobs.scope(store=InMemoryJobsStore()):
        job = await Jobs.spawn(build_report, ReportRequest(month="2026-11"))
        try:
            report = await job.result()

        except JobException as exception:
            ctx.log_error("Report failed: %s", exception)

        else:
            ctx.log_info("Report ready: %s", report.url)
```

`Jobs.scope(...)` returns an async context manager. Entering it opens the store and starts the
runtime, binding it for the body; leaving it closes the runtime, see [Closing](#closing). Inside the
block, `Jobs.spawn(...)`, `Jobs.handle(...)` and `Jobs.query(...)` work from any scope at any depth,
and from inside a job. `Jobs` is not part of the state of a context: the runtime binds it through a
context variable of its own, so `ctx.state(...)` and `ctx.updating(...)` neither carry nor hide it.
Outside a block they raise `JobsMissing`.

## Registering Jobs

`@Jobs.register` registers a coroutine function, bare with the defaults or as `@Jobs.register(...)`
with the settings below:

- `name` (default `None`) - the registered name, the `__name__` of the function when absent
- `time_limit` (`3600.0`) - seconds one try of the job may take
- `retry_limit` (`0`) - retries after the first try
- `retry_delay` (`None`) - seconds, or a callable, before a retry; `None` retries at once
- `retry_catching` (`Exception`) - exception type, or predicate, deciding which failures are retried

The function takes exactly one positional parameter, annotated with a `State` class, and returns an
instance of a `State` class. The argument and the result are stored as JSON, so they have to survive
`to_json` and `from_json`. The argument is the only data a job receives from the code which spawned
it.

```python
from haiway import Jobs, State


class CleanupRequest(State):
    older_than_days: int


class CleanupReport(State):
    removed: int


@Jobs.register(name="maintenance.cleanup", time_limit=600.0, retry_limit=2, retry_delay=5.0)
async def cleanup(request: CleanupRequest) -> CleanupReport: ...
```

`@Jobs.register` returns the registered job, a `JobFunction`. Calling it runs the function directly,
in the current context, as a plain call: nothing is stored, and no retry or time limit applies.
`Jobs.spawn(...)` runs it as a job.

A `time_limit` which is not finite and above 0, or a negative `retry_limit`, raises `ValueError`.

### Names and the Registry

The registered name is `name`, or else the `__name__` of the function, read once when the decorator
is applied - never its qualified name or a module path. Renaming the function therefore changes the
name, and the stored jobs of the old one are claimed by no runtime of the new code until one
registers it. An explicit `name` keeps the identity stable across renames and moves.

Registration adds the job to a registry of the process, by its name. Registering a name again raises
`ValueError`, so tests register jobs under unique names. A runtime reads the registry each time it
claims, so it runs every job registered in the process at that moment. Processes sharing one store
share the registered names: a job is run by any runtime which registers its name.

## The Runtime

```python
Jobs.scope(
    *,
    store,                 # where jobs are recorded and claimed from
    concurrency_limit=2,   # how many jobs run at once, 0 to only spawn
)
```

A `concurrency_limit` below 0 raises `ValueError` on entry, before the store is opened.

Entering the block opens the store and starts claiming and running its pending jobs of the
registered names, oldest first, up to `concurrency_limit` at once. An idle runtime polls the store
with a pause growing from 50 milliseconds to 2 seconds, and a spawn made in the same process wakes
it at once. A job spawned by another process is claimed at the next poll.

Jobs run in a context copied when the block is entered, and from nothing else. Enter
`ctx.scope(...)` with the state and disposables the jobs need around `Jobs.scope(...)`: state merged
later in its body never reaches a job.

`concurrency_limit=0` makes the runtime spawn only: it never claims. `Jobs.spawn`, `Jobs.handle`,
`Jobs.query`, `Job.cancel()` and `Job.result()` work as usual, and the jobs it spawns run in other
runtimes sharing the store - a web process spawning for worker processes, see
[Web and Worker Processes](#web-and-worker-processes). A spawn-only runtime on the in-memory store
runs nothing, since no other runtime shares that store.

Every other runtime runs the jobs registered in its process.

## Spawning

`await Jobs.spawn(job, argument)` takes the registered job and its argument, as `ctx.spawn` takes a
function and its arguments, and returns a `Job` handle. The argument is stored as its `to_json` text
before `spawn` returns, so the job is tied to no scope: the exit of the spawning scope neither waits
for it, cancels it, nor fails it. Nothing of the spawning scope reaches the job but its argument.

The store records the job through its own connections: a job spawned inside an application
transaction is stored at once, can start before that transaction commits and survives its rollback.
Spawn after the commit.

## The Job Handle

`Job` is the handle of a stored job, returned by `Jobs.spawn(...)` and `Jobs.handle(...)`. It owns
nothing: the job lives in the store of the runtime which created the handle, and abandoning a handle
never affects the job.

- `identifier` - the `UUID` of the job
- `name` - its registered name
- `await result()` - waits for the job to settle and returns its result, or raises the failure
- `await cancel()` - cancels the job, see [Cancelling](#cancelling)
- `typed(job)` - the same handle, with the result type of the registered job given

`result()` returns the `State` the job returned. A failed or cancelled job raises a `JobException`
instead: it carries the `name` and `identifier` of the job and a `detail`, the qualified name of the
exception type which failed it, such as `"ValueError"`, never its message, and `"CancelledError"`
for a cancelled job. The `detail` is `Missing` when there is none.

The wait ends when the store holds an outcome. Releases made by this runtime wake it at once; those
of other runtimes are noticed by polling the store, at most a second apart. The wait has no time
limit of its own: wrap it in `asyncio.timeout(...)`. Cancelling the wait never affects the job. A
job which the store does not hold, or which was deleted while waiting, raises `LookupError`.

A finished job is decoded with the result class of the job registered under its name in this
process, and `result()` raises `RuntimeError` when there is none. A stored result which does not
decode as that class raises `JobDecodeFailure`: its message names the job identifier only, never the
content, and the decoding error is its `__cause__`. The decoding skips keys the class does not
define, see [Changing Argument and Result Classes](#changing-argument-and-result-classes).

```python
import asyncio
from uuid import UUID

from haiway import Job, JobException, Jobs, Missing, State, ctx


async def report_of(identifier: UUID) -> State | None:
    job: Job[State] | Missing = await Jobs.handle(identifier)
    if job is Missing:
        return None  # the store holds no such job

    try:
        async with asyncio.timeout(30):
            return await job.result()

    except TimeoutError:
        return None  # not settled yet, the job goes on

    except JobException as exception:
        ctx.log_error("Job failed: %s", exception.detail)
        return None
```

`Jobs.handle(identifier)` returns the handle of a stored job whatever its status, `Missing` when the
store does not hold it. Its result is typed `State`: `job.typed(build_report)` narrows it to the
result of a registered job of the same name.

The identifier is a random `UUID`, but it is an identifier, not a credential: it appears in the
store and in the summaries listed. Code exposing jobs to remote callers has to check the access of
the caller itself.

## Statuses and Queries

A job has one of five statuses, derived from its cancellation and its last attempt - one attempt is
one claim of the job:

- `"pending"` - recorded and not claimed yet, given back to be retried, or claimed with a deadline
  which passed without an end
- `"claimed"` - the last attempt has no end and its deadline has not passed
- `"finished"` - the last attempt finished the job
- `"failed"` - the last attempt failed the job
- `"cancelled"` - the job was cancelled, see [Cancelling](#cancelling); it wins over the attempts

`Jobs.query(*, names=None, statuses=None, pagination)` lists stored jobs, oldest first, a page at a
time. It lists every job of the store, whether or not this process registers its name.

```python
from haiway import Jobs, Pagination, ctx


async def log_pending() -> None:
    page = await Jobs.query(statuses=("pending",), pagination=Pagination.of(limit=50))
    for summary in page.items:
        ctx.log_info("%s %s %s", summary.name, summary.identifier, summary.status)

    if page.pagination.token is not None:
        page = await Jobs.query(statuses=("pending",), pagination=page.pagination)
```

- A `JobSummary` holds `name`, `identifier`, `attempts`, `created`, `cancelled` (when it was
  cancelled, `Missing` otherwise) and the derived `status`, never the argument or the result. Each
  `JobAttempt` is a claim, identified by its `runner`, with its `started`, `deadline` and `end`:
  `Missing` while it runs and after it expired without a release, otherwise a `JobAttemptFinished`,
  `JobAttemptFailed` or `JobAttemptRetried` (with its `retry` time), the last two with the `detail`
  of the failure. The times are the clock of the store.
- `names` and `statuses` keep the jobs matching any of the given values; both given, both have to
  match. `None` does not filter and an empty collection matches nothing. A single `str` instead of a
  collection raises `TypeError`.
- The limit of a page is from 1 to 1000. A limit outside it, or a token the store did not make,
  raises `ValueError`. Tokens are opaque; the pagination of a page holds a token only for a full
  page.

## Execution

Each claim of a job is one try. A claimed job runs in a `ctx.scope` of its own, named after the job,
which logs its exception like any scope and joins the tasks the job spawned when the body ends.

- **Result.** The job has to return an instance of its result class. Anything else fails the job
  with a `TypeError`.
- **Time limit.** A try gets the deadline `time_limit` after the claim, by the clock of the store,
  and the runtime cancels it once `time_limit` passed. A try past its limit fails with
  `TimeoutError`, also when the body turned the cancellation into another exception or returned
  anyway.
- **Retries.** With `retry_limit` above 0, a failed try which `retry_catching` accepts gives the job
  back to the store instead of failing it, and any runtime sharing the store may claim it again once
  `retry_delay` passed - counted by the clock of the store. `retry_delay` is a number of seconds, or
  a callable receiving the number of the retry, `1` for the first, and the exception, and returning
  seconds. A delay which is negative or not finite, or a callable which raises, fails the job with
  the type of that exception as its `detail`. A try past its time limit is decided with a
  `TimeoutError`. Every try is a claim of its own, in a context copied the same way.
- **Never retried.** An argument which fails to decode, a cancellation and any failure which is not
  an `Exception` fail the job at once.
- **Expired claims count.** A claim which passed its deadline without a release - a runtime which
  crashed, or whose release the store failed - counts as a try. A job claimed once its tries are
  used up fails with `TimeoutError` at once, without running. With the default `retry_limit=0` a job
  whose claim was lost is therefore failed, not run again.

The store never hands one job to two claims at once. Execution is still at-least-once: a job can run
more than once when

- a try ignores its cancellation, or blocks the event loop, past its deadline while another runtime
  claims the job - the only case in which two tries run at the same time
- a runtime crashes in the middle of a try and the job is claimed again after the deadline, so the
  side effects of the first try repeat
- a result reaches the store after the deadline and the job was claimed again meanwhile

Each of them needs a try left: with the default `retry_limit=0` a lost claim fails the job instead.
Write job bodies to be idempotent.

A release fixes the outcome once. Every claim gets a runner identifier of its own, and only that
claim may release the job: a release is ignored when the job is no longer pending, was claimed again
since, or was given back already. A late try of an expired claim therefore never settles a later
claim.

## Cancelling

`await job.cancel()` cancels a job which is not settled yet, whether or not it was claimed. A job
which finished, failed or was cancelled already is left as it is. It raises `LookupError` when the
store does not hold the job.

- The job is never claimed or retried again, and its status is `"cancelled"` from then on.
  `JobSummary.cancelled` holds the time, by the clock of the store.
- `result()` raises `JobException` with the detail `"CancelledError"`, also for waits which started
  before.
- A try running in the same runtime is interrupted at once. A try running in another runtime sharing
  the store is noticed within about a second: each running try checks the store once a second, which
  costs one `fetch` per running try per second.
- The interrupted try is released as a `JobError` which only ends its attempt, as failed with
  `"CancelledError"`. A job which swallows the interruption has its outcome discarded.

Cancelling is not the shutdown of the runtime, see [Closing](#closing), which fails the running jobs
with the same detail and leaves the others pending.

```python
job = await Jobs.spawn(build_report, ReportRequest(month="2026-11"))
await job.cancel()
```

## Closing

Leaving the block closes the runtime:

1. The binding is reset, so `Jobs.spawn`, `Jobs.handle` and `Jobs.query` raise `JobsMissing` in the
   code which entered the block.
1. Claiming stops and the running jobs are cancelled at once. Each is released as failed, with the
   `detail` `"CancelledError"`, also when its body ignores the cancellation and returns.
1. The outcomes still being stored are awaited, and the store is closed.

A job cut off at shutdown is failed, not run again elsewhere. Pending jobs which were never claimed
stay in the store for the next runtime.

No failure stops a runtime. An exception of any type fails the try which raised it. A claim or a
release which the store fails is logged with the type of the exception and claiming goes on after a
while; a job whose release failed stays claimed until its deadline passes and counts as a try then.

## Changing Argument and Result Classes

Stored arguments and results are decoded when they are used, with the classes of the running code.
Keys the class does not define are skipped, so a class may drop fields across deploys. A required
field added without a default breaks decoding of older data: an argument ends the job as failed, a
result makes `result()` raise `JobDecodeFailure`. Give added fields a default while older jobs are
stored.

## Web and Worker Processes

With a database store the work is shared by every process using the database: a runtime claims any
job of a name it registers, whoever spawned it. A common split is web processes which only spawn,
with `concurrency_limit=0`, and worker processes which run. Both import the modules defining the
jobs, since spawning takes the registered job, and both use `PostgresJobStore`, see
[Postgres](../features/postgres.md#job-store). Registered names are shared by every runtime on one
store, also across applications. Install the schema first, once per deployment, with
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

The web process passes its store and `jobs_concurrency_limit=0` to its server context:

```python
from haiway.postgres import PostgresConnectionPool, PostgresJobStore
from haiway.starlette import ServerContext, application

from jobs import ReportRequest, build_report  # noqa: F401 - registers the jobs

context = ServerContext(
    jobs_store=PostgresJobStore(
        PostgresConnectionPool(connection_limit=8, connection_reset="minimal"),
    ),
    jobs_concurrency_limit=0,
)
app = application(context, routes=[...])  # routes call Jobs.spawn(build_report, ...)
```

A worker process runs the jobs and stays up until it is stopped:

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

The pool needs connections for the processes using it. A worker needs about `concurrency_limit` plus
a couple of connections: each running job releases through the pool, and claims, the polls of
`result()` and the cancellation checks of running tries share it. A web process needs enough for its
concurrent spawns and polls.

Leaving `Jobs.scope(...)` on a signal cancels the running jobs at once and fails them, see
[Closing](#closing).

## Starlette and FastAPI

`ServerContext(jobs_store=..., jobs_concurrency_limit=2)` of `haiway.starlette` and `haiway.fastapi`
runs the runtime in the lifespan, after the disposables are prepared, and closes it before they are
released; `jobs_concurrency_limit=0` makes it spawn only. The presets of the context are applied
around the runtime, so a preset named after a job prepares the scope of each of its tries - a try
runs in `ctx.scope(...)` named after the job. Routes call `Jobs.spawn(...)`, `Jobs.handle(...)` and
`Jobs.query(...)`, see [Starlette](../features/starlette.md#jobs) and
[FastAPI](../features/fastapi.md).

## Stores

A job store holds the jobs and hands them to runtimes. Arguments and results are kept as the JSON
text the runtime gives them and are never decoded by a store. `InMemoryJobsStore` and
`PostgresJobStore` keep the same contract.

### In-Memory Store

`InMemoryJobsStore()` keeps jobs in memory, as long as the returned store lives. It is shared by
every runtime opening it within one process, and nothing is persisted. Every time is read from the
clock of the process. Use it for tests, development and applications which can lose their jobs on a
restart.

A settled job - finished, failed or cancelled - is removed once no handle to it is kept: the handle
`Jobs.spawn` returned and the ones `Jobs.handle` returned, with their copies made by `updating`,
count until they are garbage collected, and a `result()` which is waiting keeps its handle. Until
then the job can be listed, fetched and waited for; afterwards the store does not hold it, so
`Jobs.handle` returns `Missing`. A cancelled job is removed only after its running attempt released
or passed its deadline, and a claim sweeps the ones whose runtime abandoned them. Pagination tokens
survive the removal of the job they name. Handles to one job compare equal, whichever call made
them.

### PostgreSQL Store

`PostgresJobStore(pool)` keeps jobs in PostgreSQL, see
[Postgres](../features/postgres.md#job-store). It never removes a job. Install its schema with
`await migrate_postgres_jobs(pool, timeout=300.0)`. Both come from `haiway.postgres`.

### Custom Stores

A custom store is a `JobsStore(opening=...)`, typed by `JobsStoreOpening`: `opening` returns an
async context manager yielding a `JobsStoreSession`, opened by `Jobs.scope(...)` for as long as the
scope lasts. The types of this interface are for store authors and are imported from
`haiway.context.jobs`: `JobsStore`, `JobsStoreOpening`, `JobsStoreSession`, `JobRecording`,
`JobClaiming`, `JobReleasing`, `JobQuerying`, `JobFetching`, `JobCancelling`, `JobRetaining`,
`JobForgetting`, `JobRequest`, `JobResult`, `JobError`, `JobRetry`, `JobAttempt`,
`JobAttemptFinished`, `JobAttemptFailed`, `JobAttemptRetried`, `JobSummary` and `JobStatus`.

An author constructs the session from seven functions, each typed by a protocol. Every time a store
records or compares is its own clock:

- `recording=` (`JobRecording`) takes the `name`, the `argument` and the `origin` of a new job, an
  `ObservabilityLink` or `Missing`, stores it pending and returns its identifier. The store keeps
  the origin and hands it out as the `origin` of the `JobRequest` of every claim.
- `claiming=` (`JobClaiming`) takes the `runner` identifier and `limits`, a mapping of the names the
  runtime runs to their time limit in seconds. It returns the oldest claimable pending job of any of
  those names as a `JobRequest`, or `None` when there is none, without waiting. An empty mapping
  matches nothing. A cancelled job is never claimable. A job is claimable when it has no claim yet,
  its last claim passed its deadline, or its last claim gave it back and the time of its retry
  passed. The claim is appended to the attempts of the job with the deadline of its name's limit
  added to the time of the claim, and the request carries the number of the claim, `1` for the
  first.
- `releasing=` (`JobReleasing`) settles a pending job whose last claim was made by the runner, also
  after its deadline. A `JobResult` or a `JobError` fixes its outcome. A `JobRetry` gives it back:
  it sets the retry of the last attempt to its delay added to the time of the release, and the job
  stays pending. It is ignored when the job is no longer pending, a later claim replaced it, or the
  claim already gave it back. Every claim has a runner of its own, so only its own runner releases
  it. The one exception is a cancelled job: a `JobError` of the runner of its open last attempt ends
  that attempt as failed with the detail `"CancelledError"`, whatever its own detail, and changes
  nothing else.
- `querying=` (`JobQuerying`) lists the jobs matching every given filter - `identifiers`, `names`,
  `statuses` - as `JobSummary` values, oldest first. `None` does not filter, an empty set matches
  nothing. Tokens are made by the store and opaque to callers. It raises `ValueError` for a token it
  did not make or a limit it does not accept, and the runtime passes that on to the caller.
- `fetching=` (`JobFetching`) returns the `JobResult` or `JobError` of a job, `Missing` while it is
  pending or when the store does not hold it. For a cancelled job it returns a `JobError` with the
  detail `"CancelledError"`.
- `cancelling=` (`JobCancelling`, async) cancels a job which is not settled yet, whether or not it
  was claimed: it records the time of the cancellation, by the clock of the store, and the job is
  `"cancelled"` from then on. A running attempt keeps no end until its runner releases a `JobError`.
  It returns `True` when the store holds the job, also when it was settled or cancelled already and
  nothing changed, `False` when it does not.
- `retaining=` (`JobRetaining`) and `forgetting=` (`JobForgetting`), both synchronous, count one
  handle more or less kept to a job. The `recording` counts as one retention, the handle it returns.
  A store which removes settled jobs does so only when no handle is kept; one which keeps its jobs
  regardless does nothing, as does either for a job the store does not hold.

The runtime calls them through the methods of `JobsStoreSession`:
`record(name=, argument=, origin=)`, `claim(runner=, limits=)`, `release(runner=, result=)`,
`query(identifiers=, names=, statuses=, pagination=)`, `fetch(identifier)`, `cancel(identifier)`,
`retain(identifier)` and `forget(identifier)`.

```python
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager

from haiway.context.jobs import JobsStore, JobsStoreSession


@asynccontextmanager
async def opening() -> AsyncGenerator[JobsStoreSession]:
    # open connections here, close them after the yield
    yield JobsStoreSession(
        recording=record,  # each is a function of the matching protocol, all async but the last two
        claiming=claim,
        releasing=release,
        querying=query,
        fetching=fetch,
        cancelling=cancel,
        retaining=retain,
        forgetting=forget,
    )


store = JobsStore(opening=opening)
```

A `JobError` holds the `name` and `identifier` of the job and the `detail` of the failure, the
qualified name of the exception type, never its message, or `Missing`. A `JobRetry` holds the
`identifier`, the `delay` in seconds and the `detail` of the failure being retried.

## Logging and Tracing

The scope of each try logs what the job raised like any `ctx.scope`, with its message and traceback,
through the observability of its context. `Jobs.spawn(...)` inside a scope records a link to that
scope as the origin of the job, none when called outside any scope, and each try runs in a new trace
linked to the spawning scope, see [Linked Scopes](#linked-scopes). No argument or result goes into a
link or a log record. The records of the runtime itself - a failed claim or release, a failed
settling of a job - carry the type of the exception only, never an argument, a result or an
exception message.

### Linked Scopes

`ctx.scope(..., links=...)` takes a sequence of `ObservabilityLink` values, from `haiway`: a scope
entered with links starts a new trace of its own, with no parent, and refers to the linked scopes.
`ObservabilityLink.current()` captures the link to the current scope and raises `ContextMissing`
outside any scope. A link holds the `trace_id` and `scope_id` of the scope and a `trace_context`
with the W3C `traceparent` (version 00) and `tracestate` of its backend, within the limits of W3C
Trace Context Level 1, possibly empty. The logging backend writes one INFO record, "Linked to: trace
... scope ...", for each link; OpenTelemetry starts a new root span with a span link for each one. A
custom `ObservabilityScopeEntering` has to accept the keyword `links`.

## Known Limitations

- A job can run more than once, see [Execution](#execution). Two tries run at the same time only
  when one ignores its cancellation, or blocks the event loop, past its deadline while another
  runtime claims the job.
- Cancelling a try which runs in another runtime takes up to a second to reach it.
- The PostgreSQL store never deletes jobs, see [Postgres](../features/postgres.md#retention). The
  in-memory store removes settled jobs, and loses all of them with the process.
