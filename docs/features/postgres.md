# Postgres

Haiway ships with a context-aware Postgres integration that wraps `asyncpg`, exposes typed row
helpers, and coordinates schema migrations through the state system. The feature keeps the
framework's functional style while handling connection pooling and transactions for you.

## Overview

- **Context Managed**: Acquire connections through Haiway scopes to ensure cleanup
- **Typed Accessors**: `PostgresRow` (an immutable mapping) exposes helpers for UUIDs, datetimes,
  and primitive types
- **Protocol Driven**: Backends plug in via protocols, enabling custom clients in tests
- **Migrations Included**: Built-in runner discovers and executes ordered migration modules
- **Task Store**: `PostgresTaskStore` keeps managed tasks in the database
- **Configuration Storage**: Optional `ConfigurationRepository` backed by versioned Postgres rows
- **Immutable State**: Connections are exposed as `State`; rows are immutable `Mapping` wrappers
  with strict typing helpers
- **Instrumented**: Operation, connection and transaction metrics recorded through `Observability`

## Quick Start

Install the Postgres extra to pull in `asyncpg`:

```bash
pip install haiway[postgres]
```

Use the provided `PostgresConnectionPool` as a disposable resource:

```python
from haiway import ctx
from haiway.postgres import Postgres, PostgresConnectionPool, PostgresRow

async with ctx.scope(
    "postgres",
    disposables=(PostgresConnectionPool(),),
):
    await Postgres.execute(
        "INSERT INTO users(email) VALUES($1)",
        email,
    )
    row: PostgresRow | None = await Postgres.fetch_one(
        "SELECT email FROM users WHERE id = $1",
        user_id,
    )
    return None if row is None else row.get_str("email")
```

## Configuration

Connection parameters are sourced from environment variables when a pool is constructed, not when
the module is imported, so `load_env()` applies regardless of import order. All values have sane
defaults so the driver works out of the box:

| Variable                   | Default     | Description                           |
| -------------------------- | ----------- | ------------------------------------- |
| `POSTGRES_HOST`            | `localhost` | Server hostname                       |
| `POSTGRES_PORT`            | `5432`      | Server port                           |
| `POSTGRES_DATABASE`        | `postgres`  | Database name                         |
| `POSTGRES_USER`            | `postgres`  | Authentication user                   |
| `POSTGRES_PASSWORD`        | unset       | Authentication password               |
| `POSTGRES_SSLMODE`         | `require`   | Value forwarded to the pool `ssl` arg |
| `POSTGRES_CONNECTIONS`     | `1`         | Maximum number of open connections    |
| `POSTGRES_ACQUIRE_TIMEOUT` | `30.0`      | Seconds to wait for a free connection |
| `POSTGRES_COMMAND_TIMEOUT` | `0.0`       | Per-statement limit; `0` disables it  |
| `POSTGRES_CLOSE_TIMEOUT`   | `30.0`      | Seconds to wait for pool shutdown     |
| `POSTGRES_STATEMENT_CACHE` | `100`       | Prepared statement cache size         |

Provide custom environment variables or pass explicit keyword arguments to `PostgresConnectionPool`
when instantiating it to tweak connection parameters. The first six describe the connection target
and apply to a directly constructed pool only - a pool created from a connection string takes its
target from that string alone, see [Connection strings](#connection-strings) below.

There is deliberately no default password: an unset `POSTGRES_PASSWORD` is passed to the driver as
absent, which lets it resolve `PGPASSWORD` or a `.pgpass` entry and fail loudly when the server
expects credentials.

`POSTGRES_SSLMODE` defaults to `require`, which encrypts the connection and refuses a plaintext
fallback. Note that `require` does not validate the server certificate - use `verify-ca` or
`verify-full` where a CA bundle is available, and reserve `prefer` or `disable` for local
development, keeping in mind that `prefer` silently downgrades to plaintext when the server declines
TLS.

Both of these defaults changed and may break deployments that relied on the previous values.
`POSTGRES_PASSWORD` no longer defaults to `postgres`, so an unset value now defers to `PGPASSWORD`
or a `.pgpass` entry and fails to authenticate when neither is present. `POSTGRES_SSLMODE` no longer
defaults to `prefer`, so a server without TLS needs an explicit `POSTGRES_SSLMODE=prefer` or
`disable`.

### Connection strings

A connection target comes from exactly one source, never a mix of the two. Explicit arguments
configure a directly constructed pool, while a connection string (DSN, or *Data Source Name*) is
accepted only by the `of` factory method - which takes no connection arguments at all:

```python
pool = PostgresConnectionPool.of(
    "postgresql://analytics@db.internal:5432/events?sslmode=verify-full",
    connection_limit=6,
)
```

Nothing is merged into the DSN and nothing is taken out of it: it reaches `asyncpg` byte for byte.
Host lists for failover, unix socket directories, percent-encoded credentials, and unmodelled
options such as `sslrootcert`, `application_name`, `options` or `target_session_attrs` therefore all
keep working with full libpq fidelity:

```python
# both hosts are tried, the port binds to the host it follows
PostgresConnectionPool.of("postgresql://svc@primary.db,standby.db:5433/events")
# connects over the unix socket, not over TCP to localhost
PostgresConnectionPool.of("postgresql:///events?host=/var/run/postgresql")
```

Everything the DSN omits is resolved by `asyncpg` itself - from libpq's own environment (`PGHOST`,
`PGPORT`, `PGUSER`, `PGDATABASE`, `PGPASSWORD`, `.pgpass`, service files) - and **not** from the
`POSTGRES_*` connection defaults, which describe a directly constructed pool. `host`, `port`,
`database`, `user`, `password`, and `ssl` cannot be combined with a DSN, so no argument can silently
shadow what the connection string defines.

TLS is part of the connection specification, so the DSN owns it through `sslmode` and the `ssl*`
options. Mind the consequence: a DSN without `sslmode` connects under `asyncpg`'s default of
`prefer`, which silently downgrades to plaintext, rather than under the `require` default of the
`ssl` argument. State `sslmode` explicitly in every DSN.

Pool behavior is configured by arguments either way - a connection string cannot express it. `of`
accepts `connection_limit`, `acquire_timeout`, `command_timeout`, `close_timeout`, `initialize` and
`connection_reset`.

The DSN itself is not inspected, which is what keeps it byte for byte faithful - but it also means a
pool setting left in one is not caught at construction time:

```python
PostgresConnectionPool.of("postgresql://db.internal/events?connections=6")
# accepted here; fails at connect time with:
# unrecognized configuration parameter "connections"
```

`asyncpg` forwards every query parameter it does not recognize to the server as a startup setting,
and it recognizes none of `connections`, `connection_limit`, `maxsize`, `max_size`, the non-libpq
`ssl`, or `connect_timeout` - so all of those have to stay out of the DSN and be passed as arguments
instead. An unsupported URL scheme likewise surfaces when connecting rather than in `of`.

### Timeouts

`POSTGRES_CONNECTIONS` defaults to `1`, so concurrent scopes contend for a single connection. Rather
than waiting indefinitely, acquisition is bounded by `acquire_timeout` and raises
`PostgresException` when it expires:

```python
pool = PostgresConnectionPool(
    connection_limit=10,
    acquire_timeout=5.0,    # give up waiting for a free connection
    command_timeout=30.0,   # cap any single statement
    close_timeout=15.0,     # bound pool shutdown, then terminate
)
```

`close_timeout` matters because closing a pool waits for every connection to be released, which
never completes if one was leaked. After the timeout the pool is terminated instead, and the failure
is reported through observability rather than raised, so it cannot mask an error leaving the scope.

Acquiring runs nothing against the server: the connection is taken from the pool and handed over as
is, so it costs no round trip. `asyncpg` replaces a connection it knows to be closed and recycles
the ones which sat idle longer than five minutes, which covers the socket dropped without a FIN by
an idle timeout on a proxy or NAT in between. A connection killed while pooled - a failover, or a
server restart - is reported as a `PostgresException` by the first statement that runs on it. That
failure is not classified as retriable, since `retries` covers transaction aborts rather than a
broken path to the server, so handle it where re-running the work is safe.

`connection_reset` sets what happens to a connection when it returns to the pool. The default,
`"full"`, is the reset of `asyncpg`: listeners are cleared, an open transaction is rolled back and a
reset query runs, which unlocks advisory locks, closes cursors, removes `LISTEN` registrations and
restores session settings. `"minimal"` keeps the first two steps and skips the reset query, which
saves one round trip per use. Choose it only for a pool whose users leave no session state behind,
such as the pool of the [task store](#the-pool). The pool exposes the resolved `connection_limit` as
a read-only property.

### Connection pooling proxies

`asyncpg` names and caches every prepared statement per connection, which is server-side session
state. A proxy such as PgBouncer pooling by *transaction* releases the server connection after each
transaction and may hand the next one to a different backend - which never saw the `PREPARE`. The
result is intermittent `prepared statement "__asyncpg_stmt_1__" does not exist` (or
`already exists`) failures that work in development, where you keep getting the same backend, and
break under production concurrency.

Set `statement_cache` to `0` to disable the cache. `asyncpg` then prepares *unnamed* statements,
which leave no session state behind, at the cost of a parse per query:

```python
pool = PostgresConnectionPool(statement_cache=0)
```

This cannot be expressed in a connection string. `asyncpg` resolves `statement_cache_size` as a
client setting rather than a connection parameter, so putting it in a dsn sends it to the server as
a startup setting and the connection is rejected with `unrecognized configuration parameter` - the
argument above is the only way to reach it, `of()` included.

Prefer upgrading the proxy where you can: PgBouncer 1.21 and later can track protocol-level prepared
statements per server connection (`max_prepared_statements`), which makes transaction pooling work
without giving up the cache. Pooling by *session* also works unchanged, at the cost of most of the
multiplexing.

## Working with Connections

`Postgres` is a `State` that exposes functional helpers: `fetch`, `fetch_one`, and `execute`. When
called outside an existing connection scope the helpers acquire and release a connection
automatically. Inside a scope that already provides a `PostgresConnection`, the helpers reuse the
instance and avoid nested acquisitions. Explicit recursive calls to `Postgres.acquire_connection()`
from inside an existing connection scope raise `PostgresException`.

`fetch` and `fetch_one` load data; `execute` runs a statement without retrieving a result set and
returns the raw command tag the server reported:

```python
tag = await Postgres.execute("UPDATE users SET active = FALSE WHERE id = $1", user_id)
# "UPDATE 1"
```

The tag is passed through untouched - `"UPDATE 3"`, `"INSERT 0 1"`, `"DELETE 7"`, `"CREATE TABLE"` -
so callers that need the affected row count parse it themselves. A statement with a result set still
runs under `execute`, and the tag reports how many rows it produced, but those rows are never
transferred: use `fetch` to read them.

`execute` also decides its wire protocol from whether parameters were bound. **Without** parameters
it uses the simple query protocol, which carries a whole script - several semicolon-separated
commands run in one round trip, and nothing is prepared or cached:

```python
await Postgres.execute(
    """
    CREATE TABLE a (id INT);
    CREATE INDEX a_idx ON a (id);
    """
)
```

**With** parameters it uses the extended query protocol, which carries one command per request, so a
parameterized script has to be split into separate calls. `fetch` and `fetch_one` always use the
extended protocol and are always a single statement.

`fetch_one` reads the result set and keeps its first row, discarding the rest. It imposes no `LIMIT`
of its own, so a statement returning many rows transfers all of them - add `LIMIT 1` to the
statement when that matters, which also lets the planner optimize for it.

To run multiple statements on a single connection, acquire it explicitly:

```python
async with ctx.scope("postgres", disposables=(PostgresConnectionPool(),)):
    async with ctx.disposables(Postgres.acquire_connection()):
        await Postgres.execute("SET search_path TO app")
        rows = await Postgres.fetch("SELECT * FROM users")
```

## Typed Rows

Every result row is wrapped in `PostgresRow`, an immutable mapping that validates column access. Use
the helper methods to retrieve typed values:

```python
row: PostgresRow | None = await Postgres.fetch_one("SELECT id, joined_at FROM users WHERE email = $1", email)

if row is not None:
    user_id = row.get_int("id")
    joined = row.get_datetime("joined_at")
```

The helpers raise `TypeError` when the underlying value does not match the expected type, keeping
type assumptions honest at runtime. Nothing is coerced: `get_int` rejects a `bool` even though it
subclasses `int`, so a BOOLEAN column cannot silently become `0`, and `get_bool` does no truthiness
conversion.

Use `get_decimal` for `numeric` and `decimal` columns:

```python
amount = row.get_decimal("amount", required=True)
```

`get_float` deliberately refuses a `Decimal` and points at `get_decimal` instead. A binary float
cannot represent every decimal fraction, so widening `numeric` there would discard exactly the
exactness the column type was chosen for - the case that matters for money. `get_decimal` accepts a
native `Decimal`, widens an `int` (which is exact), and parses a `str`, but rejects a `float`: that
value has already lost its precision, and converting it would only make the loss harder to notice.

`get_float` still accepts an `int`, which is exact below `2**53`; a column holding larger integers
belongs to `get_int`.

## Transactions

`PostgresConnection.transaction()` returns an async context manager handling transaction
automatically:

```python
from haiway.postgres import PostgresConnection

async with ctx.scope("postgres", disposables=(PostgresConnectionPool(),)):
    async with ctx.disposables(Postgres.acquire_connection()):
        async with PostgresConnection.transaction():
            await PostgresConnection.execute("DELETE FROM jobs WHERE finished")
            await PostgresConnection.execute("INSERT INTO audit(action) VALUES('cleanup')")
```

Any exception raised inside the block rolls back the transaction; successful execution commits the
changes. A transaction opened while another is already active becomes a savepoint.

Isolation and access mode can be selected per transaction:

```python
async with PostgresConnection.transaction(
    isolation="serializable",   # or "read_committed" / "repeatable_read"
    readonly=True,
    deferrable=True,            # only meaningful for serializable read-only
):
    await PostgresConnection.fetch("SELECT * FROM ledger")
```

Omitting these uses the server defaults.

## Migrations

The optional, lightweight migration runner executes callables conforming to `PostgresMigrating`. You
can pass either a sequence of migrations or a dotted module path where submodules named
`migration_<number>` expose a `migration` coroutine. Module names must use a continuous sequence
starting at `migration_0`; gaps or duplicate numbers raise `ValueError`.

```python
async with ctx.scope("migrations", disposables=(PostgresConnectionPool(),)):
    await Postgres.execute_migrations("my_app.db.migrations")
```

The runner ensures a `migrations` table exists, reads the current version, and applies any pending
entries in numeric order. Each migration executes inside its own transaction and appends an entry to
the table once complete.

```sql
CREATE TABLE migrations (
    id SERIAL PRIMARY KEY,
    executed_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    identifier TEXT,
    checksum TEXT
);
```

`executed_at` is `TIMESTAMPTZ`, matching `configurations.created`. A table created before this used
`TIMESTAMP`, so the runner converts the column in place - guarded on the current type, so it neither
rewrites the table on later runs nor touches an already-correct schema. Both the conversion and the
version read happen while the advisory lock is held, so concurrent migrators cannot race.

`identifier` and `checksum` record which migration produced the row. Discovery from a package stores
the dotted module path together with the SHA-256 checksum of the module source file, while
explicitly passed callables store their qualified name and leave the checksum empty - there is no
file to hash. They are nullable and added to an existing table in place, so rows recorded before
they existed simply keep them empty.

Before anything runs, the already applied rows are compared position by position against the current
sequence, and drift is reported as a warning:

```text
...migration 2 was applied as 'my_app.db.migrations.migration_2' but position 2 now holds
'my_app.db.migrations.migration_two' - the sequence was renamed or reordered...
...migration 3 [my_app.db.migrations.migration_3] source changed since it was applied - the database
reflects the previous contents of the file...
```

Verification never fails the run. The applied count alone decides what still has to execute, and
once the database has moved on there is no automatic repair - renumbering the sequence would re-run
or skip migrations against a schema that already changed. The finding is reported so a human can
judge it. A missing `identifier` or `checksum` on either side means there is nothing to compare, not
a mismatch, so legacy rows and callable migrations stay quiet.

```sql
SELECT id, executed_at, identifier, checksum FROM migrations ORDER BY id;
```

Example package layout:

```text
my_app/db/migrations/
├── __init__.py
├── migration_0.py
└── migration_1.py
```

Each module should export an async `migration(connection: PostgresConnection) -> None` callable.

## Task Store

`PostgresTaskStore` keeps [managed tasks](../guides/managed-tasks.md) in PostgreSQL. Tasks survive a
restart of the process, and any runtime opening the same database can run them. PostgreSQL 16 is the
minimum verified version.

```python
from haiway import ManagedTasks, TaskRuntime, ctx
from haiway.postgres import PostgresConnectionPool, PostgresTaskStore

store = PostgresTaskStore(
    PostgresConnectionPool(
        connection_limit=4,
        connection_reset="minimal",
        acquire_timeout=5.0,
        command_timeout=5.0,
    ),
    tasks=(build_report,),
    lease=30.0,
    lease_renewal=5.0,
    polling=1.0,
)

# once per deployment, before any runtime opens the store
await store.migrate()

async with ctx.scope("app"):
    async with TaskRuntime(store=store, concurrency_limit=8):
        task = await ManagedTasks.spawn(build_report(ReportRequest(month="2026-11")))
        outcome = await task.outcome()
```

The three timings have no defaults, the values above are the example's own:

- `lease` - seconds a claim or renewal holds a task for a runtime. A task whose lease expires is
  recovered by another runtime as interrupted, and the retry settings of the task decide what
  follows.
- `lease_renewal` - seconds between renewals, above 0 and at most `lease / 2`; any other value
  raises `ValueError`.
- `polling` - seconds between claim rounds and outcome polls.

**Renewal.** Renewals tick at a fixed rate of one per `lease_renewal`, whether the previous one
succeeded or failed, and a failed renewal is retried by the next tick. At most one renewal is in
flight: a tick which arrives while one is running makes one more renewal follow when that one
returns or times out. A lease survives one failed renewal only when the next renewal, issued
`lease_renewal` later, returns before the deadline below, that is when `2 * lease_renewal` plus its
round trip stays under the deadline: with `lease=30` that holds for `lease_renewal=5` (13.75 s of
slack), but not reliably for `lease_renewal=10` (5 s of slack).

**Derived timings.** With `S = lease - lease_renewal`, the runtime derives:

| timing         | formula                     | example (30, 5) |
| -------------- | --------------------------- | --------------- |
| call timeout   | `min(S / 2, lease_renewal)` | 5 seconds       |
| margin         | `S / 4`                     | 6.25 seconds    |
| local deadline | `lease - margin`            | 23.75 seconds   |

Every claim and renewal starts a local deadline timer at the moment it is issued. When the deadline
of a lease passes without a later successful grant, the runtime cancels the attempts being entered
or running under it and discards them. An attempt which already finished and is being recorded, and
the record of an interruption, are kept and retried: the store fences records by owner and attempt.
Cancellation is therefore delivered at least `margin` before the lease can expire in the database. A
body which blocks the event loop or swallows `CancelledError` can still overlap with a re-run on
another runtime, so write task bodies to be idempotent, see
[Execution guarantees](../guides/managed-tasks.md#execution-guarantees).

**Call timeout.** The calls the lease depends on - claim, renewal, record, record of an
interruption, release, polling reads and failing unsupported tasks - are bounded by the call
timeout. A call exceeding it is answered as a store failure (`TimeoutError`), logged and retried. A
claim answered after its deadline is ignored and its leases are left to expire. A claim which
commits in the database after its call timed out leaves tasks leased: they expire and are reclaimed
as interrupted, which costs one attempt each. A release which fails or times out is not retried: its
lease is left to expire, and the task is then reclaimed as interrupted, which is a counted attempt.
The calls of callers - spawn, cancel, `status()`, `ManagedTasks.task()` reads and listing - are not
bounded by the runtime, only by the timeouts of the pool. `outcome()` waits through the polling read
of the runtime, which is bounded by the call timeout.

### Schema

Under a server, `migrate()` runs before the lifespan of the application is entered, or as a deploy
step: opening the store checks the schema and fails otherwise, see
[Starlette](starlette.md#managed-tasks).

`await store.migrate()` installs or upgrades the schema: the `haiway_managed_tasks` and
`haiway_managed_task_attempts` tables and their indexes, tracked in
`haiway_managed_tasks_migrations`. It runs every migration not recorded yet under an advisory lock,
each in its own transaction, and needs no `Postgres` in the context. It enters and exits the store's
own pool, and accepts `timeout` - the seconds any statement may wait for a lock, `300` by default,
`0` to disable the bound. It does not use the `migrations` table of `Postgres.execute_migrations`.

A runtime opening a store whose schema is missing or older than the store's raises
`PostgresException` naming both versions - run `migrate()` first. A schema of a higher version
opens: every later migration of these tables is additive and compatible with stores of earlier
versions, so during a rolling deploy a newer replica can migrate first.

### The Pool

The store owns its pool: opening the store enters it and closing the session exits it. Rules:

- the pool needs at least 2 connections, and opening the store raises `PostgresException` with
  fewer. One connection is reserved for renewals, so that nothing delays them; the other operations
  of the runtime - claims, records, polls - share the remaining `connection_limit - 1`. The inserts,
  cancels and listings of callers are further limited to `max(1, connection_limit - 2)` at once, so
  that they cannot starve those. `status()` and `ManagedTasks.task()` reads share the first limit
  with the runtime's own operations and can occupy it. Use 3 or 4 connections or more.
- the pool has to be used by nothing else - neither entered by the caller, nor shared with task
  bodies, which could hold every connection while a lease needs renewing
- create it with `connection_reset="minimal"`: the store leaves no session state behind, so the
  reset query of every release is a round trip spent for nothing
- set `acquire_timeout` and `command_timeout` of the pool to no more than the call timeout, see the
  derived timings above. The runtime bounds its lease calls by the call timeout, so a longer wait
  for a connection or a statement only outlives the call that was given up. The defaults are 30
  seconds for the first and no limit for the second. For `lease=30` and `lease_renewal=5` the call
  timeout is 5 seconds, as in the example above. `migrate()` runs its statements on the pool of the
  store it is called on, and `command_timeout` bounds each of them, so run it through a separate
  `PostgresTaskStore` built on a pool without a short `command_timeout`.

The store never uses a connection found in the context, so it works whatever connection the calling
task holds. Use one store object for each runtime.

### Shared Queue and Registered Names

Every runtime on one database is a worker of one shared queue: any open runtime claims any due task
whose registered name its store lists (`PostgresTaskStore(..., tasks=...)`). Registered names are
unique per database. Runtimes of different applications sharing a database run each other's tasks of
one name, each under its own root snapshot of state.

A row whose name no runtime lists stays as it is while no runtime with `unsupported="fail"` is open.
A runtime with `unsupported="fail"` fails such rows once they are due, and also the rows another
runtime on the database would run - see the warnings of
[Managed Tasks](../guides/managed-tasks.md#unsupported-tasks). To find unfinished rows whose name a
set of registered names does not hold, bind the names as the parameter:

```sql
SELECT id, name, status, created_at
FROM haiway_managed_tasks
WHERE status <> 'finished' AND NOT (name = ANY($1::text[]))
ORDER BY created_at;
```

### Claiming and Decoding

- A claim takes at most 100 expired leases per round, and failing unsupported tasks takes at most
  100 per round. A larger backlog drains one batch per polling round.
- The claim scans the open rows of each listed name through the index of that name, and may lock up
  to the number of listed names times the claim limit of rows for a moment; other runtimes skip the
  locked rows for that round.
- Without a `concurrency_limit` the claim takes every due row in one statement, which is slow on a
  large backlog. Set a limit.
- With `unsupported="fail"` every round still scans all due rows of unlisted names, so the cost
  grows with the backlog of such rows.
- Claimed rows are decoded one by one. An origin which cannot be decoded is dropped - the task runs
  without a link to its spawning scope - and a warning is logged. Any other undecodable row is
  rejected in one fenced statement for the batch, while the rest of the batch runs:
  - a task with a pending cancel ends cancelled
  - an undecodable expired row ends as a failure of kind `"preparation"`, with no interrupted record
    and no retry
  - a row whose identifier or attempt cannot be read is left to expire
  - when the statement fails, every rejected row is left to expire
- A read leaves out a task whose row cannot be decoded, as if the store did not know it, and logs an
  error. `outcome()` and `status()` of its handle then raise `LookupError`, and
  `ManagedTasks.task(...)` returns `None`, while a listing shows it as finished and failed.

### Listing

`ManagedTasks.tasks(...)` lists every row until the application deletes it, whether or not the
runtime lists its name. Creation and finish times are the clock of the database server, which can
differ from the clock of the caller. A page with several names in the filter reads and sorts the
matching rows past the keyset, so it costs more than a page with one name, which follows the index
of names.

### Retention

The store never deletes rows. Delete finished tasks which are not needed anymore, for example the
ones older than a given time:

```sql
DELETE FROM haiway_managed_tasks WHERE status = 'finished' AND finished_at < $1;
```

The attempt rows of a deleted task follow it (`ON DELETE CASCADE`). A deleted task is no longer
found by `ManagedTasks.task(...)`, and its handles raise `LookupError`.

## Configuration Repository

`PostgresConfigurationRepository` adapts Haiway's generic `ConfigurationRepository` to a
Postgres-backed store. It persists immutable configuration snapshots in a `configurations` table and
uses in-memory caching for listing and loading operations.

```python
from haiway import ConfigurationRepository, ctx
from haiway.postgres import PostgresConfigurationRepository, PostgresConnectionPool

async with ctx.scope(
    "config",
    PostgresConfigurationRepository.prepare(),
    disposables=(PostgresConnectionPool(),),
):
    available = await ConfigurationRepository.configurations()
```

Before using the repository, create the backing table and index:

```python
async with ctx.scope("config.migrate", disposables=(PostgresConnectionPool(),)):
    await PostgresConfigurationRepository.migrate()
```

`prepare(...)` expects this schema to exist:

```sql
CREATE TABLE configurations (
    identifier TEXT NOT NULL,
    name TEXT NOT NULL,
    content JSONB NOT NULL,
    created TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (identifier, created)
);

CREATE INDEX IF NOT EXISTS configurations_idx
ON configurations (identifier, created DESC);
```

`created` uses `clock_timestamp()` rather than `CURRENT_TIMESTAMP`, which is the *transaction* start
time and would collide on the primary key when two snapshots of one configuration are stored inside
a single transaction. Inserts set the column explicitly, so tables created before this also behave
correctly.

Behavior summary:

- `listing(...)` returns the distinct identifiers, optionally filtered by configuration type
- `loading(...)` fetches the newest row for an identifier and reconstructs it with `from_json(...)`,
  raising `ConfigurationInvalid` when the stored name or content shape does not match. The content
  is read with `from_json(...)` as it is, so a stored key which the configuration type no longer
  declares makes loading fail instead of being skipped
- `defining(...)` inserts a new snapshot row instead of updating in place
- `removing(...)` deletes all rows for the identifier
- successful writes clear the in-memory listing/loading caches
- cache behavior is configurable through `prepare(cache_limit=..., cache_expiration=...)`

## Error Handling

Driver failures are translated into `PostgresException` at every boundary - pool creation,
connection acquisition, statement execution, and transaction begin/commit/rollback:

```python
from haiway.postgres import PostgresException

try:
    await Postgres.fetch("SELECT * FROM missing_table")
except PostgresException as exc:
    ctx.log_error("Postgres query failed", exception=exc)
    exc.sqlstate  # PostgreSQL SQLSTATE, e.g. "42P01", when reported
```

`sqlstate` lets callers branch on specific conditions without importing `asyncpg`. Use
`PostgresErrorCode` rather than a literal - a mistyped code compiles fine and then silently never
matches, turning a handled condition into an unhandled failure:

```python
from haiway.postgres import PostgresErrorCode, PostgresException

try:
    await Postgres.execute("INSERT INTO users(email) VALUES($1)", email)
except PostgresException as exc:
    if exc.sqlstate == PostgresErrorCode.unique_violation:
        ...  # the address is already registered
    raise
```

`PostgresErrorCode` is a `StrEnum`, so a member compares equal to the raw `sqlstate` with no
conversion, and the two-character class prefix still works for handling a whole class at once
(`exc.sqlstate.startswith("23")` for any integrity constraint violation). It covers the codes
applications actually dispatch on, not all several hundred - anything missing is still readable as
the raw string.

The originating driver exception is preserved as `__cause__`. Statements and parameter values are
deliberately excluded from the message so credentials and personal data are never surfaced through
error handling.

### Retries

`PostgresException.retriable` reports whether re-running the same work is expected to succeed. It is
true for exactly two conditions - a serialization failure and a detected deadlock. PostgreSQL
resolves both by aborting one transaction rather than blocking, and both succeed when simply run
again.

The execution helpers take a `retries` argument that acts on that:

```python
rows = await Postgres.fetch(
    "UPDATE accounts SET balance = balance - $2 WHERE id = $1 RETURNING balance",
    account_id,
    amount,
    retries=3,
)
```

Anything not retriable is raised on the first attempt, since running it again would fail the same
way. Delays use full jitter, so concurrent retries spread out instead of realigning and conflicting
again in lockstep.

**`retries` repeats one statement.** That is the whole unit of work under autocommit, which is what
this covers. It is *not* the unit of work inside an explicit transaction: a serialization failure
aborts the entire transaction, every later statement in it fails with `in_failed_sql_transaction`,
and the block has to be re-entered from the beginning. Retrying at that level means re-running the
body, which `retries` cannot do for you - so build the loop around the `transaction()` block
instead.

Because that misuse is easy to reach, it is detected rather than left to confuse: when a retry is
rejected with `in_failed_sql_transaction`, the retry stops immediately and the original failure -
the one that actually explains the outcome - is raised, with the rejection kept as `__cause__`.

This matters most for `serializable`. PostgreSQL does not block to resolve snapshot conflicts under
that isolation level; it aborts one transaction with a serialization failure. Raising isolation
without retrying therefore converts silent anomalies into intermittent failures that only appear
under concurrency.

## Observability

The adapter records metrics and events through the contextual `Observability`, so they reach
whatever backend the scope was given - an OpenTelemetry exporter, or the logger fallback when none
was configured. Names follow OpenTelemetry's database semantic conventions where one exists, so
`db.response.status_code` carries the SQLSTATE those conventions specify for PostgreSQL.

| Metric                             | Kind      | Recorded by                   |
| ---------------------------------- | --------- | ----------------------------- |
| `db.client.operation.duration`     | histogram | `fetch`/`fetch_one`/`execute` |
| `db.client.response.returned_rows` | histogram | `fetch`/`fetch_one`           |
| `db.client.operation.retries`      | counter   | a retried statement           |
| `db.client.connection.wait_time`   | histogram | acquiring a connection        |
| `db.client.connection.count`       | gauge     | acquiring a connection        |
| `db.client.connection.timeouts`    | counter   | an acquire that gave up       |
| `db.client.transaction.duration`   | histogram | leaving a transaction         |

Events accompany them: `db.client.operation.retried` at debug level, plus
`db.client.connection.failed` at warning level, since a refused acquire means the path to the server
was disrupted.

`db.client.transaction.duration` carries a `db.transaction.outcome` attribute reporting what the
completion attempt actually did, not what it intended: `committed`, `rolled_back`, `commit_failed`,
or `rollback_failed`. The third is a transaction whose work is lost even though the block left
cleanly, and is the one worth alerting on.

Recorded attributes are `db.system.name`, `haiway.postgres.operation` (the adapter method - `fetch`,
`fetch_one`, `execute` or `acquire_connection`) and, for a failure, `db.response.status_code` and
`error.type`. `db.operation.name` is not recorded - it names what the database was asked to do,
which would take parsing the statement. Statements and their parameters are not recorded.
`db.client.connection.count` is split by `db.client.connection.state`.

### Reading the two durations

`db.client.operation.duration` starts once a connection is in hand, and spans every attempt plus the
delays between them - so a statement that only succeeded on its third try reports what that took. It
does **not** include acquiring the connection; `db.client.connection.wait_time` measures that.

Adding the two gives what the caller waited for, while keeping them separable - which matters
because `POSTGRES_CONNECTIONS` defaults to `1`, so a slow call is as likely to be a contended pool
as a slow statement. `db.client.connection.timeouts` counts the acquisitions that gave up entirely;
the wait histogram only records a wait that produced a connection, so exhaustion would otherwise be
invisible.

`db.client.response.returned_rows` counts what a fetch actually transferred, before `fetch_one`
discards anything. A large value on a `fetch_one` is the signal that the statement needs a
`LIMIT 1`.

Metrics are recorded at info level, because both the OpenTelemetry and logger backends filter
metrics by level and OpenTelemetry defaults to info - anything lower would be invisible in
production. Note that the logger fallback renders every metric as a log line, and under `__debug__`
also retains it for the scope tree summary, so a long-lived scope issuing many statements
accumulates them. Configure an OpenTelemetry backend, or raise the logger level, for anything
query-heavy.

## Testing

Swap the default connection acquisition with a stub that records executed statements or returns
prepared data. Implement the connection protocols from `haiway.postgres.types` to adapt in-memory
fixtures without touching a real database.

```python
from haiway import ctx
from haiway.postgres import Postgres, PostgresConnection

class _NoopTransaction:
    async def __aenter__(self) -> None:
        return None

    async def __aexit__(self, *_) -> None:
        return None

class FakeConnectionContext:
    def __init__(self):
        self.statements = []

    async def __aenter__(self) -> PostgresConnection:
        async def fetch(statement: str, /, *args):
            self.statements.append((statement, args))
            return tuple()

        async def execute(statement: str, /, *args):
            self.statements.append((statement, args))
            return "FAKE"

        def transaction(*, isolation=None, readonly=False, deferrable=False):
            return _NoopTransaction()

        return PostgresConnection(
            statement_fetching=fetch,
            statement_executing=execute,
            transaction_preparing=transaction,
        )

    async def __aexit__(self, *_) -> None:
        return None

class FakePostgres:
    def __init__(self, context: FakeConnectionContext):
        self._context = context

    async def __aenter__(self) -> Postgres:
        return Postgres(connection_acquiring=lambda: self._context)

    async def __aexit__(self, *_) -> None:
        return None

async def test_insert():
    connection_context = FakeConnectionContext()
    async with ctx.scope("test", disposables=(FakePostgres(connection_context),)):
        await Postgres.execute("INSERT INTO audit(action) VALUES($1)", "created")

    assert connection_context.statements == [
        ("INSERT INTO audit(action) VALUES($1)", ("created",)),
    ]
```

## Best Practices

- Use `ctx.scope(...)` or `ctx.disposables(...)` so pools and acquired connections are cleaned up.
- Acquire a connection explicitly when several statements must share one transaction or session.
- Prefer `PostgresRow` accessors over direct subscripting when the column type matters.
- Keep migration modules numbered continuously from `migration_0`.
- Catch `PostgresException` at the application boundary and translate it into domain-specific
  errors.
