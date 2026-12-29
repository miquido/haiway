from pathlib import Path

from haiway.helpers import FileAccess, FileAccessing, Files, TemporaryAccessing


def accessing_by_name(
    *,
    name: str,
    create: bool,
    exclusive: bool,
    mode: int,
) -> FileAccess:
    return Files().access(Path("data", name), create=create, exclusive=exclusive, mode=mode)


def accept_accessing(
    accessing: TemporaryAccessing,
) -> TemporaryAccessing:
    return accessing


def narrow_accessing(
    accessing: FileAccessing,
) -> TemporaryAccessing:
    # negative control: an opener of paths is not an opener of names within the directory
    return accessing  # ty: ignore[invalid-explicit-return]


def test_temporary_accessing_takes_a_name_within_the_directory() -> None:
    assert isinstance(accept_accessing(accessing_by_name), TemporaryAccessing)
