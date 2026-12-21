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
- **Job Store**: `PostgresJobStore` keeps jobs in the database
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
such as the pool of the [job store](#the-pool), and not for the one running
[migrations](#migrations). The pool exposes the resolved `connection_limit` as a read-only property.

`acquire_listening_connection()` lends the `asyncpg` connection of the pool itself, for `LISTEN`
with its `add_listener`, which a released connection loses. It counts against `connection_limit` and
waits at most `acquire_timeout` like any acquisition. Leaving it normally runs `UNLISTEN *` and
returns the connection to the pool, once the caller removed its own callbacks. The connection is
terminated instead, and replaced by the pool, when the context is left by an exception or a
cancellation, when the connection is lost, when `UNLISTEN *` fails or times out and when a
transaction is left open. A cancellation arriving after `UNLISTEN *` succeeded lets the return
finish and does not terminate it.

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

The [job store](#job-store) wakes its waits through `LISTEN`, which a pooler pooling by transaction
does not support, and it fails silently: the notifications never arrive. Behind such a pooler create
the store with `PostgresJobStore(pool, waking="polling")`, see
[Waiting and Notifications](#waiting-and-notifications).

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

A cancellation leaving the block - including one raised by an expiring `asyncio.timeout(...)` around
it - is the exception to the rollback: it terminates the connection instead. Awaiting a rollback
after a cancellation waits for the server to acknowledge the cancelled statement and then the
rollback, which nothing bounds while `command_timeout` is disabled, so a connection the server no
longer answers would never let the cancellation complete. The server rolls the transaction back when
its session ends, and the terminated connection is dropped from the pool rather than reused. A
cancelled savepoint takes the enclosing transaction with it: code which catches the cancellation or
the timeout inside an outer transaction can no longer use the connection, and committing that
transaction fails.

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

The runner holds a session advisory lock for the whole run, so concurrent migrators wait for each
other. `timeout` bounds how long any statement may wait for a lock, the advisory lock included: it
is set as PostgreSQL `lock_timeout` for the migration session, in seconds rounded up to whole
milliseconds, `300` by default and `0` to disable the bound. A negative, non-finite or `bool` value
raises `ValueError` before any statement runs.

```python
async with ctx.scope("migrations", disposables=(PostgresConnectionPool(),)):
    await Postgres.execute_migrations("my_app.db.migrations", timeout=30.0)
```

The lock and the timeout belong to the session of the connection. The runner releases and resets
them when it ends, except after a cancellation, and after a failure only as far as the connection
still allows. A pool created with `connection_reset="full"`, the default, clears whatever is left
when the connection returns to it; a `"minimal"` pool does not, and would hand the connection to its
next user still holding the lock. Run migrations through a `"full"` pool.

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

## Job Store

`PostgresJobStore` keeps [jobs](../guides/jobs.md) in PostgreSQL. Jobs survive a restart of the
process, and any runtime opening the same database can run them. PostgreSQL 16 is the minimum
verified version.

```python
from haiway import Jobs, ctx
from haiway.postgres import PostgresConnectionPool, PostgresJobStore, migrate_postgres_jobs

# once per deployment, before any runtime opens the store, through a pool of its own
async with ctx.scope("migrate"):
    await migrate_postgres_jobs(PostgresConnectionPool())

store = PostgresJobStore(
    PostgresConnectionPool(connection_limit=10, connection_reset="minimal"),
)

async with ctx.scope("app"), Jobs.scope(store=store, concurrency_limit=8):
    job = await Jobs.spawn(build_report, ReportRequest(month="2026-11"))
    result = await job.result()  # Missing while pending, `await job.wait()` waits for it
```

Each claim of a job is a row in `haiway_job_attempts`. Every attempt records how it was released, in
`ended`, `outcome` (`finished`, `failed`, `retried` or `returned`) and `detail` (the qualified
exception type name of a failure, never its message). The attempt holds no deadline: a row of
`haiway_jobs` has a `claimable` time, the time from which the job can be claimed, `NULL` exactly
when the job is settled. It is the creation time of a new job, then the deadline of each claim - the
claim time plus the `time_limit` of its registration - unless a release before that deadline gives
the job back: after a failed try which is retried the attempt ends as `retried` and `claimable` is
the retry time, and after a try cut off by the shutdown of its runtime which ends without a result
before its deadline it ends as `returned` and `claimable` is the time of the release, so the job is
claimable again at once and the attempt is not counted as a try. A try cut off by the shutdown which
ends without a result past its deadline is released as a failed try which timed out, like one
cancelled by its time limit, and one which returns a result finishes the job. A release after the
deadline is late and is recorded on its attempt only, except that a result finishes a job which is
still pending and a return records nothing, see
[Deadlines and Late Releases](../guides/jobs.md#deadlines-and-late-releases). The `status` column of
`haiway_jobs` is `pending` until a release finishes or fails the job, or `cancelled` once
`Jobs.cancel(...)` cancelled it, and the status listed is derived from it, from `claimable` and from
the last attempt. A cancellation is a transaction: an `UPDATE` which sets the status and the
`cancelled` time of a pending job and clears `claimable`, and, for the occurrence of a schedule, the
recording of its successor. A cancelled job is never claimed again and the release of a try running
meanwhile ends its attempt only - a result ends it as finished, a failure or a retry as failed, a
return records nothing.

[Periodic jobs](../guides/jobs.md#periodic-jobs) are kept in the `haiway_job_schedules` table, one
row for each key: the `name`, the `argument` as JSONB, the `period` and the `delay`, the grid point
`following` the current run, and its `occurrence`, the identifier of the job which is the next or
running run. The occurrence is an ordinary row of `haiway_jobs` which has the key in its `schedule`
column, kept when the schedule is gone. A transaction which finishes, fails or cancels the
occurrence inserts its successor, and `occurrence` is unique and references `haiway_jobs`.
`Jobs.schedule(...)` and `Jobs.unschedule(...)` can be called from any process sharing the database.

The schema has no versions and no migrations: it is created as a whole by `migrate_postgres_jobs`. A
database set up by an earlier release has to be recreated: setting it up again creates nothing on a
database holding any of its tables.

Size the pool for its users: a worker needs about `concurrency_limit` plus a couple of connections,
since each running job releases through the pool, and claims and the reads of `Job.result()` and
`Job.wait()` share it. A process which only spawns and reads needs enough for its concurrent spawns
and reads. With the notifications, each open store session that waits holds one connection of the
pool for listening, so the pool needs a `connection_limit` of at least 2 - count one connection more
for it, see [Waiting and Notifications](#waiting-and-notifications).

Every runtime opened on the store runs the jobs registered in its process, except one with
`concurrency_limit=0`, which only spawns, see
[Web and Worker Processes](../guides/jobs.md#web-and-worker-processes).

### Schema

Under a server, `migrate_postgres_jobs` runs as a deploy step, or before the lifespan of the
application is entered: opening the store checks the schema and fails otherwise, see
[Starlette](starlette.md#jobs).

`await migrate_postgres_jobs(pool, timeout=300.0)` installs the schema: the `haiway_jobs`,
`haiway_job_attempts` and `haiway_job_schedules` tables, and their indexes, created in one
transaction under an advisory lock on a database holding none of the tables. The schema has no
trigger: the stores send the notifications of
[Waiting and Notifications](#waiting-and-notifications) themselves. When every table exists it
changes nothing, so running it again, or from several processes at once, and at each deploy, takes
no lock on the tables of running stores. When only some tables exist it creates nothing and raises
`PostgresException` naming the missing ones, as opening the store does. It needs no `Postgres` in
the context. It enters and exits the pool it is given, which must not be entered already, nor be the
pool of an open store. `timeout` is the seconds any statement may wait for a lock, `300` by default,
`0` to disable the bound. It does not use the `migrations` table of `Postgres.execute_migrations`.

The `command_timeout` of the pool given to `migrate_postgres_jobs` bounds the schema script as well,
sent as one script. Give that pool a generous `command_timeout`, or none (`0`, the default unless
`POSTGRES_COMMAND_TIMEOUT` sets one), rather than the short one of the store's pool.

A runtime opening a store on a database whose schema was never set up raises `PostgresException` -
run `migrate_postgres_jobs` first. The check sees that the three tables exist and fails with a
message naming what is missing.

### The Pool

The store owns its pool: opening the store enters it and closing the session exits it. Rules:

- the pool has to be used by nothing else - neither entered by the caller, nor shared with job
  bodies, which could hold every connection the store needs. Give the job bodies a pool of their
  own.
- create it with `connection_reset="minimal"`: the store leaves no session state behind, so the
  reset query of every release is a round trip spent for nothing
- set a `command_timeout` on it, in seconds, so a statement stalled on a dead connection fails
  instead of hanging a worker. It defaults to `POSTGRES_COMMAND_TIMEOUT`, see
  [Configuration](#configuration)
- use one store, with its own pool, for each runtime

The store never uses a connection found in the context, so it works whatever connection the calling
job holds.

### Shared Queue and Registered Names

Every runtime on one database is a worker of one shared queue: any open runtime claims any pending
job of a name it runs, so registered names are shared per database. A claim looks up the job
claimable the longest of each name the runtime registers, by `claimable` and then by identifier -
the claim index is `(name, claimable, identifier)` over the pending jobs - and locks the first of
them with `FOR UPDATE SKIP LOCKED`, so concurrent claims, of one runtime or of many, never hand out
one job twice at the same time, before its deadline - after it the job is claimable again. A runtime
waiting for jobs is woken by `NOTIFY` by default, or polls with `waking="polling"`, see
[Waiting and Notifications](#waiting-and-notifications). A job whose name no runtime registers waits
as it is, until one does. Runtimes of different applications sharing a database run each other's
jobs of one name, each under its own snapshot of state.

Every time the store stores or compares - creation, claim, claimable time, end and cancellation - is
read from the clock of the database server, which can differ from the clock of the caller. Arguments
and results are kept as the JSON text given, in `JSONB`, and returned as JSON text, never decoded.
`JSONB` cannot hold the escape `\u0000` in a string nor an escaped lone surrogate: the store raises
`JobContentRejected` then, from `record` for an argument, which `Jobs.spawn(...)` passes on, and
from `release` for a result, which fails the job with the detail `"JobContentRejected"` instead of
running it again. Its message never holds the content.

The `origin` column holds the link to the scope which spawned the job (an `ObservabilityLink` as
JSON, an object or `NULL`), only to link the scopes of its tries. An origin which cannot be decoded
is dropped with a warning naming the job identifier and the exception type, and the job still runs.

A row holding a status or an attempt outcome which a newer version wrote and this one does not know
raises `PostgresException` naming the value when it is read.

### Waiting and Notifications

A worker with nothing to claim, and a `Job.wait()`, wait on the store instead of polling it.
`PostgresJobStore(pool, waking="notifications")` is the default. Every store, with either `waking`,
notifies the channels the waits listen to: each write sends its notifications itself, in a statement
of its own after the write committed. Because of that, polling and listening stores can share a
database.

- `haiway_jobs_claimable` - a pending job was recorded or became claimable sooner, also one which
  becomes claimable later, such as a delayed, retried or scheduled one. The payload holds the OID of
  the `haiway_jobs` table, the milliseconds until the job is claimable and the first 1000 characters
  of its name. A claim never notifies, as it makes a job claimable later.
- `haiway_jobs_settled` - a job settled. The payload holds the OID of the `haiway_jobs` table and
  the job identifier.

A notification sent inside the writing transaction would serialize every notifying commit of the
cluster on one lock held through the flush of the log, which caps the write throughput; sent after
the commit, it does not. A crash or a lost connection between the commit and the notification, and a
write made to the tables with SQL outside of a store, notify nobody. The waits of the jobs runtime,
those of its workers and `Job.wait()`, are bound to read the store at least every 60 seconds, and
notice such a change then; a wait called on the store session directly has no such bound. A
notification which fails is logged, by the type of its error only, and not raised, as the write
committed already.

The channels are shared by every schema of the database, so each session drops the notifications of
a table other than its own: stores in separate schemas of one database never wake each other.

A wait for claimable jobs reads the time until the earliest pending job of its names is claimable,
by the clock of the database, and sleeps until then, or until a notification tells of an earlier
one. A job spawned in another process starts within milliseconds, a delayed, retried or scheduled
one at its due time, unless the backoff of the claimer holds it back, up to 2 seconds after claims
which found nothing, see [The Runtime](../guides/jobs.md#the-runtime). The runtime reads the store
again at least every 60 seconds whatever happens, so a change which no notification told of is
noticed by then.

Each open store session that waits holds one connection of its pool from its first wait until it
closes, as a pool clears listeners on release, so a process never uses more connections than the
pool limit. Closing the session returns it to the pool listening to nothing; it is terminated
instead, and replaced by the pool, when that fails or a cancellation interrupts it, while a
cancellation arriving after `UNLISTEN *` succeeded lets the return finish. `PostgresJobStore` raises
`ValueError` for a listening store whose pool has a `connection_limit` below 2, which would leave no
connection for its other operations: use a larger pool, or `waking="polling"`. The connection is
probed with `SELECT 1` every 15 seconds, and a probe which takes more than 5 seconds replaces it. A
lost connection is terminated and replaced by another one of the pool automatically, after a pause
growing from 0.1 to 5 seconds. While it is down the waits poll the store, 0.05 seconds at first,
doubling up to 2 seconds, and still start due jobs on time. After it listens again every wait reads
the store.

`waking="polling"` keeps no connection and uses only the polling. Use it behind a pooler which does
not support `LISTEN`, see [Connection pooling proxies](#connection-pooling-proxies), where the
notifications fail silently, and for a very high rate of jobs with many worker processes: on
PostgreSQL 17, where this was measured, every listening connection of the same database adds work to
the NOTIFY of each writer. The store still sends its notifications, for the stores which listen.

Any database role able to `LISTEN` can see the names and the identifiers of jobs on the channels,
never their arguments or results. Any role connected to the database can send notifications on these
channels. A forged one causes an extra read of the store and can delay a real wake-up of a session
listening by up to 2 seconds, the bound of the pacing. The reads notifications ask for follow one
another 0.05 seconds apart at first, doubling up to 2 seconds - for each wait for an outcome, and
for the waits for claimable jobs of a session together - and a burst of notifications which do not
parse wakes each wait once.

### Listing

`Jobs.query(...)` lists every row until the application deletes it, whether or not the runtime
registers its name. Creation and attempt times are the clock of the database server. The `statuses`
filter reads the stored status and the claimable time, by the clock of the database server, while
the status of a listed `JobSummary` is derived by the local clock, so a row listed as claimed can
report pending. Without `names`, the `haiway_jobs_statuses` index serves the `statuses` filter. With
`names` and no `identifiers`, the page reads each name and stored status on its own from the
`haiway_jobs_name_statuses` index `(name, status, created, identifier)`, all four stored statuses
when no `statuses` are given, and merges them: a page reads at most names × stored statuses ×
`limit` index entries, whatever the history holds - and, when `pending` or `claimed` is asked alone,
every pending job of those names, which only the last attempt tells apart - so a page with many
names costs more than one with a few. The status column has a statistics target of 1000, so the
planner sees the few pending jobs among a long settled history. The page limit is written into the
statement, so each distinct `limit` is a statement of its own in the statement cache of the
connection (`POSTGRES_STATEMENT_CACHE`): use a few limits.

### Retention

The store never deletes rows. Delete settled jobs which are not needed anymore, for example the ones
created before a given time:

```sql
DELETE FROM haiway_jobs AS j
WHERE j.status IN ('finished', 'failed', 'cancelled')
  AND j.created < $1;
```

The condition on `status` and `created` is served by the `haiway_jobs_statuses` index
`(status, created, identifier)`, so the statement does not scan every settled row.

The statement does not reach the occurrence of a schedule, which is not settled while its schedule
holds it, and deleting the row of an occurrence is refused by the foreign key of
`haiway_job_schedules`. A schedule whose occurrence was settled by a change made directly in the
database holds a settled occurrence: the statement then fails as a whole, deleting nothing, until
the next `Jobs.schedule` call for that key records its next run, or the key is unscheduled. Every
run of a schedule is a job of its own, so the history grows by one job for each run, and the
retention keeps it bounded.

The attempt rows of a deleted job follow it (`ON DELETE CASCADE`). A deleted job is no longer found
by `Jobs.handle(...)`, and `Job.result()` of a handle taken before raises `JobMissingException`.

Claims, retries and returns update the indexed `claimable` column, so updates of the rows of
`haiway_jobs` are not heap-only. Keep autovacuum effective on `haiway_jobs` for a busy queue.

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
`rollback_failed` or `terminated`. The last is a transaction left by a cancellation, which
terminates the connection instead of rolling back, see [Transactions](#transactions). The third is a
transaction whose work is lost even though the block left cleanly, and is the one worth alerting on.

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
