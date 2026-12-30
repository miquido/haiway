from collections.abc import Callable, Iterable, Iterator, Sequence
from datetime import datetime
from decimal import Decimal
from typing import Any
from uuid import UUID

import pytest
from pytest import MonkeyPatch, fail, fixture

pytest.importorskip("asyncpg", reason="requires the postgres extra")

from haiway.postgres import types as postgres_types
from haiway.postgres.types import PostgresRow, PostgresValue


class FakeAsyncpgRecord:
    """Minimal asyncpg.Record stand-in mirroring positional iteration."""

    def __init__(self, items: Sequence[tuple[str, PostgresValue]]) -> None:
        self._items: list[tuple[str, PostgresValue]] = list(items)
        self._mapping: dict[str, PostgresValue] = dict(self._items)

    def __contains__(self, key: object) -> bool:
        if isinstance(key, int):
            return 0 <= key < len(self._items)
        return key in self._mapping

    def __getitem__(self, key: int | str) -> PostgresValue:
        if isinstance(key, int):
            return self._items[key][1]
        return self._mapping[key]

    def __iter__(self) -> Iterator[PostgresValue]:
        for _, value in self._items:
            yield value

    def __len__(self) -> int:
        return len(self._items)

    def get(self, key: str, default: PostgresValue = None) -> PostgresValue:
        return self._mapping.get(key, default)

    def items(self) -> Iterable[tuple[str, PostgresValue]]:
        return tuple(self._items)

    def keys(self) -> Iterable[str]:
        return tuple(key for key, _ in self._items)

    def values(self) -> Iterable[PostgresValue]:
        return tuple(value for _, value in self._items)


@fixture(autouse=True)
def patch_record(monkeypatch: MonkeyPatch) -> None:
    monkeypatch.setattr(postgres_types, "Record", FakeAsyncpgRecord)


def test_postgres_row_iterates_over_column_names() -> None:
    record: FakeAsyncpgRecord = FakeAsyncpgRecord(
        (
            ("id", 1),
            ("email", "test@example.com"),
        )
    )
    row: PostgresRow = PostgresRow(record)  # ty: ignore[invalid-argument-type] - a fake record

    assert list(row) == ["id", "email"]
    assert list(row.keys()) == ["id", "email"]
    assert list(row.values()) == [1, "test@example.com"]


def test_postgres_row_items_preserve_mapping_pairs() -> None:
    record: FakeAsyncpgRecord = FakeAsyncpgRecord(
        (
            ("id", 1),
            ("name", "Anna"),
            ("active", True),
        )
    )
    row: PostgresRow = PostgresRow(record)  # ty: ignore[invalid-argument-type] - a fake record

    assert list(row.items()) == [
        ("id", 1),
        ("name", "Anna"),
        ("active", True),
    ]
    assert dict(row) == {
        "id": 1,
        "name": "Anna",
        "active": True,
    }


def test_postgres_row_dict_matches_original_mapping() -> None:
    items: tuple[tuple[str, PostgresValue], ...] = (
        ("first", 10),
        ("second", "value"),
        ("third", False),
    )
    record: FakeAsyncpgRecord = FakeAsyncpgRecord(items)
    row: PostgresRow = PostgresRow(record)  # ty: ignore[invalid-argument-type] - a fake record

    assert dict(row) == dict(record.items())
    for key in record.keys():
        assert row[key] == record[key]


def test_postgres_row_supports_mapping_pattern_matching() -> None:
    record: FakeAsyncpgRecord = FakeAsyncpgRecord(
        (
            ("id", 42),
            ("email", "user@example.com"),
            ("active", True),
        )
    )
    row: PostgresRow = PostgresRow(record)  # ty: ignore[invalid-argument-type] - a fake record

    match row:
        case {"id": 42, "email": email, "active": True} if isinstance(email, str):
            assert email == "user@example.com"
        case _:
            fail("PostgresRow should match mapping patterns using column names")


def test_postgres_row_get_float_rejects_decimal() -> None:
    # a NUMERIC column is chosen for exactness a binary float cannot hold, so it
    # has to be read through get_decimal rather than silently narrowed here
    record: FakeAsyncpgRecord = FakeAsyncpgRecord((("amount", Decimal("0.1")),))
    row: PostgresRow = PostgresRow(record)  # ty: ignore[invalid-argument-type] - a fake record

    with pytest.raises(TypeError, match="get_decimal"):
        row.get_float("amount")


def test_postgres_row_get_decimal_accepts_decimal() -> None:
    record: FakeAsyncpgRecord = FakeAsyncpgRecord((("amount", Decimal("12.50")),))
    row: PostgresRow = PostgresRow(record)  # ty: ignore[invalid-argument-type] - a fake record

    assert row.get_decimal("amount") == Decimal("12.50")


def test_postgres_row_get_decimal_widens_int_exactly() -> None:
    record: FakeAsyncpgRecord = FakeAsyncpgRecord((("amount", 2**60 + 1),))
    row: PostgresRow = PostgresRow(record)  # ty: ignore[invalid-argument-type] - a fake record

    assert row.get_decimal("amount") == Decimal(2**60 + 1)


def test_postgres_row_get_decimal_parses_str() -> None:
    record: FakeAsyncpgRecord = FakeAsyncpgRecord((("amount", "0.1"),))
    row: PostgresRow = PostgresRow(record)  # ty: ignore[invalid-argument-type] - a fake record

    assert row.get_decimal("amount") == Decimal("0.1")


def test_postgres_row_get_decimal_rejects_malformed_str() -> None:
    record: FakeAsyncpgRecord = FakeAsyncpgRecord((("amount", "not a number"),))
    row: PostgresRow = PostgresRow(record)  # ty: ignore[invalid-argument-type] - a fake record

    with pytest.raises(ValueError, match="Malformed decimal"):
        row.get_decimal("amount")


def test_postgres_row_get_decimal_rejects_float() -> None:
    # the float has already lost the exactness the accessor exists to preserve
    record: FakeAsyncpgRecord = FakeAsyncpgRecord((("amount", 0.1),))
    row: PostgresRow = PostgresRow(record)  # ty: ignore[invalid-argument-type] - a fake record

    with pytest.raises(TypeError, match="expected 'Decimal'"):
        row.get_decimal("amount")


def test_postgres_row_get_decimal_rejects_bool() -> None:
    record: FakeAsyncpgRecord = FakeAsyncpgRecord((("amount", True),))
    row: PostgresRow = PostgresRow(record)  # ty: ignore[invalid-argument-type] - a fake record

    with pytest.raises(TypeError, match="'bool'"):
        row.get_decimal("amount")


def test_postgres_row_get_decimal_missing_resolves_default() -> None:
    record: FakeAsyncpgRecord = FakeAsyncpgRecord((("amount", None),))
    row: PostgresRow = PostgresRow(record)  # ty: ignore[invalid-argument-type] - a fake record

    assert row.get_decimal("amount") is None
    assert row.get_decimal("amount", default=Decimal("1")) == Decimal("1")
    with pytest.raises(ValueError, match="Missing required value"):
        row.get_decimal("amount", required=True)


def test_postgres_row_get_float_accepts_int_as_numeric() -> None:
    record: FakeAsyncpgRecord = FakeAsyncpgRecord((("amount", 7),))
    row: PostgresRow = PostgresRow(record)  # ty: ignore[invalid-argument-type] - a fake record

    assert row.get_float("amount") == 7.0


@pytest.mark.parametrize(
    ("accessor", "default"),
    [
        pytest.param("get_uuid", UUID(int=1), id="uuid"),
        pytest.param("get_datetime", datetime(2026, 1, 1), id="datetime"),
        pytest.param("get_str", "text", id="str"),
        pytest.param("get_int", 1, id="int"),
        pytest.param("get_float", 1.5, id="float"),
        pytest.param("get_decimal", Decimal("1"), id="decimal"),
        pytest.param("get_bool", False, id="bool"),
    ],
)
def test_postgres_row_accessors_share_the_contract_of_absent_values(
    accessor: str,
    default: object,
) -> None:
    row: PostgresRow = PostgresRow(FakeAsyncpgRecord((("null", None),)))  # ty: ignore[invalid-argument-type] - a fake record
    for key in ("null", "missing"):
        read: Callable[..., Any] = getattr(row, accessor)
        assert read(key) is None
        assert read(key, default=default) == default
        # a default wins over required
        assert read(key, default=default, required=True) == default
        with pytest.raises(ValueError, match=f"Missing required value for '{key}'"):
            read(key, required=True)
