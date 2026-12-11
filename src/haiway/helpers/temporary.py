import errno
import os
from asyncio import (
    AbstractEventLoop,
    CancelledError,
    Future,
    Lock,
    Task,
    create_task,
    get_running_loop,
    shield,
)
from collections.abc import Awaitable, Callable, Generator, Iterator, Mapping
from contextlib import AbstractAsyncContextManager, contextmanager, suppress
from contextvars import Context, copy_context
from functools import partial
from pathlib import Path
from stat import S_IMODE, S_ISDIR, S_ISLNK, S_ISREG
from tempfile import mkdtemp
from threading import Event
from threading import Lock as ThreadLock
from time import monotonic
from types import TracebackType
from typing import (
    Final,
    Literal,
    NamedTuple,
    NoReturn,
    Protocol,
    final,
    overload,
    runtime_checkable,
)

from haiway.attributes import State
from haiway.context import ctx
from haiway.helpers._directories import (
    BINARY,
    DIRECTORY_FLAGS,
    DIRECTORY_HANDLES,
    NO_FOLLOW,
    FileException,
    close_abandoned,
    create_directory,
    open_directory,
    open_file,
    relative_parts,
)
from haiway.helpers.files import FileAccess, FileAccessContext
from haiway.helpers.statemethods import statemethod
from haiway.utils.completion import completed, retrieved

__all__ = (
    "TemporaryAccessing",
    "TemporaryCopying",
    "TemporaryDirectory",
    "TemporaryWriting",
)

_CREATED_EVENT: Final[str] = "temporary_directory.created"
_REMOVED_EVENT: Final[str] = "temporary_directory.removed"
_REMOVAL_FAILED_EVENT: Final[str] = "temporary_directory.removal_failed"
_COPIED_ENTRIES_METRIC: Final[str] = "temporary_directory.copied_entries"
_COPY_DURATION_METRIC: Final[str] = "temporary_directory.copy.duration"
_WRITE_DURATION_METRIC: Final[str] = "temporary_directory.write.duration"
_ABANDONED_FAILED_EVENT: Final[str] = "temporary_directory.abandoned_operation_failed"
_OWNER_ONLY: Final[int] = 0o700
_COPY_CHUNK: Final[int] = 1024 * 1024
_CREATE_FLAGS: Final[int] = os.O_WRONLY | os.O_CREAT | os.O_EXCL | NO_FOLLOW | BINARY
# a fifo swapped in after it was described must not block the open, nor a terminal
# become the controlling one - either is refused afterwards
_READ_FLAGS: Final[int] = (
    os.O_RDONLY | NO_FOLLOW | BINARY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOCTTY", 0)
)
# Linux only - a handle naming an entry without opening it, usable without any
# permission on the entry itself, and the folder resolving such handles to it
_PATH_ONLY: Final[int | None] = getattr(os, "O_PATH", None)
_DESCRIPTORS: Final[str] = "/proc/self/fd"
_COPY_FILE_RANGE: Final[Callable[[int, int, int], int] | None] = getattr(
    os, "copy_file_range", None
)


class _Stopped(Exception):
    # an operation stopped before it finished - its caller is gone or the scope
    # exited. Neither an OSError nor a FileException, so that no handler translating
    # those takes it for a failure
    pass


@runtime_checkable
class TemporaryWriting(Protocol):
    """
    Protocol for writing a new file into a temporary directory.

    Implementations create the file exclusively, together with any missing
    folders on the way to it, and return its absolute path. The name is relative
    to the directory and the mode is limited to the owner bits.

    Raises
    ------
    FileException
        If the name is invalid, the file already exists, the directory is closed
        or used from another event loop, or writing fails.
    """

    def __call__(
        self,
        name: str,
        content: str | bytes,
        /,
        *,
        mode: int,
    ) -> Awaitable[Path]: ...


@runtime_checkable
class TemporaryCopying(Protocol):
    """
    Protocol for copying a file or a directory tree into a temporary directory.

    Implementations create the destination exclusively, together with any
    missing folders on the way to it, and return its absolute path. When the
    name is None, the final component of the source names the copy.

    Raises
    ------
    FileException
        If the name is invalid or exists, the source or anything inside it is
        refused, the directory is closed or used from another event loop, or
        copying fails.
    """

    def __call__(
        self,
        source: Path | str,
        name: str | None,
        /,
    ) -> Awaitable[Path]: ...


@runtime_checkable
class TemporaryAccessing(Protocol):
    """
    Protocol for opening a file in a temporary directory for reading and writing.

    Implementations return a ``FileAccess`` context which opens the file when it is
    entered. The name is relative to the directory and must never lead out of it,
    the file is never reached through a symbolic link, and a file or folders
    created on the way to it are limited to the owner bits.

    Raises
    ------
    FileException
        If the name is invalid or the directory is closed, when called. When the
        returned context is entered, if the directory is closed or used from
        another event loop, the file does not exist and is not created, a symbolic
        link is met, the file is not a regular one, or opening fails.
    """

    # the name is keyword only, so that an opener of paths - `FileAccessing`, whose
    # path is positional - is not mistaken for one: it would open the name relative
    # to the working directory instead of the temporary directory
    def __call__(
        self,
        *,
        name: str,
        create: bool,
        exclusive: bool,
        mode: int,
    ) -> FileAccess: ...


def _error_type(
    failure: BaseException,
    /,
) -> str:
    # the error a FileException translated, which tells more than the translation
    return type(failure.__cause__ or failure).__qualname__


def _write_all(
    file_handle: int,
    content: bytes | memoryview,
    /,
) -> None:
    remaining: memoryview = memoryview(content)
    while remaining:
        remaining = remaining[os.write(file_handle, remaining) :]


def _made_accessible(
    name: str,
    directory_handle: int,
    /,
) -> bool:
    # Made accessible by name, without following a link which may have taken its
    # place. Where the platform or a sandbox refuses that, Linux reaches the very
    # entry through an O_PATH handle instead, which needs no permission on it.
    try:
        os.chmod(name, _OWNER_ONLY, dir_fd=directory_handle, follow_symlinks=False)
        return True

    # NotImplementedError where the platform lacks fchmodat, ValueError where it refuses
    # not following a link (EOPNOTSUPP for a link on Linux) - both raised by os.chmod
    except NotImplementedError, ValueError, OSError:
        # silent wrong behavior - without O_PATH the open below would be a plain
        # one, blocking on a fifo swapped in meanwhile
        if _PATH_ONLY is None:
            return False

    try:
        handle: int = os.open(name, _PATH_ONLY | NO_FOLLOW, dir_fd=directory_handle)

    except OSError:
        return False

    try:
        # symlink safety - O_PATH with O_NOFOLLOW opens a link as itself, and the
        # chmod through its handle would reach the target
        if not S_ISDIR(os.fstat(handle).st_mode):
            return False

        os.chmod(f"{_DESCRIPTORS}/{handle}", _OWNER_ONLY)
        return True

    except OSError:
        return False

    finally:
        os.close(handle)


def _granted_to_owner(
    handle: int,
    /,
) -> None:
    # a folder left without permissions by a tool cannot be emptied otherwise. Silent
    # wrong behavior - changed only when lacking, since changing a folder owned by
    # another user fails even where its mode already suffices
    mode: int = S_IMODE(os.fstat(handle).st_mode)
    if mode & _OWNER_ONLY != _OWNER_ONLY:
        os.fchmod(handle, mode | _OWNER_ONLY)


def _open_accessible(
    name: str,
    directory_handle: int,
    /,
) -> int:
    try:
        handle: int = os.open(name, DIRECTORY_FLAGS, dir_fd=directory_handle)

    except PermissionError as denied:
        # left without permissions by a tool
        if not _made_accessible(name, directory_handle):
            raise denied from None

        handle = os.open(name, DIRECTORY_FLAGS, dir_fd=directory_handle)

    try:
        _granted_to_owner(handle)

    except BaseException:
        os.close(handle)
        raise

    return handle


def _listed(
    handle: int,
    /,
    *owned: int,
) -> Iterator[os.DirEntry[str]]:
    # Read up front, so that a scan holds no descriptor while a walk descends - a
    # level costs only the handles of its folders. Those owned are closed on failure.
    try:
        with os.scandir(handle) as entries:
            return iter(tuple(entries))

    except BaseException:
        for descriptor in owned:
            os.close(descriptor)

        raise


@final
class _Level(NamedTuple):
    name: str  # of the folder entered, in its parent
    parent: os.stat_result  # the identity of its parent, verified on the way back
    entries: Iterator[os.DirEntry[str]]  # of its parent, those not visited yet


def _parent(
    handle: int,
    identity: os.stat_result,
    /,
) -> int:
    parent: int = os.open("..", DIRECTORY_FLAGS, dir_fd=handle)
    try:
        # security - a folder moved meanwhile leads elsewhere, which is never entered
        if not os.path.samestat(os.fstat(parent), identity):
            raise FileException("Temporary directory folder was moved while being walked")

    except BaseException:
        os.close(parent)
        raise

    return parent


def _remove_contents(
    handle: int,
    /,
) -> None:
    # Removes everything inside the directory, which stays open, without following
    # links. It descends by opening a folder and closing its parent, and returns
    # through "..", verified to lead to the parent it left - two descriptors at most
    # besides the directory, whatever the depth.
    current: int = handle
    entries: Iterator[os.DirEntry[str]] = _listed(handle)
    levels: list[_Level] = []
    try:
        while True:
            for entry in entries:
                try:
                    # classified through the folder held now - unlink fails with EPERM
                    # for a folder on macOS, as for a refused permission. Not by the
                    # listing, which on a file system reporting no entry types looks
                    # it up through the descriptor it was read from, closed by now
                    if S_ISDIR(os.lstat(entry.name, dir_fd=current).st_mode):
                        identity: os.stat_result = os.fstat(current)
                        child: int = _open_accessible(entry.name, current)
                        listed: Iterator[os.DirEntry[str]] = _listed(child, child)
                        levels.append(_Level(entry.name, identity, entries))
                        if current != handle:
                            os.close(current)

                        current, entries = child, listed
                        break

                    os.unlink(entry.name, dir_fd=current)

                except FileNotFoundError:
                    pass

            else:
                if not levels:
                    return

                level: _Level = levels.pop()
                # the directory itself is held open all along
                parent: int = handle if not levels else _parent(current, level.parent)
                os.close(current)
                current, entries = parent, level.entries
                try:
                    os.rmdir(level.name, dir_fd=current)

                except FileNotFoundError:
                    pass

    finally:
        if current != handle:
            os.close(current)


def _remove_entry(
    name: str,
    directory_handle: int,
    /,
) -> None:
    try:
        # an empty folder needs no descriptor - a rollback may follow running out of them
        os.rmdir(name, dir_fd=directory_handle)
        return

    except FileNotFoundError:
        return

    except NotADirectoryError:
        # anything but a folder - a link included, which rmdir never follows
        try:
            os.unlink(name, dir_fd=directory_handle)

        except FileNotFoundError:
            pass

        return

    except OSError:
        pass  # not empty, or not accessible - emptied first

    try:
        handle: int = _open_accessible(name, directory_handle)

    except FileNotFoundError:
        return

    try:
        _remove_contents(handle)

    finally:
        os.close(handle)

    try:
        os.rmdir(name, dir_fd=directory_handle)

    except FileNotFoundError:
        pass


def _rolled_back(
    root: int,
    handle: int,
    parts: tuple[str, ...],
    left: list[os.stat_result],
    made: list[int],
    /,
) -> int:
    # Climbs from the handle, removing each folder made on the way, and returns the
    # handle it ended at - owned while any of those left stays recorded.
    try:
        for index in reversed(made):
            while len(left) > index:
                parent: int = root if len(left) == 1 else _parent(handle, left[-1])
                os.close(handle)
                handle = parent
                left.pop()

            os.rmdir(parts[index], dir_fd=handle)

    except OSError, FileException:
        pass  # best effort - a folder which is not empty stays, with those above it

    return handle


@contextmanager
def _target(
    root: int,
    parts: tuple[str, ...],
    /,
    *,
    refusing: os.stat_result | None = None,
) -> Generator[int]:
    # Yields the folder the parts lead to, creating those missing. Its rollback removes
    # only the folders this call created, deepest first and each only while empty, so
    # that an entry anything else put into one meanwhile keeps it, together with those
    # on the way to it. It climbs back as the removal walk does, verified, and stops at
    # the first folder it cannot remove. The root is not owned, every other handle is.
    handle: int = root
    left: list[os.stat_result] = []  # the identity of each folder left on the way down
    made: list[int] = []  # the index of each part this call created
    try:
        for index, part in enumerate(parts):
            try:
                os.mkdir(part, _OWNER_ONLY, dir_fd=handle)
                made.append(index)

            except FileExistsError:
                pass  # not ours, even if it is the very same name

            identity: os.stat_result = os.fstat(handle)
            entered: int = open_directory(
                part,
                path=Path(*parts[: index + 1]),
                directory_handle=handle,
            )
            if left:
                os.close(handle)

            handle = entered
            left.append(identity)
            # silent wrong behavior - copying a tree into itself never ends
            if refusing is not None and os.path.samestat(os.fstat(handle), refusing):
                raise FileException("Source directory contains the copy destination")

        yield handle

    except BaseException:
        handle = _rolled_back(root, handle, parts, left, made)
        raise

    finally:
        if left:
            os.close(handle)


def _write_blocking(
    root: int,
    path: Path,
    name: str,
    content: str | bytes,
    /,
    *,
    mode: int,
) -> Path:
    data: bytes | None
    try:
        data = content.encode("utf-8") if isinstance(content, str) else content

    except UnicodeEncodeError:
        data = None  # raised outside of the handler - the error carries the content

    if data is None:
        raise FileException(f"Content is not text encodable as UTF-8: {name!r}")

    try:
        parts: tuple[str, ...] = relative_parts(name)
        with _target(root, parts[:-1]) as directory:
            file_handle: int = os.open(
                parts[-1], _CREATE_FLAGS, mode & _OWNER_ONLY, dir_fd=directory
            )
            try:
                try:
                    _write_all(file_handle, data)

                finally:
                    # its failure may be the first report of a failed write - deferred
                    # by a network file system, or by a full disk or quota
                    os.close(file_handle)

            except BaseException:
                with suppress(OSError):  # created by this very call
                    os.unlink(parts[-1], dir_fd=directory)

                raise

        return path.joinpath(*parts)

    except FileExistsError as exc:
        raise FileException(f"Temporary directory entry already exists: {name!r}") from exc

    except OSError as exc:
        raise FileException(f"Failed to write temporary directory entry: {name!r}") from exc

    except ValueError as exc:  # refused by the platform, an embedded NUL included
        raise FileException(f"Invalid temporary directory entry name: {name!r}") from exc


def _copy_contents(
    source: int,
    target: int,
    buffer: bytearray,
    stop: Event,
    /,
) -> None:
    # stopped between chunks, the file removed by its caller
    if _COPY_FILE_RANGE is not None:
        copied: bool = False
        try:
            while _COPY_FILE_RANGE(source, target, _COPY_CHUNK):
                copied = True
                if stop.is_set():
                    raise _Stopped

        except OSError as exc:
            # a full disk or quota fails reading and writing the same way
            if copied or exc.errno in (errno.ENOSPC, errno.EDQUOT):
                raise

            # refused before the first byte, by the file systems or a sandbox - read
            # and written instead, as shutil does

        else:
            if copied:
                return

            # nothing at all - files reporting no size, as in procfs, are read instead

    while read := os.readinto(source, buffer):
        if stop.is_set():
            raise _Stopped

        _write_all(target, memoryview(buffer)[:read])


def _copy_file(
    source: int,
    target_name: str,
    target_handle: int,
    buffer: bytearray,
    stop: Event,
    /,
    *,
    shown: str,
) -> None:
    # silent wrong behavior - O_NOFOLLOW refuses a link and nothing else, so a fifo or
    # a device swapped in after the source was classified is refused here
    info: os.stat_result = os.fstat(source)
    if not S_ISREG(info.st_mode):
        raise FileException(f"Not a regular file: {shown!r}")

    target: int = os.open(
        target_name,
        _CREATE_FLAGS,
        S_IMODE(info.st_mode) & _OWNER_ONLY,
        dir_fd=target_handle,
    )
    try:
        try:
            _copy_contents(source, target, buffer, stop)

        finally:
            os.close(target)  # its failure may be the first report of a failed write

    except BaseException:
        with suppress(OSError):  # created by this very call
            os.unlink(target_name, dir_fd=target_handle)

        raise


def _refused(
    mode: int,
    shown: str,
    /,
) -> NoReturn:
    # nothing but a file or a folder is copied
    if S_ISLNK(mode):
        raise FileException(f"Symbolic link refused: {shown!r}")

    raise FileException(f"Neither a file nor a directory, refused: {shown!r}")


@final
class _CopiedLevel(NamedTuple):
    source: int
    target: int
    entries: Iterator[os.DirEntry[str]]
    shown: str


def _copy_tree(
    source: int,
    target: int,
    buffer: bytearray,
    stop: Event,
    /,
    *,
    shown: str,
) -> int:
    # Iterates holding two descriptors per level - the depth is bounded by the
    # descriptor limit alone. The handles of the levels below the top are owned.
    count: int = 0
    top: _CopiedLevel = _CopiedLevel(source, target, _listed(source), shown)
    levels: list[_CopiedLevel] = []
    try:
        while True:
            level: _CopiedLevel = levels[-1] if levels else top
            for entry in level.entries:
                # stopped between entries, the copy removed whole by its caller
                if stop.is_set():
                    raise _Stopped

                entry_shown: str = f"{level.shown}/{entry.name}"
                # classification from the listing, so that nothing but a file or a folder
                # is opened - silent wrong behavior otherwise, since opening a device or a
                # fifo has effects of its own (a driver's open, a waiting writer released)
                if entry.is_dir(follow_symlinks=False):
                    os.mkdir(entry.name, _OWNER_ONLY, dir_fd=level.target)
                    child_source: int = open_directory(
                        entry.name,
                        path=Path(entry_shown),
                        directory_handle=level.source,
                    )
                    try:
                        child_target: int = os.open(
                            entry.name, DIRECTORY_FLAGS, dir_fd=level.target
                        )

                    except BaseException:
                        os.close(child_source)
                        raise

                    levels.append(
                        _CopiedLevel(
                            child_source,
                            child_target,
                            _listed(child_source, child_source, child_target),
                            entry_shown,
                        )
                    )
                    count += 1
                    break

                elif entry.is_file(follow_symlinks=False):
                    file_handle: int = os.open(entry.name, _READ_FLAGS, dir_fd=level.source)
                    try:
                        _copy_file(
                            file_handle,
                            entry.name,
                            level.target,
                            buffer,
                            stop,
                            shown=entry_shown,
                        )

                    finally:
                        os.close(file_handle)

                    count += 1

                else:
                    _refused(entry.stat(follow_symlinks=False).st_mode, entry_shown)

            else:
                if not levels:
                    return count

                levels.pop()
                os.close(level.source)
                os.close(level.target)

    finally:
        for level in levels:
            os.close(level.source)
            os.close(level.target)


def _contains(
    directory: os.stat_result,
    root: int,
    /,
) -> bool:
    # Walked up through "..", which needs no permission but search and holds no
    # descriptor - the directory is found wherever it is now, whatever its path.
    current: os.stat_result = os.fstat(root)
    up: str = ".."
    while not os.path.samestat(current, directory):
        parent: os.stat_result = os.stat(up, dir_fd=root)
        if os.path.samestat(parent, current):
            return False  # the root of the file system is its own parent

        current = parent
        up = f"{up}/.."

    return True


def _copy_directory(
    source: Path,
    root: int,
    parts: tuple[str, ...],
    buffer: bytearray,
    stop: Event,
    /,
    *,
    shown: str,
) -> int:
    source_handle: int = os.open(source, DIRECTORY_FLAGS)
    try:
        info: os.stat_result = os.fstat(source_handle)
        # silent wrong behavior - copying a tree into itself never ends
        if _contains(info, root):
            raise FileException("Source directory contains the temporary directory")

        with _target(root, parts[:-1], refusing=info) as directory:
            # an entry which is already there fails here - none of ours to remove
            os.mkdir(parts[-1], _OWNER_ONLY, dir_fd=directory)
            try:
                target: int = os.open(parts[-1], DIRECTORY_FLAGS, dir_fd=directory)
                try:
                    return 1 + _copy_tree(source_handle, target, buffer, stop, shown=shown)

                finally:
                    os.close(target)

            except BaseException:
                # the copy itself is the output of this call - removed whole, anything
                # put into it meanwhile included, when it fails or is stopped
                with suppress(OSError, FileException):
                    _remove_entry(parts[-1], directory)

                raise

    finally:
        os.close(source_handle)


def _copy_blocking(
    root: int,
    path: Path,
    source: Path | str,
    name: str | None,
    stop: Event,
    /,
) -> tuple[Path, int]:
    source_path: Path = Path(source)
    shown: str = str(source_path)
    entry_name: str = source_path.name if name is None else name
    try:
        parts: tuple[str, ...] = relative_parts(entry_name)
        buffer: bytearray = bytearray(_COPY_CHUNK)
        # Classified without following it, so that nothing but a file or a folder is
        # opened - silent wrong behavior otherwise, since opening a device or a fifo has
        # effects of its own (a driver's open, a waiting writer released). Opened without
        # following it as well, so that a link swapped in is refused - links on the way
        # to it are the caller's business.
        kind: int = os.lstat(source_path).st_mode
        if S_ISDIR(kind):
            count: int = _copy_directory(source_path, root, parts, buffer, stop, shown=shown)

        elif S_ISREG(kind):
            file_handle: int = os.open(source_path, _READ_FLAGS)
            try:
                with _target(root, parts[:-1]) as directory:
                    _copy_file(file_handle, parts[-1], directory, buffer, stop, shown=shown)

            finally:
                os.close(file_handle)

            count = 1

        else:
            _refused(kind, shown)

        return path.joinpath(*parts), count

    except FileExistsError as exc:
        raise FileException(f"Temporary directory entry already exists: {entry_name!r}") from exc

    except OSError as exc:
        raise FileException(f"Failed to copy {shown!r} into the temporary directory") from exc

    except ValueError as exc:  # refused by the platform, an embedded NUL included
        raise FileException(f"Invalid copy source or name: {shown!r}, {name!r}") from exc


async def _executed[Result](
    work: Callable[[], Result],
    /,
) -> tuple[Future[Result] | FileException, CancelledError | None]:
    # The work done in the default executor, its result or failure read from the
    # future - or a FileException when the executor cannot take it or drops it, in
    # which case it is not waited for, though an executor which queued it before failing
    # may run it later or already be starting it - with a cancellation of the waiter to
    # deliver once the caller is done
    loop: AbstractEventLoop = get_running_loop()
    try:
        # as `asynchronous` does it - neither the work nor a thread started for it
        # inherits the context of the caller
        submitted: Future[Result] = Context().run(
            lambda: loop.run_in_executor(None, partial(Context().run, work))
        )

    except RuntimeError as exc:  # shut down already, or the loop closing
        # its traceback holds this frame - kept by a local, as the cause of an error made
        # here, it would keep itself
        return _unavailable(exc), None

    # Work in a thread cannot be stopped once started - it is waited for through any
    # cancellation of the waiter. KeyboardInterrupt, SystemExit and GeneratorExit end
    # the wait at once - the work owns the descriptors it uses, so nothing it works
    # with is closed under it.
    cancellation: CancelledError | None = await completed(submitted)
    # cancelled by the executor shutting down, before it started
    if submitted.cancelled():
        return _unavailable(None), cancellation

    return submitted, cancellation


def _unavailable(
    cause: RuntimeError | None,
    /,
) -> FileException:
    unavailable: FileException = FileException(
        "Temporary directory work could not run, the default executor is unavailable"
    )
    unavailable.__cause__ = cause
    return unavailable


def _claimed[Result](
    work: Callable[[int], Result],
    handle: int,
    claim: ThreadLock,
    /,
) -> Result:
    # The handle is handed over through the claim - taken by whichever side acquires it
    # first, and closed by that side alone. Given up by the caller first, the number may
    # name another descriptor by now, so nothing is done with it - and nobody reads the
    # failure, the caller having concluded the work never ran.
    if not claim.acquire(blocking=False):
        raise FileException("Temporary directory work started after it was given up")

    try:
        return work(handle)

    finally:
        os.close(handle)


async def _finished[Result](
    work: Callable[[int], Result],
    root: int,
    /,
    *,
    abandoning: Callable[[Result], None],
) -> Result:
    # The work gets a duplicate of the directory handle and closes it itself, so that
    # a thread outliving its waiter never works through a number closed meanwhile. A
    # result made after its waiter got cancelled is handed to `abandoning`, since
    # nobody takes it any more.
    try:
        handle: int = os.dup(root)

    except OSError as exc:
        raise FileException("Failed to start temporary directory operation") from exc

    claim: ThreadLock = ThreadLock()
    done, cancellation = await _executed(partial(_claimed, work, handle, claim))
    try:
        if isinstance(done, FileException):
            # not waited for, so given up - closed here unless the work took it already
            if claim.acquire(blocking=False):
                os.close(handle)

            raise cancellation or done

        if cancellation is not None:
            # retrieved, a failure as well - nobody else reads it
            if done.exception() is None:
                abandoning(done.result())

            raise cancellation

        return done.result()

    finally:
        # what is raised holds this frame through its traceback - kept by a local, it
        # would keep itself
        del done, cancellation


async def _timed[Result](
    metric: str,
    operation: Awaitable[Result],
    /,
) -> Result:
    started: float = monotonic()
    failure: BaseException | None = None
    try:
        return await operation

    except BaseException as exc:
        failure = exc
        raise

    finally:
        # a stop is no failure, and no operation run through - unrecorded, as a stop
        # of an operation still queued
        if not isinstance(failure, _Stopped):
            ctx.record_debug(
                metric=metric,
                value=monotonic() - started,
                unit="s",
                kind="histogram",
                attributes={} if failure is None else {"error.type": _error_type(failure)},
            )

        # its traceback holds this frame - kept by a local, it would keep itself
        del failure


async def _copied(
    root: int,
    path: Path,
    source: Path | str,
    name: str | None,
    stop: Event,
    abandoning: Callable[[Path], None],
    /,
) -> Path:
    copied, count = await _timed(
        _COPY_DURATION_METRIC,
        _finished(
            lambda handle: _copy_blocking(handle, path, source, name, stop),
            root,
            abandoning=lambda abandoned: abandoning(abandoned[0]),
        ),
    )
    ctx.record_debug(metric=_COPIED_ENTRIES_METRIC, value=count, unit="{entry}", kind="counter")
    return copied


def _remove_blocking(
    path: Path,
    handle: int,
    /,
) -> None:
    try:
        # the contents through the handle held since its creation, so that they are
        # its own wherever the directory is now
        _granted_to_owner(handle)
        _remove_contents(handle)
        try:
            named: os.stat_result = os.lstat(path)

        except FileNotFoundError:
            # gone from its name - removed by the body, or moved away, in which case
            # it stays where it is now, emptied, and counts as removed all the same
            return

        # security - whatever was put in its place under its name is not ours to remove
        if not os.path.samestat(named, os.fstat(handle)):
            raise FileException(
                f"Temporary directory was replaced, nothing removed under its name: {str(path)!r}"
            )

        # rmdir does not follow a link in the last component, and needs no permission
        # on the parent but what removing from it takes
        os.rmdir(path)

    except OSError as exc:
        raise FileException(f"Failed to remove temporary directory: {str(path)!r}") from exc


def _create_blocking(
    prefix: str,
    parent: Path | None,
    /,
) -> tuple[Path, int]:
    try:
        # the working directory at creation when no parent is given
        directory: Path = Path.cwd() if parent is None else parent.absolute()
        if parent is not None:
            create_directory(directory, mode=_OWNER_ONLY)

    except OSError as exc:
        raise FileException("Failed to create temporary directory") from exc

    except ValueError as exc:  # refused by the platform, an embedded NUL included
        raise FileException(f"Invalid temporary directory parent: {str(parent)!r}") from exc

    try:
        created: str = mkdtemp(prefix=prefix, dir=directory)

    except OSError as exc:
        raise FileException("Failed to create temporary directory") from exc

    except ValueError as exc:  # refused by the platform, an embedded NUL included
        raise FileException(f"Invalid temporary directory prefix: {prefix!r}") from exc

    try:
        # resolved, so that the directory is reached without a link on the way, and
        # held open from here on - its name is looked up again only to remove it, so
        # moved away by the body it is only emptied where it is then
        path: Path = Path(created).resolve()
        return path, os.open(path, DIRECTORY_FLAGS)

    except OSError as exc:
        try:
            os.rmdir(created)

        except OSError:
            pass  # named by the error instead

        raise FileException(f"Failed to open the created temporary directory: {created!r}") from exc


async def _removed(
    path: Path,
    handle: int,
    running: tuple[Task[object], ...],
    /,
) -> None:
    # Operations not finished yet, stopped already, are waited for first - and with
    # them their threads, so that nothing works in the directory while it is removed.
    # Each waits for its own executor work the same way in turn - a loop shutting down
    # cancels every task, and one not waiting through that would let a thread outlive
    # the wait. Their outcomes are retrieved by their own callbacks.
    # The handle is handed over to the removal, closed here only when it did not take it.
    cancellation: CancelledError | None = None
    for operation in running:
        settled: CancelledError | None = await completed(operation)
        cancellation = cancellation or settled

    claim: ThreadLock = ThreadLock()
    removal, settled = await _executed(
        partial(_claimed, partial(_remove_blocking, path), handle, claim)
    )
    cancellation = cancellation or settled
    failure: BaseException | None
    if isinstance(removal, FileException):
        # not waited for, so given up - closed here unless the removal took it already
        if claim.acquire(blocking=False):
            os.close(handle)

        failure = removal

    else:
        failure = removal.exception()

    if failure is None:
        ctx.record_debug(event=_REMOVED_EVENT, attributes={"path": str(path)})

    else:
        # never raised - it must not hide what the scope ended with. Without a scope
        # nothing records, so it is logged as well
        reason: str = _error_type(failure)
        ctx.log_error(
            "Failed to remove temporary directory %r (%s)", str(path), reason, exception=failure
        )
        ctx.record_error(
            event=_REMOVAL_FAILED_EVENT,
            attributes={"path": str(path), "error.type": reason},
        )

    if cancellation is not None:
        try:
            raise cancellation

        finally:
            # its traceback holds this frame - kept by a local, it would keep itself
            del cancellation, settled


@final
class _Idle(NamedTuple):
    prefix: str
    parent: Path | None
    content: tuple[tuple[str, str | bytes], ...]


@final
class _Entered(NamedTuple):
    path: Path
    handle: int  # the directory itself, closed once it is removed
    loop: AbstractEventLoop
    # of the scope which entered the directory, alive until its exit is done
    context: Context
    # operations not finished yet, abandoned ones included, each with its stop
    running: dict[Task[object], Event]
    serializing: Lock


def _kept(
    result: object,
    /,
) -> None:
    pass  # an entry made in the directory stays, removed with it


def _report_abandoned[Result](
    abandoning: Callable[[Result], None],
    running: Task[Result],
    /,
) -> None:
    # its caller is gone - a result it made is handed to `abandoning`, a failure is
    # recorded instead, and logged since nothing records without a scope, both only
    # by its type so that no name or content leaks
    if running.cancelled():
        return  # a result made meanwhile was handed to `abandoning` by `_finished`

    failure: BaseException | None = running.exception()
    if failure is None:
        abandoning(running.result())
        return

    # stopped as its caller abandoned it, or as the scope exited - not a failure
    if isinstance(failure, _Stopped):
        return

    reason: str = _error_type(failure)
    ctx.log_warning("Abandoned temporary directory operation failed (%s)", reason)
    ctx.record_warning(event=_ABANDONED_FAILED_EVENT, attributes={"error.type": reason})


type _ScopeState = _Idle | Literal["creating", "exited"] | _Entered


@final
class _TemporaryDirectoryScope:
    # Single use, bound to the event loop which entered it - the tasks of its
    # operations belong to that loop. An operation is stopped once its caller abandons
    # it, and every one not finished yet once the scope exits - a queued one never
    # starts, a running copy stops at the next file or chunk and rolls back. The
    # thread of the one running is waited for before the directory is removed.
    __slots__ = ("_state",)

    def __init__(
        self,
        idle: _Idle,
    ) -> None:
        self._state: _ScopeState = idle

    async def __aenter__(self) -> TemporaryDirectory:
        idle: _ScopeState = self._state
        # type narrowing, and single use - a second entry would leave the first
        # directory behind
        if not isinstance(idle, _Idle):
            raise FileException("Temporary directory scope can be entered only once")

        # claimed before anything else, so that an entry meanwhile is refused
        self._state = "creating"
        creation, cancellation = await _executed(
            partial(_create_blocking, idle.prefix, idle.parent)
        )
        self._state = "exited"  # unless entered right below
        try:
            if isinstance(creation, FileException):
                raise cancellation or creation

            if cancellation is not None and creation.exception() is not None:
                raise cancellation

            path, handle = creation.result()  # raises the failure of the creation
            if cancellation is not None:
                # made after nobody waited for it any more - undone, not left behind
                await _removed(path, handle, ())
                raise cancellation

        finally:
            # what is raised holds this frame through its traceback - kept by a local, it
            # would keep itself
            del creation, cancellation

        self._state = _Entered(path, handle, get_running_loop(), copy_context(), {}, Lock())
        ctx.record_debug(event=_CREATED_EVENT, attributes={"path": str(path)})

        async def write(
            name: str,
            content: str | bytes,
            /,
            *,
            mode: int,
        ) -> Path:
            return await self._operation(
                lambda root, path, stop, abandoning: _timed(
                    _WRITE_DURATION_METRIC,
                    _finished(
                        lambda handle: _write_blocking(handle, path, name, content, mode=mode),
                        root,
                        abandoning=abandoning,
                    ),
                ),
                abandoning=_kept,
            )

        async def copy(
            source: Path | str,
            name: str | None,
            /,
        ) -> Path:
            return await self._operation(
                lambda root, path, stop, abandoning: _copied(
                    root, path, source, name, stop, abandoning
                ),
                abandoning=_kept,
            )

        directory = TemporaryDirectory(path, writing=write, copying=copy, accessing=self._access)
        try:
            for name, content in idle.content:
                await directory.write(name, content)

        except BaseException:
            await self.__aexit__(None, None, None)
            raise

        return directory

    def _access(
        self,
        *,
        name: str,
        create: bool,
        exclusive: bool,
        mode: int,
    ) -> FileAccess:
        state: _ScopeState = self._state
        # security - once exited, the number of the closed handle may name another
        # descriptor. Checked again on entering, the scope may exit meanwhile
        if not isinstance(state, _Entered):
            raise FileException("Temporary directory is closed")

        parts: tuple[str, ...] = relative_parts(name)
        file_path: Path = state.path.joinpath(*parts)
        # Opened as any other operation - serialized with them, refused once the
        # scope exits, waited for before removal. Its walk gets a duplicate of the
        # directory handle of its own, so that a thread outliving its waiter never
        # works through a number closed and reused meanwhile. The file descriptor
        # does not depend on the directory once open - an access left open past
        # the exit keeps working on its file. Waiting for the lock of an exclusive
        # access follows in the context, outside of the serialization.
        # Unlike `write` and `copy`, the folders created on the way are never rolled
        # back: they are owner-only folders inside the private directory, removed with
        # it when the scope exits. The walk is the one of `Files.access`, which keeps
        # what it created, and once the opening returns the serialization is released -
        # a failure after it, such as of the lock wait, could otherwise remove folders
        # which operations run meanwhile have put entries into.
        return FileAccessContext(
            file_path,
            lambda: self._operation(
                lambda root, directory, stop, abandoning: _finished(
                    lambda handle: open_file(
                        handle,
                        parts,
                        directory=directory,
                        path=file_path,
                        create=create,
                        # as written - the file limited to the owner bits, and every
                        # folder made on the way to it owner-only
                        mode=mode & _OWNER_ONLY,
                        directory_mode=_OWNER_ONLY,
                    ),
                    root,
                    abandoning=abandoning,
                ),
                abandoning=close_abandoned,
            ),
            exclusive=exclusive,
        )

    async def _operation[Result](
        self,
        operation: Callable[[int, Path, Event, Callable[[Result], None]], Awaitable[Result]],
        /,
        *,
        abandoning: Callable[[Result], None],
    ) -> Result:
        # `abandoning` takes a result nobody waits for any more - handed to the operation
        # as well, for a result its executor work makes after the operation got cancelled
        state: _ScopeState = self._state
        # security - once exited, the number of the closed handle may name another
        # descriptor. Silent wrong behavior - an operation started from another loop
        # escapes the wait before removal, nothing else refuses it
        if not isinstance(state, _Entered) or state.loop is not get_running_loop():
            raise FileException("Temporary directory is closed or used from a different event loop")

        # set from the loop, read from the thread of the operation as well
        stop: Event = Event()

        async def execute() -> Result:
            async with state.serializing:
                # never started once stopped while queued
                if stop.is_set():
                    raise _Stopped

                # made only here, so that nothing is left unawaited if it never starts
                return await operation(state.handle, state.path, stop, abandoning)

        running: Task[Result] = create_task(execute())
        state.running[running] = stop
        running.add_done_callback(state.running.pop)
        running.add_done_callback(retrieved)
        try:
            return await shield(running)

        except _Stopped:
            # only the scope exiting stops an operation whose caller still waits
            raise FileException(
                "Temporary directory closed before the operation finished"
            ) from None

        except CancelledError:
            # its caller is gone - stopped, since nobody takes its result any more. A
            # result it got already is handed to `abandoning`. A failure of its own is
            # reported in the scope which entered the directory, which its exit keeps
            # alive until the operation is done, since the scope of the caller may end
            # before
            stop.set()
            if running.done():  # finished as its caller got cancelled, unretrieved
                state.context.run(_report_abandoned, abandoning, running)

            else:
                running.add_done_callback(
                    lambda done: _report_abandoned(abandoning, done),
                    context=state.context,
                )

            raise

        finally:
            # holds what it raised through this frame - kept by a local, it would keep itself
            del running

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        state: _ScopeState = self._state
        # security - exiting again would close the number of the handle once more,
        # which may name another descriptor by then
        if not isinstance(state, _Entered):
            raise FileException("Temporary directory scope is not entered, or exited already")

        # silent wrong behavior - the operations would be waited for from a loop
        # which does not run them
        if state.loop is not get_running_loop():
            raise FileException(
                f"Temporary directory used from a different event loop: {str(state.path)!r}"
            )

        self._state = "exited"  # no new operation can start from here on
        for stop in state.running.values():
            stop.set()

        await _removed(state.path, state.handle, tuple(state.running))


@final
class TemporaryDirectory(State):
    """
    Private temporary directory bound to a scope.

    POSIX only - ``prepared`` raises ``FileException`` on platforms without
    descriptor-relative, no-follow opening, such as Windows.

    The directory is created owner-only (``0o700``), in the current working
    directory unless a parent is given, and is held open by descriptor until it
    is removed. Entries are named relative to it, by names whose components are
    never empty or made of dots and spaces alone. ``write`` and ``copy`` create
    their entries exclusively, ``access`` opens an existing file or creates it.
    Entries are never reached through a symbolic link: not the copy source itself,
    not entries in a copied tree, not anything created in the directory, not a
    file opened with ``access``, which is reached from the directory held. Links
    in the ancestors of a copy source, in the parent and in the working directory
    are followed, and the path of the directory is resolved. Operations run one at
    a time, including best-effort rollback on failure, so they cannot remove
    another call's output. A rollback removes the folders its call created only
    while they are empty, so an entry put into one meanwhile through the path
    keeps it.
    The directory and its contents are removed when the scope exits, including on
    error or cancellation. See ``prepared`` for the scope lifecycle.

    No size or depth limit applies to copies. Copy only trusted sources or bound
    them yourself - a huge or deep tree can exhaust disk space or descriptors.
    """

    @classmethod
    def prepared(
        cls,
        content: Mapping[str, str | bytes] | None = None,
        *,
        prefix: str = "",
        parent: Path | str | None = None,
    ) -> AbstractAsyncContextManager[TemporaryDirectory, None]:
        """
        Prepare a temporary directory scope.

        The directory is created when the scope is entered, in the current working
        directory read at that moment unless ``parent`` is given. The location must
        be writable. The system temporary directory is not used, and no operating
        system cleaner removes a directory left behind by a hard exit (SIGKILL,
        ``os._exit``, power loss), nor one left with its content because its
        removal could not run - the default executor unavailable by then (shut
        down). Neither ``parent`` nor the working directory should be writable by
        other users - the directory is held by descriptor and its removal refuses a
        directory substituted under its name, but its creation inside such a
        location is a window for them.

        Parameters
        ----------
        content : Mapping[str, str | bytes] | None, optional
            Files to write before entering the scope. The mapping is snapshotted
            when this method is called; names and contents follow ``write``.
        prefix : str, optional
            Prefix of the directory name, must not contain path separators.
        parent : Path | str | None, optional
            Directory to create it in, the working directory when None. Missing
            levels are created owner-only, existing ones are not modified.

        Returns
        -------
        AbstractAsyncContextManager[TemporaryDirectory, None]
            Single-use asynchronous context manager, also a ``Disposable``, yielding
            the directory on enter and removing it on exit. Its path is resolved, so
            it may differ from ``parent`` where that passes through a symbolic link.
            An operation whose caller stops waiting for it (cancellation, timeout)
            is stopped, and so is every operation not finished when the scope is
            left: a queued one never starts, a running copy stops before its next
            file or chunk and is rolled back, a running write completes - a caller
            still waiting for it gets its path, removed with the directory. The
            scope waits for the operation running in a thread at that moment
            before removing the directory, however long that call is blocked in
            the system (a stalled network file system). An operation stopped this
            way is not a failure and records no duration; a failure of an
            operation its caller stopped waiting for is logged and recorded in the
            scope which entered the directory, by its type only. Removal waits
            through cancellation and a failure of it is recorded with the path and
            the error type, never raised, so it cannot mask the exception of the
            body; its log includes the exception, which may name entries.

        Raises
        ------
        FileException
            At call time, if the platform lacks the descriptor based directory
            access it relies on (Windows) or the prefix contains a path separator.
            On entry, if the directory or a file of ``content`` cannot be created,
            including for a prefix or a parent the platform refuses, such as one
            containing NUL, or when the default executor is unavailable (shut
            down), or if the scope was entered already - it is single use. Errors
            raised from underlying failures carry them as ``__cause__``; text which
            cannot be encoded as UTF-8 deliberately carries none, so that the
            content is not reachable from the error.
        """
        # symlink safety - without O_NOFOLLOW every open would follow links silently;
        # a missing dir_fd the platform refuses itself, it is part of the same constant
        if not DIRECTORY_HANDLES:
            raise FileException("Temporary directories are not supported on this platform")

        # containment - mkdtemp joins the prefix to the parent, a separator leaves it
        if os.sep in prefix:
            raise FileException(f"Invalid temporary directory prefix: {prefix!r}")

        return _TemporaryDirectoryScope(
            _Idle(
                prefix,
                None if parent is None else Path(parent),
                () if content is None else tuple(content.items()),
            )
        )

    @overload
    @classmethod
    async def write(
        cls,
        name: str,
        content: str | bytes,
        /,
        *,
        mode: int = 0o600,
    ) -> Path: ...
    @overload
    async def write(
        self,
        name: str,
        content: str | bytes,
        /,
        *,
        mode: int = 0o600,
    ) -> Path: ...
    @statemethod
    async def write(
        self,
        name: str,
        content: str | bytes,
        /,
        *,
        mode: int = 0o600,
    ) -> Path:
        """
        Write a new file into the directory.

        The file is created exclusively and never through a symbolic link. When
        writing fails, the file this call created is removed, and the folders it
        created are removed while empty, on a best-effort basis. A write still
        queued when its caller stops waiting for it, or when the scope exits,
        never starts; one already running completes. Its duration is recorded,
        with the error type when it fails - never its name or content.

        Parameters
        ----------
        name : str
            Relative name of the file, split on ``/`` and never normalized - an
            empty component, or one made of dots and spaces alone (``"."``,
            ``".."``), is refused. Missing folders on the way are created owner-only.
        content : str | bytes
            Content of the file, text is encoded as UTF-8.
        mode : int, optional
            Permission bits of the file, masked to the owner bits (``0o700``) and
            narrowed by the process umask.

        Returns
        -------
        Path
            Absolute path of the written file.

        Raises
        ------
        FileException
            If the name is absolute or has an empty component or one made of dots
            and spaces alone, the system refuses it (NUL), the file already exists,
            a symbolic link is met on the way, the content is not encodable as
            UTF-8 (raised without a cause, so that the content is not reachable
            from the error), the scope is closed (also when it exits
            before the write ran) or the call is made from another event loop than
            the one which entered it, or writing fails.
        ContextMissing
            If called on the class outside of any context scope.
        ContextStateMissing
            If called on the class in a scope with no temporary directory.
        """
        return await self._writing(name, content, mode=mode)

    @overload
    @classmethod
    async def copy(
        cls,
        source: Path | str,
        /,
        *,
        name: str | None = None,
    ) -> Path: ...
    @overload
    async def copy(
        self,
        source: Path | str,
        /,
        *,
        name: str | None = None,
    ) -> Path: ...
    @statemethod
    async def copy(
        self,
        source: Path | str,
        /,
        *,
        name: str | None = None,
    ) -> Path:
        """
        Copy a file or a directory tree into the directory.

        Copied files keep their permission bits masked to the owner, directories
        are owner-only. The source is never modified. When the copy fails, the copy
        itself is removed on a best-effort basis - a copied tree whole, anything put
        into it meanwhile included - and the folders created on the way to it are
        removed while empty. The same happens when the copy is stopped: once its
        caller stops waiting for it, or the scope exits, a queued copy never starts
        and a running one stops before its next file or chunk. Copies are plain:
        hard-linked files become independent, and ownership, timestamps and
        extended attributes are not preserved.

        The source itself and every entry of a copied tree are never reached through
        a symbolic link; links among the ancestors of the source are followed. A
        directory containing the temporary directory is refused, so copying ``"."``
        with an explicit ``name`` works only while the working directory does not
        contain it. There is no limit of size or depth - copy trusted sources only.

        Parameters
        ----------
        source : Path | str
            A regular file or a directory, not a symbolic link. A tree may contain
            only regular files and directories - links, sockets, fifos and devices
            are refused.
        name : str | None, optional
            Relative name of the copy, the final component of ``source`` when None,
            split as ``write`` splits it. It must not exist yet. A source without a
            final component (``"/"``, ``"."``) needs a name, otherwise the copy
            fails - an empty name, or one made of dots and spaces alone, is refused.

        Returns
        -------
        Path
            Absolute path of the copy.

        Raises
        ------
        FileException
            If the name is invalid or exists, the source or anything inside it is
            refused, the source contains the temporary directory, the scope is
            closed (also when it exits before the copy finished) or the call is
            made from another event loop than the one which entered it, or copying
            fails.
        ContextMissing
            If called on the class outside of any context scope.
        ContextStateMissing
            If called on the class in a scope with no temporary directory.
        """
        return await self._copying(source, name)

    @overload
    @classmethod
    def access(  # pyright: ignore[reportInconsistentOverload]
        cls,
        name: str,
        *,
        create: bool = False,
        exclusive: bool = False,
        mode: int = 0o600,
    ) -> FileAccess: ...
    @overload
    def access(
        self,
        name: str,
        *,
        create: bool = False,
        exclusive: bool = False,
        mode: int = 0o600,
    ) -> FileAccess: ...
    @statemethod
    def access(
        self,
        name: str,
        *,
        create: bool = False,
        exclusive: bool = False,
        mode: int = 0o600,
    ) -> FileAccess:
        """
        Prepare access to a file in the directory for reading and writing.

        Entering the returned context opens the file and yields a ``File`` reading
        and writing it, as ``Files.access`` does. The file is reached from the
        directory held open, one component at a time, and never through a
        symbolic link - not the file itself, not a folder on the way to it - so it
        is opened inside the directory wherever it is now, even after it was moved
        away and something else was put under its path. Only a regular file is
        opened. Opening runs as any other operation of the directory: one at a
        time with writes and copies, never started when its caller stops waiting
        for it while queued or the scope exits first, and waited for before the
        directory is removed. Waiting for the lock of an exclusive access follows
        the opening, not holding up other operations.

        When the scope exits, an opening already running completes - its caller
        gets the ``File``, and the file is removed with the directory - while one
        still queued never starts and fails with ``FileException``. An opening
        whose caller is cancelled closes the descriptor it opens. An access still
        open when the scope exits keeps working on its open file - the scope does
        not wait for it, and the removal of the directory removes the file under
        it.

        Parameters
        ----------
        name : str
            Relative name of the file, split as ``write`` splits it - an empty
            component, or one made of dots and spaces alone, is refused.
        create : bool, optional
            If True, create the file and missing folders on the way to it. Folders
            created here are owner-only and stay when opening fails, until the
            directory is removed. If False, nothing is created and a missing file
            or folder fails the opening. Default is False
        exclusive : bool, optional
            If True, acquire an exclusive advisory ``flock`` for the duration of the
            context, waiting for a conflicting holder to release it. Default is False
        mode : int, optional
            Permission bits of a file created by this call, masked to the owner bits
            (``0o700``) and narrowed by the process umask. Ignored for a file which
            already exists. Default is ``0o600``

        Returns
        -------
        FileAccess
            A file access context manager providing the file through ``File``. Its
            path is the path of the directory joined with the name. It may be
            entered again once exited, each time opening the file anew.

        Raises
        ------
        FileException
            At call time, if the name is absolute or has an empty component or one
            made of dots and spaces alone, or the scope is closed. On entering, if the context is
            open already, the scope is closed (also when it exits before the
            opening ran) or it is entered from another event loop than the one
            which entered the scope, the default executor is unavailable (shut
            down), the file does not exist without ``create``, a symbolic link is
            met on the way, the file is not a regular one, the system refuses the
            name (NUL), opening fails, or acquiring the exclusive lock fails.
        ContextMissing
            If called on the class outside of any context scope.
        ContextStateMissing
            If called on the class in a scope with no temporary directory.
        """
        return self._accessing(
            name=name,
            create=create,
            exclusive=exclusive,
            mode=mode,
        )

    @property
    def path(self) -> Path:
        """
        Absolute, resolved path of the directory.
        """
        return self._path

    _path: Path
    _writing: TemporaryWriting
    _copying: TemporaryCopying
    _accessing: TemporaryAccessing

    def __init__(
        self,
        path: Path,
        writing: TemporaryWriting,
        copying: TemporaryCopying,
        accessing: TemporaryAccessing,
    ) -> None:
        super().__init__(
            _path=path,
            _writing=writing,
            _copying=copying,
            _accessing=accessing,
        )
