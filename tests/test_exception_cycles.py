import asyncio
import errno
import gc
import logging
import os
import sys
import tempfile
import threading
from collections.abc import AsyncGenerator, Callable, Coroutine
from contextlib import asynccontextmanager
from pathlib import Path
from types import FrameType, TracebackType
from typing import Any

import pytest

import haiway
from haiway import TemporaryDirectory
from haiway.context.disposables import ContextDisposables, Disposables
from haiway.helpers import FileException, SubprocessException
from haiway.helpers import files as files_module
from haiway.helpers import processes as processes_module
from haiway.helpers import temporary as temporary_module
from haiway.utils.exceptions import raise_collected
from tests.test_subprocess import (
    GRANDCHILD,
    SLEEPING,
    inspectable,
    kill,
    python,
    signalled,
    unstoppable,
)

# An exception kept by a local of a frame it was raised through refers to itself through
# its traceback: the frame, the exception and all they reach outlive it until a gc pass.
# Each scenario raises through haiway and drops what it caught - nothing of haiway may be
# left for the collector.

HAIWAY: str = os.path.dirname(haiway.__file__)


class Failure(Exception):
    pass


@asynccontextmanager
async def leaving_no_cycles() -> AsyncGenerator[None]:
    enabled: bool = gc.isenabled()
    gc.disable()
    gc.collect()
    # pytest keeps every log record and the exception it carries - a cycle reachable from
    # one would go unnoticed
    logging.disable(logging.CRITICAL)
    try:
        yield
        # the step which resumed the caller holds the task it awaited until it ends
        await asyncio.sleep(0)
        gc.set_debug(gc.DEBUG_SAVEALL)
        gc.collect()
        cyclic: list[str] = sorted(
            {
                garbage.f_code.co_qualname
                for garbage in gc.garbage
                if isinstance(garbage, FrameType) and garbage.f_code.co_filename.startswith(HAIWAY)
            }
        )
        assert not cyclic, f"left for the collector: {', '.join(cyclic)}"

    finally:
        logging.disable(logging.NOTSET)
        gc.set_debug(0)
        gc.garbage.clear()
        if enabled:
            gc.enable()


async def raised(
    scenario: Callable[[], Coroutine[Any, Any, None]],
    expected: type[BaseException],
    /,
) -> None:
    # run as a task of its own, dropped before the check - the task keeps what it raised
    running: asyncio.Task[None] = asyncio.create_task(scenario())
    try:
        await running

    except expected:
        pass  # dropped here, unlike pytest.raises which keeps it

    else:
        pytest.fail(f"{expected.__name__} not raised")

    finally:
        del running


def cancel_others(known: set[asyncio.Task[Any]], /, *running: asyncio.Task[Any]) -> None:
    # as a loop shutting down cancels every task - in a frame of its own, the loop variable
    # would otherwise keep the last task alive past the check
    for task in asyncio.all_tasks() - known - {*running, asyncio.current_task()}:
        task.cancel()


class Disposal:
    def __init__(
        self,
        *,
        entering: Callable[[], BaseException] | None = None,
        exiting: Callable[[], BaseException] | None = None,
        blocking: asyncio.Event | None = None,
    ) -> None:
        # made when raised - an exception kept here would keep everything alive
        self.entering: Callable[[], BaseException] | None = entering
        self.exiting: Callable[[], BaseException] | None = exiting
        self.blocking: asyncio.Event | None = blocking
        self.disposing: asyncio.Event = asyncio.Event()

    async def __aenter__(self) -> tuple[()]:
        if self.entering is not None:
            raise self.entering()

        return ()

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        self.disposing.set()
        if self.blocking is not None:
            await self.blocking.wait()

        if self.exiting is not None:
            raise self.exiting()


class Reraising:
    async def __aenter__(self) -> tuple[()]:
        return ()

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        try:
            if exc_val is not None:
                raise exc_val

        finally:
            del exc_val  # its traceback holds this frame - the cycle would be of this test


class FailingSynchronously:
    async def __aenter__(self) -> tuple[()]:
        return ()

    def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> Coroutine[Any, Any, None]:
        raise Failure("disposal")


@pytest.mark.asyncio
async def test_raise_collected_single() -> None:
    async with leaving_no_cycles():
        try:
            raise_collected((Failure(),), message="errors")

        except Failure:
            pass


@pytest.mark.asyncio
async def test_disposables_exit_failure() -> None:
    async def scenario() -> None:
        async with Disposables((Disposal(exiting=Failure),)):
            pass

    async with leaving_no_cycles():
        await raised(scenario, Failure)


@pytest.mark.asyncio
async def test_context_disposables_exit_failure() -> None:
    async def scenario() -> None:
        async with ContextDisposables.of(Disposal(exiting=Failure)):
            pass

    async with leaving_no_cycles():
        await raised(scenario, Failure)


@pytest.mark.asyncio
async def test_disposables_exit_reraised() -> None:
    async def scenario() -> None:
        async with Disposables((Reraising(),)):
            raise Failure()

    async with leaving_no_cycles():
        await raised(scenario, Failure)


@pytest.mark.asyncio
async def test_context_disposables_exit_reraised() -> None:
    async def scenario() -> None:
        async with ContextDisposables.of(Reraising()):
            raise Failure()

    async with leaving_no_cycles():
        await raised(scenario, Failure)


@pytest.mark.asyncio
@pytest.mark.parametrize("failing", [False, True])
async def test_disposables_exit_cancelled(failing: bool) -> None:
    release = asyncio.Event()
    disposal = Disposal(exiting=Failure if failing else None, blocking=release)

    async def scenario() -> None:
        async with Disposables((disposal,)):
            pass

    async with leaving_no_cycles():
        running: asyncio.Task[None] = asyncio.create_task(scenario())
        await disposal.disposing.wait()
        running.cancel()
        await asyncio.sleep(0)
        release.set()
        try:
            await running

        except asyncio.CancelledError:
            pass

        del running


@pytest.mark.asyncio
async def test_disposables_preparation_failure() -> None:
    async def scenario() -> None:
        async with Disposables((Disposal(), Disposal(entering=Failure))):
            pass

    async with leaving_no_cycles():
        await raised(scenario, Failure)


@pytest.mark.asyncio
async def test_disposables_preparation_cleanup_failure() -> None:
    async def scenario() -> None:
        async with Disposables((FailingSynchronously(), Disposal(entering=Failure))):
            pass

    async with leaving_no_cycles():
        await raised(scenario, Failure)


@pytest.mark.asyncio
async def test_disposables_preparation_cleanup_cancelled_itself() -> None:
    known: set[asyncio.Task[Any]] = asyncio.all_tasks()
    blocked = Disposal(blocking=asyncio.Event())

    async def scenario() -> None:
        async with Disposables((blocked, Disposal(entering=Failure))):
            pass

    async with leaving_no_cycles():
        running: asyncio.Task[None] = asyncio.create_task(scenario())
        await blocked.disposing.wait()
        cancel_others(known, running)  # the cleanup itself
        try:
            await running

        except asyncio.CancelledError:
            pass

        del running


@pytest.mark.asyncio
async def test_subprocess_start_failure() -> None:
    async def scenario() -> None:
        async with haiway.Subprocess.running("/no/such/program", environment={}, directory="."):
            pass

    async with leaving_no_cycles():
        await raised(scenario, SubprocessException)


@pytest.mark.asyncio
async def test_subprocess_stop_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    unstoppable(monkeypatch)
    pids: list[int] = []

    async def scenario() -> None:
        async with python(SLEEPING, grace=0.05) as process:
            pids.append(process.pid)

    try:
        async with leaving_no_cycles():
            await raised(scenario, SubprocessException)

    finally:
        for pid in pids:
            kill(pid)


@inspectable
@pytest.mark.asyncio
async def test_subprocess_descendants_kill_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    def failing(*args: Any) -> int:
        raise OSError(errno.EIO, "Input/output error")

    monkeypatch.setattr(processes_module, "_kill_verified", failing)
    pids: list[int] = []

    async def scenario() -> None:
        async with python(GRANDCHILD.format(after=SLEEPING), grace=0.5) as process:
            pids.append(process.pid)
            pids.append(int(await process.stdout.readline()))  # a descendant to kill

    try:
        async with leaving_no_cycles():
            await raised(scenario, SubprocessException)

    finally:
        for pid in pids:
            kill(pid)


@inspectable
@pytest.mark.asyncio
async def test_subprocess_descendants_kill_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    release = threading.Event()

    def blocked(*args: Any) -> Any:
        release.wait(5)  # past the grace, released once the stop gave up on it
        raise OSError(errno.EIO, "Input/output error")

    monkeypatch.setattr(processes_module, "_kill_verified", blocked)
    pids: list[int] = []

    async def scenario() -> None:
        async with python(GRANDCHILD.format(after=SLEEPING), grace=0.3) as process:
            pids.append(process.pid)
            pids.append(int(await process.stdout.readline()))  # a descendant to kill

    try:
        async with leaving_no_cycles():
            await raised(scenario, SubprocessException)

    finally:
        release.set()
        for pid in pids:
            kill(pid)


@inspectable
@pytest.mark.asyncio
async def test_subprocess_discovery_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    def failing(markers: frozenset[str]) -> Any:
        raise OSError(errno.EIO, "Input/output error")

    monkeypatch.setattr(processes_module, "_table", failing)
    pids: list[int] = []
    try:
        async with leaving_no_cycles():
            async with python(SLEEPING, grace=0.5) as process:
                pids.append(process.pid)
                await process.snapshot()

    finally:
        for pid in pids:
            kill(pid)


@pytest.mark.asyncio
async def test_subprocess_start_cancelled(monkeypatch: pytest.MonkeyPatch) -> None:
    started = asyncio.Event()
    release = asyncio.Event()
    original = processes_module.create_subprocess_exec
    pids: list[int] = []

    async def delayed(*args: Any, **kwargs: Any) -> asyncio.subprocess.Process:
        process = await original(*args, **kwargs)
        pids.append(process.pid)
        started.set()
        await release.wait()
        return process

    monkeypatch.setattr(processes_module, "create_subprocess_exec", delayed)
    try:
        async with leaving_no_cycles():
            entering: asyncio.Task[Any] = asyncio.create_task(
                python(SLEEPING, grace=0.5).__aenter__()
            )
            await started.wait()
            entering.cancel()
            release.set()
            try:
                await entering

            except asyncio.CancelledError:
                pass

            del entering

    finally:
        for pid in pids:
            kill(pid)


@pytest.mark.asyncio
async def test_subprocess_stop_cancelled(monkeypatch: pytest.MonkeyPatch) -> None:
    terminating = signalled(monkeypatch, deliver=False)
    entered = asyncio.Event()
    pids: list[int] = []

    async def scenario() -> None:
        async with python(SLEEPING, grace=0.2) as process:
            pids.append(process.pid)
            entered.set()

    try:
        async with leaving_no_cycles():
            running: asyncio.Task[None] = asyncio.create_task(scenario())
            await terminating.wait()  # stopping
            running.cancel()
            try:
                await running

            except asyncio.CancelledError:
                pass

            del running

    finally:
        for pid in pids:
            kill(pid)


@pytest.mark.asyncio
async def test_temporary_directory_creation_failure(tmp_path: Path) -> None:
    async def scenario() -> None:
        async with TemporaryDirectory.prepared(prefix="x\0y", parent=tmp_path):
            pass

    async with leaving_no_cycles():
        await raised(scenario, FileException)


@pytest.mark.asyncio
async def test_temporary_directory_creation_cancelled(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    creating = threading.Event()
    release = threading.Event()

    def slow_mkdtemp(*, prefix: str, **options: Path | None) -> str:
        result: str = tempfile.mkdtemp(prefix=prefix, dir=options["dir"])
        creating.set()
        release.wait(5)  # held until cancelled
        return result

    monkeypatch.setattr(temporary_module, "mkdtemp", slow_mkdtemp)

    async def scenario() -> None:
        async with TemporaryDirectory.prepared(parent=tmp_path):
            pass

    try:
        async with leaving_no_cycles():
            running: asyncio.Task[None] = asyncio.create_task(scenario())
            assert await asyncio.to_thread(creating.wait, 5)
            running.cancel()
            release.set()
            try:
                await running

            except asyncio.CancelledError:
                pass

            else:
                pytest.fail("CancelledError not raised")

            finally:
                del running

    finally:
        release.set()


@pytest.mark.asyncio
async def test_temporary_directory_write_failure(tmp_path: Path) -> None:
    async def scenario() -> None:
        async with TemporaryDirectory.prepared(parent=tmp_path) as directory:
            await directory.write("file.txt", "content")
            await directory.write("file.txt", "content")

    async with leaving_no_cycles():
        await raised(scenario, FileException)


@pytest.mark.asyncio
async def test_temporary_directory_write_cancelled(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    known: set[asyncio.Task[Any]] = asyncio.all_tasks()
    started = threading.Event()
    release = threading.Event()
    original = temporary_module._write_all  # pyright: ignore[reportPrivateUsage]

    def slow(handle: int, content: bytes | memoryview, /) -> None:
        started.set()
        release.wait(5)  # held until cancelled
        original(handle, content)

    monkeypatch.setattr(temporary_module, "_write_all", slow)

    async def scenario() -> None:
        async with TemporaryDirectory.prepared(parent=tmp_path) as directory:
            await directory.write("file.txt", "content")

    try:
        async with leaving_no_cycles():
            running: asyncio.Task[None] = asyncio.create_task(scenario())
            assert await asyncio.to_thread(started.wait, 5)
            cancel_others(known, running)  # the operation itself, its waiter left alone
            release.set()
            try:
                await running

            except asyncio.CancelledError:
                pass

            else:
                pytest.fail("CancelledError not raised")

            finally:
                del running

    finally:
        release.set()


@pytest.mark.asyncio
async def test_temporary_directory_executor_unavailable(tmp_path: Path) -> None:
    await asyncio.get_running_loop().shutdown_default_executor()

    async def scenario() -> None:
        async with TemporaryDirectory.prepared(parent=tmp_path):
            pass

    async with leaving_no_cycles():
        await raised(scenario, FileException)


@pytest.mark.asyncio
async def test_temporary_directory_removal_cancelled(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    removing = threading.Event()
    release = threading.Event()
    original = temporary_module._remove_contents  # pyright: ignore[reportPrivateUsage]

    def slow(handle: int, /) -> None:
        removing.set()
        release.wait(5)  # held until cancelled
        original(handle)

    monkeypatch.setattr(temporary_module, "_remove_contents", slow)

    async def scenario() -> None:
        async with TemporaryDirectory.prepared(parent=tmp_path):
            pass

    try:
        async with leaving_no_cycles():
            running: asyncio.Task[None] = asyncio.create_task(scenario())
            assert await asyncio.to_thread(removing.wait, 5)
            running.cancel()
            release.set()
            try:
                await running

            except asyncio.CancelledError:
                pass

            else:
                pytest.fail("CancelledError not raised")

            finally:
                del running

    finally:
        release.set()


@pytest.mark.skipif(sys.platform == "win32", reason="requires POSIX file locking")
@pytest.mark.asyncio
async def test_file_unlock_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    original = files_module.flock

    def flock(file_handle: int, operation: int, /) -> None:
        if operation == files_module.LOCK_UN:
            raise OSError("unlock failed")

        original(file_handle, operation)

    monkeypatch.setattr(files_module, "flock", flock)

    async def scenario() -> None:
        async with files_module.FileAccessContext(
            tmp_path / "file.bin",
            lambda: files_module._opened_file_handle(  # pyright: ignore[reportPrivateUsage]
                tmp_path / "file.bin", create=True, mode=0o600
            ),
            exclusive=True,
        ):
            pass

    async with leaving_no_cycles():
        await raised(scenario, FileException)


@pytest.mark.asyncio
async def test_file_open_failure(tmp_path: Path) -> None:
    async def scenario() -> None:
        async with files_module._file_access(  # pyright: ignore[reportPrivateUsage]
            tmp_path / "missing.bin", create=False, exclusive=False, mode=0o600
        ):
            pass

    async with leaving_no_cycles():
        await raised(scenario, FileException)


@pytest.mark.asyncio
async def test_file_read_failure(tmp_path: Path) -> None:
    async def scenario() -> None:
        async with files_module._file_access(  # pyright: ignore[reportPrivateUsage]
            tmp_path / "file.bin", create=True, exclusive=False, mode=0o600
        ) as file:
            await file.read(start=-1)  # refused by the platform

    async with leaving_no_cycles():
        await raised(scenario, FileException)
