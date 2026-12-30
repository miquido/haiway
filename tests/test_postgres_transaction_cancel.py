import logging
from asyncio import CancelledError, Event, Task, create_task, timeout, wait
from collections.abc import Coroutine, Generator, Mapping, Sequence
from datetime import UTC, datetime
from types import TracebackType
from typing import Any, Literal, Never, override
from uuid import UUID

import pytest
from pytest import MonkeyPatch, mark, raises

pytest.importorskip("asyncpg", reason="requires the postgres extra")

from asyncpg.connection import _ConnectionProxy
from asyncpg.exceptions import InterfaceError

from haiway import ctx
from haiway.context.jobs.types import JobClaim, JobClaimWait, JobOutcomeWait
from haiway.postgres import (
    PostgresConnection,
    PostgresConnectionPool,
    PostgresException,
    PostgresJobStore,
)
from haiway.postgres import client as client_module
from haiway.postgres.client import (
    _ConnectionContext,
)
from haiway.postgres.jobs import statements as statements_module


class _DriverConnection(_ConnectionProxy):
    """asyncpg pool connection proxy on a half-open connection.

    The server never answers once the block is left by an exception, so a
    rollback awaits forever - unless ``stalled`` is off. The same holds for
    releasing a connection whose statement was cancelled, which waits for the
    server to acknowledge the cancellation, unless it was terminated. The
    ``hanging`` statement is never answered. Terminating detaches the proxy
    like asyncpg does, so a second call raises ``InterfaceError``. asyncpg counts its
    proxies among the instances of its ``Connection``, by their base class.
    """

    def __init__(
        self,
        *,
        stalled: bool,
        hanging: str | None = None,
        rows: Mapping[str, Sequence[Mapping[str, Any]]] | None = None,
    ) -> None:
        self.stalled: bool = stalled
        self.hanging: str | None = hanging
        self.rows: Mapping[str, Sequence[Mapping[str, Any]]] = rows or {}
        self.hanging_entered: Event = Event()
        self.events: list[str] = []
        self.terminated: bool = False
        self.transactions: int = 0
        self.unacknowledged: bool = False

    def is_in_transaction(self) -> bool:
        return self.transactions > 0

    async def fetch(
        self,
        statement: str,
        *args: object,
    ) -> Sequence[Mapping[str, Any]]:
        self.events.append("fetch")
        if statement == self.hanging:
            self.unacknowledged = True  # only a cancellation leaves the wait below
            self.hanging_entered.set()
            await Event().wait()

        return self.rows.get(statement, ())

    async def execute(
        self,
        statement: str,
        *args: object,
    ) -> str:
        self.events.append(statement)
        if statement == self.hanging:
            self.hanging_entered.set()
            await Event().wait()

        return statement.split(" ", 1)[0]

    def transaction(
        self,
        **options: object,
    ) -> _DriverTransaction:
        return _DriverTransaction(self)

    def terminate(self) -> None:
        self.events.append("terminate")
        if self.terminated:
            raise InterfaceError(
                "cannot call Connection.terminate(): connection has been released back to the pool"
            )

        self.terminated = True


class _DriverTransaction:
    def __init__(
        self,
        connection: _DriverConnection,
    ) -> None:
        self._connection: _DriverConnection = connection

    async def __aenter__(self) -> None:
        self._connection.events.append("begin")
        self._connection.transactions += 1

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        if self._connection.terminated:
            # asyncpg checks the connection before completing the transaction
            raise InterfaceError(
                "cannot call Transaction.__aexit__(): the underlying connection is closed"
            )

        self._connection.transactions -= 1
        if exc_val is None:
            self._connection.events.append("commit")
            return

        self._connection.events.append("rollback")
        if self._connection.stalled:
            await Event().wait()  # the cancellation acknowledgement never arrives


class _AcquireContext:
    def __init__(
        self,
        connection: _DriverConnection,
    ) -> None:
        self._connection: _DriverConnection = connection

    async def __aenter__(self) -> _DriverConnection:
        return self._connection

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        self._connection.events.append("release")
        if (
            self._connection.unacknowledged
            and self._connection.stalled
            and not self._connection.terminated
        ):
            await Event().wait()  # the cancellation acknowledgement never arrives


class _Pool:
    def __init__(
        self,
        connection: _DriverConnection,
    ) -> None:
        self._connection: _DriverConnection = connection

    def __await__(self) -> Generator[Any, None, _Pool]:
        async def ready() -> _Pool:
            return self

        return ready().__await__()

    async def close(self) -> None:
        pass

    def acquire(
        self,
        *,
        timeout: float | None = None,
    ) -> object:
        return _AcquireContext(self._connection)

    def get_size(self) -> int:
        return 1

    def get_idle_size(self) -> int:
        return 0


def _connection_context(
    connection: _DriverConnection,
    cancelled_fetch: Literal["release", "terminate"] = "release",
) -> _ConnectionContext:
    return _ConnectionContext(
        _pool=_Pool(connection),  # ty: ignore[invalid-argument-type] - a fake
        _acquire_timeout=None,
        _cancelled_fetch=cancelled_fetch,
    )


def _connection_pool(
    monkeypatch: MonkeyPatch,
    connection: _DriverConnection,
    *,
    acquire_timeout: float = 30.0,
) -> PostgresConnectionPool:
    def create_pool(*_: object, **__: object) -> _Pool:
        return _Pool(connection)

    monkeypatch.setattr(client_module, "create_pool", create_pool)
    return PostgresConnectionPool(connection_limit=1, acquire_timeout=acquire_timeout)


async def _finished(
    call: Coroutine[None, None, None],
    /,
    *,
    cancel_when: Event | None = None,
) -> Task[None]:
    # leaving the block awaits nothing that talks to the server, so it is over almost
    # at once - the bound only turns a stalled rollback into a failure instead of a hang
    task: Task[None] = create_task(call)
    try:
        if cancel_when is not None:
            await cancel_when.wait()
            task.cancel()

        done, _ = await wait((task,), timeout=1)
        assert task in done, "leaving the transaction never completed"

    finally:
        task.cancel()  # unblocks a stalled rollback when the assertion above failed

    return task


@mark.asyncio
async def test_cancelled_transaction_terminates_instead_of_awaiting_the_rollback() -> None:
    connection = _DriverConnection(stalled=True)
    entered = Event()

    async def stalled_call() -> None:
        async with _connection_context(connection) as postgres:
            assert isinstance(postgres, PostgresConnection)
            async with postgres.transaction():
                entered.set()
                await Event().wait()  # a statement the server never answers

    async with ctx.scope("test"):
        task = await _finished(stalled_call(), cancel_when=entered)

    assert task.cancelled()
    assert connection.events == ["begin", "terminate", "release"]


@mark.asyncio
async def test_expiring_timeout_terminates_the_transaction_and_raises_timeout() -> None:
    # the timeout cancels the block and turns the cancellation into a timeout only
    # outside of it, so the transaction sees the cancellation
    connection = _DriverConnection(stalled=True)

    async def stalled_call() -> None:
        async with timeout(0.01):
            async with _connection_context(connection) as postgres:
                async with postgres.transaction():
                    await Event().wait()

    async with ctx.scope("test"):
        task = await _finished(stalled_call())

    with raises(TimeoutError):
        task.result()

    assert connection.events == ["begin", "terminate", "release"]


@mark.asyncio
async def test_failing_transaction_still_rolls_back() -> None:
    connection = _DriverConnection(stalled=False)

    async with ctx.scope("test"):
        with raises(ValueError, match="body failed"):
            async with _connection_context(connection) as postgres:
                async with postgres.transaction():
                    raise ValueError("body failed")

    assert connection.events == ["begin", "rollback", "release"]


@mark.asyncio
async def test_cancelled_nested_transaction_propagates_the_cancellation() -> None:
    # the savepoint terminates the connection, so the outer transaction left by the
    # same cancellation finds it gone - which must neither hang nor replace it
    connection = _DriverConnection(stalled=True)
    entered = Event()

    async def stalled_call() -> None:
        async with _connection_context(connection) as postgres:
            async with postgres.transaction():
                async with postgres.transaction():
                    entered.set()
                    await Event().wait()

    async with ctx.scope("test"):
        task = await _finished(stalled_call(), cancel_when=entered)

    assert task.cancelled()
    assert connection.events == ["begin", "begin", "terminate", "terminate", "release"]


@mark.asyncio
async def test_outer_transaction_cannot_commit_after_a_cancelled_savepoint() -> None:
    # a savepoint stopped by a timeout costs the whole connection, so the outer
    # transaction carrying on has lost its work and the commit says so
    connection = _DriverConnection(stalled=True)

    async def recovering_call() -> None:
        async with _connection_context(connection) as postgres:
            async with postgres.transaction():
                with raises(TimeoutError):
                    async with timeout(0.01):
                        async with postgres.transaction():
                            await Event().wait()

    async with ctx.scope("test"):
        task = await _finished(recovering_call())

    with raises(PostgresException, match="Failed to commit"):
        task.result()

    assert connection.events == ["begin", "begin", "terminate", "release"]


@mark.asyncio
async def test_failed_termination_does_not_replace_the_cancellation() -> None:
    class _BrokenConnection(_DriverConnection):
        @override
        def terminate(self) -> None:
            raise RuntimeError("terminate boom")

    connection = _BrokenConnection(stalled=True)

    async def cancelled_call() -> None:
        async with _connection_context(connection) as postgres:
            async with postgres.transaction():
                raise CancelledError()

    async with ctx.scope("test"):
        task = await _finished(cancelled_call())

    assert task.cancelled()
    assert connection.events == ["begin", "release"]


# the schema check of the store finds the schema, and the claim finds one candidate
_STORE_ROWS: Mapping[str, Sequence[Mapping[str, Any]]] = {
    statements_module.JOBS_SCHEMA_CHECK_STATEMENT: (
        {"missing": None, "blank": False, "relation": 1},
    ),
    statements_module.JOB_CLAIM_CANDIDATE_STATEMENT: (
        {
            "identifier": UUID(int=2),
            "name": "job",
            "claimable": datetime(2026, 12, 2, 12, 0, tzinfo=UTC),
            "cutoff": datetime(2026, 12, 2, 12, 0, tzinfo=UTC),
        },
    ),
}


async def _claim(
    connection_pool: PostgresConnectionPool,
) -> None:
    # polling: a listening store needs a pool of more than the one connection of the fake
    async with PostgresJobStore(connection_pool, waking="polling").open() as session:
        await session.claim(JobClaim(runner=UUID(int=1), limits={"job": 5.0}))


@mark.asyncio
async def test_cancelled_claim_terminates_the_candidate_query(
    monkeypatch: MonkeyPatch,
) -> None:
    # the candidate query runs outside of a transaction block, so releasing its connection
    # would wait for the server to acknowledge the cancelled statement
    connection = _DriverConnection(
        stalled=True,
        hanging=statements_module.JOB_CLAIM_CANDIDATE_STATEMENT,
        rows=_STORE_ROWS,
    )

    async with ctx.scope("test"):
        task = await _finished(
            _claim(_connection_pool(monkeypatch, connection)),
            cancel_when=connection.hanging_entered,
        )

    assert task.cancelled()
    assert connection.events == ["fetch", "release", "fetch", "terminate", "release"]


@mark.asyncio
async def test_cancelled_claimable_wait_terminates_its_read(
    monkeypatch: MonkeyPatch,
) -> None:
    # the read of a wait runs outside of a transaction block, as the candidate query does, and
    # a wait is cancelled often - by the bound of the runtime and by the shutdown
    connection = _DriverConnection(
        stalled=True,
        hanging=statements_module.JOB_CLAIMABLE_DELAY_STATEMENT,
        rows=_STORE_ROWS,
    )

    async def waiting() -> None:
        # polling: a listening store needs a pool of more than the one connection of the fake
        async with PostgresJobStore(
            _connection_pool(monkeypatch, connection),
            waking="polling",
        ).open() as session:
            await session.await_claimable(JobClaimWait(names={"job"}))

    async with ctx.scope("test"):
        task = await _finished(waiting(), cancel_when=connection.hanging_entered)

    assert task.cancelled()
    assert connection.events == ["fetch", "release", "fetch", "terminate", "release"]


@mark.asyncio
async def test_cancelled_outcome_wait_terminates_its_read(
    monkeypatch: MonkeyPatch,
) -> None:
    # the read of an outcome wait as the read of a wait for claimable jobs: the runtime cancels
    # it after its bound, and a caller whenever it likes
    connection = _DriverConnection(
        stalled=True,
        hanging=statements_module.JOB_RESULT_STATEMENT,
        rows=_STORE_ROWS,
    )

    async def waiting() -> None:
        async with PostgresJobStore(
            _connection_pool(monkeypatch, connection),
            waking="polling",
        ).open() as session:
            await session.await_outcome(JobOutcomeWait(identifier=UUID(int=2)))

    async with ctx.scope("test"):
        task = await _finished(waiting(), cancel_when=connection.hanging_entered)

    assert task.cancelled()
    assert connection.events == ["fetch", "release", "fetch", "terminate", "release"]


@mark.asyncio
async def test_cancelled_claim_in_its_transaction_terminates_only_once(
    monkeypatch: MonkeyPatch,
) -> None:
    # a statement within the transaction block is terminated by the block alone
    connection = _DriverConnection(
        stalled=True,
        hanging=statements_module.JOB_CLAIM_LOCK_STATEMENT,
        rows=_STORE_ROWS,
    )

    async with ctx.scope("test"):
        task = await _finished(
            _claim(_connection_pool(monkeypatch, connection)),
            cancel_when=connection.hanging_entered,
        )

    assert task.cancelled()
    assert connection.events == [
        "fetch",
        "release",
        "fetch",
        "begin",
        "fetch",
        "terminate",
        "release",
    ]


@mark.asyncio
async def test_cancelled_plain_fetch_releases_without_terminating(
    monkeypatch: MonkeyPatch,
) -> None:
    # the server acknowledges the cancellation, so the release completes
    connection = _DriverConnection(stalled=False, hanging="SELECT 1")

    async def cancelled_call() -> None:
        async with _connection_pool(monkeypatch, connection) as postgres:
            async with postgres.acquire_connection() as postgres_connection:
                await postgres_connection.fetch("SELECT 1")

    async with ctx.scope("test"):
        task = await _finished(cancelled_call(), cancel_when=connection.hanging_entered)

    assert task.cancelled()
    assert connection.events == ["fetch", "release"]


@mark.asyncio
@mark.parametrize(
    ("cancelled_fetch", "events"),
    (
        ("terminate", ["fetch", "terminate", "release"]),
        ("release", ["fetch", "release"]),
    ),
)
async def test_pool_acquisition_chooses_what_a_cancelled_fetch_does_with_its_connection(
    monkeypatch: MonkeyPatch,
    cancelled_fetch: Literal["release", "terminate"],
    events: list[str],
) -> None:
    connection = _DriverConnection(stalled=cancelled_fetch == "terminate", hanging="SELECT 1")
    pool: PostgresConnectionPool = _connection_pool(monkeypatch, connection)

    async def cancelled_call() -> None:
        async with pool:
            async with pool.acquire_connection(cancelled_fetch=cancelled_fetch) as postgres:
                await postgres.fetch("SELECT 1")

    async with ctx.scope("test"):
        task = await _finished(cancelled_call(), cancel_when=connection.hanging_entered)

    assert task.cancelled()
    assert connection.events == events


@mark.asyncio
async def test_failed_fetch_termination_does_not_replace_the_cancellation() -> None:
    class _BrokenConnection(_DriverConnection):
        @override
        def terminate(self) -> None:
            raise RuntimeError("terminate boom")

    connection = _BrokenConnection(stalled=False, hanging="SELECT 1")

    async def cancelled_call() -> None:
        async with _connection_context(connection, "terminate") as postgres:
            await postgres.fetch("SELECT 1")

    async with ctx.scope("test"):
        task = await _finished(cancelled_call(), cancel_when=connection.hanging_entered)

    assert task.cancelled()
    assert connection.events == ["fetch", "release"]


@mark.asyncio
async def test_fetch_detached_by_a_lost_connection_keeps_the_cancellation() -> None:
    # asyncpg detaches the proxy when the connection is lost, so every call on it raises -
    # the lost connection has nothing left to terminate
    class _DetachedConnection(_DriverConnection):
        @override
        def is_in_transaction(self) -> bool:
            raise InterfaceError(
                "cannot call Connection.is_in_transaction():"
                " connection has been released back to the pool"
            )

    connection = _DetachedConnection(stalled=False, hanging="SELECT 1")

    async def cancelled_call() -> None:
        async with _connection_context(connection, "terminate") as postgres:
            await postgres.fetch("SELECT 1")

    async with ctx.scope("test"):
        task = await _finished(cancelled_call(), cancel_when=connection.hanging_entered)

    assert task.cancelled()
    assert connection.events == ["fetch", "release"]


async def _listened(
    connection: _DriverConnection,
    /,
    *,
    acquire_timeout: float = 30.0,
    body: Coroutine[None, None, None] | None = None,
    monkeypatch: MonkeyPatch,
) -> None:
    # takes the connection from the pool to listen on it, runs the body and leaves
    pool: PostgresConnectionPool = _connection_pool(
        monkeypatch,
        connection,
        acquire_timeout=acquire_timeout,
    )
    async with pool:
        async with pool.acquire_listening_connection() as listening:
            assert listening is connection
            if body is not None:
                await body


@mark.asyncio
async def test_listening_connection_left_normally_stops_listening_and_is_released(
    monkeypatch: MonkeyPatch,
) -> None:
    connection = _DriverConnection(stalled=False)

    async with ctx.scope("test"):
        await _listened(connection, monkeypatch=monkeypatch)

    assert connection.events == ["UNLISTEN *", "release"]


@mark.asyncio
async def test_listening_connection_left_by_an_exception_is_terminated(
    monkeypatch: MonkeyPatch,
) -> None:
    connection = _DriverConnection(stalled=True)

    async def failing() -> None:
        raise ValueError("body failed")

    async with ctx.scope("test"):
        with raises(ValueError, match="body failed"):
            await _listened(connection, body=failing(), monkeypatch=monkeypatch)

    assert connection.events == ["terminate", "release"]


@mark.asyncio
async def test_listening_connection_left_by_a_cancellation_is_terminated(
    monkeypatch: MonkeyPatch,
) -> None:
    connection = _DriverConnection(stalled=True)
    entered = Event()

    async def listening() -> None:
        entered.set()
        await Event().wait()

    async with ctx.scope("test"):
        task = await _finished(
            _listened(connection, body=listening(), monkeypatch=monkeypatch),
            cancel_when=entered,
        )

    assert task.cancelled()
    assert connection.events == ["terminate", "release"]


@mark.asyncio
async def test_listening_connection_failing_to_stop_listening_is_terminated(
    monkeypatch: MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    class _FailingConnection(_DriverConnection):
        @override
        async def execute(
            self,
            statement: str,
            *args: object,
        ) -> str:
            self.events.append(statement)
            raise ConnectionResetError("reset by peer")

    connection = _FailingConnection(stalled=False)

    async with ctx.scope("test"):
        await _listened(connection, monkeypatch=monkeypatch)

    assert connection.events == ["UNLISTEN *", "terminate", "release"]
    assert any(
        "Failed to stop listening on Postgres connection, terminated it instead"
        in record.getMessage()
        for record in caplog.records
    )


@mark.asyncio
@mark.parametrize("acquire_timeout", (0.01, 0.0))
async def test_listening_connection_not_answering_its_unlisten_is_terminated(
    monkeypatch: MonkeyPatch,
    acquire_timeout: float,
) -> None:
    # bounded by the acquire timeout, as the release of the pool is, or when it is disabled
    # by a bound of its own
    monkeypatch.setattr(client_module, "_UNLISTEN_TIMEOUT", 0.01)
    connection = _DriverConnection(stalled=True, hanging="UNLISTEN *")

    async with ctx.scope("test"):
        task = await _finished(
            _listened(connection, acquire_timeout=acquire_timeout, monkeypatch=monkeypatch)
        )

    assert task.result() is None
    assert connection.events == ["UNLISTEN *", "terminate", "release"]


@mark.asyncio
async def test_listening_connection_cancelled_while_it_stops_listening_is_terminated(
    monkeypatch: MonkeyPatch,
) -> None:
    connection = _DriverConnection(stalled=True, hanging="UNLISTEN *")

    async with ctx.scope("test"):
        task = await _finished(
            _listened(connection, monkeypatch=monkeypatch),
            cancel_when=connection.hanging_entered,
        )

    assert task.cancelled()
    assert connection.events == ["UNLISTEN *", "terminate", "release"]


@mark.asyncio
async def test_listening_connection_lost_meanwhile_is_released_without_a_warning(
    monkeypatch: MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # asyncpg detaches the proxy of a lost connection, so every call on it raises
    class _LostConnection(_DriverConnection):
        @override
        async def execute(
            self,
            statement: str,
            *args: object,
        ) -> str:
            self.events.append(statement)
            raise InterfaceError(
                "cannot call Connection.execute(): connection has been released back to the pool"
            )

    connection = _LostConnection(stalled=False)

    async with ctx.scope("test"):
        await _listened(connection, monkeypatch=monkeypatch)

    assert connection.events == ["UNLISTEN *", "terminate", "release"]
    assert not [record for record in caplog.records if record.levelno >= logging.WARNING]


@mark.asyncio
async def test_listening_connection_left_in_a_transaction_is_terminated(
    monkeypatch: MonkeyPatch,
) -> None:
    # the release rolls the transaction back, and an UNLISTEN made in it with it
    connection = _DriverConnection(stalled=False)
    connection.transactions = 1

    async with ctx.scope("test"):
        await _listened(connection, monkeypatch=monkeypatch)

    assert connection.events == ["terminate", "release"]


def test_listening_connection_of_a_pool_not_entered_raises() -> None:
    with raises(PostgresException, match="not initialized"):
        PostgresConnectionPool().acquire_listening_connection()


@mark.asyncio
async def test_listening_connection_not_acquired_in_time_raises(
    monkeypatch: MonkeyPatch,
) -> None:
    class _ExhaustedPool(_Pool):
        @override
        def acquire(
            self,
            *,
            timeout: float | None = None,
        ) -> object:
            return _ExhaustedAcquireContext()

    class _ExhaustedAcquireContext:
        async def __aenter__(self) -> Never:
            raise TimeoutError()

    connection = _DriverConnection(stalled=False)
    monkeypatch.setattr(client_module, "create_pool", lambda *_, **__: _ExhaustedPool(connection))
    pool = PostgresConnectionPool(connection_limit=1)

    async with ctx.scope("test"), pool:
        with raises(PostgresException, match="Failed to acquire Postgres connection"):
            async with pool.acquire_listening_connection():
                pass

    assert connection.events == []


@mark.parametrize("connection_limit", (0, 1))
def test_listening_store_needs_a_pool_of_two_connections(connection_limit: int) -> None:
    with raises(ValueError, match=rf"connection_limit of at least 2.*got {connection_limit}"):
        PostgresJobStore(PostgresConnectionPool(connection_limit=connection_limit))

    PostgresJobStore(PostgresConnectionPool(connection_limit=connection_limit), waking="polling")
    PostgresJobStore(PostgresConnectionPool(connection_limit=2))
