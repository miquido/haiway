import os
from errno import ELOOP, EMLINK, ENOENT, ENOTDIR
from pathlib import Path
from stat import S_ISLNK
from typing import Final, final

__all__ = (
    "BINARY",
    "DIRECTORY_FLAGS",
    "DIRECTORY_HANDLES",
    "NO_FOLLOW",
    "NO_FOLLOW_ERRORS",
    "FileException",
    "create_directory",
    "open_directory",
    "open_subdirectory",
)

# O_NOFOLLOW is POSIX only - where it is missing the open follows a link like any
# other path, so the entry has to be examined before it
NO_FOLLOW: Final[int] = getattr(os, "O_NOFOLLOW", 0)
# without it Windows translates line endings and stops reading at Ctrl-Z
BINARY: Final[int] = getattr(os, "O_BINARY", 0)
# platforms disagree on which error a refused symlink produces
NO_FOLLOW_ERRORS: Final[frozenset[int]] = frozenset((ELOOP, EMLINK))
# flags for stepping into a single path component - the component has to be a
# directory and must not be a link, so a planted link is refused instead of
# silently redirecting everything below it
DIRECTORY_FLAGS: Final[int] = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | NO_FOLLOW | BINARY
# opening relative to a directory descriptor is POSIX only - without it each
# path can only be resolved in full, leaving the ancestors up to the platform
DIRECTORY_HANDLES: Final[bool] = (
    NO_FOLLOW != 0 and os.open in os.supports_dir_fd and os.mkdir in os.supports_dir_fd
)


@final
class FileException(Exception):
    """
    File operation failure.
    Raised by file and directory helpers when opening, reading, writing,
    traversing, or closing resources fails.
    """


# defined here to break the cycle with `files`, which is what it is exported from -
# its name, representation and pickling stay those of that module
FileException.__module__ = "haiway.helpers.files"


def open_subdirectory(
    name: str,
    /,
    *,
    path: Path,
    directory_handle: int,
    create: bool,
    mode: int,
) -> int:
    try:
        return open_directory(
            name,
            path=path,
            directory_handle=directory_handle,
        )

    except OSError as exc:
        # a link pointing nowhere is refused as a link, never treated as missing
        if exc.errno != ENOENT or not create:
            raise

    try:
        os.mkdir(name, mode, dir_fd=directory_handle)

    except FileExistsError:
        pass  # created concurrently - its mode is up to whoever won

    return open_directory(
        name,
        path=path,
        directory_handle=directory_handle,
    )


def open_directory(
    name: str,
    /,
    *,
    path: Path,
    directory_handle: int,
) -> int:
    try:
        return os.open(name, DIRECTORY_FLAGS, dir_fd=directory_handle)

    except OSError as exc:
        # asking for a directory makes some platforms report a refused link as
        # "not a directory" instead - the entry itself tells the two apart, and
        # the refusal already happened, this only explains it
        if exc.errno in NO_FOLLOW_ERRORS or (
            exc.errno == ENOTDIR
            and is_link(
                name,
                directory_handle=directory_handle,
            )
        ):
            raise FileException(f"Directory is a symbolic link: {str(path)!r}") from exc

        raise


def is_link(
    name: str,
    /,
    *,
    directory_handle: int,
) -> bool:
    try:
        return S_ISLNK(os.lstat(name, dir_fd=directory_handle).st_mode)

    except OSError:
        return False  # gone already - it can no longer be described


def create_directory(
    path: Path,
    /,
    *,
    mode: int,
) -> None:
    # used where opening relative to a directory descriptor is unavailable -
    # `Path.mkdir(parents=True)` creates the missing ancestors without passing
    # the mode on, leaving them at the process umask default - each level is
    # created on its own instead, so the whole chain is restricted alike. A
    # directory present already, or created concurrently, is accepted as it is
    # by `exist_ok`, whichever error the platform reports for it
    missing: list[Path] = []
    current: Path = path
    while True:
        try:
            current.mkdir(mode=mode, exist_ok=True)
            break

        except FileNotFoundError:
            if current.parent == current:
                raise  # reached the anchor - nothing above it can be created

            missing.append(current)
            current = current.parent

    for directory in reversed(missing):
        directory.mkdir(mode=mode, exist_ok=True)
