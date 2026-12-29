import os
from collections.abc import Generator
from contextlib import contextmanager
from errno import ELOOP, EMLINK, ENOENT, ENOTDIR
from pathlib import Path
from stat import S_ISLNK, S_ISREG
from typing import Final, final

__all__ = (
    "BINARY",
    "DIRECTORY_FLAGS",
    "DIRECTORY_HANDLES",
    "FILE_FLAGS",
    "NO_FOLLOW",
    "NO_FOLLOW_ERRORS",
    "FileException",
    "close_abandoned",
    "create_directory",
    "open_directory",
    "open_failures",
    "open_file",
    "regular_file",
    "relative_parts",
)

# O_NOFOLLOW is POSIX only - where it is missing the open follows a link like any
# other path, so the entry has to be examined before it
NO_FOLLOW: Final[int] = getattr(os, "O_NOFOLLOW", 0)  # ty: ignore[unsound-assignment] - not on every platform
# without it Windows translates line endings and stops reading at Ctrl-Z
BINARY: Final[int] = getattr(os, "O_BINARY", 0)  # ty: ignore[unsound-assignment] - not on every platform
# platforms disagree on which error a refused symlink produces
NO_FOLLOW_ERRORS: Final[frozenset[int]] = frozenset((ELOOP, EMLINK))
# flags for stepping into a single path component - the component has to be a
# directory and must not be a link, so a planted link is refused instead of
# silently redirecting everything below it
DIRECTORY_FLAGS: Final[int] = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | NO_FOLLOW | BINARY  # ty: ignore[unsound-assignment] - not on every platform
# opening relative to a directory descriptor is POSIX only - without it each
# path can only be resolved in full, leaving the ancestors up to the platform
DIRECTORY_HANDLES: Final[bool] = (
    NO_FOLLOW != 0 and os.open in os.supports_dir_fd and os.mkdir in os.supports_dir_fd
)
# a file is opened for reading and writing, never through a link - a link planted at
# the target would otherwise redirect both to a file chosen by whoever created it
FILE_FLAGS: Final[int] = os.O_RDWR | NO_FOLLOW | BINARY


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


def relative_parts(
    name: str,
    /,
) -> tuple[str, ...]:
    # Split on every separator of the platform, never normalized - one name names one
    # entry, whichever way it is opened.
    parts: tuple[str, ...] = tuple(
        # a platform may have no alternative separator - replacing the main one with itself
        # changes nothing
        name.replace(os.altsep or os.sep, os.sep).split(os.sep)
    )
    # Containment - the name must stay within the directory it is resolved in. A drive
    # or a root (absolute, drive relative "C:x", rooted "\\x", UNC) ignores that
    # directory - in the whole name, and in any component, where joining it with the
    # path of the directory would restart the path there ("x/C:y" on Windows).
    for checked in (name, *parts):
        drive, root, _ = os.path.splitroot(checked)
        if drive or root:
            raise FileException(
                f"Invalid entry name, expected a relative path within the directory: {name!r}"
            )

    # Containment, and no normalization - ".." leaves the directory, joining drops an
    # empty or "." component, and Win32 trims trailing dots and spaces (".. " is ".."),
    # so a component made of dots and spaces alone is refused
    if any(not part.strip(". ") for part in parts):
        raise FileException(
            "Invalid entry name, expected a relative path within the directory"
            f" with no empty or dot-only component: {name!r}"
        )

    return parts


@contextmanager
def open_failures(
    path: Path,
    /,
    *,
    create: bool,
) -> Generator[None]:
    # the one translation of a failed open of a file, wherever it is opened from
    try:
        yield

    except OSError as exc:
        if exc.errno == ENOENT and not create:
            raise FileException(f"File does not exist: {path}") from exc

        raise FileException(f"Failed to open file: {path}") from exc

    except ValueError as exc:  # refused by the platform - an embedded NUL, unencodable
        raise FileException(f"Invalid file path: {str(path)!r}") from exc


def regular_file(
    file_handle: int,
    /,
    *,
    path: Path,
) -> int:
    # O_NOFOLLOW refuses a link and nothing else - a fifo or a device planted at the
    # target would still be opened, and read unbounded. Closed when refused
    try:
        if not S_ISREG(os.fstat(file_handle).st_mode):
            raise FileException(f"Not a regular file: {path}")

    except BaseException:
        os.close(file_handle)
        raise

    return file_handle


def open_file(
    directory_handle: int,
    parts: tuple[str, ...],
    /,
    *,
    directory: Path,
    path: Path,
    create: bool,
    mode: int,
    directory_mode: int,
) -> int:
    # Opens the file the parts lead to from a directory held open, which stays the
    # caller's - each component is opened relative to the previous one and refused
    # when it turns out to be a link, so the file is reached without traversing a
    # single link, and the path of the directory is never looked up again. The
    # paths only name what failed.
    with open_failures(path, create=create):
        walked: int | None = None  # every handle of the walk but the caller's
        try:
            for index, part in enumerate(parts[:-1]):
                entered: int = _open_subdirectory(
                    part,
                    path=directory.joinpath(*parts[: index + 1]),
                    directory_handle=directory_handle if walked is None else walked,
                    create=create,
                    mode=directory_mode,
                )
                if walked is not None:
                    os.close(walked)

                walked = entered

            file_handle: int = _open_entry(
                parts[-1],
                directory_handle if walked is None else walked,
                path=path,
                create=create,
                mode=mode,
            )

        finally:
            if walked is not None:
                os.close(walked)

        return regular_file(file_handle, path=path)


def _open_entry(
    name: str,
    directory_handle: int,
    /,
    *,
    path: Path,
    create: bool,
    mode: int,
) -> int:
    try:
        if not create:
            return os.open(name, FILE_FLAGS, dir_fd=directory_handle)

        # an existing file is opened as it is - only an entry created here has
        # to be made durable, so the directory is not synced on every open
        try:
            return os.open(name, FILE_FLAGS, mode, dir_fd=directory_handle)

        except FileNotFoundError:
            pass  # a link pointing nowhere fails differently, and is refused

        try:
            file_handle: int = os.open(
                name,
                FILE_FLAGS | os.O_CREAT | os.O_EXCL,
                mode,
                dir_fd=directory_handle,
            )

        except FileExistsError:
            # created concurrently, or a link planted in the meantime - opening
            # it as an existing entry applies the very same checks
            return os.open(name, FILE_FLAGS, mode, dir_fd=directory_handle)

        try:
            # syncing the contents of a new file does not make the entry
            # pointing at it outlive a crash - the directory holds that
            os.fsync(directory_handle)

        except OSError:
            os.close(file_handle)
            raise

        return file_handle

    except OSError as exc:
        # classified through the directory held, not by the path, which may name
        # something else by now - the refusal already happened, this only explains it
        if exc.errno in NO_FOLLOW_ERRORS and _is_link(name, directory_handle=directory_handle):
            raise FileException(f"File is a symbolic link: {path}") from exc

        raise


def _open_subdirectory(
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
            and _is_link(
                name,
                directory_handle=directory_handle,
            )
        ):
            raise FileException(f"Directory is a symbolic link: {str(path)!r}") from exc

        raise


def _is_link(
    name: str,
    /,
    *,
    directory_handle: int,
) -> bool:
    try:
        return S_ISLNK(os.lstat(name, dir_fd=directory_handle).st_mode)

    except OSError:
        return False  # gone already - it can no longer be described


def close_abandoned(
    file_handle: int,
    /,
) -> None:
    try:
        os.close(file_handle)

    except OSError:
        pass  # abandoned already, there is nobody left to tell it failed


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
