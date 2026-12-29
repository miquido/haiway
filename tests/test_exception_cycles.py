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
from typing import Any, Never

import pytest

import haiway
from haiway import (
    AsyncQueue,
    AsyncStream,
    JobException,
    Jobs,
    State,
    TemporaryDirectory,
    ctx,
    timeout,
)
from haiway.context import disposables as disposables_module
from haiway.context.disposables import ContextDisposables, Disposables
from haiway.context.jobs import InMemoryJobsStore, JobClaim, JobRequest
from haiway.context.tasks import ContextTaskGroup
from haiway.helpers import FileException, SubprocessException
from haiway.helpers import files as files_module
from haiway.helpers import processes as processes_module
from haiway.helpers import temporary as temporary_module
from haiway.utils.exceptions import raise_collected
from tests.job_helpers import MemoryStore
from tests.process_helpers import (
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

# the same platform limits as tests/test_subprocess.py and tests/test_temporary_directory.py
posix_processes = pytest.mark.skipif(sys.platform == "win32", reason="requires POSIX")
directory_handles = pytest.mark.skipif(
    sys.platform == "win32", reason="requires POSIX directory handles"
)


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
            | {
                type(garbage).__qualname__
                for garbage in gc.garbage
                if type(garbage).__module__.startswith("haiway.")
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
    ) -> Never:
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
async def test_context_disposables_task_and_exit_failure() -> None:
    async def failing() -> None:
        raise Failure()

    async def scenario() -> None:
        async with ctx.scope("cycles"), ContextDisposables.of(Disposal(exiting=Failure)):
            ctx.spawn(failing)

    async with leaving_no_cycles():
        await raised(scenario, ExceptionGroup)


@pytest.mark.asyncio
async def test_context_disposables_enter_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    def failing() -> None:
        raise Failure()

    monkeypatch.setattr(disposables_module, "ScopeTaskGroup", failing)

    async def scenario() -> None:
        # the failure of exiting what was entered is raised in place of the enter failure
        async with ContextDisposables.of(Disposal(exiting=Failure)):
            pass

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


@posix_processes
@pytest.mark.asyncio
async def test_subprocess_start_failure() -> None:
    async def scenario() -> None:
        async with haiway.Subprocess.running("/no/such/program", environment={}, directory="."):
            pass

    async with leaving_no_cycles():
        await raised(scenario, SubprocessException)


@posix_processes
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


@posix_processes
@inspectable
@pytest.mark.asyncio
async def test_subprocess_descendants_kill_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    def failing(*args: object) -> Never:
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


@posix_processes
@inspectable
@pytest.mark.asyncio
async def test_subprocess_descendants_kill_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    release = threading.Event()

    def blocked(*args: object) -> Never:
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


@posix_processes
@inspectable
@pytest.mark.asyncio
async def test_subprocess_discovery_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    def failing(markers: frozenset[str]) -> Never:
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


@posix_processes
@pytest.mark.asyncio
async def test_subprocess_start_cancelled(monkeypatch: pytest.MonkeyPatch) -> None:
    started = asyncio.Event()
    release = asyncio.Event()
    original = processes_module.create_subprocess_exec
    pids: list[int] = []

    async def delayed(
        *args: Any,  # noqa: ANN401 - handed over as received
        **kwargs: Any,  # noqa: ANN401 - handed over as received
    ) -> asyncio.subprocess.Process:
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


@posix_processes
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


@directory_handles
@pytest.mark.asyncio
async def test_temporary_directory_creation_failure(tmp_path: Path) -> None:
    async def scenario() -> None:
        async with TemporaryDirectory.prepared(prefix="x\0y", parent=tmp_path):
            pass

    async with leaving_no_cycles():
        await raised(scenario, FileException)


@directory_handles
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


@directory_handles
@pytest.mark.asyncio
async def test_temporary_directory_write_failure(tmp_path: Path) -> None:
    async def scenario() -> None:
        async with TemporaryDirectory.prepared(parent=tmp_path) as directory:
            await directory.write("file.txt", "content")
            await directory.write("file.txt", "content")

    async with leaving_no_cycles():
        await raised(scenario, FileException)


@directory_handles
@pytest.mark.asyncio
async def test_temporary_directory_write_cancelled(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    known: set[asyncio.Task[Any]] = asyncio.all_tasks()
    started = threading.Event()
    release = threading.Event()
    original = temporary_module._write_all  # noqa: SLF001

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


@directory_handles
@pytest.mark.asyncio
async def test_temporary_directory_executor_unavailable(tmp_path: Path) -> None:
    await asyncio.get_running_loop().shutdown_default_executor()

    async def scenario() -> None:
        async with TemporaryDirectory.prepared(parent=tmp_path):
            pass

    async with leaving_no_cycles():
        await raised(scenario, FileException)


@directory_handles
@pytest.mark.asyncio
async def test_temporary_directory_removal_cancelled(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    removing = threading.Event()
    release = threading.Event()
    original = temporary_module._remove_contents  # noqa: SLF001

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
            lambda: files_module._opened_file_handle(  # noqa: SLF001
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
        async with files_module._file_access(  # noqa: SLF001
            tmp_path / "missing.bin", create=False, exclusive=False, mode=0o600
        ):
            pass

    async with leaving_no_cycles():
        await raised(scenario, FileException)


@pytest.mark.asyncio
async def test_file_read_failure(tmp_path: Path) -> None:
    async def scenario() -> None:
        async with files_module._file_access(  # noqa: SLF001
            tmp_path / "file.bin", create=True, exclusive=False, mode=0o600
        ) as file:
            await file.read(start=-1)  # refused by the platform

    async with leaving_no_cycles():
        await raised(scenario, FileException)


class Other(Exception):
    pass


class Request(State):
    pass


class Output(State):
    pass


async def failing() -> None:
    raise Failure()


@pytest.mark.asyncio
async def test_scope_exit_failure() -> None:
    async def scenario() -> None:
        async with ctx.scope("failing", disposables=(Disposal(exiting=Failure),)):
            pass

    async with leaving_no_cycles():
        await raised(scenario, Failure)


@pytest.mark.asyncio
async def test_scope_exit_reraised() -> None:
    async def scenario() -> None:
        async with ctx.scope("reraising", disposables=(Reraising(),)):
            raise Failure()

    async with leaving_no_cycles():
        await raised(scenario, Failure)


@pytest.mark.asyncio
async def test_scope_exit_failures() -> None:
    async def scenario() -> None:
        async with ctx.scope("failing", disposables=(Disposal(exiting=Other),)):
            ctx.spawn(failing)

    async with leaving_no_cycles():
        await raised(scenario, ExceptionGroup)


@pytest.mark.asyncio
async def test_scope_task_failure() -> None:
    async def scenario() -> None:
        async with ctx.scope("spawning"):
            ctx.spawn(failing)

    async with leaving_no_cycles():
        await raised(scenario, Failure)


@pytest.mark.asyncio
@pytest.mark.parametrize("isolated", [False, True])
async def test_scope_join_cancelled(isolated: bool) -> None:
    started = asyncio.Event()
    release = asyncio.Event()

    async def waiting() -> None:
        started.set()
        await release.wait()

    async def scenario() -> None:
        async with ctx.scope("joining", isolated=isolated):
            ctx.spawn(waiting)

    async with leaving_no_cycles():
        running: asyncio.Task[None] = asyncio.create_task(scenario())
        await started.wait()  # joining it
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


@pytest.mark.asyncio
@pytest.mark.parametrize("releasing", ["scope", "disposables"])
async def test_join_cancelled_and_exit_failure(releasing: str) -> None:
    started = asyncio.Event()

    async def waiting() -> None:
        started.set()
        await asyncio.sleep(10)

    async def scenario() -> None:
        # the cancellation of the join is raised, the failure of the disposal is logged
        if releasing == "scope":
            async with ctx.scope("joining", disposables=(Disposal(exiting=Failure),)):
                ctx.spawn(waiting)

        else:
            async with ctx.scope("joining"), ctx.disposables(Disposal(exiting=Failure)):
                ctx.spawn(waiting)

    async with leaving_no_cycles():
        running: asyncio.Task[None] = asyncio.create_task(scenario())
        await started.wait()  # joining it
        running.cancel()
        try:
            await running

        except asyncio.CancelledError:
            pass

        else:
            pytest.fail("CancelledError not raised")

        finally:
            del running


@pytest.mark.asyncio
async def test_context_disposables_task_failure() -> None:
    async def scenario() -> None:
        async with ctx.scope("spawning"):
            async with ctx.disposables(Disposal()):
                ctx.spawn(failing)

    async with leaving_no_cycles():
        await raised(scenario, Failure)


@pytest.mark.asyncio
@pytest.mark.parametrize("body", [None, Other])
async def test_context_task_group_failure(body: type[Exception] | None) -> None:
    # the group itself - the helpers using it keep their tasks, and so their failures, in
    # frames of their own
    async def scenario() -> None:
        async with ContextTaskGroup() as group:
            group.run(failing)
            if body is not None:
                raise body()

    async with leaving_no_cycles():
        await raised(scenario, body or Failure)


@pytest.mark.asyncio
async def test_context_task_group_cancelled() -> None:
    entered = asyncio.Event()

    async def sleeping() -> None:
        await asyncio.sleep(10)

    async def scenario() -> None:
        async with ContextTaskGroup() as group:
            group.run(sleeping)
            entered.set()
            await asyncio.sleep(10)

    async with leaving_no_cycles():
        running: asyncio.Task[None] = asyncio.create_task(scenario())
        await entered.wait()
        running.cancel()
        try:
            await running

        except asyncio.CancelledError:
            pass

        else:
            pytest.fail("CancelledError not raised")

        finally:
            del running


@pytest.mark.asyncio
async def test_gather_failure() -> None:
    async def succeeding() -> None:
        pass

    async def scenario() -> None:
        async with ctx.scope("gathering", isolated=True):
            await haiway.gather(succeeding(), failing())

    async with leaving_no_cycles():
        await raised(scenario, Failure)


@pytest.mark.asyncio
async def test_timeout_expired() -> None:
    @timeout(0.01)
    async def stalling() -> None:
        await asyncio.sleep(5)

    async with leaving_no_cycles():
        await raised(stalling, TimeoutError)


@pytest.mark.asyncio
async def test_events_subscription_thrown() -> None:
    async def scenario() -> None:
        async with ctx.scope("subscribing", isolated=True):
            await ctx.subscribe(Request).athrow(Failure())

    async with leaving_no_cycles():
        await raised(scenario, Failure)


@pytest.mark.asyncio
async def test_job_failure() -> None:
    @Jobs.register(name="cycles_failing")
    async def failing_job(request: Request) -> Output:
        raise Failure()

    async def scenario() -> None:
        async with Jobs.scope(store=InMemoryJobsStore()):
            job = await Jobs.spawn(failing_job, Request())
            try:
                async with asyncio.timeout(5):
                    await job.wait()

            except JobException:
                pass  # caught here - the task which entered the scope must not keep it

            else:
                pytest.fail("JobException not raised")

    async with leaving_no_cycles():
        await asyncio.create_task(scenario())


@pytest.mark.asyncio
async def test_jobs_scope_exit() -> None:
    async def scenario() -> None:
        async with Jobs.scope(store=InMemoryJobsStore()):
            await asyncio.sleep(0)

    async with leaving_no_cycles():
        await asyncio.create_task(scenario())


@pytest.mark.asyncio
async def test_job_time_limit() -> None:
    @Jobs.register(name="cycles_stalling", time_limit=0.01)
    async def stalling(request: Request) -> Output:
        await asyncio.sleep(5)
        return Output()

    async def scenario() -> None:
        async with Jobs.scope(store=InMemoryJobsStore()):
            job = await Jobs.spawn(stalling, Request())
            detail: str | None = None
            try:
                async with asyncio.timeout(5):
                    await job.wait()

            except JobException as exc:
                detail = str(exc.detail)

            assert detail == "TimeoutError"

    async with leaving_no_cycles():
        await asyncio.create_task(scenario())


@pytest.mark.asyncio
@pytest.mark.parametrize("signal", [KeyboardInterrupt, SystemExit])
async def test_job_exit(signal: type[KeyboardInterrupt | SystemExit]) -> None:
    @Jobs.register(name=f"cycles_exiting_{signal.__name__}")
    async def exiting(request: Request) -> Output:
        raise signal()

    async def scenario() -> None:
        # caught within the task - raised out of it, asyncio would raise it out of the loop
        try:
            async with Jobs.scope(store=InMemoryJobsStore()):
                await Jobs.spawn(exiting, Request())
                await asyncio.sleep(5)  # ended by the exit of the job

        except signal:
            pass

        else:
            pytest.fail(f"{signal.__name__} not raised")

    async with leaving_no_cycles():
        await asyncio.create_task(scenario())


class BreachingStore(MemoryStore):
    async def claim(self, claim: JobClaim) -> JobRequest | None:  # ty: ignore[missing-override-decorator]
        request: JobRequest | None = await super().claim(claim)
        # a name which was not requested, a breach of the contract which stops the executor
        return None if request is None else request.updating(name="cycles_not_requested")


@pytest.mark.asyncio
async def test_job_claim_breach() -> None:
    @Jobs.register(name="cycles_claimed")
    async def claimed(request: Request) -> Output:
        return Output()

    async def scenario() -> None:
        known: set[asyncio.Task[Any]] = asyncio.all_tasks()
        async with Jobs.scope(store=BreachingStore()):  # ty: ignore[invalid-argument-type] - a fake
            executor: set[asyncio.Task[Any]] = asyncio.all_tasks() - known
            await Jobs.spawn(claimed, Request())
            _, running = await asyncio.wait(executor, timeout=5)  # stopped by the breach
            assert not running, "executor not stopped"

    async with leaving_no_cycles():
        await asyncio.create_task(scenario())


def failing_at(failing: int, /) -> Callable[[int], Coroutine[Any, Any, None]]:
    async def handler(element: int) -> None:
        # the others are still running when it fails - they are cancelled
        if element == failing:
            raise Failure()

        await asyncio.sleep(5)

    return handler


# the limit reached, a failure of the task just spawned finds `spawn` waiting for a free slot
FAN_OUT: pytest.MarkDecorator = pytest.mark.parametrize(
    ("count", "concurrent_tasks", "failing"),
    [(1, 1, 0), (3, 2, 1), (3, 8, 0)],
)


@pytest.mark.asyncio
@FAN_OUT
async def test_process_concurrently_failure(
    count: int,
    concurrent_tasks: int,
    failing: int,
) -> None:
    async def scenario() -> None:
        async with ctx.scope("processing", isolated=True):
            await haiway.process_concurrently(
                range(count),
                failing_at(failing),
                concurrent_tasks=concurrent_tasks,
            )

    async with leaving_no_cycles():
        await raised(scenario, Failure)


@pytest.mark.asyncio
@FAN_OUT
async def test_execute_concurrently_failure(
    count: int,
    concurrent_tasks: int,
    failing: int,
) -> None:
    async def scenario() -> None:
        async with ctx.scope("executing", isolated=True):
            await haiway.execute_concurrently(
                failing_at(failing),
                range(count),
                concurrent_tasks=concurrent_tasks,
            )

    async with leaving_no_cycles():
        await raised(scenario, Failure)


@pytest.mark.asyncio
@FAN_OUT
async def test_concurrently_failure(count: int, concurrent_tasks: int, failing: int) -> None:
    async def scenario() -> None:
        handler = failing_at(failing)
        async with ctx.scope("running", isolated=True):
            await haiway.concurrently(
                [handler(element) for element in range(count)],
                concurrent_tasks=concurrent_tasks,
            )

    async with leaving_no_cycles():
        await raised(scenario, Failure)


@pytest.mark.asyncio
@pytest.mark.parametrize("exhaustive", [False, True])
# the merged stream waiting for the next element when the source fails, or ended already when
# asked for the next one
@pytest.mark.parametrize("waiting", [True, False])
async def test_stream_concurrently_source_failure(exhaustive: bool, waiting: bool) -> None:
    async def failing_source() -> AsyncGenerator[int]:
        yield 0
        await asyncio.sleep(0.01 if waiting else 0)
        raise Failure()

    async def idle() -> AsyncGenerator[int]:
        await asyncio.sleep(5)
        yield 1

    async def scenario() -> None:
        async with ctx.scope("streaming", isolated=True):
            async for _ in haiway.stream_concurrently(
                failing_source(),
                idle(),
                exhaustive=exhaustive,
            ):
                if not waiting:
                    await asyncio.sleep(0.01)

    async with leaving_no_cycles():
        await raised(scenario, Failure)


@pytest.mark.asyncio
async def test_stream_concurrently_nothing_thrown() -> None:
    async def scenario() -> None:
        await haiway.stream_concurrently().athrow(Failure())

    async with leaving_no_cycles():
        await raised(scenario, Failure)


async def releasing() -> AsyncGenerator[int]:
    try:
        while True:
            yield 1

    finally:
        await asyncio.sleep(0.01)  # an async cleanup the merge waits for


@pytest.mark.asyncio
async def test_stream_concurrently_release_failure() -> None:
    async def exhausting() -> AsyncGenerator[int]:
        await asyncio.sleep(0)  # the other source starts first
        yield 0

    async def failing_to_release() -> AsyncGenerator[int]:
        try:
            while True:
                yield 1

        finally:
            raise Failure()

    async def scenario() -> None:
        async with ctx.scope("streaming", isolated=True):
            async for _ in haiway.stream_concurrently(exhausting(), failing_to_release()):
                pass

    async with leaving_no_cycles():
        await raised(scenario, Failure)


@pytest.mark.asyncio
@pytest.mark.parametrize("exhaustive", [False, True])
async def test_stream_concurrently_failure_after_releases(exhaustive: bool) -> None:
    async def failing_source() -> AsyncGenerator[int]:
        yield 0
        await asyncio.sleep(0)
        raise Failure()

    async def scenario() -> None:
        async with ctx.scope("streaming", isolated=True):
            async for _ in haiway.stream_concurrently(
                failing_source(),
                releasing(),
                exhaustive=exhaustive,
            ):
                await asyncio.sleep(0.005)  # busy while the source fails

    async with leaving_no_cycles():
        await raised(scenario, Failure)


@pytest.mark.asyncio
# the merged stream running out, or being closed, when the consumer is cancelled
@pytest.mark.parametrize("closing", [False, True])
async def test_stream_concurrently_cancelled_while_releasing(closing: bool) -> None:
    async def exhausting() -> AsyncGenerator[int]:
        await asyncio.sleep(0)  # the other source starts first
        yield 0

    async def consume() -> None:
        async with ctx.closing(
            haiway.stream_concurrently(releasing(), releasing() if closing else exhausting())
        ) as merged:
            async for _ in merged:
                if closing:
                    break

    async def scenario() -> None:
        consumer: asyncio.Task[None] = asyncio.create_task(consume())
        try:
            await asyncio.sleep(0.005)  # the sources are releasing
            consumer.cancel()
            await consumer

        finally:
            del consumer

    async with leaving_no_cycles():
        await raised(scenario, asyncio.CancelledError)


@pytest.mark.asyncio
@pytest.mark.parametrize("waiting", [False, True], ids=["finished", "waiting"])
@pytest.mark.parametrize("source", [AsyncQueue[int], AsyncStream[int]], ids=["queue", "stream"])
async def test_source_finished_iteration(
    source: Callable[[], AsyncQueue[int] | AsyncStream[int]],
    waiting: bool,
) -> None:
    async def scenario() -> None:
        finished: AsyncQueue[int] | AsyncStream[int] = source()
        if waiting:  # ended while the consumer waits for an element
            asyncio.get_running_loop().call_soon(finished.finish)  # ty: ignore[invalid-argument-type] - a union of two signatures, each of which fits

        else:
            finished.finish()

        async for _ in finished:
            pass

        async for _ in finished:  # every later read ends it the same way
            pass

    async with leaving_no_cycles():
        await asyncio.create_task(scenario())


@pytest.mark.asyncio
async def test_queue_finished_reads() -> None:
    async def scenario() -> None:
        finished: AsyncQueue[int] = AsyncQueue()
        finished.finish()
        try:
            finished.pending_next()

        except StopAsyncIteration:
            pass  # dropped here, unlike pytest.raises which keeps it

        try:
            await finished.next()

        except StopAsyncIteration:
            pass

    async with leaving_no_cycles():
        await asyncio.create_task(scenario())
