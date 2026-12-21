from collections.abc import Sequence
from contextlib import AbstractAsyncContextManager
from typing import Literal, final

from haiway.context import ctx
from haiway.postgres.client import PostgresConnectionPool
from haiway.postgres.jobs.errors import operation
from haiway.postgres.jobs.statements import (
    JOBS_SCHEMA,
    JOBS_SCHEMA_ADVISORY_LOCK_KEY,
    JOBS_SCHEMA_CHECK_STATEMENT,
)
from haiway.postgres.locking import locked_session
from haiway.postgres.types import PostgresException, PostgresRow

__all__ = (
    "SchemaComplete",
    "SchemaFound",
    "SchemaMissing",
    "incomplete",
    "migrate_postgres_jobs",
    "schema_found",
)


@final
class SchemaComplete:
    # every part of the schema, and the oid of its jobs table
    __slots__ = ("relation",)

    def __init__(
        self,
        relation: int,
    ) -> None:
        self.relation: int = relation


@final
class SchemaMissing:
    # the parts of the schema missing next to some which exist, named in the order of the schema
    __slots__ = ("parts",)

    def __init__(
        self,
        parts: str,
    ) -> None:
        self.parts: str = parts


# what the schema check found: every part, no table of it, or some parts only
type SchemaFound = SchemaComplete | Literal["blank"] | SchemaMissing


def schema_found(rows: Sequence[PostgresRow]) -> SchemaFound:
    row: PostgresRow = rows[0]
    missing: str | None = row.get_str("missing")
    if missing is None:
        return SchemaComplete(row.get_int("relation", required=True))

    if row.get_bool("blank", required=True):
        return "blank"

    return SchemaMissing(missing)


def incomplete(missing: SchemaMissing) -> PostgresException:
    return PostgresException(f"Job store schema is incomplete, missing {missing.parts}")


async def migrate_postgres_jobs(
    pool: PostgresConnectionPool,
    /,
    *,
    timeout: float = 300.0,
) -> None:
    """
    Install the schema of the Postgres job store.

    Enters ``pool``, creates the tables and indexes of the store in one transaction under an
    advisory lock when none of the tables exists, and exits the pool. When every table exists it
    changes nothing and takes no lock on the tables, so running it again, or from several
    processes at once, is safe. When only some tables exist it creates nothing and raises
    ``PostgresException`` naming the missing ones. It needs no ``Postgres`` in the context and
    does not use the ``migrations`` table of ``execute_migrations``.

    The schema holds no trigger: the stores send the notifications their waits listen to
    themselves, after the commit of each write, so a write made to the tables by SQL outside of a
    store notifies nobody: a listening wait notices it when it reads again for another reason,
    at the latest at the bound of 60 seconds of the runtime.

    Parameters
    ----------
    pool : PostgresConnectionPool
        The pool to set the schema up through. It must not be entered, nor be the pool of an
        open store.
    timeout : float, default=300.0
        Seconds any statement may wait for a lock, as PostgreSQL ``lock_timeout``.
        ``0`` disables the bound, a positive value is rounded up to whole milliseconds.

    Raises
    ------
    ValueError
        When ``timeout`` is not finite, is negative or is a ``bool``.
    PostgresException
        When a statement fails, the lock is not acquired within ``timeout``, or the pool is
        entered already. A failed setup is rolled back.
    """
    async with pool, pool.acquire_connection() as connection:
        ctx.log_info("Setting up the job store schema...")
        # the session is created outside of the operation, which would translate a refused
        # timeout into a storage failure. Closing the pool at the end of the setup ends the
        # session holding the lock and the timeout whatever its cleanup did
        session: AbstractAsyncContextManager[None] = locked_session(
            connection,
            key=JOBS_SCHEMA_ADVISORY_LOCK_KEY,
            timeout=timeout,
            subject="job store schema",
        )
        found: SchemaFound
        with operation("schema setup"):
            async with session:
                try:
                    async with connection.transaction():
                        # a schema set up already is left alone: creating an index which exists
                        # still takes a SHARE lock on its table, holding up the writes of stores
                        found = schema_found(await connection.fetch(JOBS_SCHEMA_CHECK_STATEMENT))
                        if found == "blank":
                            await connection.execute(JOBS_SCHEMA)

                except Exception as exc:
                    ctx.log_error("...job store schema setup failed...", exception=exc)
                    raise

        match found:
            case SchemaComplete() | "blank":
                ctx.log_info("...job store schema set up successfully!")

            case SchemaMissing() as missing:
                # no part is created next to parts which exist: nothing tells how they came to
                # differ from the schema
                error: PostgresException = incomplete(missing)
                ctx.log_error("...job store schema setup failed: %s", error)
                raise error
