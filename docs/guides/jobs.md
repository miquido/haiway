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
import asyncio

from haiway import InMemoryJobsStore, JobException, Jobs, Missing, State, ctx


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
            async with asyncio.timeout(30):
                while (report := await job.result()) is Missing:
                    await asyncio.sleep(0.1)  # still pending, ask again

        except TimeoutError:
            ctx.log_warning("Report not ready before the runtime closed")

        except JobException as exception:
            ctx.log_error("Report failed: %s", exception)

        else:
            ctx.log_info("Report ready: %s", report.url)
```

`Jobs.scope(...)` returns an async context manager which yields `None`: write
`async with Jobs.scope(store=...):`, with no `as` target. Entering it opens the store and starts the
runtime, binding it for the body; leaving it closes the runtime, see [Closing](#closing). Inside the
block, `Jobs.spawn(...)`, `Jobs.handle(...)`, `Jobs.query(...)` and `Jobs.cancel(...)` work from any
scope at any depth, and from inside a job. `Jobs` is not part of the state of a context: the runtime
binds it through a context variable of its own, so `ctx.state(...)` and `ctx.updating(...)` neither
carry nor hide it. Outside a block they raise `JobsMissing`.

## Registering Jobs

`@Jobs.register` registers a coroutine function, bare with the defaults or as `@Jobs.register(...)`
with the settings below:

- `name` (default `None`) - the registered name, the `__name__` of the function when absent
- `time_limit` (`3600.0`) - seconds one try of the job may take, at most 365 days
- `retry_limit` (`0`) - retries after the first try
- `retry_delay` (`None`) - seconds, or a callable, before a retry, at most 365 days; `None` retries
  at once
- `retry_catching` (`Exception`) - exception type, or predicate, deciding which failures are retried

The function takes exactly one positional parameter, annotated with a `State` class, and returns an
instance of a `State` class. The argument and the result are stored as JSON, so they have to survive
`to_json` and `from_json`. The argument is the only data a job receives from the code which spawned
it.

The argument and the result may be written as `Annotated[SomeState, Validator(...), ...]`, with
`Validator`, `Verifier` and the other markers of an attribute (see [Annotations](annotations.md)),
or as a `type` alias of one. The validators run on a direct call and in the runtime. `Jobs.spawn`
runs the validators and verifiers of the argument, discards what they return and stores the raw
argument. They run again when the job executes, so they run twice on the same raw input and never on
their own output; they have to be deterministic and free of side effects. An argument refused at
spawn raises `ValidationError`. So does a `State` of another class with the same shape as the
argument class. A refusal at execution is a failure which is never retried, see
[Execution](#execution). A result refused is a failure of the try, retried as any other.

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

A `time_limit` which is not finite, above 0 and at most `MAXIMUM_TIME_LIMIT` (365 days, `31_536_000`
seconds, from `haiway.context.jobs`), a `retry_delay` number which is not finite, at least 0 and at
most the same maximum, or a negative `retry_limit`, raises `ValueError` at registration.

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

`concurrency_limit` has to be at least 0.

Entering the block opens the store and starts claiming and running its pending jobs of the
registered names, oldest first, up to `concurrency_limit` at once. An idle runtime polls the store
with a pause growing from 50 milliseconds to 2 seconds, whatever process spawned the job: a job
spawned while the runtime is idle can wait up to about 2 seconds before it starts.

Jobs run in a context copied when the block is entered, and from nothing else. Enter
`ctx.scope(...)` with the state and disposables the jobs need around `Jobs.scope(...)`: state merged
later in its body never reaches a job.

`concurrency_limit=0` makes the runtime spawn only: it never claims. `Jobs.spawn`, `Jobs.handle`,
`Jobs.query`, `Jobs.cancel` and `Job.result()` work as usual, and the jobs it spawns run in other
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
- `await result()` - returns the result the store holds now, `Missing` while there is none, or
  raises the failure
- `typed(job)` - the same handle, with the result type of the registered job given; it raises
  `TypeError` for a job registered under another name than the handle

`result()` never waits. It returns the `State` the job returned, and `Missing` while the job is
pending or when the store does not hold the job. A failed job raises a `JobException` instead: it
carries the `name` and `identifier` of the job and a `detail`, the qualified name of the exception
type which failed it, such as `"ValueError"`, never its message. The `detail` is `Missing` when
there is none.

To wait for a job, poll `result()` and bound the loop with `asyncio.timeout(...)`, as the example
below does. Cancelling the loop never affects the job.

A finished job is decoded with the result class of the job registered under its name in this
process, and `result()` raises `RuntimeError` when no job is registered under its name. A stored
result which does not decode as that class raises `JobDecodeFailure`: its message names the job
identifier only, never the content, and the decoding error is its `__cause__`. The decoding skips
keys the class does not define, see
[Changing Argument and Result Classes](#changing-argument-and-result-classes).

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
            while (result := await job.result()) is Missing:
                await asyncio.sleep(0.5)  # pending, or removed by the store - ask again

            return result

    except TimeoutError:
        return None  # not settled yet, the job goes on

    except JobException as exception:
        ctx.log_error("Job failed: %s", exception.detail)
        return None
```

`Jobs.handle(identifier)` returns the handle of a stored job whatever its status, `Missing` when the
store does not hold it. Its result is typed `State`: `job.typed(build_report)` narrows it to the
result of a registered job of the same name.

The identifier is a random `uuid4` in both stores, and every store has to make it so, so one cannot
be guessed from another. Haiway does not treat identifiers as secrets: they appear in logs - the
error logs of the executor, the warnings of the Postgres store - and in listed summaries. An
application handing them out as bearer tokens, where whoever knows one can read the outcome of the
job and cancel it, has to protect its logs and its query access accordingly. `Job.result()` raises
`JobCancelledException`, with the `name` and `identifier` of the job, for a cancelled job, see
[Cancelling](#cancelling).

## Cancelling

`await Jobs.cancel(identifier)` records a cancel request in the job store and returns the
`JobSummary` of the job after the operation, `Missing` when the store does not hold it. It works
from any process sharing the store, and nothing polls the store for it. A job is settled once it
finished, failed or was cancelled. A cancelled job's `status` is `"cancelled"`, it is never claimed
again, and `Job.result()` raises `JobCancelledException`. Cancelling is idempotent: a job already
settled is returned unchanged - a cancelled one with its `cancelled` time where it was, a finished
or failed one with its outcome - and the status of the returned summary tells which happened.

The running attempt is not stopped. It runs to its end or its time limit, and its release - finish,
failure, retry or give back - is ignored because the job is settled, so its result is discarded. A
job which wants to stop early calls `await Jobs.cancel_requested()`, a checkpoint which fetches the
current job from the store once, with no caching, and is true when it was cancelled. It is true as
well when the store does not hold the job any more - an evicted in-memory job, a deleted row - since
nothing will take its result then. It asks the runtime which runs the job, whatever the body binds
or enters meanwhile. It works only inside a running job: elsewhere it raises `JobsMissing` outside
of any `Jobs.scope`, and `RuntimeError` inside a scope or binding but outside a job. It raises
`JobsMissing` as well once the runtime running the job closed.

```python
from haiway import Jobs, State


class Import(State):
    pages: int


class Imported(State):
    pages: int


@Jobs.register
async def import_pages(request: Import) -> Imported:
    for _ in range(request.pages):
        if await Jobs.cancel_requested():
            break  # the result is discarded anyway

        ...  # import one page

    return Imported(pages=request.pages)
```

## Binding the Runtime

The runtime of `Jobs.scope(...)` is bound to the context the scope runs in. The Starlette and
FastAPI integration already binds it around every request, see
[Starlette](../features/starlette.md#jobs) and [FastAPI](../features/fastapi.md). `Jobs.binding()`
is for servers and tasks outside that integration - the lowlevel handlers of an MCP server, a stdio
loop - which run outside of the context of the scope. It returns a `JobsBinding` of the open
runtime, an opaque object used as a synchronous context manager: inside `with binding:` the runtime
is bound to the current context and `Jobs.spawn`, `Jobs.handle`, `Jobs.query` and `Jobs.cancel`
work. It can be entered any number of times, nested and by many tasks at once, each use restores
what it replaced. Entering it once the scope which made it has exited raises `JobsMissing`, and so
does using one which was entered before: the jobs operations refuse a closed runtime. Exit it in the
context it was entered in, or it raises `RuntimeError`.

```python
import asyncio
from contextvars import Context
from uuid import UUID

from haiway import InMemoryJobsStore, Jobs, JobsBinding, ctx


async def handler(binding: JobsBinding, identifier: UUID) -> None:
    # running in a context of its own, where Jobs.scope is not in effect
    with binding:
        await Jobs.cancel(identifier)


async def main(identifier: UUID) -> None:
    async with ctx.scope("app"), Jobs.scope(store=InMemoryJobsStore()):
        binding = Jobs.binding()
        await asyncio.create_task(handler(binding, identifier), context=Context())
```

## Statuses and Queries

A job has one of five statuses. Unless it was cancelled, the status is derived from its last
attempt, one attempt being one claim of the job:

- `"pending"` - recorded and not claimed yet, given back to be retried or given back at the shutdown
  of a runtime, or claimed with a deadline which passed without an end
- `"claimed"` - the last attempt has no end and its deadline has not passed
- `"finished"` - the last attempt finished the job
- `"failed"` - the last attempt failed the job
- `"cancelled"` - the job was cancelled, whatever its attempts, see [Cancelling](#cancelling)

`Jobs.query(*, identifiers=None, names=None, statuses=None, pagination)` lists stored jobs, oldest
first, a page at a time. It lists every job of the store, whether or not this process registers its
name.

```python
from haiway import Jobs, Pagination, ctx


async def log_pending() -> None:
    page = await Jobs.query(statuses=("pending",), pagination=Pagination.of(limit=50))
    for summary in page.items:
        ctx.log_info("%s %s %s", summary.name, summary.identifier, summary.status)

    if page.pagination.token is not None:
        page = await Jobs.query(statuses=("pending",), pagination=page.pagination)
```

- A `JobSummary` holds `name`, `identifier`, `attempts`, `created`, `cancelled` (`Missing` unless
  cancelled) and the derived `status`, never the argument or the result. Its derived `updated` is
  the time of the last change of state by the clock of the store: the `cancelled` time of a
  cancelled job, otherwise for the last attempt its end, its deadline when it has no end and the
  deadline passed by the local clock, or its start, and `created` for a job without attempts. Each
  `JobAttempt` is a claim, identified by its `runner`, with its `started`, `deadline` and `end`:
  `Missing` while it runs and after it expired without a release, otherwise a `JobAttemptFinished`,
  `JobAttemptFailed`, `JobAttemptRetried` (with its `retry` time) or `JobAttemptReturned`, the
  failed and retried ones with the `detail` of the failure. The times are the clock of the store.
  `JobAttempt` and the types of its ends are exported by `haiway`.
- `identifiers`, `names` and `statuses` keep the jobs matching any of the given values; several
  given, all of them have to match. `None` does not filter and an empty collection matches nothing.
  A single `str` instead of a collection raises `TypeError`.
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
  seconds. A delay which is negative, not finite or above 365 days (`MAXIMUM_TIME_LIMIT`) returned
  by a callable fails the job with the `detail` `"ValueError"`, and a callable which raises fails it
  with the type of that exception as its `detail`. A try past its time limit is decided with a
  `TimeoutError`. Every try is a claim of its own, in a context copied the same way.
- **Never retried.** An argument which fails to decode or is refused by its validators or verifiers
  at execution, a cancellation and any failure which is not an `Exception` fail the job at once. A
  refused argument is recorded with the exception type only.
- **Rejected content.** A result which the store cannot hold, see [Stores](#stores), fails the job
  with the `detail` `"JobContentRejected"`, and it is not run again.
- **Tries.** `JobRequest.attempt` counts the tries of the job, this claim included, `1` for the
  first. A claim which passed its deadline without a release - a runtime which crashed, or whose
  release the store failed - counts as a try. A claim given back at the shutdown of a runtime does
  not. A job claimed once its tries are used up fails with `TimeoutError` at once, without running.
  With the default `retry_limit=0` a job whose claim was lost is therefore failed, not run again.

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

## Closing

Leaving the block closes the runtime:

1. The binding is reset, so `Jobs.spawn`, `Jobs.handle`, `Jobs.query` and `Jobs.cancel` raise
   `JobsMissing` in the code which entered the block. Entering a `JobsBinding` of the runtime, or
   using one already entered, raises `JobsMissing` from here on.
1. Claiming stops and the running jobs are cancelled at once. Each is given back to the store, also
   when its body ignores the cancellation and returns: its attempt ends as returned, the claim is
   not counted as a try, and any runtime sharing the store can claim the job at once.
1. A claim in flight is awaited, and the job it handed out is given back the same way.
1. The outcomes still being stored are awaited, and the store is closed.

A job cut off at shutdown is not failed: it stays pending, and another runtime - a replacement
process of a deploy - runs it again from the start. Pending jobs which were never claimed stay in
the store for the next runtime. A second cancellation of the task leaving the block does not cut the
shutdown short: it runs to its end, and the cancellation is raised after it.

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
a couple of connections: each running job releases through the pool, and claims and the polls of
`result()` share it. A web process needs enough for its concurrent spawns and polls.

Leaving `Jobs.scope(...)` on a signal cancels the running jobs at once and gives them back to the
store, so the workers which replace the process run them again, see [Closing](#closing).

## Starlette and FastAPI

`ServerContext(jobs_store=..., jobs_concurrency_limit=2)` of `haiway.starlette` and `haiway.fastapi`
runs the runtime in the lifespan, after the disposables are prepared, and closes it before they are
released; `jobs_concurrency_limit=0` makes it spawn only. The presets of the context are applied
around the runtime, so a preset named after a job prepares the scope of each of its tries - a try
runs in `ctx.scope(...)` named after the job. Routes call `Jobs.spawn(...)`, `Jobs.handle(...)`,
`Jobs.query(...)` and `Jobs.cancel(...)`, see [Starlette](../features/starlette.md#jobs) and
[FastAPI](../features/fastapi.md).

## Stores

A job store holds the jobs and hands them to runtimes. Arguments and results are kept as the JSON
text the runtime gives them and are never decoded by a store. `InMemoryJobsStore` and
`PostgresJobStore` keep the same contract.

A store raises `JobContentRejected` when it cannot hold the JSON content given. `PostgresJobStore`
does for text which `JSONB` rejects: the escape `\u0000` in a string and an escaped lone surrogate.
`Jobs.spawn(...)` raises it for such an argument, and nothing is stored. A result rejected that way
fails the job with the `detail` `"JobContentRejected"`, without a re-run. The message names the
operation only, never the content. `JobContentRejected` is exported by `haiway`.

### In-Memory Store

`InMemoryJobsStore()` keeps jobs in memory, as long as the returned store lives. It is shared by
every runtime opening it within one process, and nothing is persisted. Every time is read from the
clock of the process. Use it for tests, development and applications which can lose their jobs on a
restart.

The store keeps every pending job and only the 256 jobs which settled last - finished, failed or
cancelled. Once one more job settles, the one which settled first is removed and the store does not
hold it any more: `Jobs.handle` returns `Missing` and `Job.result()` returns `Missing`. Nothing
depends on handles or garbage collection. Pagination tokens stay valid after the job they name is
removed. Identifiers are random `uuid4` values. It holds any content, and never raises
`JobContentRejected`.

### PostgreSQL Store

`PostgresJobStore(pool)` keeps jobs in PostgreSQL, see
[Postgres](../features/postgres.md#job-store). It never removes a job. Install its schema with
`await migrate_postgres_jobs(pool, timeout=300.0)`. Both come from `haiway.postgres`.

### Custom Stores

A custom store is a `JobsStore(opening=...)`, typed by `JobsStoreOpening`: `opening` returns an
async context manager yielding a `JobsStoreSession`, opened by `Jobs.scope(...)` for as long as the
scope lasts. The types of this interface are for store authors and are imported from
`haiway.context.jobs`: `JobsStore`, `JobsStoreOpening`, `JobsStoreSession`, the protocols
`JobRecording`, `JobClaiming`, `JobReleasing`, `JobFetching`, `JobCancelling` and `JobQuerying`, the
records `JobSpawn`, `JobClaim`, `JobRelease`, `JobFetch`, `JobCancel` and `JobQuery`, the release
outcomes `JobFinish`, `JobFail`, `JobRetry` and `JobReturn` (`JobReleaseOutcome` is their union),
the answers `JobRequest`, `JobResult`, `JobError`, `JobCancelled`, `JobPending` and `JobSummary`,
and `JobStatus`. `haiway` exports `JobAttempt`, `JobAttemptEnd`, `JobAttemptFinished`,
`JobAttemptFailed`, `JobAttemptRetried`, `JobAttemptReturned`, `JobCancelledException`,
`JobContentRejected`, `JobsBinding`, `JobStatus` and `JobSummary`.

An author constructs the session from six functions, each typed by a protocol and taking one record.
Records can gain fields with defaults in later versions, so a store reads the fields it knows and
accepts the ones it does not. Every time a store records or compares is its own clock:

- `recording=` (`JobRecording`) takes a `JobSpawn` - the `name`, the `argument` and the `origin` of
  a new job, an `ObservabilityLink` or `Missing` - stores it pending and returns its identifier,
  which has to be random and unguessable, such as a `uuid4`, since callers use it as a bearer token.
  The store keeps the origin and hands it out as the `origin` of the `JobRequest` of every claim. It
  raises `JobContentRejected` when it cannot hold the argument.
- `claiming=` (`JobClaiming`) takes a `JobClaim` - the `runner` identifier and `limits`, a mapping
  of the names the runtime runs to their time limit in seconds. It returns the oldest claimable
  pending job of any of those names as a `JobRequest`, or `None` when there is none, without
  waiting. An empty mapping matches nothing. A job is claimable when it is not cancelled and has no
  claim yet, its last claim passed its deadline, its last claim gave it back and the time of its
  retry passed, or its last claim was returned. The claim is appended to the attempts of the job
  with the deadline of its name's limit added to the time of the claim, and the request carries the
  number of tries, this claim included, `1` for the first: claims which ended returned are not
  counted. It raises `ValueError` for a limit which is not finite, above 0 and at most
  `MAXIMUM_TIME_LIMIT`.
- `releasing=` (`JobReleasing`) takes a `JobRelease` - the `runner`, the `identifier` and the
  `outcome` - and ends the last claim of a pending job made by the runner, also after its deadline.
  A `JobFinish` fixes the job as finished with its `content`, a `JobFail` as failed with its
  `detail`. A `JobRetry` gives it back: it sets the retry of the last attempt to its delay added to
  the time of the release, and the job stays pending. A `JobReturn` gives it back without a failure:
  the attempt ends as returned, the job stays pending and is claimable at once, and the attempt is
  not counted as a try. It is ignored when the job is no longer pending - settled, cancelled
  included - a later claim replaced it, or the claim already ended. Every claim has a runner of its
  own, so only its own runner releases it. It raises `JobContentRejected` when it cannot hold the
  content of a `JobFinish`, and `ValueError` for a retry delay which is not finite, at least 0 and
  at most `MAXIMUM_TIME_LIMIT`.
- `fetching=` (`JobFetching`) takes a `JobFetch` with the `identifier` and returns the `JobResult`
  of a finished job, the `JobError` of a failed one, the `JobCancelled` of a cancelled one, a
  `JobPending` while the job is held and not settled, and `Missing` only when the store does not
  hold it.
- `cancelling=` (`JobCancelling`) takes a `JobCancel` with the `identifier`, cancels a job which is
  not settled - recording the time by its own clock, in one atomic step with that check - and
  returns the `JobSummary` of the job after the operation, `Missing` when it does not hold the job.
  A cancelled job is settled: never claimed again, the releases of its claims ignored. A job already
  settled is left unchanged, the time of an earlier cancellation included.
- `querying=` (`JobQuerying`) takes a `JobQuery` and lists the jobs matching every given filter -
  `identifiers`, `names`, `statuses` - as a `Paginated[JobSummary]`, oldest first. `None` does not
  filter, an empty set matches nothing. Tokens are made by the store and opaque to callers. It
  raises `ValueError` for a token it did not make or a limit it does not accept, and the runtime
  passes that on to the caller. The status of a job whose last attempt ended returned is
  `"pending"`, that of a cancelled job `"cancelled"`.

Store authors upgrading from a release before cancellation: `JobsStoreSession` has a new required
operation, `cancelling`, so a session built without it fails validation. `JobFetchOutcome` has a new
member, `JobCancelled`, which `fetching` returns for a cancelled job and which a `match` over it has
to handle. `JobStatus` gained `"cancelled"`, which breaks a `match` or a mapping over the statuses
that was exhaustive. `claiming` must skip cancelled jobs and `releasing` must ignore them,
atomically with its own check. Identifiers returned by `recording` must be random and unguessable.

The runtime calls them through the methods of `JobsStoreSession`: `record(spawn)`, `claim(claim)`,
`release(release)`, `fetch(fetch)`, `cancel(cancel)` and `query(query)`.

```python
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from uuid import UUID

from haiway import Missing, Paginated
from haiway.context.jobs import (
    JobCancel,
    JobCancelled,
    JobClaim,
    JobError,
    JobFetch,
    JobPending,
    JobQuery,
    JobRelease,
    JobRequest,
    JobResult,
    JobsStore,
    JobsStoreSession,
    JobSpawn,
    JobSummary,
)


async def record(spawn: JobSpawn) -> UUID: ...


async def claim(claim: JobClaim) -> JobRequest | None: ...


async def release(release: JobRelease) -> None: ...


async def fetch(
    fetch: JobFetch,
) -> JobResult | JobError | JobCancelled | JobPending | Missing: ...


async def cancel(cancel: JobCancel) -> JobSummary | Missing: ...


async def query(query: JobQuery) -> Paginated[JobSummary]: ...


@asynccontextmanager
async def opening() -> AsyncGenerator[JobsStoreSession]:
    # open connections here, close them after the yield
    yield JobsStoreSession(
        recording=record,
        claiming=claim,
        releasing=release,
        fetching=fetch,
        cancelling=cancel,
        querying=query,
    )


store = JobsStore(opening=opening)
```

A `JobError` holds the `name` and `identifier` of the job and the `detail` of the failure, the
qualified name of the exception type, never its message, or `Missing`. A `JobRetry` holds the
`delay` in seconds and the `detail` of the failure being retried.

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
- A cancelled job is not interrupted while it runs: it runs until it returns, fails or reaches its
  time limit, and its result is discarded, see [Cancelling](#cancelling).
- The PostgreSQL store never deletes jobs, see [Postgres](../features/postgres.md#retention). The
  in-memory store keeps only the 256 jobs which settled last, and loses all of them with the
  process.
