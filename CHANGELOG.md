# Changelog

Notable changes to Haiway. Versions follow the `version` in `pyproject.toml`.

## Unreleased

### Fixed

- `cache` over `cache_externally`, or over another `cache`, keeps the one below it. It took over its
  state, so the function was called directly and the external cache was never read nor written.
- `cache`, `cache_externally` and `throttle` accept an object whose `__call__` is asynchronous, which
  they refused, and `asynchronous` refuses it, instead of giving back a coroutine never awaited.

## 0.76.0

### Breaking changes

- `statemethod` takes one explicit type argument, the signature of its calls, instead of three
  (`Subject`, `Arguments`, `Result`). Migration: `@statemethod` without type arguments is unchanged;
  replace `statemethod[Subject, Arguments, Result]` with `statemethod[Callable[Arguments, Result]]`.
  For ty, a method returning `Self` has to name its class instead.

### Added

- `@statemethod[Protocol]` declares the calls of a method with type parameters of its own or with
  overloads, whose types ty loses through a decorator. The method is not checked against the
  protocol. At runtime it is the same as `@statemethod`.

### Changed

- Types are checked with [ty](https://docs.astral.sh/ty/), every rule an error, instead of pyright.
  Ruff requires annotations (`ANN`, `Any` refused without a reason) and flags private access
  (`SLF`). `# pyright: ignore` comments are gone.
- Methods called on a `State` through `@statemethod` no longer declare a pair of overloads, ty reads
  the decorator itself. `ConfigurationRepository.load` and `define`, and `RabbitMQ.queue`, declare
  their calls with `@statemethod[Protocol]`, which keeps the requested class and the content type.
- `ConfigurationRepository.load` and `Configuration.load` are typed as giving the configuration,
  never `None`, with a `default` or `required=True`. The first overload used to take both as extra
  parameters.
- The protocols `Disposable`, `PostgresConnectionContext`, `PostgresTransactionContext` and
  `FileAccess` accept a context manager whose `__aexit__` returns `bool | None`, such as any made
  with `asynccontextmanager`. They were refused by type checkers only.
- `Validating` and `Verifying` take their parameter by position only, so a callable is accepted
  whatever its parameter is named - by type checkers, and by an attribute annotated with one of them,
  which refused it before.
- `TypeSpecification` declares the constraints of JSON Schema - `minimum`, `maximum`,
  `exclusiveMinimum`, `exclusiveMaximum`, `multipleOf`, `minLength`, `maxLength`, `pattern`,
  `minItems`, `maxItems`, `uniqueItems`, `minProperties` and `maxProperties` - so type checkers
  accept them in a `Specification`. Generated schemas are the same, except that an attribute
  annotated with `TypeSpecification` itself describes and accepts these keywords as well.
- `Meta.of`, `Meta.from_mapping`, `merged_with` and `updating` are typed as taking every value they
  convert - such as a `datetime`, a `UUID`, a `Path` or `bytes` - through the new
  `ConvertibleValue`. What `Meta` holds is typed as before.
- `Missing` is declared without `Final`, which ty refuses in annotations
  ([ty#4737](https://github.com/astral-sh/ty/issues/4737)).
- Every `State` of Haiway declaring attributes is `@final` for type checkers, as it is at runtime.

### Fixed

- A `Function` wrapping a coroutine function is recognized as one by `inspect.iscoroutinefunction`, so
  `retry` retries it, `cache` and `throttle` accept it, and `asynchronous` refuses it.
- `retry` of an object whose `__call__` is asynchronous, or of a `functools.partial` of one, retries
  it. It was taken for a synchronous function, so an error raised while awaiting was never retried.
  Such a wrapped object is now a coroutine function: `limit`, `delay` and `catching` apply to it, and
  it is called when awaited rather than right away.
- `retry` of a `functools.partial`, or of any other callable without a `__name__`, retries it. The
  log message of the first failed attempt raised `AttributeError` instead.

## 0.75.1

### Breaking changes

- `resolve_attribute` and `resolve_annotation_attribute` no longer take `recursion_guard`. The
  parameter was ignored since 0.75.0, each resolution keeping its own tables. Migration: drop the
  argument.

### Fixed

- `Subprocess` on macOS: the scope exit reads the environment marker of a descendant started right
  before the program exited. The kernel fails to copy the environment area of a process which is
  still completing its exec for a few milliseconds. Such a descendant was counted as unreadable
  and survived the exit; the read is now repeated for up to 20 ms.
- `Subprocess` on macOS: the processes protected from the cleanup (this process, its group and its
  ancestors) reach init when an ancestor belongs to another user, such as the root-owned `login`
  of a Terminal session. The walk stopped at that ancestor, leaving those above it unprotected.
- Tests: the mode of an existing file is checked as root too, and the OpenTelemetry resource test
  ignores the metrics and logs endpoints of the environment.

## 0.75.0

### Breaking changes

Migration notes follow each item.

- `DefaultValue` is the type alias `ConstantDefault | ComputedDefault`, two frozen records: the
  value of a constant default (`ConstantDefault.value`) and the factory a default is computed by
  for each instance (`ComputedDefault.factory`). The `DefaultValue(source, constant)` constructor,
  the `.constant` attribute and `isinstance(x, DefaultValue)` are gone. Migration: build defaults
  with `Default`, `DefaultFactory` or `DefaultEnv` as before; match on, or `isinstance` against,
  `ConstantDefault` and `ComputedDefault` instead of reading `.constant`. Calling a default with no
  arguments still gives its value.
- `AttributeRequirement` holds one typed `condition`, a closed union `RequirementCondition` of
  eight frozen records: `RequirementEqual`, `RequirementNotEqual`, `RequirementTextMatch`,
  `RequirementContains`, `RequirementContainsAny`, `RequirementContainedIn` (each with a `path`
  and a `value` or `values`) and `RequirementAnd`, `RequirementOr` (with `left` and `right`).
  `.operator`, `.lhs`, `.rhs` and the four-argument constructor are removed; the constructors
  (`equal`, `contained_in`, ...), `&`, `|`, `check`, `filter` and `str()` are unchanged, and
  `AttributeRequirement(condition)` builds one from a record. `contained_in` keeps its path first,
  its operands are no longer swapped. Migration: replace `match requirement.operator` with
  `match requirement.condition` over the record classes; pyright strict reports a missing case.
- `AttributePath` (`State._`): a subject of the wrong type raises `TypeError`, a missing attribute
  the `AttributeError` of the subject, instead of `AssertionError` - also under `python -O`, which
  skipped the checks before. Keys of a TypedDict are items (`path["key"]`); attribute access
  through a TypedDict, which built a path that failed when used, is refused when the path is
  built. A path continues through a union only when one alternative is left after `None` and
  `Missing`; other unions, items of a set and tuple positions out of range raise `TypeError` when
  the path is built - an attribute reached that way raises `AttributeError` instead, so `hasattr`
  gives `False`. Reaching a private name through a path raises `AttributeError` (was
  `AssertionError`). Migration: catch `TypeError`/`AttributeError`, use `["key"]` for TypedDict
  members.
- Generic `State` and type alias parameters: bounds and constraints are checked with the rule
  validation uses, so `bool` (also `Literal[True]`) no longer satisfies an `int` bound or
  constraint, and `datetime` no longer satisfies a `date` bound. Migration: specialize with `int`
  or `date`, or bind the parameter to `bool` or `datetime`.
- `ctx.disposables(...)` exits as a scope does: when joining its tasks fails and the disposal fails
  too, both are raised together as an `ExceptionGroup("Disposables exit errors")` (one failure is
  raised as it is), where only the disposal error was raised before. A cancellation still wins, see
  Fixed. A failure while entering exits the disposables already entered. The state the
  disposables provide is restored before they are released, as in a scope, so a disposable no
  longer reads its own state through `ctx.state` while it exits. Migration: handle
  `ExceptionGroup` (`except*`) where both can fail; a disposable needing its state on exit keeps a
  reference to it.
- Jobs: `JobRetry`, `JobClaim`, `JobSchedulePut`, `JobQuery` and `JobSchedulesQuery` check their
  ranges (retry delay, claim time limits, schedule key, period and delay, page limit) when they
  are built and raise `ValidationError`, so `Jobs.schedule`, `Jobs.query` and `Jobs.schedules`
  raise `ValidationError` instead of `ValueError` for an out-of-range value. Registration and
  malformed pagination tokens still raise `ValueError`. A retry-delay callable returning a bad
  delay still fails the job, now recorded with the detail `ValidationError`. The in-memory and
  Postgres stores no longer check these ranges and the `JobsStoreSession` contract no longer
  raises for them. Migration: catch `ValidationError` for these values; custom stores may drop
  their range checks.
- `OpenTelemetry.autoconfigure()` takes no arguments: `service`, `version` and `environment` could
  not change the identity of a pipeline installed by other code, and are removed together with
  the `OpenTelemetryException` `autoconfigure()` raised for an empty service (`configure()` keeps
  its own check). The write-only class attributes
  `OpenTelemetry.service`, `.version` and `.environment` are removed. `configure()` is unchanged
  and writes the three values into the resource of the providers it builds. Migration: drop the
  arguments and set the identity on the providers you install, for example with
  `OTEL_SERVICE_NAME` and `OTEL_RESOURCE_ATTRIBUTES`.

### Added

- `ConstantDefault` and `ComputedDefault`, exported from `haiway` and `haiway.types`.
- `RequirementCondition` and its eight records, exported from `haiway` and `haiway.attributes`.

### Fixed

- Attribute paths reach attributes through bound generic parameters (`Box[Inner]` with
  `many: Sequence[T]`), optional type aliases (`type Opt[T] = T | None`), `X | None | Missing`,
  the variadic part of open tuples and TypedDict keys.
- Native validation: a TypedDict with a `NotRequired` key which is present with a value it would
  have to convert no longer counts as accepting the value as it is. In a union another alternative
  taking the value as it is now wins: `TD{x: NotRequired[float]} | Mapping[str, int]` given
  `{"x": 1}` gives the mapping with `1` instead of the TypedDict with `1.0`. This may change which
  union member wins for such values.
- `DefaultValue` records are immutable; assigning `.constant` used to succeed.
- `ctx.scope` and `ctx.disposables` finish their exit before a cancellation goes on: every exit
  step (tasks, disposables, the state restored) runs to its end, then the cancellation (or the
  expiry of `asyncio.timeout`) is raised as the `CancelledError` itself, also when tasks or
  disposals failed meanwhile, instead of a `BaseExceptionGroup` mixing them: the task ends
  cancelled and `asyncio.timeout` raises `TimeoutError`. A body ended by a cancellation keeps it
  when an exit step then fails, where the failure replaced it before. The failures are logged.
- `ServerContext`: `state` and `request_state` are available as soon as the disposables are
  prepared, also while the jobs store opens; when the jobs runtime fails to start, the state stays
  readable and the context cannot be entered again. A lifespan started while another one prepares
  the disposables is refused (debug builds) instead of entering them a second time.
- `left | right` requirements try `right` whenever `left` fails as `check` counts failures,
  including a path meeting no subject (`None`), where only a `ValueError` did before.
- Native: a tuple or list being filled is out of the collector's reach while code of the user runs
  (validators, `__instancecheck__`, `gc.callbacks`), so `gc.get_objects()` can no longer hand out a
  container with unfilled slots, which crashed the interpreter.
- Native: a `RecursionError` or `MemoryError` raised by an alternative of a union is raised as it
  is, instead of counting as that alternative refusing the value and ending in an
  `ExceptionGroup`.

### Changed

- The JSON schema dispatch handles every attribute class explicitly: callables, custom classes
  and objects which are not serializable have no schema (as before), and an attribute class
  nobody handles raises `TypeError` instead of silently yielding no schema.
- Immutable records share their refusal guards. `Map` and `Meta` keep their messages;
  `HTTPResponse`, `PostgresRow`, `ContextPresets`, `Observability`, `AttributePath` and
  `AttributeRequirement` now say `Can't modify immutable X, attribute - 'a' cannot be modified`
  (a comma more than before). The exception stays `AttributeError`.
- `HTTPXClient.request` translates errors through the classifier streaming uses; messages are
  unchanged.
- Documentation: `method` and `url` are optional on `HTTPClientError`; `ObservabilityLink` names
  the `ValidationError` it raises; the OpenTelemetry page says
  where the service identity comes from.
- Internal, no behaviour change: annotation resolution carries one typed resolution context
  (`resolve_attribute` keeps and ignores `recursion_guard`); the constant attribute classes share
  one base; the native validation checks and builds a value in one walker; native descriptions
  are built by one helper; the concurrency helpers share one bounded-spawn core and
  `ContextTaskGroup.run` is an instance method; the RabbitMQ
  client keeps its connection and settings as records and has no internal base class; the
  Starlette and FastAPI factories share one middleware stack builder.

## 0.74.4

### Fixed

- A specialization of a generic `State` whose attribute defaults to `Missing` without accepting it
  (`class Box[T](State): value: T = Missing`, then `Box[int]`) now raises the same `TypeError` as a
  non-generic class, telling to add `| Missing` to the type, instead of one about `NotRequired`.
- `Postgres.execute_migrations`: `timeout` takes a `float` and is sent rounded up to whole
  milliseconds, as `migrate_postgres_jobs` does, instead of truncated to whole seconds, which turned
  a timeout below one second into `0`, no bound at all. A negative, non-finite or `bool` timeout
  raises `ValueError` before any statement runs. A cancelled migration run no longer awaits the
  release of its advisory lock and the reset of `lock_timeout` on the connection the cancelled
  transaction terminated, and a lock that was never acquired is no longer released, here and in
  `migrate_postgres_jobs`.
- Documentation: `Postgres.execute_migrations` needs a pool with `connection_reset="full"` (the
  default) to guarantee its advisory lock and `lock_timeout` are cleared when the run ends by a
  failure or a cancellation.

## 0.74.3

### Added

- `haiway` exports the limits of jobs, `MAXIMUM_TIME_LIMIT`, `MINIMUM_SCHEDULE_PERIOD`,
  `MINIMUM_PAGE_LIMIT` and `MAXIMUM_PAGE_LIMIT` (also from `haiway.context` and
  `haiway.context.jobs`), the `ObservabilityMetricKind` of `ctx.record_*` metrics and the
  `MQMessageSource` of `MQMessage.source`.
- `haiway.context` exports `ContextPresetsStatePreparing`, `ContextPresetsDisposablePreparing` and
  `DisposableStatePreparing`, the protocols of the functions `ContextPresets.of` and
  `DisposableState.of` take.

### Changed

- `Subprocess` on macOS: the scope exit finds orphaned descendants through the environment marker
  `HAIWAY_SUBPROCESS`, as on Linux, read from the environment area of each process of the user. A
  descendant which daemonized (forked, left its parent and called `setsid`) before the exit
  inspected it, such as the automatic `git gc` of git, is now killed instead of surviving. The
  marker is added to the environment of the launched program and `SubprocessMarker.environment`
  returns it on macOS too. macOS does not reveal the environment of Apple system binaries (such as
  `/bin/sh` or `/bin/sleep`), and the sweep misses a process which rewrote its arguments in place
  (as the process title of Node.js does); `snapshot()` or a foreground mode covers those.
- Documentation: the jobs guide names the exported limits, and the docstrings of `haiway.postgres`
  refer to its public import paths.

## 0.74.2

### Added

- Jobs: each try records the identifier of its job as the `job.id` attribute of its scope.

### Changed

- Development: uv 0.14.0 (`required-version` accepts `>=0.13.5,<0.15`), ruff 0.17.8 and other
  development dependencies updated.

## 0.74.1

### Fixed

- `PostgresJobStore`: a claim skips the jobs other claims hold within one transaction
  (`FOR UPDATE SKIP LOCKED` over the jobs of its candidate's name), instead of one transaction for
  each candidate another worker took already. Workers woken at once by a notification paid one
  wasted transaction for every other worker: with 32 workers a burst of jobs cost about 50 claim
  transactions per job, now about 2. A job which becomes claimable while a claim runs is no longer
  taken ahead of one of another name which became claimable before it.
- `Jobs.scope` no longer hangs on exit when a custom store's `claim_awaiting` turns the
  cancellation of the shutdown into another exception.
- `PostgresConnectionPool.acquire_listening_connection()`: with `acquire_timeout` disabled, the
  `UNLISTEN *` of a normal exit is bounded by 5 seconds, after which the connection is terminated,
  instead of waiting forever for a server which stopped answering.
- Documentation: `PostgresConnectionPool.acquire_listening_connection()` states that a
  cancellation arriving while a connection already listening to nothing is returned to the pool
  leaves the release to finish, as for every connection of the pool.
- Documentation: the 60 seconds bound of the reads of the waits is the one of the jobs runtime,
  not of waits called on a store session directly, and scheduled, delayed, retried and
  deadline-expired jobs start at their due time except for the up to 2 seconds of claim backoff of
  a worker whose recent claims found nothing.
- Documentation: `Job.result()` and `Job.wait()` state that they raise `JobsMissing` once their
  `Jobs.scope` ended, also during a wait, and that other errors of the store, such as
  `PostgresException` while the database cannot be reached, pass through; `Jobs.schedule` states
  that a runtime stopping mid-run gives the run back at once and only a crash, or a stop whose
  return of the run the store does not take, delays it until its deadline; the jobs guide gives custom stores the schedule repair rule and the rule that waits end
  when their session closes, and counts the listening connection in pool sizing; the Postgres page
  describes what the caller of `acquire_listening_connection()` must do and when the connection is
  terminated, which jobs notify `haiway_jobs_claimable`, and that a forged notification can delay a
  wake-up by up to 2 seconds; the skill recipe no longer says `Job.wait()` reads every second.

### Changed

- Internal: `haiway.postgres.jobs` is a package of focused modules (statements, schema, waking,
  store) with the same two exports, and the waking of its sessions has one owner per channel.

## 0.74.0

### Added

- Periodic jobs: `Jobs.schedule(job, argument, key=..., period=..., delay=...)` stores a schedule
  in the job store which runs the job every `period` seconds, the first run `delay` seconds after
  it was scheduled; `Jobs.unschedule(key)` removes it and `Jobs.schedules(keys=..., pagination=...)`
  lists them. Scheduling the same key again from any process updates the schedule: an equal
  definition changes nothing, a changed period or delay restarts its timing, a changed job or
  argument replaces the next run when it has not started. The next run of a schedule is an
  ordinary pending job (`JobSchedule.occurrence`), which the store creates when the previous run
  settles: at most one run of a schedule is pending or running at a time, and the points of the
  grid which pass meanwhile are skipped. Periods are 1 second to 365 days. Scheduling at server
  start is done from a lifespan wrapping the one of `ServerContext`, see the Starlette and FastAPI
  guides.
- Store-owned waits replace the polling of Jobs. After an empty claim a worker waits on the store
  until a job of its registered names may be claimable, so scheduled, delayed, retried and
  deadline-expired jobs start at their due time and a spawned job within milliseconds with the
  notifications; a worker whose recent claims found nothing may start a job up to 2 seconds late,
  as claims are paced. The runtime reads the store again at least every 60 seconds in the waits of
  idle workers and of `Job.wait()`. `Job.wait()` waits through the store and returns once the job
  settles, instead of reading it every `interval`.
- `PostgresJobStore(pool, waking="notifications" | "polling")`: by default each open store
  session listens to the channels `haiway_jobs_claimable` and `haiway_jobs_settled`, which every
  store notifies itself, with either `waking`, in a statement of its own after each of its writes
  committed (never inside the writing transaction, which would serialize every notifying commit of
  the cluster). A crash or a lost connection between the commit and the notification, and a write
  made to the tables with SQL outside of a store, notify nobody and are noticed by listening waits
  at their next read, at the latest after the 60 seconds the runtime bounds its waits to (a wait
  called on the store session directly has no such bound); a failed notification is logged and not
  raised. A session that waits listens on one connection held from its pool, kept alive by a probe,
  replaced by another one of the pool when lost and returned to it listening to nothing when the
  session closes, so the pool of a listening store needs a `connection_limit` of at least 2
  (`ValueError` otherwise). Behind a pooler which does not support `LISTEN`, such as PgBouncer in
  transaction mode, pass `waking="polling"`.
- `PostgresConnectionPool.acquire_connection(cancelled_fetch="terminate")` closes the connection
  at once when a `fetch` outside of a transaction block is cancelled, instead of returning it to
  the pool, which waits for the server to acknowledge the cancellation. The default `"release"`
  keeps the previous behaviour.
- `PostgresConnectionPool.acquire_listening_connection()` lends the `asyncpg` connection of the
  pool for `LISTEN`, counted against `connection_limit`: leaving it normally runs `UNLISTEN *` and
  returns it to the pool, leaving it by an exception or a cancellation terminates it.
- `JobClaimWait`, `JobOutcomeWait`, `JobSettledOutcome`, `JobClaimAwaiting` and
  `JobOutcomeAwaiting` in `haiway.context.jobs`.

### Changed

- Breaking: `JobsStoreSession` requires three more functions, `scheduling`, `unscheduling` and
  `schedules_querying`, and settling the current run of a schedule (finish, fail, a late finish,
  cancel) has to record its next run atomically.
- Breaking: `JobsStoreSession` requires two more functions, `claim_awaiting` (`await_claimable`)
  and `outcome_awaiting` (`await_outcome`), see Custom Stores in the Jobs guide. A store can
  implement them by sleeping and re-reading.
- Breaking: `Job.wait()` takes no `interval` parameter any more: remove it from the calls. Bound
  the wait with `asyncio.timeout`.
- Breaking: the PostgreSQL job store schema has no versions and no migrations any more: it is one
  flat schema, with the new `haiway_job_schedules` table and the `schedule` column of `haiway_jobs`,
  which `migrate_postgres_jobs` creates in one transaction, idempotently (the
  `haiway_jobs_migrations` table is gone). Opening the store checks that the schema was set up. A
  database set up by an earlier release has to be recreated. The schema has no trigger or function,
  and opening the store checks the three tables only.
- `JobSummary` has a `schedule` field, the key of the schedule which created the job, `Missing`
  for a job spawned directly.

## 0.73.1

### Fixed

- Validating deeply nested values against unions such as `BasicValue`, `Mapping[str, BasicValue]`
  or `Sequence[BasicValue]` took time growing with the square of the nesting depth: each enclosing
  union checked the whole subtree again. Values accepted as they are (dicts, lists, tuples, `Map`
  and scalars, as `json.loads` produces) are now checked and built in one walk, linear in their
  size, in `State` construction and `from_json` alike. Values with fewer frames per level also nest
  deeper before reaching the stack limit, and the equality and instance checks of the values run
  once instead of once per enclosing union.

## 0.73.0

### Added

- `Jobs.scope(..., observability=...)` takes a `JobObservabilityPreparing`, a callable without
  arguments the runtime calls once for each try, retries included, right before the try's scope is
  entered; the scope records through the backend it returns. The try keeps its link to the scope
  which spawned the job. An exception the preparer raises is logged with its type and fails the try
  like one the job raises.

### Changed

- The tries of the jobs run by `ServerContext` record through the application's `observability`,
  as its requests do: a backend instance as given, a `Logger` as a logging backend of its own per
  try, and an `ObservabilityPreparing` called per try with no trace context, so each try starts a
  trace of its own linked to the spawning scope. They logged through a logger named after the job
  before; by default they now log through the root logger.

## 0.72.2

The tag 0.72.1 was created before the version was bumped and was never published to PyPI;
0.72.2 carries its changes.

### Fixed

- A `Jobs.scope` no longer keeps its runtime, its store session and the task which entered it alive
  in a reference cycle after it ends: they are freed without waiting for a gc pass.
- A job past its `time_limit`, a function past its `@timeout`, and a RabbitMQ operation or publish
  confirmation past its timeout no longer leave the `TimeoutError` (and the frames it was raised
  through) in a cycle with the task through the `asyncio.Timeout`. A failed RabbitMQ publish no
  longer keeps its exception alive in a cycle either.
- `stream_concurrently` cancels the remaining producers once and releases every source before it
  raises or returns, so no release of a source is cut short (a cleanup a source runs on its own
  while being read, as when it runs out or fails, ends with the merge's one cancellation like any
  other await). A source error ends the merge at once also
  with `exhaustive=True`, so no other source is read further only to drop what it gave.
- `process_concurrently`, `execute_concurrently`, `concurrently` and an empty `stream_concurrently`
  no longer keep a failure alive in a cycle through their frames.
- `Files.traverse` and `Directory.traverse` no longer check the root before listing it: a missing
  root or one which is not a directory is reported by the listing itself, still as `FileException`,
  now with the `OSError` as its cause.
- `AsyncQueue` and `AsyncStream` finished without an exception raise a new `StopAsyncIteration` on
  each read instead of one kept instance, so ending an iteration no longer leaves the source and
  the consumer's frames in a reference cycle. A queue or stream finished with an exception still
  raises that same exception.
- A type alias given to a bounded or constrained type parameter of a generic alias or State is
  checked by what it stands for, a recursive one included. It was accepted whatever it stood for.
- Two TypedDicts, classes or type aliases of the same name, from different modules or scopes, are
  no longer taken for one another when one is resolved within the other.
- A generic State given a recursive alias whose value holds that same specialization, such as
  `Box[J]` for `type J = str | Sequence[Box[J]]`, is refused with a `TypeError` instead of failing
  with a `RecursionError`. It is still not supported.
- A recursive alias used by an attribute which is annotated again, by `NotRequired` or a default of a
  State field, keeps the annotations it was given first, such as its `Description`. They were lost.
- Errors of a bound or constraints name unions as written, such as `'int | str'`, instead of
  `'Union'`.

### Changed

- The `TimeoutError` raised by `@timeout` on its limit is a new one chained to the cancellation
  which stopped the function (a `TimeoutError` the function raises itself passes unchanged, also when chained to the
  cancellation), and
  the `RabbitMQException` raised on an operation or publish confirmation timeout has no `__cause__`
  any more (it was the `TimeoutError` of the timeout).
- `stream_concurrently` never cancels the task consuming it when a source fails, also while
  releasing: the first error is raised when the merged stream is next read, once every source is
  released, and further errors are logged instead of dropped silently or grouped - also the error
  of a source which the merge stopped while it cleaned up after it. A slow source cleanup delays
  the error; a cancellation arriving meanwhile is raised once all are released.
- `process_concurrently`, `execute_concurrently` and `concurrently` raise `ValueError` naming
  `concurrent_tasks` when it is below 1, and Python's `TypeError` for a source which is not
  iterable, instead of an `AssertionError`.
- Handler failures logged by `process_concurrently(..., ignore_exceptions=True)` carry only the
  exception type in the message; the exception stays attached.
- Dependencies updated: the `opentelemetry` extra requires OpenTelemetry 1.46 (its log modules are
  imported from their new public names), `httpx` requires httpx2 2.18, `rabbitmq` pika 1.5 and
  `fastapi` FastAPI 0.168; development uses uv 0.13.15 and cibuildwheel 4.4.0.

## 0.72.0

Breaking changes are marked **Breaking:** under Changed. Job databases of Postgres created by 0.71.x
have to be recreated, and generic type aliases may now refuse arguments they used to accept.

### Added

- [`Subprocess.snapshot()`](docs/features/processes.md#recording-descendants) records the current
  descendants of a running process, read from the process table on Linux and macOS, for the scope
  exit to kill with the same verified kill as the descendants it finds itself. Call it before an
  action which may orphan a descendant that left the group (for example a command started in a new
  session), which the exit could not find otherwise. Best effort and never raising; no effect once
  the scope has begun exiting or on systems without a process table.
- [`SubprocessMarker`](docs/features/processes.md#marker) lets a launcher learn the Linux marker of a
  `Subprocess.running(..., marker=...)` scope before the start: `SubprocessMarker.fresh()` issues
  one, `environment` holds the entries to copy into environments the program builds for its
  descendants (`HAIWAY_SUBPROCESS` on Linux, nothing elsewhere), so the exit still kills them once
  orphaned. A marker is single use: a later `running()` call given it raises `SubprocessException`,
  and pickling it raises `TypeError`. It is bound to the process which issued it (`issuer`): a child
  of fork refuses inherited markers with `SubprocessException`, also when entering a manager
  created with one. A manager created without a marker uses a fresh value for each start.
- [Generic type aliases](docs/guides/state.md#generic-type-aliases) given their arguments, such as
  `type Items[T] = Sequence[T]` used as `Items[int]`, are supported in State attributes, TypedDict
  keys, and Function and job parameters and results. A recursive one such as
  `type Tree[T] = T | Sequence[Tree[T]]` works with any arguments it gives itself unchanged, and one
  State can use `Tree[int]` and `Tree[str]` together.
- [`Job.wait(interval=1.0)`](docs/guides/jobs.md#the-job-handle) reads the store every `interval`
  seconds until the job is settled and returns what `result()` returns for a settled job, raising
  its failure the same way. It has no limit of its own: bound it with `asyncio.timeout(...)`. An
  `interval` which is not finite or not above `0` raises `ValueError`.

### Changed

- **Breaking:** The parameters of a generic type alias are bound to the arguments it is given, in
  their declared order with their defaults, also when they are parameters of the class using the
  alias. Its parameters were looked up by name among the parameters of that class, so with
  `type Items[T] = Sequence[T]` a field `Items[V]` accepted anything, and with
  `type Pairs[K, V] = Mapping[K, V]` a field `Pairs[str, K]` in a class `P[K]` checked its keys as
  `K` instead of `str`; such values now validate as declared. An alias used without arguments stands for
  its defaults, then for the bound, the constraints or anything; a variadic parameter of an alias of
  `Annotated` now stands for any tuple instead of the empty one, as it does in an unspecialized
  generic State.
- **Breaking:** A generic type alias given the wrong number of arguments, an argument outside the bound or the
  constraints of its parameter, or other arguments for itself within its own value (as
  `type Nest[T] = T | Nest[Sequence[T]]` does) is refused with a `TypeError` naming the alias, as a
  generic State is.
- **Breaking:** the Postgres jobs schema of version 1 changed in place (the index
  `haiway_jobs_name_statuses` replaces `haiway_jobs_names`, and `haiway_jobs.status` has a
  statistics target of 1000): a database created before has to be recreated.
- `hash()` of a `State` calls the hash of each value directly, up to 15% faster than in 0.71.0, more
  so the more attributes it has; values with no hash of their own and containers holding them are
  hashed as before.
- `==` of two instances of a `State` takes a value both hold as the very same object as equal
  without comparing it when it is a `str`, `int`, `bool`, `None`, `bytes`, `tuple`, `frozenset`,
  `frozendict` or a `State`. A `float` and instances of subclasses and other classes are still
  compared, so a NaN stays unequal to itself.
- `to_mapping(recursive=True)` converts the mapping returned by the `to_mapping()` of a value it does
  not know itself, as `to_json()` already did: the `State`s, dataclasses and containers within it are
  converted instead of being returned as they are.

### Fixed

- A try cut by the shutdown of a jobs runtime which ends without a result past the deadline of its
  claim - for example its body cleaned up for longer than the time left - is released as a failed
  try which timed out (`detail` `"TimeoutError"`, retried while the job has tries left), the same as
  a try cancelled by its time limit. It was released as a return, which arrives late and records
  nothing, so the attempt stayed open without an outcome. A try which ends without a result before
  its deadline is still given back uncounted.
- A try cut by the shutdown of a jobs runtime whose body ignores the cancellation and returns a
  result finishes the job, before or after its deadline, like a late result while the runtime is
  open. Its result was dropped and the job ran again, repeating its side effects.
- `Jobs.query` on Postgres with a `names` filter no longer reads the whole history when a status
  is rare or absent for those names (950 ms at 5M jobs measured for one name): each name and stored
  status is read on its own from the new index `haiway_jobs_name_statuses`, which replaces
  `haiway_jobs_names`, so a page reads at most names × stored statuses × `limit` index entries (and,
  when `pending` or `claimed` is asked alone, the pending jobs of those names). A
  page with many names and no status filter reads more than before (150 names, `limit=1000`: about
  2 ms before, 76 ms now at 1.2M jobs). Page limits are written into the statements, so a generic
  plan no longer assumes a tenth of the table, and the statistics target of `haiway_jobs.status` is
  1000, so the claim keeps its index when ANALYZE misses the pending jobs.
- The Postgres docs note that the `command_timeout` of the pool given to `migrate_postgres_jobs`
  bounds each migration as well.
- Reading the signature of a callable which is not a Python function (a class, a builtin, a
  descriptor) no longer deadlocks when the hash of its owner, run by the cache of signatures, reads
  another signature: the cache takes no lock.
- The conversion of values to basic values used by `Meta` walks a snapshot of the items of a mapping,
  as the conversion of `State` already did, so code run by converting a value can no longer change
  the mapping under the walk.
- Exceptions raised by `ctx.scope` exits, scope tasks, `gather`, event subscriptions, jobs,
  `Disposables`, `ContextDisposables`, `Subprocess.running`, `TemporaryDirectory` scopes and file
  access no longer keep themselves alive through the frames they were raised from. Such an
  exception, with its traceback and everything its frames hold, is freed as soon as it is dropped
  rather than at the next garbage collection.
- The guides and the `haiway` skill cover `TemporaryAccessing`, `Directory.access`,
  `TemporaryDirectory.access`, partial reads with `File.read(start=..., length=...)`,
  `Subprocess.snapshot()` and `SubprocessMarker`, and when to use `TemporaryDirectory` and
  `Subprocess` over `tempfile` and `asyncio` subprocesses.

## 0.71.0

Breaking changes are marked **Breaking:** under Changed. Job databases of Postgres created by 0.70.x
have to be recreated, custom job stores have to be updated, and `Paths`, `FileReading` and
`asynchronous` change as described below.

### Added

- [Temporary directories](docs/features/file-access.md#temporary-directories): `TemporaryDirectory`
  creates a private directory when its scope is entered and removes it, with its contents, when the
  scope exits, on success, failure or cancellation. It is created in the current working directory,
  read when the scope is entered, unless `parent` is given; the system temporary directory is not
  used. Optional initial text or binary files, `write` creates a new file exclusively and `copy`
  copies a file or a directory tree into it, one operation at a time. A failed `write` or `copy`
  rolls back what the call created. A cancelled or timed-out caller stops its operation: one still
  queued never starts and a running copy stops and is rolled back. Leaving the scope stops every
  queued or running operation in the same way, a running write completes. It requires POSIX.
- [Subprocesses](docs/features/processes.md): `Subprocess.running(...)` starts a process bound to a
  scope, exposing asyncio stdin, stdout and stderr streams with explicit environment and descriptor
  inheritance. Scope exit stops the process group and the descendants it finds, including on
  cancellation; there is no separate `terminate()`. Once the program has been reaped its process
  group is never signalled again, so only members of its process tree proven by a snapshot or, on
  Linux, by the marker of the scope are killed. `SubprocessException` is final. A failure of the
  cleanup is raised when the scope body succeeded, and logged when the body raised or the scope was
  cancelled. It requires POSIX.
- [`File.read`](docs/features/file-access.md#reading-a-byte-range) takes `start` (default `0`) and
  `length` (default `None`, up to the end of the file) to read a byte range. A range reaching past
  the end returns the bytes the file has, a range the platform rejects, such as a negative `start`,
  raises `FileException`. Every read depends only on its own range.
- [`TemporaryDirectory.access`](docs/features/file-access.md#temporary-directories) and
  [`Directory.access`](docs/features/file-access.md#directoryaccess) open a file by its name within
  the directory, with the `create`, `exclusive` and `mode` of `Files.access`. Names must be relative,
  with no drive or root in any component and no component that is empty or made of dots and spaces
  alone (`..` included), the rule `TemporaryDirectory.write` and `copy` apply to their names as
  well. Symbolic links are refused at every component on POSIX; on Windows
  `Directory.access` checks the final component only, as `Files.access` does. A temporary directory
  opens the file from the directory it holds open, so it stays inside it even after the directory
  is moved; created files and folders are owner-only.
- `JobMissingException`, raised by `Job.result()` when the store does not hold the job, with the
  `name` and `identifier` of the job.
- `JobSummary.claimable`, the time from which a pending job can be claimed, `Missing` once the job
  is settled.

### Changed

- **Breaking:** the Postgres job store schema, version 1, is edited in place again, with no
  migration: `haiway_jobs` gains the `claimable` column and the `haiway_jobs_statuses` index, the
  claim index is `(name, claimable, identifier)` and `haiway_job_attempts` holds no deadline.
  Databases holding jobs created by 0.70.x have to be recreated. Opening the store checks only the
  version number, so it does not detect the old schema and fails on the first statement which
  touches a changed column.
- **Breaking:** a claim hands out the job which has been claimable the longest first, the smallest
  identifier among equal times, instead of the oldest created. A pending job is claimable from its
  creation, then from the deadline of each claim, unless a release gives it back, from the time of
  its retry or its return. Custom job stores have to follow
  [Custom Stores](docs/guides/jobs.md#custom-stores): `JobSummary` has the new required field
  `claimable`, `JobAttempt.deadline` and `JobAttemptRetried.retry` are removed, and `claiming` and
  `releasing` apply the rules of [late releases](docs/guides/jobs.md#deadlines-and-late-releases)
  below.
- Every attempt has a single deadline, the time of the claim plus the `time_limit` of its job. Past
  it the attempt counts as a try which timed out and the job is claimable again. A release which
  comes late - after the deadline, of an attempt which is not the last, or for a settled job - is
  recorded on its attempt instead of dropped. Only a result can settle the job then: it finishes a
  job which is still pending, a retry waiting included. A late failure or retry is recorded as
  failed and schedules nothing, a late return records nothing, and a late result of a job which
  already failed records nothing. A release for a cancelled job now ends its attempt only.
  `JobSummary.status` of a settled job is `"finished"` when any attempt ended finished, and
  `updated` follows it. See
  [Deadlines and Late Releases](docs/guides/jobs.md#deadlines-and-late-releases).
- A try which timed out gets no retry delay: the job is claimable again at the deadline of its
  claim, and the report of the try cancelled by its time limit reaches the store after that
  deadline.
- **Breaking:** `Job.result()` raises `JobMissingException` when the store does not hold the job, an
  evicted in-memory job or a deleted row, instead of returning `Missing`. `Missing` now means that
  the job is pending only. Catch `JobMissingException` where the status of a job is reported, as in
  [Starlette](docs/features/starlette.md) and [FastAPI](docs/features/fastapi.md) examples.
- **Breaking:** `Jobs.spawn` raises `ValueError`, and stores nothing, for a `JobFunction` which is
  not the instance registered under its name, such as one made without `Jobs.register`. Registering
  an empty name, and a negative or `bool` `concurrency_limit` of `Jobs.scope`, raise `ValueError`
  instead of failing an assertion.
- `SystemExit` and `KeyboardInterrupt` raised by a job, its `retry_delay` or `retry_catching`, or by
  what the runtime runs for the try, propagate: the try counts as failed, retried at once while the
  job has tries left, claiming stops, the other running tries are given back, and the exit is raised
  out of `Jobs.scope` once the shutdown completes, in place of the cancellation. Before, it failed
  the job like any other failure which is not an `Exception`.
- A single claimer asks the store for one job at a time while fewer than `concurrency_limit` slots
  are taken, and starts the try at once. A slot is held until the outcome of the try is stored. A
  claim which the store does not answer within the shortest time limit of the registered jobs, at
  most 30 seconds, is given up and asked again. A release which the store fails is retried until the
  deadline of its claim, and for at least 5 seconds.
- The shutdown of `Jobs.scope` bounds its calls to the store: it waits for the running tries without
  a bound, then up to 5 seconds for the claims and releases in flight, cancels what remains and
  gives it 1 second more. What still runs is left running and logged, and its job stays claimed
  until its deadline passes, as after a crash. Entering a `JobsBinding` raises `JobsMissing` once
  the scope began to exit, while a binding entered before keeps working until the shutdown
  completes. See [Closing](docs/guides/jobs.md#closing).
- **Breaking:** Postgres: a cancellation leaving a `PostgresConnection.transaction()` block, also
  one raised by an expiring `asyncio.timeout`, terminates the connection instead of awaiting the
  rollback, and the server rolls the transaction back. The connection is dropped from the pool. A
  cancelled savepoint takes the enclosing transaction with it, so code which catches the
  cancellation inside an outer transaction can no longer use that connection, and committing it
  fails. The transaction duration is recorded with the outcome `terminated`. Outside a transaction
  nothing changes. Set `command_timeout` of `PostgresConnectionPool.of(...)`, or
  `POSTGRES_COMMAND_TIMEOUT`, to bound statements stalled on a dead connection. See
  [Transactions](docs/features/postgres.md#transactions).
- `Files.access` raises `FileException`, with the original error as `__cause__`, for a path the
  platform refuses, such as one with NUL, and for a missing working directory, where it raised
  `ValueError` or `OSError` before.
- **Breaking:** `Paths`, the result of `PathTraversing`, is a `State` with `files` and `directories`
  instead of a `NamedTuple`. Construct it with keywords, `Paths(files=..., directories=...)`, and
  read the fields by name: unpacking, indexing and positional construction no longer work. Custom
  `PathTraversing` implementations have to return it that way.
- **Breaking:** a custom `FileReading` is called with the keywords `start` and `length`, so it has
  to accept them, as `lambda *, start, length: ...`; see
  [Custom Implementations](docs/features/file-access.md#custom-implementations).
- **Breaking:** a function run by `@asynchronous` no longer sees the context of the caller: it runs
  in an empty context, so `ctx.state(...)` does not resolve there. Pass the required state as
  arguments. The submission is made from an empty context as well, so an executor thread started for
  it cannot retain the scope of the caller.
- Redaction of a `TypedDict` key marked `Sensitive` covers the whole attribute holding it, also when
  the `TypedDict` sits in a set or a mapping key, and uses `<redacted>` unless the attribute has a
  `Sensitive` marker of its own.
- Disposables: the cleanup after a failed or cancelled entry completes through repeated
  cancellations, and its own failure is raised in place of the entry failure, or logged at the error
  level when the entry was cancelled. `Disposable.__aexit__` takes its arguments positionally.
- **Breaking:** the `available` property of `DefaultValue` is removed.
- `Paginated.items` keeps a tuple it is given as it is, a tuple subclass included, where a subclass
  was copied into a plain tuple before.

## 0.70.2

### Fixed

- A field with validators or verifiers accepts a default of `Missing` and skips checks for it
  only with an explicit `Missing` union alternative, directly or through a type alias.
  0.70.1 also allowed this when another alternative matched `Missing`, including `Any`, custom
  classes and literals. Checked fields with `Any | None`, `int | Any`, `Literal[1, Missing]` or
  `Literal[1] | Literal[Missing]` are marked required in signatures without a default, and refuse
  a default of `Missing`. Omitting such a State field supplies `Missing` to ordinary validation
  and verification, which may accept, replace or reject it. Fields without validators or
  verifiers are unchanged.

**Breaking change since 0.70.1:** an existing `Annotated[int | Missing, Verifier(f)]` without a
default was marked required before 0.70.1. Since 0.70.1 it is optional, and its verifier no longer
sees `Missing`. 0.70.2 keeps that behavior. When the last validator maps a real input to `Missing`,
the verifiers are also skipped if the union explicitly includes `Missing`.

## 0.70.1

### Fixed

- An optional attribute with validators or verifiers is accepted again:
  `Annotated[int | Missing, Verifier(f)] = Missing` no longer fails with "defaults to Missing, which
  its annotation does not accept". When the union under the `Annotated` has `Missing` as an
  alternative, `Missing` is accepted as the default, when left out and when passed, and is never
  given to a `Validator` or a `Verifier`. The last validator's result of `Missing` also skips the
  verifiers. A `TypedDict` value follows the same rule; omitting a key still requires it to be
  non-required (`NotRequired` or `total=False`). A non-variadic `Function` parameter needs a
  default to be omitted; passing `Missing` selects a declared default, if present, before
  validation. The JSON schema is that of `int | Missing`. See 0.70.2 for the correction to which
  alternatives count.

## 0.70.0

### Added

- `Jobs.cancel(identifier)` cancels a job in the job store, from any process sharing it, and returns
  the `JobSummary` of the job after the operation, `Missing` when the store does not hold it. A
  cancelled job is settled: never claimed again, its status is `"cancelled"`, `Job.result()` raises
  the new `JobCancelledException` and `Jobs.handle` still returns its handle. A running attempt is
  not stopped, its release is ignored and its result discarded. Cancelling is idempotent and leaves
  a finished or failed job unchanged.
- `Jobs.cancel_requested()` is an opt-in checkpoint for a running job: one fetch of the job from the
  store of the runtime running it, true when it was cancelled or the store no longer holds it.
- `Jobs.binding()` returns a `JobsBinding`, an opaque, reusable, nestable context manager which
  binds the runtime of an open `Jobs.scope` to the current context, for servers and tasks running
  outside of it. Entering it, or using one already entered, after the scope exited raises
  `JobsMissing`.
- `Jobs.query(identifiers=...)` filters by job identifiers.
- `JobSummary.cancelled` and the derived `JobSummary.updated`, the time of the last change of
  state.
- Store interface: `JobCancel`, `JobCancelling`, `JobCancelled`, `JobsStoreSession.cancelling` and
  `JobsStoreSession.cancel`.

### Changed

- **Breaking:** `JobStatus` has the new value `"cancelled"`, which breaks exhaustive matches over
  it, and `JobFetchOutcome` has the new member `JobCancelled`.
- **Breaking:** `JobsStoreSession` has a new required field, `cancelling`. Custom job stores have
  to implement it, skip cancelled jobs in `claiming` and ignore their releases in `releasing`.
- The Postgres job store generates `uuid7` identifiers, as `InMemoryJobsStore` does.
- Cancelled jobs count as settled for the limit of 256 settled jobs of `InMemoryJobsStore`.
- **Breaking:** the jobs operations of a closed runtime - `Jobs.spawn`, `Jobs.handle`,
  `Jobs.query`, `Jobs.cancel`, `Job.result()` - raise `JobsMissing` instead of reaching a closed
  store.
- **Breaking:** the Postgres job store schema, version 1, gains the `cancelled` column and the
  status `cancelled` in `haiway_jobs`. It is edited in place, with no migration, since no database
  holding jobs existed before; databases created by 0.68 or 0.69 have to be recreated.

## 0.69.0

### Changed

- **Breaking:** `Annotated` must be the outermost annotation of a `State` attribute, a `TypedDict`
  key, a `Function` parameter or a `Function` return. The qualifiers `Required`, `NotRequired`,
  `ReadOnly` and `Final` may wrap it or sit directly inside it - `Final[Annotated[int, X()]]` and
  `ReadOnly[Annotated[int, X()]]` on a `State` attribute, `Annotated[Final[int], X()]` and
  `Annotated[NotRequired[int], "d"]` as a `TypedDict` key. Nested in a union
  (`Annotated[int, ...] | None`, `Optional[Annotated[...]]`), a container element
  (`list[Annotated[...]]`), a `Callable` parameter or result, a generic type argument
  (`Box[Annotated[int, ...]]`) or a `type` alias of an `Annotated` used that way, it raises
  `TypeError`. Before this release a nested `Validator`, `Verifier`, `Sensitive`
  (`Annotated[str, Sensitive] | None`) or `Specification` took effect; only `Description` (missing
  from the schema) and `Alias` (unusable) were dropped. Move the
  markers to the whole value: `Annotated[str | None, Sensitive]`,
  `Annotated[int | None, Validator(f)]`. A validator which ran on an element of a container
  (`list[Annotated[int, Validator(f)]]`) moves to a validator of the whole value, or to a `State`
  element. A `type` alias of an `Annotated` as the whole annotation and an `Annotated` written over
  such an alias stay valid. The declaration of a type parameter - a `TypeVar` bound, its constraints
  or its default, also through a `type` alias of an `Annotated` - accepts an `Annotated` and ignores
  it, with no error. An `Annotated` nested inside a bound (`T: list[Annotated[...]]`), which used to
  be accepted, now raises `TypeError`. A recursive `type` alias whose value is an `Annotated`
  (`type Tree = Annotated[list[Tree] | int, ...]`) raises too, as its reference to itself is nested.
- **Breaking:** the `Validator`s and other markers of an `Annotated` in the bound, the constraints
  or the default of a type parameter no longer take effect. Before this release a validator in a
  bound, in the constraints or in a default ran on the fields of the class which were not
  specialized. The bound, constraints and default are checked as the bare types.
- **Breaking:** `Required`, `NotRequired`, `Final` or `ReadOnly`, written directly
  (`list[Final[int]]`) or through a `type` alias, in a nested position, such as an element of a
  container, raises `TypeError`, "Unsupported annotation". A qualifier alias as the whole annotation
  (`type A = Final[int]`) works as before. Before this release a nested qualifier was accepted, both
  written directly and through an alias.
- A `TypeError` raised while the annotation of a `State` field, a `TypedDict` key, a generic type
  argument or a `Function` parameter or return is resolved carries notes (`__notes__`), innermost
  first, naming where it was found. The error is a plain `TypeError`. Errors a `Function` raises
  before resolving an annotation - an untyped argument, an `Alias` on a positional-only or variadic
  parameter, an `Annotated` generator return - carry none.
- **Breaking:** a bare generic `type` alias of an `Annotated` or of a qualifier used as the whole
  annotation (`x: PA`) stands for its parameter defaults (PEP 696), then its bound or constraints,
  then `Any`. Before this release the defaults were not applied: with `type PD[T = int] = Annotated[T, X]`,
  `x: PD` meant `Any` and now means `int`.
- **Breaking:** `Function` validates the return value when the return annotation is `Annotated`, or
  a `type` alias of one; for a coroutine function, and a `functools.wraps` wrapper of one, the
  awaited result. A return which was not checked before may now raise `ValidationError`.
- **Breaking:** an `Annotated` return of a generator or async generator function raises `TypeError`
  when the `Function` is created.
- **Breaking:** an `Alias` on a positional-only, `*args` or `**kwargs` parameter of a `Function`
  raises `TypeError` instead of having no effect.
- **Breaking:** `Jobs.spawn` validates the argument of the job, with its type and its `Validator`s
  and `Verifier`s, and raises `ValidationError` for a refused one. A `State` of another class with
  the same shape as the argument class is refused; it used to be stored and decoded as the argument
  class. What the validators return is discarded and the raw argument is stored, so they run twice
  on the same raw input - at spawn and at execution - and never on their own output; they have to
  be deterministic and free of side effects. A refusal at execution fails the job
  without retries and is recorded with the exception type only.
- **Breaking:** a field of a `State` named `attribute_annotations` is refused with `TypeError`, as
  one named `json_schema` or `from_mapping` is. It used to be accepted.
- **Breaking:** `haiway.attributes.Attribute` lost the `redaction=` parameter of its constructor, and
  `Attribute.redaction` is no longer a `str | None` but an internal redaction value derived from the
  annotation. The construction and the `redaction` of an `Attribute` are not meant for use outside
  Haiway.
- `llms.txt` is removed: the agent skill in `skills/haiway` is the reference for coding agents.

### Added

- Extras: the items of `Annotated` which Haiway does not consume are kept in the order they were
  declared, with no effect on validation, serialization, schemas or equality of `State` instances,
  for libraries defining their own markers.
- `State.attribute_annotations(name, /)` and `State.attribute_annotations(name, kind, /)`: the
  extras of a field by its declared name, optionally only the instances of `kind`. An unknown name
  raises `KeyError`.
- `Function.attribute_annotations(name, /)` and `Function.attribute_annotations(name, kind, /)`: the same for a parameter, variadic ones included,
  or `"return"` for the return annotation.
- A guide, [Annotations and Attribute Introspection](docs/guides/annotations.md): the rule of
  `Annotated`, the markers Haiway reads, the extras API and the rendering of `Sensitive` values,
  with an example for library authors.
- A specialized generic `type` alias of an `Annotated` or of a qualifier works as the whole
  annotation (`type P[T] = Annotated[T, X]`, `x: P[int]`). The arguments bind by the parameter order
  of the alias, and its defaults, unused parameters and `*Ts` are supported. A wrong number of
  arguments raises `TypeError`, `takes N type arguments`.
- Jobs: the argument and the result of a registered job may be
  `Annotated[SomeState, Validator(...)]` or carry other markers. They run on direct calls and in
  the runtime.

### Fixed

- The name of a positional-only parameter can be passed through `**kwargs` of a `Function`, as in
  Python.
- `Sensitive` keys of a `TypedDict` are now hidden when rendering: `str()`, `repr()` and
  `format_str` of the `State` show their redaction instead of the value, wherever the `TypedDict`
  sits in the attribute.

## 0.68.1

### Fixed

- The wheels of 0.68.0 failed to build for Linux and the release was not published to PyPI:
  `[tool.uv] required-version` asked for uv 0.13.12, while cibuildwheel builds the Linux wheels with
  the uv of its build image (0.13.5). The range starts at 0.13.5 again. 0.68.1 is the first release
  on PyPI with the changes of 0.68.0.

## 0.68.0

### Added

- Jobs: work registered by name that runs detached from the scope which spawned it, with its state
  kept in a store. `@Jobs.register` registers a coroutine function taking one `State` argument and
  returning a `State`, with an optional `name` (the `__name__` of the function by default), a
  `time_limit` of one try (3600 seconds) and the retry settings `retry_limit`, `retry_delay` and
  `retry_catching`. Calling a registered job runs the function directly, in the current context,
  with nothing stored. Registration goes to a registry of the process: a duplicate name raises
  `ValueError`, and a runtime runs the jobs registered in the process whenever it claims.
- `async with Jobs.scope(store=..., concurrency_limit=2)` opens the runtime for its body and yields
  `None`; jobs run in a context copied when it is entered. Inside the block
  `await Jobs.spawn(job, argument)` stores the argument as JSON and returns a `Job`,
  `await Jobs.handle(identifier)` returns the `Job` of a stored job whatever its status or
  `Missing`, and `Jobs.query(names=..., statuses=..., pagination=...)` returns a
  `Paginated[JobSummary]`, oldest first, with a limit of 1 to 1000, and raises `TypeError` for a
  single `str` as `names` or `statuses`. The three raise `JobsMissing` outside a block, and a
  `concurrency_limit` has to be at least 0. `concurrency_limit=0` makes the runtime
  spawn only: it never claims, and the jobs it spawns run in other runtimes sharing the store, for
  example worker processes. `Jobs` is not part of the context state, the runtime binds it
  separately. Closing the scope runs its shutdown to the end even when the task is cancelled again
  meanwhile, and raises the cancellation after it.
- A `Job` has an `identifier`, a `name` and `await result()`, which does not wait: it returns the
  result as the store holds it now, or `Missing` while the job is pending or when the store does not
  hold it - poll it to wait. A failed job raises `JobException` with the `detail` of the failure,
  the qualified name of the exception type, never its message. A stored result which does not
  decode raises `JobDecodeFailure`, a name which is not registered in the process `RuntimeError`.
  `typed(job)` narrows the result type and raises `TypeError` for a job of another name. The status
  of a job, `"pending"`, `"claimed"`, `"failed"` or `"finished"`, is derived from its last attempt
  in `JobSummary.status`, next to `name`, `identifier`, `attempts` and `created`. There is no
  cancellation of a job.
- Each try runs in a `ctx.scope` of its own, named after the job, with a deadline of `time_limit`
  after the claim. `time_limit` and a retry delay are at most `MAXIMUM_TIME_LIMIT` (365 days), a
  `time_limit` or a numeric `retry_delay` out of range raises `ValueError` at registration and a
  delay a callable returns out of range fails the job with `ValueError`. A failed try which is
  retried is given back to the store and claimed again by any runtime once its delay passed; a
  claim which expired without a release counts as a try, and a job claimed once its tries are used
  up fails with `TimeoutError` without running. An argument which does not decode is never retried.
  Closing stops claiming and gives the running tries back to the store (`JobAttemptReturned`): they
  are not counted as tries and another runtime can claim the jobs at once; a claim in flight is
  given back as well. The store never hands one job to two claims at once, but a job can run more
  than once - after a crash, or a result which reached the store past the deadline, and
  concurrently only when a try ignores its cancellation or blocks the event loop past its deadline
  - so job bodies should be idempotent. Every claim has a runner identifier of its own,
  `JobAttempt.runner`, and only that claim may release the job.
- `ctx.scope(..., links=...)` takes `ObservabilityLink` values (exported from `haiway`): a scope
  entered with links starts a new trace of its own and refers to the linked scopes. The logging
  backend writes one INFO record for each link, OpenTelemetry starts a new root span with span
  links. `ObservabilityLink.current()` captures the link to the current scope and raises
  `ContextMissing` outside one. `Jobs.spawn` inside a scope records a link to it as the origin of
  the job, and each try runs in a new trace linked to the spawner; no argument or result goes into a
  link or a log record.
- `InMemoryJobsStore()` works within one process and keeps every pending job but only the 256
  settled ones which settled last. `PostgresJobStore(pool)` never removes jobs, and
  `migrate_postgres_jobs(pool, timeout=300.0)` (in `haiway.postgres`) keep jobs in the
  `haiway_jobs` and `haiway_job_attempts` tables, shared by every runtime on the database. Stores
  keep arguments and results as JSON text and never decode them. A store which cannot hold the
  content of an argument or a result raises `JobContentRejected` from recording or releasing:
  `Jobs.spawn` passes it on, and a job whose result is rejected fails with the detail
  `JobContentRejected` without running again. `PostgresJobStore` raises it for JSON text which
  `JSONB` cannot hold (such as `\u0000`) and for values over its size limits.
- A custom store is a `JobsStore(opening=...)` yielding a
  `JobsStoreSession(recording=, claiming=, releasing=, fetching=, querying=)`. Each operation takes
  one record and returns one type: `JobSpawn`, `JobClaim`, `JobRelease` (with the outcome
  `JobFinish`, `JobFail`, `JobRetry` or `JobReturn`), `JobFetch` (returning `JobResult`, `JobError`,
  `JobPending` or `Missing`) and `JobQuery`. The store has to keep the `origin` it records and
  return it as `JobRequest.origin`, count in `JobRequest.attempt` the tries but not the claims
  given back with `JobReturn`, which are claimable at once. These types, with their protocols,
  `JobRequest`, `JobAttempt`, the attempt ends and `MAXIMUM_TIME_LIMIT`, are imported from
  `haiway.context.jobs`.
- Stored arguments and results are decoded with the classes of the running code: keys the class does
  not define are skipped, while a required field added without a default breaks decoding of older
  data.
- The runtime logs failures of its own operations with the exception type only, never arguments,
  results or exception messages; the scopes of a job log what the job raised like any `ctx.scope`.
- `ServerContext(jobs_store=...)` of `haiway.starlette` and `haiway.fastapi` runs the runtime in the
  lifespan, after the disposables, with an `InMemoryJobsStore` by default, and
  `jobs_concurrency_limit` (2) sets how many jobs run at once, `0` for a process which only spawns.
  The lifespan applies the presets of the context around the runtime, so a preset named after a job
  prepares the scope of each of its tries.
- `Jobs`, `Job`, `JobFunction`, `JobException`, `JobSummary`, `JobStatus`, `JobAttempt` with the
  attempt ends, `JobsStore`, `InMemoryJobsStore`, `JobsMissing`, `JobDecodeFailure` and
  `JobContentRejected` are exported from `haiway`.
- `PostgresConnectionPool` takes `connection_reset` (`"full"` by default, `"minimal"` skips the
  reset query on release; recommended for the pool of a job store) and exposes `connection_limit`.

### Known issues

- On macOS with CPython 3.14.10, 3.15.1 and 3.15.2, a peer resetting connections can leave asyncio
  unable to open new connections in the process (`File descriptor N is used by transport`,
  CPython gh-161076, fixed upstream but not in these releases). It is not caused by haiway and does
  not affect Linux.

### Removed

- **Breaking:** `ctx.spawn_background`, `BackgroundTaskGroup`, `ContextTaskGroup.background_run` and
  `ctx.shutdown_background_tasks`. Work which has to outlive the scope that starts it is a
  job now. Nothing of haiway itself used them; code depending on them has to move.

### Changed

- **Breaking:** a custom `ObservabilityScopeEntering` has to accept the keyword argument
  `links: Sequence[ObservabilityLink]`.
- **Breaking:** `ctx.spawn` and `ContextTaskGroup.run` called outside of any scope raise
  `ContextMissing` and close the coroutine they were given, instead of starting it.
- Tasks spawned while the disposables of a scope are being prepared or disposed belong to the
  enclosing scope and are joined with it.
- `ServerContext.lifespan` yields inside the declared and prepared state and the presets of the
  context, so code running within it sees them through `ctx.state` and `ctx.scope` presets. It used
  to run outside of every context scope.
- A `cache` with an external store called outside of any scope awaits the write of the value in
  place instead of spawning it.
- Cheaper context access: `ctx.state` (~122 → ~84 ns), `statemethod` called on the class (~320 →
  ~213 ns) and on an instance (~130 → ~100 ns), discarded `ctx.log_*` (~230 → ~144 ns) and
  discarded `ctx.record_*` (~307 → ~181 ns). The level gate of the backend is resolved once per
  scope; a `level_checking` may offer `binding(scope)` (`ObservabilityLevelBinding`) to supply it
  directly. Changes of the stdlib logger level still apply to the next log.

### Migration

Detached work started with `ctx.spawn_background`, and anything which used `BackgroundTaskGroup`,
`ContextTaskGroup.background_run` or `ctx.shutdown_background_tasks`, becomes a registered job:
declare it with `@Jobs.register` (the argument and the result are `State`s), open the runtime around
the application with `async with Jobs.scope(store=InMemoryJobsStore())` - or pass `jobs_store=` to
`ServerContext` - and start the work with `Jobs.spawn` inside it. Work that has no `State` argument,
or that is started from another thread, can stay a plain `asyncio` task owned by the module that
starts it, since `Jobs.spawn` needs the runtime bound in the context. Code which called `ctx.spawn`
outside of any scope has to enter one first, or it gets `ContextMissing`.

A job is not retried by default: it runs once per claim. A claim lost to a crash is not run again
either: the next claim fails the job with `TimeoutError`. Write jobs with retries to be idempotent,
since a retry can run after a try which was lost. Give a job `retry_limit` to retry failures. Using
the jobs API outside a `Jobs.scope` raises `JobsMissing`. The default `concurrency_limit` of
`Jobs.scope` is 2, and `0` makes a process spawn only. A custom `JobsStore` imports its interface
from `haiway.context.jobs`.

## 0.67.0

### Changed

- The JSON Schema of a State describes the strict form it writes, regardless of the extra spellings
  decoding converts. A `bool` is `{"type": "boolean"}`, where it was an `anyOf` also naming `0`, `1`
  and `"true"`/`"false"` in any case. A `StrEnum` and an `IntEnum` list their values alone, without
  the names of their members, and an `IntEnum` is a plain `integer` enum. A mapping with enum keys
  constrains `propertyNames` to the values alone. Decoding is unchanged: it still reads those
  spellings.
- `datetime`, `time` and `timedelta` have a `pattern` of the spelling they are written in, where
  they were plain strings - no `format` fits a datetime or time with no offset, or a negative or
  fractional duration. `bytes` has a padded base64 `pattern` besides `contentEncoding`, and a `UUID`
  (and a `UUID` key) the lowercase hyphenated `pattern` besides its `format`. The State still reads
  the other spellings it did - a date alone for a `datetime`, a `time` without seconds, a `UUID`
  without hyphens.

## 0.66.0

### Changed

- `DefaultValue` is made by `Default`, `DefaultFactory` and `DefaultEnv` only: its constructor no
  longer takes `resolve`, `available` and `constant`, which could describe a default which is
  neither there nor constant. `available` and `constant` are read as before.
- haiway has no runtime dependencies: `typing-extensions` is no longer required. When it is
  installed (the `opentelemetry` and `fastapi` extras bring it), its `TypedDict`s are recognized as
  before; every other form it provides is the one of `typing` on Python 3.15.
- `to_json` writes compact JSON, with no space after `,` and `:` (`{"a":1,"b":[1,2]}`), where it
  wrote `json.dumps`'s default `", "` and `": "` - shorter payloads, written faster. With `indent`
  the output is as before. Code comparing the exact text of the output has to follow.
- An instance which was never initialized - made with `__new__`, or with an `__init__` which did not
  delegate - raises `TypeError: ... is not initialized` for `to_json`, `to_mapping`,
  `to_basic_object`, `hash`, `==` of two instances and `copy.deepcopy`, as `updating` always did.
  They treated it as an instance with no attributes before: it was written as `{}`, hashed and
  compared equal to every other one. This also keeps another thread from reading an instance which
  is being initialized while only some of its attributes are bound: it reads all of them, or raises -
  every value is bound with a release store and read with an acquire load on the free-threaded
  build, wherever an instance is made (the constructor, `updating`, `from_json`, `from_mapping`,
  `validate` and `copy.deepcopy`), and plain accesses with the GIL.
- Several `Validator`s, or several `Verifier`s, on one attribute run one after another in the order
  they are declared, each given what the previous one returned - where only the last of each was
  kept, silently, so `Annotated[int, Validator(a), Validator(b)]` ran `b` alone. Validators run
  before the base validation and verifiers after it, whichever is declared first; declarations
  nested through `Annotated` or a `type` alias run inner first. A `Verifier` has to return the value
  - what it returns is what the attribute holds, a verifier returning `None` stores `None`.
- A State refuses a key which is no attribute with one message, wherever the key is given:
  `Unexpected attribute 'x' for Name` from the constructor and `updating()` as well as from
  `validate` and `from_mapping`, where the first two said `Name has no attribute 'x'`. The
  constructor and `updating()` find all of the keys at once and list them sorted by name,
  `Unexpected attributes 'a', 'b' for Name`; `validate` and `from_mapping` report the first one. The `TypedDict` message,
  `Unexpected key 'x' for Name`, is unchanged.
- `Attribute` and the attribute annotations (`IntegerAttribute`, `ObjectAttribute`, ...) refuse
  assignment after they are made. The annotations hold what an attribute is declared with besides
  its type - alias, description, specification, meta, redaction, whether it is required and its
  verifier - in a single `AttributeMetadata`, which is the only place an `Annotated` is read. The
  `alias`, `description`, `specification`, `meta`, `redaction` and `required` properties are read
  as before, but the constructors of the annotations take `metadata=AttributeMetadata(...)` in
  place of the `alias=`, `description=`, `verifying=`, `required=`, `specification=`, `meta=` and
  `redaction=` keywords, and `verifying` is now `metadata.verifying` - `None` when no verifier is
  declared.
- The `__SPECIFICATION__` of a State which cannot be represented using json schema is no longer
  kept next to a `__SERIALIZABLE__` flag: both are derived from the one specification the class
  holds, if any. Reading them behaves as before - `__SPECIFICATION__` raises a `TypeError` for such
  a class. `__ALIASES__` is gone, `__ALLOWED_FIELDS__` is a mapping of each key an attribute can be
  given under to its name.
- The JSON schema of a State is made to agree with the validation of a JSON document - it no longer
  refuses what the State accepts, and refuses more of what the State refuses. Where it was relied on:
  - `required` lists an attribute only when it can't be left out. One accepting `Missing` - `Any`,
    `object`, `X | Missing`, an unspecialized type parameter - is no longer listed, which is also
    how `inspect.signature` of the class reads it. An annotation holding a `Validator` or a
    `Verifier`, at any level, is never taken as accepting `Missing`, as either may refuse it.
    `Missing` is not an alternative of a union
    anymore (it was `"type": "null"`, which validation refuses): `int | Missing` is `integer`.
  - A fixed tuple states `minItems` and `maxItems`, a tuple with an unbounded part `minItems` for
    the elements around it.
  - A set no longer states `uniqueItems`, which refused a document with a repeated element that is
    read as a set all the same.
  - `datetime`, `time` and `timedelta` no longer state a `format` - they are written without an
    offset, or with a sign when negative, which `date-time`, `time` and `duration` don't allow - and
    `Path` no longer states `format: path`, which is no standard format.
  - A mapping with keys other than `str` states `propertyNames` for `int`, `bool`, `UUID`, enum and
    `Literal` keys.
  - A `Literal` of enum members is written as their values.
- A `Literal` holding a value with no JSON form - a plain `Enum` member or `bytes` - leaves the State
  without a schema, where `json_schema()` failed with a bare `TypeError` on the raw value and
  `serializable=True` accepted the class. With `serializable=True` such a class is refused when it
  is created.
- `NotRequired[T]` on an attribute of a State which has no default is refused with a `TypeError`
  when the class is created. It was listed neither as required in the schema nor accepted as
  omitted by validation, which still required the value.

- **Breaking:** validation of the plain types is stricter, and no string is parsed into a number
  anymore:
  - `bool` accepts `True`/`False`, the ints `0` and `1`, the floats `0.0`, `-0.0` and `1.0` and
    `"true"`/`"false"` in any case. Any other int (`2`, `-1`) was `True` before, and is refused now,
    as is any other string and any other float.
  - `int` accepts an int (not a `bool`) and a float which is a whole number up to 2**53, and refuses
    every string, where `"5"` was read as `5` (and `"1_0"`, `" 1 "` and the digits of any script
    with it). Floats which are not whole numbers, `NaN`, infinities and those beyond 2**53 are
    refused. `float` refuses strings - `"nan"`, `"inf"`, `"1_0.0"` and `"1.5"` were read before.
  - `IntEnum` refuses `bool` (`True` was read as the member of `1`) and numeric strings (`"1"`), and
    reads a float which is a whole number up to 2**53 as the int it equals, as `int` does (`1.0` is
    the member of `1`). A member is read by its value first, by its name second - a value always wins
    over a name. A `StrEnum` reads the same way. An `int` `Literal` reads such a float as the int
    too (`Literal[1]` given `1.0` holds `1`), including the int values of `IntEnum` members within
    it, and a float never matches a `bool` literal.
  - A union reads a whole float as it reads its int: the alternatives which take the float as it is
    win first, then the alternatives which take the int as it is, then the conversions in the order
    they are declared. `bool | int` gives `1` for `1.0` and `IntEnum | int` gives `1`, not a member.
    The int only chooses the alternative - it validates the value as given, so a `Validator` of it
    receives the float.
  - `Set[T]` accepts sets and sequences (`list`, `tuple`) only, and refuses mappings, dict views,
    generators, iterators, `str` and `bytes` - and `collections.abc.Set` implementations other than
    the built-in `set` and `frozenset`.
  - `date` refuses a `datetime`, which is an instance of it. `datetime | date` and `date | datetime`
    read an ISO string as the first alternative which reads it - `"2026-01-02"` is a `datetime`
    for the first, a `date` for the second.
  - `bool | int` and `int | bool` keep `1` an `int` and `True` a `bool`: a value which is accepted as
    it is wins over one which would convert, whichever is declared first. Of `bool | IntEnum` a
    `1` and a `1.0` are read as `True`, while an `IntEnum` member is kept.
- **Breaking:** the keys of a mapping are read from the spelling `to_json` and `to_basic_object`
  write them as, and from no other: `int` keys as canonical decimal integers (no sign `+`, spaces,
  underscores, leading zeros or other scripts), `float` keys as JSON numbers, `bool` keys as
  `"true"`/`"false"` (lowercase), `None` as `"null"`, a `Literal` key as the spelling of its value,
  an enum key as a value, a number or a name, and the infinities and `NaN` of `float` keys as the
  `"inf"`, `"-inf"` and `"nan"` written for them (not the `Infinity`/`NaN` of `json.dumps`). A
  `float` key beyond what a float holds (`"1e400"`) is refused.
  Two keys which convert to one (`Mapping[int, str]` given `{"1": "a", 1: "b"}`) raise a
  `ValidationError` at the second, where it replaced the first silently.
- **Breaking:** the JSON Schema agrees: `bool` is `anyOf` a boolean, `0`/`1` and the words in any
  case; an `IntEnum` is `anyOf` its values and the names of its members, a `StrEnum` takes the names
  next to the values; `propertyNames` of `int`, `float`, `bool`, `None`, `Literal` and enum keys
  state the exact spellings.
- **Breaking:** a mutable plain default - a `list`, `dict`, `set` or `bytearray`, or a subclass of
  them, also as `Default(value)` - raises `TypeError` when the class is created, as every instance
  would share it. Use `DefaultFactory(list)`, `Default(factory=...)` or an immutable value
  (`()`, `frozenset()`, `Map()`).
- **Breaking:** the JSON a State writes and reads is strict. `to_json` - the native writer, with
  `indent` and with a custom encoder class alike - raises `ValueError` for an infinite or `NaN`
  float value wherever it is: an attribute, an `Any`, a nested container, a set or the value of a
  mapping, where `Infinity` and `NaN` were written, which no strict JSON parser reads.
  `from_json` and `from_json_array` refuse the constants `NaN`, `Infinity` and `-Infinity` and a
  number beyond what a float holds (`1e400`) anywhere in the document, a key skipped by
  `ignore_extra` included. A custom `decoder` class is given `parse_float` and `parse_constant`
  hooks which do that, and has to accept and keep them; a decoder overriding `decode` refuses them
  itself or not at all. Float mapping keys keep the `"inf"`, `"-inf"` and `"nan"` spellings both
  ways. `to_mapping`, `to_basic_object` and `from_mapping` work on Python values and keep infinite
  and `NaN` floats.
- **Breaking:** `Map` and `Meta` write and read JSON strictly. `to_json` writes compact JSON, with
  no space after `,` and `:`, and raises `ValueError` for an infinite or `NaN` float value, where
  `Infinity` and `NaN` were written. `from_json` refuses the constants `NaN`, `Infinity` and
  `-Infinity` and a number beyond what a float holds (`1e400`) with `ValueError`. The keys are
  still written by `json.dumps` as they are, unlike the keys of a State.
- **Breaking:** a `bool` variant is no `int` variant, and a `datetime` variant no `date` variant, to
  the variance of a generic State: `Box[bool]` is not a subclass of `Box[int]` - also through union
  arguments, `Box[int | None]` - and `Box(value=True)` is not an instance of `Box[int]`, so a
  `Box[int]` attribute refuses a `Box[bool]` instance. Neither direction relates `bool` and `int`
  for a contravariant parameter. Instances, subclass checks and mappings agree now, and round trip.
- `to_json` and `to_basic_object` raise `ValueError` for a mapping holding two keys of different
  types which are written the same (`{1: "a", "1": "b"}`, `{True: 1, "true": 2}`), where one of
  them was kept silently, or both written for `to_json` natively. `str` keys which only differ as
  lone surrogates are not covered.
- `==` of a State with something which is no State returns `NotImplemented`, so the other operand
  decides (`instance == mock.ANY` is true). Two States of different classes are still never equal.
- A `Callable[P, R]` attribute of a specialization (`Handler[[int], bool]`) is checked against the
  signature it was given, as `Callable[[int], bool]` is, and a type parameter which is not
  specialized and has constraints takes any one of them (`class Con[T: (int, str)]` refuses
  `1.5`). Such an attribute is no longer left out of `required` and the signature.
- The hash of an instance agrees with `==`: equal instances holding a `Map`, a `UserDict` or a
  mapping proxy and a `dict`, a `frozenset` or a dict view and a `set`, a `UserList` and a `list`,
  `bytes`, a `bytearray` and a `memoryview`, alone or within tuples, lists and mappings, hash the
  same. **Behaviour change:** the hash of an instance holding a `list`, `dict`, `set` or
  `bytearray` (under `Any`, `object` or a custom attribute) now takes what it holds into account,
  so it changes when that is mutated and a `set` or `dict` holding the instance no longer finds it
  - it was left out before. Typed attributes convert those to immutable values; prefer them. A value held anywhere in an instance which raises while it is hashed - an instance
  which is not initialized above all, or an object with a `__hash__` raising `TypeError` - raises;
  only a value with `__hash__ = None` is left out.

### Fixed

- A `bool` attribute given a `str` subclass whose `lower` returns something else than a `str` crashed
  the interpreter, as the validation called the `lower` of the value and read its result as text. The
  text is compared as it is stored now, ignoring the case of ASCII letters, with no code of the value
  running - the spellings accepted are the same. A `datetime`, `date`, `time` or `Path` subclass whose
  `isoformat` or `as_posix` returns no `str` made `to_json` write garbage or crash, and
  `to_basic_object` return what it returned; both raise a `TypeError` now.
- Reading JSON ran code of the user while the document was still being read, and again when the
  document was refused and read once more. A State was taken to run none whatever its fields held,
  so a `Validator`, a `Verifier`, a default factory or an `__init__` of a State nested in a tuple, a
  set, a `TypedDict` or a union ran in the middle of the read - for a document which then failed on
  an attribute after it, twice. Whether reading a class runs code of the user is told in one place
  from its plan - it is constructed natively, and every attribute is validated without code of the
  user and has a default which is always the same - and the attributes which do are kept as the
  document spells them until it has been read through, whatever they nest. A document which is not
  JSON runs no such code now, one which is accepted runs it exactly once, in the order of the
  attributes rather than the order of the keys, and one which is refused runs exactly what
  `cls.validate(json.loads(text))` runs, and never any more. The failure of that code is reported at
  its attribute the way validating the instance reports it - `from_json_array` words it
  `from json array` as before - rather than by reading the document again with the standard library.
- A key which is not an attribute, validated into a State through the general path, left no error set
  when the hook reporting it returned instead of raising, and `signature_fits` dropped the error of a
  flag whose truth value failed. Both are reported.
- Within a free-threaded interpreter a class was reachable, through `__subclasses__` or the garbage
  collector, before its plan was installed, and another thread could read the plan or the size of
  its instances while they were being written. The plan and the call of the class are published once
  everything they need is written, and read with a load which pairs with it. Nothing changes for an
  interpreter with the GIL.
- A recursive `type` alias, `type Json = Mapping[str, Json] | int`, compiled the alias again for each
  level of nesting a validated document reached, so the memory used grew with the deepest one. The
  alias within itself refers to the alias, which has one compiled description whatever the depth.
- Converting an iterable which is not a `Sequence`, a `set` under `Any` say, or a mapping which is not a `dict`, walked the
  object itself while the elements were converted, which failed with a `RuntimeError` for one which
  was changed meanwhile, by the conversion or by another thread. It is walked from a snapshot.
- Reading the first path of an attribute from several threads at once - `Model._.field` or
  `Model._.items[0]` on a free-threaded build - could give each of them a path of its own, so paths
  of the same attribute were not identical. The first one made is kept and given to all.
- The variances of the parameters of a generic State are published as a whole when worked out, where
  they were filled in place, and a thread reading them meanwhile could find a part of them.
- `to_mapping()` turned a `bytearray` or a `memoryview` into a list of integers, where `bytes` stays
  as it is - bytes-like values are all kept as they are, the way `to_basic_object()` encodes all of
  them as base64.
- `typing.ReadOnly` (PEP 705), in a `TypedDict` or on an attribute, failed with
  `Unsupported annotation of 'typing.ReadOnly[int]'`. It is resolved as the type it qualifies and
  changes nothing in the schema.
- A State with an attribute accepting `Missing` listed it in the `required` of its schema, where
  `from_json("{}")` accepted it left out.
- A `Literal` of enum members put the members themselves in the schema, which can't be written as
  JSON.
- `isinstance` against a specialization (`Box[date]`, `Box[Set[int]]`) agrees with validation: a
  `datetime` is no `date`, and only a `set` or `frozenset` is a `Set`.
- A `float` given an int too large for it is a `ValidationError` with a `ValueError` cause, where
  the cause was an `OverflowError`.
- An `IntEnum` key is read as a member, then as the number of a member, then as a name - an enum
  with a member named like the value of another read the wrong member before.
- A `None` key of a mapping is read back (`Mapping[None, int]` round trips), and so is a `Literal`
  key written as a number (`Mapping[Literal["a", 1], int]`).
- A State built from a list whose elements were converted into objects the garbage collector tracks -
  a custom class with a `validate`, through `Sequence[X]`, `tuple[X, ...]` or a fixed tuple, by the
  constructor, `validate`, `updating` or `from_json` - was left untracked itself, so reference
  cycles through it were never collected. It is tracked now - earlier releases leaked the same way.
- `AttributePath` (`State._.x`) no longer asserts the annotation of an attribute with `isinstance`:
  reading and updating a `Literal`, `Any` or `X | Missing` attribute raised `TypeError`, and an
  update refused a value which construction converts (an `int` for a `float`) with an
  `AssertionError`, which `python -O` skipped, so it behaved differently. An update validates as
  construction does, and its `ValidationError` names the whole path from the root (`.inner.x`,
  `.many[0].x`). A value given to an object which is no State along the path, a dataclass, is taken
  as its own `__replace__` or assignment takes it. `AssertionError` remains for a root, or a subject
  along the path, of the wrong type.
- Free-threading: a `set` changed by another thread while it was given for validation raised
  `Set changed size during iteration`. It is copied under its lock before it is iterated.
- JSON Schema: the `$anchor` names are unique in the whole document. Two recursive aliases of one
  shape (`int | Sequence[...]`) and same-named recursive classes of different modules shared one,
  and a `$ref` resolved to the wrong subschema. A recursive State embedded several times is defined
  once and referenced, and `tuple[()]` is `{"type": "array", "maxItems": 0}`, which was invalid
  against the metaschema. `ArraySpecification` gained `maxItems`.
- `x: int = Missing` raises a `TypeError` saying the attribute defaults to `Missing`, which its
  annotation does not accept, and to annotate it with `| Missing`, where it blamed `NotRequired`.
- `Literal[..., Missing]` attributes can be omitted, as validating `Missing` against them
  succeeds: they are no longer `required` in the signature of the class. Whether an attribute can
  be omitted is read from the compiled validation itself now, where it was worked out again
  beside it.
- A key which is an `int` or a `float` of a class with a `__str__` of its own - a mixed-in
  `class E(int, Enum)` - is spelled as the plain number (`"1"`) in `to_basic_object` and
  `to_json`, as `json.dumps` spells it, where it was spelled by `str()` (`"E.A"`). `IntEnum` and
  `StrEnum` keys are spelled as before.
- A `State` holding another one in a set, a `frozenset` or another container the extension does not
  walk itself is converted by `to_mapping` as it is within a tuple, list or mapping: an override of
  `to_mapping` on the nested class is not called in any of them, where it was called in those only.

## 0.65.1

### Fixed

- A generic State refers to itself by its own parameters, `children: Sequence[Tree[V]]` within
  `class Tree[V](State)`, where the class failed with a `KeyError` when it was created - and a
  variadic one, `Sequence[Row[*Ts]]`, with a `RecursionError` when it was specialized. It is the
  same reference `Self` makes: `Tree[V]` stands for `Tree` in the class which is not specialized and
  for `Tree[int]` within it, also for `Pair[K, V]`, `Row[*Ts]` and `Handler[P, R]` given their own
  parameters in the order they are declared. Any other specialization of a generic within its own
  declaration - `Pair[B, A]` within `Pair[A, B]`, `Nest[Sequence[V]]`, `C[int]`, or a variadic one
  such as `Row[*Ts, int]` within `Row[*Ts]` - is refused with a `TypeError` when the class is
  declared, also where it is made through a generic alias, where it failed with a `KeyError` or a
  `RecursionError`.
- A quoted annotation of a generic State is evaluated with the type parameters of the class in
  scope, where `children: "Sequence[Tree[V]]"` of `class Tree[V](State)` failed with
  `Cannot resolve annotation of Sequence[Tree[V]]`.
- A State referring to itself through a `type` alias, `type Forest = Sequence[Tree]` of
  `class Tree(State): children: Forest`, resolves the alias to the class being created, where
  evaluating the alias failed with a `NameError` since the class was not defined yet. So does a
  generic alias whose type parameters stand for the own parameters of the class,
  `type Forest[V] = Sequence[Tree[V]]` used as `Forest[V]`. Other parameters of a generic alias are
  not bound to their arguments - one is looked up by name among the parameters of the class - and
  a variadic or `ParamSpec` generic alias is not supported. An undefined name within an alias is
  still reported as a `NameError`, naming the alias.
- A `Mapping` or `TypedDict` entry which failed validation while a garbage collection was due raised
  `SystemError: ... returned NULL without setting an exception` instead of `ValidationError` - in the
  constructor, `validate`, `from_mapping`, `updating` and `from_json` alike. The text of the key was
  made with the failure still pending, which let the collection report and clear it. The failure is
  now taken before the position is built. A key which cannot be printed no longer hides the failure
  either: the position reads `[<unprintable>]` then.

## 0.65.0

### Added

- `State.from_mapping`, `State.from_json` and `State.from_json_array` take a keyword-only
  `ignore_extra` flag. When set, keys which are neither an attribute name nor an alias are skipped
  instead of refused, in every nested plain State, sequence, mapping, tuple, union and TypedDict the
  decode reaches - but not below a class with its own `__init__` or `validate`, which decide for
  themselves and validate what they nest without the flag. JSON values of unknown keys of plain
  States read natively are walked over without being built. The constructor, `updating()`,
  `__replace__` and `validate` keep refusing unknown keys, a class with a `validate` of its own is
  handed the value unchanged, and a validator which decodes on its own does not inherit the flag.
  In a union an alternative which takes the value as it is wins first, flag or not; among the rest
  the first which validates wins, and with the flag that can drop data - list the most specific
  alternative first, or tell them apart with a `Literal` attribute. An object which repeats a key
  after an alternative of a union has failed is left to the standard library with the flag as it is
  without, so the last value of the key decides, and a skipped integer of more than 640 digits is
  left to it too, which applies the limit of the interpreter.

### Changed

- A `TypedDict` attribute refuses a key it does not declare, with `Unexpected key 'x' for Name`,
  where it used to drop it silently - in every way a State is built: the constructor, `validate`,
  `updating()` and the decoding helpers. Only the decoding helpers can opt out with
  `ignore_extra=True`, which gives the previous behaviour; elsewhere the caller has to drop the keys
  itself. `closed` and `extra_items` of PEP 728 are not honoured: undeclared keys are refused, or
  dropped with the flag, never kept or validated against `extra_items`.
- Without the flag, `TypedDict | Mapping[...]` given undeclared keys selects the mapping, which
  keeps every key, where it used to pick the TypedDict and drop them.
- A TypedDict reads a dict subclass from a copy, as a State does, so a `__getitem__` or `__missing__`
  override - a `defaultdict`, say - no longer supplies values: a missing required key is reported.
- The stricter TypedDict applies wherever one is validated, not only when building a State:
  `Attribute.validate`, argument validation of functions and `isinstance` against specialized States.

### Fixed

- `State.from_json` and `State.from_json_array` call the `validate` of a class which declares its
  own, as `from_mapping` and a nested State do, instead of reading the document natively around it.
- A tuple with an unpacked `*tuple[X, ...]` such as `tuple[Leaf, *tuple[int, ...]]` validates its
  elements, where it took the unpacked part for one more element. An unpacked fixed tuple such as
  `*tuple[int, str]` is spliced into the tuple likewise, and a tuple with more than one unbounded
  part is refused when the class is declared.
- A tuple with an unbounded part, such as `tuple[Leaf, *Ts]` of a generic State which is not
  specialized or one specialized with `*tuple[int, ...]`, is validated natively: its elements are
  validated like those of any other tuple, and its JSON schema lists the elements which lead it.
- The name of a specialized generic State spells its arguments in full, as they are written:
  `Box[list[int]]`, `Box[int | None]`, `Box[Literal['a']]` and `Box[*tuple[int, ...]]` where it read
  `Box[list]`, `Box[Union]`, `Box[Literal]` and `Box[tuple]`, and the signature of a `ParamSpec` as
  `Handler[[int, str]]`.
- A `TypeVarTuple` specialized with `...`, as in `Row[int, ...]`, is refused with a `TypeError`
  instead of being accepted and validating anything - an unbounded tuple is `*tuple[int, ...]`.
- A `TypeVarTuple` with an unbounded default, `class Box[*Ts = *tuple[int, ...]]`, binds it as it
  does when it is given, where it stood for anything.
- `Box[Unpack[tuple[int, ...]]]` and `Box[*tuple[int, ...]]` are one and the same specialization.
- `tuple[*tuple[int, ...]]` and `tuple[*Ts]` are read as `tuple[int, ...]` and `tuple[Any, ...]`
  are, and a bare `tuple` or `typing.Tuple` takes any elements where it took none - only
  `tuple[()]` is the empty tuple.
- A bare `Unpack[tuple]` or `Unpack[typing.Tuple]` within a tuple, as in
  `tuple[int, Unpack[tuple], str]`, is an unbounded part of anything, where it was refused or taken
  for an empty one - `Unpack[tuple[()]]` stays the empty one.
- `tuple[*tuple[Tree, ...]]` of a recursive `type Tree = int | tuple[*tuple[Tree, ...]]` resolves,
  where it failed with an `AssertionError`.
- An unpacked type alias, `*IntTuple` of `type IntTuple = tuple[int, ...]`, is accepted within a
  tuple, fixed or unbounded.
- A forward reference to a generic specialized with a class of the same name as another one,
  `"Box[Item]"` next to `"Box[Item]"` of a different `Item`, resolves to its own class instead of the
  first one resolved.

## 0.64.0

### Added

- `StateResponse` of `haiway.starlette` and `haiway.fastapi` answers with a `State`, or a sequence
  of them, written as the JSON body by `State.to_json`, with `application/json` as the media type
  unless given. The State is encoded where the response is built, so a value which fails to encode
  raises `ValueError` from the handler. The body carries the actual values, `Sensitive` attributes
  included. In FastAPI annotate the endpoint with `StateResponse`, as the return of a `Response` skips
  its serialization.

## 0.63.0

### Added

- `State` types take a `description` class keyword, as in
  `class AssistantConfig(Configuration, description="Settings of the assistant")`. It is kept as
  `__DESCRIPTION__` and written into the type's JSON schema, so it survives `python -OO` and a State
  nested in another one describes itself there. A `Description` on the attribute holding the State
  takes precedence, and a specialization of a generic keeps the description of its origin.

## 0.62.1

### Added

- `gather()` runs the given coroutines concurrently, without a limit of running tasks, returns their
  results in order and cancels the rest when one fails. See the concurrency guide.
- `skills/haiway` is an agent skill for users of Haiway - principles, rules and review checklist,
  style and immutability notes, a guide to easily overlooked helpers and extras, recipes for common
  problems, building blocks from state to features, integration usage and gotchas, project structure
  and tooling. Copy it into `~/.claude/skills/` or the `.claude/skills/` of a project.
- `ObservabilityLevelChecking` is exported from `haiway.context.observability`.
- `ContextPresets.preparing` tells whether entering a scope with the preset has anything to prepare.
- `haiway.postgres.observability` exports `IDLE_CONNECTIONS_ATTRIBUTES` and
  `USED_CONNECTIONS_ATTRIBUTES`, the attributes of the connection count gauge.

### Changed

- The Starlette and FastAPI `application(...)` factories take `exception_handler` - the handler of
  the `500` of an unhandled failure, nested below `ContextMiddleware` so its response carries the
  trace headers - in place of `exception_handlers` and `lifespan`. Handlers of other exceptions and
  status codes go in `exception_handlers` among the extra arguments, as in the framework itself, and
  already answer within the request scope; `Exception` and `500` do not belong there. The factories
  install the lifespan of the context alone - startup work is a disposable or belongs in an
  application built by hand, entering `context.lifespan(app)` within a lifespan of its own.
- `debug` of those factories defaults to `__debug__` instead of `False`.
- `ServerContext.request_state` is a property, not a method.
- `ContextMiddleware` writes the trace headers as the backend provides them, asserting they are valid
  header values, instead of leaving out an entry a header can not hold.
- `DefaultEnv(..., required=True)` with a fallback, and `Default` combining a factory with a value,
  are programming errors checked by assertions instead of `ValueError`.
- `Alias`, `Description`, `Default`, `Sensitive` and `Specification` are plain annotation objects
  again - copying one creates a new instance, and `Sensitive` can be assigned to.
- A scope entered with presets which carry static state only takes the synchronous path, like a
  scope without presets.
- `Map`, `Meta` mutators which always raise are typed `NoReturn`.
- `Paginated.__getitem__` with a slice is typed as `Sequence[Element]`.

### Removed

- `ExceptionHandling` of `haiway.fastapi` and `ServerContext.composed_lifespan()`.

### Performance

- The `operation_attributes` of Postgres operations without an error are shared instead of built for
  each call.

## 0.62.0

### Added

- `gather()` runs the given coroutines concurrently, without a limit of running tasks, returns their
  results in order and cancels the rest when one fails. See the concurrency guide.
- `URITemplate` is an immutable URI template following [RFC 6570](https://www.rfc-editor.org/rfc/rfc6570)
  which expands values into a URI (`expand()`) and matches a URI back into its parameters
  (`match()`, `matches()`). Matching holds every decoded value to the segment it was found in, so
  the template can guard lookups. Only a subset of the RFC is supported - `{name}`, `{/name}`,
  `{?a,b*}` and `{#name}` - anything else is refused when the template is created. See the
  helpers guide.

### Changed

- A `Literal` attribute accepts a value of the type of one of its values, not one which is merely
  equal to it: `Literal[1]` no longer takes `True` or `1.0`, and `Literal[True]` no longer takes
  `1`. A plain `str` or `int` given for a literal `StrEnum` or `IntEnum` member - what JSON carries
  of one - is accepted as that member instead of being kept as the plain value, and such a member
  given for the plain literal it is equal to (`Literal["a"]`, `Literal[1]`) is accepted as that
  plain literal - the attribute holds one of its literals either way.
- `AsyncQueue.enqueue()` may be called from another thread, like `finish()`, `cancel()` and
  `clear()` - it is handed over to the loop of the queue and takes effect there.
- A call handed over to the loop of an `AsyncQueue`, an `AsyncStream` or the events of a scope is
  handed over whenever it is made outside of that running loop, also when the loop is not running:
  it takes effect once the loop runs, and raises `RuntimeError` when the loop is closed. It used to
  run in place for a loop which was not running.
- Misuse of `AsyncQueue` and `AsyncStream` is a programming error checked by assertions instead of
  raised exceptions: a non-positive `limit` of a queue (was `ValueError`), `AsyncStream.send()`
  outside of the loop of the stream (was `RuntimeError`), and reading either of them
  (`is_finished`/`finished`, `pending_next()`, iteration) outside of its loop.
- `Paginated.items` is typed as `Sequence[Element]` - still a plain tuple - and indexing takes an
  `int` or a slice of them.

### Removed

- `StreamResponse` no longer warns about a server advertising an ASGI spec version below 2.4.
  The requirement stays, it is just not checked for each application.

### Fixed

- `from_json` resolves a union the way `from_mapping` does. An object given to a union of a
  `State` and an alternative accepting mappings (`Mapping[...]`, `Any`, a `TypedDict`, `Set[...]`)
  was read as the `State` by `from_json` alone, and an object repeating a key could be read as a
  later alternative than the one `json.loads` would have led to.
- `from_json` no longer writes into a freed instance when an object read as a `Mapping` of `State`
  values repeats a key - such a document is read the way `json.loads` leaves it, the last value
  of the key staying.
- A `State` holding a `Meta` is left to reference counting like any other acyclic instance - it
  used to stay tracked by the garbage collector.
- A malformed spec description given to the extension is refused with a `TypeError` instead of
  crashing the interpreter.
- A `Literal` mixing an enum member with the plain value it carries (`Literal[Code.ONE, 1]`)
  keeps a value of the very type whatever the order of the literals.
- `from_json` reads the document when an object of a union repeats a key after an alternative
  has already failed - which alternative fits is what `json.loads` leaves of it - also when the
  key is repeated within a value read as `Any`.
- A response stream recorded a consumer which went away mid-stream as a failure again - it is
  recorded as a disconnect, while a body failing with an `OSError` of its own stays a failure.
- `AsyncQueue.finish(clear=True)` and `aclose()` release a consumer which was handed an element
  also when the queue was finished already, so the element is not put back after the buffer was
  dropped.
- Reading the entries of a dictionary into an instance no longer looks attributes up while
  holding the lock of the dictionary, which a free-threaded build could let go of.

### Performance

- `validate` and `from_mapping` read a dictionary in one walk, without copying it first: up to
  30% faster for instances built from mappings, nested ones included, and close to 20% for large
  ones.

## 0.61.1

### Added

- `DefaultFactory(fn, *args, **kwargs)` creates a default produced by calling `fn` with the given
  arguments, replacing `Default(factory=lambda: fn(...))`.
- `DefaultEnv(name, ...)` reads a default from an environment variable and replaces
  `Default(env=..., mapping=..., default=...)`, which is removed. What happens when the variable is
  not set has to be stated: `fallback=` gives a value (`Missing` makes the value optional) and
  `required=True` raises, naming the variable. `DefaultValue` no longer stores the variable name.
- `AttributePath.serialized_components` returns the components of a path as found in serialized
  data (the output of `to_mapping`): a field is named by its `Alias` when it has one, mapping keys
  are strings and sequence or tuple indices are integers. `components` and `str(path)` keep
  returning Python attribute names. Queries and filters against stored data no longer have to
  resolve aliases on their own.
- `AttributePathComponent` requires a new `serialized()` method - custom implementations of the
  protocol have to add it.

## 0.61.0

### Native State

The C extension introduced as opt-in in 0.60.0 becomes the only implementation: it is the storage
of `State`, and validates every built-in annotation, updates, compares, hashes and
converts to mappings and JSON. There is no Python implementation of those any more. The extension
is built for Linux, macOS and Windows on CPython 3.15, and the test suite runs on each.

The extension is written to run without the GIL - its state is kept per module, it never holds a
borrowed reference into a container another thread could change, and it validates snapshots of
the inputs it is given - but it still requires the GIL: on a free-threaded interpreter, importing
it enables the GIL. Supporting the free-threaded build is left for a later release.

#### Breaking changes

- **Python 3.15 or newer is required.** 3.14 is no longer supported.
- **The compiled extension is required.** Wheels carry it (`cp315`, Linux, macOS and Windows);
  installing from the source distribution needs a C compiler. `HAIWAY_NATIVE` has no meaning any
  more.
- `Map` and `Meta` subclass the builtin `frozendict`, so they can't be mutated through the `dict`
  methods either.

  Migration: `isinstance(map, dict)` is `False` - check against `Mapping`. `{} | map` and
  `{} | meta` are plain `dict`s, as `dict.__or__` handles a `frozendict` itself.
- `State.__init__` refuses to initialize an instance a second time, and a `State` instance can't be
  rebound through `object.__setattr__`.
- **A `State` class can't be changed once it is created** - assigning or deleting an attribute of
  the class raises `TypeError`, also through `type.__setattr__`. Replacing the descriptor of an
  attribute hid the value of every instance, and an `__init__` assigned later was passed over.

  Migration: declare methods and class variables in the class body, or set them from
  `__init_subclass__` of an attribute-less base, which runs before the class is complete. A class
  decorator can no longer add to a `State`, and `mock.patch.object(SomeState, "method")` is
  refused - hold what a test replaces as an attribute and construct the state with it.
- **`Immutable` is removed** - a value which has to be validated, compared and serialized is a
  `State`, and a record holding what it is given as it is, a final, slotted class refusing
  `__setattr__` and `__delattr__` (equality and hashing by identity, and `copy`/`deepcopy` returning the
  instance itself, as `Immutable` had). Unlike `Immutable`, such a class can be rebound through `object.__setattr__`.
  `HTTPResponse`, `HTTPXClient` and `PostgresConnectionPool`, which change after they are made, are
  plain classes with `__slots__`, with the same constructors and methods.

  Migration: replace `class Record(Immutable)` with such a class, or with a `State` when the values should be
  validated. `Default(...)` markers become defaults of the constructor.
- **A `State` has a single base** - the `State` it refines, which declares no attributes (or the
  origin of a generic specialization), and `Generic` when it declares type parameters. Mixins and
  multiple inheritance are refused.

  Migration: share behavior through an attribute-less `State` base, and compose by holding instances
  as attributes.
- **`Missing` is a builtin PEP 661 sentinel, and `MISSING` is gone.** `Missing` is both the value
  and the type, the way `None` is: `value: int | Missing = Missing`. It stays the one instance when
  copied or pickled - the old `MISSING` did not, which lost it in a deep copy of a `State`.

  Migration: replace `MISSING` with `Missing` and `Missing()` with `Missing`; compare with
  `value is Missing`. The helpers `is_missing`, `not_missing` and `unwrap_missing` are gone -
  `value is Missing` and `value is not Missing` narrow the type on their own, and
  `default if value is Missing else value` takes the place of `unwrap_missing`. `Missing` is truthy, so `if value:` no longer tells it apart - nothing in
  Haiway relied on that. Within `match`, use a dotted name (`case haiway.Missing:`), as a bare
  `case Missing:` captures the value.
- The `validate` and `check` methods of the attribute annotations are gone - the compiled spec of
  an `Attribute` validates (`haiway.attributes.native.compile` and `validate`).
- **Function fields check that a value can be called the way the annotation says.** A
  `Callable[[int, str], None]` refuses a function of one argument, or one requiring a third, when
  the state is created instead of failing once it is called. A protocol whose only member is
  `__call__` is checked by that signature - every call it allows has to be one the value takes,
  so a parameter which may be given by name has to have the same name, and one which may be left
  out a default - where it accepted anything callable before, and a protocol of `__call__` alone
  no longer needs `@runtime_checkable`. Arguments left open - `...`, a `ParamSpec`, what follows
  `Concatenate`, `*Ts` - and the types of arguments are not checked. A partial is read as what it
  calls, given its arguments - `functools.Placeholder` ones are given by the call first, by
  position only - and its keywords, joined with those of partials around it. A bound method is
  read the same way, as what it calls given the object first - a partial held by a class
  included. A parameter given by position already, by a partial or as the object a method is
  bound to, refuses its name given again, even to `**kwargs`. `FunctionAttribute.arguments`, which was always empty, is replaced by
  `signature` - a `CallableSignature` or a `ProtocolSignature` read from the annotation, `None`
  when it accepts any call.
  Migration: fix the functions the check refuses - they could not have been called the way the
  annotation says.
- **`ContextObservability.record_log` takes the format arguments as one tuple** -
  `record_log(level, message, (first, second), exception=None)` - handing them on without
  unpacking and packing them again. Migration: wrap the arguments in a tuple; `ctx.log_*` are
  unchanged.
- **`Paginated.of` is removed** - the constructor takes the items by position, the same way
  `of` did: `Paginated(items, pagination=pagination)`. Passing `items=` by name keeps working.
  Migration: replace `Paginated.of(` with `Paginated(`.
- **An opened `File` belongs to the event loop which entered its context.** Using it, or exiting
  its context, from another loop raises `FileException`; once the context is exited it can be
  entered again on any loop. Operations of an open file run one at a time in the order they were
  started, ordered on the event loop instead of a lock, and one abandoned by cancellation keeps
  running until done - the next operation and closing the context wait for it. Migration: open a
  file within the loop which uses it.
- **`http.route` of a route served from a `Mount` carries the templates of the mounts leading to
  it** - `/api/users/{id}` rather than `/users/{id}`, so the routes of different mounts are no
  longer reported as one in traces and in the request duration metric. A route reached more than
  one way through the route table records no `http.route`. Dashboards and alerts keyed by the
  previous values need updating.
- **Invalid arguments raise instead of failing an assertion**, so an optimized build (`python -O`)
  no longer lets them through:
  - `Alias("")` and `Specification({})` raise `ValueError`.
  - A `Default` combining a factory with a value or a variable raises `ValueError`, and so does
    a mapping without a variable.
  - `Meta.of` raises `ValueError` for values given together with metadata (an optimized build
    dropped them), and `TypeError` for something which is not a mapping.
  - `AsyncQueue(limit=...)` raises `ValueError` for a limit which is not positive (an optimized
    build made a queue dropping everything).
  - A second consumer of an `AsyncQueue` or an `AsyncStream`, and sending to an `AsyncStream`
    from another event loop, raise `RuntimeError`.
  - `ConfigurationRepository.volatile` and `define` raise `TypeError` for arguments which are
    not configurations, or a value missing or given where it does not belong.

  Migration: catch the new exceptions instead of `AssertionError`.
- **`Meta` refuses keys which are not strings** in `validate`, `of`, `from_mapping` and
  `merged_with`, as `|` always did - a `TypeError`.
- `ConfigurationRepository.volatile` lists the configurations which loading accepts as the given
  class, compared by `isinstance` - it compared the names of the classes.

#### Added

- **Native `State`.** Instances hold their attributes inline, with no `__dict__` or `__weakref__`,
  and take the memory a `__slots__` object would. Creating, updating, validating a mapping and
  comparing an instance is 4 to 10 times faster than the Python implementation was, converting to a
  mapping, a basic object or JSON up to 100 times for large states, reading JSON 5 to 14 times.
  An instance proven unable to be part of a reference cycle - one holding scalars, tuples,
  frozensets, `Map`s, UUIDs and other such instances only - is left out of the collections of the
  garbage collector together with those containers, and is reclaimed by reference counting alone,
  however many are kept alive. Instances holding mutable objects, through `Any` for example, or
  containers nested too deep to check cheaply stay tracked.
- **Native validation of every built-in annotation**, with the messages the annotations have always
  raised with. The code of the user - a `Validator`, a `Verifier`, a class validating itself, a
  default factory - is what still runs in Python.
- **JSON in both directions.** `to_json`, `from_json` and `from_json_array` write and read the JSON
  without the intermediate Python objects, for the default `JSONEncoder` and `JSONDecoder` and no
  `indent`. A union of `State` classes is read without a second pass, and reading validates as it
  goes, running the code of the user only once the document is known to be right.
- `make native` rebuilds the extension.
- `make benchmark-http` measures the HTTP client - responses, the facade and the HTTPX backend -
  against `httpx2` alone, through its `MockTransport` (`benchmarks/http_benchmark.py`).

#### Changed

- **The build backend is `setuptools`**, as no backend of `uv` compiles C. `uv` stays the tool for
  everything else.
- **UUIDs, dates, times and datetimes convert faster.** `to_json` and `to_basic_object` spell them
  natively - exactly as `str` and `isoformat` do - for the exact types, naive or, for datetimes,
  in UTC, so a state holding them converts about a third faster. Times with a timezone, datetimes
  in other timezones and subclasses keep their own spelling.
- **The HTTP client costs less per request.** The facade reads the URL of a request once for what
  it records, and a streamed body hands its chunks over with fewer frames.
- **Scopes cost less to enter and exit.** A nested scope is about 28% cheaper and a root scope
  about 23%, reading the context no longer raises on a miss, and `ctx.spawn` skips the type checks
  of a plain coroutine function, so a request handled through Starlette or FastAPI costs about 10%
  less. `make benchmark-scope` measures the context (`benchmarks/scope_benchmark.py`).
- **A log nobody keeps costs half as much.** `Observability` takes an optional `level_checking`,
  asked before a log, event, metric or attributes are passed on; the logger and OpenTelemetry
  backends provide it, so a `ctx.log_debug` with `DEBUG` turned off returns in about 210 ns instead
  of 460 ns, without formatting its arguments - also when logging out of any scope.
- **Validating a mapping costs less.** A dictionary given for a `State` attribute skips the Python
  `isinstance` hook of the class, a str or int of an enum is looked up by value instead of calling
  the enum, and an int key is spelled natively by `to_basic_object` and `to_json` - validating a
  mapping is 12 to 42% faster, and converting a `dict[int, ...]` about 4 times (`to_basic_object`)
  and 12 times (`to_json`) faster.
- **`ctx.updating` merges into the state current when it is entered**, as `ctx.scope` does, instead
  of the state current when it was called. Entering it where it was made behaves the same.
- `ctx.log_warning` and `ctx.log_debug` accept any `BaseException`, as `ctx.log_error` does.
- **Tasks spawned within `ctx.disposables` are joined before the disposables are released**, and
  cancelled together with a failing body - they belonged to the enclosing scope and could outlive
  the resources they used. Leaving `ctx.disposables` now waits for them.
- **A failed task is logged when it fails**, not only once its scope ends, and a scope keeps at most
  32 errors of its tasks - the rest are counted in the message of the raised `ExceptionGroup`. A
  scope living long, a server for instance, held every failure until it ended.
- `make coverage-native` measures the line coverage of the native extension by the tests. CI runs
  Bandit, and the whole suite on the free-threaded build with the GIL off.

#### Fixed

- **A generic `State` keeps the metadata of an annotated type parameter** - in
  `value: Annotated[T, ...]` a `Sensitive` marker, an `Alias`, a `Description` and the validators
  were ignored, so a `Sensitive` value was printed in `repr` and in logs. Present since generic
  states were introduced.
- **A type parameter of a generic `TypedDict` or class is validated** - bound to its argument
  without resolving it, it was taken as is, and `Required[T]`, `NotRequired[T]` and `Final[T]`
  around a parameter validated nothing.
- **A collection of a type parameter validates its elements** - in a generic `State` or `TypedDict`,
  `Sequence[T]`, `Mapping[K, T]`, `Set[T]`, `list[T]` and the other collections of a parameter
  accepted elements of any type once specialized, so `Holder[int]` took `["one"]`.
- `ctx.disposables` releases its disposables with the failure of a task spawned within it, or with
  the cancellation of joining them - they were released as if the body succeeded, so a disposable
  committing on success committed.
- `cache` and `cache_externally` return a coroutine function - `retry` over a cached function
  never retried, and `throttle` over one refused it.
- `asynchronous` wraps a function annotated with names declared after it - the annotations were
  read eagerly, raising `NameError`. The wrapper carries the attributes of the function through
  `functools.update_wrapper`, so its `__annotations__` are those of the function - the return
  annotation is no longer rewritten to a `Coroutine`.
- A finished `AsyncQueue` or `AsyncStream` raises its finish reason with the same traceback on
  every call - raising the same instance again extended its traceback each time.
- `escape_controls`, and the formatting of logs with it, escapes the Unicode line and paragraph
  separators (U+2028, U+2029), which split a record into lines as a line feed does.
- `Alias`, `Description`, `Default`, `Sensitive` and `Specification` can be copied, returning
  themselves as other immutable values do - `copy` and `deepcopy` raised `AttributeError`.
- No private API of the standard library or CPython is used any more: the default cache key, the
  resolution of generic aliases, callback protocols and forward references, and the lazy
  compilation of aliases in the extension (`PyMutex` instead of CPython's internal atomics) use
  public interfaces. A test guards against reintroducing them.
- `State.updating`, `validate`, `__replace__` and `__deepcopy__` carry docstrings, and the
  protocols used in public signatures of the helpers (`CacheClear`, `FileReading`, `FileWriting`,
  `PathTraversing`, `MQMessageAcknowledging`, `MQMessageRejecting` and the `Configuration*ing`
  protocols) are exported from `haiway.helpers`.
- An event subscription made after its scope began closing - from a task spawned within it -
  completes at once instead of waiting forever.
- The observability backend learns a scope ended when resetting its context fails, as for an async
  generator holding a scope closed from another task.
- The error of a task which the body awaited and reraised is no longer chained as its own cause.
- A scope cancelled again while it disposes what it prepared before failing or being cancelled
  waits for that disposal to complete - it went on while the disposal ran detached.
- `process_concurrently` keeps only the tasks still running - it held every task it spawned until
  the source was exhausted.
- A cached function called while disposables are prepared or disposed writes its result to the
  cache in place - spawning the write failed, and the result was lost to the error.
- A synchronous `@retry` logs the failure it retries with its traceback, as the asynchronous one
  does.
- Validating a `State` from a dictionary reads a snapshot of it, so a validator changing the
  dictionary does not change what the later attributes are read from.

- A validator or verifier of a union alternative runs once for a value - it ran a second time when
  the value matched the alternative but failed its validation, and its error was reported twice.
- A mapping whose `items()` does not yield pairs of a key and a value is read through its keys, as
  it always was outside of a union, rather than crashing the validation of a union holding a
  `Mapping`.
- `@asynchronous` submits its calls from an empty context, so a thread the executor starts for one
  never keeps the context of the caller - on the free-threaded build threads inherit it, which kept
  the state of the first scope using it alive for as long as the thread lived.
- A class variable of a `State` declared under `from __future__ import annotations` is told from
  an attribute - `ClassVar[...]` as text was read as an annotation which is not supported. A bare
  `ClassVar` is one as well.
- `updating` an instance which was never initialized (`State.__new__`) is refused when it would
  carry a value over - it returned an instance missing the attributes which were not given.
- The Starlette `ContextMiddleware` no longer records a `WebSocketDisconnect` as a failure of the
  connection - it is withheld while the scope is left and reraised, as `ClientDisconnect` is.
- The Starlette `ContextMiddleware` leaves out a trace header it can not send - a name which is not
  an HTTP token, or a value which is not printable ASCII - instead of failing the response.
- The Starlette `ContextMiddleware` escapes control characters of the requested path in the name of
  the scope and in `url.path`, so a request can not forge lines of the records.

## 0.60.0

### OpenTelemetry integration

The OpenTelemetry bridge was reviewed against the OpenTelemetry specification and semantic
conventions. Telemetry now lands where backends expect it - at the cost of a few changes in what is
exported. No public signature was changed incompatibly.

#### Breaking changes

- **Events and exceptions are exported as log records, not span events.** OpenTelemetry deprecated
  the span event API (`Span.add_event`, `Span.record_exception`) in favor of log based events.
  `ctx.record_*(event=...)` now emits a log record with `event_name`, the severity of its level and
  the scope context. A failed scope emits one `exception` log record. Logging with `exception=...`
  and then raising the same exception reports it once. Nothing is added to `span.events` any more.

  Migration: make sure the logs signal is exported and ingested by your backend (the `configure()`
  path does this, `autoconfigure()` uses whatever logger provider you installed). Dashboards, alerts
  or queries reading span events named after your events or `exception` must read log records
  instead - filter on `event_name`, and correlate with the span through `trace_id` and `span_id`.

- **Failed span status carries the exception type only.** The status description was
  `TypeName: message` and is now `TypeName`; the new `error.type` span attribute holds the same
  value. The message may carry sensitive data - it is available on the `exception` log record.

  Migration: alerts matching the status description text should match `error.type` or the exception
  log record instead.

- **Instrumentation scope is `haiway`, not the service.** The tracer, meter and logger are named
  `haiway` and carry the Haiway version. The service stays identified by the resource
  (`service.name`, `service.version`, ...).

  Migration: queries or views filtering on the instrumentation scope name (`otel.scope.name`,
  `scope_name`) must use `haiway`, or better the resource attributes.

- **`service.instance.id` defaults to a random UUID** instead of the process id, which collided
  across containers.

  Migration: none needed. Pass `instance=` to `configure()` for a stable identifier.

- **Log attribute `scope.name` is now `haiway.scope.name`**, so it does not read as the
  instrumentation scope name in backends.

  Migration: update log queries filtering on `scope.name`.

#### Added

- **Scope kind.** `ctx.scope(..., kind=...)` takes a `ScopeKind` - `"internal"` (default),
  `"server"`, `"client"`, `"producer"` or `"consumer"` - exported from `haiway` and `haiway.context`
  and available as `ContextIdentifier.kind`. The OpenTelemetry bridge maps it to the span kind.
  Starlette and FastAPI request scopes are `"server"`.
- **Route based server span names.** A `server` span is renamed `{method} {route}` once
  `http.request.method` and `http.route` are recorded, and `{method}` for an unrouted request. The
  raw path no longer ends up in span names (it stays in `url.path`); the scope name itself, and so
  logger output, is unchanged. Migration: span name based filters and dashboards for HTTP requests
  now see `GET /users/{id}` instead of `GET /users/12345`.
- **`make benchmark-otel`** and `benchmarks/opentelemetry_benchmark.py` measure the bridge against
  the logger backend.

#### Messaging

- **RabbitMQ publishing is traced and measured.** Each publish runs in a `producer` scope named
  `publish {destination}` with `messaging.*` attributes, injects the trace context into the message
  headers (explicit `attributes` win over a header of the same name), and records
  `messaging.client.operation.duration` and `messaging.client.sent.messages` - a publish which did
  not complete, cancelled ones included, is reported with `error.type`. Migration: none required;
  consumers on other stacks read `traceparent` from the headers.
- **Settling a message records an event.** `acknowledge()`, `reject()` and `async with message`
  record a `messaging.settle` event within the current scope - `ack` at debug level, `reject` at
  info level - with the system, queue, routing key, delivery tag, body size and the plain settle
  options. No scope is opened for the processing. `MQMessage` accepts an optional `source`
  (`MQMessageSource`) for custom queue adapters to describe their messages the same way. Migration:
  none required.

#### Semantic conventions

- **`error.type` is the exception class `__qualname__` everywhere.** The HTTP client used the class
  `__name__`, which differs for nested classes.
- **HTTP client events use `url.full`** instead of `url`. Migration: update queries on the
  `http.request`, `http.response` and `http.request.error` events.
- **Postgres no longer records the adapter method as `db.operation.name`**, which the database
  conventions reserve for what the database was asked to do (`SELECT`, ...). The adapter method
  (`fetch`, `fetch_one`, `execute`, `acquire_connection`) moved to `haiway.postgres.operation`.
  Migration: queries filtering `db.operation.name` on adapter method names must use
  `haiway.postgres.operation`.
- **`db.client.connection.count` is split by `db.client.connection.state`** instead of `state`.

#### Security

- **Unknown HTTP methods are bounded.** The request method is chosen by the caller and is a
  dimension of the request metrics and part of the server span name. A method outside the standard
  set is now recorded as `_OTHER` (span name `HTTP`), with the received value in
  `http.request.method_original` on the span, so a caller can not create unbounded metric series or
  span names. Migration: queries for custom methods must use `http.request.method_original`.
- **Scheme relative URLs are redacted.** The HTTP client recorded `//user:password@host/...` with
  its userinfo, as it recognised only `scheme://` URLs - and one quoting `https://` in its path
  slipped past the check as well. Userinfo is now replaced with `REDACTED` for those too.
- **`server.address` is read only from the authority of the URL itself.** It was taken from any
  `://` in the URL, a relative URL quoting another one in its path or query included
  (`/login?next=https://other.example`), which recorded a host the request was never addressed to
  and let the content of a path pick the values of a metric dimension. Migration: none required;
  relative URLs record no `server.address`, as documented.
- **Websocket spans are named after the route** - `WS /rooms/{room}` - instead of the requested
  path, which holds identifiers and tokens more often than not.
- **Exceptions are reported once across nested scopes**, not once per scope they travel through:
  each scope hands what it reported on to its parent.
- **Logged values from untrusted headers are bounded** - a malformed `traceparent` is truncated
  before it is warned about, in addition to being escaped.
- **Messages of exception causes are redacted in exported stack traces.** The chain of causes of an
  exception - what the integrations wrap with `raise ... from error`, a database driver message
  quoting a value of a statement among them - is exported by type and frames, with the messages
  replaced by `<redacted>`. The message of the exception itself is exported as it is. Migration:
  diagnose from the types and frames of a cause, or log its message yourself where it is safe to.

#### Changed

- Attribute and event sanitizing is skipped for spans which are not recording (sampled out).

#### Known limitations

- Exporters are gRPC only - `OTEL_EXPORTER_OTLP_PROTOCOL` is not honored.
- Some integration attributes still deviate from the semantic conventions: HTTP client events carry
  an unprefixed `duration`, and connection metrics have no pool name.
- RabbitMQ consuming records settle events only - the message carries the trace context of the
  publisher in its headers, but a scope nested within the one of the consumer loop stays in the
  trace of that loop.

### Native State (opt-in)

A C extension takes over the storage, validation, updating, equality, hashing, conversion to
mappings and JSON of `State`. The pure Python implementation is the default and stays complete -
nothing changes unless `HAIWAY_NATIVE=1` is set, which uses the extension and fails, rather than
falling back, when it is not built. Both implementations run the same test suite on Linux, macOS and
Windows with Python 3.14 and 3.15.

#### Added

- **Native `State`** (`HAIWAY_NATIVE=1`). Instances hold their attributes inline, with no `__dict__`
  or `__weakref__`, so an attribute can't be rebound through `object.__setattr__` either. Creating,
  updating, validating a mapping and comparing an instance is 4 to 10 times faster, converting to a
  mapping, a basic object or JSON up to 100 times for large states. Attribute reads and request
  handling are unchanged, and an instance is slightly larger than one with slots.
- **JSON in both directions.** `to_json`, `from_json` and `from_json_array` write and read the JSON
  without the intermediate Python objects, for the default `JSONEncoder` and `JSONDecoder` and no
  `indent`. Anything else - another encoder or decoder, a value with no native spelling, a malformed
  or unusual document - is handled by the Python implementation, which also reports every error.
- `make native` rebuilds the extension, `make test-native` runs the tests against it.
- Wheels carry the extension (`cp314` and `cp315`, Linux, macOS and Windows), the source
  distribution compiles it when there is a compiler and goes without it otherwise.

#### Changed

- **The build backend is `setuptools`**, as no backend of `uv` compiles C. `uv` stays the tool for
  everything else.
- `State.__init__` of the native implementation refuses to initialize an instance a second time,
  and reports a key which is not an attribute after the values before it were validated, not ahead
  of them. The Python implementation is unchanged.
- `Map` and `Meta` subclass the builtin `frozendict` where Python has one (3.15), so they can't be
  mutated through the `dict` methods either. They stay `dict` based on 3.14.

  Migration: `isinstance(map, dict)` is `False` on 3.15 - check against `Mapping`. `{} | map` and
  `{} | meta` are plain `dict`s, as `dict.__or__` handles a `frozendict` itself.

### Generics

- **Type parameter defaults (PEP 696).** A defaulted parameter may be left out of a specialization,
  and an unspecialized generic stands for its defaults, so `Box(value="x")` fails validation when
  `Box` is `class Box[T = int](State)`. A parameter without a default stands for its bound, or for
  anything, as before.
- **Variadic parameters (PEP 646) and parameter specifications (PEP 612)** are specialized and
  validated position by position, and given to a generic attribute of another generic class.
- **Variance** is honored when declared, and inferred for parameters of the `class Box[T]` syntax
  from where the attributes use them - read from only is covariant, used as an argument of a
  callable is contravariant, both is invariant. It is followed through nested generic States, type
  aliases and `Concatenate`. A parameter declared without a variance keeps being covariant.

  Migration: a generic `State` using its parameter as an argument of a callable attribute now
  accepts and rejects other variants than before, in `isinstance`, `issubclass` and validation.
- `class Box(State, Generic[T])` can be specialized. It was refused with "takes 0 type arguments".
- Specializing a generic looks up an existing variant first - `Box[int]` is about twice as fast.

### Other changes

- `AttributePath` keeps the path reached by an attribute or an item, up to 256 item paths for each
  path - `State._.attribute` is about four times faster.
- Identifiers of scopes and traces come from a generator of their own - a random version 4 UUID
  without a system call - which also reseeds in a forked process. They are not secrets, and are no
  longer drawn from the operating system. Request handling is about 8% cheaper.
- The license metadata is the SPDX expression `MIT`.
