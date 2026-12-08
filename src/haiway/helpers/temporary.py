import os
import sys
from asyncio import (
    AbstractEventLoop,
    CancelledError,
    Lock,
    Task,
    create_task,
    get_running_loop,
    shield,
    wait,
)
from collections.abc import Awaitable, Callable, Coroutine, Generator, Mapping
from contextlib import AbstractAsyncContextManager, contextmanager
from errno import EINVAL, ENOSYS, EOPNOTSUPP, EXDEV
from pathlib import Path, PurePath
from stat import S_IMODE, S_ISDIR, S_ISLNK, S_ISREG
from tempfile import mkdtemp
from time import monotonic
from types import TracebackType
from typing import (
    Any,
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
    create_directory,
    open_directory,
)
from haiway.helpers.asynchrony import asynchronous
from haiway.helpers.statemethods import statemethod

__all__ = (
    "TemporaryCopying",
    "TemporaryDirectory",
    "TemporaryWriting",
)

_CREATED_EVENT: Final[str] = "temporary_directory.created"
_REMOVED_EVENT: Final[str] = "temporary_directory.removed"
_REMOVAL_FAILED_EVENT: Final[str] = "temporary_directory.removal_failed"
_COPIED_ENTRIES_METRIC: Final[str] = "temporary_directory.copied_entries"
_COPY_DURATION_METRIC: Final[str] = "temporary_directory.copy.duration"
_OWNER_ONLY: Final[int] = 0o700
_COPY_CHUNK: Final[int] = 1024 * 1024
_CREATE_FLAGS: Final[int] = os.O_WRONLY | os.O_CREAT | os.O_EXCL | NO_FOLLOW | BINARY
# a fifo swapped in after it was described must not block the open - it is refused afterwards
_READ_FLAGS: Final[int] = os.O_RDONLY | NO_FOLLOW | BINARY | getattr(os, "O_NONBLOCK", 0)
_COPY_FILE_RANGE: Final[Callable[[int, int, int], int] | None] = getattr(
    os, "copy_file_range", None
)


def _unsupported_platform() -> NoReturn:
    raise FileException("Temporary directories are not supported on this platform")


@runtime_checkable
class TemporaryWriting(Protocol):
    """
    Protocol for writing a new file into a temporary directory.
    Implementations create the file exclusively, together with any missing
    folders on the way to it, and return its absolute path.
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
    missing folders on the way to it, and return its absolute path.
    """

    def __call__(
        self,
        source: Path | str,
        name: str | None,
        /,
    ) -> Awaitable[Path]: ...


def _relative_parts(
    name: str,
    /,
) -> tuple[str, ...]:
    parts: tuple[str, ...] = PurePath(name).parts
    if "\0" in name or os.path.isabs(name) or ".." in parts or not parts:
        raise FileException(
            f"Invalid temporary directory entry name, expected a relative path: {name!r}"
        )

    return parts


def _write_all(
    file_handle: int,
    content: bytes | memoryview,
    /,
) -> None:
    remaining: memoryview = memoryview(content)
    while remaining:
        remaining = remaining[os.write(file_handle, remaining) :]


def _open_accessible(
    name: str,
    directory_handle: int,
    /,
) -> int:
    try:
        handle: int = os.open(name, DIRECTORY_FLAGS, dir_fd=directory_handle)

    except PermissionError as denied:
        # left without permissions by a tool - made accessible by name, without
        # following a link which may have taken its place
        try:
            os.chmod(name, _OWNER_ONLY, dir_fd=directory_handle, follow_symlinks=False)

        except NotImplementedError, ValueError, OSError:
            raise denied from None

        handle = os.open(name, DIRECTORY_FLAGS, dir_fd=directory_handle)

    mode: int = S_IMODE(os.fstat(handle).st_mode)
    if mode & _OWNER_ONLY != _OWNER_ONLY:
        os.fchmod(handle, mode | _OWNER_ONLY)

    return handle


def _remove_entry(
    name: str,
    directory_handle: int,
    /,
) -> None:
    # Iterate without following links, including for arbitrarily deep trees.
    frames: list[tuple[str, int, int, Any]] = []  # name, holder, handle, entries
    try:
        try:
            if not S_ISDIR(os.stat(name, dir_fd=directory_handle, follow_symlinks=False).st_mode):
                os.unlink(name, dir_fd=directory_handle)
                return

            handle: int = _open_accessible(name, directory_handle)
            frames.append((name, directory_handle, handle, os.scandir(handle)))

        except FileNotFoundError:
            return

        while frames:
            name, holder, handle, entries = frames[-1]
            for entry in entries:
                try:
                    if entry.is_dir(follow_symlinks=False):
                        child: int = _open_accessible(entry.name, handle)
                        frames.append((entry.name, handle, child, os.scandir(child)))
                        break

                    os.unlink(entry.name, dir_fd=handle)

                except FileNotFoundError:
                    pass

            else:
                frames.pop()
                entries.close()
                os.close(handle)
                try:
                    os.rmdir(name, dir_fd=holder)

                except FileNotFoundError:
                    pass

    finally:
        for _, _, handle, entries in frames:
            entries.close()
            os.close(handle)


def _discard_entry(
    name: str,
    directory_handle: int,
    /,
) -> None:
    try:
        _remove_entry(name, directory_handle)

    except OSError:
        pass


@contextmanager
def _target(
    root: Path,
    parts: tuple[str, ...],
    /,
    *,
    refusing: os.stat_result | None = None,
) -> Generator[int]:
    # Scope operations are serialized, so rollback cannot remove another call's output.
    handle: int = os.open(root, DIRECTORY_FLAGS)
    made: tuple[str, int] | None = None  # the first new folder and its holder
    try:
        if refusing is not None and _contains(refusing, root):
            raise FileException("Source directory contains the temporary directory")

        for index, part in enumerate(parts):
            created: bool = True
            try:
                os.mkdir(part, _OWNER_ONLY, dir_fd=handle)

            except FileExistsError:
                created = False  # not ours, even if it is the very same name

            if created and made is None:
                made = (part, os.dup(handle))

            entered: int = open_directory(
                part,
                path=Path(*parts[: index + 1]),
                directory_handle=handle,
            )
            os.close(handle)
            handle = entered
            if refusing is not None:
                info = os.fstat(handle)
                if (info.st_dev, info.st_ino) == (refusing.st_dev, refusing.st_ino):
                    raise FileException("Source directory contains the copy destination")

        yield handle

    except BaseException:
        if made is not None:
            _discard_entry(*made)

        raise

    finally:
        os.close(handle)
        if made is not None:
            os.close(made[1])


@asynchronous
def _write_blocking(
    root: Path,
    name: str,
    content: str | bytes,
    /,
    *,
    mode: int,
) -> Path:
    try:
        parts: tuple[str, ...] = _relative_parts(name)
        data: bytes = content.encode("utf-8") if isinstance(content, str) else content
        with _target(root, parts[:-1]) as directory:
            file_handle: int = os.open(
                parts[-1], _CREATE_FLAGS, mode & _OWNER_ONLY, dir_fd=directory
            )
            try:
                _write_all(file_handle, data)

            except BaseException:
                _discard_entry(parts[-1], directory)  # created by this very call
                raise

            finally:
                os.close(file_handle)

        return root.joinpath(*parts)

    except UnicodeEncodeError:
        # its message would carry the content
        raise FileException(f"Content is not text encodable as UTF-8: {name}") from None

    except FileExistsError as exc:
        raise FileException(f"Temporary directory entry already exists: {name}") from exc

    except OSError as exc:
        raise FileException(f"Failed to write temporary directory entry: {name}") from exc


def _copy_contents(
    source: int,
    target: int,
    buffer: bytearray,
    /,
) -> None:
    if sys.platform == "win32":
        _unsupported_platform()

    else:
        if _COPY_FILE_RANGE is not None:
            try:
                while _COPY_FILE_RANGE(source, target, _COPY_CHUNK):
                    pass

                return

            except OSError as exc:
                if exc.errno not in (EXDEV, ENOSYS, EINVAL, EOPNOTSUPP):
                    raise

                # not supported between these files - continues where it stopped

        while read := os.readv(source, [buffer]):
            _write_all(target, memoryview(buffer)[:read])


def _copy_file(
    source_name: str,
    source_handle: int,
    target_name: str,
    target_handle: int,
    buffer: bytearray,
    /,
    *,
    shown: str,
) -> None:
    file_handle: int = os.open(source_name, _READ_FLAGS, dir_fd=source_handle)
    try:
        # O_NOFOLLOW refuses a link and nothing else - a fifo or a device is refused here
        info: os.stat_result = os.fstat(file_handle)
        if not S_ISREG(info.st_mode):
            raise FileException(f"Not a regular file: {shown}")

        target: int = os.open(
            target_name,
            _CREATE_FLAGS,
            S_IMODE(info.st_mode) & _OWNER_ONLY,
            dir_fd=target_handle,
        )
        try:
            _copy_contents(file_handle, target, buffer)

        except BaseException:
            _discard_entry(target_name, target_handle)  # created by this very call
            raise

        finally:
            os.close(target)

    finally:
        os.close(file_handle)


def _copy_tree(
    source: int,
    target: int,
    buffer: bytearray,
    /,
    *,
    shown: str,
) -> int:
    # Iterate without imposing a depth limit; only child handles are owned here.
    count: int = 0
    frames: list[tuple[int, int, Any, str, bool]] = [
        (source, target, os.scandir(source), shown, False)
    ]
    try:
        while frames:
            source, target, entries, shown, owned = frames[-1]
            for entry in entries:
                entry_shown: str = f"{shown}/{entry.name}"
                if entry.is_symlink():
                    raise FileException(f"Symbolic link refused: {entry_shown}")

                elif entry.is_dir(follow_symlinks=False):
                    os.mkdir(entry.name, _OWNER_ONLY, dir_fd=target)
                    child_source: int = open_directory(
                        entry.name,
                        path=Path(entry_shown),
                        directory_handle=source,
                    )
                    try:
                        child_target: int = os.open(entry.name, DIRECTORY_FLAGS, dir_fd=target)

                    except BaseException:
                        os.close(child_source)
                        raise

                    frames.append(
                        (child_source, child_target, os.scandir(child_source), entry_shown, True)
                    )
                    count += 1
                    break

                elif entry.is_file(follow_symlinks=False):
                    _copy_file(entry.name, source, entry.name, target, buffer, shown=entry_shown)
                    count += 1

                else:
                    raise FileException(f"Neither a file nor a directory, refused: {entry_shown}")

            else:
                frames.pop()
                entries.close()
                if owned:
                    os.close(source)
                    os.close(target)

        return count

    finally:
        for source, target, entries, _, owned in frames:
            entries.close()
            if owned:
                os.close(source)
                os.close(target)


def _contains(
    directory: os.stat_result,
    root: Path,
    /,
) -> bool:
    # The root is a resolved mkdtemp path; longer destinations are walked by descriptor.
    return any(
        (directory.st_dev, directory.st_ino) == (info.st_dev, info.st_ino)
        for info in map(os.stat, (root, *root.parents))
    )


@asynchronous
def _copy_blocking(
    root: Path,
    source: Path | str,
    name: str | None,
    /,
) -> tuple[Path, int]:
    source_path: Path = Path(source)
    shown: str = str(source_path)
    try:
        parts: tuple[str, ...] = _relative_parts(source_path.name if name is None else name)
        buffer: bytearray = bytearray(_COPY_CHUNK)
        # the source is addressed relative to its parent, so it is never followed
        # when it is a link - its ancestors are the caller's own business
        source_directory: int = os.open(source_path.parent, os.O_RDONLY)
        try:
            info: os.stat_result = os.stat(
                source_path.name,
                dir_fd=source_directory,
                follow_symlinks=False,
            )
            if S_ISLNK(info.st_mode):
                raise FileException(f"Symbolic link refused: {shown}")

            elif not S_ISDIR(info.st_mode) and not S_ISREG(info.st_mode):
                raise FileException(f"Neither a file nor a directory, refused: {shown}")

            if S_ISREG(info.st_mode):
                with _target(root, parts[:-1]) as directory:
                    _copy_file(
                        source_path.name,
                        source_directory,
                        parts[-1],
                        directory,
                        buffer,
                        shown=shown,
                    )
                count: int = 1

            else:
                source_handle = open_directory(
                    source_path.name, path=source_path, directory_handle=source_directory
                )
                try:
                    count = _copy_directory(source_handle, root, parts, buffer, shown=shown)

                finally:
                    os.close(source_handle)

        finally:
            os.close(source_directory)

        return root.joinpath(*parts), count

    except FileExistsError as exc:
        raise FileException(
            f"Temporary directory entry already exists: {name or source_path.name}"
        ) from exc

    except OSError as exc:
        raise FileException(f"Failed to copy {shown} into the temporary directory") from exc


def _copy_directory(
    source: int,
    root: Path,
    parts: tuple[str, ...],
    buffer: bytearray,
    /,
    *,
    shown: str,
) -> int:
    with _target(root, parts[:-1], refusing=os.fstat(source)) as directory:
        # an entry which is already there fails here - none of ours to remove
        os.mkdir(parts[-1], _OWNER_ONLY, dir_fd=directory)
        try:
            target = os.open(parts[-1], DIRECTORY_FLAGS, dir_fd=directory)
            try:
                return 1 + _copy_tree(source, target, buffer, shown=shown)

            finally:
                os.close(target)

        except BaseException:
            _discard_entry(parts[-1], directory)
            raise


async def _copied(
    root: Path,
    source: Path | str,
    name: str | None,
    /,
) -> Path:
    started: float = monotonic()
    failure: BaseException | None = None
    try:
        path, count = await _copy_blocking(root, source, name)
        ctx.record_debug(metric=_COPIED_ENTRIES_METRIC, value=count, unit="{entry}", kind="counter")
        return path

    except BaseException as exc:
        failure = exc
        raise

    finally:
        ctx.record_debug(
            metric=_COPY_DURATION_METRIC,
            value=monotonic() - started,
            unit="s",
            kind="histogram",
            attributes={} if failure is None else {"error.type": type(failure).__qualname__},
        )


@asynchronous
def _remove_blocking(
    path: Path,
    /,
) -> None:
    try:
        # removed by name from its parent, which holds it as a plain entry - it is
        # never followed even if replaced by a link
        parent: int = os.open(path.parent, DIRECTORY_FLAGS)
        try:
            _remove_entry(path.name, parent)

        finally:
            os.close(parent)

    except OSError as exc:
        raise FileException(f"Failed to remove temporary directory: {path}") from exc


@asynchronous
def _create_blocking(
    prefix: str,
    parent: Path | None,
    /,
) -> Path:
    if sys.platform == "win32":
        _unsupported_platform()

    # a separator would let the name leave the parent
    if os.sep in prefix or "\0" in prefix:
        raise FileException(f"Invalid temporary directory prefix: {prefix!r}")

    try:
        if parent is not None:
            create_directory(parent.absolute(), mode=_OWNER_ONLY)

        created: str = mkdtemp(prefix=prefix, dir=parent)
        info: os.stat_result = os.lstat(created)
        if not S_ISDIR(info.st_mode) or info.st_uid != os.geteuid():
            raise FileException(f"Temporary directory is not a private directory: {created}")

        # resolved, so that the directory is reached without a link on the way
        # - the platform itself keeps some in the temporary location
        return Path(created).resolve()

    except OSError as exc:
        raise FileException("Failed to create temporary directory") from exc


async def _completed[Result](
    task: Task[Result],
    /,
) -> bool:
    # Executor work must finish before cleanup, even after repeated cancellation.
    cancelled: bool = False
    while not task.done():
        try:
            await shield(task)

        except CancelledError:
            cancelled = cancelled or not task.cancelled()

        except BaseException:
            pass  # the outcome of the task is none of the waiting

    return cancelled


async def _removed(
    path: Path,
    running: tuple[Task[Path], ...],
    /,
) -> None:
    async def removing() -> None:
        if running:
            await wait(running)

        await _remove_blocking(path)

    removal: Task[None] = create_task(removing())
    cancelled: bool = await _completed(removal)
    failure: BaseException | None = None if removal.cancelled() else removal.exception()
    if failure is None:
        ctx.record_debug(event=_REMOVED_EVENT, attributes={"path": str(path)})

    else:
        # never raised - it must not hide what the scope ended with. Without a scope
        # nothing records, so it is logged as well
        reason: str = type(failure.__cause__ or failure).__qualname__
        ctx.log_error(
            "Failed to remove temporary directory %s (%s)", path, reason, exception=failure
        )
        ctx.record_error(
            event=_REMOVAL_FAILED_EVENT,
            attributes={"path": str(path), "error.type": reason},
        )

    if cancelled:
        raise CancelledError


class _Entered(NamedTuple):
    path: Path
    loop: AbstractEventLoop


type _ScopeState = Literal["idle", "creating", "exited"] | _Entered


@final
class _TemporaryDirectoryScope:
    # Single use, bound to the event loop which entered it - the tasks of its
    # operations belong to that loop. Operations in flight, those abandoned by their
    # callers included, are waited for before the directory is removed.
    __slots__ = (
        "_content",
        "_operations",
        "_parent",
        "_prefix",
        "_running",
        "_state",
    )

    def __init__(
        self,
        prefix: str,
        parent: Path | None,
        content: tuple[tuple[str, str | bytes], ...],
    ) -> None:
        self._prefix: str = prefix
        self._parent: Path | None = parent
        self._content: tuple[tuple[str, str | bytes], ...] = content
        self._state: _ScopeState = "idle"
        self._running: set[Task[Path]] = set()
        self._operations: Lock = Lock()

    async def __aenter__(self) -> TemporaryDirectory:
        if self._state != "idle":
            raise FileException("Temporary directory scope can be entered only once")

        self._state = "creating"
        creating: Task[Path] = create_task(_create_blocking(self._prefix, self._parent))
        cancelled: bool = await _completed(creating)
        if creating.cancelled():  # the loop is shutting down
            self._state = "exited"
            raise CancelledError

        failure: BaseException | None = creating.exception()
        if failure is not None:
            self._state = "exited"
            raise CancelledError if cancelled else failure

        if cancelled:
            # made after nobody waited for it any more - undone, not left behind
            self._state = "exited"
            await _removed(creating.result(), ())
            raise CancelledError

        path: Path = creating.result()
        self._state = _Entered(path, get_running_loop())
        ctx.record_debug(event=_CREATED_EVENT, attributes={"path": str(path)})

        async def write(
            name: str,
            content: str | bytes,
            /,
            *,
            mode: int,
        ) -> Path:
            return await self._operation(_write_blocking(path, name, content, mode=mode))

        async def copy(
            source: Path | str,
            name: str | None,
            /,
        ) -> Path:
            return await self._operation(_copied(path, source, name))

        directory = TemporaryDirectory(path, writing=write, copying=copy)
        try:
            for name, content in self._content:
                await directory.write(name, content)

        except BaseException:
            await self.__aexit__(None, None, None)
            raise

        return directory

    async def _operation(
        self,
        operation: Coroutine[None, None, Path],
        /,
    ) -> Path:
        state: _ScopeState = self._state
        if not isinstance(state, _Entered) or state.loop is not get_running_loop():
            operation.close()
            raise FileException("Temporary directory is closed or used from a different event loop")

        async def execute() -> Path:
            try:
                async with self._operations:
                    return await operation

            finally:
                operation.close()

        running: Task[Path] = create_task(execute())
        self._running.add(running)
        running.add_done_callback(self._finished)
        return await shield(running)

    def _finished(
        self,
        running: Task[Path],
        /,
    ) -> None:
        self._running.discard(running)
        if not running.cancelled():
            running.exception()  # nobody may be left to retrieve it

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        state: _ScopeState = self._state
        if not isinstance(state, _Entered):
            raise FileException("Temporary directory is not prepared")

        if state.loop is not get_running_loop():
            raise FileException(
                f"Temporary directory used from a different event loop: {state.path}"
            )

        self._state = "exited"  # no new operation can start from here on
        await _removed(state.path, tuple(self._running))


@final
class TemporaryDirectory(State):
    """
    Private temporary directory bound to a scope, available on POSIX platforms.

    Entries are created exclusively under relative names without following links.
    Permissions are limited to the owner. Operations run one at a time, including
    best-effort rollback on failure, so they cannot remove another call's output.
    The directory and its contents are removed when the scope exits, including on
    error or cancellation. See ``prepared`` for the scope lifecycle.
    """

    @classmethod
    def prepared(
        cls,
        content: Mapping[str, str | bytes] | None = None,
        *,
        prefix: str = "",
        parent: Path | str | None = None,
    ) -> AbstractAsyncContextManager[TemporaryDirectory]:
        """
        Prepare a temporary directory scope.

        Parameters
        ----------
        content : Mapping[str, str | bytes] | None, optional
            Files to write before entering the scope. The mapping is snapshotted
            when this method is called; names and contents follow ``write``.
        prefix : str, optional
            Prefix of the directory name, must not contain path separators.
        parent : Path | str | None, optional
            Directory to create it in, the system temporary directory when None.
            Missing levels are created owner-only, existing ones are not modified.

        Returns
        -------
        AbstractAsyncContextManager[TemporaryDirectory]
            Single-use asynchronous context manager, also a ``Disposable``, yielding
            the directory on enter and removing it on exit. Its path is resolved, so
            it may differ from ``parent`` where that passes through a symbolic link.
            Work still running when the scope is left is waited for. Removal is
            shielded from cancellation and a failure of it is logged and recorded,
            never raised, so it cannot mask the exception of the body.

        Raises
        ------
        FileException
            If the platform lacks the descriptor based directory access it relies
            on, or a file cannot be prepared. Windows is not supported.
        """
        if not DIRECTORY_HANDLES:
            _unsupported_platform()

        return _TemporaryDirectoryScope(
            prefix,
            None if parent is None else Path(parent),
            () if content is None else tuple(content.items()),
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

        Parameters
        ----------
        name : str
            Relative name of the file, missing folders on the way are created
            owner-only.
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
            If the name is invalid, the file already exists, a symbolic link is
            met on the way or writing fails.
        ContextStateMissing
            If no temporary directory is available in the context.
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

        Copied files keep their permission bits limited to the owner, directories
        are owner-only. The source is never modified. Whatever the copy created is
        removed on a best-effort basis when it fails. A source containing the
        destination is refused before creating entries inside it.

        Parameters
        ----------
        source : Path | str
            A regular file or a directory, not a symbolic link. A tree may contain
            only regular files and directories - links, sockets, fifos and devices
            are refused.
        name : str | None, optional
            Relative name of the copy, the final component of ``source`` when None.
            It must not exist yet.

        Returns
        -------
        Path
            Absolute path of the copy.

        Raises
        ------
        FileException
            If the name is invalid or exists, the source or anything inside it is
            refused, or copying fails.
        ContextStateMissing
            If no temporary directory is available in the context.
        """
        return await self._copying(source, name)

    path: Path
    _writing: TemporaryWriting
    _copying: TemporaryCopying

    def __init__(
        self,
        path: Path,
        writing: TemporaryWriting,
        copying: TemporaryCopying,
    ) -> None:
        super().__init__(
            path=path,
            _writing=writing,
            _copying=copying,
        )
