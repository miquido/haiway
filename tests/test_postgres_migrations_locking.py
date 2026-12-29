from asyncio import CancelledError, Event, create_task
from collections.abc import AsyncGenerator, Mapping, Sequence
from contextlib import asynccontextmanager
from types import TracebackType

import pytest

pytest.importorskip("asyncpg", reason="requires the postgres extra")

from haiway import ctx
from haiway.postgres.locking import (
    MIGRATIONS_ADVISORY_LOCK_STATEMENT,
    MIGRATIONS_ADVISORY_UNLOCK_STATEMENT,
    MIGRATIONS_LOCK_TIMEOUT_RESET_STATEMENT,
    MIGRATIONS_LOCK_TIMEOUT_STATEMENT,
)
from haiway.postgres.state import (
    MIGRATION_COMPLETION_STATEMENT,
    MIGRATIONS_TABLE_CREATE_STATEMENT,
    MIGRATIONS_TABLE_UPGRADE_STATEMENT,
    Postgres,
    PostgresConnection,
)
from haiway.postgres.types import PostgresException, PostgresRow, PostgresValue


class _FakeTransaction:
    def __init__(
        self,
        *,
        isolation: str | None = None,
        readonly: bool = False,
        deferrable: bool = False,
    ) -> None:
        self.isolation = isolation
        self.readonly = readonly
        self.deferrable = deferrable

    async def __aenter__(self) -> None:
        return None

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        return None


def _connection(
    executed: list[str],
    arguments: list[tuple[PostgresValue, ...]] | None = None,
    errors: Mapping[str, BaseException] | None = None,
) -> PostgresConnection:
    def record(
        statement: str,
        args: tuple[PostgresValue, ...],
    ) -> None:
        executed.append(statement.strip())
        if arguments is not None:
            arguments.append(args)

        if errors is not None and statement in errors:
            raise errors[statement]

    # fetch and execute are separate driver calls, but the migration runner uses
    # both - recording them together keeps the observed order the issued order
    async def fetch(
        statement: str,
        /,
        *args: PostgresValue,
    ) -> Sequence[PostgresRow]:
        record(statement, args)
        return ()

    async def execute(
        statement: str,
        /,
        *args: PostgresValue,
    ) -> str:
        record(statement, args)
        return "FAKE"

    return PostgresConnection(
        statement_fetching=fetch,
        statement_executing=execute,
        transaction_preparing=_FakeTransaction,
    )


def _postgres(
    executed: list[str],
    arguments: list[tuple[PostgresValue, ...]] | None = None,
    errors: Mapping[str, BaseException] | None = None,
) -> Postgres:
    @asynccontextmanager
    async def acquire() -> AsyncGenerator[PostgresConnection]:
        yield _connection(executed, arguments, errors)

    return Postgres(connection_acquiring=acquire)  # ty: ignore[invalid-argument-type]


@pytest.mark.asyncio
async def test_execute_migrations_uses_advisory_lock() -> None:
    executed: list[str] = []
    arguments: list[tuple[PostgresValue, ...]] = []

    postgres = _postgres(executed, arguments)

    async def migration(
        connection: PostgresConnection,
    ) -> None:
        await connection.execute("SELECT 1;")

    async with ctx.scope("postgres-migrations-lock", postgres):
        await postgres.execute_migrations([migration])

    assert executed[0] == MIGRATIONS_LOCK_TIMEOUT_STATEMENT.strip()
    # the timeout is passed as a parameter, never formatted into the SQL
    assert arguments[0] == ("300000ms",)
    assert executed[1] == MIGRATIONS_ADVISORY_LOCK_STATEMENT.strip()
    assert MIGRATIONS_TABLE_CREATE_STATEMENT.strip() in executed
    assert MIGRATION_COMPLETION_STATEMENT.strip() in executed
    assert executed[-2] == MIGRATIONS_ADVISORY_UNLOCK_STATEMENT.strip()
    assert executed[-1] == MIGRATIONS_LOCK_TIMEOUT_RESET_STATEMENT.strip()


@pytest.mark.asyncio
async def test_execute_migrations_upgrades_the_table_under_the_lock() -> None:
    # the table shape is settled before the version is read and before any
    # migration runs, while the advisory lock keeps other migrators out
    executed: list[str] = []

    postgres = _postgres(executed)

    async def migration(
        connection: PostgresConnection,
    ) -> None:
        await connection.execute("SELECT 1;")

    async with ctx.scope("postgres-migrations-upgrade", postgres):
        await postgres.execute_migrations([migration])

    assert executed[1] == MIGRATIONS_ADVISORY_LOCK_STATEMENT.strip()
    assert executed[2] == MIGRATIONS_TABLE_CREATE_STATEMENT.strip()
    assert executed[3] == MIGRATIONS_TABLE_UPGRADE_STATEMENT.strip()
    assert executed.index("SELECT 1;") > 3


@pytest.mark.asyncio
async def test_execute_migrations_unlocks_on_migration_error() -> None:
    executed: list[str] = []

    postgres = _postgres(executed)

    async def failing_migration(
        connection: PostgresConnection,
    ) -> None:
        raise RuntimeError("boom")

    async with ctx.scope("postgres-migrations-lock-failure", postgres):
        with pytest.raises(RuntimeError, match="boom"):
            await postgres.execute_migrations([failing_migration])

    assert executed[0] == MIGRATIONS_LOCK_TIMEOUT_STATEMENT.strip()
    assert executed[1] == MIGRATIONS_ADVISORY_LOCK_STATEMENT.strip()
    assert executed[-2] == MIGRATIONS_ADVISORY_UNLOCK_STATEMENT.strip()
    assert executed[-1] == MIGRATIONS_LOCK_TIMEOUT_RESET_STATEMENT.strip()


async def _noop_migration(
    connection: PostgresConnection,
) -> None:
    await connection.execute("SELECT 1;")


@pytest.mark.asyncio
async def test_execute_migrations_never_truncates_a_fractional_timeout_to_no_limit() -> None:
    executed: list[str] = []
    arguments: list[tuple[PostgresValue, ...]] = []

    postgres = _postgres(executed, arguments)

    async with ctx.scope("postgres-migrations-fraction", postgres):
        await postgres.execute_migrations([_noop_migration], timeout=0.5)

    assert executed[0] == MIGRATIONS_LOCK_TIMEOUT_STATEMENT.strip()
    # "0s" would disable the bound instead of keeping it at half a second
    assert arguments[0] == ("500ms",)


@pytest.mark.asyncio
@pytest.mark.parametrize("timeout", (-1, float("inf"), float("nan"), True))
async def test_execute_migrations_refuses_an_invalid_timeout_before_any_statement(
    timeout: float,
) -> None:
    executed: list[str] = []

    postgres = _postgres(executed)

    async with ctx.scope("postgres-migrations-invalid-timeout", postgres):
        with pytest.raises(ValueError, match="timeout"):
            await postgres.execute_migrations([_noop_migration], timeout=timeout)

    assert executed == []


@pytest.mark.asyncio
async def test_execute_migrations_awaits_nothing_more_when_cancelled() -> None:
    executed: list[str] = []
    started = Event()

    postgres = _postgres(executed)

    async def hanging_migration(
        connection: PostgresConnection,
    ) -> None:
        await connection.execute("SELECT 1;")
        started.set()
        await Event().wait()

    async def migrate() -> None:
        async with ctx.scope("postgres-migrations-cancelled", postgres):
            await postgres.execute_migrations([hanging_migration])

    task = create_task(migrate())
    await started.wait()
    task.cancel()
    with pytest.raises(CancelledError):
        await task

    # the cancelled transaction terminated the connection: nothing more runs on it
    assert executed[-1] == "SELECT 1;"
    assert MIGRATIONS_ADVISORY_UNLOCK_STATEMENT.strip() not in executed
    assert MIGRATIONS_LOCK_TIMEOUT_RESET_STATEMENT.strip() not in executed


@pytest.mark.asyncio
async def test_execute_migrations_resets_without_unlocking_when_the_lock_fails() -> None:
    executed: list[str] = []

    postgres = _postgres(
        executed,
        errors={MIGRATIONS_ADVISORY_LOCK_STATEMENT: PostgresException("lock timeout")},
    )

    async with ctx.scope("postgres-migrations-lock-refused", postgres):
        with pytest.raises(PostgresException, match="lock timeout"):
            await postgres.execute_migrations([_noop_migration])

    assert executed == [
        MIGRATIONS_LOCK_TIMEOUT_STATEMENT.strip(),
        MIGRATIONS_ADVISORY_LOCK_STATEMENT.strip(),
        MIGRATIONS_LOCK_TIMEOUT_RESET_STATEMENT.strip(),
    ]


@pytest.mark.asyncio
async def test_execute_migrations_keeps_the_migration_error_when_cleanup_fails() -> None:
    executed: list[str] = []

    postgres = _postgres(
        executed,
        errors={
            MIGRATIONS_ADVISORY_UNLOCK_STATEMENT: PostgresException("connection lost"),
            MIGRATIONS_LOCK_TIMEOUT_RESET_STATEMENT: PostgresException("connection lost"),
        },
    )

    async def failing_migration(
        connection: PostgresConnection,
    ) -> None:
        raise RuntimeError("boom")

    async with ctx.scope("postgres-migrations-cleanup-failure", postgres):
        with pytest.raises(RuntimeError, match="boom"):
            await postgres.execute_migrations([failing_migration])

    # both cleanup steps are tried even though the first one failed
    assert executed[-2:] == [
        MIGRATIONS_ADVISORY_UNLOCK_STATEMENT.strip(),
        MIGRATIONS_LOCK_TIMEOUT_RESET_STATEMENT.strip(),
    ]
