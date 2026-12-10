from asyncio import CancelledError, Event, Task, create_task, timeout, wait
from collections.abc import Coroutine
from types import TracebackType
from typing import Any

import pytest
from pytest import mark, raises

pytest.importorskip("asyncpg", reason="requires the postgres extra")

from asyncpg.exceptions import InterfaceError

from haiway import ctx
from haiway.postgres import PostgresConnection, PostgresException
from haiway.postgres.client import (
    _ConnectionContext,  # pyright: ignore[reportPrivateUsage]
)


class _DriverConnection:
    """asyncpg pool connection proxy on a half-open connection.

    The server never answers once the block is left by an exception, so a
    rollback awaits forever - unless ``stalled`` is off. Terminating detaches
    the proxy like asyncpg does, so a second call raises ``InterfaceError``.
    """

    def __init__(
        self,
        *,
        stalled: bool,
    ) -> None:
        self.stalled: bool = stalled
        self.events: list[str] = []
        self.terminated: bool = False

    def transaction(
        self,
        **options: Any,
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

    async def __aenter__(self) -> Any:
        return self._connection

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        self._connection.events.append("release")


class _Pool:
    def __init__(
        self,
        connection: _DriverConnection,
    ) -> None:
        self._connection: _DriverConnection = connection

    def acquire(
        self,
        *,
        timeout: float | None = None,
    ) -> Any:
        return _AcquireContext(self._connection)

    def get_size(self) -> int:
        return 1

    def get_idle_size(self) -> int:
        return 0


def _connection_context(
    connection: _DriverConnection,
) -> Any:
    return _ConnectionContext(
        _pool=_Pool(connection),  # pyright: ignore[reportArgumentType]
        _acquire_timeout=None,
    )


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
