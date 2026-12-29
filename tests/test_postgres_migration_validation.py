import pytest

pytest.importorskip("asyncpg", reason="requires the postgres extra")

from haiway.postgres.state import _validate_migration_names


def test_validate_migration_names_detects_gaps_and_invalid() -> None:
    with pytest.raises(ValueError):
        list(_validate_migration_names(["migration_0", "migration_2"]))

    with pytest.raises(ValueError):
        list(_validate_migration_names(["migration_a"]))

    with pytest.raises(ValueError):
        list(_validate_migration_names(["other"]))


def test_validate_migration_names_sorts_unordered_inputs() -> None:
    assert list(_validate_migration_names(["migration_2", "migration_0", "migration_1"])) == [
        "migration_0",
        "migration_1",
        "migration_2",
    ]


def test_validate_migration_names_accepts_contiguous_sequence() -> None:
    # Should not raise
    assert list(_validate_migration_names(["migration_0", "migration_1", "migration_2"])) == [
        "migration_0",
        "migration_1",
        "migration_2",
    ]


def test_validate_migration_names_detects_duplicates() -> None:
    with pytest.raises(ValueError):
        list(_validate_migration_names(["migration_0", "migration_0"]))
