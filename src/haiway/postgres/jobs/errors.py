from collections.abc import Generator
from contextlib import contextmanager
from typing import Final

from haiway.context.jobs.types import JobContentRejected
from haiway.postgres.types import PostgresErrorCode, PostgresException

__all__ = (
    "decoding",
    "operation",
    "rejecting",
)

# the sqlstates of JSON text JSONB cannot hold: characters it refuses, text which is not JSON, and
# values over its size limits
_REJECTING_ERROR_CODES: Final[frozenset[str]] = frozenset(
    (
        PostgresErrorCode.untranslatable_character,
        PostgresErrorCode.invalid_text_representation,
        PostgresErrorCode.program_limit_exceeded,
    )
)


@contextmanager
def decoding(name: str) -> Generator[None]:
    # a value this version does not know keeps the error which names it
    try:
        yield

    except (ValueError, TypeError) as exc:
        raise PostgresException(f"Job store {name} read a value it cannot decode") from exc


@contextmanager
def operation(name: str) -> Generator[None]:
    # names the operation only, never an argument or a result: a driver error keeps its
    # sqlstate, and a value which cannot be decoded is reported as a storage failure
    with decoding(name):
        try:
            yield

        except PostgresException as exc:
            raise PostgresException(
                f"Job store {name} failed",
                sqlstate=exc.sqlstate,
            ) from exc


@contextmanager
def rejecting(name: str) -> Generator[None]:
    # the driver error is dropped with its sqlstate: its context quotes the JSON given
    try:
        yield

    except PostgresException as exc:
        if exc.sqlstate not in _REJECTING_ERROR_CODES:
            raise

        raise JobContentRejected(f"Job store {name} cannot hold the content given") from None
