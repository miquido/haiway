import asyncio
import errno
import json
import ntpath
import os
import stat
import sys
import threading
import time
from collections.abc import Generator
from pathlib import Path, PureWindowsPath
from types import ModuleType, SimpleNamespace
from typing import Any

import pytest

from haiway import Directory, File, Files, ctx
from haiway.helpers import _directories as directories_module
from haiway.helpers import files as files_module
from haiway.helpers.files import FileAccess, FileException

# which members it has depends on the system, and each test runs only where it finds its own
os: ModuleType


class OSModuleStub:
    """
    Stand-in for the ``os`` module as seen by the module under test.

    Overrides only the named functions and delegates everything else to the real
    module, so patching stays contained to ``haiway.helpers.files`` instead of
    breaking ``os`` for the whole process.
    """

    def __init__(
        self,
        **overrides: object,
    ) -> None:
        self.__dict__.update(overrides)

    def __getattr__(
        self,
        name: str,
    ) -> object:
        return getattr(os, name)


def file_access(
    path: Path | str,
    *,
    create: bool,
    exclusive: bool,
) -> files_module.FileAccessContext:
    # the default file access of `Files` and `Directory`, with its default mode
    return files_module._file_access(  # noqa: SLF001
        path,
        create=create,
        exclusive=exclusive,
        mode=0o600,
    )


@pytest.fixture
def pinned_umask() -> Generator[None]:
    """
    Pin the process umask so that requested file modes are applied verbatim.

    The kernel creates files with ``mode & ~umask``, which makes any assertion on
    exact permission bits depend on the umask of whoever runs the tests.
    """

    previous = os.umask(0o022)
    try:
        yield

    finally:
        os.umask(previous)


def assert_permissions(
    path: Path,
    expected: int,
) -> None:
    # Windows has no POSIX permission bits - a file reports 0o666 (0o444 once the
    # read-only attribute is set) no matter which mode it was created with, so the
    # only part of the expected mode observable there is the write access it grants
    if sys.platform == "win32":
        writable: int = path.stat().st_mode & stat.S_IWRITE
        assert bool(writable) is bool(expected & 0o200)

    else:
        assert stat.S_IMODE(path.stat().st_mode) == expected


@pytest.mark.asyncio
async def test_file_access_read_write_roundtrip(tmp_path: Path) -> None:
    file_path = tmp_path / "payload.bin"
    files_access = Files()

    async with ctx.scope(
        "file-roundtrip",
        files_access,
        disposables=(files_access.access(file_path, create=True),),
    ):
        assert await File.read() == b""
        await File.write(b"hello")
        assert await File.read() == b"hello"


@pytest.mark.asyncio
async def test_file_access_export_alias(tmp_path: Path) -> None:
    root = tmp_path / "root"
    nested = root / "nested"
    root.mkdir()
    nested.mkdir()
    first = root / "a.txt"
    second = root / "b.txt"
    first.write_text("a")
    second.write_text("b")

    directory = Directory(path=str(root))
    async with ctx.scope("directory-traverse-alias", directory):
        traversed = await Directory.traverse()

    files = {entry.path for entry in traversed if isinstance(entry, FileAccess)}
    directories = {Path(entry.path) for entry in traversed if isinstance(entry, Directory)}

    assert files == {first, second}
    assert directories == {nested}


@pytest.mark.asyncio
async def test_file_access_rejects_exclusive_on_windows_before_opening(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    file_path = tmp_path / "locked.bin"
    monkeypatch.setattr(files_module, "sys", SimpleNamespace(platform="win32"))

    access = file_access(file_path, create=True, exclusive=True)
    with pytest.raises(FileException, match="exclusive file locking is not supported on Windows"):
        await access.__aenter__()

    assert not file_path.exists()  # refused before the opening could create it


@pytest.mark.asyncio
async def test_read_file_contents_translates_os_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def raising_read(fd: int, count: int, /) -> bytes:
        raise OSError("read failed")

    def raising_pread(fd: int, count: int, offset: int, /) -> bytes:
        raise OSError("read failed")

    monkeypatch.setattr(
        files_module,
        "os",
        OSModuleStub(read=raising_read, pread=raising_pread),
    )
    # a real descriptor - the implementation inspects it before reading
    file_handle = os.open(tmp_path / "readable.bin", os.O_RDWR | os.O_CREAT, 0o600)
    try:
        with pytest.raises(FileException, match="Failed to read file content") as exc_info:
            await files_module._read_file_contents(file_handle, start=0, length=None)  # noqa: SLF001

    finally:
        os.close(file_handle)

    assert isinstance(exc_info.value.__cause__, OSError)
    # the failure comes from reading, not from anything preceding it
    assert str(exc_info.value.__cause__) == "read failed"


@pytest.mark.asyncio
async def test_write_file_contents_translates_os_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def raising_write(fd: int, data: bytes, /) -> int:
        raise OSError("write failed")

    monkeypatch.setattr(files_module, "os", OSModuleStub(write=raising_write))
    # a real descriptor - the implementation seeks before writing
    file_handle = os.open(tmp_path / "writable.bin", os.O_RDWR | os.O_CREAT, 0o600)
    try:
        with pytest.raises(FileException, match="Failed to write file content") as exc_info:
            await files_module._write_file_contents(file_handle, content=b"abc")  # noqa: SLF001

    finally:
        os.close(file_handle)

    assert isinstance(exc_info.value.__cause__, OSError)
    # the failure comes from writing, not from anything preceding it
    assert str(exc_info.value.__cause__) == "write failed"


@pytest.mark.asyncio
async def test_close_file_handle_translates_os_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def raising_close(fd: int, /) -> None:
        raise OSError("close failed")

    monkeypatch.setattr(files_module, "os", OSModuleStub(close=raising_close))
    file_handle = os.open(tmp_path / "closable.bin", os.O_RDWR | os.O_CREAT, 0o600)
    try:
        with pytest.raises(FileException, match="Failed to close file handle") as exc_info:
            files_module._close_file_handle(file_handle, exclusive=False)  # noqa: SLF001

    finally:
        os.close(file_handle)

    assert isinstance(exc_info.value.__cause__, OSError)
    assert str(exc_info.value.__cause__) == "close failed"


@pytest.mark.asyncio
async def test_file_handle_is_cleared_even_if_close_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def failing_close(file_handle: int, *, exclusive: bool) -> None:
        raise FileException("closing failed")

    monkeypatch.setattr(files_module, "_close_file_handle", failing_close)
    context = file_access(
        tmp_path / "resource.bin",
        create=True,
        exclusive=False,
    )

    await context.__aenter__()
    file_handle: int = _open_handle(context)
    try:
        with pytest.raises(FileException, match="closing failed"):
            await context.__aexit__(None, None, None)

        assert context._entry is None  # noqa: SLF001

    finally:
        # the patched close never ran, the descriptor is still ours to release
        os.close(file_handle)


@pytest.mark.asyncio
async def test_files_access_traverse_direct_children(tmp_path: Path) -> None:
    root = tmp_path / "root"
    nested = root / "nested"
    root.mkdir()
    nested.mkdir()
    first = root / "a.txt"
    second = root / "b.txt"
    first.write_text("a")
    second.write_text("b")
    (nested / "c.txt").write_text("c")

    files_access = Files()
    async with ctx.scope("files-direct", files_access):
        traversed = await Files.traverse(root)

    assert isinstance(traversed, tuple)
    files = {entry.path for entry in traversed if isinstance(entry, FileAccess)}
    directories = {Path(entry.path) for entry in traversed if isinstance(entry, Directory)}

    assert files == {first, second}
    assert directories == {nested}


@pytest.mark.asyncio
async def test_files_access_traverse_recursive(tmp_path: Path) -> None:
    root = tmp_path / "root"
    nested = root / "nested"
    deep = nested / "deep"
    root.mkdir()
    nested.mkdir()
    deep.mkdir()
    top_file = root / "a.txt"
    nested_file = nested / "b.txt"
    deep_file = deep / "c.txt"
    top_file.write_text("a")
    nested_file.write_text("b")
    deep_file.write_text("c")

    files_access = Files()
    async with ctx.scope("files-recursive", files_access):
        traversed = await Files.traverse(root, recursive=True)

    files = {entry.path for entry in traversed if isinstance(entry, FileAccess)}
    directories = {Path(entry.path) for entry in traversed if isinstance(entry, Directory)}

    assert files == {top_file, nested_file, deep_file}
    assert directories == {nested, deep}


@pytest.mark.asyncio
async def test_files_access_traverse_requires_existing_directory(tmp_path: Path) -> None:
    missing = tmp_path / "missing"
    files_access = Files()

    async with ctx.scope("files-missing", files_access):
        with pytest.raises(FileException, match="Directory does not exist") as failure:
            await Files.traverse(missing)

    # reported by the listing itself, not by a check made before it
    assert isinstance(failure.value.__cause__, FileNotFoundError)


@pytest.mark.asyncio
async def test_files_access_traverse_requires_directory(tmp_path: Path) -> None:
    file_path = tmp_path / "file.txt"
    file_path.write_bytes(b"x")
    files_access = Files()

    async with ctx.scope("files-not-directory", files_access):
        with pytest.raises(FileException, match="Path is not a directory") as failure:
            await Files.traverse(file_path)

    assert isinstance(failure.value.__cause__, NotADirectoryError)


@pytest.mark.asyncio
async def test_files_access_traverse_reports_vanished_subdirectory(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    vanished = tmp_path / "vanished"
    vanished.mkdir()
    listing = os.scandir

    def vanishing(path: Path) -> object:
        if path == vanished:  # removed after its parent was listed
            raise FileNotFoundError(errno.ENOENT, "No such file or directory", str(path))

        return listing(path)

    monkeypatch.setattr(os, "scandir", vanishing)
    async with ctx.scope("files-vanished", Files()):
        # the root exists - only its traversal failed
        with pytest.raises(FileException, match="Failed to traverse directory") as failure:
            await Files.traverse(tmp_path, recursive=True)

    assert isinstance(failure.value.__cause__, FileNotFoundError)


@pytest.mark.asyncio
async def test_file_access_creates_owner_only_file(
    tmp_path: Path,
    pinned_umask: None,
) -> None:
    file_path = tmp_path / "nested" / "secret.bin"
    files_access = Files()

    async with ctx.scope("file-permissions", files_access):
        async with Files.access(file_path, create=True) as file:
            await file.write(b"api-key")

    assert_permissions(file_path, 0o600)
    assert_permissions(file_path.parent, 0o700)


@pytest.mark.asyncio
async def test_file_access_applies_requested_mode(
    tmp_path: Path,
    pinned_umask: None,
) -> None:
    file_path = tmp_path / "shared" / "group.bin"
    files_access = Files()

    async with ctx.scope("file-mode", files_access):
        async with Files.access(file_path, create=True, mode=0o640) as file:
            await file.write(b"shared")

    assert_permissions(file_path, 0o640)
    # read access for the group requires search access on the directory
    assert_permissions(file_path.parent, 0o750)


@pytest.mark.asyncio
async def test_file_access_applies_mode_to_every_created_directory(
    tmp_path: Path,
    pinned_umask: None,
) -> None:
    file_path = tmp_path / "nested" / "deeper" / "deepest" / "secret.bin"
    files_access = Files()

    async with ctx.scope("file-nested-permissions", files_access):
        async with Files.access(file_path, create=True) as file:
            await file.write(b"api-key")

    assert_permissions(file_path, 0o600)
    # every directory created along the way is restricted alike - `Path.mkdir`
    # would leave the ancestors it creates at the umask default instead
    assert_permissions(file_path.parent, 0o700)
    assert_permissions(file_path.parent.parent, 0o700)
    assert_permissions(file_path.parent.parent.parent, 0o700)


@pytest.mark.asyncio
async def test_file_access_keeps_permissions_of_existing_file(tmp_path: Path) -> None:
    file_path = tmp_path / "existing.bin"
    file_path.write_bytes(b"content")
    file_path.chmod(0o644)
    files_access = Files()

    async with ctx.scope("file-existing", files_access):
        async with Files.access(file_path) as file:
            assert await file.read() == b"content"

    assert_permissions(file_path, 0o644)


@pytest.mark.skipif(sys.platform == "win32", reason="requires POSIX symlinks")
@pytest.mark.skipif(sys.platform == "win32", reason="requires POSIX file locking")
@pytest.mark.asyncio
async def test_file_access_exclusive_lock_waits_for_release(tmp_path: Path) -> None:
    file_path = tmp_path / "contended.bin"
    files_access = Files()
    acquired: list[str] = []

    async def second() -> None:
        async with files_access.access(file_path, create=True, exclusive=True):
            acquired.append("second")

    async with ctx.scope("file-contended", files_access):
        async with files_access.access(file_path, create=True, exclusive=True):
            waiting = asyncio.create_task(second())
            # the lock is held here, so the waiter cannot get in
            await asyncio.sleep(0.05)
            assert acquired == []
            acquired.append("first")

        await asyncio.wait_for(waiting, 1)

    assert acquired == ["first", "second"]


@pytest.mark.skipif(sys.platform == "win32", reason="requires POSIX file locking")
@pytest.mark.asyncio
async def test_file_access_exclusive_lock_wait_is_cancellable(tmp_path: Path) -> None:
    # a blocked acquisition used to hold an executor thread which cancellation
    # could not reach, leaving behind a descriptor which held the lock forever
    file_path = tmp_path / "cancelled.bin"
    files_access = Files()

    async def second() -> None:
        async with files_access.access(file_path, create=True, exclusive=True):
            pass

    async with ctx.scope("file-cancelled", files_access):
        async with files_access.access(file_path, create=True, exclusive=True):
            waiting = asyncio.create_task(second())
            await asyncio.sleep(0.05)
            waiting.cancel()
            with pytest.raises(asyncio.CancelledError):
                await waiting

        # the abandoned attempt released everything it had opened
        async with asyncio.timeout(1):
            async with files_access.access(file_path, exclusive=True):
                pass


@pytest.mark.asyncio
async def test_file_access_abandoned_open_releases_descriptor(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # the descriptor is opened in an executor thread which cancellation cannot
    # reach, so an open nobody waits for any more still has to be released
    file_path = tmp_path / "abandoned.bin"
    opening = threading.Event()
    opened: list[int] = []
    closed: list[int] = []
    # the opener the platform uses, relative to directory handles or through the full path
    open_file = (
        files_module._open_file if files_module.DIRECTORY_HANDLES else files_module._open_file_path  # noqa: SLF001
    )

    def slow_open_file(
        path: Path,
        /,
        **arguments: Any,  # noqa: ANN401 - handed over as received
    ) -> int:
        file_handle: int = open_file(path, **arguments)
        opened.append(file_handle)
        opening.set()
        time.sleep(0.2)  # hold the thread past the cancellation
        return file_handle

    def recording_close(file_handle: int, /) -> None:
        closed.append(file_handle)
        os.close(file_handle)

    monkeypatch.setattr(files_module, open_file.__name__, slow_open_file)
    recording = OSModuleStub(close=recording_close)
    monkeypatch.setattr(files_module, "os", recording)
    # the abandoned descriptor is closed by the shared helper of `_directories`
    monkeypatch.setattr(directories_module, "os", recording)
    files_access = Files()

    async def abandoned() -> None:
        async with files_access.access(file_path, create=True):
            pass

    async with ctx.scope("file-abandoned", files_access):
        waiting = asyncio.create_task(abandoned())
        async with asyncio.timeout(5):
            while not opening.is_set():
                await asyncio.sleep(0.01)

        waiting.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiting

        # the walk closes its own directory handles before the file is opened and
        # the numbers get reused, so only a close from here on proves anything
        settled: int = len(closed)
        # the shielded open finishes in its thread, then releases what it made
        async with asyncio.timeout(2):
            while opened[0] not in closed[settled:]:
                await asyncio.sleep(0.01)

    assert len(opened) == 1


@pytest.mark.skipif(sys.platform == "win32", reason="requires a POSIX fifo")
@pytest.mark.asyncio
async def test_file_access_refuses_irregular_file(tmp_path: Path) -> None:
    fifo_path = tmp_path / "planted.fifo"
    os.mkfifo(fifo_path)
    files_access = Files()

    async with ctx.scope("file-irregular", files_access):
        with pytest.raises(FileException, match="Not a regular file"):
            async with files_access.access(fifo_path):
                pass


@pytest.mark.skipif(sys.platform == "win32", reason="requires a POSIX fifo")
@pytest.mark.asyncio
async def test_files_access_traverse_skips_irregular_entries(tmp_path: Path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    regular = root / "a.txt"
    regular.write_text("a")
    os.mkfifo(root / "b.fifo")

    files_access = Files()
    async with ctx.scope("files-irregular", files_access):
        direct = await Files.traverse(root)
        recursive = await Files.traverse(root, recursive=True)

    for traversed in (direct, recursive):
        assert {entry.path for entry in traversed if isinstance(entry, FileAccess)} == {regular}


@pytest.mark.skipif(
    sys.platform == "win32" or os.geteuid() == 0,
    reason="requires POSIX permissions denying the current user",
)
@pytest.mark.asyncio
async def test_files_access_traverse_reports_unreadable_subtree(tmp_path: Path) -> None:
    # os.walk swallows errors by default, which would report a partial result as
    # if the traversal had succeeded
    root = tmp_path / "root"
    nested = root / "nested"
    nested.mkdir(parents=True)
    (root / "a.txt").write_text("a")
    nested.chmod(0o000)
    files_access = Files()

    try:
        async with ctx.scope("files-unreadable", files_access):
            with pytest.raises(FileException, match="Failed to traverse directory"):
                await Files.traverse(root, recursive=True)

    finally:
        nested.chmod(0o700)


@pytest.mark.asyncio
async def test_file_access_refuses_symbolic_link(tmp_path: Path) -> None:
    target = tmp_path / "target.bin"
    target.write_bytes(b"original")
    link = tmp_path / "link.bin"
    link.symlink_to(target)
    files_access = Files()

    async with ctx.scope("file-symlink", files_access):
        with pytest.raises(FileException, match="File is a symbolic link"):
            async with Files.access(link, create=True) as file:
                await file.write(b"redirected")

    assert target.read_bytes() == b"original"


@pytest.mark.skipif(sys.platform == "win32", reason="requires POSIX symlinks")
@pytest.mark.asyncio
async def test_file_access_refuses_dangling_symbolic_link(tmp_path: Path) -> None:
    link = tmp_path / "dangling.bin"
    link.symlink_to(tmp_path / "missing.bin")
    files_access = Files()

    async with ctx.scope("file-dangling-symlink", files_access):
        with pytest.raises(FileException, match="File is a symbolic link"):
            async with Files.access(link, create=True):
                pass

    assert not (tmp_path / "missing.bin").exists()


@pytest.mark.skipif(sys.platform == "win32", reason="requires POSIX symlinks")
@pytest.mark.asyncio
async def test_file_access_refuses_symbolic_link_parent_directory(tmp_path: Path) -> None:
    target = tmp_path / "target"
    target.mkdir()
    link = tmp_path / "link"
    link.symlink_to(target, target_is_directory=True)
    files_access = Files()

    async with ctx.scope("file-symlink-parent", files_access):
        with pytest.raises(FileException, match="Directory is a symbolic link"):
            async with Files.access(link / "payload.bin", create=True) as file:
                await file.write(b"redirected")

    assert list(target.iterdir()) == []


@pytest.mark.skipif(sys.platform == "win32", reason="requires POSIX symlinks")
@pytest.mark.asyncio
async def test_file_access_refuses_dangling_symbolic_link_parent_directory(tmp_path: Path) -> None:
    missing = tmp_path / "missing"
    link = tmp_path / "link"
    link.symlink_to(missing, target_is_directory=True)
    files_access = Files()

    async with ctx.scope("file-dangling-symlink-parent", files_access):
        with pytest.raises(FileException, match="Directory is a symbolic link"):
            async with Files.access(link / "payload.bin", create=True) as file:
                await file.write(b"redirected")

    assert not missing.exists()


@pytest.mark.skipif(sys.platform == "win32", reason="requires POSIX symlinks")
@pytest.mark.asyncio
async def test_file_access_refuses_symbolic_link_ancestor_directory(tmp_path: Path) -> None:
    target = tmp_path / "target"
    target.mkdir()
    link = tmp_path / "link"
    link.symlink_to(target, target_is_directory=True)
    files_access = Files()

    async with ctx.scope("file-symlink-ancestor", files_access):
        with pytest.raises(FileException, match="Directory is a symbolic link"):
            async with Files.access(link / "nested" / "payload.bin", create=True) as file:
                await file.write(b"redirected")

    assert list(target.iterdir()) == []


@pytest.mark.skipif(sys.platform == "win32", reason="requires POSIX symlinks")
@pytest.mark.asyncio
async def test_file_access_refuses_symbolic_link_parent_of_existing_file(tmp_path: Path) -> None:
    target = tmp_path / "target"
    target.mkdir()
    (target / "payload.bin").write_bytes(b"original")
    link = tmp_path / "link"
    link.symlink_to(target, target_is_directory=True)
    files_access = Files()

    async with ctx.scope("file-symlink-parent-existing", files_access):
        with pytest.raises(FileException, match="Directory is a symbolic link"):
            async with Files.access(link / "payload.bin"):
                pass


@pytest.mark.asyncio
async def test_file_access_context_can_be_reused(tmp_path: Path) -> None:
    access = file_access(tmp_path / "reused.bin", create=True, exclusive=False)
    async with access as file:
        await file.write(b"first")

    async with asyncio.timeout(1):
        async with access as file:
            assert await file.read() == b"first"


@pytest.mark.asyncio
async def test_file_is_unusable_after_its_context_exits(tmp_path: Path) -> None:
    access = file_access(tmp_path / "closed.bin", create=True, exclusive=False)
    async with access as file:
        pass

    with pytest.raises(FileException, match="File is closed"):
        await asyncio.wait_for(file.read(), 1)


@pytest.mark.asyncio
async def test_file_of_earlier_entry_cannot_reach_a_later_one(tmp_path: Path) -> None:
    access = file_access(tmp_path / "stale.bin", create=True, exclusive=False)
    async with access as stale:
        await stale.write(b"first")

    async with access as current:
        with pytest.raises(FileException, match="File is closed"):
            await stale.write(b"overwritten")

        with pytest.raises(FileException, match="File is closed"):
            await stale.read()

        assert await current.read() == b"first"


@pytest.mark.asyncio
async def test_file_access_is_bound_to_its_event_loop(tmp_path: Path) -> None:
    access = file_access(tmp_path / "bound.bin", create=True, exclusive=False)
    async with access as file:
        failure: list[BaseException] = []

        def other_loop() -> None:
            try:
                asyncio.run(file.read())

            except BaseException as exc:
                failure.append(exc)

        await asyncio.to_thread(other_loop)

    assert len(failure) == 1
    assert isinstance(failure[0], FileException)
    assert "different event loop" in str(failure[0])


@pytest.mark.asyncio
async def test_file_access_exit_waits_for_abandoned_operation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    started = threading.Event()
    closed: list[float] = []
    finished: list[float] = []
    write = files_module._write_file_contents.__wrapped__  # ty: ignore[missing-attribute]  # noqa: SLF001

    def slow_write(file_handle: int, *, content: bytes) -> None:
        started.set()
        time.sleep(0.2)
        write(file_handle, content=content)
        finished.append(time.monotonic())

    def recording_close(file_handle: int, /) -> None:
        closed.append(time.monotonic())
        os.close(file_handle)

    monkeypatch.setattr(files_module, "_write_file_contents", files_module.asynchronous(slow_write))
    monkeypatch.setattr(files_module, "os", OSModuleStub(close=recording_close))
    access = file_access(tmp_path / "abandoned.bin", create=True, exclusive=False)
    async with access as file:
        writing = asyncio.create_task(file.write(b"data"))
        await asyncio.to_thread(started.wait, 1)
        writing.cancel()
        with pytest.raises(asyncio.CancelledError):
            await writing

    # the descriptor outlived the caller until the operation was done with it
    assert finished and closed and closed[-1] >= finished[0]
    assert (tmp_path / "abandoned.bin").read_bytes() == b"data"


@pytest.mark.skipif(sys.platform == "win32", reason="requires POSIX directory handles")
@pytest.mark.asyncio
async def test_file_access_syncs_directory_only_for_created_file(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    synced: list[int] = []

    def recording_fsync(fd: int, /) -> None:
        synced.append(fd)
        os.fsync(fd)

    monkeypatch.setattr(directories_module, "os", OSModuleStub(fsync=recording_fsync))
    path = tmp_path / "durable.bin"
    async with file_access(path, create=True, exclusive=False):
        pass

    assert len(synced) == 1
    async with file_access(path, create=True, exclusive=False):
        pass

    assert len(synced) == 1  # opening an existing file syncs nothing


@pytest.mark.asyncio
async def test_file_access_roundtrips_large_and_shrinking_content(tmp_path: Path) -> None:
    large = os.urandom(300_000)
    async with file_access(tmp_path / "large.bin", create=True, exclusive=False) as file:
        await file.write(large)
        assert await file.read() == large
        await file.write(b"short")
        assert await file.read() == b"short"


def _open_entry(access: files_module.FileAccessContext) -> files_module._FileEntry:
    entry = access._entry  # noqa: SLF001
    assert entry is not None
    return entry  # ty: ignore[invalid-explicit-return] - open, no longer opening


def _open_handle(access: files_module.FileAccessContext) -> int:
    return _open_entry(access).file_handle


def _descriptor_is_open(file_handle: int) -> bool:
    try:
        os.fstat(file_handle)

    except OSError:
        return False

    return True


@pytest.mark.asyncio
async def test_file_access_concurrent_writes_and_reads_do_not_interleave(tmp_path: Path) -> None:
    contents: list[bytes] = [bytes([index]) * (200_000 - index * 1000) for index in range(8)]
    async with file_access(tmp_path / "interleaved.bin", create=True, exclusive=False) as file:
        results = await asyncio.gather(
            *(operation for content in contents for operation in (file.write(content), file.read()))
        )

    # each read sees the write started right before it, whole
    assert results[1::2] == contents


@pytest.mark.asyncio
async def test_file_access_concurrent_reads_return_complete_content(tmp_path: Path) -> None:
    content = os.urandom(200_000)
    async with file_access(tmp_path / "concurrent.bin", create=True, exclusive=False) as file:
        await file.write(content)
        results = await asyncio.gather(*(file.read() for _ in range(16)))

    assert all(result == content for result in results)


@pytest.mark.asyncio
async def test_file_access_tracks_running_operations_until_done(tmp_path: Path) -> None:
    access = file_access(tmp_path / "tracked.bin", create=True, exclusive=False)
    async with access as file:
        await file.write(b"data")
        await file.read()
        # nothing stays referenced once the operations are done
        assert _open_entry(access).running == {}


@pytest.mark.asyncio
async def test_file_access_closes_descriptor_when_body_raises(tmp_path: Path) -> None:
    access = file_access(tmp_path / "raising.bin", create=True, exclusive=False)
    with pytest.raises(RuntimeError, match="body failed"):
        async with access:
            file_handle: int = _open_handle(access)
            raise RuntimeError("body failed")

    assert not _descriptor_is_open(file_handle)  # ty: ignore[possibly-unresolved-reference] - bound, the body raised


@pytest.mark.asyncio
async def test_file_access_rejects_second_enter_while_open(tmp_path: Path) -> None:
    access = file_access(tmp_path / "twice.bin", create=True, exclusive=False)
    async with access:
        with pytest.raises(FileException, match="already open"):
            await access.__aenter__()

    # the refused attempt left the open one intact and closable
    async with access as file:
        assert await file.read() == b""


@pytest.mark.asyncio
async def test_file_access_exit_without_enter_fails(tmp_path: Path) -> None:
    access = file_access(tmp_path / "never.bin", create=True, exclusive=False)
    with pytest.raises(FileException, match="File is closed"):
        await access.__aexit__(None, None, None)


@pytest.mark.asyncio
async def test_file_access_exit_from_different_loop_fails_and_keeps_descriptor(
    tmp_path: Path,
) -> None:
    access = file_access(tmp_path / "foreign.bin", create=True, exclusive=False)
    await access.__aenter__()
    file_handle: int = _open_handle(access)
    failure: list[BaseException] = []

    def other_loop() -> None:
        try:
            asyncio.run(access.__aexit__(None, None, None))

        except BaseException as exc:
            failure.append(exc)

    await asyncio.to_thread(other_loop)
    assert len(failure) == 1
    assert isinstance(failure[0], FileException)
    # refused without touching anything - the owning loop still closes it
    assert _descriptor_is_open(file_handle)
    await access.__aexit__(None, None, None)
    assert not _descriptor_is_open(file_handle)


def test_file_access_can_be_entered_on_another_loop_after_exit(tmp_path: Path) -> None:
    access = file_access(tmp_path / "moving.bin", create=True, exclusive=False)

    async def use(content: bytes) -> bytes:
        async with access as file:
            await file.write(content)
            return await file.read()

    assert asyncio.run(use(b"first")) == b"first"
    assert asyncio.run(use(b"second")) == b"second"


@pytest.mark.asyncio
async def test_cancelled_exit_postpones_close_until_operation_completes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    started = threading.Event()
    release = threading.Event()
    write = files_module._write_file_contents.__wrapped__  # ty: ignore[missing-attribute]  # noqa: SLF001

    def blocked_write(file_handle: int, *, content: bytes) -> None:
        started.set()
        release.wait(2)
        write(file_handle, content=content)

    monkeypatch.setattr(
        files_module,
        "_write_file_contents",
        files_module.asynchronous(blocked_write),
    )
    access = file_access(tmp_path / "postponed.bin", create=True, exclusive=False)
    file = await access.__aenter__()
    file_handle: int = _open_handle(access)
    writing = asyncio.create_task(file.write(b"payload"))
    await asyncio.to_thread(started.wait, 1)
    writing.cancel()
    with pytest.raises(asyncio.CancelledError):
        await writing

    exiting = asyncio.create_task(access.__aexit__(None, None, None))
    await asyncio.sleep(0.05)
    exiting.cancel()
    with pytest.raises(asyncio.CancelledError):
        await exiting

    # the exit gave up waiting, yet the operation still owns the descriptor
    assert _descriptor_is_open(file_handle)
    release.set()
    async with asyncio.timeout(2):
        while _descriptor_is_open(file_handle):
            await asyncio.sleep(0.01)

    assert (tmp_path / "postponed.bin").read_bytes() == b"payload"


@pytest.mark.asyncio
async def test_retry_after_abandoned_write_runs_after_it(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    started = threading.Event()
    release = threading.Event()
    write = files_module._write_file_contents.__wrapped__  # ty: ignore[missing-attribute]  # noqa: SLF001

    def first_blocked_write(file_handle: int, *, content: bytes) -> None:
        if not started.is_set():
            started.set()
            release.wait(2)

        write(file_handle, content=content)

    monkeypatch.setattr(
        files_module,
        "_write_file_contents",
        files_module.asynchronous(first_blocked_write),
    )
    async with file_access(tmp_path / "retried.bin", create=True, exclusive=False) as file:
        abandoned = asyncio.create_task(file.write(b"a" * 100_000))
        await asyncio.to_thread(started.wait, 1)
        abandoned.cancel()
        with pytest.raises(asyncio.CancelledError):
            await abandoned

        retry = asyncio.create_task(file.write(b"retry"))
        await asyncio.sleep(0.05)
        # the abandoned write still runs - the retry waits for it to finish
        assert not retry.done()
        release.set()
        await retry
        assert await file.read() == b"retry"


@pytest.mark.asyncio
async def test_reentry_does_not_wait_for_abandoned_operations_of_earlier_entry(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    started = threading.Event()
    release = threading.Event()
    write = files_module._write_file_contents.__wrapped__  # ty: ignore[missing-attribute]  # noqa: SLF001

    def blocked_write(file_handle: int, *, content: bytes) -> None:
        started.set()
        release.wait(2)
        write(file_handle, content=content)

    monkeypatch.setattr(
        files_module,
        "_write_file_contents",
        files_module.asynchronous(blocked_write),
    )
    access = file_access(tmp_path / "drained.bin", create=True, exclusive=False)
    file = await access.__aenter__()
    earlier_handle: int = _open_handle(access)
    writing = asyncio.create_task(file.write(b"payload"))
    await asyncio.to_thread(started.wait, 1)
    exiting = asyncio.create_task(access.__aexit__(None, None, None))
    await asyncio.sleep(0.05)
    exiting.cancel()
    with pytest.raises(asyncio.CancelledError):
        await exiting

    try:
        async with asyncio.timeout(1):
            async with access as again:
                # a new entry of its own - nothing of the earlier one is awaited
                assert _open_handle(access) != earlier_handle
                assert await again.read() == b""

    finally:
        release.set()

    await writing
    async with asyncio.timeout(2):
        while _descriptor_is_open(earlier_handle):
            await asyncio.sleep(0.01)


@pytest.mark.skipif(sys.platform == "win32", reason="requires POSIX file locking")
@pytest.mark.asyncio
async def test_postponed_close_releases_exclusive_lock(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    started = threading.Event()
    release = threading.Event()
    write = files_module._write_file_contents.__wrapped__  # ty: ignore[missing-attribute]  # noqa: SLF001

    def blocked_write(file_handle: int, *, content: bytes) -> None:
        started.set()
        release.wait(2)
        write(file_handle, content=content)

    monkeypatch.setattr(
        files_module,
        "_write_file_contents",
        files_module.asynchronous(blocked_write),
    )
    path = tmp_path / "locked.bin"
    access = file_access(path, create=True, exclusive=True)
    file = await access.__aenter__()
    writing = asyncio.create_task(file.write(b"x"))
    await asyncio.to_thread(started.wait, 1)
    exiting = asyncio.create_task(access.__aexit__(None, None, None))
    await asyncio.sleep(0.05)
    exiting.cancel()
    with pytest.raises(asyncio.CancelledError):
        await exiting

    writing.cancel()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await writing

    # whoever waits for the lock gets it once the postponed close has run
    async with asyncio.timeout(2):
        async with file_access(path, create=False, exclusive=True):
            pass


@pytest.mark.asyncio
async def test_abandoned_close_swallows_failures(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    started = threading.Event()
    release = threading.Event()
    write = files_module._write_file_contents.__wrapped__  # ty: ignore[missing-attribute]  # noqa: SLF001

    def blocked_write(file_handle: int, *, content: bytes) -> None:
        started.set()
        release.wait(2)
        write(file_handle, content=content)

    monkeypatch.setattr(
        files_module,
        "_write_file_contents",
        files_module.asynchronous(blocked_write),
    )
    close = files_module._close_file_handle  # noqa: SLF001
    closed = asyncio.Event()

    def failing_close(file_handle: int, *, exclusive: bool) -> None:
        close(file_handle, exclusive=exclusive)
        closed.set()
        raise FileException("closing failed")

    loop = asyncio.get_running_loop()
    reported: list[dict[str, Any]] = []
    loop.set_exception_handler(lambda _, context: reported.append(context))
    try:
        access = file_access(tmp_path / "abandoned.bin", create=True, exclusive=False)
        file = await access.__aenter__()
        monkeypatch.setattr(files_module, "_close_file_handle", failing_close)
        writing = asyncio.create_task(file.write(b"x"))
        await asyncio.to_thread(started.wait, 1)
        exiting = asyncio.create_task(access.__aexit__(None, None, None))
        await asyncio.sleep(0.05)
        exiting.cancel()
        with pytest.raises(asyncio.CancelledError):
            await exiting

        writing.cancel()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await writing

        async with asyncio.timeout(2):
            await closed.wait()

        await asyncio.sleep(0)
        # the close was postponed past its caller - nobody is left to be told it failed
        assert reported == []

    finally:
        loop.set_exception_handler(None)


@pytest.mark.asyncio
async def test_write_continues_after_partial_writes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    content: bytes = bytes(range(256)) * 8
    real_write = os.write

    def stingy_write(fd: int, data: memoryview, /) -> object:
        return real_write(fd, bytes(data[:7]))

    monkeypatch.setattr(files_module, "os", OSModuleStub(write=stingy_write))
    async with file_access(tmp_path / "partial.bin", create=True, exclusive=False) as file:
        await file.write(content)
        assert await file.read() == content


@pytest.mark.asyncio
async def test_write_fails_when_nothing_gets_written(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        files_module,
        "os",
        OSModuleStub(write=lambda fd, data: 0),
    )
    async with file_access(tmp_path / "stuck.bin", create=True, exclusive=False) as file:
        with pytest.raises(FileException, match="Failed to write file content"):
            await file.write(b"abc")


@pytest.mark.asyncio
async def test_read_assembles_content_from_short_reads(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    content = os.urandom(5000)
    real_read = os.read

    def short_read(fd: int, count: int, /) -> object:
        return real_read(fd, min(count, 999))

    def short_pread(fd: int, count: int, offset: int, /) -> object:
        # the module sees a stub, this is the real one
        return os.pread(fd, min(count, 999), offset)

    path = tmp_path / "short.bin"
    path.write_bytes(content)
    monkeypatch.setattr(files_module, "os", OSModuleStub(read=short_read, pread=short_pread))
    async with file_access(path, create=False, exclusive=False) as file:
        assert await file.read() == content
        # a range is assembled from short reads as well, and ends where it is due
        assert await file.read(start=500, length=3000) == content[500:3500]


@pytest.mark.asyncio
async def test_read_returns_content_of_file_which_changed_size(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = tmp_path / "growing.bin"
    path.write_bytes(b"a" * 10)
    real_fstat = os.fstat

    def stale_fstat(fd: int, /) -> os.stat_result:
        result = real_fstat(fd)
        with open(path, "ab") as appended:  # grows right after being measured
            appended.write(b"b" * 200_000)

        return result

    monkeypatch.setattr(files_module, "os", OSModuleStub(fstat=stale_fstat))
    handle = os.open(path, os.O_RDWR)
    try:
        content: bytes = await files_module._read_file_contents(handle, start=0, length=None)  # noqa: SLF001

    finally:
        os.close(handle)

    # the size it was measured at is only a first guess, reading goes on to EOF
    assert content == b"a" * 10 + b"b" * 200_000


@pytest.mark.asyncio
async def test_file_access_roundtrips_from_the_beginning_each_time(tmp_path: Path) -> None:
    content = os.urandom(150_000)
    async with file_access(tmp_path / "seeking.bin", create=True, exclusive=False) as file:
        await file.write(content)
        assert await file.read() == content
        await file.write(b"tiny")
        assert await file.read() == b"tiny"
        # reading again starts from the beginning each time
        assert await file.read() == b"tiny"


@pytest.mark.asyncio
async def test_file_access_missing_file_without_create_fails(tmp_path: Path) -> None:
    with pytest.raises(FileException, match="File does not exist"):
        await file_access(tmp_path / "absent.bin", create=False, exclusive=False).__aenter__()

    assert not (tmp_path / "absent.bin").exists()


@pytest.mark.asyncio
async def test_file_access_missing_directory_without_create_fails(tmp_path: Path) -> None:
    with pytest.raises(FileException, match="File does not exist"):
        await file_access(
            tmp_path / "missing" / "absent.bin", create=False, exclusive=False
        ).__aenter__()

    assert not (tmp_path / "missing").exists()


@pytest.mark.asyncio
async def test_file_access_create_keeps_existing_content(tmp_path: Path) -> None:
    path = tmp_path / "existing.bin"
    path.write_bytes(b"kept")
    async with file_access(path, create=True, exclusive=False) as file:
        assert await file.read() == b"kept"


@pytest.mark.skipif(sys.platform == "win32", reason="requires POSIX directory handles")
@pytest.mark.asyncio
async def test_file_access_create_opens_file_created_concurrently(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = tmp_path / "raced.bin"
    real_open = os.open

    def racing_open(name: str, flags: int, *arguments: int, **keywords: int) -> object:
        if flags & os.O_EXCL:
            # somebody else wins between the existence check and the creation
            path.write_bytes(b"winner")

        return real_open(name, flags, *arguments, **keywords)

    monkeypatch.setattr(directories_module, "os", OSModuleStub(open=racing_open))
    async with file_access(path, create=True, exclusive=False) as file:
        assert await file.read() == b"winner"


@pytest.mark.skipif(sys.platform == "win32", reason="requires symbolic links")
@pytest.mark.asyncio
@pytest.mark.parametrize("create", [False, True])
@pytest.mark.parametrize("dangling", [False, True])
async def test_file_access_refuses_symlink_target(
    tmp_path: Path,
    create: bool,
    dangling: bool,
) -> None:
    real = tmp_path / "real.bin"
    if not dangling:
        real.write_bytes(b"secret")

    link = tmp_path / "link.bin"
    link.symlink_to(real)
    with pytest.raises(FileException, match="symbolic link"):
        await file_access(link, create=create, exclusive=False).__aenter__()

    # nothing was created or written through the link
    assert real.read_bytes() == b"secret" if not dangling else not real.exists()


@pytest.mark.skipif(sys.platform == "win32", reason="requires symbolic links")
@pytest.mark.asyncio
async def test_file_access_refuses_symlinked_parent(tmp_path: Path) -> None:
    target = tmp_path / "elsewhere"
    target.mkdir()
    (tmp_path / "linked").symlink_to(target)
    with pytest.raises(FileException, match="symbolic link"):
        await file_access(
            tmp_path / "linked" / "file.bin", create=True, exclusive=False
        ).__aenter__()

    assert list(target.iterdir()) == []


@pytest.mark.skipif(sys.platform == "win32", reason="requires POSIX file locking")
@pytest.mark.asyncio
async def test_file_access_exclusive_lock_released_on_exit(tmp_path: Path) -> None:
    path = tmp_path / "released.bin"
    async with file_access(path, create=True, exclusive=True):
        pass

    async with asyncio.timeout(1):
        async with file_access(path, create=False, exclusive=True):
            pass


@pytest.mark.skipif(sys.platform == "win32", reason="requires POSIX entries")
@pytest.mark.parametrize("recursive", [False, True])
@pytest.mark.asyncio
async def test_traversal_leaves_out_links_and_special_entries(
    tmp_path: Path,
    recursive: bool,
) -> None:
    (tmp_path / "file.txt").write_bytes(b"x")
    (tmp_path / "dir").mkdir()
    (tmp_path / "dir" / "nested.txt").write_bytes(b"y")
    (tmp_path / "file-link").symlink_to(tmp_path / "file.txt")
    (tmp_path / "dir-link").symlink_to(tmp_path / "dir")
    (tmp_path / "broken-link").symlink_to(tmp_path / "absent")
    os.mkfifo(tmp_path / "pipe")
    paths = await files_module._traverse_path_contents(tmp_path, recursive)  # noqa: SLF001
    assert {path.name for path in paths.files} == (
        {"file.txt", "nested.txt"} if recursive else {"file.txt"}
    )
    assert {path.name for path in paths.directories} == {"dir"}


@pytest.mark.asyncio
async def test_traversal_recursive_reaches_every_depth(tmp_path: Path) -> None:
    deep = tmp_path / "a" / "b" / "c"
    deep.mkdir(parents=True)
    (tmp_path / "a" / "one.txt").write_bytes(b"1")
    (deep / "three.txt").write_bytes(b"3")
    paths = await files_module._traverse_path_contents(tmp_path, True)  # noqa: SLF001
    assert set(paths.directories) == {
        tmp_path / "a",
        tmp_path / "a" / "b",
        deep,
    }
    assert set(paths.files) == {tmp_path / "a" / "one.txt", deep / "three.txt"}
    assert len(paths.files) + len(paths.directories) == 5  # nothing listed twice


@pytest.mark.skipif(
    sys.platform == "win32" or (hasattr(os, "geteuid") and os.geteuid() == 0),
    reason="requires permissions which are enforced",
)
@pytest.mark.asyncio
async def test_traversal_reports_unreadable_subtree(tmp_path: Path) -> None:
    locked = tmp_path / "locked"
    locked.mkdir()
    (locked / "hidden.txt").write_bytes(b"x")
    locked.chmod(0)
    try:
        with pytest.raises(FileException, match="Failed to traverse directory"):
            await files_module._traverse_path_contents(tmp_path, True)  # noqa: SLF001

    finally:
        locked.chmod(0o700)


@pytest.mark.parametrize(
    ("start", "length", "expected"),
    [
        (3, 4, b"3456"),  # a range in the middle
        (7, None, b"789"),  # to the end of the file
        (0, 4, b"0123"),  # from the beginning
        (8, 5, b"89"),  # the file ends before the range does
        (10, None, b""),  # starting at the end
        (25, 3, b""),  # starting past the end
        (4, 0, b""),
        (0, None, b"0123456789"),
    ],
)
@pytest.mark.asyncio
async def test_file_read_returns_requested_range(
    tmp_path: Path,
    start: int,
    length: int | None,
    expected: bytes,
) -> None:
    path = tmp_path / "range.bin"
    path.write_bytes(b"0123456789")
    files_access = Files()
    async with ctx.scope(
        "file-range",
        files_access,
        disposables=(files_access.access(path),),
    ):
        assert await File.read(start=start, length=length) == expected


@pytest.mark.asyncio
async def test_file_read_start_only_and_length_only(tmp_path: Path) -> None:
    content = os.urandom(200_000)
    path = tmp_path / "large-range.bin"
    path.write_bytes(content)
    async with file_access(path, create=False, exclusive=False) as file:
        assert await file.read(start=150_000) == content[150_000:]
        assert await file.read(length=100_000) == content[:100_000]
        # spanning more than a single chunk
        assert await file.read(start=1, length=199_998) == content[1:199_999]


@pytest.mark.parametrize(
    ("start", "cause"),
    [
        (-1, OSError),
        # far before the beginning - rejected without sizing a buffer by it
        (-(10**15), OSError),
        (2**64, OverflowError),
    ],
)
@pytest.mark.asyncio
async def test_file_read_translates_invalid_start(
    tmp_path: Path,
    start: int,
    cause: type[Exception],
) -> None:
    path = tmp_path / "invalid-start.bin"
    path.write_bytes(b"content")
    async with file_access(path, create=False, exclusive=False) as file:
        with pytest.raises(FileException, match="Failed to read file content") as exc_info:
            await file.read(start=start)

        assert type(exc_info.value.__cause__) is cause
        # the file stays usable after a rejected range
        assert await file.read() == b"content"


@pytest.mark.parametrize("length", [-1, -(2**64)])
@pytest.mark.asyncio
async def test_file_read_translates_negative_length(
    tmp_path: Path,
    length: int,
) -> None:
    path = tmp_path / "negative-length.bin"
    path.write_bytes(b"content")
    async with file_access(path, create=False, exclusive=False) as file:
        with pytest.raises(FileException, match="Failed to read file content") as exc_info:
            await file.read(start=2, length=length)

        assert isinstance(exc_info.value.__cause__, OSError | OverflowError)


@pytest.mark.asyncio
async def test_file_read_ranges_interleaved_with_writes(tmp_path: Path) -> None:
    contents: list[bytes] = [bytes([index]) * (1000 + index * 70_000) for index in range(6)]
    async with file_access(tmp_path / "interleaved.bin", create=True, exclusive=False) as file:
        results = await asyncio.gather(
            *(
                operation
                for content in contents
                for operation in (
                    file.write(content),
                    file.read(start=500, length=1000),
                    file.read(start=len(content) - 10),
                    file.read(),
                )
            )
        )

    for index, content in enumerate(contents):
        _, middle, tail, whole = results[index * 4 : index * 4 + 4]
        assert middle == content[500:1500]
        assert tail == content[-10:]
        assert whole == content


@pytest.mark.asyncio
async def test_file_read_range_without_pread(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def unavailable_pread(fd: int, count: int, offset: int, /) -> bytes:
        raise AssertionError("pread used where it is unavailable")

    content = os.urandom(150_000)
    path = tmp_path / "seeking-range.bin"
    path.write_bytes(content)
    async with file_access(path, create=False, exclusive=False) as file:
        monkeypatch.setattr(files_module, "sys", SimpleNamespace(platform="win32"))
        monkeypatch.setattr(files_module, "os", OSModuleStub(pread=unavailable_pread))
        assert await file.read(start=100, length=50) == content[100:150]
        assert await file.read(start=149_990) == content[149_990:]
        assert await file.read(start=1, length=140_000) == content[1:140_001]
        assert await file.read(start=200_000, length=5) == b""
        assert await file.read(length=0) == b""
        assert await file.read() == content
        with pytest.raises(FileException, match="Failed to read file content"):
            await file.read(start=-1)

        with pytest.raises(FileException, match="Failed to read file content"):
            await file.read(length=-1)


def test_paths_is_state_of_path_tuples(tmp_path: Path) -> None:
    first = tmp_path / "a.txt"
    second = Path("relative") / "b.txt"
    nested = tmp_path / "nested"
    paths = files_module.Paths(
        files=[first, second],
        directories=[nested],
    )

    assert paths.files == (first, second)
    assert paths.directories == (nested,)
    assert json.loads(paths.to_json()) == {
        "files": [first.as_posix(), second.as_posix()],
        "directories": [nested.as_posix()],
    }
    assert files_module.Paths.from_json(paths.to_json()) == paths
    assert files_module.Paths.from_mapping(paths.to_mapping()) == paths
    assert paths.updating(files=()).files == ()


@pytest.mark.asyncio
async def test_traversal_returns_paths_state(tmp_path: Path) -> None:
    (tmp_path / "file.txt").write_bytes(b"x")
    (tmp_path / "dir").mkdir()
    paths = await files_module._traverse_path_contents(tmp_path, False)  # noqa: SLF001

    assert isinstance(paths, files_module.Paths)
    assert paths.files == (tmp_path / "file.txt",)
    assert paths.directories == (tmp_path / "dir",)


@pytest.mark.skipif(sys.platform == "win32", reason="requires pread")
@pytest.mark.asyncio
async def test_read_of_large_file_requests_at_most_int_max_bytes_at_once(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    requested: list[int] = []

    def large_fstat(fd: int, /) -> SimpleNamespace:
        return SimpleNamespace(st_size=2**32)

    def limited_pread(fd: int, count: int, offset: int, /) -> object:
        # as on macOS, which rejects a count above INT_MAX instead of clamping it
        if count > 2**31 - 1:
            raise OSError(22, "Invalid argument")

        requested.append(count)
        # a short read - no buffer of the requested size is ever allocated
        return os.pread(fd, min(count, 1024), offset)

    path = tmp_path / "large.bin"
    path.write_bytes(b"content")
    monkeypatch.setattr(files_module, "os", OSModuleStub(fstat=large_fstat, pread=limited_pread))
    handle = os.open(path, os.O_RDWR)
    try:
        content: bytes = await files_module._read_file_contents(handle, start=0, length=None)  # noqa: SLF001

    finally:
        os.close(handle)

    assert content == b"content"
    assert requested[0] == 2**31 - 1


@pytest.mark.skipif(sys.platform == "win32", reason="requires POSIX directory handles")
@pytest.mark.parametrize(
    ("create", "message"),
    [(False, "File does not exist"), (True, "Failed to open file")],
)
@pytest.mark.asyncio
async def test_file_access_translates_a_missing_working_directory(
    create: bool,
    message: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def removed_getcwd() -> str:
        raise FileNotFoundError(2, "No such file or directory")

    monkeypatch.setattr(files_module, "os", OSModuleStub(getcwd=removed_getcwd))
    with pytest.raises(FileException, match=message) as caught:
        async with file_access("relative.bin", create=create, exclusive=False):
            pass

    assert isinstance(caught.value.__cause__, FileNotFoundError)


@pytest.mark.asyncio
async def test_directory_access_creates_reads_and_writes_a_file_by_name(tmp_path: Path) -> None:
    directory = Directory(tmp_path)
    access = directory.access("data.bin", create=True)
    assert access.path == tmp_path / "data.bin"
    async with access as file:
        assert file.path == tmp_path / "data.bin"
        await file.write(b"0123456789")
        assert await file.read() == b"0123456789"
        assert await file.read(start=3) == b"3456789"
        assert await file.read(length=4) == b"0123"
        assert await file.read(start=2, length=5) == b"23456"

    async with directory.access("data.bin") as file:
        await file.write(b"new")

    assert (tmp_path / "data.bin").read_bytes() == b"new"


@pytest.mark.asyncio
async def test_directory_access_through_the_context(tmp_path: Path) -> None:
    async with ctx.scope("directory-access", Directory(tmp_path)):
        async with Directory.access("nested/data.bin", create=True) as file:
            await file.write(b"through the context")

        async with Directory.access("nested/data.bin") as file:
            assert await file.read() == b"through the context"
            assert await file.read(start=8) == b"the context"

    assert (tmp_path / "nested" / "data.bin").read_bytes() == b"through the context"


@pytest.mark.asyncio
async def test_directory_access_creates_parents_with_the_requested_mode(
    pinned_umask: None,
    tmp_path: Path,
) -> None:
    async with Directory(tmp_path).access("a/b/c.bin", create=True, mode=0o640) as file:
        await file.write(b"x")

    assert_permissions(tmp_path / "a" / "b" / "c.bin", 0o640)
    if sys.platform != "win32":
        assert_permissions(tmp_path / "a", 0o750)
        assert_permissions(tmp_path / "a" / "b", 0o750)


@pytest.mark.parametrize("name", ["missing.bin", "missing/file.bin"])
@pytest.mark.asyncio
async def test_directory_access_without_create_creates_nothing(name: str, tmp_path: Path) -> None:
    with pytest.raises(FileException, match="File does not exist"):
        async with Directory(tmp_path).access(name):
            pass

    assert list(tmp_path.iterdir()) == []


@pytest.mark.skipif(sys.platform == "win32", reason="requires POSIX symlinks")
@pytest.mark.parametrize("create", [False, True])
@pytest.mark.asyncio
async def test_directory_access_refuses_symbolic_links(create: bool, tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    planted = outside / "planted.txt"
    planted.write_text("outside")
    root = tmp_path / "root"
    root.mkdir()
    (root / "dir").symlink_to(outside)
    (root / "file").symlink_to(planted)
    directory = Directory(root)
    for name, refused in (
        ("dir/planted.txt", "Directory is a symbolic link"),
        ("dir/new.txt", "Directory is a symbolic link"),
        ("file", "File is a symbolic link"),
    ):
        with pytest.raises(FileException, match=refused):
            async with directory.access(name, create=create) as file:
                await file.write(b"redirected")

    # the path of the directory itself is walked the same way
    (tmp_path / "linked").symlink_to(root)
    with pytest.raises(FileException, match="Directory is a symbolic link"):
        async with Directory(tmp_path / "linked").access("new.txt", create=create):
            pass

    assert sorted(entry.name for entry in outside.iterdir()) == ["planted.txt"]
    assert planted.read_text() == "outside"
    assert sorted(entry.name for entry in root.iterdir()) == ["dir", "file"]


@pytest.mark.parametrize(
    "name",
    [
        "../x",
        "a/../../x",
        "a/..",
        "..",
        "/etc/passwd",
        "//x",
        "",
        "a/",
        "./x",
        "a//b",
        "a/./b",
        ".",
        "...",
        ".. ",
    ],
)
def test_directory_access_refuses_names_leaving_the_directory_when_called(
    name: str,
    tmp_path: Path,
) -> None:
    accessed: list[Path | str] = []

    def accessing(path: Path | str, create: bool, exclusive: bool, mode: int) -> FileAccess:
        accessed.append(path)
        raise AssertionError("never reached")

    with pytest.raises(FileException, match="expected a relative path"):
        Directory(tmp_path, accessing=accessing).access(name, create=True)

    assert accessed == []


@pytest.mark.asyncio
async def test_directory_access_name_refused_by_the_platform_fails_on_entering(
    tmp_path: Path,
) -> None:
    access = Directory(tmp_path).access("x\0y", create=True)
    with pytest.raises(FileException, match="Invalid file path") as raised:
        async with access:
            pass

    assert isinstance(raised.value.__cause__, ValueError)
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize(
    "name",
    [
        "x\0y",
        "x\0y/file",
        pytest.param(
            "\ud800",
            marks=pytest.mark.skipif(
                sys.platform == "win32", reason="a lone surrogate is a valid name on Windows"
            ),
        ),
    ],
)
@pytest.mark.parametrize("create", [False, True])
@pytest.mark.parametrize(
    "handles",
    [
        pytest.param(
            True,
            marks=pytest.mark.skipif(
                sys.platform == "win32", reason="Windows opens through the path alone"
            ),
        ),
        False,
    ],
)
@pytest.mark.asyncio
async def test_file_access_path_refused_by_the_platform_is_a_file_exception(
    name: str,
    create: bool,
    handles: bool,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # with directory handles, and through the path as where they are unavailable
    monkeypatch.setattr(files_module, "DIRECTORY_HANDLES", handles)
    with pytest.raises(FileException, match="Invalid file path") as raised:
        async with Files().access(tmp_path / name, create=create):
            pass

    assert isinstance(raised.value.__cause__, ValueError)
    assert list(tmp_path.iterdir()) == []


@pytest.mark.skipif(sys.platform == "win32", reason="counts descriptors through /dev/fd")
@pytest.mark.asyncio
async def test_file_access_entered_concurrently_opens_once(tmp_path: Path) -> None:
    access = file_access(tmp_path / "raced.bin", create=True, exclusive=False)
    opened = len(os.listdir("/dev/fd"))
    first, second = await asyncio.gather(
        access.__aenter__(),
        access.__aenter__(),
        return_exceptions=True,
    )
    assert isinstance(first, File)
    assert isinstance(second, FileException)
    assert "already open" in str(second)
    file_handle: int = _open_handle(access)
    await access.__aexit__(None, None, None)
    assert not _descriptor_is_open(file_handle)
    assert len(os.listdir("/dev/fd")) == opened


@pytest.mark.parametrize("failure", ["missing", "cancelled"])
@pytest.mark.asyncio
async def test_file_access_failed_entering_releases_its_claim(
    failure: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = tmp_path / "late.bin"
    access = file_access(path, create=False, exclusive=False)
    if failure == "missing":
        with pytest.raises(FileException, match="File does not exist"):
            await access.__aenter__()

    else:
        started = threading.Event()
        release = threading.Event()
        # the opener the platform uses, relative to directory handles or through the full path
        open_file = (
            files_module._open_file  # noqa: SLF001
            if files_module.DIRECTORY_HANDLES
            else files_module._open_file_path  # noqa: SLF001
        )

        def blocked_open_file(
            path: Path,
            /,
            **arguments: Any,  # noqa: ANN401 - handed over as received
        ) -> int:
            started.set()
            release.wait(5)
            return open_file(path, **arguments)

        monkeypatch.setattr(files_module, open_file.__name__, blocked_open_file)
        path.write_bytes(b"")
        entering = asyncio.create_task(access.__aenter__())
        assert await asyncio.to_thread(started.wait, 2)
        entering.cancel()
        with pytest.raises(asyncio.CancelledError):
            await entering

        release.set()
        monkeypatch.undo()

    path.write_bytes(b"present")
    async with asyncio.timeout(2):
        async with access as file:
            assert await file.read() == b"present"


def test_directory_access_passes_the_joined_path_to_its_backend(tmp_path: Path) -> None:
    accessed: list[tuple[Path | str, bool, bool, int]] = []
    opened = file_access(tmp_path / "unused", create=False, exclusive=False)

    def accessing(path: Path | str, create: bool, exclusive: bool, mode: int) -> FileAccess:
        accessed.append((path, create, exclusive, mode))
        return opened

    directory = Directory(tmp_path, accessing=accessing)
    assert directory.access("a/b.bin") is opened
    assert directory.access("c.bin", create=True, exclusive=True, mode=0o640) is opened
    assert accessed == [
        (tmp_path / "a" / "b.bin", False, False, 0o600),
        (tmp_path / "c.bin", True, True, 0o640),
    ]


@pytest.mark.skipif(sys.platform == "win32", reason="requires POSIX file locking")
@pytest.mark.asyncio
async def test_directory_access_exclusive_lock_waits_for_release(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    directory = Directory(tmp_path)
    acquired: list[str] = []
    blocked = asyncio.Event()
    flock = files_module.flock

    def observed_flock(file_handle: int, operation: int, /) -> None:
        try:
            flock(file_handle, operation)

        except BlockingIOError:
            blocked.set()  # held by the other access - waited for from here on
            raise

    monkeypatch.setattr(files_module, "flock", observed_flock)

    async def second() -> None:
        async with directory.access("locked.bin", create=True, exclusive=True):
            acquired.append("second")

    async with directory.access("locked.bin", create=True, exclusive=True):
        waiting = asyncio.create_task(second())
        # opened, and waiting for the lock
        await asyncio.wait_for(blocked.wait(), 2)
        assert acquired == []
        acquired.append("first")

    await asyncio.wait_for(waiting, 1)
    assert acquired == ["first", "second"]


@pytest.mark.parametrize(
    ("name", "parts"),
    [
        ("a", ("a",)),
        ("a/b/c", ("a", "b", "c")),
        # a separator on Windows only
        ("a\\b", ("a", "b") if sys.platform == "win32" else ("a\\b",)),
        ("a..b", ("a..b",)),
        (".a", (".a",)),
        ("a.", ("a.",)),
        ("a /b", ("a ", "b")),
    ],
)
def test_relative_parts_split_on_the_separator_as_given(name: str, parts: tuple[str, ...]) -> None:
    assert directories_module.relative_parts(name) == parts


@pytest.mark.parametrize("name", ["/a", "//a", "///a", "..", "../a", "a/..", "a/../b"])
def test_relative_parts_refuse_names_leaving_the_directory(name: str) -> None:
    with pytest.raises(FileException, match="expected a relative path"):
        directories_module.relative_parts(name)


@pytest.mark.parametrize(
    "name",
    ["", "a/", "a//b", "./a", "a/./b", "a/.", ".", "...", ".. ", " ", "a/ ./b", "a/.. /b"],
)
def test_relative_parts_refuse_empty_and_dot_only_components(name: str) -> None:
    with pytest.raises(FileException, match="no empty or dot-only component") as raised:
        directories_module.relative_parts(name)

    assert repr(name) in str(raised.value)


def windows_relative_parts(
    name: str,
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[str, ...]:
    with monkeypatch.context() as patched:
        patched.setattr(directories_module, "os", OSModuleStub(sep="\\", altsep="/", path=ntpath))
        return directories_module.relative_parts(name)


@pytest.mark.parametrize(
    ("name", "parts"),
    [
        ("a", ("a",)),
        ("a\\b/c", ("a", "b", "c")),
        ("a/b", ("a", "b")),
        ("a.b\\c d", ("a.b", "c d")),
        ("a..b/.c", ("a..b", ".c")),
    ],
)
@pytest.mark.parametrize("base", ["data", "C:\\base", "C:base", "\\\\server\\share\\base"])
def test_relative_parts_split_on_every_windows_separator_and_stay_within(
    name: str,
    parts: tuple[str, ...],
    base: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    accepted = windows_relative_parts(name, monkeypatch)
    assert accepted == parts
    # joined as Directory.access joins it - every part one more component of the base
    joined = PureWindowsPath(base).joinpath(*accepted)
    assert joined.is_relative_to(PureWindowsPath(base))
    assert joined.parts == (*PureWindowsPath(base).parts, *parts)


@pytest.mark.parametrize(
    "name",
    [
        "C:x",
        "C:\\x",
        "C:/x",
        "c:",
        "\\x",
        "/x",
        "\\\\server\\share\\x",
        "//server/share/x",
        "\\\\?\\C:\\x",
        "..",
        "..\\x",
        "a\\..",
        "a/..\\b",
        "a\\../b",
        "x/C:y",
        "x\\C:\\y",
        "x/C:secrets.env",
        "a/b:stream",
        "./C:/o",
    ],
)
def test_relative_parts_refuse_windows_drives_roots_and_parents(
    name: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with pytest.raises(FileException, match="expected a relative path"):
        windows_relative_parts(name, monkeypatch)


@pytest.mark.parametrize(
    "name",
    ["a\\\\b", "a/", "a\\", ".. ", "...", ". ", "a/./b", "a\\.\\b", "a//b", ".\\x", "a/... /b"],
)
def test_relative_parts_refuse_windows_empty_and_dot_only_components(
    name: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with pytest.raises(FileException, match="no empty or dot-only component"):
        windows_relative_parts(name, monkeypatch)
