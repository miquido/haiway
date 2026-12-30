from asyncio import CancelledError, timeout
from collections.abc import AsyncGenerator, Callable, Coroutine, Mapping, Sequence
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from ssl import SSLContext
from time import monotonic
from types import TracebackType
from typing import Any, Final, Literal, Self, final

from asyncpg import (
    Connection,
    InterfaceError,
    Pool,
    PostgresError,
    create_pool,
)
from asyncpg.pool import (
    PoolAcquireContext,
    PoolConnectionProxy,
)
from asyncpg.transaction import Transaction

from haiway.context import ctx
from haiway.postgres.observability import (
    CONNECTION_COUNT_METRIC,
    CONNECTION_FAILED_EVENT,
    CONNECTION_TIMEOUTS_METRIC,
    CONNECTION_WAIT_TIME_METRIC,
    DB_SYSTEM_NAME,
    IDLE_CONNECTIONS_ATTRIBUTES,
    TRANSACTION_DURATION_METRIC,
    USED_CONNECTIONS_ATTRIBUTES,
    operation_attributes,
)
from haiway.postgres.state import (
    Postgres,
    PostgresConnection,
)
from haiway.postgres.types import (
    PostgresConnectionContext,
    PostgresException,
    PostgresRow,
    PostgresTransactionContext,
    PostgresTransactionIsolation,
    PostgresValue,
)
from haiway.types import Missing
from haiway.utils import getenv_float, getenv_int, getenv_str

__all__ = ("PostgresConnectionPool",)

# what a fetch cancelled outside a transaction block does with its connection: release it as
# usual, which waits for the server to acknowledge the cancelled statement, or terminate it
type _CancelledFetch = Literal["release", "terminate"]
# seconds the UNLISTEN of a listening connection left normally may take when the acquire timeout
# is disabled: a connection which does not answer it in time is terminated instead
_UNLISTEN_TIMEOUT: Final[float] = 5.0


@final
class PostgresConnectionPool:
    """Disposable Postgres connection pool backed by ``asyncpg``.

    The pool is intended to be installed into a Haiway scope via
    ``ctx.scope(..., disposables=(PostgresConnectionPool(),))``. Entering the
    disposable creates an ``asyncpg`` pool and exposes a contextual
    :class:`haiway.postgres.Postgres` state that can acquire individual
    connections on demand.

    Parameters
    ----------
    host : str, optional
        Server hostname, defaulting to ``POSTGRES_HOST`` or ``localhost``.
    port : str, optional
        Server port, defaulting to ``POSTGRES_PORT`` or ``5432``.
    database : str, optional
        Database name, defaulting to ``POSTGRES_DATABASE`` or ``postgres``.
    user : str, optional
        Role to authenticate as, defaulting to ``POSTGRES_USER`` or
        ``postgres``.
    password : str | None, optional
        Password, defaulting to ``POSTGRES_PASSWORD``. There is deliberately no
        fallback - an unset one is passed to the driver as absent, which lets it
        resolve ``PGPASSWORD`` or a ``.pgpass`` entry and fail loudly when the
        server wants one.
    ssl : SSLContext | str | bool | None, optional
        TLS specification handed to ``asyncpg``, defaulting to
        ``POSTGRES_SSLMODE`` or ``require``. ``require`` encrypts the connection
        and refuses a plaintext fallback, unlike the libpq default of ``prefer``
        which silently downgrades and skips verification. ``verify-ca`` or
        ``verify-full`` additionally validate the server certificate.
    connection_limit : int, optional
        Maximum number of connections kept by the pool, defaulting to
        ``POSTGRES_CONNECTIONS`` or ``1``.
    acquire_timeout : float, optional
        Seconds to wait for a free connection, defaulting to
        ``POSTGRES_ACQUIRE_TIMEOUT`` or ``30``; ``0`` waits indefinitely. It
        bounds pool contention, so it fails with a diagnosable error instead of
        hanging.
    command_timeout : float, optional
        Per-statement limit in seconds, defaulting to
        ``POSTGRES_COMMAND_TIMEOUT`` or ``0``, which disables it, matching
        ``asyncpg``.
    close_timeout : float, optional
        Seconds to wait for connections to be released on pool close,
        defaulting to ``POSTGRES_CLOSE_TIMEOUT`` or ``30``; ``0`` waits
        indefinitely. It bounds scope exit, so a leaked connection ends in
        termination instead of blocking it.
    statement_cache : int, optional
        Size of the per-connection prepared statement cache, defaulting to
        ``POSTGRES_STATEMENT_CACHE`` or ``100``, matching ``asyncpg``; ``0``
        disables it, which is required behind a proxy pooling by transaction.
    initialize : Callable[[Connection], Coroutine[None, None, None]] | None, optional
        Async hook executed by ``asyncpg`` for every newly created connection.
    connection_reset : Literal["full", "minimal"], default="full"
        What happens to a connection when it is returned to the pool. ``"full"``
        is ``asyncpg``'s own reset: listeners are cleared, an open transaction is
        rolled back and the reset query runs, which unlocks advisory locks,
        closes cursors, removes ``LISTEN`` registrations and restores session
        settings. ``"minimal"`` keeps the first two and skips the reset query,
        which saves a round trip per use. Only for pools whose users leave no
        session state behind, such as the pool of the task store.

    Raises
    ------
    ValueError
        When ``connection_reset`` is neither ``"full"`` nor ``"minimal"``.

    Notes
    -----
    Every ``POSTGRES_*`` variable is read when the pool is constructed rather
    than when this module is imported, so ``load_env`` and test monkeypatching
    apply regardless of import order.

    The resolved configuration is captured by the closures creating, acquiring
    from and closing the pool, so the instance itself carries no connection
    parameter - nothing to read back, and no credential reachable through
    ``repr`` or an observability payload rendering it.

    The connection target comes from exactly one source, never a mix of the two.
    Constructing the pool directly connects through the ``host``, ``port``,
    ``database``, ``user``, ``password``, and ``ssl`` arguments described above.
    :meth:`of` connects through a dsn and nothing else - no argument or default
    is merged into it, no parameter is taken out of it, and anything it omits is
    resolved by ``asyncpg`` itself.

    Pool behavior - the connection limit, the timeouts, the statement cache, the
    initialization hook, and the reset of released connections - is configured by
    arguments either way, as a connection string cannot express it.

    One instance owns a single pool and supports one active scope at a time.

    A cancellation leaving a transaction block terminates its connection rather
    than rolling back, and the server rolls the transaction back when the
    session ends. Awaiting the rollback waits for the server to acknowledge
    the cancelled statement and the rollback, which nothing bounds while
    ``command_timeout`` is disabled, so a connection the server no longer
    answers would never let the cancellation complete. The terminated
    connection is replaced rather than reused by the pool. Any other exception
    rolls the transaction back as usual.
    """

    # not a frozen record - the pool is created when the instance is entered, and dropped
    # when it is left
    __slots__ = (
        "_close_pool",
        "_connection_limit",
        "_pool",
        "_prepare_connection_context",
        "_prepare_pool",
    )

    _connection_limit: int
    _pool: Pool | None  # initialized on demand
    # the rest of the configuration lives in these closures, the connection limit is the
    # attribute above - see the note above
    _prepare_pool: Callable[[], Pool]
    _prepare_connection_context: Callable[[Pool, _CancelledFetch], _ConnectionContext]
    _close_pool: Callable[[Pool], Coroutine[None, None, None]]

    @classmethod
    def of(
        cls,
        dsn: str,
        *,
        connection_limit: int | Missing = Missing,
        acquire_timeout: float | Missing = Missing,
        command_timeout: float | Missing = Missing,
        close_timeout: float | Missing = Missing,
        statement_cache: int | Missing = Missing,
        initialize: Callable[[Connection], Coroutine[None, None, None]] | None = None,
        connection_reset: Literal["full", "minimal"] = "full",
    ) -> Self:
        """Create a pool connecting through the given dsn.

        Parameters
        ----------
        dsn : str
            Complete connection specification using the ``postgres`` or
            ``postgresql`` scheme, handed to ``asyncpg`` verbatim.
        connection_limit : int, optional
            Maximum number of connections kept by the pool.
        acquire_timeout : float, optional
            Seconds to wait for a free connection; ``0`` waits indefinitely.
        command_timeout : float, optional
            Per-statement limit in seconds; ``0`` disables it.
        close_timeout : float, optional
            Seconds to wait for connections to be released on pool close.
        statement_cache : int, optional
            Size of the per-connection prepared statement cache; ``0`` disables
            it, which is required behind a proxy pooling by transaction.
        initialize : Callable[[Connection], Coroutine[None, None, None]] | None, default=None
            Optional async hook executed by ``asyncpg`` for every newly created
            connection.
        connection_reset : Literal["full", "minimal"], default="full"
            What happens to a connection when it is returned to the pool:
            ``"full"`` is ``asyncpg``'s own reset, ``"minimal"`` clears
            listeners and rolls back an open transaction but skips the reset
            query. Only for pools whose users leave no session state behind,
            such as the pool of the task store.

        Returns
        -------
        Self
            Pool configuration ready to be used as a disposable.

        Raises
        ------
        ValueError
            When ``connection_reset`` is neither ``"full"`` nor ``"minimal"``.

        Notes
        -----
        The dsn is the sole connection specification: nothing is merged into it
        and nothing is taken out of it, so host lists, unix socket directories,
        percent-encoded credentials, and unmodelled options such as
        ``sslrootcert``, ``application_name`` or ``target_session_attrs`` all
        keep working with full libpq fidelity. Every connection parameter the
        dsn omits falls back to ``asyncpg``'s own resolution - ``PGHOST``,
        ``PGUSER``, ``PGPASSWORD``, ``.pgpass``, service files - rather than to
        the ``POSTGRES_*`` defaults, which apply to the connection arguments
        only. The pool settings above still resolve their own variables, as
        those describe the pool rather than the connection.

        The dsn is not inspected, so anything ``asyncpg`` does not recognize as
        a connection parameter reaches the server as a startup setting, which
        rejects the connection with ``unrecognized configuration parameter``.
        That covers the pool settings - ``connection_limit`` and friends - which
        a connection string cannot express, as well as ``connect_timeout``: pass
        those as arguments instead.

        TLS belongs to the connection specification, so the dsn owns it through
        ``sslmode`` and the ``ssl*`` options. Mind that a dsn without ``sslmode``
        therefore connects under ``asyncpg``'s default of ``prefer``, which
        silently downgrades to plaintext, and not under the ``require`` default
        of the ``ssl`` argument - state ``sslmode`` in the dsn explicitly.

        ``connect_timeout`` is worth knowing about as well: ``asyncpg`` does not
        consume it from a dsn, so it would reach the server as a startup setting.
        ``statement_cache_size`` behaves the same way - ``asyncpg`` resolves it as
        a client setting rather than a connection parameter, so it is reachable
        only through the ``statement_cache`` argument here.
        """
        return cls(
            connection_limit=connection_limit,
            acquire_timeout=acquire_timeout,
            command_timeout=command_timeout,
            close_timeout=close_timeout,
            statement_cache=statement_cache,
            initialize=initialize,
            connection_reset=connection_reset,
            _dsn=dsn,
        )

    def __init__(  # noqa: PLR0913
        self,
        *,
        host: str | Missing = Missing,
        port: str | Missing = Missing,
        database: str | Missing = Missing,
        user: str | Missing = Missing,
        password: str | Missing | None = Missing,
        ssl: SSLContext | str | bool | Missing | None = Missing,
        connection_limit: int | Missing = Missing,
        acquire_timeout: float | Missing = Missing,
        command_timeout: float | Missing = Missing,
        close_timeout: float | Missing = Missing,
        statement_cache: int | Missing = Missing,
        initialize: Callable[[Connection], Coroutine[None, None, None]] | None = None,
        connection_reset: Literal["full", "minimal"] = "full",
        _dsn: str | None = None,  # provided by `of`, which owns the dsn path
    ) -> None:
        connection_arguments: Mapping[str, Any]
        if _dsn is not None:
            # a dsn is a complete specification - nothing else is resolved
            # alongside it, as asyncpg gives explicit arguments precedence over
            # a dsn and any default here would shadow what it defines
            connection_arguments = {"dsn": _dsn}

        else:
            connection_arguments = {
                "host": host if host is not Missing else getenv_str("POSTGRES_HOST", "localhost"),
                "port": port if port is not Missing else getenv_str("POSTGRES_PORT", "5432"),
                "database": database
                if database is not Missing
                else getenv_str("POSTGRES_DATABASE", "postgres"),
                "user": user if user is not Missing else getenv_str("POSTGRES_USER", "postgres"),
                "password": password
                if password is not Missing
                else getenv_str("POSTGRES_PASSWORD"),
                "ssl": ssl if ssl is not Missing else getenv_str("POSTGRES_SSLMODE", "require"),
            }

        resolved_connection_limit: int = (
            connection_limit
            if connection_limit is not Missing
            else getenv_int("POSTGRES_CONNECTIONS", 1)
        )
        resolved_command_timeout: float = (
            command_timeout
            if command_timeout is not Missing
            else getenv_float("POSTGRES_COMMAND_TIMEOUT", 0.0)
        )
        resolved_statement_cache: int = (
            statement_cache
            if statement_cache is not Missing
            else getenv_int("POSTGRES_STATEMENT_CACHE", 100)
        )
        resolved_acquire_timeout: float = (
            acquire_timeout
            if acquire_timeout is not Missing
            else getenv_float("POSTGRES_ACQUIRE_TIMEOUT", 30.0)
        )
        resolved_close_timeout: float = (
            close_timeout
            if close_timeout is not Missing
            else getenv_float("POSTGRES_CLOSE_TIMEOUT", 30.0)
        )

        async def skip_reset(
            connection: Connection,
            /,
        ) -> None:
            return None

        if connection_reset not in ("full", "minimal"):
            raise ValueError(
                "PostgresConnectionPool connection_reset has to be 'full' or 'minimal':"
                f" {connection_reset!r}"
            )

        resolved_reset: Callable[[Connection], Coroutine[None, None, None]] | None = (
            None if connection_reset == "full" else skip_reset
        )

        def prepare_pool() -> Pool:
            return create_pool(  # ty: ignore[unsound-return] - asyncpg is untyped
                **connection_arguments,
                min_size=1,
                max_size=self._connection_limit,
                init=initialize,
                reset=resolved_reset,
                command_timeout=resolved_command_timeout or None,
                statement_cache_size=resolved_statement_cache,
            )

        def prepare_connection_context(
            pool: Pool,
            cancelled_fetch: _CancelledFetch,
            /,
        ) -> _ConnectionContext:
            return _ConnectionContext(
                _pool=pool,
                _acquire_timeout=resolved_acquire_timeout or None,
                _cancelled_fetch=cancelled_fetch,
            )

        async def close_pool(
            pool: Pool,
            /,
        ) -> None:
            async with timeout(resolved_close_timeout or None):
                await pool.close()

        self._connection_limit = resolved_connection_limit
        self._pool = None
        self._prepare_pool = prepare_pool
        self._prepare_connection_context = prepare_connection_context
        self._close_pool = close_pool

    @property
    def connection_limit(self) -> int:
        """Maximum number of connections kept by the pool, as resolved at construction."""
        return self._connection_limit

    async def __aenter__(self) -> Postgres:
        """Create the connection pool and expose contextual Postgres state.

        Returns
        -------
        Postgres
            State able to acquire individual connections from this pool.

        Raises
        ------
        PostgresException
            If this instance is already entered, or the pool cannot be created.
        """
        if self._pool is not None:
            raise PostgresException(
                "Postgres connection pool is already entered"
                " - use a separate instance for each concurrent scope",
            )

        pool: Pool | None = None
        try:
            pool = self._prepare_pool()
            self._pool = pool
            await pool

        except BaseException as exc:
            self._pool = None
            if pool is not None:
                # asyncpg does not clean up after a failed initialization, so
                # connections opened before the failing one have to be dropped
                pool.terminate()

            # cancellation propagates untouched, everything else is translated
            if isinstance(exc, Exception):
                raise PostgresException(
                    "Failed to create Postgres connection pool",
                    sqlstate=_sqlstate(exc),
                ) from exc

            raise

        return Postgres(connection_acquiring=self.acquire_connection)

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        """Close the connection pool, releasing all of its connections.

        Notes
        -----
        ``Pool.close()`` waits for every connection to be released, which never
        completes when a connection was leaked. The wait is therefore bounded by
        ``close_timeout``, after which the pool is terminated instead. That
        termination is ``asyncpg``'s own - ``Pool.close()`` terminates the pool
        on any failure, the cancellation raised by the expiring timeout
        included - so there is nothing left to clean up here. Failures are
        reported through observability rather than raised, so they cannot mask
        an exception propagating out of the scope, while cancellation of the
        surrounding task still propagates.

        This is unconditional, unlike connection release and transaction
        completion which raise when nothing else is propagating: those report a
        failure the caller can still act on - a lost commit above all - whereas
        a pool being discarded after ``asyncpg`` already terminated it leaves
        nothing to act on.
        """
        pool: Pool | None = self._pool
        self._pool = None
        if pool is None:
            return  # never entered or already closed

        try:
            await self._close_pool(pool)

        except Exception as exc:
            ctx.log_error(
                "Failed to close Postgres connection pool, terminated it instead",
                exception=exc,
            )

    def acquire_connection(
        self,
        *,
        cancelled_fetch: _CancelledFetch = "release",
    ) -> PostgresConnectionContext:
        """Return a connection-acquiring context bound to this pool.

        Parameters
        ----------
        cancelled_fetch : Literal["release", "terminate"], default="release"
            What a ``fetch`` cancelled outside of a transaction block does with the
            connection. ``"release"`` returns it to the pool as usual, which waits for
            the server to acknowledge the cancelled statement - up to
            ``acquire_timeout``, unbounded when it is disabled, on a connection the
            server no longer answers. ``"terminate"`` closes it at once and the pool
            replaces it, for a statement whose cancellation must not wait on the
            server. A statement cancelled inside a transaction block terminates the
            connection either way, by the exit of the block.

        Returns
        -------
        PostgresConnectionContext
            Async context manager yielding a contextual
            :class:`haiway.postgres.PostgresConnection`.

        Raises
        ------
        PostgresException
            If the pool has not been entered, or was already closed.

        Notes
        -----
        Nothing is executed against the server here - the connection is taken
        from the pool and handed over as is, so acquiring costs no round trip
        and ``acquire_timeout`` bounds the whole call.
        """
        pool: Pool | None = self._pool
        if pool is None:
            raise PostgresException(
                "Postgres connection pool is not initialized",
            )

        return self._prepare_connection_context(pool, cancelled_fetch)

    def acquire_listening_connection(self) -> AbstractAsyncContextManager[Connection]:
        """Return a context lending a connection of this pool for ``LISTEN``.

        A pooled connection loses its listeners when it is released, so whatever
        has to listen for notifications keeps one connection of the pool for as
        long as it listens - the driver's own connection, whose ``add_listener``
        and ``add_termination_listener`` the state of
        :meth:`acquire_connection` does not offer. It is taken like any other
        connection of the pool: it counts against ``connection_limit``, waits at
        most ``acquire_timeout`` for a free one, and records the same wait and
        occupancy metrics.

        Returns
        -------
        AbstractAsyncContextManager[Connection]
            Async context manager yielding the ``asyncpg`` connection.

        Raises
        ------
        PostgresException
            If the pool has not been entered, or was already closed, and when
            entering the context if no connection is acquired in time.

        Notes
        -----
        No listening outlives the context. Leaving it normally runs ``UNLISTEN *``,
        bounded by ``acquire_timeout`` as the release of every connection is, or by
        five seconds when it is disabled, and returns the connection to the pool:
        ``connection_reset="minimal"`` skips
        the reset query which would otherwise remove ``LISTEN`` registrations.
        The connection is terminated instead, and replaced by the pool, when the
        context is left by an exception or a cancellation, when it is closed or
        lost already, when ``UNLISTEN *`` fails or times out, and when a
        transaction is left open, whose rollback on release would undo
        ``UNLISTEN``. A failed ``UNLISTEN`` on a connection still open is logged
        and not raised, as nothing the caller did is lost. Once ``UNLISTEN *``
        succeeded, the connection listens to nothing: a cancellation arriving
        while it is returned leaves the release to finish as the release of
        every connection of the pool does, bounded by ``acquire_timeout``.

        The callbacks registered on the connection are the caller's to remove
        before leaving normally: ``asyncpg`` warns about notification and log
        listeners left on a released connection, and keeps its termination
        listeners for the next holder.
        """
        pool: Pool | None = self._pool
        if pool is None:
            raise PostgresException(
                "Postgres connection pool is not initialized",
            )

        # no fetch of the state of a connection runs on it, so what a cancelled one does is moot
        return self._prepare_connection_context(pool, "release").listening()


# how a transaction ended, recorded with its duration
type _TransactionOutcome = Literal[
    "committed",
    "rolled_back",
    "commit_failed",
    "rollback_failed",
    "terminated",
]


@final
class _TransactionContext:
    # not a frozen record - it records when the transaction begins
    __slots__ = (
        "_connection",
        "_entered_at",
        "_transaction_context",
    )

    def __init__(
        self,
        connection: PoolConnectionProxy,
        /,
        *,
        isolation: PostgresTransactionIsolation | None,
        readonly: bool,
        deferrable: bool,
    ) -> None:
        self._connection: PoolConnectionProxy = connection
        # built at once, so asyncpg refuses invalid options when the block is made
        self._transaction_context: Transaction = connection.transaction(
            isolation=isolation,
            readonly=readonly,
            deferrable=deferrable,
        )
        self._entered_at: float | None = None  # set when the transaction begins

    async def __aenter__(self) -> None:
        try:
            await self._transaction_context.__aenter__()
            self._entered_at = monotonic()

        except Exception as exc:
            raise PostgresException(
                "Failed to begin Postgres transaction",
                sqlstate=_sqlstate(exc),
            ) from exc

    def _record_completed(
        self,
        outcome: _TransactionOutcome,
    ) -> None:
        """Record the transaction lifetime, split by how it actually ended.

        A long transaction holds its snapshot and its locks for as long as it
        lives, so the duration matters on its own, and separating a commit from a
        rollback shows contention which the statement metrics cannot.

        The outcome is what the completion attempt returned, not what it intended:
        ``commit_failed`` is a transaction whose work is lost despite the block
        leaving cleanly, which is the one outcome worth alerting on.
        """
        entered_at: float | None = self._entered_at
        if entered_at is None:
            return  # never began, so there is no lifetime to report

        ctx.record_info(
            metric=TRANSACTION_DURATION_METRIC,
            value=monotonic() - entered_at,
            unit="s",
            kind="histogram",
            attributes={
                "db.system.name": DB_SYSTEM_NAME,
                "db.transaction.outcome": outcome,
            },
        )

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        if isinstance(exc_val, CancelledError):
            # Awaiting the rollback after a cancellation can wait forever - asyncpg
            # waits for the server to acknowledge a cancelled statement and then for
            # the ROLLBACK, both unbounded without a command timeout, and a
            # half-open connection answers neither. Terminating awaits nothing, the
            # server rolls the transaction back when the session ends, and asyncpg
            # hands the closed connection back to the pool, which replaces it
            try:
                _terminate(self._connection)

            finally:
                self._record_completed("terminated")

            return

        # asyncpg commits when nothing propagates out of the block and rolls back
        # otherwise, so what is leaving it decides which completion is attempted -
        # whether that completion succeeded is only known below
        outcome: _TransactionOutcome = "rolled_back" if exc_val is not None else "committed"
        try:
            await self._transaction_context.__aexit__(
                exc_type,
                exc_val,
                exc_tb,
            )

        except Exception as exc:
            # A failed commit is the only failure there is, so it has to be
            # raised - a failed rollback must not replace the exception that
            # caused the rollback, which is the more useful of the two
            if exc_val is not None:
                outcome = "rollback_failed"
                ctx.log_error(
                    "Failed to roll back Postgres transaction",
                    exception=exc,
                )
                return

            outcome = "commit_failed"
            raise PostgresException(
                "Failed to commit Postgres transaction",
                sqlstate=_sqlstate(exc),
            ) from exc

        finally:
            # in `finally` so the return and the raise above are recorded too
            self._record_completed(outcome)


@final
class _ConnectionContext:
    # not a frozen record - it holds the acquired connection until it is released
    __slots__ = (
        "_acquire_timeout",
        "_cancelled_fetch",
        "_pool",
        "_pool_context",
    )

    def __init__(
        self,
        *,
        _pool: Pool,
        _acquire_timeout: float | None,
        _cancelled_fetch: _CancelledFetch,
    ) -> None:
        self._pool: Pool = _pool
        self._acquire_timeout: float | None = _acquire_timeout
        self._cancelled_fetch: _CancelledFetch = _cancelled_fetch
        self._pool_context: PoolAcquireContext | None = None  # set by the acquire below

    def _record_acquired(
        self,
        started: float,
    ) -> None:
        """Record the wait for a connection and the pool occupancy it left behind.

        The wait is measured separately from the statement duration recorded above
        the protocol, so a slow call can be attributed to a contended pool rather
        than to the server. Occupancy is sampled here because acquiring is the
        moment it changes and the only moment the pool is in hand.
        """
        ctx.record_info(
            metric=CONNECTION_WAIT_TIME_METRIC,
            value=monotonic() - started,
            unit="s",
            kind="histogram",
            attributes=operation_attributes("acquire_connection"),
        )
        try:
            idle: int = self._pool.get_idle_size()  # ty: ignore[unsound-assignment] - asyncpg is untyped
            used: int = self._pool.get_size() - idle  # ty: ignore[unsound-assignment] - asyncpg is untyped

        except Exception:
            # occupancy is introspection, not part of acquiring a connection, so a
            # pool which cannot answer loses the gauge rather than the connection
            return

        for value, attributes in (
            (idle, IDLE_CONNECTIONS_ATTRIBUTES),
            (used, USED_CONNECTIONS_ATTRIBUTES),
        ):
            ctx.record_info(
                metric=CONNECTION_COUNT_METRIC,
                value=value,
                unit="{connection}",
                kind="gauge",
                attributes=attributes,
            )

    async def _acquire(self) -> PoolConnectionProxy:
        """Take a connection from the pool and hand it over as is.

        Nothing is executed against the server here: ``asyncpg`` replaces a
        pooled connection it knows to be closed and recycles the ones which sat
        idle for too long, so a round trip per acquire would only pay for the
        rarer case of a socket dropped without a FIN - a failover, or an idle
        timeout on a proxy or NAT in between - which the statement about to run
        reports anyway.
        """
        started: float = monotonic()
        pool_context: PoolAcquireContext = self._pool.acquire(  # ty: ignore[unsound-assignment] - asyncpg is untyped
            timeout=self._acquire_timeout,
        )
        acquired_connection: PoolConnectionProxy
        try:
            acquired_connection = await pool_context.__aenter__()  # ty: ignore[unsound-assignment] - asyncpg is untyped

        except Exception as exc:
            if isinstance(exc, TimeoutError):
                # every connection is busy and the wait ran out, which no
                # amount of statement tuning will fix - raise the limit
                ctx.record_info(
                    metric=CONNECTION_TIMEOUTS_METRIC,
                    value=1,
                    unit="{timeout}",
                    kind="counter",
                    attributes=operation_attributes("acquire_connection"),
                )

            # the wait is otherwise only recorded when it produced a
            # connection, leaving a failed acquire with nothing to show
            ctx.record_warning(
                event=CONNECTION_FAILED_EVENT,
                attributes={
                    "db.system.name": DB_SYSTEM_NAME,
                    "error.type": type(exc).__qualname__,
                    "db.client.connection.wait_time": monotonic() - started,
                },
            )
            raise PostgresException(
                "Failed to acquire Postgres connection",
                sqlstate=_sqlstate(exc),
            ) from exc

        self._pool_context = pool_context
        self._record_acquired(started)
        return acquired_connection  # ty: ignore[unsound-return] - asyncpg is untyped

    @asynccontextmanager
    async def listening(self) -> AsyncGenerator[Connection]:
        acquired_connection: PoolConnectionProxy = await self._acquire()
        try:
            # asyncpg counts the proxies of its pools among the instances of its connection,
            # which tells the type checker what the pool hands out
            if not isinstance(acquired_connection, Connection):
                raise PostgresException("Postgres pool handed out an unknown connection type")

            yield acquired_connection
            await _stop_listening(acquired_connection, self._acquire_timeout)

        except BaseException as exc:
            # whatever it listens to ends with the session, and the pool replaces the connection
            _terminate(acquired_connection)
            await self.__aexit__(type(exc), exc, exc.__traceback__)
            raise

        await self.__aexit__(None, None, None)

    async def __aenter__(self) -> PostgresConnection:
        acquired_connection: PoolConnectionProxy = await self._acquire()

        async def fetch(
            statement: str,
            /,
            *args: PostgresValue,
        ) -> Sequence[PostgresRow]:
            try:
                return tuple(
                    PostgresRow(record)
                    for record in await acquired_connection.fetch(
                        statement,
                        *args,
                    )
                )

            except CancelledError:
                # releasing waits for the server to acknowledge the cancelled statement, which
                # a half-open connection never does, up to the acquire timeout (unbounded when
                # it is disabled) - terminating awaits nothing, and the pool
                # replaces the closed connection. A transaction block terminates on its own
                # exit, so only a statement outside of one is terminated here
                match self._cancelled_fetch:
                    case "terminate":
                        _terminate_outside_transaction(acquired_connection)

                    case "release":
                        pass

                raise

            except Exception as exc:
                raise PostgresException(
                    "Failed to fetch SQL statement rows",
                    sqlstate=_sqlstate(exc),
                ) from exc

        async def execute(
            statement: str,
            /,
            *args: PostgresValue,
        ) -> str:
            # asyncpg reaches for the simple query protocol when no parameters
            # are bound, which carries a whole script and prepares nothing, and
            # for the extended one otherwise - either way it returns the command
            # tag rather than decoding a result set
            try:
                return await acquired_connection.execute(  # ty: ignore[unsound-return] - asyncpg is untyped
                    statement,
                    *args,
                )

            except Exception as exc:
                raise PostgresException(
                    "Failed to execute SQL statement",
                    sqlstate=_sqlstate(exc),
                ) from exc

        def transaction(
            *,
            isolation: PostgresTransactionIsolation | None = None,
            readonly: bool = False,
            deferrable: bool = False,
        ) -> PostgresTransactionContext:
            return _TransactionContext(
                acquired_connection,
                isolation=isolation,
                readonly=readonly,
                deferrable=deferrable,
            )

        return PostgresConnection(
            statement_fetching=fetch,
            statement_executing=execute,
            transaction_preparing=transaction,
        )

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        pool_context: PoolAcquireContext | None = self._pool_context
        self._pool_context = None
        if pool_context is None:
            return  # nothing was ever acquired

        try:
            await pool_context.__aexit__(
                exc_type,
                exc_val,
                exc_tb,
            )

        except Exception as exc:
            # releasing back to the pool is cleanup, so it must not replace the
            # exception that is already leaving the block - when nothing is, the
            # failed release is the only failure there is and has to be raised
            if exc_val is not None:
                ctx.log_error(
                    "Failed to release Postgres connection",
                    exception=exc,
                )
                return

            raise PostgresException(
                "Failed to release Postgres connection",
                sqlstate=_sqlstate(exc),
            ) from exc


def _terminate(
    connection: PoolConnectionProxy,
    /,
) -> None:
    try:
        connection.terminate()

    except InterfaceError:
        # asyncpg answers a connection terminated already - by a savepoint inside the block
        # being left - with this, and there is nothing left to do
        pass

    except Exception as exc:
        # terminating is cleanup, so it must not replace the cancellation
        ctx.log_error(
            "Failed to terminate Postgres connection",
            exception=exc,
        )


async def _stop_listening(
    connection: PoolConnectionProxy,
    acquire_timeout: float | None,
    /,
) -> None:
    # leaves the connection listening to nothing, or terminated - only a cancellation is raised
    try:
        if connection.is_in_transaction():
            # the release rolls the transaction back, and an UNLISTEN made in it with it
            _terminate(connection)
            return

        # bounded as the release is, which would run the reset query of the pool, and also when
        # the acquire timeout is disabled: a server which stops answering would hold it forever
        async with timeout(acquire_timeout or _UNLISTEN_TIMEOUT):
            await connection.execute("UNLISTEN *")

    except InterfaceError:
        # closed or lost already, released back to the pool when it was lost
        _terminate(connection)

    except Exception as exc:
        # failed or not answered: the listening ends with the session
        ctx.log_warning(
            "Failed to stop listening on Postgres connection, terminated it instead",
            exception=exc,
        )
        _terminate(connection)


def _terminate_outside_transaction(
    connection: PoolConnectionProxy,
    /,
) -> None:
    try:
        # asyncpg reads it from the last ReadyForQuery, so it is the state before the
        # cancelled statement
        in_transaction: bool = connection.is_in_transaction()  # ty: ignore[unsound-assignment] - asyncpg is untyped

    except InterfaceError:
        return  # released back to the pool when it was lost, nothing left to terminate

    if not in_transaction:
        _terminate(connection)


def _sqlstate(
    exc: BaseException,
    /,
) -> str | None:
    # the code of a server error - asyncpg declares it on each of its error classes, untyped
    if not isinstance(exc, PostgresError):
        return None

    sqlstate: object = getattr(exc, "sqlstate", None)
    return sqlstate if isinstance(sqlstate, str) else None
