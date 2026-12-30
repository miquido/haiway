from asyncio import CancelledError
from collections.abc import AsyncGenerator
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from math import ceil, isfinite
from typing import TYPE_CHECKING, Final

from haiway.context import ctx

if TYPE_CHECKING:
    from haiway.postgres.state import PostgresConnection

__all__ = (
    "MIGRATIONS_ADVISORY_LOCK_STATEMENT",
    "MIGRATIONS_ADVISORY_UNLOCK_STATEMENT",
    "MIGRATIONS_LOCK_TIMEOUT_RESET_STATEMENT",
    "MIGRATIONS_LOCK_TIMEOUT_STATEMENT",
    "locked_session",
)

MIGRATIONS_ADVISORY_LOCK_STATEMENT: Final[str] = """\
SELECT pg_advisory_lock($1::BIGINT);\
"""
MIGRATIONS_ADVISORY_UNLOCK_STATEMENT: Final[str] = """\
SELECT pg_advisory_unlock($1::BIGINT);\
"""
# plain SET cannot be parameterized, set_config can
MIGRATIONS_LOCK_TIMEOUT_STATEMENT: Final[str] = """\
SELECT set_config('lock_timeout', $1, false);\
"""
# RESET restores the configured default instead of pinning the pooled connection to 0
MIGRATIONS_LOCK_TIMEOUT_RESET_STATEMENT: Final[str] = """\
RESET lock_timeout;\
"""


def locked_session(
    connection: PostgresConnection,
    /,
    *,
    key: int,
    timeout: float,
    subject: str,
) -> AbstractAsyncContextManager[None]:
    # refused when called rather than when entered: a caller translating the failures of the
    # statements of the session around entering it does not translate a wrong argument as well
    if isinstance(timeout, bool) or not isfinite(timeout) or timeout < 0:
        raise ValueError(
            f"The {subject} lock timeout has to be finite and not below 0: {timeout!r}"
        )

    return _locked_session(
        connection,
        key=key,
        # whole milliseconds, a bound under one never becomes the 0 which disables it
        lock_timeout=f"{ceil(timeout * 1000)}ms",
        subject=subject,
    )


@asynccontextmanager
async def _locked_session(
    connection: PostgresConnection,
    /,
    *,
    key: int,
    lock_timeout: str,
    subject: str,
) -> AsyncGenerator[None]:
    locked: bool = False
    cancelled: bool = False
    try:
        # lock_timeout is a session setting: it bounds acquiring the advisory lock and every
        # lock a statement waits on until it is reset
        await connection.execute(MIGRATIONS_LOCK_TIMEOUT_STATEMENT, lock_timeout)
        await connection.execute(MIGRATIONS_ADVISORY_LOCK_STATEMENT, key)
        locked = True
        yield

    except CancelledError:
        # a transaction cancelled meanwhile terminated the connection, so nothing more is
        # awaited on it
        cancelled = True
        raise

    finally:
        # best effort: a failed block commonly leaves the connection unusable, and a failure
        # here must not replace the error leaving the block. Releasing the connection to a pool
        # with connection_reset="full" unlocks and resets the session anyway, one with
        # "minimal" keeps whatever this cleanup fails to undo
        if not cancelled:  # ty: ignore[redundant-condition-strict] - set when cancelled, above
            if locked:  # ty: ignore[redundant-condition-strict] - unset when acquiring failed
                try:
                    await connection.execute(MIGRATIONS_ADVISORY_UNLOCK_STATEMENT, key)

                except Exception as exc:
                    ctx.log_error(f"Failed to release the {subject} lock", exception=exc)

            try:
                await connection.execute(MIGRATIONS_LOCK_TIMEOUT_RESET_STATEMENT)

            except Exception as exc:
                ctx.log_error(f"Failed to reset the {subject} lock timeout", exception=exc)
