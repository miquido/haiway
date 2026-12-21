import asyncio
import contextvars
import re
from base64 import urlsafe_b64encode
from collections.abc import AsyncGenerator, Generator, Mapping
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from json import dumps
from types import TracebackType
from typing import Any
from uuid import UUID

import pytest
from pytest import MonkeyPatch, raises

pytest.importorskip("asyncpg", reason="requires the postgres extra")

from asyncpg.exceptions import (
    InvalidTextRepresentationError,
    ProgramLimitExceededError,
    UniqueViolationError,
    UntranslatableCharacterError,
)

from haiway import Pagination
from haiway.context.jobs.checks import MAXIMUM_TIME_LIMIT, MINIMUM_SCHEDULE_PERIOD
from haiway.context.jobs.store import JobsStore
from haiway.context.jobs.types import (
    JobAttemptFailed,
    JobAttemptFinished,
    JobAttemptRetried,
    JobCancel,
    JobCancelled,
    JobClaim,
    JobClaimWait,
    JobContentRejected,
    JobError,
    JobFail,
    JobFetch,
    JobFinish,
    JobOutcomeWait,
    JobPending,
    JobQuery,
    JobRelease,
    JobReleaseOutcome,
    JobResult,
    JobRetry,
    JobReturn,
    JobScheduleDrop,
    JobSchedulePut,
    JobSchedulesQuery,
    JobSpawn,
    JobStatus,
)
from haiway.postgres import (
    PostgresConnectionPool,
    PostgresException,
    PostgresJobStore,
    migrate_postgres_jobs,
)
from haiway.postgres import client as client_module
from haiway.postgres import locking as locking_module
from haiway.postgres.jobs import statements as statements_module
from haiway.postgres.jobs import store as store_module
from haiway.postgres.jobs import waking as waking_module
from haiway.types import Missing

# every POSTGRES_* variable resolves when a pool is constructed
POSTGRES_VARIABLES = (
    "POSTGRES_ACQUIRE_TIMEOUT",
    "POSTGRES_CLOSE_TIMEOUT",
    "POSTGRES_COMMAND_TIMEOUT",
    "POSTGRES_CONNECTIONS",
    "POSTGRES_DATABASE",
    "POSTGRES_HOST",
    "POSTGRES_PASSWORD",
    "POSTGRES_PORT",
    "POSTGRES_SSLMODE",
    "POSTGRES_STATEMENT_CACHE",
    "POSTGRES_USER",
)

RUNNER = UUID(int=1)
IDENTIFIER = UUID(int=2)
NOW = datetime(2026, 12, 2, 12, 0, tzinfo=UTC)


@pytest.fixture(autouse=True)
def clear_postgres_environment(monkeypatch: MonkeyPatch) -> None:
    for name in POSTGRES_VARIABLES:
        monkeypatch.delenv(name, raising=False)


class _Record:
    # stands in for asyncpg.Record, PostgresRow only calls `get` on it
    def __init__(self, values: Mapping[str, Any]) -> None:
        self._values: Mapping[str, Any] = values

    def get(self, key: str, default: Any = None) -> Any:
        return self._values.get(key, default)

    def __getitem__(self, key: str) -> Any:
        return self._values[key]


# every part of the schema, as the schema check names it
SCHEMA_PARTS = (
    "table haiway_jobs",
    "table haiway_job_attempts",
    "table haiway_job_schedules",
)


class _Transaction:
    def __init__(self, connection: _Connection) -> None:
        self.connection: _Connection = connection

    async def __aenter__(self) -> None:
        self.connection.calls.append(("BEGIN", ()))

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        self.connection.calls.append(("ROLLBACK" if exc_val else "COMMIT", ()))


class _Connection:
    """Records every call, answering from scripted rows or raising a scripted error."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, tuple[Any, ...]]] = []
        self.rows: list[Mapping[str, Any]] = []
        # the rows of the statements answered otherwise than with the rows above
        self.answers: dict[str, list[Mapping[str, Any]]] = {}
        self.schema_rows: list[Mapping[str, Any]] = []
        self.errors: dict[str, BaseException] = {}
        # when set, the statements of the tables of jobs wait for it
        self.hold: asyncio.Event | None = None

    def _answer(self, statement: str, args: tuple[Any, ...]) -> None:
        self.calls.append((statement, args))
        for fragment, error in self.errors.items():
            if fragment in statement:
                raise error

    async def fetch(self, statement: str, *args: Any) -> list[_Record]:
        # the schema check of opening names every table: neither scripted errors nor the hold
        # are meant for it
        if statement == statements_module.JOBS_SCHEMA_CHECK_STATEMENT:
            self.calls.append((statement, args))
            return [_Record(row) for row in self.schema_rows]

        self._answer(statement, args)
        if self.hold is not None:
            await self.hold.wait()

        return [_Record(row) for row in self.answers.get(statement, self.rows)]

    async def execute(self, statement: str, *args: Any) -> str:
        self._answer(statement, args)
        return "OK"

    def transaction(self, **_: Any) -> _Transaction:
        return _Transaction(self)


class _Acquire:
    def __init__(self, pool: _Pool) -> None:
        self.pool: _Pool = pool

    async def __aenter__(self) -> _Connection:
        self.pool.acquired += 1
        return self.pool.connection

    async def __aexit__(self, *args: Any) -> None:
        self.pool.released += 1


class _Pool:
    def __init__(self) -> None:
        self.connection: _Connection = _Connection()
        self.created: int = 0
        self.closed: int = 0
        self.acquired: int = 0
        self.released: int = 0

    def __await__(self) -> Generator[Any, None, _Pool]:
        async def ready() -> _Pool:
            self.created += 1
            return self

        return ready().__await__()

    async def close(self) -> None:
        self.closed += 1

    def terminate(self) -> None:
        pass

    def acquire(self, *, timeout: float | None = None) -> _Acquire:
        return _Acquire(self)

    def get_idle_size(self) -> int:
        return 1

    def get_size(self) -> int:
        return 2


def _pool(
    monkeypatch: MonkeyPatch,
    *,
    schema_present: bool = True,
) -> tuple[PostgresConnectionPool, _Pool]:
    pool = _Pool()

    def create_pool(*_: Any, **__: Any) -> _Pool:
        return pool

    monkeypatch.setattr(client_module, "create_pool", create_pool)
    pool.connection.schema_rows = [
        {"missing": None, "blank": False, "relation": 1}
        if schema_present
        else {"missing": ", ".join(SCHEMA_PARTS), "blank": True}
    ]

    return PostgresConnectionPool(connection_limit=2), pool


def _store(
    monkeypatch: MonkeyPatch,
    *,
    schema_present: bool = True,
) -> tuple[JobsStore, _Pool]:
    connection_pool, pool = _pool(monkeypatch, schema_present=schema_present)
    # the fake pool makes no connection of its own to listen through
    return PostgresJobStore(connection_pool, waking="polling"), pool


def _token(created: object, identifier: object) -> str:
    return urlsafe_b64encode(
        dumps({"created": created, "identifier": identifier}).encode()
    ).decode()


def test_store_produces_a_job_store() -> None:
    assert isinstance(PostgresJobStore(PostgresConnectionPool(connection_limit=2)), JobsStore)


@pytest.mark.asyncio
async def test_token_of_a_full_page_is_read_back_as_its_keyset(monkeypatch: MonkeyPatch) -> None:
    store, pool = _store(monkeypatch)
    pool.connection.rows = [
        {
            "identifier": IDENTIFIER,
            "name": "job",
            "created": NOW,
        }
    ]
    async with store.open() as session:
        page = await session.query(JobQuery(pagination=Pagination.of(limit=1)))
        assert isinstance(page.token, str)
        await session.query(JobQuery(pagination=Pagination.of(token=page.token, limit=1)))

    statement, args = pool.connection.calls[-1]
    assert "(j.created, j.identifier) >" in statement
    assert args == (NOW, IDENTIFIER)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "token",
    [
        "",
        "not a token",
        "bm90IGpzb24=",
        7,
        UUID(int=3),
        _token("2026-12-02T12:00:00+00:00", "nope"),
        _token("2026-12-02T12:00:00", str(IDENTIFIER)),
        _token("yesterday", str(IDENTIFIER)),
        _token(1, str(IDENTIFIER)),
        urlsafe_b64encode(b"[]").decode(),
        urlsafe_b64encode(dumps({"created": "2026-12-02T12:00:00+00:00"}).encode()).decode(),
        urlsafe_b64encode(
            dumps(
                {
                    "created": "2026-12-02T12:00:00+00:00",
                    "identifier": str(IDENTIFIER),
                    "extra": 1,
                }
            ).encode()
        ).decode(),
    ],
)
async def test_foreign_tokens_are_refused(
    monkeypatch: MonkeyPatch,
    token: str | int | UUID,
) -> None:
    store, pool = _store(monkeypatch)
    async with store.open() as session:
        before = len(pool.connection.calls)
        with raises(ValueError, match="Invalid job pagination token") as caught:
            await session.query(JobQuery(pagination=Pagination.of(token=token, limit=5)))

        assert str(token) not in str(caught.value) or str(token) == ""
        assert len(pool.connection.calls) == before


@pytest.mark.asyncio
async def test_a_token_nested_too_deeply_to_decode_is_refused(
    monkeypatch: MonkeyPatch,
) -> None:
    # deep enough to overflow the stack of the JSON decoder, which raises RecursionError
    token = urlsafe_b64encode(b"[" * 10_000_000).decode()
    store, pool = _store(monkeypatch)
    async with store.open() as session:
        before = len(pool.connection.calls)
        with raises(ValueError, match="Invalid job pagination token"):
            await session.query(JobQuery(pagination=Pagination.of(token=token, limit=5)))

        assert len(pool.connection.calls) == before


@pytest.mark.asyncio
@pytest.mark.parametrize("limit", [0, -5, 1001])
async def test_query_refuses_a_limit_out_of_range_before_any_statement(
    monkeypatch: MonkeyPatch,
    limit: int,
) -> None:
    store, pool = _store(monkeypatch)
    async with store.open() as session:
        before = len(pool.connection.calls)
        with raises(ValueError, match="limit"):
            await session.query(JobQuery(pagination=Pagination.of(limit=limit)))

        assert len(pool.connection.calls) == before


@pytest.mark.asyncio
async def test_query_refuses_an_invalid_token_before_any_statement(
    monkeypatch: MonkeyPatch,
) -> None:
    store, pool = _store(monkeypatch)
    async with store.open() as session:
        before = len(pool.connection.calls)
        with raises(ValueError, match="token"):
            await session.query(JobQuery(pagination=Pagination.of(token="garbage", limit=10)))

        assert len(pool.connection.calls) == before


@pytest.mark.asyncio
async def test_query_with_an_empty_filter_matches_nothing_without_a_statement(
    monkeypatch: MonkeyPatch,
) -> None:
    store, pool = _store(monkeypatch)
    async with store.open() as session:
        before = len(pool.connection.calls)
        page = await session.query(JobQuery(names=set(), pagination=Pagination.of(limit=10)))
        assert len(page) == 0
        assert page.token is None
        assert len(pool.connection.calls) == before


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "time_limit",
    [0.0, -1.0, float("inf"), float("nan"), MAXIMUM_TIME_LIMIT + 1.0],
)
@pytest.mark.parametrize("others", [{}, {"fine": 60.0}])
async def test_claim_refuses_a_time_limit_before_any_statement(
    monkeypatch: MonkeyPatch,
    time_limit: float,
    others: Mapping[str, float],
) -> None:
    store, pool = _store(monkeypatch)
    async with store.open() as session:
        before = len(pool.connection.calls)
        with raises(ValueError, match="time limit of 'job'"):
            await session.claim(JobClaim(runner=RUNNER, limits={**others, "job": time_limit}))

        assert len(pool.connection.calls) == before


@pytest.mark.asyncio
async def test_claim_with_no_limits_matches_nothing_without_a_statement(
    monkeypatch: MonkeyPatch,
) -> None:
    store, pool = _store(monkeypatch)
    async with store.open() as session:
        before = len(pool.connection.calls)
        acquired = pool.acquired
        assert await session.claim(JobClaim(runner=RUNNER, limits={})) is None
        assert len(pool.connection.calls) == before
        assert pool.acquired == acquired


@pytest.mark.asyncio
async def test_claim_looks_up_the_names_sorted(monkeypatch: MonkeyPatch) -> None:
    store, pool = _store(monkeypatch)
    async with store.open() as session:
        assert await session.claim(JobClaim(runner=RUNNER, limits={"b": 1.0, "a": 2.0})) is None

    statement, args = pool.connection.calls[-1]
    assert statement == statements_module.JOB_CLAIM_CANDIDATE_STATEMENT
    assert args == (["a", "b"], None, None)


@pytest.mark.asyncio
async def test_claim_without_a_candidate_opens_no_transaction(monkeypatch: MonkeyPatch) -> None:
    store, pool = _store(monkeypatch)
    async with store.open() as session:
        before = len(pool.connection.calls)
        assert await session.claim(JobClaim(runner=RUNNER, limits={"job": 1.0})) is None

    assert [statement for statement, _ in pool.connection.calls[before:]] == [
        statements_module.JOB_CLAIM_CANDIDATE_STATEMENT
    ]


@pytest.mark.asyncio
async def test_claim_locks_rechecks_and_attempts_a_candidate_in_one_transaction(
    monkeypatch: MonkeyPatch,
) -> None:
    store, pool = _store(monkeypatch)
    # the recheck decides on ready alone: a claimable time is held exactly by a pending job
    assert "status" not in statements_module.JOB_CLAIM_RECHECK_STATEMENT
    cutoff = datetime(2026, 12, 2, 12, 1, tzinfo=UTC)
    # every statement of the claim answers from this one row
    pool.connection.rows = [
        {
            "identifier": IDENTIFIER,
            "name": "job",
            "claimable": NOW,
            "cutoff": cutoff,
            "ready": True,
            "attempts": 1,
            "tries": 0,
            "argument": "{}",
            "origin": None,
        }
    ]
    async with store.open() as session:
        before = len(pool.connection.calls)
        request = await session.claim(JobClaim(runner=RUNNER, limits={"job": 5.0}))

    assert request is not None
    assert request.identifier == IDENTIFIER
    assert request.attempt == 1
    assert pool.connection.calls[before:] == [
        (statements_module.JOB_CLAIM_CANDIDATE_STATEMENT, (["job"], None, None)),
        ("BEGIN", ()),
        # by the cutoff of the candidate query, from the candidate, with no bound: no other name
        # has a job claimable
        (statements_module.JOB_CLAIM_LOCK_STATEMENT, ("job", cutoff, NOW, IDENTIFIER, None, None)),
        (statements_module.JOB_CLAIM_RECHECK_STATEMENT, (IDENTIFIER,)),
        (statements_module.JOB_CLAIM_ATTEMPT_STATEMENT, (IDENTIFIER, 2, RUNNER, 5.0)),
        ("COMMIT", ()),
    ]


@pytest.mark.asyncio
async def test_claim_reports_a_value_it_cannot_decode_as_a_storage_failure(
    monkeypatch: MonkeyPatch,
) -> None:
    store, pool = _store(monkeypatch)
    pool.connection.rows = [{"identifier": IDENTIFIER, "name": "job"}]  # no creation time
    async with store.open() as session:
        with raises(PostgresException, match="claim read a value it cannot decode") as caught:
            await session.claim(JobClaim(runner=RUNNER, limits={"job": 5.0}))

    assert isinstance(caught.value.__cause__, ValueError)
    assert caught.value.sqlstate is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "delay",
    [-1.0, -0.001, float("inf"), float("-inf"), float("nan"), MAXIMUM_TIME_LIMIT + 1.0],
)
async def test_release_refuses_a_retry_delay_before_any_statement(
    monkeypatch: MonkeyPatch,
    delay: float,
) -> None:
    store, pool = _store(monkeypatch)
    async with store.open() as session:
        before = len(pool.connection.calls)
        with raises(ValueError, match="retry delay"):
            await session.release(
                JobRelease(runner=RUNNER, identifier=IDENTIFIER, outcome=JobRetry(delay=delay))
            )

        assert len(pool.connection.calls) == before


@pytest.mark.asyncio
async def test_query_filters_are_bound_not_interpolated(monkeypatch: MonkeyPatch) -> None:
    store, pool = _store(monkeypatch)
    async with store.open() as session:
        await session.query(
            JobQuery(
                identifiers={IDENTIFIER},
                names={"x'; DROP TABLE haiway_jobs; --"},
                statuses={"pending"},
                pagination=Pagination.of(limit=5),
            )
        )

    statement, args = pool.connection.calls[-1]
    assert "DROP TABLE" not in statement
    assert args == ([IDENTIFIER], ["x'; DROP TABLE haiway_jobs; --"], "pending", "pending")


@pytest.mark.asyncio
async def test_query_without_a_status_filter_reads_no_last_attempt(
    monkeypatch: MonkeyPatch,
) -> None:
    store, pool = _store(monkeypatch)
    async with store.open() as session:
        await session.query(JobQuery(names={"job"}, pagination=Pagination.of(limit=5)))

    statement, args = pool.connection.calls[-1]
    assert "AS last" not in statement
    assert args == (["job"], ["cancelled", "failed", "finished", "pending"])


def _conditions(statement: str) -> list[str]:
    where: str = statement[statement.index("\n    WHERE ") + len("\n    WHERE ") :]
    return where[: where.index("\n    ORDER BY")].split("\n      AND ")


_DERIVED: str = f"({statements_module.JOB_STATUS_EXPRESSION}) = $2::TEXT"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("statuses", "conditions", "args"),
    [
        ({"finished"}, ["j.status = $1::TEXT"], ("finished",)),
        ({"failed"}, ["j.status = $1::TEXT"], ("failed",)),
        ({"cancelled"}, ["j.status = $1::TEXT"], ("cancelled",)),
        (
            {"finished", "failed", "cancelled"},
            ["j.status = ANY($1::TEXT[])"],
            (["cancelled", "failed", "finished"],),
        ),
        ({"pending", "claimed"}, ["j.status = $1::TEXT"], ("pending",)),
        (
            {"pending", "claimed", "failed"},
            ["j.status = ANY($1::TEXT[])"],
            (["failed", "pending"],),
        ),
        (
            {"pending", "claimed", "finished", "failed", "cancelled"},
            ["j.status = ANY($1::TEXT[])"],
            (["cancelled", "failed", "finished", "pending"],),
        ),
    ],
)
async def test_query_without_a_lone_pending_or_claimed_compares_only_the_stored_status(
    monkeypatch: MonkeyPatch,
    statuses: set[JobStatus],
    conditions: list[str],
    args: tuple[object, ...],
) -> None:
    store, pool = _store(monkeypatch)
    async with store.open() as session:
        await session.query(JobQuery(statuses=statuses, pagination=Pagination.of(limit=5)))

    statement, arguments = pool.connection.calls[-1]
    # a stored 'pending' is pending or claimed, so asking for both reads no last attempt either
    assert "LATERAL" not in statement
    assert "CASE" not in statement
    assert _conditions(statement) == conditions
    assert arguments == args


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("statuses", "conditions", "args"),
    [
        ({"pending"}, ["j.status = $1::TEXT", _DERIVED], ("pending", "pending")),
        ({"claimed"}, ["j.status = $1::TEXT", _DERIVED], ("pending", "claimed")),
        (
            {"finished", "claimed"},
            ["j.status = ANY($1::TEXT[])", f"(j.status <> 'pending' OR {_DERIVED})"],
            (["finished", "pending"], "claimed"),
        ),
        (
            {"pending", "failed", "cancelled"},
            ["j.status = ANY($1::TEXT[])", f"(j.status <> 'pending' OR {_DERIVED})"],
            (["cancelled", "failed", "pending"], "pending"),
        ),
    ],
)
async def test_query_by_pending_or_claimed_alone_derives_the_status_of_pending_rows(
    monkeypatch: MonkeyPatch,
    statuses: set[JobStatus],
    conditions: list[str],
    args: tuple[object, ...],
) -> None:
    store, pool = _store(monkeypatch)
    async with store.open() as session:
        await session.query(JobQuery(statuses=statuses, pagination=Pagination.of(limit=5)))

    statement, arguments = pool.connection.calls[-1]
    assert statement.count("LATERAL") == 1
    assert statement.index("LATERAL") < statement.index("WHERE")
    assert statement.count("CASE") == 1
    assert _conditions(statement) == conditions
    assert arguments == args


@pytest.mark.asyncio
async def test_query_by_status_keeps_the_keyset_and_the_order_of_the_page(
    monkeypatch: MonkeyPatch,
) -> None:
    store, pool = _store(monkeypatch)
    token: str = _token(NOW.isoformat(), str(IDENTIFIER))
    async with store.open() as session:
        await session.query(
            JobQuery(
                statuses={"finished", "claimed"},
                pagination=Pagination.of(token=token, limit=5),
            )
        )

    statement, arguments = pool.connection.calls[-1]
    assert _conditions(statement) == [
        "j.status = ANY($1::TEXT[])",
        f"(j.status <> 'pending' OR ({statements_module.JOB_STATUS_EXPRESSION}) = $2::TEXT)",
        "(j.created, j.identifier) > ($3::TIMESTAMPTZ, $4::UUID)",
    ]
    assert "    ORDER BY j.created, j.identifier\n    LIMIT 5\n" in statement
    assert arguments == (["finished", "pending"], "claimed", NOW, IDENTIFIER)


# the branches of a page of names: what each joins to the names, what to the jobs, its conditions
# and what follows them
def _branches(statement: str) -> list[tuple[str, str, list[str], str]]:
    page: str = statement[: statement.index("\n        ORDER BY created, identifier\n")]
    branches: list[tuple[str, str, list[str], str]] = []
    for branch in page.removeprefix(statements_module.JOB_QUERY_NAMES_HEAD + "\n").split(
        "\n        UNION ALL\n"
    ):
        names, _, rest = branch.partition("\n        CROSS JOIN LATERAL (\n")
        jobs, _, rest = rest.partition("\n            WHERE ")
        conditions, _, tail = rest.partition("\n            ORDER BY ")
        branches.append(
            (
                names.removeprefix(
                    "        SELECT p.identifier, p.created\n"
                    "        FROM unnest($1::TEXT[]) AS n (name)"
                ),
                jobs.removeprefix(
                    "            SELECT j.identifier, j.created\n            FROM haiway_jobs AS j"
                ),
                conditions.split("\n              AND "),
                "            ORDER BY " + tail,
            )
        )

    return branches


_BRANCH_TAIL: str = (
    "            ORDER BY j.created, j.identifier\n            LIMIT 5\n        ) AS p"
)
_STATUSES_JOIN: str = "\n        CROSS JOIN unnest($2::TEXT[]) AS s (status)"
_LAST_ATTEMPT_JOIN: str = "\n" + "\n".join(
    "        " + line for line in statements_module.JOB_QUERY_LAST_ATTEMPT_JOIN.split("\n")
)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("statuses", "args", "branches"),
    [
        (
            None,
            (["a", "b"], ["cancelled", "failed", "finished", "pending"]),
            [(_STATUSES_JOIN, "", ["j.name = n.name", "j.status = s.status"], _BRANCH_TAIL)],
        ),
        (
            {"cancelled"},
            (["a", "b"], ["cancelled"]),
            [(_STATUSES_JOIN, "", ["j.name = n.name", "j.status = s.status"], _BRANCH_TAIL)],
        ),
        (
            {"pending", "claimed", "failed"},
            (["a", "b"], ["failed", "pending"]),
            [(_STATUSES_JOIN, "", ["j.name = n.name", "j.status = s.status"], _BRANCH_TAIL)],
        ),
        (
            {"claimed"},
            (["a", "b"], "claimed"),
            [
                (
                    "",
                    _LAST_ATTEMPT_JOIN,
                    [
                        "j.name = n.name",
                        "j.status = 'pending'",
                        f"({statements_module.JOB_STATUS_EXPRESSION}) = $2::TEXT",
                    ],
                    _BRANCH_TAIL,
                )
            ],
        ),
        (
            {"pending", "cancelled", "finished"},
            (["a", "b"], ["cancelled", "finished"], "pending"),
            [
                (_STATUSES_JOIN, "", ["j.name = n.name", "j.status = s.status"], _BRANCH_TAIL),
                (
                    "",
                    _LAST_ATTEMPT_JOIN,
                    [
                        "j.name = n.name",
                        "j.status = 'pending'",
                        f"({statements_module.JOB_STATUS_EXPRESSION}) = $3::TEXT",
                    ],
                    _BRANCH_TAIL,
                ),
            ],
        ),
    ],
)
async def test_query_by_names_reads_each_name_and_stored_status_on_its_own(
    monkeypatch: MonkeyPatch,
    statuses: set[JobStatus] | None,
    args: tuple[object, ...],
    branches: list[tuple[str, str, list[str], str]],
) -> None:
    store, pool = _store(monkeypatch)
    async with store.open() as session:
        await session.query(
            JobQuery(names={"b", "a"}, statuses=statuses, pagination=Pagination.of(limit=5))
        )

    statement, arguments = pool.connection.calls[-1]
    # only a branch telling pending from claimed reads last attempts, before its own limit, and
    # the page cut is read from the table
    assert _branches(statement) == branches
    assert statement.endswith(
        "\n        ORDER BY created, identifier\n        LIMIT 5\n"
        + statements_module.JOB_QUERY_NAMES_PAGE_JOIN
        + "\n"
        + statements_module.JOB_QUERY_TAIL
    )
    assert arguments == args


@pytest.mark.asyncio
async def test_query_by_names_keeps_the_keyset_in_every_branch(
    monkeypatch: MonkeyPatch,
) -> None:
    store, pool = _store(monkeypatch)
    token: str = _token(NOW.isoformat(), str(IDENTIFIER))
    async with store.open() as session:
        await session.query(
            JobQuery(
                names={"job"},
                statuses={"finished", "claimed"},
                pagination=Pagination.of(token=token, limit=5),
            )
        )

    statement, arguments = pool.connection.calls[-1]
    keyset: str = "(j.created, j.identifier) > ($2::TIMESTAMPTZ, $3::UUID)"
    assert _branches(statement) == [
        (
            "\n        CROSS JOIN unnest($4::TEXT[]) AS s (status)",
            "",
            ["j.name = n.name", "j.status = s.status", keyset],
            _BRANCH_TAIL,
        ),
        (
            "",
            _LAST_ATTEMPT_JOIN,
            [
                "j.name = n.name",
                "j.status = 'pending'",
                f"({statements_module.JOB_STATUS_EXPRESSION}) = $5::TEXT",
                keyset,
            ],
            _BRANCH_TAIL,
        ),
    ]
    assert arguments == (["job"], NOW, IDENTIFIER, ["finished"], "claimed")


@pytest.mark.asyncio
async def test_query_by_identifiers_and_names_reads_the_identifiers(
    monkeypatch: MonkeyPatch,
) -> None:
    store, pool = _store(monkeypatch)
    async with store.open() as session:
        await session.query(
            JobQuery(identifiers={IDENTIFIER}, names={"job"}, pagination=Pagination.of(limit=5))
        )

    statement, arguments = pool.connection.calls[-1]
    assert "unnest" not in statement
    assert _conditions(statement) == [
        "j.identifier = ANY($1::UUID[])",
        "j.name = ANY($2::TEXT[])",
    ]
    assert arguments == ([IDENTIFIER], ["job"])


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("filters", "pages"),
    [
        ({}, 1),
        ({"statuses": {"pending"}}, 1),
        ({"identifiers": {IDENTIFIER}}, 1),
        ({"names": {"job"}}, 2),
        ({"names": {"job"}, "statuses": {"pending", "failed"}}, 3),
    ],
)
@pytest.mark.parametrize("limit", [1, 7, 1000])
async def test_query_writes_its_limits_as_literals(
    monkeypatch: MonkeyPatch,
    filters: dict[str, Any],
    pages: int,
    limit: int,
) -> None:
    # a generic plan takes a parameter of LIMIT for a tenth of the table
    store, pool = _store(monkeypatch)
    async with store.open() as session:
        await session.query(JobQuery(pagination=Pagination.of(limit=limit), **filters))

    statement, arguments = pool.connection.calls[-1]
    # the last attempt is one row whatever the page
    attempts: int = statement.count("ORDER BY a.number DESC\n")
    assert sorted(re.findall(r"LIMIT (\S+)", statement)) == sorted(
        [str(limit)] * pages + ["1"] * attempts
    )
    assert limit not in arguments


class _HostileLimit(int):
    # compares, converts and renders as something else than the int it holds
    def __int__(self) -> int:
        return 5

    def __index__(self) -> int:
        return 5

    def __eq__(self, other: object) -> bool:
        return True

    def __ne__(self, other: object) -> bool:
        return False

    def __hash__(self) -> int:
        return 5

    def __lt__(self, other: object) -> bool:
        return False

    def __le__(self, other: object) -> bool:
        return True

    def __gt__(self, other: object) -> bool:
        return False

    def __ge__(self, other: object) -> bool:
        return True

    def __repr__(self) -> str:
        return "5; DROP TABLE haiway_jobs"

    def __format__(self, format_spec: str) -> str:
        return "5; DROP TABLE haiway_jobs"


@pytest.mark.asyncio
@pytest.mark.parametrize("filters", [{}, {"names": {"job"}}])
async def test_query_writes_the_int_a_subclass_holds_as_its_limit(
    monkeypatch: MonkeyPatch,
    filters: dict[str, Any],
) -> None:
    store, pool = _store(monkeypatch)
    pagination = Pagination.of(limit=_HostileLimit(7))
    assert type(pagination.limit) is _HostileLimit  # validation keeps the subclass
    async with store.open() as session:
        page = await session.query(JobQuery(pagination=pagination, **filters))

    statement, _ = pool.connection.calls[-1]
    assert "DROP" not in statement
    assert set(re.findall(r"LIMIT (\S+)", statement)) == {"7"}
    # an empty page is not full, whatever the subclass says of its equality
    assert page.token is None


@pytest.mark.asyncio
@pytest.mark.parametrize("limit", [0, 1001, 10**30])
async def test_query_refuses_the_int_a_subclass_holds_out_of_range(
    monkeypatch: MonkeyPatch,
    limit: int,
) -> None:
    store, pool = _store(monkeypatch)
    async with store.open() as session:
        before = len(pool.connection.calls)
        with raises(ValueError, match="limit"):
            await session.query(JobQuery(pagination=Pagination.of(limit=_HostileLimit(limit))))

        assert len(pool.connection.calls) == before


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "outcome",
    (JobFinish(content="{}"), JobFail(detail="ValueError"), JobRetry(delay=1.0), JobReturn()),
    ids=("finished", "failed", "retried", "returned"),
)
async def test_release_locks_the_job_whatever_its_status_and_ends_the_attempt_in_one_statement(
    monkeypatch: MonkeyPatch,
    outcome: JobReleaseOutcome,
) -> None:
    store, pool = _store(monkeypatch)
    # a settled job is locked as well: a late release still ends its attempt
    assert "status" not in statements_module.JOB_RELEASE_LOCK_STATEMENT
    pool.connection.rows = [{"identifier": IDENTIFIER, "name": "job", "claimable": None}]
    async with store.open() as session:
        before = len(pool.connection.calls)
        await session.release(JobRelease(runner=RUNNER, identifier=IDENTIFIER, outcome=outcome))

    match outcome:
        case JobFinish():
            arguments = ("finished", None, None, "{}")

        case JobFail():
            arguments = ("failed", "ValueError", None, None)

        case JobRetry():
            arguments = ("retried", None, 1.0, None)

        case JobReturn():
            arguments = ("returned", None, None, None)

    assert pool.connection.calls[before:] == [
        ("BEGIN", ()),
        (statements_module.JOB_RELEASE_LOCK_STATEMENT, (IDENTIFIER,)),
        (statements_module.JOB_RELEASE_STATEMENT, (RUNNER, IDENTIFIER, *arguments)),
        ("COMMIT", ()),
        (statements_module.JOBS_NOTIFY_STATEMENT, ([IDENTIFIER], ["job"], [None])),
    ]


@pytest.mark.asyncio
async def test_release_of_a_job_the_store_does_not_hold_ends_after_the_lock(
    monkeypatch: MonkeyPatch,
) -> None:
    store, pool = _store(monkeypatch)
    async with store.open() as session:
        before = len(pool.connection.calls)
        await session.release(
            JobRelease(runner=RUNNER, identifier=IDENTIFIER, outcome=JobFinish(content="{}"))
        )

    assert [statement for statement, _ in pool.connection.calls[before:]] == [
        "BEGIN",
        statements_module.JOB_RELEASE_LOCK_STATEMENT,
        "COMMIT",
    ]


def test_schema_indexes_jobs_by_stored_status_in_creation_order() -> None:
    assert (
        "CREATE INDEX IF NOT EXISTS haiway_jobs_statuses ON haiway_jobs"
        " (status, created, identifier);" in statements_module.JOBS_SCHEMA
    )


def test_schema_indexes_jobs_by_name_and_stored_status_in_creation_order() -> None:
    schema: str = statements_module.JOBS_SCHEMA
    assert (
        "CREATE INDEX IF NOT EXISTS haiway_jobs_name_statuses\n"
        "    ON haiway_jobs (name, status, created, identifier);" in schema
    )
    # every query by names reads the index above, which leads by the name as well
    assert "haiway_jobs_names" not in schema


def test_schema_samples_the_stored_status_finely_enough_to_see_pending_jobs() -> None:
    assert (
        "ALTER TABLE haiway_jobs ALTER COLUMN status SET STATISTICS 1000;"
        in statements_module.JOBS_SCHEMA
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("columns", "named"),
    [
        ({"status": "archived"}, "'archived'"),
        ({"status": "finished", "result": None}, None),
    ],
)
async def test_fetch_refuses_values_it_does_not_know(
    monkeypatch: MonkeyPatch,
    columns: Mapping[str, Any],
    named: str | None,
) -> None:
    store, pool = _store(monkeypatch)
    pool.connection.rows = [{"name": "job", "result": None, "detail": None, **columns}]
    async with store.open() as session:
        with raises(PostgresException) as caught:
            await session.fetch(JobFetch(identifier=IDENTIFIER))

    if named is not None:
        assert named in str(caught.value)


def recording_waits(
    monkeypatch: MonkeyPatch,
    pool: _Pool,
    *,
    answered: Mapping[str, Any],
    after: int,
) -> list[float | None]:
    # the seconds a wait waits for as it asks for them, without waiting and woken by nothing -
    # the store answers `answered` once `after` waits passed
    delays: list[float | None] = []

    async def woken(waiter: object, delay: float | None, /) -> None:
        delays.append(delay)
        if len(delays) == after:
            pool.connection.rows = [answered]

    monkeypatch.setattr(waking_module._Waiter, "woken", woken)
    return delays


@pytest.mark.asyncio
async def test_claimable_wait_reads_the_delay_of_the_names_sorted_and_returns_once_due(
    monkeypatch: MonkeyPatch,
) -> None:
    store, pool = _store(monkeypatch)
    pool.connection.rows = [{"due": 0.0}]
    async with store.open() as session:
        before = len(pool.connection.calls)
        await session.await_claimable(JobClaimWait(names={"b", "a"}))

    assert pool.connection.calls[before:] == [
        (statements_module.JOB_CLAIMABLE_DELAY_STATEMENT, (["a", "b"],))
    ]


@pytest.mark.asyncio
async def test_claimable_wait_reads_again_backing_off_and_never_past_the_due_time(
    monkeypatch: MonkeyPatch,
) -> None:
    store, pool = _store(monkeypatch)
    pool.connection.rows = [{"due": 0.3}]
    delays = recording_waits(monkeypatch, pool, answered={"due": 0.3}, after=1)
    async with store.open() as session:
        before = len(pool.connection.calls)
        await session.await_claimable(JobClaimWait(names={"job"}))

    # returns at the due time without reading again
    assert delays == pytest.approx([0.05, 0.1, 0.2, 0.3], abs=0.01)
    assert len(pool.connection.calls) - before == 4


@pytest.mark.asyncio
async def test_claimable_wait_without_a_pending_job_backs_off_up_to_two_seconds(
    monkeypatch: MonkeyPatch,
) -> None:
    store, pool = _store(monkeypatch)
    pool.connection.rows = [{"due": None}]
    delays = recording_waits(monkeypatch, pool, answered={"due": 0.0}, after=8)
    async with store.open() as session:
        await session.await_claimable(JobClaimWait(names={"job"}))

    assert delays == pytest.approx([0.05, 0.1, 0.2, 0.4, 0.8, 1.6, 2.0, 2.0], abs=0.01)


@pytest.mark.asyncio
async def test_claimable_wait_of_no_names_waits_without_a_statement(
    monkeypatch: MonkeyPatch,
) -> None:
    store, pool = _store(monkeypatch)
    async with store.open() as session:
        before = len(pool.connection.calls)
        with raises(TimeoutError):
            await asyncio.wait_for(session.await_claimable(JobClaimWait(names=set())), 0.05)

        assert len(pool.connection.calls) == before


@pytest.mark.asyncio
async def test_outcome_wait_reads_the_job_again_backing_off_until_it_is_settled(
    monkeypatch: MonkeyPatch,
) -> None:
    store, pool = _store(monkeypatch)
    pool.connection.rows = [{"name": "job", "status": "pending"}]
    delays = recording_waits(
        monkeypatch,
        pool,
        answered={"name": "job", "status": "cancelled"},
        after=3,
    )
    async with store.open() as session:
        before = len(pool.connection.calls)
        outcome = await session.await_outcome(JobOutcomeWait(identifier=IDENTIFIER))

    assert outcome == JobCancelled(name="job", identifier=IDENTIFIER)
    assert delays == [0.05, 0.1, 0.2]
    assert (
        pool.connection.calls[before:]
        == [
            (statements_module.JOB_RESULT_STATEMENT, (IDENTIFIER,)),
        ]
        * 4
    )


@pytest.mark.asyncio
async def test_waits_made_once_the_session_closed_raise_without_a_statement(
    monkeypatch: MonkeyPatch,
) -> None:
    store, pool = _store(monkeypatch)
    pool.connection.rows = [{"due": 0.0}]
    async with store.open() as session:
        before = len(pool.connection.calls)

    with raises(PostgresException, match=r"^Job store session is closed$"):
        await session.await_claimable(JobClaimWait(names={"job"}))

    with raises(PostgresException, match=r"^Job store session is closed$"):
        await session.await_outcome(JobOutcomeWait(identifier=IDENTIFIER))

    assert len(pool.connection.calls) == before


@pytest.mark.asyncio
async def test_outcome_wait_of_an_unknown_job_is_missing_at_once(
    monkeypatch: MonkeyPatch,
) -> None:
    store, _ = _store(monkeypatch)
    async with store.open() as session:
        assert await session.await_outcome(JobOutcomeWait(identifier=IDENTIFIER)) is Missing


@pytest.mark.asyncio
async def test_fetch_maps_every_outcome(monkeypatch: MonkeyPatch) -> None:
    store, pool = _store(monkeypatch)
    async with store.open() as session:
        assert await session.fetch(JobFetch(identifier=IDENTIFIER)) is Missing

        pool.connection.rows = [{"name": "job", "status": "pending"}]
        assert await session.fetch(JobFetch(identifier=IDENTIFIER)) == JobPending(
            name="job", identifier=IDENTIFIER
        )

        pool.connection.rows = [{"name": "job", "status": "finished", "result": "null"}]
        assert await session.fetch(JobFetch(identifier=IDENTIFIER)) == JobResult(
            name="job", identifier=IDENTIFIER, content="null"
        )

        pool.connection.rows = [{"name": "job", "status": "failed", "detail": "ValueError"}]
        assert await session.fetch(JobFetch(identifier=IDENTIFIER)) == JobError(
            name="job", identifier=IDENTIFIER, detail="ValueError"
        )

        pool.connection.rows = [{"name": "job", "status": "failed"}]
        assert await session.fetch(JobFetch(identifier=IDENTIFIER)) == JobError(
            name="job", identifier=IDENTIFIER
        )


@pytest.mark.asyncio
async def test_query_refuses_an_unknown_outcome_naming_it(monkeypatch: MonkeyPatch) -> None:
    store, pool = _store(monkeypatch)
    pool.connection.rows = [
        {
            "identifier": IDENTIFIER,
            "name": "job",
            "created": NOW,
            "attempt_runner": RUNNER,
            "attempt_started": NOW,
            "attempt_ended": NOW,
            "attempt_outcome": "paused",
        }
    ]
    async with store.open() as session:
        with raises(PostgresException, match="paused"):
            await session.query(JobQuery(pagination=Pagination.of(limit=10)))


@pytest.mark.asyncio
async def test_query_builds_the_end_of_every_attempt(monkeypatch: MonkeyPatch) -> None:
    store, pool = _store(monkeypatch)
    attempt = {"attempt_runner": RUNNER, "attempt_started": NOW}
    pool.connection.rows = [
        {"identifier": IDENTIFIER, "name": "job", "created": NOW, **attempt},
        {
            "identifier": IDENTIFIER,
            "name": "job",
            "created": NOW,
            **attempt,
            "attempt_ended": NOW,
            "attempt_outcome": "retried",
            "attempt_detail": "ValueError",
        },
        {
            "identifier": IDENTIFIER,
            "name": "job",
            "created": NOW,
            **attempt,
            "attempt_ended": NOW,
            "attempt_outcome": "failed",
        },
        {
            "identifier": IDENTIFIER,
            "name": "job",
            "created": NOW,
            **attempt,
            "attempt_ended": NOW,
            "attempt_outcome": "finished",
        },
    ]
    async with store.open() as session:
        page = await session.query(JobQuery(pagination=Pagination.of(limit=10)))

    (summary,) = page.items
    assert [attempt.end for attempt in summary.attempts] == [
        Missing,
        JobAttemptRetried(ended=NOW, detail="ValueError"),
        JobAttemptFailed(ended=NOW),
        JobAttemptFinished(ended=NOW),
    ]


@pytest.mark.asyncio
async def test_query_groups_attempts_and_hands_a_token_for_a_full_page_only(
    monkeypatch: MonkeyPatch,
) -> None:
    store, pool = _store(monkeypatch)
    other = UUID(int=3)
    attempt = {
        "attempt_runner": RUNNER,
        "attempt_started": NOW,
    }
    pool.connection.rows = [
        {
            "identifier": IDENTIFIER,
            "name": "job",
            "created": NOW,
            **attempt,
        },
        {
            "identifier": IDENTIFIER,
            "name": "job",
            "created": NOW,
            **attempt,
        },
        {"identifier": other, "name": "job", "created": NOW},
    ]
    async with store.open() as session:
        page = await session.query(JobQuery(pagination=Pagination.of(limit=2)))
        assert [summary.identifier for summary in page] == [IDENTIFIER, other]
        assert [len(summary.attempts) for summary in page] == [2, 0]
        assert page.token == store_module._encode_token(NOW, other)  # pyright: ignore[reportPrivateUsage]

        page = await session.query(JobQuery(pagination=Pagination.of(limit=3)))
        assert page.token is None


# pool ownership


@pytest.mark.asyncio
async def test_open_enters_pool_and_exit_closes_it_and_reopens(
    monkeypatch: MonkeyPatch,
) -> None:
    store, pool = _store(monkeypatch)
    async with store.open():
        assert pool.created == 1
        assert pool.closed == 0

    assert pool.closed == 1
    async with store.open():
        pass

    assert pool.created == 2
    assert pool.closed == 2


@pytest.mark.asyncio
async def test_open_refuses_a_missing_schema_and_exits_pool(monkeypatch: MonkeyPatch) -> None:
    store, pool = _store(monkeypatch, schema_present=False)
    with raises(
        PostgresException,
        match=r"^Job store schema is missing - run migrate_postgres_jobs\(\)$",
    ):
        async with store.open():
            pass

    assert pool.closed == 1


@pytest.mark.asyncio
async def test_open_refuses_an_incomplete_schema_naming_what_it_lacks(
    monkeypatch: MonkeyPatch,
) -> None:
    store, pool = _store(monkeypatch)
    pool.connection.schema_rows = [{"missing": "table haiway_job_schedules", "blank": False}]
    with raises(
        PostgresException,
        match=r"^Job store schema is incomplete, missing table haiway_job_schedules$",
    ):
        async with store.open():
            pass

    assert pool.closed == 1


def test_schema_check_looks_for_every_part_through_the_search_path() -> None:
    check: str = statements_module.JOBS_SCHEMA_CHECK_STATEMENT
    for table in ("haiway_jobs", "haiway_job_attempts", "haiway_job_schedules"):
        assert f"to_regclass('{table}')" in check
        assert f"CREATE TABLE IF NOT EXISTS {table} (" in statements_module.JOBS_SCHEMA
    # the stores notify after their commits: the schema holds no trigger
    for part in ("TRIGGER", "FUNCTION", "NOTIFY", "notify"):
        assert part not in statements_module.JOBS_SCHEMA
        assert part not in check
    for part in SCHEMA_PARTS:
        assert f"'{part}'" in check


@pytest.mark.asyncio
async def test_migrate_of_an_incomplete_schema_raises_naming_what_it_lacks_and_creates_nothing(
    monkeypatch: MonkeyPatch,
) -> None:
    connection_pool, pool = _pool(monkeypatch)
    pool.connection.schema_rows = [
        {"missing": "table haiway_job_attempts, table haiway_job_schedules", "blank": False}
    ]
    with raises(
        PostgresException,
        match=(
            r"^Job store schema is incomplete, missing table haiway_job_attempts,"
            r" table haiway_job_schedules$"
        ),
    ):
        await migrate_postgres_jobs(connection_pool)

    statements = [statement.strip() for statement, _ in pool.connection.calls]
    assert statements_module.JOBS_SCHEMA.strip() not in statements
    assert locking_module.MIGRATIONS_ADVISORY_UNLOCK_STATEMENT.strip() in statements
    assert pool.closed == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("schema_present", (False, True))
async def test_migrate_runs_the_schema_in_one_transaction_under_a_lock(
    monkeypatch: MonkeyPatch,
    schema_present: bool,
) -> None:
    connection_pool, pool = _pool(monkeypatch, schema_present=schema_present)
    await migrate_postgres_jobs(connection_pool, timeout=7)
    assert [(statement.strip(), args) for statement, args in pool.connection.calls] == [
        (locking_module.MIGRATIONS_LOCK_TIMEOUT_STATEMENT.strip(), ("7000ms",)),
        (
            locking_module.MIGRATIONS_ADVISORY_LOCK_STATEMENT.strip(),
            (statements_module.JOBS_SCHEMA_ADVISORY_LOCK_KEY,),
        ),
        ("BEGIN", ()),
        (statements_module.JOBS_SCHEMA_CHECK_STATEMENT.strip(), ()),
        # a schema set up already is not run again
        *(() if schema_present else ((statements_module.JOBS_SCHEMA.strip(), ()),)),
        ("COMMIT", ()),
        (
            locking_module.MIGRATIONS_ADVISORY_UNLOCK_STATEMENT.strip(),
            (statements_module.JOBS_SCHEMA_ADVISORY_LOCK_KEY,),
        ),
        (locking_module.MIGRATIONS_LOCK_TIMEOUT_RESET_STATEMENT.strip(), ()),
    ]
    assert pool.closed == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("timeout", "expected"),
    ((0, "0ms"), (0.0004, "1ms"), (0.0015, "2ms"), (1, "1000ms")),
)
async def test_migrate_never_turns_a_positive_timeout_into_no_limit(
    monkeypatch: MonkeyPatch,
    timeout: float,
    expected: str,
) -> None:
    connection_pool, pool = _pool(monkeypatch)
    await migrate_postgres_jobs(connection_pool, timeout=timeout)
    assert pool.connection.calls[0][1] == (expected,)


@pytest.mark.asyncio
@pytest.mark.parametrize("timeout", (-1, -0.0001, float("nan"), float("inf"), True))
async def test_migrate_refuses_an_invalid_timeout(
    monkeypatch: MonkeyPatch,
    timeout: float,
) -> None:
    connection_pool, pool = _pool(monkeypatch)
    with pytest.raises(ValueError):
        await migrate_postgres_jobs(connection_pool, timeout=timeout)

    assert pool.connection.calls == []


@pytest.mark.asyncio
async def test_migrate_releases_lock_and_pool_when_the_schema_fails(
    monkeypatch: MonkeyPatch,
) -> None:
    connection_pool, pool = _pool(monkeypatch, schema_present=False)
    pool.connection.errors = {
        "CREATE TABLE IF NOT EXISTS haiway_jobs (": UniqueViolationError("x"),
    }
    with raises(PostgresException):
        await migrate_postgres_jobs(connection_pool)

    statements = [statement.strip() for statement, _ in pool.connection.calls]
    assert "ROLLBACK" in statements
    assert locking_module.MIGRATIONS_ADVISORY_UNLOCK_STATEMENT.strip() in statements
    assert pool.closed == 1


@pytest.mark.asyncio
async def test_migrate_awaits_nothing_more_when_cancelled_in_the_schema(
    monkeypatch: MonkeyPatch,
) -> None:
    connection_pool, pool = _pool(monkeypatch, schema_present=False)
    pool.connection.errors = {"CREATE TABLE IF NOT EXISTS haiway_jobs (": asyncio.CancelledError()}
    with raises(asyncio.CancelledError):
        await migrate_postgres_jobs(connection_pool)

    statements = [statement.strip() for statement, _ in pool.connection.calls]
    assert locking_module.MIGRATIONS_ADVISORY_UNLOCK_STATEMENT.strip() not in statements
    assert locking_module.MIGRATIONS_LOCK_TIMEOUT_RESET_STATEMENT.strip() not in statements
    assert pool.closed == 1


def test_schema_holds_the_columns_and_indexes_of_jobs_and_attempts() -> None:
    for index in ("haiway_jobs_claim", "haiway_jobs_created", "haiway_jobs_name_statuses"):
        assert index in statements_module.JOBS_SCHEMA
    assert "failure_reason" not in statements_module.JOBS_SCHEMA
    for dropped in ("failure_detail", "updated"):
        assert dropped not in statements_module.JOBS_SCHEMA
    for column in ("ended TIMESTAMPTZ", "outcome TEXT", "detail TEXT", "claimable TIMESTAMPTZ"):
        assert column in statements_module.JOBS_SCHEMA
    # the deadline of a claim and the time of a retry are the claimable time of the job only
    for dropped in ("deadline TIMESTAMPTZ", "retry TIMESTAMPTZ"):
        assert dropped not in statements_module.JOBS_SCHEMA


def test_schema_claims_by_the_claimable_time_and_clears_it_exactly_when_settled() -> None:
    schema: str = statements_module.JOBS_SCHEMA
    assert (
        "CREATE INDEX IF NOT EXISTS haiway_jobs_claim"
        " ON haiway_jobs (name, claimable, identifier)\n"
        "    WHERE status = 'pending';" in schema
    )
    assert (
        "CONSTRAINT haiway_jobs_claimable_check"
        " CHECK ((status = 'pending') = (claimable IS NOT NULL))" in schema
    )
    assert "claimable = NULL" in statements_module.JOB_CANCEL_STATEMENT
    assert "statement_timestamp(),\n    statement_timestamp()\n" in (
        statements_module.JOB_INSERT_STATEMENT
    )


@pytest.mark.asyncio
async def test_record_generates_a_uuid7_identifier(monkeypatch: MonkeyPatch) -> None:
    store, pool = _store(monkeypatch)
    async with store.open() as session:
        identifier = await session.record(JobSpawn(name="job", argument="{}"))

    assert identifier.version == 7
    inserted = [
        args for statement, args in pool.connection.calls if "INSERT INTO haiway_jobs" in statement
    ]
    assert inserted[0][0] == identifier


def test_schema_holds_the_cancelled_status_and_time() -> None:
    assert "cancelled TIMESTAMPTZ" in statements_module.JOBS_SCHEMA
    assert "'cancelled'" in statements_module.JOBS_SCHEMA
    assert "haiway_jobs_cancelled_check" in statements_module.JOBS_SCHEMA


@pytest.mark.asyncio
async def test_driver_errors_name_the_operation_and_keep_the_sqlstate(
    monkeypatch: MonkeyPatch,
) -> None:
    store, pool = _store(monkeypatch)
    pool.connection.errors = {"INSERT INTO haiway_jobs": UniqueViolationError("secret-argument")}
    async with store.open() as session:
        with raises(PostgresException) as caught:
            await session.record(JobSpawn(name="job", argument='{"secret": 1}'))

    assert "record" in str(caught.value)
    assert "secret" not in str(caught.value)
    assert caught.value.sqlstate == "23505"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error",
    (
        UntranslatableCharacterError("secret-argument"),
        InvalidTextRepresentationError("secret-argument"),
        ProgramLimitExceededError("secret-argument"),
    ),
    ids=("untranslatable", "invalid-text", "program-limit"),
)
@pytest.mark.parametrize("operation", ("record", "release"))
async def test_content_the_database_cannot_hold_is_rejected_without_the_content(
    monkeypatch: MonkeyPatch,
    error: BaseException,
    operation: str,
) -> None:
    store, pool = _store(monkeypatch)
    pool.connection.rows = [{"status": "pending"}]
    pool.connection.errors = {
        "INSERT INTO haiway_jobs" if operation == "record" else "WITH target AS": error
    }
    async with store.open() as session:
        with raises(JobContentRejected) as caught:
            if operation == "record":
                await session.record(JobSpawn(name="job", argument='{"secret": 1}'))

            else:
                await session.release(
                    JobRelease(
                        runner=RUNNER,
                        identifier=IDENTIFIER,
                        outcome=JobFinish(content='{"secret": 1}'),
                    )
                )

    assert operation in str(caught.value)
    assert "secret" not in str(caught.value)
    assert caught.value.__cause__ is None


# notifications

# a row every statement of a write may read, answering as the job changed
_CHANGED: Mapping[str, Any] = {
    "identifier": IDENTIFIER,
    "name": "job",
    "claimable": None,
    "created": NOW,
    "schedule": None,
    "key": "k",
    "period": 60.0,
    "delay": 0.0,
    "occurrence": IDENTIFIER,
    "kept": False,
    "running": False,
}


async def _write(store: JobsStore, operation: str) -> None:
    async with store.open() as session:
        match operation:
            case "record":
                await session.record(JobSpawn(name="job", argument="{}"))

            case "release":
                await session.release(
                    JobRelease(runner=RUNNER, identifier=IDENTIFIER, outcome=JobFinish(content="1"))
                )

            case "cancel":
                await session.cancel(JobCancel(identifier=IDENTIFIER))

            case "create" | "replace":
                await session.schedule(
                    JobSchedulePut(key="k", name="job", argument="{}", period=60.0)
                )

            case "unschedule":
                await session.unschedule(JobScheduleDrop(key="k"))

            case _:
                raise AssertionError(operation)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("operation", "written"),
    (
        ("record", statements_module.JOB_INSERT_STATEMENT),
        ("release", "COMMIT"),
        ("cancel", "COMMIT"),
        ("create", statements_module.JOB_SCHEDULE_CREATE_STATEMENT),
        ("replace", "COMMIT"),
        ("unschedule", "COMMIT"),
    ),
)
async def test_writes_notify_their_changes_after_the_commit_in_a_statement_of_their_own(
    monkeypatch: MonkeyPatch,
    operation: str,
    written: str,
) -> None:
    store, pool = _store(monkeypatch)
    pool.connection.rows = [_CHANGED]
    if operation == "create":
        pool.connection.answers = {statements_module.JOB_SCHEDULE_READ_STATEMENT: []}

    await _write(store, operation)
    statements = [statement for statement, _ in pool.connection.calls]
    assert statements.count(statements_module.JOBS_NOTIFY_STATEMENT) == 1
    notified: int = statements.index(statements_module.JOBS_NOTIFY_STATEMENT)
    # a write outside of a transaction block is committed once it returns
    assert statements[notified - 1] == written
    assert pool.connection.calls[notified][1] == ([IDENTIFIER], ["job"], [None])


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("operation", "answers"),
    (
        ("cancel", {statements_module.JOB_CANCEL_STATEMENT: []}),
        ("release", {statements_module.JOB_RELEASE_STATEMENT: []}),
        ("unschedule", {statements_module.JOB_SCHEDULE_DROP_STATEMENT: []}),
    ),
    ids=("cancelled-already", "claimable-later", "started"),
)
async def test_write_which_changes_nothing_waited_for_sends_no_notification(
    monkeypatch: MonkeyPatch,
    operation: str,
    answers: dict[str, list[Mapping[str, Any]]],
) -> None:
    store, pool = _store(monkeypatch)
    pool.connection.rows = [_CHANGED]
    pool.connection.answers = answers
    await _write(store, operation)
    assert statements_module.JOBS_NOTIFY_STATEMENT not in [
        statement for statement, _ in pool.connection.calls
    ]


@pytest.mark.asyncio
async def test_cancellation_during_the_notification_is_raised_after_the_write(
    monkeypatch: MonkeyPatch,
) -> None:
    store, pool = _store(monkeypatch)
    pool.connection.rows = [_CHANGED]
    pool.connection.errors = {"pg_notify": asyncio.CancelledError()}
    with raises(asyncio.CancelledError):
        await _write(store, "release")

    assert [statement for statement, _ in pool.connection.calls][-3:] == [
        statements_module.JOB_RELEASE_STATEMENT,
        "COMMIT",
        statements_module.JOBS_NOTIFY_STATEMENT,
    ]


# schedules


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("outcome", "chained"),
    (
        (JobFinish(content="{}"), True),
        (JobFail(detail="ValueError"), True),
        (JobRetry(delay=1.0), False),
        (JobReturn(), False),
    ),
    ids=("finished", "failed", "retried", "returned"),
)
async def test_release_of_a_job_of_a_schedule_chains_in_its_transaction_when_it_may_settle(
    monkeypatch: MonkeyPatch,
    outcome: JobReleaseOutcome,
    chained: bool,
) -> None:
    store, pool = _store(monkeypatch)
    pool.connection.rows = [
        {"identifier": IDENTIFIER, "name": "job", "claimable": None, "schedule": "nightly"}
    ]
    async with store.open() as session:
        before = len(pool.connection.calls)
        await session.release(JobRelease(runner=RUNNER, identifier=IDENTIFIER, outcome=outcome))

    calls = pool.connection.calls[before:]
    assert [statement for statement, _ in calls] == [
        "BEGIN",
        statements_module.JOB_RELEASE_LOCK_STATEMENT,
        statements_module.JOB_RELEASE_STATEMENT,
        *((statements_module.JOB_SCHEDULE_CHAIN_STATEMENT,) if chained else ()),
        "COMMIT",
        statements_module.JOBS_NOTIFY_STATEMENT,
    ]
    if chained:
        identifier, successor = calls[3][1]
        assert identifier == IDENTIFIER
        assert successor.version == 7


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("rows", "chained"),
    (
        ([{"identifier": IDENTIFIER, "name": "job", "created": NOW, "schedule": "nightly"}], True),
        ([{"identifier": IDENTIFIER, "name": "job", "created": NOW, "schedule": None}], False),
        ([], False),
    ),
    ids=("occurrence", "spawned", "settled-already"),
)
async def test_cancel_chains_in_its_transaction_only_a_job_of_a_schedule_it_cancelled(
    monkeypatch: MonkeyPatch,
    rows: list[dict[str, Any]],
    chained: bool,
) -> None:
    store, pool = _store(monkeypatch)
    pool.connection.rows = rows
    async with store.open() as session:
        before = len(pool.connection.calls)
        await session.cancel(JobCancel(identifier=IDENTIFIER))

    statements = [statement for statement, _ in pool.connection.calls[before:]]
    assert statements[:3] == [
        "BEGIN",
        statements_module.JOB_CANCEL_STATEMENT,
        *((statements_module.JOB_SCHEDULE_CHAIN_STATEMENT,) if chained else ("COMMIT",)),
    ]
    assert statements[3 if chained else 2] == "COMMIT"
    assert "RETURNING schedule" in statements_module.JOB_CANCEL_STATEMENT


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "put",
    (
        JobSchedulePut(key="", name="job", argument="{}", period=60.0),
        JobSchedulePut(key="k", name="job", argument="{}", period=MINIMUM_SCHEDULE_PERIOD / 2),
        JobSchedulePut(key="k", name="job", argument="{}", period=float("nan")),
        JobSchedulePut(key="k", name="job", argument="{}", period=MAXIMUM_TIME_LIMIT + 1.0),
        JobSchedulePut(key="k", name="job", argument="{}", period=60.0, delay=-1.0),
        JobSchedulePut(key="k", name="job", argument="{}", period=60.0, delay=float("inf")),
    ),
    ids=("key", "period-below", "period-nan", "period-above", "delay-below", "delay-inf"),
)
async def test_schedule_refuses_a_definition_out_of_range_before_any_statement(
    monkeypatch: MonkeyPatch,
    put: JobSchedulePut,
) -> None:
    store, pool = _store(monkeypatch)
    async with store.open() as session:
        before = len(pool.connection.calls)
        with raises(ValueError, match="schedule"):
            await session.schedule(put)

        assert len(pool.connection.calls) == before


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "token",
    [
        "",
        "garbage",
        "e30=",
        7,
        _token("2026-12-02T12:00:00+00:00", str(IDENTIFIER)),
        urlsafe_b64encode(dumps({"key": ""}).encode()).decode(),
        urlsafe_b64encode(dumps({"key": 1}).encode()).decode(),
        urlsafe_b64encode(dumps({"key": "a", "extra": 1}).encode()).decode(),
        urlsafe_b64encode(dumps({"key": "a\x00b"}).encode()).decode(),
        urlsafe_b64encode(b"[" * 10_000_000).decode(),
    ],
)
async def test_schedules_refuse_a_foreign_token_before_any_statement(
    monkeypatch: MonkeyPatch,
    token: str | int,
) -> None:
    store, pool = _store(monkeypatch)
    async with store.open() as session:
        before = len(pool.connection.calls)
        with raises(ValueError, match="Invalid job schedule pagination token") as caught:
            await session.schedules(
                JobSchedulesQuery(pagination=Pagination.of(token=token, limit=5))
            )

        assert str(token) not in str(caught.value) or str(token) == ""
        assert len(pool.connection.calls) == before


@pytest.mark.asyncio
async def test_schedules_token_of_a_full_page_is_read_back_as_its_key(
    monkeypatch: MonkeyPatch,
) -> None:
    store, pool = _store(monkeypatch)
    pool.connection.rows = [
        {"key": "b", "name": "job", "period": 60.0, "delay": 0.0, "occurrence": IDENTIFIER}
    ]
    async with store.open() as session:
        page = await session.schedules(
            JobSchedulesQuery(keys={"b", "a"}, pagination=Pagination.of(limit=1))
        )
        assert isinstance(page.token, str)
        assert "b" not in page.token
        await session.schedules(
            JobSchedulesQuery(keys={"b", "a"}, pagination=Pagination.of(token=page.token, limit=1))
        )
        empty = await session.schedules(
            JobSchedulesQuery(keys=set(), pagination=Pagination.of(limit=1))
        )

    assert len(empty) == 0
    assert empty.token is None
    statement, arguments = pool.connection.calls[-1]
    assert statement == statements_module.JOB_SCHEDULES_PAGE_STATEMENT
    assert arguments == (["a", "b"], "b", 1)


@pytest.mark.asyncio
async def test_schedules_bind_the_int_a_subclass_holds_as_its_limit(
    monkeypatch: MonkeyPatch,
) -> None:
    store, pool = _store(monkeypatch)
    async with store.open() as session:
        page = await session.schedules(
            JobSchedulesQuery(pagination=Pagination.of(limit=_HostileLimit(7)))
        )
        with raises(ValueError, match="limit"):
            await session.schedules(
                JobSchedulesQuery(pagination=Pagination.of(limit=_HostileLimit(1001)))
            )

    _, arguments = pool.connection.calls[-1]
    assert arguments == (None, None, 7)
    assert type(arguments[2]) is int
    assert page.token is None


def test_schema_keeps_a_schedule_and_its_occurrence() -> None:
    schema: str = statements_module.JOBS_SCHEMA
    schedules: str = schema[schema.index("CREATE TABLE IF NOT EXISTS haiway_job_schedules (") :]
    assert "    schedule TEXT,\n" in schema
    assert "CHECK (make_interval(secs => period) > INTERVAL '0')" in schedules
    assert "occurrence UUID NOT NULL UNIQUE REFERENCES haiway_jobs (identifier)" in schedules
    assert "ON DELETE" not in schedules


def test_schema_creates_only_what_does_not_exist() -> None:
    schema: str = statements_module.JOBS_SCHEMA
    assert "CREATE TABLE IF NOT EXISTS" in schema
    assert "CREATE INDEX IF NOT EXISTS" in schema
    assert "CREATE TABLE haiway" not in schema
    assert "CREATE INDEX haiway" not in schema


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ("schedule", "unschedule", "schedules"))
async def test_driver_errors_of_schedules_name_the_operation_and_keep_the_sqlstate(
    monkeypatch: MonkeyPatch,
    operation: str,
) -> None:
    store, pool = _store(monkeypatch)
    pool.connection.errors = {"haiway_job_schedules": UniqueViolationError("secret-argument")}
    async with store.open() as session:
        with raises(PostgresException) as caught:
            match operation:
                case "schedule":
                    await session.schedule(
                        JobSchedulePut(key="k", name="job", argument='{"secret": 1}', period=60.0)
                    )

                case "unschedule":
                    await session.unschedule(JobScheduleDrop(key="k"))

                case _:
                    await session.schedules(JobSchedulesQuery(pagination=Pagination.of(limit=5)))

    assert str(caught.value).startswith(f"Job store {operation} failed")
    assert "secret" not in str(caught.value)
    assert caught.value.sqlstate == "23505"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error",
    (
        UntranslatableCharacterError("secret-argument"),
        InvalidTextRepresentationError("secret-argument"),
        ProgramLimitExceededError("secret-argument"),
    ),
    ids=("untranslatable", "invalid-text", "program-limit"),
)
async def test_schedule_of_content_the_database_cannot_hold_is_rejected_without_the_content(
    monkeypatch: MonkeyPatch,
    error: BaseException,
) -> None:
    store, pool = _store(monkeypatch)
    pool.connection.errors = {"haiway_job_schedules": error}
    async with store.open() as session:
        with raises(JobContentRejected) as caught:
            await session.schedule(
                JobSchedulePut(key="k", name="job", argument='{"secret": 1}', period=60.0)
            )

    assert "schedule" in str(caught.value)
    assert "secret" not in str(caught.value)
    assert caught.value.__cause__ is None


# waking by notifications


def _wakes(monkeypatch: MonkeyPatch) -> Any:
    # the wakes of a session whose listening connection is never acquired: its notifications
    # are given by hand
    @asynccontextmanager
    async def never_acquired(_: PostgresConnectionPool) -> AsyncGenerator[Any]:
        await asyncio.Event().wait()
        yield

    monkeypatch.setattr(PostgresConnectionPool, "acquire_listening_connection", never_acquired)
    return waking_module.Wakes(
        PostgresConnectionPool(connection_limit=2),
        "notifications",
        RELATION,
        contextvars.copy_context(),
    )


async def _woken(waiter: Any) -> Any:
    # what woke the waiter, None when nothing did
    return await waiter.woken(0)


# the oid of the jobs table of the session of the tests
RELATION = 16384


def _claimable(wakes: Any, payload: str, relation: int = RELATION) -> None:
    wakes._notified(None, 1, statements_module.JOBS_CLAIMABLE_CHANNEL, f"{relation} {payload}")


def _settled(wakes: Any, payload: str, relation: int = RELATION) -> None:
    wakes._notified(None, 1, statements_module.JOBS_SETTLED_CHANNEL, f"{relation} {payload}")


@pytest.mark.asyncio
async def test_claimable_notification_wakes_the_waits_of_its_name_only(
    monkeypatch: MonkeyPatch,
) -> None:
    wakes = _wakes(monkeypatch)
    with wakes.claim_waiting(["a", "c"]) as first, wakes.claim_waiting(["b"]) as second:
        _claimable(wakes, "0 a")
        _claimable(wakes, "-20 c")
        assert await _woken(first) == "due"
        assert await _woken(second) is None

        _claimable(wakes, "1500 b")
        woken = await _woken(second)
        assert isinstance(woken, float)
        assert woken == pytest.approx(asyncio.get_running_loop().time() + 1.5, abs=0.1)
        assert await _woken(first) is None

    await wakes.close()


@pytest.mark.asyncio
async def test_notifications_before_a_wait_looks_merge_into_what_covers_them(
    monkeypatch: MonkeyPatch,
) -> None:
    wakes = _wakes(monkeypatch)
    with wakes.claim_waiting(["a"]) as waiter:
        _claimable(wakes, "1500 a")
        _claimable(wakes, "500 a")
        _claimable(wakes, "900 a")
        woken = await _woken(waiter)
        assert woken == pytest.approx(asyncio.get_running_loop().time() + 0.5, abs=0.1)

        _claimable(wakes, "500 a")
        _claimable(wakes, "0 a")
        _claimable(wakes, "500 a")
        assert await _woken(waiter) == "due"

        _claimable(wakes, "0 a")
        wakes._wake_every()
        _claimable(wakes, "0 a")
        assert await _woken(waiter) == "read"

        # a notification which does not parse wakes the waits once the ones received are in
        _claimable(wakes, "500 a")
        _claimable(wakes, "not a delay a")
        await asyncio.sleep(0)
        assert await _woken(waiter) == "notified"

        _claimable(wakes, "not a delay a")
        await asyncio.sleep(0)
        _claimable(wakes, "0 a")
        assert await _woken(waiter) == "due"

    await wakes.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "payload", ("", "a", "5", "1.5 a", "x a", "a 0", "1e3 a", "9" * 400 + " a", "9" * 5000 + " a")
)
async def test_claimable_notification_which_does_not_parse_wakes_every_wait_to_read(
    monkeypatch: MonkeyPatch,
    payload: str,
) -> None:
    wakes = _wakes(monkeypatch)
    with (
        wakes.claim_waiting(["a"]) as first,
        wakes.claim_waiting(["b"]) as second,
        wakes.outcome_waiting(IDENTIFIER) as outcome,
    ):
        _claimable(wakes, payload)
        assert await _woken(first) == "notified"
        assert await _woken(second) == "notified"
        assert await _woken(outcome) is None

    await wakes.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("payload", ("", "forged", "x 0 a", "1.5 0 a", "0a"))
async def test_notification_without_the_oid_of_a_table_wakes_every_wait_of_its_channel(
    monkeypatch: MonkeyPatch,
    payload: str,
) -> None:
    wakes = _wakes(monkeypatch)
    with wakes.claim_waiting(["a"]) as claim, wakes.outcome_waiting(IDENTIFIER) as outcome:
        wakes._notified(None, 1, statements_module.JOBS_CLAIMABLE_CHANNEL, payload)
        assert await _woken(claim) == "notified"
        assert await _woken(outcome) is None

        wakes._notified(None, 1, statements_module.JOBS_SETTLED_CHANNEL, payload)
        assert await _woken(outcome) == "notified"
        assert await _woken(claim) is None

    await wakes.close()


@pytest.mark.asyncio
async def test_notifications_of_another_table_wake_no_wait(
    monkeypatch: MonkeyPatch,
) -> None:
    wakes = _wakes(monkeypatch)
    with wakes.claim_waiting(["a"]) as claim, wakes.outcome_waiting(IDENTIFIER) as outcome:
        for relation in (RELATION + 1, 0, -RELATION):
            _claimable(wakes, "0 a", relation=relation)
            _claimable(wakes, "not a delay a", relation=relation)
            _settled(wakes, str(IDENTIFIER), relation=relation)
            _settled(wakes, "not an identifier", relation=relation)

        await asyncio.sleep(0)
        assert await _woken(claim) is None
        assert await _woken(outcome) is None

    await wakes.close()


@pytest.mark.asyncio
async def test_notifications_which_do_not_parse_wake_each_wait_once_for_all_received_meanwhile(
    monkeypatch: MonkeyPatch,
) -> None:
    wakes = _wakes(monkeypatch)
    woken: list[Any] = []
    waking: Any = waking_module._Waiter.wake

    def wake(self: Any, cause: Any, /) -> None:
        woken.append(cause)
        waking(self, cause)

    monkeypatch.setattr(waking_module._Waiter, "wake", wake)
    identifiers = [UUID(int=number) for number in range(3)]
    with (
        wakes.outcome_waiting(identifiers[0]),
        wakes.outcome_waiting(identifiers[1]),
        wakes.outcome_waiting(identifiers[2]),
    ):
        for sent in range(50):  # as a burst of them is handed over, one callback each
            _settled(wakes, f"forged {sent}")

        await asyncio.sleep(0)
        assert woken == ["notified"] * 3

        _settled(wakes, "forged again")
        await asyncio.sleep(0)
        assert woken == ["notified"] * 6

    await wakes.close()


@pytest.mark.asyncio
async def test_claimable_notification_names_a_long_name_by_its_first_characters(
    monkeypatch: MonkeyPatch,
) -> None:
    wakes = _wakes(monkeypatch)
    name = "é" * 1500
    with wakes.claim_waiting([name]) as waiter:
        _claimable(wakes, "0 " + name[: statements_module.JOBS_NOTIFIED_NAME_LENGTH])
        assert await _woken(waiter) == "due"

    await wakes.close()


@pytest.mark.asyncio
async def test_settled_notification_wakes_the_waits_of_its_job_only(
    monkeypatch: MonkeyPatch,
) -> None:
    wakes = _wakes(monkeypatch)
    other = UUID(int=7)
    with (
        wakes.outcome_waiting(IDENTIFIER) as first,
        wakes.outcome_waiting(IDENTIFIER) as again,
        wakes.outcome_waiting(other) as second,
        wakes.claim_waiting(["a"]) as claim,
    ):
        _settled(wakes, str(IDENTIFIER))
        assert await _woken(first) == "notified"
        assert await _woken(again) == "notified"
        assert await _woken(second) is None
        assert await _woken(claim) is None

        _settled(wakes, "not an identifier")
        assert await _woken(first) == "notified"
        assert await _woken(second) == "notified"
        assert await _woken(claim) is None

    await wakes.close()


@pytest.mark.asyncio
async def test_waits_ended_or_cancelled_leave_no_registration(
    monkeypatch: MonkeyPatch,
) -> None:
    wakes = _wakes(monkeypatch)
    with wakes.claim_waiting(["a", "b"]), wakes.outcome_waiting(IDENTIFIER):
        pass

    async def waiting() -> None:
        with wakes.claim_waiting(["a"]) as waiter, wakes.outcome_waiting(IDENTIFIER):
            await waiter.woken(None)

    task = asyncio.create_task(waiting())
    await asyncio.sleep(0)
    assert wakes._claimable.waiters and wakes._settled.waiters and wakes._waiters
    task.cancel()
    with raises(asyncio.CancelledError):
        await task

    assert wakes._claimable.waiters == {}
    assert wakes._settled.waiters == {}
    assert wakes._waiters == set()
    await wakes.close()


@pytest.mark.asyncio
async def test_closing_wakes_every_wait_and_stops_the_listening(
    monkeypatch: MonkeyPatch,
) -> None:
    wakes = _wakes(monkeypatch)
    with wakes.claim_waiting(["a"]) as claim, wakes.outcome_waiting(IDENTIFIER) as outcome:
        supervisor = wakes._state.supervisor
        await asyncio.sleep(0)
        await wakes.close()
        for waiter in (claim, outcome, claim):  # and keeps raising
            with raises(PostgresException, match=r"^Job store session is closed$"):
                await _woken(waiter)

        # a wake after the closing does not cover it
        claim.wake("read")
        with raises(PostgresException, match=r"^Job store session is closed$"):
            await _woken(claim)

    assert supervisor.cancelled()
    with raises(PostgresException, match=r"^Job store session is closed$"):
        with wakes.claim_waiting(["a"]):
            pass


class _Listening:
    """A listening connection lent by a context which records how it was left."""

    def __init__(self) -> None:
        self.channels: set[str] = set()
        self.termination: set[Any] = set()
        self.unlistening: asyncio.Event = asyncio.Event()
        self.unlistened: asyncio.Event = asyncio.Event()  # released to end UNLISTEN
        self.unlistened.set()
        self.left: list[type[BaseException] | None] = []

    def add_termination_listener(self, callback: Any) -> None:
        self.termination.add(callback)

    def remove_termination_listener(self, callback: Any) -> None:
        self.termination.discard(callback)

    async def add_listener(self, channel: str, callback: Any) -> None:
        self.channels.add(channel)

    async def remove_listener(self, channel: str, callback: Any) -> None:
        self.unlistening.set()
        await self.unlistened.wait()
        self.channels.discard(channel)

    async def execute(self, query: str) -> str:
        return "SELECT 1"


def _listened(monkeypatch: MonkeyPatch, connection: _Listening) -> Any:
    # the wakes of a session whose listening connection is the one given
    @asynccontextmanager
    async def lent(_: PostgresConnectionPool) -> AsyncGenerator[_Listening]:
        try:
            yield connection

        except BaseException as exc:
            connection.left.append(type(exc))
            raise

        connection.left.append(None)

    monkeypatch.setattr(PostgresConnectionPool, "acquire_listening_connection", lent)
    return waking_module.Wakes(
        PostgresConnectionPool(connection_limit=2),
        "notifications",
        RELATION,
        contextvars.copy_context(),
    )


async def _listening_to(wakes: Any, channel: str) -> None:
    async with asyncio.timeout(1):
        while not wakes.listening(channel):
            await asyncio.sleep(0)


@pytest.mark.asyncio
async def test_closing_returns_the_listening_connection_listening_to_nothing(
    monkeypatch: MonkeyPatch,
) -> None:
    connection = _Listening()
    wakes = _listened(monkeypatch, connection)
    with wakes.claim_waiting(["a"]), wakes.outcome_waiting(IDENTIFIER):
        await _listening_to(wakes, statements_module.JOBS_SETTLED_CHANNEL)
        supervisor = wakes._state.supervisor
        assert connection.channels == {
            statements_module.JOBS_CLAIMABLE_CHANNEL,
            statements_module.JOBS_SETTLED_CHANNEL,
        }
        assert len(connection.termination) == 1
        await wakes.close()

    assert connection.left == [None]  # left normally, which runs UNLISTEN * on a real one
    assert connection.channels == set()
    assert connection.termination == set()
    assert not supervisor.cancelled()
    assert supervisor.exception() is None


@pytest.mark.asyncio
async def test_closing_cancelled_terminates_the_listening_connection(
    monkeypatch: MonkeyPatch,
) -> None:
    connection = _Listening()
    connection.unlistened.clear()  # UNLISTEN is never answered
    wakes = _listened(monkeypatch, connection)
    with wakes.claim_waiting(["a"]):
        await _listening_to(wakes, statements_module.JOBS_CLAIMABLE_CHANNEL)
        supervisor = wakes._state.supervisor
        closing = asyncio.create_task(wakes.close())
        await asyncio.wait_for(connection.unlistening.wait(), 1)
        closing.cancel()
        with raises(asyncio.CancelledError):
            await closing

    assert connection.left == [asyncio.CancelledError]  # what terminates a real one
    assert supervisor.cancelled()


@pytest.mark.asyncio
async def test_listening_cancelled_from_outside_terminates_the_listening_connection(
    monkeypatch: MonkeyPatch,
) -> None:
    connection = _Listening()
    wakes = _listened(monkeypatch, connection)
    with wakes.claim_waiting(["a"]):
        await _listening_to(wakes, statements_module.JOBS_CLAIMABLE_CHANNEL)
        supervisor = wakes._state.supervisor
        supervisor.cancel()
        await asyncio.wait((supervisor,))
        assert connection.left == [asyncio.CancelledError]
        assert not wakes.listening(statements_module.JOBS_CLAIMABLE_CHANNEL)
        await wakes.close()

    assert connection.left == [asyncio.CancelledError]


@pytest.mark.asyncio
async def test_closing_while_pausing_before_another_connection_cancels_the_listening(
    monkeypatch: MonkeyPatch,
) -> None:
    connection = _Listening()
    wakes = _listened(monkeypatch, connection)
    with wakes.claim_waiting(["a"]):
        await _listening_to(wakes, statements_module.JOBS_CLAIMABLE_CHANNEL)
        supervisor = wakes._state.supervisor
        for callback in tuple(connection.termination):
            callback(connection)  # lost: left, then a pause before the next one

        async with asyncio.timeout(1):
            while connection.left != [None]:
                await asyncio.sleep(0)

        await wakes.close()

    assert supervisor.cancelled()
    assert connection.left == [None]


def test_spread_grows_with_each_claim_lost_and_ends_with_a_claim_won(
    monkeypatch: MonkeyPatch,
) -> None:
    wakes = _wakes(monkeypatch)
    spreads: list[float] = []
    for _ in range(7):
        wakes.contended()
        spreads.append(wakes.spread)

    assert spreads == [0.01, 0.02, 0.04, 0.08, 0.16, 0.25, 0.25]
    wakes.claimed()
    assert wakes.spread == 0.0
