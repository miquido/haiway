# Managed Tasks

`ctx.spawn(...)` ties a task to the scope it was spawned in: the scope waits for it, and cancelling
the scope cancels it. Work which has to outlive the scope needs another owner. Managed tasks are
that owner. A managed task is a registered coroutine function with one `State` argument, stored in a
task store and run by a runtime you enter with `async with ManagedTasks.scope(...)`. It has its own
identifier, status and outcome, retries, a time limit, and - with a database store - it survives a
restart of the process and can be run by any process sharing the database.

## When to Use Managed Tasks

| need                                                      | use                                  |
| --------------------------------------------------------- | ------------------------------------ |
| work belonging to the current scope, joined when it exits | `ctx.spawn(...)`                     |
| fan-out within a scope                                    | `concurrently`, `gather` and friends |
| work which outlives the spawning scope                    | managed tasks                        |
| work which survives a restart, or is picked up elsewhere  | managed tasks with a database store  |
| work to retry, time-limit, cancel or inspect by id        | managed tasks                        |

Haiway has no detached spawn: fire-and-forget work which is not a managed task runs in loop tasks
the caller owns. See [Concurrent Processing](concurrent.md) for the scope-bound tools.

## Quick Start

```python
from haiway import (
    InMemoryTaskStore,
    ManagedTasks,
    State,
    TaskCancelled,
    TaskError,
    ctx,
    managed_task,
)


class ReportRequest(State):
    month: str


class Report(State):
    url: str


@managed_task
async def build_report(request: ReportRequest) -> Report:
    ctx.log_info("Building the report of %s", request.month)
    return Report(url=f"https://example.com/reports/{request.month}.pdf")


async def main() -> None:
    async with ctx.scope("app"):
        async with ManagedTasks.scope(store=InMemoryTaskStore(tasks=(build_report,))):
            task = await ManagedTasks.spawn(build_report, ReportRequest(month="2026-11"))
            result = await task.outcome()
            match result.content:
                case Report(url=url):
                    ctx.log_info("Report ready: %s", url)

                case TaskCancelled():
                    ctx.log_info("Report cancelled")

                case TaskError() as error:
                    ctx.log_error("Report failed: %s", error)
```

`ManagedTasks.scope(...)` returns an async context manager. Entering it opens the runtime and binds
it for the body; leaving it closes the runtime, see [Closing](#closing). Inside the block,
`ManagedTasks.spawn(...)`, `ManagedTasks.task(...)` and `ManagedTasks.tasks(...)` work from any
scope at any depth, and from inside a task. `ManagedTasks` is not part of the state of a context:
the runtime binds it through a context variable of its own, so `ctx.state(...)` and
`ctx.updating(...)` neither carry nor hide it. Outside a block they raise `ManagedTasksMissing`, and
once the runtime is closing `spawn` raises `RuntimeError`.

## Registering Tasks

`@managed_task` registers a coroutine function, bare with the defaults or as `@managed_task(...)`
with the settings below. The function takes exactly one positional parameter without a default,
annotated with a `State` class, and returns a `State` class or `None`. The argument and the result
are stored as JSON, so they have to survive `to_json` and `from_json`. The argument is the only data
a task receives from the code which spawned it. Keys of a stored argument that the class no longer
defines are skipped when it is decoded.

```python
from haiway import State, managed_task


class CleanupRequest(State):
    older_than_days: int


@managed_task(name="maintenance.cleanup")
async def cleanup(request: CleanupRequest) -> None: ...
```

`ManagedTasks.spawn(task, argument)` takes the registered task and its argument, as `ctx.spawn`
takes a function and its arguments. It validates the argument and encodes it before anything is
stored: an argument of another class raises `TypeError`, an argument which cannot be encoded raises
`ValueError`. A string holding `U+0000` or a lone surrogate (`U+D800` to `U+DFFF` without its pair)
is rejected by every store: a spawn with such an argument raises `ValueError`, and a result holding
one fails the attempt with a `ValueError`, which the retry settings of the task treat like any other
raised error.

The store lists the tasks: `InMemoryTaskStore(tasks=...)`, `PostgresTaskStore(..., tasks=...)` or
the `tasks` of any other `TaskStore`. A runtime spawns and runs only the tasks its store lists,
which are the tasks the runtime lists in what follows. Spawning a call of a task which the runtime
does not list raises `ValueError` and stores nothing. Constructing a store with two tasks of one
registered name raises `ValueError`.

### Names and Identity

The registered name is the identity of a task in the store. It is `name` when given, and otherwise
the `__name__` of the function - not its qualified name or module path. A task stored under a name
is run by whichever runtime lists that name.

Renaming the function therefore changes its registered name: stored tasks of the old name have an
unlisted name in every runtime of the new code. They wait there with `unsupported="leave"`, and are
failed by a runtime with `unsupported="fail"`. Give a task an explicit `name` when it is stored
somewhere durable, so that the identity stays stable across renames and moves.

Two functions with one `__name__` in one runtime are rejected. Runtimes sharing a store share the
registered names too: two applications registering the same name on one database run each other's
tasks of that name.

The registered name also names the task scope and its attempt scopes, which prefixes their records,
and selects a [context preset](../features/context-presets.md) of the same name for each attempt.

## The Runtime

`ManagedTasks.scope(...)` takes the settings of the runtime as keyword-only arguments:

| setting             | default   | meaning                                                              |
| ------------------- | --------- | -------------------------------------------------------------------- |
| `store`             | required  | where tasks are kept, listing the tasks, see [Stores](#stores)       |
| `grace_period`      | `0.0`     | seconds running attempts get to finish when the block closes         |
| `concurrency_limit` | `None`    | the most attempts run at once, unlimited when absent                 |
| `unsupported`       | `"leave"` | what to do with due stored tasks of a name it does not list          |
| `observability`     | `None`    | the backend recording the tasks, see [Observability](#observability) |

Invalid settings raise `ValueError` when `ManagedTasks.scope(...)` is called. Everything the runtime
serves runs on the event loop its block was entered on.

```python
from haiway import InMemoryTaskStore, ManagedTasks

async with ManagedTasks.scope(
    store=InMemoryTaskStore(tasks=(build_report, cleanup)),
    grace_period=5.0,
    concurrency_limit=8,
):
    ...
```

### Concurrency Limit

Without `concurrency_limit`, every attempt starts as soon as it is due. With a store shared by
several runtimes, the first runtime to claim from it takes every due task, so set a limit for
runtimes sharing a store, and for any application which spawns without bound. Due tasks beyond the
limit wait in the store as `queued` or `retry_pending`, in the order they became due, and start as
slots free up.

### Unsupported Tasks

With the default `unsupported="leave"`, a stored task of a name the runtime does not list is never
claimed by it and stays as it is. With `unsupported="fail"`, every claim round of the open runtime
also finishes every due `queued` or `retry_pending` task of an unlisted name as failed with
`TaskUnsupported`. It is never retried, a cancel requested before still wins, and each failed task
is logged at ERROR. The PostgreSQL store fails up to a batch of 100 per round, see
[Postgres](../features/postgres.md#claiming-and-decoding). A `running` task is never taken.

`unsupported="fail"` is a warning, not a convenience. The runtime fails every due stored task of a
name it does not list - also one that another runtime on the same store lists and would run:

- runtimes of different applications or worker kinds sharing one database fail each other's tasks
- during a rolling deploy, older replicas fail tasks of names only newer ones list
- a runtime whose store lists no tasks fails every due task
- tasks of a renamed function are failed, see [Names and Identity](#names-and-identity)

Enable it only when one kind of runtime owns the whole store.

## The Block

```python
async with ctx.scope("app", ServiceConfig(), disposables=(HTTPXClient(),)):
    async with ManagedTasks.scope(store=InMemoryTaskStore(tasks=(build_report,))):
        ...
```

**Entering starts executing stored tasks.** The due tasks of the store whose names the runtime lists
start running at once, concurrently with the body and without any spawn - so a task can start before
the first statement of the body. The body does not wait for them. With `unsupported="fail"`, the due
tasks of unlisted names are failed at once.

**The root snapshot.** The block takes a snapshot of the `State` instances and the presets registry
of the context it is entered in, once, at entry. Every attempt builds its context from that
snapshot, with its runtime bound for `ManagedTasks`, plus the preset named like the task. State
merged and presets entered in the body of the block never reach a task, and nothing of the spawning
scope does but the argument. A task reads `ctx.state(ServiceConfig)` set up around the block, and
raises `ContextStateMissing` for state which was only set in the scope that spawned it.

**Lifetime of snapshotted resources.** The block closes its runtime, ending every attempt, before it
returns, so that the state taken from the scopes and disposables around it stays usable for every
attempt. This holds only when the block is exited before the scopes and disposables around it, as
nesting `async with` blocks ensures.

**One shared connection.** Every task shares the instances of the snapshot. A snapshot holding a
single connection, for example a `PostgresConnection`, hands that one connection to every task at
once, which most connections do not support. Keep a single connection out of the state the block
snapshots.

A block entered inside another block, or inside a task, is a separate block with its own runtime:
its tasks have its `ManagedTasks`, and closing it does not affect the tasks of the outer one.

## Spawning

```python
task = await ManagedTasks.spawn(build_report, ReportRequest(month="2026-11"), time_limit=300.0)
```

`spawn` returns a `ManagedTask` once the store has recorded the task. It ties the task to no scope:
the spawning scope exit neither waits for it, cancels it, nor fails it. A queued task does not delay
the spawning scope either.

A task can spawn further tasks through `ManagedTasks.spawn(...)`. Each forms a separate task tree,
unaffected by the end of the spawning task.

`spawn` raises `ValueError` for a `time_limit` which is not a finite number above 0, and for a call
of a task the runtime does not list. It raises `RuntimeError` while the runtime is closing or
closed, and on another event loop than the one the block was entered on.

**Spawn after commit.** The store records the task through its own connections, never through the
connection of the caller. A task spawned inside an application transaction is therefore stored at
once, can start before that transaction commits, and survives its rollback. Spawn after the
transaction has committed.

**A cancelled spawn.** When the caller of `spawn` is cancelled while the store records the task, the
insert is allowed to finish: the task can be stored, and run, although the caller got no handle.

## The Task Handle

`spawn` and `ManagedTasks.task(identifier)` return a `ManagedTask`. It owns nothing: its status and
outcome are read from the store, so every handle of one task, in any runtime on the same store, sees
the same. Awaiting or dropping a handle never affects the task.

```python
task = await ManagedTasks.spawn(build_report, ReportRequest(month="2026-11"))

task.identifier  # UUID of the task
task.name  # "build_report"

await task.status()  # "queued", "running", "retry_pending" or "finished"
outcome = await task.outcome()
```

The identifier is an identifier, not a credential: it comes from a generator which is not
cryptographic, and anyone able to look tasks up in a runtime or read its store can use it. Code
exposing tasks to remote callers has to map them to identifiers of its own.

`ManagedTasks.task(identifier)` returns `None` only when the store does not hold the task, or holds
a row the PostgreSQL store cannot decode, see
[Postgres](../features/postgres.md#claiming-and-decoding). Otherwise it returns a handle, also for a
task of a name the runtime does not list: for such a task `status()` works, and `outcome()` raises
`ValueError`, as no result class is known.

When the store no longer holds a task, its handle raises `LookupError` from `status()`, `outcome()`
and `cancel()`.

### Outcome

`outcome()` waits until the outcome is fixed and returns a `TaskResult` with two fields:

- `finished` - the finish time of the task as fixed by its store, timezone-aware; the same value the
  listing shows as `TaskSummaryFinished.finished`
- `content` - the result decoded from the store, or the error the task ended with: the `TaskError`
  of its last attempt, or `TaskCancelled`

`TaskError` is the base class of the errors, which are exceptions: narrow `content` with
`isinstance(result.content, TaskError)`, or `match` on the error classes; anything else is the value
the task returned. `TaskFailure` is the closed union of the six error classes below, which is what
`content` holds besides the value, so a `match` over it can be checked for exhaustiveness. The
number of counted attempts is not part of the result, it is listed as `TaskSummary.attempts` and
held by the store.

It never raises the exception of the task: that is reported as a `TaskError` in `content`.
Cancelling the awaiting coroutine does not affect the task, and every awaiter receives an equal
result, `finished` included.

```python
result = await task.outcome()
match result.content:
    case Report(url=url):
        ctx.log_info("Report ready at %s: %s", result.finished, url)

    case TaskCancelled():
        ctx.log_info("Report cancelled")

    case TaskTimeLimitExceeded(time_limit=time_limit):
        ctx.log_error("Report took more than %s s", time_limit)

    case TaskRaised(exception_type=exception_type) | TaskPreparationFailed(
        exception_type=exception_type
    ):
        ctx.log_error("Report raised %s", exception_type)

    case TaskInterrupted() | TaskUnsupported():
        ctx.log_error("Report did not run to its end")
```

The cases cover `TaskFailure` completely, so a type checker reports a case added to it later.

### Cancelling

`await task.cancel()` goes to the store and returns what it answered:

- `"cancelled"` - the task was `queued` or `retry_pending`, and finished with `TaskCancelled`
  content at once; its function was not called
- `"pending"` - the task was `running`: the request is kept and delivered to the attempt, and the
  task finishes with `TaskCancelled` content when the attempt ends
- `"finished"` - the task already had its outcome, nothing changed

A cancel the store accepted wins over whatever the attempt did: a task whose function already
returned but whose outcome was not recorded yet still ends with `TaskCancelled` content, and its
lost value is logged at WARNING without the value. A `"finished"` answer is the other side of that
race - the outcome was fixed before the cancel arrived, and `outcome()` returns it. No retry follows
a cancel.

## Retries and Time Limits

A task is not retried unless it says so. `managed_task` takes the same settings as the
[`retry` helper](helpers.md), with the same meaning and types:

```python
from haiway import managed_task


@managed_task(retry_limit=3, retry_delay=lambda retry, error: 2.0**retry, retry_catching=OSError)
async def deliver(request: DeliveryRequest) -> None: ...
```

- `retry_limit` - the number of retries, so a task runs at most `retry_limit + 1` times. It defaults
  to `0`: one attempt, no retry. A value below 0 raises `ValueError` when the task is registered.
- `retry_delay` - the seconds before a retry: a number, the same before every retry, or a callable
  receiving the retry number, starting at 1, and the failure, or `None` for no delay. A number which
  is not finite or is below 0 raises `ValueError` when the task is registered.
- `retry_catching` - an exception type, or a predicate of the failure, deciding whether a failure is
  retried. It defaults to `Exception`.

The policy belongs to the registered task: it is not stored with the task, nor given to the runtime,
and every runtime listing the task applies the policy of its own registration. After a failed
attempt which is retried the task goes to `retry_pending` and its next attempt becomes due after the
delay.

`retry_catching` and `retry_delay` receive the exception the function raised, as it was raised: it
is never stored, and the callables are the only place which sees its message. For the failures which
are not an exception of the function they receive a `TaskTimeLimitExceeded` when the time limit
elapsed, so that `retry_catching=TimeoutError` retries time limits and
`retry_catching=ConnectionError` does not, and a `TaskInterrupted` for an interruption, a lost lease
included. A preparation failure gives the exception which failed the preparation. `CancelledError`
is never caught.

When `retry_catching` or `retry_delay` raises, or the delay is not a finite number of at least 0,
the task is not retried: it finishes failed with the failure it had, and the runtime logs one ERROR
with the type of what was raised, never its message. A cancel is never retried. Neither is a task
failed as unsupported, nor a stored row the PostgreSQL store cannot decode, which it fails as a
preparation failure.

**Cancellation which nobody requested.** Only an explicit cancel, `ManagedTask.cancel()`, ends a
task with `TaskCancelled` content. A `CancelledError` coming out of the function while no cancel and
no termination - time limit or close - was requested is a failed attempt with `TaskInterrupted`,
which `retry_catching` decides on.

**Close does not count.** With a store which has leases, an attempt released when the runtime closes
is not counted as an attempt and its retries are untouched. A task can therefore be restarted any
number of times by the deploys of a worker which never lets it finish. This is intended: a release
is not a failure of the task. It holds only when the release succeeds: a release which fails or
times out is not retried, the lease is left to expire, and the task is reclaimed as interrupted,
which is counted. With the in-memory store, close finishes the released tasks with `TaskCancelled`
content.

`time_limit` of `spawn` bounds each attempt, in seconds, counted from the moment the runtime claims
the attempt: time spent queued, waiting for a retry, or released by a close does not count. When it
elapses the attempt is cancelled and fails with `TaskTimeLimitExceeded`, which the retry settings
may retry.

When an attempt fails and a retry follows, the runtime logs one WARNING in the task scope; when the
task ends with a `TaskError`, one ERROR. These records of the runtime carry neither the message nor
the traceback of the exception; the backend of the scope logs the exception of each raised attempt
itself, at ERROR, as it leaves the attempt scope.

## Failures

The `content` of a failed task is a `TaskError`, an exception class of one of these:

| error                   | meaning                                                                     |
| ----------------------- | --------------------------------------------------------------------------- |
| `TaskRaised`            | the function, or the exit of its attempt scope, raised                      |
| `TaskPreparationFailed` | preparing the attempt, its presets for example, raised                      |
| `TaskTimeLimitExceeded` | the time limit elapsed first, `time_limit` holds it; it is a `TimeoutError` |
| `TaskInterrupted`       | the attempt did not end through the task, see below                         |
| `TaskUnsupported`       | a runtime with `unsupported="fail"` found the task due and did not list it  |
| `TaskCancelled`         | the task was cancelled through `cancel()`                                   |

`TaskRaised.exception_type` and `TaskPreparationFailed.exception_type` hold the `__module__` and
`__qualname__` of the exception joined by `.`, for example `builtins.ValueError`. Failures are
stored as that name alone: the message and the traceback are not stored, are not in the message of
the error, and are recorded only by the observability backend as the exception leaves the attempt
scope. Errors are immutable, and equal when they have the same type and fields, so every handle of
one task returns an equal result. A time limit failure is stored as its kind alone: the limit is the
`time_limit` of the task.

`TaskInterrupted` carries nothing and has two causes. The runtime which ran the attempt stopped
without closing: with a store whose leases expire, see [PostgreSQL Store](#postgresql-store), when a
process dies, loses its lease or its claim timed out, another runtime records the attempt as
interrupted once the lease expires. Or the body was cancelled although no cancel, time limit or
close was requested, see [Retries and Time Limits](#retries-and-time-limits). The retry settings
decide what follows in both cases.

## Execution Guarantees

- **The stored outcome is exactly-once.** The store fences every record by the runtime and the
  attempt which holds the task, so one outcome is stored for a task, and an attempt which lost its
  lease cannot overwrite it.
- **Execution of the body is at-least-once.** A body can run more than once, and two runs can
  overlap in time: after a crash, a lost lease, an interpreter exit or a release at close, the next
  attempt runs elsewhere or after the restart.
- **An attempt can be lost without a run.** A claim which timed out in the runtime but committed in
  the database leaves a leased task to expire and be recovered as interrupted, counted as an
  attempt. Under the default of no retry such a task can end with `TaskInterrupted` content after
  one counted attempt without its body having run.
- **Cancellation is delivered before the lease expires.** A runtime which cannot confirm its lease
  cancels the attempt at least a margin before the lease can expire in the store, see
  [Postgres](../features/postgres.md#task-store). A body which blocks the event loop, or swallows
  `CancelledError`, is not stopped by it and can still overlap with a re-run elsewhere.

Write task bodies to be idempotent: a repeated or overlapping run has to leave the same result.
Leases expire only in a store which has them; the leases of the in-memory store never expire.

## Closing

Leaving the block closes the runtime, in this order:

1. new spawns are rejected with `RuntimeError` and no new attempt starts
1. running attempts get `grace_period` seconds to finish
1. attempts still running are cancelled and released to the store
1. the close waits until every attempt and every store call in progress has ended

What a released task becomes depends on the store. A store with leases, like the PostgreSQL one,
leaves it resumable - with the cancelled attempt not counted - so that another runtime, or the next
start, runs it again. The in-memory store finishes it with `TaskCancelled` content, also when
shared: no other process could reach a released task. Tasks this runtime was not running stay as
they are in the store. A cancellation of the exit itself does not abandon these steps; it is
re-raised after the last.

After the block has exited, `status()`, `outcome()` and `cancel()` of a handle raise `RuntimeError`.
The exception is a task which the close finished with `TaskCancelled` content: its handle still
returns it.

**Grace period.** Recording an attempt's end in the store can fail and is retried. A `record`
failing when a close begins is retried only until the grace period has elapsed from the start of the
close. With the default `grace_period=0.0` it is therefore abandoned at once, and the task, still
`running` in the store, is recovered as `TaskInterrupted` once its lease expires. Set a grace period
long enough for a store outage you want to ride out during a deploy, and for attempts you want to
see finish.

## Listing Tasks

`ManagedTasks.tasks(...)` lists the tasks the store holds a page at a time, whether or not the
runtime lists their names. It returns a `Paginated[TaskSummary]`.

```python
from haiway import ManagedTasks, Pagination, TaskFilter, TasksFinished

pagination = Pagination.of(limit=100)
while True:
    page = await ManagedTasks.tasks(
        pagination,
        matching=TaskFilter(
            names={"build_report"},
            status=TasksFinished(outcomes={"failed"}),
        ),
    )
    for summary in page:
        ctx.log_info("%s %s attempts: %d", summary.identifier, summary.name, summary.attempts)

    if page.pagination.token is None:
        break

    pagination = page.pagination
```

- Tasks come oldest first, ordered by creation time and then identifier.
- `limit` is required and is an integer from 1 to 1,000; any other value raises `ValueError`.
- The token of the returned `pagination` is set only for a full page. A page with fewer tasks than
  the limit ends the traversal, while a full last page leads to one empty page.
- Tokens are opaque: pass back only what a listing returned, a malformed token raises `ValueError`.
  `arguments` of the `Pagination` have to be empty.
- A summary holds the identifier, name, status, number of counted attempts and creation time, and
  the finish time and outcome kind when finished - never the argument, result or failure.

`TaskFilter` combines, all at once, `names` (a set of registered names), `status` -
`TasksUnfinished` with a set of statuses, or `TasksFinished` with a set of outcomes and an optional
finish time range - and `created`, a creation time range. The ranges are `TaskTimeFrom`,
`TaskTimeBefore` and `TaskTimeBetween`, with timezone-aware datetimes. An empty set matches no task.

Creation and finish times are the clock of the store; for the database store see
[Postgres](../features/postgres.md#listing).

## Observability

Every task is a new trace, linked to the scope which spawned it. The task scope and each attempt
scope are named by the registered name, so records read `[build_report] ...`. The link holds the
trace and scope identifiers of the spawning scope, and is absent for a task spawned outside any
scope. It is stored with the task, so a task run by another process links back too.

- `LoggerObservability` logs a `Linked to: trace ... scope ...` line when the task scope starts.
- The OpenTelemetry backend starts the task as a new trace, with a span link to the spawning span
  when the spawning scope carried a W3C trace context.

The backend recording the tasks is the `observability` given to `ManagedTasks.scope(...)` - a
backend, or a `Logger` which is wrapped - and otherwise a `LoggerObservability` created for the
block. It is not the backend of the spawning scope, so a task keeps recording after that scope has
ended.

## Starlette and FastAPI

`ServerContext(tasks=...)` takes what `ManagedTasks.scope(...)` returns and enters it in its
lifespan instead of an `async with` of your own. It is entered once, and without an `observability`
of its own records through the one of the `ServerContext`:

```python
from haiway import InMemoryTaskStore, ManagedTasks
from haiway.postgres import PostgresConnectionPool
from haiway.starlette import ServerContext

context = ServerContext(
    ServiceConfig(),
    disposables=(PostgresConnectionPool(),),
    tasks=ManagedTasks.scope(store=InMemoryTaskStore(tasks=(build_report,)), concurrency_limit=8),
)
```

Requests then spawn through `ManagedTasks.spawn(...)`. See
[Starlette](../features/starlette.md#managed-tasks) for what the lifespan does, which applies to
[FastAPI](../features/fastapi.md) unchanged.

## Stores

A store holds the tasks and lists the registered tasks its runtimes serve. Every runtime opening one
store is a worker of one shared queue, claiming any due task whose registered name the store lists.
Every runtime opening one store object lists the same tasks; runtimes listing different tasks use
separate store objects, which share a queue when they keep it in one database. The runtime owns
scheduling, concurrency, retries, time limits and the handle API; the store only keeps the tasks.

### In-Memory Store

`InMemoryTaskStore` keeps the tasks in the memory of the process.

```python
from haiway import InMemoryTaskStore, ManagedTasks

store = InMemoryTaskStore(tasks=(build_report,), retention=600.0)
async with ManagedTasks.scope(store=store):
    ...
```

- Tasks and their state are lost with the process, and nothing resumes them.
- Every process has a store of its own. A server running several worker processes, such as Granian
  or Uvicorn with `--workers 2`, has one store per worker: a task spawned through one worker is
  unknown to the others, so a request served by another worker gets `None` from
  `ManagedTasks.task(...)`. Use `PostgresTaskStore` when more than one process serves the tasks.
- A finished task is kept `retention` seconds after it finished - `3600.0` by default, finite and at
  least 0 - and dropped afterwards. Nothing else bounds the store, so memory grows with the number
  of tasks finished within one retention period. After that, `ManagedTasks.task(...)` returns `None`
  and a handle raises `LookupError`.
- It binds to the event loop of its first opening for good: a store object cannot be reused across
  separate `asyncio.run` calls.
- Its leases never expire and it has no lease deadline, so no attempt is ever recovered as
  interrupted. Retry and time-limit timers run as with any store.

### PostgreSQL Store

`PostgresTaskStore` keeps tasks in PostgreSQL, so they survive a restart, and any runtime on the
database can run them. See [Postgres](../features/postgres.md#task-store) for the setup: the schema,
the pool, the timings and the housekeeping.

### Custom Stores

A store implements the `TaskStore` protocol: `open()` returns an async context manager yielding a
`TaskStoreSession`, a bundle of operations - `insert`, `claim`, `renew`, `record`, `release`,
`cancel`, `read`, `fail_unsupported` and `query` - and a `coordination` telling runtimes how to
wait: `LocalCoordination` for runtimes in one process, or `LeasedCoordination` with lease timings.
The runtime decides retries and failures. The store has to keep this contract:

- a cancel request wins: the next `record` or `release` of that task finishes it as cancelled
- `release` leaves the attempt uncounted
- `record` and `release` apply only to the attempt the runner holds, and return `None` otherwise
- `insert` of an identifier the store holds raises, and so does a negative limit of `claim` or
  `query`

Read the docstrings of `TaskStoreSession` and its operation protocols before writing one.
