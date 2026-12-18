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

from haiway import InMemoryJobsStore, JobException, JobMissingException, Jobs, State, ctx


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
                report = await job.wait()  # returns once the job is settled

        except TimeoutError:
            ctx.log_warning("Report not ready before the runtime closed")

        except JobMissingException:
            ctx.log_warning("Report removed by the store")

        except JobException as exception:
            ctx.log_error("Report failed: %s", exception)

        else:
            ctx.log_info("Report ready: %s", report.url)
```

`Jobs.scope(...)` returns an async context manager which yields `None`: write
`async with Jobs.scope(store=...):`, with no `as` target. Entering it opens the store and starts the
runtime, binding it for the body; leaving it closes the runtime, see [Closing](#closing). Inside the
block, `Jobs.spawn(...)`, `Jobs.handle(...)`, `Jobs.query(...)`, `Jobs.cancel(...)` and the schedule
calls `Jobs.schedule(...)`, `Jobs.unschedule(...)` and `Jobs.schedules(...)` work from any scope at
any depth, and from inside a job. `Jobs` is not part of the state of a context: the runtime binds it
through a context variable of its own, so `ctx.state(...)` and `ctx.updating(...)` neither carry nor
hide it. Outside a block they raise `JobsMissing`.

## Registering Jobs

`@Jobs.register` registers a coroutine function, bare with the defaults or as `@Jobs.register(...)`
with the settings below:

- `name` (default `None`) - the registered name, not empty, the `__name__` of the function when
  absent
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
seconds, exported by `haiway`), a `retry_delay` number which is not finite, at least 0 and at most
the same maximum, or a negative `retry_limit`, raises `ValueError` at registration.

### Names and the Registry

The registered name is `name`, or else the `__name__` of the function, read once when the decorator
is applied - never its qualified name or a module path. Renaming the function therefore changes the
name, and the stored jobs of the old one are claimed by no runtime of the new code until one
registers it. An explicit `name` keeps the identity stable across renames and moves.

Registration adds the job to a registry of the process, by its name. Registering a name again, or an
empty name, raises `ValueError`, so tests register jobs under unique names. A runtime reads the
registry each time it claims, so it runs every job registered in the process at that moment.
Processes sharing one store share the registered names: a job is run by any runtime which registers
its name.

## The Runtime

```python
Jobs.scope(
    *,
    store,                 # where jobs are recorded and claimed from
    concurrency_limit=2,   # how many jobs run at once, 0 to only spawn
    observability=None,    # prepares the backend recording each try, see Logging and Tracing
)
```

`concurrency_limit` has to be an `int` of at least 0: a negative number or a `bool` raises
`ValueError` before the store is opened.

Entering the block opens the store and starts claiming and running its pending jobs of the
registered names, up to `concurrency_limit` at once, the one which has been claimable the longest
first, see [Custom Stores](#custom-stores). A single claimer asks the store for one job at a time,
whenever fewer than `concurrency_limit` slots are taken, and starts the try at once. A slot is held
from the claim until the outcome of the try is stored, not only while the try runs: a release the
store fails is retried until the claim deadline and at least 5 seconds, and no claim is made
meanwhile. After an empty claim the claimer waits on the store until a job of the registered names
may be claimable, instead of polling it, whatever process spawned the job. A scheduled, delayed,
retried or deadline-expired job starts at its due time. A job spawned starts within milliseconds
with the notifications of the Postgres store, and as soon as the store notices it otherwise, see
[Custom Stores](#custom-stores). An idle worker reads the store again at least every 60 seconds as a
safety net. A claim which finds nothing or fails, and a wait which fails, is followed by the next
claim no sooner than 50 milliseconds after it, doubling the pause up to 2 seconds until a claim gets
a job: however often the store wakes it, the claimer never asks more often than that, while a claim
long after the last one is made at once. So a worker whose recent claims found nothing, such as one
losing jobs to other workers, may start a job spawned meanwhile up to 2 seconds late. A claim which
the store does not answer within the shortest time limit of the registered jobs, and at most 30
seconds, is given up, logged and asked again after a pause.

Jobs run in a context copied when the block is entered, and from nothing else. Enter
`ctx.scope(...)` with the state and disposables the jobs need around `Jobs.scope(...)`: state merged
later in its body never reaches a job.

`concurrency_limit=0` makes the runtime spawn only: it never claims. `Jobs.spawn`, `Jobs.handle`,
`Jobs.query`, `Jobs.cancel`, `Jobs.schedule` and `Job.result()` work as usual, and the jobs it
spawns and schedules run in other runtimes sharing the store - a web process spawning for worker
processes, see [Web and Worker Processes](#web-and-worker-processes). A spawn-only runtime on the
in-memory store runs nothing, since no other runtime shares that store.

Every other runtime runs the jobs registered in its process.

## Spawning

`await Jobs.spawn(job, argument)` takes the registered job and its argument, as `ctx.spawn` takes a
function and its arguments, and returns a `Job` handle. The argument is stored as its `to_json` text
before `spawn` returns, so the job is tied to no scope: the exit of the spawning scope neither waits
for it, cancels it, nor fails it. Nothing of the spawning scope reaches the job but its argument. A
`JobFunction` which is not the instance registered under its name - one made without `Jobs.register`
\- raises `ValueError`, and nothing is stored.

The store records the job through its own connections: a job spawned inside an application
transaction is stored at once, can start before that transaction commits and survives its rollback.
Spawn after the commit.

## The Job Handle

`Job` is the handle of a stored job, returned by `Jobs.spawn(...)` and `Jobs.handle(...)`. It owns
nothing: the job lives in the store of the runtime which created the handle, and abandoning a handle
never affects the job.

- `identifier` - the `UUID` of the job
- `name` - its registered name
- `await result()` - returns the result the store holds now, `Missing` while the job is pending, or
  raises the failure
- `await wait()` - waits through the store until the job is settled, then returns its result or
  raises its failure the same way
- `typed(job)` - the same handle, with the result type of the registered job given; it raises
  `TypeError` for a job registered under another name than the handle

`result()` never waits. It returns the `State` the job returned, and `Missing` while the job is
pending, and only then. A failed job raises a `JobException` instead: it carries the `name` and
`identifier` of the job and a `detail`, the qualified name of the exception type which failed it,
such as `"ValueError"`, never its message. The `detail` is `Missing` when there is none. A job which
the store does not hold any more - an evicted in-memory job, a deleted row, a handle of another
store - raises `JobMissingException`, with the `name` and `identifier` of the job.

To wait for a job, call `wait()` and bound it with `asyncio.timeout(...)`, as the example below
does: it has no limit of its own. It takes no arguments. It returns at once when the job is settled
already, and otherwise once the store sees it settled - how soon depends on the store, the Postgres
store wakes the wait within milliseconds with its notifications - and returns what `result()`
returns. Cancelling the wait never affects the job. `Jobs.cancel` makes the waiters raise
`JobCancelledException`. A job removed from the store while pending raises `JobMissingException`
within the 60 seconds after which the runtime reads the store again, and closing the `Jobs.scope`
ends the waits with `JobsMissing`. A job body which waits for another job holds its slot of
`concurrency_limit` meanwhile: when every slot of a runtime waits so, that runtime claims none of
the jobs waited for until time limits cut the waiting tries.

A finished job is decoded with the result class of the job registered under its name in this
process, and `result()` raises `RuntimeError` when no job is registered under its name. A stored
result which does not decode as that class raises `JobDecodeFailure`: its message names the job
identifier only, never the content, and the decoding error is its `__cause__`. The decoding skips
keys the class does not define, see
[Changing Argument and Result Classes](#changing-argument-and-result-classes).

```python
import asyncio
from uuid import UUID

from haiway import Job, JobException, JobMissingException, Jobs, Missing, State, ctx


async def report_of(identifier: UUID) -> State | None:
    job: Job[State] | Missing = await Jobs.handle(identifier)
    if job is Missing:
        return None  # the store holds no such job

    try:
        async with asyncio.timeout(30):
            return await job.wait()  # returns once the job is settled

    except TimeoutError:
        return None  # not settled yet, the job goes on

    except JobMissingException:
        return None  # the store removed the job meanwhile

    except JobException as exception:
        ctx.log_error("Job failed: %s", exception.detail)
        return None
```

`Jobs.handle(identifier)` returns the handle of a stored job whatever its status, `Missing` when the
store does not hold it. Its result is typed `State`: `job.typed(build_report)` narrows it to the
result of a registered job of the same name.

The identifier is a random `UUID`, but it is an identifier, not a credential: it appears in the
store and in the summaries listed. Code exposing jobs to remote callers has to check the access of
the caller itself. `Job.result()` raises `JobCancelledException`, with the `name` and `identifier`
of the job, for a cancelled job, see [Cancelling](#cancelling).

## Cancelling

`await Jobs.cancel(identifier)` records a cancel request in the job store and returns the
`JobSummary` of the job after the operation, `Missing` when the store does not hold it. It works
from any process sharing the store, and nothing polls the store for it. A job is settled once it
finished, failed or was cancelled. A cancelled job's `status` is `"cancelled"`, it is never claimed
again, and `Job.result()` raises `JobCancelledException`. Cancelling is idempotent: a job already
settled is returned unchanged - a cancelled one with its `cancelled` time where it was, a finished
or failed one with its outcome - and the status of the returned summary tells which happened.

The running attempt is not stopped. It runs to its end or its time limit. Its release ends its
attempt and changes nothing else, since the job is settled, so its result is discarded. A return
records nothing, see [Deadlines and Late Releases](#deadlines-and-late-releases). A job which wants
to stop early calls `await Jobs.cancel_requested()`, a checkpoint which fetches the current job from
the store once, with no caching, and is true when it was cancelled. It is true as well when the
store does not hold the job any more - an evicted in-memory job, a deleted row - since nothing will
take its result then. It asks the runtime which runs the job, whatever the body binds or enters
meanwhile. It works only inside a running job: elsewhere it raises `JobsMissing` outside of any
`Jobs.scope`, and `RuntimeError` inside a scope or binding but outside a job. It raises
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

## Periodic Jobs

`await Jobs.schedule(job, argument, key=..., period=..., delay=...)` runs a registered job again and
again: the first run is due `delay` seconds from now (0 by default), then one every `period`
seconds. The schedule is held by the job store under its `key`, and every run is an ordinary job. It
returns the `JobSchedule` stored: its `key`, `name`, `period`, `delay` and `occurrence`, the
identifier of the job which is its next or running run. `Jobs.unschedule(key)` removes a schedule
and returns it, `Missing` when the store does not hold the key.
`Jobs.schedules(*, keys=None, pagination)` lists the schedules ordered by key, a page at a time,
like `Jobs.query`: `None` does not filter, an empty collection matches nothing, a single `str`
instead of a collection raises `TypeError`, and the limit of a page is from 1 to 1000
(`MINIMUM_PAGE_LIMIT` to `MAXIMUM_PAGE_LIMIT`, exported by `haiway`). All three work wherever
`Jobs.spawn` does, and raise `JobsMissing` outside of it. `JobSchedule` is exported by `haiway`.

```python
from haiway import InMemoryJobsStore, Jobs, Pagination, State, ctx


class Cleanup(State):
    older_than_days: int


class Cleaned(State):
    removed: int


@Jobs.register(time_limit=300.0)
async def clean_up(request: Cleanup) -> Cleaned:
    ...  # remove what is older than the limit
    return Cleaned(removed=0)


async def main() -> None:
    async with ctx.scope("app"), Jobs.scope(store=InMemoryJobsStore()):
        schedule = await Jobs.schedule(
            clean_up,
            Cleanup(older_than_days=30),
            key="cleanup",
            period=3600.0,  # every hour, the first run in a minute
            delay=60.0,
        )
        ctx.log_info("Next run is the job %s", schedule.occurrence)

        page = await Jobs.schedules(pagination=Pagination.of(limit=50))
        for held in page.items:
            ctx.log_info("%s runs %s every %s s", held.key, held.name, held.period)

        await Jobs.unschedule("cleanup")
```

Limits: the `period` is from 1 second (`MINIMUM_SCHEDULE_PERIOD`) to 365 days (`MAXIMUM_TIME_LIMIT`)
and the `delay` from 0 to 365 days, both finite, and the `key` is not empty. The store raises
`ValueError` for anything else, and nothing is stored. As for `Jobs.spawn`, `Jobs.schedule` raises
`ValueError` for a function which is not the one registered under its name, `ValidationError` for an
argument the job refuses and `JobContentRejected` for one the store cannot hold, before anything is
stored. The argument is stored as JSON, as the argument of a job, see [Stores](#stores).

### Timing

The runs sit on a grid: the first at now plus `delay`, then one every `period` after it. A run
picked up late runs once, and the grid points missed meanwhile are skipped. A schedule has at most
one active run, so the points falling due while a run is pending or running, retries included, are
skipped too. The next run is the first grid point after the one which ended, so a run which was
retried delays the next one, and a run slower than the period does not pile up runs behind it. A run
which fails, retries used up, does not stop the schedule.

### Updating a Schedule

`Jobs.schedule(...)` with a key the store holds updates the schedule, from any process, and is safe
to call from many at once.

- An equal definition - the same job, argument, period and delay - changes nothing and does not move
  the timing.
- A changed `period` or `delay` restarts the timing: the first run is due `delay` seconds from now.
- A changed job or argument replaces the next run when it has not started, due at the same time as
  before. A run which started finishes with what it started with, and the runs after it use the new
  definition.

So the way to keep a schedule in step with the code is to call `Jobs.schedule(...)` from the
start-up of the application, in every replica: it is a no-op while the definition is the one stored,
and it installs the new one after a deploy. In a Starlette or FastAPI application that is a lifespan
of your own, see [Starlette](../features/starlette.md#scheduling-at-startup).

During a rolling deploy which changes a definition, the old and the new replicas replace each
other's definition at their start until the old ones are gone, and each flip cancels a next run
which has not started.

### Runs and Their Handling

The next run exists as soon as the schedule does: it is a pending job, `JobSchedule.occurrence`,
which `Jobs.query` lists with the `claimable` time it is due at. The `schedule` of its `JobSummary`
is the key of the schedule, `Missing` for a job spawned directly. Every run of a schedule carries
its key.

- `Jobs.cancel(...)` of the next run skips that one run, and the schedule continues with the next
  grid point. Cancelling a run which is running settles it at once and the next run is recorded
  then, while the cancelled try is not interrupted, see [Cancelling](#cancelling): its tail can
  overlap the next run.
- `Jobs.unschedule(key)` cancels the next run when it has not started. A run which started finishes,
  retries included, and nothing follows it.
- The runs have no origin: no scope spawned them, so no try is linked to the scope which scheduled,
  and each starts a trace of its own, see [Linked Scopes](#linked-scopes).
- A schedule of a job which no process registers keeps waiting, as the jobs of an unregistered name
  do, until a process registers it or the schedule is removed with `Jobs.unschedule(key)`.
- A run whose stored argument no longer decodes with the argument class fails, and so does each run
  after it, until the job is scheduled again with a valid argument, see
  [Changing Argument and Result Classes](#changing-argument-and-result-classes).
- After a crash of the worker, or a runtime which stopped without releasing it, a run stays claimed
  until its deadline, the `time_limit` of the job, 3600 seconds by default, and the schedule resumes
  after that. Give a scheduled job a `time_limit` in proportion to its period.

With a database store any process can schedule, whether or not it runs jobs: a web process with
`concurrency_limit=0` schedules, and the workers sharing the store run the jobs, see
[Web and Worker Processes](#web-and-worker-processes).

A schedule does not cover cron expressions or time zones: it is a fixed interval and a first delay.

A schedule is kept by a chain of jobs, each settled run recording the next. A run settled without
recording the next one - only possible by changing the database directly - stops the schedule until
the next call of `Jobs.schedule(...)` for its key, which repairs it whether the definition is the
same or changed: the store records the next run in the same step, on the grid as if the run had
settled at the time of the call (at the time of the call plus the delay when the period or the delay
changed), and the settled run is left as it is. Scheduling at the start-up of each replica therefore
repairs such a schedule at the next start. Until then the schedule does not run, and its settled run
is still referenced by it, so its row cannot be deleted, see
[Postgres](../features/postgres.md#retention).

## Binding the Runtime

The runtime of `Jobs.scope(...)` is bound to the context the scope runs in. The Starlette and
FastAPI integration already binds it around every request, see
[Starlette](../features/starlette.md#jobs) and [FastAPI](../features/fastapi.md). `Jobs.binding()`
is for servers and tasks outside that integration - the lowlevel handlers of an MCP server, a stdio
loop - which run outside of the context of the scope. It returns a `JobsBinding` of the open
runtime, an opaque object used as a synchronous context manager: inside `with binding:` the runtime
is bound to the current context and `Jobs.spawn`, `Jobs.handle`, `Jobs.query`, `Jobs.cancel` and the
schedule calls work. It can be entered any number of times, nested and by many tasks at once, each
use restores what it replaced. Entering it once the scope which made it began to exit raises
`JobsMissing`. A use entered before keeps working until the shutdown completes, and the jobs
operations refuse the closed runtime after it. Exit it in the context it was entered in, or it
raises `RuntimeError`.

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

A job has one of five statuses, derived from its attempts and its `claimable` time, one attempt
being one claim of the job:

- `"pending"` - recorded and not claimed yet, given back to be retried or given back at the shutdown
  of a runtime, or claimed with a deadline which passed
- `"claimed"` - the last attempt has no end and its deadline has not passed
- `"finished"` - a result of the job was released and settled it: an attempt of a settled job ended
  as finished
- `"failed"` - a failure of the last attempt settled the job: no attempt of the settled job ended as
  finished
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

- A `JobSummary` holds `name`, `identifier`, `attempts`, `created`, `claimable`, `cancelled`
  (`Missing` unless cancelled) and the derived `status`, never the argument or the result.
  `claimable` is the time from which the job can be claimed, `Missing` once the job is settled: its
  creation time for a new job, the deadline of the last claim while it is claimed, the time of the
  retry after a retry, the time it was given back after a return. Its derived `updated` is the time
  of the last change of state by the clock of the store: the `cancelled` time of a cancelled job,
  the end of the first attempt which finished a finished job, the end of the last attempt of a
  failed one. For a job which is not settled it is the end of the last attempt, its deadline when it
  has no end and the deadline passed by the local clock, or its start, and `created` for a job
  without attempts. Each `JobAttempt` is a claim, identified by its `runner`, with its `started` and
  `end`: `Missing` while it runs and when no release of it was recorded, otherwise a
  `JobAttemptFinished`, `JobAttemptFailed`, `JobAttemptRetried` or `JobAttemptReturned`, the failed
  and retried ones with the `detail` of the failure. An attempt holds no deadline of its own: it is
  the `claimable` time of a job while its last attempt has no end. The times are the clock of the
  store. `JobAttempt` and the types of its ends are exported by `haiway`.
- `identifiers`, `names` and `statuses` keep the jobs matching any of the given values; several
  given, all of them have to match. `None` does not filter and an empty collection matches nothing.
  A single `str` instead of a collection raises `TypeError`.
- The limit of a page is from 1 (`MINIMUM_PAGE_LIMIT`) to 1000 (`MAXIMUM_PAGE_LIMIT`). A limit
  outside it, or a token the store did not make, raises `ValueError`. Tokens are opaque; the
  pagination of a page holds a token only for a full page.

## Execution

Each claim of a job is one try. A claimed job runs in a `ctx.scope` of its own, named after the job,
which logs its exception like any scope and joins the tasks the job spawned when the body ends.

- **Result.** The job has to return an instance of its result class. Anything else fails the job
  with a `TypeError`.
- **Time limit.** A try gets the deadline `time_limit` after the claim, by the clock of the store,
  and the runtime cancels it once `time_limit` passed. A try past its limit fails with
  `TimeoutError`, also when the body turned the cancellation into another exception. A body which
  ignores the cancellation and returns a result past its limit has the result released as the
  result, see [Deadlines and Late Releases](#deadlines-and-late-releases).
- **Retries.** With `retry_limit` above 0, a failed try which `retry_catching` accepts gives the job
  back to the store instead of failing it, and any runtime sharing the store may claim it again once
  `retry_delay` passed - counted by the clock of the store. `retry_delay` is a number of seconds, or
  a callable receiving the number of the retry, `1` for the first, and the exception, and returning
  seconds. A delay which is negative, not finite or above 365 days (`MAXIMUM_TIME_LIMIT`) returned
  by a callable fails the job with the `detail` `"ValueError"`, and a callable which raises fails it
  with the type of that exception as its `detail`. A try past its time limit is decided with a
  `TimeoutError`. A time-out does not wait for `retry_delay`: the job is claimable again at the
  deadline of its claim, and the report of the try cancelled by its time limit reaches the store
  after that deadline, where it is recorded as late, see
  [Deadlines and Late Releases](#deadlines-and-late-releases). Every try is a claim of its own, in a
  context copied the same way.
- **Never retried.** An argument which fails to decode or is refused by its validators or verifiers
  at execution, a cancellation and any failure which is not an `Exception` fail the job at once,
  except `SystemExit` and `KeyboardInterrupt`, which count as a failed try, retried at once while
  the job has tries left, and stop the runtime, see [Closing](#closing). A refused argument is
  recorded with the exception type only.
- **Rejected content.** A result which the store cannot hold, see [Stores](#stores), fails the job
  with the `detail` `"JobContentRejected"`, and it is not run again.
- **Tries.** `JobRequest.attempt` counts the tries of the job, this claim included, `1` for the
  first. A claim which passed its deadline counts as a try which timed out: a runtime which crashed,
  a release the store failed, or a claim the store made while the runtime had given up waiting for
  its answer. A try cut by the shutdown of a runtime which ends without a result before its deadline
  does not, while one which ends without a result past its deadline counts as a try which timed out,
  the same as one cancelled by its time limit. A job claimed once its tries are used up fails with
  `TimeoutError` at once, without running. With the default `retry_limit=0` a job whose claim was
  lost is therefore failed, not run again.

### Deadlines and Late Releases

Every attempt has one deadline: the time of the claim plus the `time_limit` of its name, by the
clock of the store. Until it passes the job is claimed and the store hands it to no one else. Past
it the attempt counts as a try which timed out and the job is claimable again, whether or not that
attempt still runs. A release which arrives after the deadline, or once a newer claim was made, is
late. It is recorded rather than dropped, and only a result can settle the job:

- a late result finishes a job which is still pending, a retry waiting for its time included - the
  retry is cancelled. A newer attempt still running is not stopped, and its release finds the job
  settled
- a late failure or retry is recorded on its attempt as failed, with its `detail`, and nothing else
  changes: the job is not failed and a retry is not scheduled
- a late return records nothing, and the claim stays counted as a try
- a late result of a job which already failed records nothing - the status of a settled job is
  derived from its attempts, finished when any of them ended as finished, so recording it would list
  a failed job as finished
- a release for a cancelled job ends its attempt only, see [Cancelling](#cancelling): a result ends
  it as finished, a failure or a retry as failed, and a return records nothing
- a repeated release of an attempt which ended is ignored

Execution is therefore at-least-once. A job can run more than once when

- a try ignores its cancellation, or blocks the event loop, past its deadline: the job is claimable
  again and this or another runtime may claim it - the only case in which two tries run at the same
  time
- a runtime crashes in the middle of a try and the job is claimed again after the deadline, so the
  side effects of the first try repeat
- a runtime stops in the middle of a try: the try is cancelled and the job is given back to be
  claimed again, so whatever the cut try already did repeats
- the release of a try is lost - the store failed it - and the job is claimed again after the
  deadline
- a result reaches the store after the deadline and the job was claimed again meanwhile: the first
  result to arrive finishes the job, and both tries did their side effects

Each of them but the shutdown needs a try left: with the default `retry_limit=0` a lost claim fails
the job instead. A try cut by the shutdown of a runtime which ends without a result before the
deadline of its claim is given back and not counted as a try. One which ends without a result past
that deadline is released as a failed try which timed out instead, and a return which still reaches
the store late records nothing and the claim stays counted. A try which returns a result finishes
the job, at the shutdown as well. Write job bodies to be idempotent.

A release is made by the runner of its claim only, since every claim gets a runner identifier of its
own: a release of another runner, or of a job the store does not hold, is ignored.

## Closing

Leaving the block closes the runtime:

1. The binding is reset, so `Jobs.spawn`, `Jobs.handle`, `Jobs.query`, `Jobs.cancel` and the
   schedule calls raise `JobsMissing` in the code which entered the block. Entering a `JobsBinding`
   of the runtime raises `JobsMissing` from here on. The running jobs and the bindings entered
   before keep using the runtime until the shutdown completes, and the jobs operations refuse it
   after that.
1. Claiming stops and the running tries are cancelled at once. A try which ends without a result
   before the deadline of its claim is given back to the store with a return: its attempt ends as
   returned, the claim is not counted as a try, and any runtime sharing the store can claim the job
   at once. A try which ends without a result past the deadline - its body cleaned up for longer
   than the time left, or ignored the cancellation of its time limit - is released as a failed try
   with the `detail` `"TimeoutError"` instead, the same as a try cancelled by its time limit, and
   retried while the job has tries left. A try whose body ignores the cancellation and returns a
   result, before or after the deadline, finishes the job like a late result while the runtime is
   open, so it is not run again. A return which reaches the store after the deadline of the claim is
   late: it records nothing and the claim stays counted as a try.
1. The shutdown waits for the running tries without a bound: a job which ignores its cancellation
   holds up the exit until it ends.
1. Then it waits up to 5 seconds for the claims and releases in flight - a claim in flight hands out
   a job which is given back the same way. What is still in flight after that is abandoned: it is
   cancelled and given at most 1 second more to end, and what still runs then is left running and
   logged. Once the store ends its calls, an abandoned claim or release neither retries nor gives a
   job back. Its job stays claimed until its deadline passes and counts as a try then, as after a
   crash.
1. The store is closed.

A job whose try the shutdown cuts and which ends without a result before its deadline is not failed:
it stays pending, and another runtime - a replacement process of a deploy - runs it again from the
start. Pending jobs which were never claimed stay in the store for the next runtime. A second
cancellation of the task leaving the block does not cut the shutdown short: it runs to its end, and
the cancellation is raised after it.

A `SystemExit` or `KeyboardInterrupt` stops the runtime when it is raised by a job body, by its
`retry_delay` or `retry_catching`, or by anything the runtime runs for the try - decoding the
argument, its validators and verifiers, encoding the result. Its own try counts as failed, with the
name of the exit type as its `detail`: the job is retried at once while it has tries left and fails
otherwise, so a job which always raises it stops as many runtimes as it has tries. Claiming stops
and the other running tries are cancelled and given back at once, and the exit is raised out of
`Jobs.scope` once the shutdown completes, in place of the cancellation of the task which entered the
block. The same exit raised by a task which the job spawned reaches the event loop of asyncio
instead. A job which cancels its own task fails the job at once, never retried, like any
cancellation.

No other failure stops a runtime. An exception of any other type fails the try which raised it. A
claim which the store fails is logged with the type of the exception, and claiming goes on after a
while: the first failure of a run of them at the error level, the ones after it at the debug level,
and the first claim the store answers after them at the info level, with their number. A store which
raises `CancelledError` from a claim or a release breaches its contract: it is logged and treated as
any other failure. A release is retried with a growing delay until the deadline of its claim, and
for at least 5 seconds: the first failure and giving up are logged, the failures between them at the
debug level. A job whose release was never stored stays claimed until its deadline passes and counts
as a try then.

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
`migrate_postgres_jobs`. Scheduling works from a process which only spawns as well: it stores the
schedule, and the workers sharing the store run its jobs, see [Periodic Jobs](#periodic-jobs).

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
a couple of connections: each running job releases through the pool, and claims and the reads of
`result()` and `wait()` share it. A store waking by notifications holds one more connection of the
pool for listening, see [Postgres](../features/postgres.md#waiting-and-notifications). A web process
needs enough for its concurrent spawns and reads.

Leaving `Jobs.scope(...)` on a signal cancels the running jobs at once and gives them back to the
store, so the workers which replace the process run them again, see [Closing](#closing). The exit
waits for the running jobs to end without a bound: a job which ignores its cancellation holds it up.
With the Postgres store, closing the pool can hold the exit up as well, by `close_timeout` at most
(30 seconds by default), see [Postgres](../features/postgres.md).

## Starlette and FastAPI

`ServerContext(jobs_store=..., jobs_concurrency_limit=2)` of `haiway.starlette` and `haiway.fastapi`
runs the runtime in the lifespan, after the disposables are prepared, and closes it before they are
released; `jobs_concurrency_limit=0` makes it spawn only. The presets of the context are applied
around the runtime, so a preset named after a job prepares the scope of each of its tries - a try
runs in `ctx.scope(...)` named after the job. Routes call `Jobs.spawn(...)`, `Jobs.handle(...)`,
`Jobs.query(...)`, `Jobs.cancel(...)`, `Jobs.schedule(...)`, `Jobs.unschedule(...)` and
`Jobs.schedules(...)`, see [Starlette](../features/starlette.md#jobs) and
[FastAPI](../features/fastapi.md).

## Stores

A job store holds the jobs and hands them to runtimes. Arguments and results are kept as the JSON
text the runtime gives them and are never decoded by a store. `InMemoryJobsStore` and
`PostgresJobStore` keep the same contract.

Arguments and results are stored as they are, `Sensitive` values included: the marker redacts the
renderings of a `State` (`str`, `repr`, `format_str`), not its JSON, which is what the store keeps.
Pass references to secrets - identifiers or keys of a secret store - rather than the secrets
themselves.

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
hold it any more: `Jobs.handle` returns `Missing` and `Job.result()` raises `JobMissingException`.
Nothing depends on handles or garbage collection. Pagination tokens survive the removal of the job
they name. It holds any content, and never raises `JobContentRejected`.

The store is not synchronised: it keeps plain dictionaries and relies on none of its operations
being interrupted, which holds on a single event loop. Use it from one event loop of one process
only, not from several loops or threads.

### PostgreSQL Store

`PostgresJobStore(pool)` keeps jobs in PostgreSQL, see
[Postgres](../features/postgres.md#job-store). It never removes a job. Install its schema with
`await migrate_postgres_jobs(pool, timeout=300.0)`. Both come from `haiway.postgres`.

### Custom Stores

A custom store is a `JobsStore(opening=...)`, typed by `JobsStoreOpening`: `opening` returns an
async context manager yielding a `JobsStoreSession`, opened by `Jobs.scope(...)` for as long as the
scope lasts. The types of this interface are for store authors and are imported from
`haiway.context.jobs`: `JobsStore`, `JobsStoreOpening`, `JobsStoreSession`, the protocols
`JobRecording`, `JobClaiming`, `JobClaimAwaiting`, `JobReleasing`, `JobFetching`,
`JobOutcomeAwaiting`, `JobCancelling`, `JobQuerying`, `JobScheduling`, `JobUnscheduling` and
`JobSchedulesQuerying`, the records `JobSpawn`, `JobClaim`, `JobClaimWait`, `JobRelease`,
`JobFetch`, `JobOutcomeWait`, `JobCancel`, `JobQuery`, `JobSchedulePut`, `JobScheduleDrop` and
`JobSchedulesQuery`, the release outcomes `JobFinish`, `JobFail`, `JobRetry` and `JobReturn`
(`JobReleaseOutcome` is their union), the answers `JobRequest`, `JobResult`, `JobError`,
`JobCancelled`, `JobPending`, `JobSettledOutcome`, `JobSummary` and `JobSchedule`, and `JobStatus`.
`haiway` exports `JobAttempt`, `JobAttemptEnd`, `JobAttemptFinished`, `JobAttemptFailed`,
`JobAttemptRetried`, `JobAttemptReturned`, `JobCancelledException`, `JobContentRejected`,
`JobMissingException`, `JobsBinding`, `JobSchedule`, `JobStatus` and `JobSummary`.

An author constructs the session from eleven functions, each typed by a protocol and taking one
record. Records can gain fields with defaults in later versions, so a store reads the fields it
knows and accepts the ones it does not. Every time a store records or compares is its own clock:

- `recording=` (`JobRecording`) takes a `JobSpawn` - the `name`, the `argument` and the `origin` of
  a new job, an `ObservabilityLink` or `Missing` - stores it pending and returns its identifier. The
  store keeps the origin and hands it out as the `origin` of the `JobRequest` of every claim. It
  raises `JobContentRejected` when it cannot hold the argument.
- `claiming=` (`JobClaiming`) takes a `JobClaim` - the `runner` identifier and `limits`, a mapping
  of the names the runtime runs to their time limit in seconds. It returns the pending job of any of
  those names which has been claimable the longest as a `JobRequest`, the smallest identifier among
  equal times, or `None` when there is none, without waiting. An empty mapping matches nothing. A
  pending job is claimable from one time, the `claimable` of its summary: its creation time until
  its first claim, then the deadline of each claim - the time limit of its name added to the time of
  the claim - unless a release before that deadline gives the job back, when it is the time of its
  retry after a `JobRetry` and the time of the release after a `JobReturn`. A settled job has none.
  The claim is appended to the attempts of the job and sets its claimable time to its deadline, and
  the request carries the number of tries, this claim included, `1` for the first: claims which
  ended returned before their deadline are not counted. A claim past its deadline counts as a try
  which timed out. It raises `ValueError` for a limit which is not finite, above 0 and at most
  `MAXIMUM_TIME_LIMIT`.
- `claim_awaiting=` (`JobClaimAwaiting`) takes a `JobClaimWait` with the `names` and returns once a
  pending job of any of them may be claimable: at once when one is claimable now, otherwise once the
  earliest claimable time among those jobs passes, also when a change made meanwhile - a recording,
  a retry, a return, a schedule - moves it earlier. It may return early, and a claim after it may
  find nothing. A store may notice a change made through another session late, by a bound it
  documents. An empty set matches nothing. It hands out nothing and changes nothing, so it can be
  cancelled at any point. The runtime bounds each wait by 60 seconds and claims after it.
- `releasing=` (`JobReleasing`) takes a `JobRelease` - the `runner`, the `identifier` and the
  `outcome` - and ends the claim of the job made by the runner. It is ignored when that claim ended
  already, the runner made none, or the store does not hold the job. Released before its deadline,
  as the last claim of a pending job, the outcome applies: a `JobFinish` fixes the job as finished
  with its `content`, a `JobFail` as failed with its `detail`, a `JobRetry` ends the attempt as
  retried and makes the job claimable from its delay added to the time of the release, and a
  `JobReturn` ends the attempt as returned, makes the job claimable at once and the attempt is not
  counted as a try. Any other release is late - after the deadline, of an attempt which is not the
  last, or for a settled job, one already finished by a late result included - and ends its attempt
  only, except that a `JobFinish` also finishes the job while it is pending: a newer claim still
  running is not stopped. A late `JobFinish` ends the attempt as finished unless the job failed,
  when nothing is recorded, a late `JobFail` or `JobRetry` ends it as failed with its `detail`,
  without a retry, and a late `JobReturn` records nothing. It raises `JobContentRejected` when it
  cannot hold the content of a `JobFinish`, and `ValueError` for a retry delay which is not finite,
  at least 0 and at most `MAXIMUM_TIME_LIMIT`.
- `fetching=` (`JobFetching`) takes a `JobFetch` with the `identifier` and returns the `JobResult`
  of a finished job, the `JobError` of a failed one, the `JobCancelled` of a cancelled one, a
  `JobPending` while the job is held and not settled, and `Missing` only when the store does not
  hold it.
- `outcome_awaiting=` (`JobOutcomeAwaiting`) takes a `JobOutcomeWait` with the `identifier` and
  returns the outcome of the job once it is settled, as `fetching` does but never `JobPending`: at
  once when it is settled already, `Missing` when the store does not hold it. The store subscribes
  to the settling of the job before it reads it, so a job settled between the read and the wait is
  not missed. It changes nothing and can be cancelled at any point, which never affects the job. The
  runtime bounds each wait by 60 seconds and waits again, so a store may miss a job removed while
  pending for as long.

A wait still in progress when its session closes - `claim_awaiting` or `outcome_awaiting` - ends at
once by raising, as does one made after.

- `cancelling=` (`JobCancelling`) takes a `JobCancel` with the `identifier`, cancels a job which is
  not settled - recording the time by its own clock, in one atomic step with that check - and
  returns the `JobSummary` of the job after the operation, `Missing` when it does not hold the job.
  A cancelled job is settled: never claimed again, the releases of its claims end their attempts
  only, a return records nothing. A job already settled is left unchanged, the time of an earlier
  cancellation included.
- `querying=` (`JobQuerying`) takes a `JobQuery` and lists the jobs matching every given filter -
  `identifiers`, `names`, `statuses` - as a `Paginated[JobSummary]`, oldest first. `None` does not
  filter, an empty set matches nothing. Tokens are made by the store and opaque to callers. It
  raises `ValueError` for a token it did not make or a limit it does not accept, and the runtime
  passes that on to the caller. The statuses filtered are the ones `JobSummary.status` derives, by
  the clock of the store.
- `scheduling=` (`JobScheduling`) takes a `JobSchedulePut` - the `key`, the `name`, the `argument`
  as JSON text, the `period` and the `delay` - stores the schedule and returns the `JobSchedule`.
  For a new key it records the first occurrence: a pending job of that name and argument, with the
  key as its `schedule` and no origin, claimable from the delay added to the time of the operation.
  For a key it holds with an equal definition it changes nothing while the current occurrence is not
  settled; when it is settled - the chain broke - it records a new occurrence at the next grid
  point. For a changed one it stores the new definition: an occurrence without attempts is replaced
  by a new pending job, due at the same time when the period and the delay are unchanged and
  otherwise from the delay added to the time of the operation, and the old one is cancelled without
  a successor; an occurrence with an attempt runs to its end with what it started with, and when the
  period or the delay changed its successor starts the new grid. It raises `ValueError` for an empty
  key, a period outside 1 second to `MAXIMUM_TIME_LIMIT` or a delay outside 0 to
  `MAXIMUM_TIME_LIMIT`, and `JobContentRejected` when it cannot hold the argument.
- `unscheduling=` (`JobUnscheduling`) takes a `JobScheduleDrop` with the `key`, removes the schedule
  and returns it, `Missing` when it does not hold the key. It cancels the occurrence when it has no
  attempt; one with an attempt runs to its end, retries included, keeps its `schedule` and has no
  successor.
- `schedules_querying=` (`JobSchedulesQuerying`) takes a `JobSchedulesQuery` - `keys` and the
  `pagination` - and lists the schedules matching every given filter ordered by key, by code point,
  as a `Paginated[JobSchedule]`. `None` does not filter, an empty set matches nothing. It raises
  `ValueError` for a token it did not make or a limit outside 1 to 1000.

A schedule is a chain of jobs, and the store keeps the chain: a schedule always has one occurrence,
the job which is its next or running run, never settled. Every step which settles the current
occurrence - a release which finishes or fails it, a late `JobFinish` which finishes it, and a
cancellation - records its successor atomically with the settling, from the definition the schedule
holds then: a pending job of its name and argument, which becomes the occurrence, claimable from the
first point of the grid after the time of the step. The points which passed while the occurrence was
pending or running, retries included, are skipped. A `JobRetry` and a `JobReturn` settle nothing and
record no successor, and settling a job which is not the current occurrence of a schedule records
none.

Store authors upgrading from a release before cancellation: `JobsStoreSession` has a new required
operation, `cancelling`, so a session built without it fails validation. `JobFetchOutcome` has a new
member, `JobCancelled`, which `fetching` returns for a cancelled job and which a `match` over it has
to handle. `JobStatus` gained `"cancelled"`, which breaks a `match` or a mapping over the statuses
that was exhaustive. `claiming` must skip cancelled jobs and `releasing` must end only the attempts
of a cancelled job, atomically with its own check.

Store authors upgrading from a release with jobs before this version (0.70.x): `JobSummary` has a
new required field, `claimable`, the time from which a pending job can be claimed, `Missing` for a
settled job. `JobAttempt.deadline` and `JobAttemptRetried.retry` are removed, the deadline of a
claim and the time of a retry are `claimable` now. Late releases are recorded instead of ignored: a
release after the deadline, of an attempt which is not the last, or for a settled job ends its
attempt, a result also finishes a pending job, a failure or a retry is recorded as failed, a return
records nothing, and nothing is recorded for a result of a failed job, see
[Deadlines and Late Releases](#deadlines-and-late-releases). A store has to keep that last rule:
`JobSummary.status` lists a settled job as finished when any of its attempts ended as finished, so
an attempt of a failed job ended as finished would list it as finished while `fetch` reports it
failed. A release for a settled or cancelled job ends its attempt only. `claiming` hands out the job
claimable the longest first, by `claimable` and then by identifier.

The runtime calls them through the methods of `JobsStoreSession`: `record(spawn)`, `claim(claim)`,
`await_claimable(wait)`, `release(release)`, `fetch(fetch)`, `await_outcome(wait)`,
`cancel(cancel)`, `query(query)`, `schedule(put)`, `unschedule(drop)` and `schedules(query)`.

```python
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from uuid import UUID

from haiway import Missing, Paginated
from haiway.context.jobs import (
    JobCancel,
    JobCancelled,
    JobClaim,
    JobClaimWait,
    JobError,
    JobFetch,
    JobOutcomeWait,
    JobPending,
    JobQuery,
    JobRelease,
    JobRequest,
    JobResult,
    JobSchedule,
    JobScheduleDrop,
    JobSchedulePut,
    JobSchedulesQuery,
    JobSettledOutcome,
    JobsStore,
    JobsStoreSession,
    JobSpawn,
    JobSummary,
)


async def record(spawn: JobSpawn) -> UUID: ...


async def claim(claim: JobClaim) -> JobRequest | None: ...


async def await_claimable(wait: JobClaimWait) -> None: ...


async def release(release: JobRelease) -> None: ...


async def fetch(
    fetch: JobFetch,
) -> JobResult | JobError | JobCancelled | JobPending | Missing: ...


async def await_outcome(wait: JobOutcomeWait) -> JobSettledOutcome: ...


async def cancel(cancel: JobCancel) -> JobSummary | Missing: ...


async def query(query: JobQuery) -> Paginated[JobSummary]: ...


async def schedule(put: JobSchedulePut) -> JobSchedule: ...


async def unschedule(drop: JobScheduleDrop) -> JobSchedule | Missing: ...


async def schedules(query: JobSchedulesQuery) -> Paginated[JobSchedule]: ...


@asynccontextmanager
async def opening() -> AsyncGenerator[JobsStoreSession]:
    # open connections here, close them after the yield
    yield JobsStoreSession(
        recording=record,
        claiming=claim,
        claim_awaiting=await_claimable,
        releasing=release,
        fetching=fetch,
        outcome_awaiting=await_outcome,
        cancelling=cancel,
        querying=query,
        scheduling=schedule,
        unscheduling=unschedule,
        schedules_querying=schedules,
    )


store = JobsStore(opening=opening)
```

Store authors upgrading from a release before periodic jobs: `JobsStoreSession` has three new
required operations, `scheduling`, `unscheduling` and `schedules_querying`, so a session built
without them fails validation, and `JobSummary` has a new field, `schedule`, with a default, the key
of the schedule which recorded the job. `JobSpawn` and `JobRecording` are unchanged: only a schedule
records a job with a `schedule`.

Store authors upgrading from a release before store waits: `JobsStoreSession` has two new required
operations, `claim_awaiting` and `outcome_awaiting`, so a session built without them fails
validation. A store can implement both by sleeping and re-reading: `claim_awaiting` sleeps until the
earliest claimable time it reads, bounded by a delay it chooses, and `outcome_awaiting` re-reads the
job until it is settled.

A `JobError` holds the `name` and `identifier` of the job and the `detail` of the failure, the
qualified name of the exception type, never its message, or `Missing`. A `JobRetry` holds the
`delay` in seconds and the `detail` of the failure being retried.

## Logging and Tracing

The scope of each try logs what the job raised like any `ctx.scope`, with its message and traceback,
through the observability of its context. `Jobs.spawn(...)` inside a scope records a link to that
scope as the origin of the job, none when called outside any scope, and each try runs in a new trace
linked to the spawning scope, see [Linked Scopes](#linked-scopes). No argument or result goes into a
link or a log record. Each try records the identifier of the job as its `job.id` attribute. The
records of the runtime itself - a failed claim or release, a failed settling of a job - carry the
type of the exception only, never an argument, a result or an exception message.

A try records through the backend of the context `Jobs.scope(...)` was entered in, or through
logging named after the job when there is none. `observability=` takes a `JobObservabilityPreparing`
from `haiway`, a callable without arguments which answers with an `Observability`. The runtime calls
it once for each try, retries included, in the context of the try and right before its scope is
entered, and the scope records through the backend it returns - the backend of the application
rather than a logger named after the job. An exception it raises is logged with its type and fails
the try like one the job raises, retried by the same policy:

```python
from haiway import InMemoryJobsStore, Jobs, Observability, ctx
from haiway.opentelemetry import OpenTelemetry


def prepare_observability() -> Observability:
    return OpenTelemetry.observability(traceparent=None, tracestate=None)


async with ctx.scope("app"), Jobs.scope(
    store=InMemoryJobsStore(),
    observability=prepare_observability,
):
    await Jobs.spawn(build_report, ReportRequest(month="2026-11"))
```

`OpenTelemetry.observability` raises until `OpenTelemetry.configure` or
`OpenTelemetry.autoconfigure` has been called (see
[OpenTelemetry Integration](../features/opentelemetry.md#2-configuration)) - a try reaching the
preparer before that fails like any other.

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
  when one ignores its cancellation, or blocks the event loop, past its deadline while this or
  another runtime claims the job.
- A schedule runs its job on a fixed interval after a first delay: no cron expressions, no time
  zones. After a crash of the worker its next run waits for the deadline of the run, and cancelling
  a run which is running can overlap the next one, see [Periodic Jobs](#periodic-jobs).
- A cancelled job is not interrupted while it runs: it runs until it returns, fails or reaches its
  time limit, and its result is discarded, see [Cancelling](#cancelling).
- The PostgreSQL store never deletes jobs, see [Postgres](../features/postgres.md#retention). The
  in-memory store keeps only the 256 jobs which settled last, and loses all of them with the
  process.
