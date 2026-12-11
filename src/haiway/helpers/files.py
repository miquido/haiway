import os
import sys
from asyncio import (
    AbstractEventLoop,
    Future,
    Task,
    ensure_future,
    get_running_loop,
    shield,
    sleep,
    wait,
)
from collections.abc import Awaitable, Callable, Coroutine, MutableSequence, Sequence
from contextlib import suppress
from errno import ENOENT, ENOTDIR
from pathlib import Path
from types import TracebackType
from typing import Any, Final, Literal, Protocol, final, overload, runtime_checkable

from haiway.attributes import State
from haiway.helpers._directories import (
    DIRECTORY_FLAGS,
    DIRECTORY_HANDLES,
    FILE_FLAGS,
    NO_FOLLOW,
    NO_FOLLOW_ERRORS,
    FileException,
    close_abandoned,
    create_directory,
    open_failures,
    open_file,
    regular_file,
    relative_parts,
)
from haiway.helpers.asynchrony import asynchronous
from haiway.helpers.statemethods import statemethod
from haiway.utils.completion import retrieved

if sys.platform != "win32":
    from fcntl import LOCK_EX as _LOCK_EX
    from fcntl import LOCK_NB as _LOCK_NB
    from fcntl import LOCK_UN as _LOCK_UN
    from fcntl import flock

    LOCK_EX: Final[int] = _LOCK_EX
    LOCK_NB: Final[int] = _LOCK_NB
    LOCK_UN: Final[int] = _LOCK_UN

else:
    LOCK_EX: Final[int] = 0
    LOCK_NB: Final[int] = 0
    LOCK_UN: Final[int] = 0

    def flock(fd: int, operation: int, /) -> None:
        return None


_READ_CHUNK: Final[int] = 64 * 1024
# macOS rejects a pread of more than INT_MAX bytes, where os.read clamps the count
# itself - a larger file is read in more than one call instead
_READ_MAX: Final[int] = 2**31 - 1
# waiting for a file lock is polled from the event loop, backing off between the
# attempts - see `_lock_file_handle` for why it can't simply block
_LOCK_RETRY_MIN: Final[float] = 0.005
_LOCK_RETRY_MAX: Final[float] = 0.25


__all__ = (
    "Directory",
    "File",
    "FileAccess",
    "FileAccessing",
    "FileException",
    "FileReading",
    "FileWriting",
    "Files",
    "PathTraversing",
    "Paths",
)


@final
class Paths(State):
    """
    Traversed filesystem entries grouped by type.
    Attributes
    ----------
    files : Sequence[Path]
        Non-symlink file entries discovered during traversal.
    directories : Sequence[Path]
        Non-symlink directory entries discovered during traversal.
    """

    files: Sequence[Path]
    directories: Sequence[Path]


@runtime_checkable
class PathTraversing(Protocol):
    """
    Protocol for asynchronous directory traversal operations.
    Implementations list the entries of the requested root path - either its
    direct children or its whole subtree - grouped into files and directories.
    Symbolic links, and entries which are neither a regular file nor a
    directory, are expected to be left out.
    """

    def __call__(
        self,
        path: Path | str,
        recursive: bool,
    ) -> Awaitable[Paths]: ...


@runtime_checkable
class FileReading(Protocol):
    """
    Protocol for asynchronous file reading operations.
    Implementations read the bytes of the file starting at the offset `start`,
    at most `length` of them, or all of them up to the end of the file when
    `length` is None. A range reaching past the end of the file returns only the
    bytes the file has, none when it starts past the end. The file position is
    managed internally, so every read depends only on its own range.
    """

    async def __call__(
        self,
        *,
        start: int,
        length: int | None,
    ) -> bytes: ...


@runtime_checkable
class FileWriting(Protocol):
    """
    Protocol for asynchronous file writing operations.
    Implementations write the provided content to the file, completely
    replacing any existing content. The default implementation is bound to the
    event loop which opened the file and raises FileException when used from
    another one. Operations on one open file run one at a time, in the order they
    were started - also one whose caller stopped waiting for it. Writes become cross-context or
    cross-process safe only when Files.access(..., exclusive=True) acquires the
    file lock. The default implementation fsyncs after each in-place update, but
    it is not atomic across processes unless exclusive=True is used or the
    caller adopts an atomic temp-file rename pattern.
    """

    async def __call__(
        self,
        content: bytes,
    ) -> None: ...


@runtime_checkable
class FileAccess(Protocol):
    """
    Protocol for file context managers.
    Defines the interface for file context managers that handle the opening,
    access, and cleanup of file resources. Implementations ensure proper
    resource management and make file operations available through the File
    state class.
    The context manager pattern ensures that file handles are properly closed
    and locks are released even if exceptions occur during file operations.
    """

    @property
    def path(self) -> Path: ...
    async def __aenter__(self) -> File:
        """
        Enter the file context and return file operations.
        Returns
        -------
        File
            A File state instance configured for the opened file
        Raises
        ------
        FileException
            If the file cannot be opened
        """
        ...

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        """
        Exit the file context and clean up resources.
        Parameters
        ----------
        exc_type : type[BaseException] | None
            The exception type if an exception occurred
        exc_val : BaseException | None
            The exception value if an exception occurred
        exc_tb : TracebackType | None
            The exception traceback if an exception occurred
        """
        ...


@runtime_checkable
class FileAccessing(Protocol):
    """
    Protocol for file access implementations.
    Defines the interface for creating file context managers with specific
    access patterns. Implementations handle the details of file opening,
    locking, and resource management.
    """

    def __call__(
        self,
        path: Path | str,
        create: bool,
        exclusive: bool,
        mode: int,
    ) -> FileAccess: ...


@final
class File(State):
    """
    State container for file operations within a context scope.
    Provides access to file operations after a file has been opened using
    Files within a context scope. Follows Haiway's pattern of accessing
    functionality through class methods that retrieve state from the current context.
    The file operations are provided through the reading and writing protocol
    implementations, which are injected when the file is opened.
    """

    @overload
    @classmethod
    async def read(
        cls,
        *,
        start: int = 0,
        length: int | None = None,
    ) -> bytes: ...
    @overload
    async def read(
        self,
        *,
        start: int = 0,
        length: int | None = None,
    ) -> bytes: ...
    @statemethod
    async def read(
        self,
        *,
        start: int = 0,
        length: int | None = None,
    ) -> bytes:
        """
        Read the contents of the file, or a byte range of them.
        Parameters
        ----------
        start : int, optional
            Offset of the first byte to read. Default is 0, the beginning of
            the file
        length : int | None, optional
            The number of bytes to read, or None to read up to the end of the
            file. Default is None
        Returns
        -------
        bytes
            The bytes of the requested range - fewer than `length` when the
            file ends before the range does, and empty when `start` is at or
            past the end of the file
        Raises
        ------
        FileException
            If reading the file fails, including a range the platform rejects,
            such as a negative `start` or `length`
        ContextStateMissing
            If no file is currently open in the context
        """
        return await self._reading(
            start=start,
            length=length,
        )

    @overload
    @classmethod
    async def write(
        cls,
        content: bytes,
        /,
    ) -> None: ...
    @overload
    async def write(
        self,
        content: bytes,
        /,
    ) -> None: ...
    @statemethod
    async def write(
        self,
        content: bytes,
        /,
    ) -> None:
        """
        Write content to the file, replacing existing content.
        Parameters
        ----------
        content : bytes
            The bytes content to write to the file
        Raises
        ------
        FileException
            If writing the file fails
        ContextStateMissing
            If no file is currently open in the context
        """
        await self._writing(content)

    path: Path
    _reading: FileReading
    _writing: FileWriting

    def __init__(
        self,
        path: Path,
        reading: FileReading,
        writing: FileWriting,
    ) -> None:
        super().__init__(
            path=path,
            _reading=reading,
            _writing=writing,
        )


@asynchronous
def _open_file_handle(
    path: Path,
    *,
    create: bool,
    mode: int = 0o600,
) -> int:
    if not path.name:
        raise FileException(f"Not a file path: {path}")
    if not DIRECTORY_HANDLES:
        return _open_file_path(
            path,
            create=create,
            mode=mode,
        )

    return _open_file(
        path,
        create=create,
        mode=mode,
    )


async def _opened_file_handle(
    path: Path,
    *,
    create: bool,
    mode: int,
) -> int:
    # the descriptor is produced in an executor thread which cancellation cannot
    # reach - shielding keeps its outcome observable, so an open which nobody is
    # waiting for any more can still be closed instead of leaking
    opening: Task[int] = ensure_future(
        _open_file_handle(
            path,
            create=create,
            mode=mode,
        )
    )
    try:
        return await shield(opening)

    except BaseException:
        opening.add_done_callback(_discard_file_handle)
        raise

    finally:
        # holds what it raised through this frame - kept by a local, it would keep itself
        del opening


def _discard_file_handle(
    opening: Future[int],
    /,
) -> None:
    if opening.cancelled() or opening.exception() is not None:
        return  # nothing was opened

    close_abandoned(opening.result())


async def _lock_file_handle(
    file_handle: int,
    /,
) -> None:
    # a blocking LOCK_EX would hold an executor thread which cancellation cannot
    # reach and which the interpreter still waits for on shutdown - polling the
    # non blocking variant keeps the wait in the event loop, where giving up on
    # it releases the descriptor instead of leaking it with the lock held
    delay: float = _LOCK_RETRY_MIN
    while True:
        try:
            return flock(file_handle, LOCK_EX | LOCK_NB)

        except BlockingIOError:
            await sleep(delay)
            delay = min(2 * delay, _LOCK_RETRY_MAX)

        except OSError as exc:
            raise FileException("Failed to lock file handle") from exc


def _open_file(
    path: Path,
    /,
    *,
    create: bool,
    mode: int,
) -> int:
    with open_failures(path, create=create):
        # a relative path is anchored at the working directory, which the operating
        # system reports already resolved - the walk can start at the anchor itself
        absolute: Path = path if path.is_absolute() else Path(os.getcwd(), path)
        anchor: int = os.open(absolute.anchor, DIRECTORY_FLAGS)

    try:
        # the parent chain is walked one component at a time, so the file is opened
        # relative to a directory reached without traversing a single link
        return open_file(
            anchor,
            absolute.parts[1:],
            directory=Path(absolute.anchor),
            path=path,
            create=create,
            mode=mode,
            # directories carry the executable bit of the requested file mode, so
            # they stay traversable for exactly the same principals
            directory_mode=_directory_mode(mode),
        )

    finally:
        os.close(anchor)


def _open_file_path(
    path: Path,
    /,
    *,
    create: bool,
    mode: int,
) -> int:
    # used where opening relative to a directory handle is unavailable - each path
    # is resolved in full, leaving its ancestors up to the platform
    with open_failures(path, create=create):
        try:
            if _refused_link(path):
                raise FileException(f"File is a symbolic link: {path}")

            if create:
                create_directory(
                    path.parent,
                    mode=_directory_mode(mode),
                )

            # no directory handle to sync here, so a freshly created entry is left
            # exactly as durable as the platform chooses to make it
            return regular_file(
                os.open(path, FILE_FLAGS | os.O_CREAT if create else FILE_FLAGS, mode),
                path=path,
            )

        except OSError as exc:
            if exc.errno in NO_FOLLOW_ERRORS and path.is_symlink():
                raise FileException(f"File is a symbolic link: {path}") from exc

            raise


def _refused_link(
    path: Path,
    /,
) -> bool:
    # without O_NOFOLLOW nothing stops the open from resolving a link, so the
    # entry is described up front instead - the check cannot be atomic with the
    # open which follows it, yet a link left in place is still refused
    if NO_FOLLOW != 0:
        return False  # the open refuses it, and does so without a race

    try:
        return path.is_symlink()

    except OSError:
        return False  # unreadable - the open reports what is wrong with it


def _directory_mode(
    mode: int,
    /,
) -> int:
    # grant search permission wherever the file grants read or write
    directory_mode: int = mode
    for read_write, execute in ((0o600, 0o100), (0o060, 0o010), (0o006, 0o001)):
        if mode & read_write:
            directory_mode |= execute

    return directory_mode


@asynchronous
def _read_file_contents(
    file_handle: int,
    *,
    start: int,
    length: int | None,
) -> bytes:
    try:
        # Read to EOF or to the end of the range, avoiding TOCTOU on externally
        # changing file size. The first chunk covers the rest of the file as it
        # is now, plus the byte proving there is nothing more to read - bounded
        # by the whole file, so a bogus start can't inflate the buffer.
        size: int = os.fstat(file_handle).st_size
        chunk_size: int = min(max(min(size - start, size) + 1, _READ_CHUNK), _READ_MAX)
        chunks: MutableSequence[bytes] = []
        offset: int = start
        remaining: int | None = length
        if sys.platform == "win32":
            # no pread - operations of a file run one at a time, so the offset
            # of the descriptor is this one's alone
            os.lseek(file_handle, start, os.SEEK_SET)

        while True:
            # a negative length goes through as it is, the platform rejects it
            requested: int = chunk_size if remaining is None else min(chunk_size, remaining)
            chunk: bytes
            if sys.platform == "win32":
                chunk = os.read(file_handle, requested)

            else:
                chunk = os.pread(file_handle, requested, offset)

            if not chunk:
                break

            chunks.append(chunk)
            offset += len(chunk)
            chunk_size = _READ_CHUNK
            if remaining is not None:
                remaining -= len(chunk)
                if remaining == 0:
                    break

        return chunks[0] if len(chunks) == 1 else b"".join(chunks)

    except (OSError, OverflowError) as exc:
        raise FileException(
            f"Failed to read file content (start: {start}, length: {length})"
        ) from exc


@asynchronous
def _write_file_contents(
    file_handle: int,
    *,
    content: bytes,
) -> None:
    try:
        # a view, so continuing after a partial write does not copy the rest
        remaining: memoryview = memoryview(content)
        offset: int = 0
        # operations of a file run one at a time - the offset is this one's alone
        os.lseek(file_handle, 0, os.SEEK_SET)
        while offset < len(remaining):
            bytes_written: int = os.write(file_handle, remaining[offset:])
            if bytes_written == 0:
                raise FileException("Failed to write file content")

            offset += bytes_written

        os.ftruncate(file_handle, len(content))
        os.fsync(file_handle)

    except OSError as exc:
        raise FileException("Failed to write file content") from exc


def _close_file_handle(
    file_handle: int,
    *,
    exclusive: bool,
) -> None:
    # deliberately without an executor hop - unlocking and closing return at
    # once, while an awaited hop could be abandoned by cancellation, leaking a
    # descriptor which still holds the lock
    unlock_error: OSError | None = None
    if exclusive:
        try:
            flock(file_handle, LOCK_UN)
        except OSError as exc:
            unlock_error = exc
    try:
        try:
            os.close(file_handle)
        except OSError as exc:
            if unlock_error is not None:
                exc.add_note("unlock with flock(..., LOCK_UN) failed before close")
            raise FileException("Failed to close file handle") from exc
        if unlock_error is not None:
            raise FileException("Failed to unlock file handle") from unlock_error

    finally:
        # caught here, its traceback holds this frame - kept by a local, it would keep itself
        del unlock_error


@final
class _FileEntry:
    # a single entry of a context - what a `File` returned by it may act on. Its
    # identity tells the entry apart, a descriptor number can be reused by the next
    __slots__ = (
        "file_handle",
        "loop",
        "running",
    )

    def __init__(
        self,
        file_handle: int,
        loop: AbstractEventLoop,
    ) -> None:
        self.file_handle: int = file_handle
        self.loop: AbstractEventLoop = loop
        # unfinished operations in the order they were started - the last one
        # is what the next one waits for, and closing waits for them all
        self.running: dict[Future[Any], None] = {}

    @property
    def last(self) -> Future[Any] | None:
        return next(reversed(self.running), None)

    def finished(
        self,
        running: Future[Any],
        /,
    ) -> None:
        self.running.pop(running, None)
        retrieved(running)


@final
class FileAccessContext:
    # Bound to the event loop which entered it - the descriptor is shared with
    # executor jobs which that loop tracks, so it is never touched from another.
    # Operations of an entry run one at a time, in the order they were started -
    # ordered on the loop rather than locked, including those abandoned by their
    # callers, which keep running in their executor threads.
    __slots__ = (
        "_entry",
        "_exclusive",
        "_opening",
        "path",
    )

    def __init__(
        self,
        path: Path,
        opening: Callable[[], Awaitable[int]],
        /,
        *,
        exclusive: bool,
    ) -> None:
        # The descriptor the opening returns is owned by the context from then on. An
        # opening whose caller stops waiting for it (cancellation) must close whatever
        # it opens itself - the context never sees it.
        self.path: Path = path
        self._opening: Callable[[], Awaitable[int]] = opening
        self._exclusive: bool = exclusive
        self._entry: _FileEntry | Literal["opening"] | None = None

    async def __aenter__(self) -> File:
        if self._entry is not None:
            raise FileException(f"File is already open: {self.path}")

        # refused before opening, which could create the file only to drop it again
        if self._exclusive and sys.platform == "win32":
            raise FileException("exclusive file locking is not supported on Windows")

        loop: AbstractEventLoop = get_running_loop()
        # claimed before the first suspension, so that entering it meanwhile is refused
        # instead of opening a second descriptor, which one of the two would leak
        self._entry = "opening"
        try:
            file_handle: int = await self._opening()

        except BaseException:
            self._entry = None
            raise

        try:
            if self._exclusive:
                await _lock_file_handle(file_handle)

        except BaseException:
            # cancellation included - waiting for the lock is meant to be given
            # up on, the descriptor opened for it is not meant to be left behind
            self._entry = None
            _close_file_handle(file_handle, exclusive=False)
            raise

        entry: _FileEntry = _FileEntry(file_handle, loop)
        self._entry = entry

        async def read_file(
            *,
            start: int,
            length: int | None,
        ) -> bytes:
            return await self._operation(
                entry,
                lambda handle: _read_file_contents(
                    handle,
                    start=start,
                    length=length,
                ),
            )

        async def write_file(content: bytes) -> None:
            await self._operation(
                entry,
                lambda handle: _write_file_contents(handle, content=content),
            )

        return File(
            path=self.path,
            reading=read_file,
            writing=write_file,
        )

    async def _operation[Result](
        self,
        entry: _FileEntry,
        start: Callable[[int], Coroutine[None, None, Result]],
        /,
    ) -> Result:
        # a `File` of an earlier entry must not reach the one opened after it
        if self._entry is not entry:
            raise FileException(f"File is closed: {self.path}")

        if get_running_loop() is not entry.loop:
            raise FileException(f"File used from a different event loop: {self.path}")

        # an operation which its caller stopped waiting for keeps running in its
        # executor thread - it stays tracked until it completes, so closing waits
        # for it rather than pulling the descriptor from under it
        running: Task[Result] = ensure_future(_after_previous(entry.last, start(entry.file_handle)))
        entry.running[running] = None
        running.add_done_callback(entry.finished)
        try:
            return await shield(running)

        finally:
            # holds what it raised through this frame - kept by a local, it would keep itself
            del running

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        entry: _FileEntry | Literal["opening"] | None = self._entry
        if not isinstance(entry, _FileEntry):
            raise FileException(f"File is closed: {self.path}")

        if get_running_loop() is not entry.loop:
            raise FileException(f"File used from a different event loop: {self.path}")

        # no new operation can start from here on - an entry made later has
        # operations of its own, it does not wait for those of this one
        self._entry = None
        if entry.running:
            draining: Future[Any] = ensure_future(wait(tuple(entry.running)))
            try:
                await shield(draining)

            except BaseException:
                # closing is only postponed, never skipped - once the abandoned
                # operations are done there is nothing left using the descriptor
                def close(_: Future[Any]) -> None:
                    with suppress(FileException):  # nobody is left to tell it failed
                        _close_file_handle(entry.file_handle, exclusive=self._exclusive)

                draining.add_done_callback(close)
                raise

        _close_file_handle(
            entry.file_handle,
            exclusive=self._exclusive,
        )


def _file_access(
    path: Path | str,
    create: bool,
    exclusive: bool,
    mode: int,
) -> FileAccessContext:
    file_path: Path = Path(path)
    return FileAccessContext(
        file_path,
        lambda: _opened_file_handle(
            file_path,
            create=create,
            mode=mode,
        ),
        exclusive=exclusive,
    )


async def _after_previous[Result](
    previous: Future[Any] | None,
    operation: Coroutine[None, None, Result],
    /,
) -> Result:
    # operations share the descriptor offset and a write truncates what it leaves,
    # so each waits for the one started before it - which waited for its own
    try:
        if previous is not None:
            await wait((previous,))

    except BaseException:
        operation.close()
        raise

    return await operation


@asynchronous
def _traverse_path_contents(
    path: Path | str,
    recursive: bool,
) -> Paths:
    root: Path = Path(path)
    files: MutableSequence[Path] = []
    directories: MutableSequence[Path] = []
    listed: Path = root
    try:
        # depth first, each directory listed once - the type of an entry comes
        # with the listing, so nothing is described again with a call of its own,
        # and a failure anywhere in the subtree surfaces instead of leaving the
        # result silently incomplete
        pending: MutableSequence[Path] = [root]
        while pending:
            found: MutableSequence[Path] = []
            listed = pending.pop()
            with os.scandir(listed) as entries:
                for entry in entries:
                    # links are refused everywhere else, they are no result here
                    if entry.is_symlink():
                        continue

                    elif entry.is_dir(follow_symlinks=False):
                        directories.append(Path(entry.path))
                        found.append(Path(entry.path))

                    elif entry.is_file(follow_symlinks=False):
                        files.append(Path(entry.path))

                    # anything else - a socket, a fifo, a device - is no result

            if recursive:
                pending.extend(reversed(found))

        return Paths(
            files=files,
            directories=directories,
        )

    except OSError as exc:
        # only the root itself is reported as missing - a directory vanishing deeper down
        # is a failure of the traversal of that root
        if listed is root and exc.errno == ENOENT:
            raise FileException(f"Directory does not exist: {root}") from exc

        if listed is root and exc.errno == ENOTDIR:
            raise FileException(f"Path is not a directory: {root}") from exc

        raise FileException(f"Failed to traverse directory: {root}") from exc


@final
class Directory(State):
    """
    State container for traversing a single directory root.
    The instance stores a root path and exposes `Directory.traverse()` and
    `Directory.access()` as context-aware statemethods so callers can list files
    and directories, and open files by their names within the directory, using
    the active Haiway scope. Both implementations are carried over to every
    nested directory, so a custom backend stays in use across a whole subtree.
    """

    @overload
    @classmethod
    async def traverse(
        cls,
        /,
        recursive: bool = False,
    ) -> Sequence[FileAccess | Directory]: ...
    @overload
    async def traverse(
        self,
        /,
        recursive: bool = False,
    ) -> Sequence[FileAccess | Directory]: ...
    @statemethod
    async def traverse(
        self,
        /,
        recursive: bool = False,
    ) -> Sequence[FileAccess | Directory]:
        """
        Traverse directory entries using configured traversal implementation.
        Parameters
        ----------
        recursive : bool, optional
            If True, include nested entries recursively. Default is False
        Returns
        -------
        Sequence[FileAccess | Directory]
            Traversed file access contexts and nested directory states.
        """
        return _traversed(
            await self._traversing(self.path, recursive),
            traversing=self._traversing,
            accessing=self._accessing,
        )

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

        The name is checked to stay within the directory, joined with its path and
        opened through the configured file access implementation, exactly as
        ``Files.access`` opens a path. The directory holds no descriptor - its path
        is walked component by component when the access is entered, refusing a
        symbolic link at any of them on POSIX platforms, as ``Files.access`` does.
        On Windows only the final component is checked for a link, and the name
        check does not cover reserved device names (``CON``, ``NUL``, ``COM1`` and
        the like) or alternate data streams (``name:stream``).

        Parameters
        ----------
        name : str
            Relative name of the file within the directory, split on the path
            separators of the platform and joined with the path of the directory
            as given - an empty component, or one made of dots and spaces alone
            (``"."``, ``".."``, ``"..."``), is refused rather than dropped.
        create : bool, optional
            If True, create the file and parent directories if they don't exist.
            If False, raise FileException for missing files. Default is False
        exclusive : bool, optional
            If True, acquire an exclusive advisory ``flock`` for the duration of the
            context, waiting for a conflicting holder to release it. Unavailable on
            Windows. Default is False
        mode : int, optional
            Permission bits applied to a file created by this call, as in
            ``Files.access``. Default is ``0o600``

        Returns
        -------
        FileAccess
            A file access context manager providing the file through ``File``.

        Raises
        ------
        FileException
            At call time, if the name is absolute, carries a drive or a root in
            any component, or has an empty component or one made of dots and spaces
            alone. On entering, as ``Files.access`` does, a name the platform
            refuses (NUL) included.
        ContextMissing
            If called on the class outside of any context scope.
        ContextStateMissing
            If called on the class in a scope with no directory.
        """
        return self._accessing(
            self.path.joinpath(*relative_parts(name)),
            create=create,
            exclusive=exclusive,
            mode=mode,
        )

    path: Path
    _traversing: PathTraversing
    _accessing: FileAccessing

    def __init__(
        self,
        path: Path | str,
        traversing: PathTraversing = _traverse_path_contents,
        accessing: FileAccessing = _file_access,
    ) -> None:
        super().__init__(
            path=Path(path),
            _traversing=traversing,
            _accessing=accessing,
        )


def _traversed(
    paths: Paths,
    /,
    *,
    traversing: PathTraversing,
    accessing: FileAccessing,
) -> Sequence[FileAccess | Directory]:
    return (
        # a traversed entry exists, nothing is created and the mode is unused
        *(accessing(file, create=False, exclusive=False, mode=0o600) for file in paths.files),
        *(Directory(directory, traversing, accessing) for directory in paths.directories),
    )


@final
class Files(State):
    """
    State container for filesystem traversal and file access helpers.
    Provides statemethod APIs for directory traversal and scoped file access.
    The implementation is injected to keep boundaries testable and to allow
    custom adapters.
    """

    @overload
    @classmethod
    async def traverse(
        cls,
        /,
        path: Path | str,
        *,
        recursive: bool = False,
    ) -> Sequence[FileAccess | Directory]: ...
    @overload
    async def traverse(
        self,
        /,
        path: Path | str,
        *,
        recursive: bool = False,
    ) -> Sequence[FileAccess | Directory]: ...
    @statemethod
    async def traverse(
        self,
        /,
        path: Path | str,
        *,
        recursive: bool = False,
    ) -> Sequence[FileAccess | Directory]:
        """
        Traverse directory entries using configured traversal implementation.
        Parameters
        ----------
        path : Path | str
            Root directory path to traverse
        recursive : bool, optional
            If True, include nested entries recursively. Default is False
        Returns
        -------
        Sequence[FileAccess | Directory]
            Traversed file access contexts and nested directory states.
        """
        return _traversed(
            await self._traversing(path, recursive),
            traversing=self._traversing,
            accessing=self._accessing,
        )

    @overload
    @classmethod
    def access(  # pyright: ignore[reportInconsistentOverload]
        cls,
        /,
        path: Path | str,
        *,
        create: bool = False,
        exclusive: bool = False,
        mode: int = 0o600,
    ) -> FileAccess: ...
    @overload
    def access(
        self,
        /,
        path: Path | str,
        *,
        create: bool = False,
        exclusive: bool = False,
        mode: int = 0o600,
    ) -> FileAccess: ...
    @statemethod
    def access(
        self,
        /,
        path: Path | str,
        *,
        create: bool = False,
        exclusive: bool = False,
        mode: int = 0o600,
    ) -> FileAccess:
        """
        Prepare access to a file for reading and writing.
        Opens a file using the configured file access implementation. The file
        is opened with read and write permissions, and the entire file content
        is available through the File.read() and File.write() methods.
        Parameters
        ----------
        path : Path | str
            The file path to open, as a Path object or string
        create : bool, optional
            If True, create the file and parent directories if they don't exist.
            If False, raise FileException for missing files. Default is False
        exclusive : bool, optional
            If True, acquire an exclusive ``flock`` for the duration of the
            context, waiting for a conflicting holder to release it. The lock is
            advisory - it excludes other holders of the same lock rather than
            every access to the file - and it is unavailable on Windows.
            Default is False
        mode : int, optional
            Permission bits applied to a file created by this call, defaulting
            to ``0o600`` - access limited to the current user, narrowed further
            by the process umask. Parent directories created along the way
            receive the same permissions extended with search access wherever
            read or write is granted. Ignored for a file which already exists,
            its permissions are never modified. Applied on POSIX platforms only
            - Windows has no equivalent permission bits.
        Returns
        -------
        FileAccess
            A file access context manager that manages the file lifecycle and
            provides access to file operations through the File state class.
        Raises
        ------
        FileException
            If the file cannot be opened with the specified parameters, if the
            path is not a regular file, or if the path or any of its parent
            directories is a symbolic link - links are never traversed.
        Notes
        -----
        Symbolic links are refused rather than followed, so a link planted at
        the target path cannot redirect reads or writes to another file. On
        POSIX platforms the same holds for every parent directory: each
        component is opened relative to the previous one and refused when it
        turns out to be a link, which also requires read access to each of
        them. Only regular files are accepted, so a fifo or a device planted at
        the target is refused as well. Path components are not normalized - a
        ``..`` still leads out of the directory preceding it.
        """
        return self._accessing(
            path,
            create=create,
            exclusive=exclusive,
            mode=mode,
        )

    _traversing: PathTraversing
    _accessing: FileAccessing

    def __init__(
        self,
        traversing: PathTraversing = _traverse_path_contents,
        accessing: FileAccessing = _file_access,
    ) -> None:
        super().__init__(
            _traversing=traversing,
            _accessing=accessing,
        )
