import asyncio
import copy
import ctypes
import errno
import gc
import logging
import os
import pickle
import signal
import subprocess
import sys
import threading
import time
import traceback
import tracemalloc
import warnings
from collections import deque
from collections.abc import Callable, Coroutine, Iterable, Iterator, Mapping
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import FrameType, ModuleType, TracebackType
from typing import Any, Never
from uuid import uuid4

import pytest

from haiway import Observability, ObservabilityLevel, Subprocess, ctx
from haiway.context import ContextIdentifier
from haiway.helpers import SubprocessException, SubprocessMarker
from haiway.helpers import processes as processes_module
from tests.process_helpers import (
    ENVIRONMENT,
    GRANDCHILD,
    SLEEPING,
    inspectable,
    kill,
    python,
    signalled,
    table,
    undiscoverable,
    unstoppable,
)

if sys.platform == "win32":
    pytest.skip("requires POSIX", allow_module_level=True)

import resource

# macOS and Linux each define what the other lacks, where an ignore would be unused
processes_module: ModuleType

ZOMBIE = 5  # SZOMB of <sys/proc.h>

# above the identifier limits of Linux (2**22) and macOS (99999): never names a process
FREE_PID = 2**30
# bounds the discovery of the process table, which takes tens of milliseconds on a busy host and
# more under the sanitizers: short enough to keep tests fast, long enough never to time out a scan
GRACE = 0.5


def alive(pid: int) -> object:  # truthy while it runs, libproc is not typed
    try:
        os.kill(pid, 0)

    except ProcessLookupError:
        return False

    # Zombies are already stopped; an orphan may await collection by init.
    if sys.platform == "darwin":
        info = processes_module._ProcBsdInfo()  # noqa: SLF001
        size = processes_module._libproc().proc_pidinfo(  # noqa: SLF001
            pid,
            processes_module._PROC_PIDTBSDINFO,  # noqa: SLF001
            0,
            ctypes.byref(info),
            ctypes.sizeof(info),
        )
        return size == ctypes.sizeof(info) and info.pbi_status != ZOMBIE

    try:
        content = Path(f"/proc/{pid}/stat").read_text()
        return content[content.rindex(")") + 2 :].split()[0] != "Z"
    except FileNotFoundError, ProcessLookupError:
        return False


async def gone(pid: int, /, *, timeout: float = 5.0) -> bool:
    deadline: float = time.monotonic() + timeout
    while alive(pid):
        if time.monotonic() > deadline:
            return False

        await asyncio.sleep(0.02)

    return True


ECHO = (
    "import sys\n"
    "for line in sys.stdin.buffer:\n"
    "    sys.stdout.buffer.write(line.upper())\n"
    "    sys.stdout.buffer.flush()\n"
)


@pytest.mark.asyncio
async def test_standard_streams_and_exit_code() -> None:
    async with python(ECHO, grace=GRACE) as process:
        process.stdin.write(b"hello\nworld\n")
        await process.stdin.drain()
        process.stdin.close()
        assert await process.stdout.read() == b"HELLO\nWORLD\n"
        assert await process.stderr.read() == b""
        assert await process.wait() == 0
        assert process.returncode == 0

    async with python(
        "import sys; sys.stderr.write('problem'); sys.exit(3)", grace=GRACE
    ) as process:
        assert await process.stderr.read() == b"problem"
        assert await process.wait() == 3


@pytest.mark.asyncio
async def test_available_from_context() -> None:
    async with ctx.scope("test", disposables=(python(ECHO, grace=GRACE),)):
        process = ctx.state(Subprocess)
        process.stdin.write(b"ctx\n")
        await process.stdin.drain()
        process.stdin.close()
        assert await process.stdout.read() == b"CTX\n"
        assert await Subprocess.wait() == 0


@pytest.mark.asyncio
async def test_both_large_streams_and_wait_are_independent() -> None:
    size = 3 * 1024 * 1024
    code = f"import os; os.write(1, b'o' * {size}); os.write(2, b'e' * {size})"
    async with python(code, grace=GRACE) as process:
        async with asyncio.timeout(10):
            stdout, stderr, status = await asyncio.gather(
                process.stdout.read(), process.stderr.read(), process.wait()
            )
        assert stdout == b"o" * size
        assert stderr == b"e" * size
        assert status == 0


@pytest.mark.asyncio
async def test_unread_output_does_not_block_exit() -> None:
    async with asyncio.timeout(5):
        async with python("import os; os.write(1, b'x' * 10000000)", grace=GRACE) as process:
            await asyncio.sleep(0.1)
    assert process.returncode is not None


@pytest.mark.asyncio
async def test_process_group_children_are_stopped() -> None:
    code = GRANDCHILD.replace("start_new_session=True,", "").format(
        after="import time; time.sleep(60)"
    )
    pids: list[int] = []
    try:
        async with python(code, grace=GRACE) as process:
            pids.append(process.pid)
            pids.append(int(await process.stdout.readline()))
        assert await gone(pids[0])
        assert await gone(pids[1])

    finally:
        for pid in pids:
            kill(pid)


@pytest.mark.asyncio
async def test_group_of_exited_program_is_stopped_through_the_marker_only() -> None:
    code = GRANDCHILD.replace("start_new_session=True,", "").format(after="pass")
    child: int | None = None
    try:
        async with python(code, grace=GRACE) as process:
            child = int(await process.stdout.readline())
            async with asyncio.timeout(5):
                assert await process.wait() == 0  # reaped before the cleanup inspects anything

        if sys.platform in ("darwin", "linux"):
            assert await gone(child)

        else:
            # the group of a program which exited is never signalled, nothing else found it
            assert alive(child)

    finally:
        if child is not None:
            kill(child)


@inspectable
@pytest.mark.asyncio
async def test_child_in_own_session_is_stopped() -> None:
    pids: list[int] = []
    try:
        async with python(
            GRANDCHILD.format(after="import time; time.sleep(60)"), grace=GRACE
        ) as process:
            pids.append(process.pid)
            pids.append(int(await process.stdout.readline()))
        assert await gone(pids[1])

    finally:
        for pid in pids:
            kill(pid)


@pytest.mark.asyncio
async def test_cancellation_and_body_failure_stop_process(monkeypatch: pytest.MonkeyPatch) -> None:
    ready = asyncio.Event()
    terminating = signalled(monkeypatch)
    pids: list[int] = []

    async def run() -> None:
        async with python("import time; time.sleep(60)", grace=GRACE) as process:
            pids.append(process.pid)
            ready.set()
            await asyncio.sleep(60)

    task = asyncio.create_task(run())
    try:
        await ready.wait()
        task.cancel()
        await terminating.wait()  # cleanup is running
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert not alive(pids[0])

        with pytest.raises(ValueError, match="body failed"):
            async with python("import time; time.sleep(60)", grace=GRACE) as process:
                pids.append(process.pid)
                raise ValueError("body failed")
        assert not alive(pids[1])

    finally:
        for pid in pids:
            kill(pid)


@pytest.mark.asyncio
async def test_cancelled_startup_cleans_up(monkeypatch: pytest.MonkeyPatch) -> None:
    started = asyncio.Event()
    release = asyncio.Event()
    original = processes_module.create_subprocess_exec
    pids: list[int] = []

    async def delayed(*args: object, **kwargs: object) -> object:
        process = await original(*args, **kwargs)
        pids.append(process.pid)
        started.set()
        await release.wait()
        return process

    monkeypatch.setattr(processes_module, "create_subprocess_exec", delayed)
    events: list[tuple[str, dict[str, Any]]] = []
    try:
        async with ctx.scope("test", observability=recording(events, [])):
            scope = python("import time; time.sleep(60)", grace=GRACE)
            task = asyncio.create_task(scope.__aenter__())
            await started.wait()
            task.cancel()
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await task
        assert await gone(pids[0])
        # started, then stopped - never stopped without having started
        assert [event for event, _ in events] == ["subprocess.started", "subprocess.stopped"]

    finally:
        for pid in pids:
            kill(pid)


@pytest.mark.asyncio
async def test_environment_snapshot_and_no_implicit_inheritance(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SHOULD_NOT_PASS", "SECRET")
    environment = {"PASSED": "before"}
    scope = python(
        "import os; print(os.getenv('PASSED'), os.getenv('SHOULD_NOT_PASS'))",
        environment=environment,
        grace=GRACE,
    )
    environment["PASSED"] = "after"
    async with scope as process:
        assert (await process.stdout.read()).strip() == b"before None"


@pytest.mark.asyncio
async def test_only_explicit_descriptors_are_inherited() -> None:
    reader, writer = os.pipe()
    try:
        os.set_inheritable(writer, True)
        code = f"import os; os.write({writer}, b'passed')"
        async with python(code, descriptors=(writer,), grace=GRACE) as process:
            assert await process.wait() == 0
        assert os.read(reader, 6) == b"passed"
        async with python(code, grace=GRACE) as process:
            assert await process.wait() != 0
    finally:
        os.close(reader)
        os.close(writer)


@pytest.mark.parametrize("grace", [0, -1, float("nan"), float("inf")])
def test_invalid_grace_is_refused(grace: float) -> None:
    with pytest.raises(SubprocessException):
        python("pass", grace=grace)


@inspectable
@pytest.mark.asyncio
async def test_reused_identifier_is_never_signalled() -> None:
    victim = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(60)"],
        start_new_session=True,
    )
    try:
        entry = processes_module._entry(victim.pid)  # noqa: SLF001
        assert isinstance(entry, processes_module._Entry)  # noqa: SLF001
        stale = entry.identity._replace(started=entry.identity.started + 1)
        verified = processes_module._kill_verified  # noqa: SLF001
        assert verified([stale], [stale]) == processes_module._Kills(unverified=0, refused=0)  # noqa: SLF001
        assert victim.poll() is None
        assert verified([entry.identity], []) == processes_module._Kills(unverified=0, refused=0)  # noqa: SLF001
        assert victim.wait(timeout=5) == -signal.SIGKILL

    finally:
        if victim.poll() is None:
            victim.kill()

        victim.wait()


def identity(pid: int, pgid: int | None = None) -> Any:  # noqa: ANN401 - its type depends on the system
    return processes_module._ProcessIdentity(pid=pid, pgid=pid if pgid is None else pgid, started=1)  # noqa: SLF001


@pytest.fixture
def hits(monkeypatch: pytest.MonkeyPatch) -> list[tuple[int, str]]:
    # nothing is signalled - the identities pass the freshness check, so the guards decide
    recorded: list[tuple[int, str]] = []
    for name, target in (("_kill_group", "group"), ("_kill_process", "process")):
        monkeypatch.setattr(
            processes_module,
            name,
            lambda identity, target=target: recorded.append((identity.pid, target)),
        )
    return recorded


@inspectable
def test_init_and_own_process_tree_are_never_signalled(hits: list[tuple[int, str]]) -> None:
    protected = [
        identity(1),
        identity(0),
        identity(-1),
        identity(os.getpid()),
        identity(os.getpgrp()),
    ]
    parent = processes_module._entry(os.getppid())  # noqa: SLF001
    if isinstance(parent, processes_module._Entry):  # noqa: SLF001
        protected.append(parent.identity)

    # known ones may take their group, marked ones never do - neither reaches these
    processes_module._kill_verified(protected, protected)  # noqa: SLF001
    assert hits == []


def group_signals(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    # the groups signalled, none of them delivered
    sent: list[int] = []
    monkeypatch.setattr(processes_module.os, "killpg", lambda pgid, signum: sent.append(pgid))
    return sent


@inspectable
@pytest.mark.parametrize("leaves", [False, True])
def test_own_group_is_never_signalled_for_a_process_in_it(
    monkeypatch: pytest.MonkeyPatch,
    leaves: bool,
) -> None:
    # a member of our group, or a leader which joined it since it was found: killed alone
    code = "import os, sys, time; os.setpgid(0, int(sys.argv[1])); print('ready', flush=True)"
    child = subprocess.Popen(
        [sys.executable, "-c", f"{code}; time.sleep(60)", str(os.getpgrp())],
        stdout=subprocess.PIPE,
        process_group=0,
    )
    try:
        assert child.stdout is not None
        assert child.stdout.readline() == b"ready\n"
        entry = processes_module._entry(child.pid)  # noqa: SLF001
        assert isinstance(entry, processes_module._Entry)  # noqa: SLF001
        assert entry.identity.pgid == os.getpgrp()
        found = entry.identity._replace(pgid=child.pid) if leaves else entry.identity
        sent = group_signals(monkeypatch)
        assert processes_module._kill_verified([found], []) == processes_module._Kills(  # noqa: SLF001
            unverified=0, refused=0
        )
        assert child.wait(timeout=5) == -signal.SIGKILL
        assert sent == []

    finally:
        if child.poll() is None:
            child.kill()

        child.wait()


@inspectable
def test_marked_processes_get_no_group_and_known_leaders_do(hits: list[tuple[int, str]]) -> None:
    other = FREE_PID
    processes_module._kill_verified([identity(other)], [identity(other + 1)])  # noqa: SLF001
    assert hits == [(other, "group"), (other + 1, "process")]


# a group member which ignores SIGTERM, then reports its identifier and readiness
STUBBORN_MEMBER = """
import subprocess, sys, time
child = subprocess.Popen([sys.executable, '-c',
    'import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); '
    'print("ready", flush=True); time.sleep(60)'])
print(child.pid, flush=True)
"""


async def stubborn_member(process: Subprocess) -> int:
    child: int | None = None
    ready = False
    for _ in range(2):
        record = await process.stdout.readline()
        if record == b"ready\n":
            ready = True
        else:
            child = int(record)
    assert ready and child is not None
    return child


@pytest.mark.asyncio
async def test_group_of_running_program_is_stopped_without_discovery(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    undiscoverable(monkeypatch)
    # the program survives SIGTERM as well: SIGKILL reaches the group while it runs
    code = "import signal; signal.signal(signal.SIGTERM, signal.SIG_IGN)\n" + STUBBORN_MEMBER
    pids: list[int] = []
    try:
        async with python(code + SLEEPING, grace=0.1) as process:
            pids.append(process.pid)
            pids.append(await stubborn_member(process))
        assert await gone(pids[0])
        assert await gone(pids[1])

    finally:
        for pid in pids:
            kill(pid)


@inspectable
@pytest.mark.asyncio
async def test_member_found_while_program_runs_is_stopped_after_it_exits() -> None:
    # the program exits on SIGTERM and is reaped: the member it leaves is killed as found
    pids: list[int] = []
    try:
        async with python(STUBBORN_MEMBER + SLEEPING, grace=GRACE) as process:
            pids.append(process.pid)
            pids.append(await stubborn_member(process))
        assert process.returncode == -signal.SIGTERM
        assert await gone(pids[1])

    finally:
        for pid in pids:
            kill(pid)


@pytest.mark.asyncio
async def test_group_of_reaped_program_is_never_signalled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # once the program is reaped its identifier names another group, listed with a member
    victim = subprocess.Popen([sys.executable, "-c", SLEEPING], start_new_session=True)
    reaped: list[int] = []
    sent: list[int] = []
    original_killpg = os.killpg
    original_entry = processes_module._entry  # noqa: SLF001

    def killpg(pgid: int, signum: int) -> None:
        if pgid in reaped:
            sent.append(signum)
            pgid = victim.pid
        original_killpg(pgid, signum)

    def entry(pid: int) -> object:
        found = original_entry(pid)
        if reaped and pid == victim.pid and isinstance(found, processes_module._Entry):  # noqa: SLF001
            return found._replace(identity=found.identity._replace(pgid=reaped[0]))
        return found

    monkeypatch.setattr(processes_module.os, "killpg", killpg)
    monkeypatch.setattr(processes_module, "_entry", entry)
    try:
        async with python("pass", grace=GRACE) as process:
            async with asyncio.timeout(5):
                assert await process.wait() == 0
            reaped.append(process.pid)

        assert sent == []  # not even signal 0
        assert victim.poll() is None

    finally:
        monkeypatch.undo()
        victim.kill()
        victim.wait()


@inspectable
@pytest.mark.asyncio
async def test_stdin_buffer_is_discarded_when_escaped_child_holds_pipe(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    undiscoverable(monkeypatch)
    # exits only once written to - gone before, it would leave nothing to buffer
    code = GRANDCHILD.format(after="import os; os.read(0, 1)")
    child: int | None = None
    try:
        async with python(code, grace=0.05) as process:
            child = int(await process.stdout.readline())
            process.stdin.write(b"x" * (1024 * 1024))
            assert process.stdin.transport.get_write_buffer_size() > 0
            async with asyncio.timeout(5):
                while process.returncode is None:
                    await asyncio.sleep(0.01)
        assert process.stdin.transport.get_write_buffer_size() == 0
        async with asyncio.timeout(1):
            await process.stdin.wait_closed()
    finally:
        if child is not None and alive(child):  # ty: ignore[redundant-condition-strict] - not when the body raised first
            os.kill(child, signal.SIGKILL)


SECRET = "SECRET-VALUE"


OPAQUE = (type, ModuleType, asyncio.AbstractEventLoop, logging.Logger, threading.Thread)


def referents(value: object, /) -> Iterator[object]:
    # what an error reporter capturing locals could reach from the value
    match value:
        case str() | bytes() | int() | float() | None:
            return

        case BaseException():
            yield value.args, value.__cause__, value.__context__, value.__traceback__
            yield [getattr(value, name, None) for name in ("filename", "strerror", "object")]

        case TracebackType():
            yield [frame for frame, _ in traceback.walk_tb(value)]

        case FrameType():
            if value.f_code.co_filename != __file__:  # not the frames of the test itself
                yield dict(value.f_locals)

        case asyncio.Future():
            # the outcome, the stored traceback and cancellation, and the coroutine of a task
            yield from gc.get_referents(value)

        case Mapping():
            yield from value.items()

        case list() | tuple() | set() | frozenset():
            yield from value

        case _ if isinstance(value, OPAQUE) or callable(value):
            return

        case _:
            yield from gc.get_referents(value)


def reaching(root: object, secret: str, /) -> list[str]:
    # the representations of what holds the secret among everything reachable from the root
    found: list[str] = []
    # the namespaces of modules - what every frame and function shares - are not searched
    namespaces: set[int] = {id(sys.modules)} | {
        id(vars(module))
        for module in tuple(sys.modules.values())
        if isinstance(module, ModuleType)  # ty: ignore[redundant-condition-strict] - anything can be put into sys.modules
    }
    # kept alive, so the identifier of a visited temporary is never taken by another
    seen: dict[int, object] = {}
    pending: deque[object] = deque((root,))
    while pending:
        value = pending.popleft()
        if id(value) in seen or id(value) in namespaces:
            continue

        seen[id(value)] = value
        if len(seen) > 100_000:
            pytest.fail("too much reachable to search for the secret", pytrace=False)

        if isinstance(value, str | bytes):
            if secret in (value if isinstance(value, str) else value.decode(errors="replace")):
                found.append(repr(value))

            continue

        pending.extend(referents(value))

    return found


@pytest.mark.asyncio
async def test_entering_twice_is_refused() -> None:
    scope = python(ECHO, grace=GRACE)
    async with scope as process:
        with pytest.raises(SubprocessException, match="only once"):
            await scope.__aenter__()
        process.stdin.close()
        assert await process.wait() == 0

    with pytest.raises(SubprocessException, match="only once"):
        async with scope:
            pass


@pytest.mark.asyncio
async def test_exit_without_running_is_refused() -> None:
    with pytest.raises(SubprocessException, match="not running"):
        await python("pass").__aexit__(None, None, None)


@pytest.mark.asyncio
async def test_process_surviving_sigkill_fails_cleanup(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    unstoppable(monkeypatch)
    pids: list[int] = []
    try:
        with pytest.raises(SubprocessException, match="did not exit after SIGKILL"):
            async with python(SLEEPING, grace=0.05) as process:
                pids.append(process.pid)

        with caplog.at_level(logging.ERROR), pytest.raises(ValueError, match="body failed"):
            async with python(SLEEPING, grace=0.05) as process:
                pids.append(process.pid)
                raise ValueError("body failed")

        assert "Failed to stop subprocess" in caplog.text
        assert "did not exit after SIGKILL" in caplog.text

    finally:
        for pid in pids:
            kill(pid)


@pytest.mark.asyncio
async def test_cleanup_failure_is_raised_inside_an_unrelated_handler(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    unstoppable(monkeypatch)
    pids: list[int] = []
    try:
        try:
            raise KeyError("handled by the caller")

        except KeyError:
            # the body succeeded - the exception being handled around it is not its failure
            with pytest.raises(SubprocessException, match="did not exit after SIGKILL"):
                async with python(SLEEPING, grace=0.05) as process:
                    pids.append(process.pid)

    finally:
        for pid in pids:
            kill(pid)


@pytest.mark.asyncio
async def test_cleanup_failure_under_repeated_cancellation_is_logged(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    terminating = unstoppable(monkeypatch)
    ready = asyncio.Event()
    pids: list[int] = []

    async def run() -> None:
        async with python(SLEEPING, grace=0.05) as process:
            pids.append(process.pid)
            ready.set()
            await asyncio.sleep(60)

    task = asyncio.create_task(run())
    try:
        with caplog.at_level(logging.ERROR):
            await ready.wait()
            task.cancel()
            await terminating.wait()  # cleanup is running
            task.cancel("again")
            with pytest.raises(asyncio.CancelledError) as cancelled:
                await task

        assert cancelled.value.args == ("again",)
        assert "Failed to stop subprocess" in caplog.text
        assert "did not exit after SIGKILL" in caplog.text

    finally:
        for pid in pids:
            kill(pid)


def stops(monkeypatch: pytest.MonkeyPatch) -> list[asyncio.Task[object]]:
    # the tasks which run the stop of a scope
    recorded: list[asyncio.Task[object]] = []
    original = processes_module._stop  # noqa: SLF001

    async def recording_stop(*args: object) -> None:
        task = asyncio.current_task()
        assert task is not None
        recorded.append(task)
        await original(*args)

    monkeypatch.setattr(processes_module, "_stop", recording_stop)
    return recorded


async def stdin_closed(process: Subprocess) -> None:
    async with asyncio.timeout(5):
        # the stop waits for the process to exit by itself once its stdin is closed
        while not process.stdin.transport.is_closing():
            await asyncio.sleep(0.01)


@pytest.mark.asyncio
async def test_cancelled_stop_kills_before_propagating(monkeypatch: pytest.MonkeyPatch) -> None:
    stopping = stops(monkeypatch)
    sent: list[int] = []
    original = os.killpg

    def killpg(pgid: int, signum: int) -> None:
        sent.append(signum)
        original(pgid, signum)

    monkeypatch.setattr(processes_module.os, "killpg", killpg)
    scope = python(SLEEPING, grace=30)
    process = await scope.__aenter__()
    try:
        exiting = asyncio.create_task(scope.__aexit__(None, None, None))
        await stdin_closed(process)
        (stop,) = stopping
        stop.cancel()
        with pytest.raises(asyncio.CancelledError):
            await exiting
        # sent before the cancellation reached the caller - the delivery itself is asynchronous
        assert signal.SIGKILL in sent
        assert await gone(process.pid, timeout=1)

    finally:
        kill(process.pid)


@pytest.mark.asyncio
async def test_process_exiting_on_sigterm_is_not_waited_for(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    grace = 1.0
    sent: list[tuple[int, float]] = []
    original = os.killpg

    def killpg(pgid: int, signum: int) -> None:
        if signum != 0:
            sent.append((signum, time.monotonic()))
        original(pgid, signum)

    monkeypatch.setattr(processes_module.os, "killpg", killpg)
    async with python(SLEEPING, grace=grace) as process:
        pass

    finished = time.monotonic()
    assert process.returncode == -signal.SIGTERM
    # the group is gone right after SIGTERM: SIGKILL never follows, the grace is not waited out
    assert [signum for signum, _ in sent] == [signal.SIGTERM]
    assert finished - sent[0][1] < grace


@inspectable
@pytest.mark.asyncio
async def test_denied_group_signal_still_stops_what_it_can(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    denied: list[int] = []
    started: list[Subprocess] = []
    original_killpg = os.killpg
    original_kill = os.kill

    def killpg(pgid: int, signum: int) -> None:
        if pgid in denied:
            raise PermissionError(errno.EPERM, "Operation not permitted")
        original_killpg(pgid, signum)

    def kill_process(pid: int, signum: int) -> None:
        if pid in denied and signum != 0:
            raise PermissionError(errno.EPERM, "Operation not permitted")
        original_kill(pid, signum)

    def pidfd_send_signal(*args: object) -> None:
        # on Linux the leader carries the marker and is killed through its descriptor
        raise PermissionError(errno.EPERM, "Operation not permitted")

    monkeypatch.setattr(processes_module.os, "killpg", killpg)
    monkeypatch.setattr(processes_module.os, "kill", kill_process)
    monkeypatch.setattr(
        processes_module.signal, "pidfd_send_signal", pidfd_send_signal, raising=False
    )
    child: int | None = None
    try:
        with (
            caplog.at_level(logging.ERROR),
            pytest.raises(
                SubprocessException,
                match="did not exit, its process group could not be signalled",
            ),
        ):
            async with python(GRANDCHILD.format(after=SLEEPING), grace=GRACE) as process:
                started.append(process)
                denied.append(process.pid)
                child = int(await process.stdout.readline())

        assert child is not None
        assert await gone(child)
        assert "PermissionError" not in caplog.text

    finally:
        monkeypatch.undo()
        kill(denied[0])
        if child is not None:
            kill(child)

        # reaped before the loop of the test closes, which asyncio would warn about later
        async with asyncio.timeout(5):
            await started[0].wait()


def refusing(monkeypatch: pytest.MonkeyPatch, denied: set[int]) -> None:
    # SIGKILL to these processes, or to the groups they lead, is refused as for a setuid helper
    original_kill = os.kill
    original_killpg = os.killpg

    def kill_process(pid: int, signum: int) -> None:
        if pid in denied and signum != 0:
            raise PermissionError(errno.EPERM, "Operation not permitted")
        original_kill(pid, signum)

    def killpg(pgid: int, signum: int) -> None:
        if pgid in denied and signum != 0:
            raise PermissionError(errno.EPERM, "Operation not permitted")
        original_killpg(pgid, signum)

    monkeypatch.setattr(processes_module.os, "kill", kill_process)
    monkeypatch.setattr(processes_module.os, "killpg", killpg)
    if sys.platform == "linux":
        # the process each descriptor was opened for
        opened: dict[int, int] = {}
        original_open = os.pidfd_open
        original_send = signal.pidfd_send_signal

        def pidfd_open(pid: int, flags: int = 0) -> int:
            handle = original_open(pid, flags)
            opened[handle] = pid
            return handle

        def pidfd_send_signal(
            handle: int, signum: int, siginfo: None = None, flags: int = 0
        ) -> None:
            if opened.get(handle) in denied:
                raise PermissionError(errno.EPERM, "Operation not permitted")
            original_send(handle, signum, siginfo, flags)

        monkeypatch.setattr(processes_module.os, "pidfd_open", pidfd_open)
        monkeypatch.setattr(processes_module.signal, "pidfd_send_signal", pidfd_send_signal)


@inspectable
@pytest.mark.asyncio
async def test_refused_kill_of_running_descendant_fails_cleanup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    denied: set[int] = set()
    refusing(monkeypatch, denied)
    events: list[tuple[str, dict[str, Any]]] = []
    child: int | None = None
    try:
        async with ctx.scope("test", observability=recording(events, [])):
            with pytest.raises(SubprocessException, match="1 refused SIGKILL"):
                async with python(GRANDCHILD.format(after=SLEEPING), grace=GRACE) as process:
                    child = int(await process.stdout.readline())
                    denied.add(child)

        assert child is not None
        assert alive(child)
        assert [event for event, _ in events] == ["subprocess.started", "subprocess.stop_failed"]
        assert events[1][1]["error.type"] == "SubprocessException"

    finally:
        monkeypatch.undo()
        if child is not None:
            kill(child)


@inspectable
@pytest.mark.asyncio
async def test_refused_kill_under_cancellation_is_logged(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    denied: set[int] = set()
    refusing(monkeypatch, denied)
    ready = asyncio.Event()

    async def run() -> None:
        async with python(GRANDCHILD.format(after=SLEEPING), grace=GRACE) as process:
            denied.add(int(await process.stdout.readline()))
            ready.set()
            await asyncio.sleep(60)

    task = asyncio.create_task(run())
    try:
        with caplog.at_level(logging.ERROR):
            await ready.wait()
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task

        assert "Failed to stop subprocess" in caplog.text
        assert "1 refused SIGKILL" in caplog.text

    finally:
        monkeypatch.undo()
        for pid in denied:
            kill(pid)


@inspectable
@pytest.mark.asyncio
async def test_refused_kill_of_cancelled_stop_is_logged(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    denied: set[int] = set()
    refusing(monkeypatch, denied)
    stopping = stops(monkeypatch)
    scope = python(GRANDCHILD.format(after=SLEEPING), grace=30)
    process = await scope.__aenter__()
    pids: list[int] = []
    try:
        child = int(await process.stdout.readline())
        pids.append(child)
        denied.add(child)
        with caplog.at_level(logging.WARNING):
            exiting = asyncio.create_task(scope.__aexit__(None, None, None))
            await stdin_closed(process)
            (stop,) = stopping
            stop.cancel()
            with pytest.raises(asyncio.CancelledError):
                await exiting

        assert await gone(process.pid)
        assert alive(child)
        assert "1 refused SIGKILL" in caplog.text

    finally:
        monkeypatch.undo()
        kill(process.pid)
        for started in pids:
            kill(started)


@inspectable
@pytest.mark.parametrize("refused", [True, False])
@pytest.mark.parametrize("state", ["running", "zombie", "reaped"])
def test_refused_kill_counts_only_running_processes(
    monkeypatch: pytest.MonkeyPatch,
    state: str,
    refused: bool,
) -> None:
    # a leader alone in its group, killed after a refused SIGKILL is stubbed or for real: a
    # zombie or reaped one is not left running (macOS refuses a group of zombies with EPERM)
    with subprocess.Popen(
        [sys.executable, "-c", "import sys; sys.stdin.read()"],
        stdin=subprocess.PIPE,
        start_new_session=True,
    ) as child:
        try:
            entry = processes_module._entry(child.pid)  # noqa: SLF001
            assert isinstance(entry, processes_module._Entry)  # noqa: SLF001
            assert not entry.zombie
            if state != "running":
                assert child.stdin is not None
                child.stdin.close()
                os.waitid(os.P_PID, child.pid, os.WEXITED | os.WNOWAIT)  # exited, not reaped
                # listed as a zombie on Linux, no longer listed on macOS
                assert not processes_module._running(entry.identity)  # noqa: SLF001

            if state == "reaped":
                child.wait()

            if refused:
                refusing(monkeypatch, {child.pid})

            assert processes_module._kill_verified([entry.identity], []) == processes_module._Kills(  # noqa: SLF001
                unverified=0, refused=int(refused and state == "running")
            )

        finally:
            monkeypatch.undo()
            if child.poll() is None:
                child.kill()


@inspectable
def test_group_left_with_zombies_only_is_not_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    # the leader exits right after it was checked: macOS refuses SIGKILL to its group with EPERM
    with subprocess.Popen(
        [sys.executable, "-c", "import sys; sys.stdin.read()"],
        stdin=subprocess.PIPE,
        start_new_session=True,
    ) as child:
        entry = processes_module._entry(child.pid)  # noqa: SLF001
        assert isinstance(entry, processes_module._Entry)  # noqa: SLF001
        assert child.stdin is not None
        child.stdin.close()
        os.waitid(os.P_PID, child.pid, os.WEXITED | os.WNOWAIT)  # exited, not reaped
        monkeypatch.setattr(processes_module, "_fresh", lambda identity: identity)
        assert not processes_module._kill_group(entry.identity)  # noqa: SLF001


def failing_discovery(*args: object) -> Never:
    raise OSError(errno.EIO, "Input/output error")


@inspectable
@pytest.mark.asyncio
async def test_failed_discovery_degrades_to_group_signals(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setattr(processes_module, "_table", failing_discovery)
    code = GRANDCHILD.replace("start_new_session=True,", "").format(after=SLEEPING)
    child: int | None = None
    pid: int | None = None
    try:
        with caplog.at_level(logging.WARNING):
            async with python(code, grace=GRACE) as process:
                pid = process.pid
                child = int(await process.stdout.readline())

        assert not alive(pid)
        assert await gone(child)
        assert f"Subprocess {pid} cleanup was incomplete" in caplog.text
        reported = [record for record in caplog.records if "cleanup" in record.getMessage()]
        assert len(reported) == 1
        # every read failed alike, the note is given once
        assert reported[0].getMessage().endswith("was incomplete: discovery OSError")

    finally:
        for target in (pid, child):
            if target is not None:
                kill(target)


@inspectable
@pytest.mark.asyncio
async def test_unreadable_processes_are_reported(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    original = processes_module._entry  # noqa: SLF001
    unreadable = FREE_PID

    def pids() -> object:
        return (os.getpid(), unreadable)

    def entry(pid: int) -> object:
        if pid == unreadable:
            raise OSError(errno.EIO, "Input/output error")
        return original(pid)

    monkeypatch.setattr(processes_module, "_pids", pids)
    monkeypatch.setattr(processes_module, "_entry", entry)
    pid: int | None = None
    try:
        with caplog.at_level(logging.WARNING):
            async with python(SLEEPING, grace=GRACE) as process:
                pid = process.pid

        assert "unreadable processes" in caplog.text

    finally:
        if pid is not None:
            kill(pid)


@inspectable
@pytest.mark.asyncio
async def test_slow_discovery_is_bounded(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    release = threading.Event()

    def blocked(*args: object) -> Never:
        release.wait(timeout=10)
        raise OSError(errno.EIO, "Input/output error")

    monkeypatch.setattr(processes_module, "_table", blocked)
    pids: list[int] = []
    try:
        with caplog.at_level(logging.WARNING):
            async with asyncio.timeout(5):
                async with python(SLEEPING, grace=0.2) as process:
                    pid = process.pid
                    pids.append(pid)

        assert not alive(pid)
        assert "discovery TimeoutError" in caplog.text

    finally:
        release.set()
        for started in pids:
            kill(started)


@inspectable
@pytest.mark.asyncio
async def test_stopped_without_an_executor(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # a read left waiting by an earlier stop has started: this stop needs a read of its own
    processes_module._inspector().submit(lambda: None).result(timeout=5)  # noqa: SLF001
    executor = ThreadPoolExecutor(max_workers=1)
    executor.shutdown()  # as at interpreter exit
    monkeypatch.setattr(processes_module, "_inspector", lambda: executor)
    pid: int | None = None
    try:
        with caplog.at_level(logging.WARNING):
            async with python(SLEEPING, grace=GRACE) as process:
                pid = process.pid

        assert not alive(pid)
        assert "discovery RuntimeError" in caplog.text

    finally:
        if pid is not None:
            kill(pid)


@inspectable
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "spawning",
    [
        # spawned once stdin is closed, by a process which then dies on SIGTERM
        "import sys; sys.stdin.buffer.read(); spawn()",
        # spawned on SIGTERM, by a process which survives it
        "signal.signal(signal.SIGTERM, lambda *_: spawn()); print('ready', flush=True)",
    ],
)
async def test_child_started_during_shutdown_is_stopped(tmp_path: Path, spawning: str) -> None:
    record = tmp_path / "helper"
    code = f"""
import pathlib, signal, subprocess, sys, time
def spawn():
    helper = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(60)"],
        start_new_session=True,
    )
    pathlib.Path({str(record)!r}).write_text(str(helper.pid))
{spawning}
time.sleep(60)
"""
    try:
        async with python(code, grace=0.5) as process:
            if "ready" in spawning:
                assert await process.stdout.readline() == b"ready\n"

        assert await gone(int(record.read_text()))

    finally:
        if record.exists():
            kill(int(record.read_text()))


@pytest.mark.skipif(sys.platform not in ("darwin", "linux"), reason="no marker")
@pytest.mark.asyncio
async def test_orphaned_child_in_own_session_is_found_by_marker() -> None:
    pids: list[int] = []
    try:
        # the program exits first: the grace bounds only the reads, slow under the sanitizers
        async with python(GRANDCHILD.format(after="pass"), grace=5) as process:
            child = int(await process.stdout.readline())
            pids.append(child)
            async with asyncio.timeout(5):
                assert await process.wait() == 0  # orphaned before any inspection

        assert await gone(child)

    finally:
        for started in pids:
            kill(started)


@pytest.mark.asyncio
async def test_marker_is_passed_on_linux_and_macos_only() -> None:
    code = "import os; print(os.environ.get('HAIWAY_SUBPROCESS') is not None)"
    async with python(code, grace=GRACE) as process:
        marked = (await process.stdout.read()).strip()

    assert marked == str(sys.platform in ("darwin", "linux")).encode()


def test_fresh_markers_differ_and_expose_the_entry_on_linux_and_macos_only() -> None:
    first = SubprocessMarker.fresh()
    second = SubprocessMarker.fresh()
    assert first._value != second._value  # noqa: SLF001
    for marker in (first, second):
        assert marker.issuer == os.getpid()
        assert marker.environment == (
            {"HAIWAY_SUBPROCESS": marker._value} if sys.platform in ("darwin", "linux") else {}  # noqa: SLF001
        )


@pytest.mark.asyncio
async def test_passed_marker_is_the_one_the_child_gets() -> None:
    marker = SubprocessMarker.fresh()
    code = "import os; print(repr(os.environ.get('HAIWAY_SUBPROCESS')))"
    async with python(code, grace=GRACE, marker=marker) as process:
        received = (await process.stdout.read()).strip()

    # on systems other than Linux and macOS nothing is added
    assert received == repr(marker.environment.get("HAIWAY_SUBPROCESS")).encode()


# the program starts a grandchild in a session of its own with an environment it builds itself,
# holding only the given entries - as a launcher configured with them would - and exits
REBUILT_ENVIRONMENT = """
import subprocess, sys
child = subprocess.Popen(
    [sys.executable, "-c", "import time; time.sleep(60)"],
    env={environment!r},
    start_new_session=True,
)
print(child.pid, flush=True)
"""


@pytest.mark.skipif(sys.platform not in ("darwin", "linux"), reason="no marker")
@pytest.mark.asyncio
@pytest.mark.parametrize("passed", [True, False], ids=["passed", "not passed"])
async def test_orphan_given_the_marker_by_a_rebuilt_environment_is_stopped(passed: bool) -> None:
    marker = SubprocessMarker.fresh()
    code = REBUILT_ENVIRONMENT.format(environment=dict(marker.environment))
    child: int | None = None
    try:
        # the program exits first: the grace bounds only the reads, slow under the sanitizers
        async with python(code, grace=5, **({"marker": marker} if passed else {})) as process:  # ty: ignore[invalid-argument-type] - the marker only
            child = int(await process.stdout.readline())
            async with asyncio.timeout(5):
                assert await process.wait() == 0  # orphaned before any inspection

        # not passed, the scope sweeps a marker of its own which the orphan does not carry
        assert await gone(child) if passed else alive(child)

    finally:
        if child is not None:
            kill(child)


# the program daemonizes a descendant as git does for its automatic gc - fork, a new session,
# fork again and exit the intermediate - then exits itself: the daemon is orphaned at once
DAEMONIZING = """
import os, sys, time
if os.fork() == 0:
    os.setsid()
    if os.fork() == 0:
        print(os.getpid(), flush=True)
        quiet = os.open(os.devnull, os.O_RDWR)
        for descriptor in (0, 1, 2):
            os.dup2(quiet, descriptor)
        time.sleep(60)
    os._exit(0)
os.wait()
"""


@pytest.mark.skipif(sys.platform not in ("darwin", "linux"), reason="no marker")
@pytest.mark.asyncio
async def test_orphaned_daemon_is_found_by_marker() -> None:
    daemon: int | None = None
    try:
        # the program exits first: the grace bounds only the reads, slow under the sanitizers
        async with python(DAEMONIZING, grace=5) as process:
            daemon = int(await process.stdout.readline())
            async with asyncio.timeout(5):
                assert await process.wait() == 0  # orphaned before any inspection

            assert alive(daemon)

        assert await gone(daemon)

    finally:
        if daemon is not None:
            kill(daemon)


def started_area(argc: int, *strings: bytes) -> bytes:
    # the area KERN_PROCARGS2 returns: argc, then the strings, each terminated by NUL
    return argc.to_bytes(ctypes.sizeof(ctypes.c_int), sys.byteorder, signed=True) + b"".join(
        string + b"\0" for string in strings
    )


@pytest.mark.skipif(sys.platform != "darwin", reason="KERN_PROCARGS2 is macOS only")
@pytest.mark.parametrize(
    ("area", "environment"),
    [
        (
            started_area(2, b"/path", b"", b"", b"prog", b"A=1", b"B=2", b"C=3", b"", b"apple=1"),
            [b"B=2", b"C=3"],
        ),
        # padding skipped, an empty argument counted
        (started_area(3, b"/path", b"", b"prog", b"", b"A=1", b"E=1", b""), [b"E=1"]),
        # as Apple system binaries return it: the area ends after the arguments
        (started_area(2, b"/path", b"", b"prog", b"A=1"), []),
        (started_area(0, b"/path", b"E=1", b""), [b"E=1"]),
    ],
)
def test_started_environment_skips_the_arguments(area: bytes, environment: list[bytes]) -> None:
    assert processes_module._started_environment(area) == environment  # noqa: SLF001


@pytest.mark.skipif(sys.platform != "darwin", reason="KERN_PROCARGS2 is macOS only")
@pytest.mark.parametrize(
    "area",
    [
        b"",
        b"\0\0\0",
        started_area(-1, b"/path", b"E=1", b""),
        # fewer arguments than counted
        started_area(3, b"/path", b"prog", b"A=1"),
        # no terminated executable path
        started_area(0) + b"/path",
        # an entry cut off
        started_area(1, b"/path", b"prog", b"E=1") + b"F=",
    ],
)
def test_started_environment_refuses_a_malformed_area(area: bytes) -> None:
    with pytest.raises(ValueError, match="Unexpected arguments area"):
        processes_module._started_environment(area)  # noqa: SLF001


@pytest.mark.skipif(sys.platform != "darwin", reason="KERN_PROCARGS2 is macOS only")
@pytest.mark.parametrize("carried", [True, False], ids=["environment", "argument"])
def test_marker_is_read_from_the_environment_only(carried: bool) -> None:
    entry = f"HAIWAY_SUBPROCESS={uuid4().hex}"
    child = subprocess.Popen(
        [sys.executable, "-c", "import sys, time; print(flush=True); time.sleep(60)", entry],
        env={**ENVIRONMENT, **({"HAIWAY_SUBPROCESS": entry.partition("=")[2]} if carried else {})},
        stdout=subprocess.PIPE,
    )
    try:
        assert child.stdout is not None
        child.stdout.readline()  # started, its arguments final
        found = processes_module._environment_reader({entry.encode()})(child.pid)  # noqa: SLF001
        assert found == ({entry.encode()} if carried else set())

    finally:
        child.kill()
        child.wait()
        if child.stdout is not None:  # ty: ignore[redundant-condition-strict] - not when the body raised first
            child.stdout.close()


@pytest.mark.skipif(sys.platform != "darwin", reason="KERN_PROCARGS2 is macOS only")
@pytest.mark.parametrize(
    ("code", "refused", "unreadable"),
    [(errno.EINVAL, 1, 0), (errno.EIO, 0, 1)],
    ids=["EINVAL", "EIO"],
)
def test_failed_environment_read_is_counted(
    monkeypatch: pytest.MonkeyPatch,
    code: int,
    refused: int,
    unreadable: int,
) -> None:
    # EINVAL is how the kernel refuses a process which is gone, exiting or setuid
    library = processes_module._libproc()  # noqa: SLF001

    class Failing:
        proc_pidinfo = library.proc_pidinfo

        @staticmethod
        def sysctl(*args: object) -> int:
            ctypes.set_errno(code)
            return -1

    monkeypatch.setattr(processes_module, "_libproc", Failing)
    monkeypatch.setattr(processes_module, "_pids", lambda: (os.getpid(),))
    found = processes_module._table(frozenset({uuid4().hex}))  # noqa: SLF001
    assert os.getpid() in found.entries
    assert found.marked == {}
    assert (found.refused, found.unreadable) == (refused, unreadable)


@pytest.mark.skipif(sys.platform != "darwin", reason="KERN_PROCARGS2 is macOS only")
def test_environment_read_failing_while_the_exec_completes_is_read_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # the kernel fails to copy the area of a process completing its exec with EIO for a moment
    library = processes_module._libproc()  # noqa: SLF001
    failures = [errno.EIO, errno.EIO]

    class Settling:
        proc_pidinfo = library.proc_pidinfo

        @staticmethod
        def sysctl(*args: object) -> object:
            if failures:
                ctypes.set_errno(failures.pop())
                return -1

            return library.sysctl(*args)

    child = subprocess.Popen(
        [sys.executable, "-c", "import time; print(flush=True); time.sleep(60)"],
        env={**ENVIRONMENT, "HAIWAY_SUBPROCESS": "settling"},
        stdout=subprocess.PIPE,
    )
    try:
        assert child.stdout is not None
        child.stdout.readline()  # started, its exec completed
        monkeypatch.setattr(processes_module, "_libproc", Settling)
        monkeypatch.setattr(processes_module, "_pids", lambda: (child.pid,))
        found = processes_module._table(frozenset({"settling"}))  # noqa: SLF001
        assert [identity.pid for identity in found.marked["settling"]] == [child.pid]
        assert (failures, found.refused, found.unreadable) == ([], 0, 0)

    finally:
        child.kill()
        child.wait()
        if child.stdout is not None:  # ty: ignore[redundant-condition-strict] - not when the body raised first
            child.stdout.close()


@pytest.mark.skipif(sys.platform != "darwin", reason="KERN_PROCARGS2 is macOS only")
def test_environment_area_filling_the_buffer_is_unreadable(monkeypatch: pytest.MonkeyPatch) -> None:
    # the kernel fills a buffer too small for the area with its end: not taken as the area
    library = processes_module._libproc()  # noqa: SLF001
    marker = uuid4().hex

    class Filling:
        proc_pidinfo = library.proc_pidinfo

        @staticmethod
        def sysctl(
            name: object,
            length: int,
            buffer: ctypes.Array[ctypes.c_char],
            size: Any,  # noqa: ANN401 - what byref returns does not tell what it refers to
            *args: object,
        ) -> int:
            area = started_area(0, b"/path", f"HAIWAY_SUBPROCESS={marker}".encode())
            capacity = size._obj.value  # noqa: SLF001
            ctypes.memmove(buffer, area.ljust(capacity, b"\0"), capacity)
            size._obj.value = capacity  # noqa: SLF001
            return 0

    monkeypatch.setattr(processes_module, "_libproc", Filling)
    monkeypatch.setattr(processes_module, "_pids", lambda: (os.getpid(),))
    found = processes_module._table(frozenset({marker}))  # noqa: SLF001
    assert found.marked == {}
    assert (found.refused, found.unreadable) == (0, 1)


@pytest.mark.asyncio
async def test_used_marker_is_refused() -> None:
    unentered = SubprocessMarker.fresh()
    python("pass", marker=unentered)
    with pytest.raises(SubprocessException, match="marker was already used"):
        python("pass", marker=unentered)

    entered = SubprocessMarker.fresh()
    async with python("pass", grace=GRACE, marker=entered) as process:
        await process.wait()

    for reused in (entered, copy.copy(entered), copy.deepcopy(entered)):
        with pytest.raises(SubprocessException, match="marker was already used"):
            python("pass", marker=reused)


@pytest.mark.parametrize("protocol", range(pickle.HIGHEST_PROTOCOL + 1))
def test_marker_cannot_be_pickled(protocol: int) -> None:
    # an unpickled copy would be a second unused marker with the same value
    with pytest.raises(TypeError, match="SubprocessMarker cannot be pickled"):
        pickle.dumps(SubprocessMarker.fresh(), protocol=protocol)


def test_marker_is_kept_by_a_refused_call() -> None:
    marker = SubprocessMarker.fresh()
    with pytest.raises(SubprocessException, match="grace"):
        python("pass", grace=0, marker=marker)

    python("pass", marker=marker)


def test_marker_is_used_by_exactly_one_of_concurrent_calls() -> None:
    marker = SubprocessMarker.fresh()
    callers = 8
    ready = threading.Barrier(callers)

    def call(_: int) -> bool:
        ready.wait(timeout=5)
        try:
            python("pass", marker=marker)

        except SubprocessException:
            return False

        return True

    with ThreadPoolExecutor(max_workers=callers) as executor:
        accepted = list(executor.map(call, range(callers)))

    assert accepted.count(True) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("executable", "directory", "message"),
    [
        ("/no/such/program", ".", "ENOENT (No such file or directory) of the executable"),
        (sys.executable, "/no/such/directory", "ENOENT (No such file or directory) of the working"),
    ],
)
async def test_start_failure_names_its_cause_without_parameters(
    caplog: pytest.LogCaptureFixture,
    executable: str,
    directory: str,
    message: str,
) -> None:
    with caplog.at_level(logging.DEBUG), pytest.raises(SubprocessException) as failure:
        async with Subprocess.running(
            executable, SECRET, environment={"KEY": SECRET}, directory=directory
        ):
            pass

    assert message in str(failure.value)
    assert isinstance(failure.value.__cause__, FileNotFoundError)
    assert failure.value.__cause__.filename is None
    # neither in the errors nor in the locals of any frame an error reporter could capture
    assert reaching(failure.value, SECRET) == []
    assert SECRET not in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("arguments", "environment"),
    [
        ((f"\0{SECRET}",), {}),
        ((), {"KEY": f"\0{SECRET}"}),
        ((), {"KEY": f"\ud800{SECRET}"}),
    ],
)
async def test_invalid_parameters_are_not_kept(
    caplog: pytest.LogCaptureFixture,
    arguments: tuple[str, ...],
    environment: Mapping[str, str],
) -> None:
    with caplog.at_level(logging.DEBUG), pytest.raises(SubprocessException) as failure:
        async with Subprocess.running(
            sys.executable, *arguments, environment=environment, directory="."
        ):
            pass

    assert failure.value.__cause__ is None
    assert failure.value.__context__ is None
    assert str(failure.value) == (
        "Failed to start subprocess: invalid executable, argument, environment,"
        " working directory or descriptor"
    )
    assert reaching(failure.value, SECRET) == []
    assert SECRET not in caplog.text


@pytest.mark.asyncio
async def test_cancelled_failing_startup_keeps_nothing(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    started = asyncio.Event()
    release = asyncio.Event()

    async def failing(*args: object, **kwargs: object) -> asyncio.subprocess.Process:
        started.set()
        await release.wait()
        raise ValueError(SECRET)

    monkeypatch.setattr(processes_module, "create_subprocess_exec", failing)
    scope = python(SLEEPING, environment={"KEY": SECRET}, grace=GRACE)
    entering = asyncio.create_task(scope.__aenter__())
    with caplog.at_level(logging.DEBUG):
        await started.wait()
        entering.cancel()
        release.set()
        with pytest.raises(asyncio.CancelledError) as cancelled:
            await entering

    assert reaching(cancelled.value, SECRET) == []
    assert SECRET not in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("entry_cancelled", [False, True])
async def test_start_cancelled_itself_cancels_the_entry_without_leaks(
    monkeypatch: pytest.MonkeyPatch,
    entry_cancelled: bool,
) -> None:
    started = asyncio.Event()

    async def blocked(*args: object, **kwargs: object) -> asyncio.subprocess.Process:
        started.set()
        await asyncio.Event().wait()
        raise AssertionError("never released")

    monkeypatch.setattr(processes_module, "create_subprocess_exec", blocked)
    events: list[tuple[str, dict[str, Any]]] = []
    async with ctx.scope("test", observability=recording(events, [])):
        scope = python(SLEEPING, environment={"KEY": SECRET}, grace=GRACE)
        known = asyncio.all_tasks()
        entering = asyncio.create_task(scope.__aenter__())
        await started.wait()
        (starting,) = asyncio.all_tasks() - known - {entering}
        if entry_cancelled:
            entering.cancel("entry")

        # the start itself, as a loop shutting down does - not the entry waiting for it
        starting.cancel()
        with pytest.raises(asyncio.CancelledError) as cancelled:
            await entering

    assert starting.cancelled()
    assert cancelled.value.args == (("entry",) if entry_cancelled else ())
    assert events == []
    assert reaching(cancelled.value, SECRET) == []
    with pytest.raises(SubprocessException, match="only once"):
        await scope.__aenter__()


@pytest.mark.asyncio
async def test_pipe_setup_failure_is_translated_without_leaks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    original = os.pipe
    calls: list[None] = []

    def pipe() -> object:
        calls.append(None)
        if len(calls) == 2:
            raise OSError(errno.EMFILE, "Too many open files")
        return original()

    def fdopen(*args: object, **kwargs: object) -> Never:
        raise OSError(errno.EMFILE, "Too many open files")

    before = set(os.listdir("/dev/fd"))
    monkeypatch.setattr(processes_module.os, "pipe", pipe)
    with pytest.raises(SubprocessException, match="EMFILE") as failure:
        async with python("pass", grace=GRACE):
            pass
    monkeypatch.undo()
    # wrapping the descriptors of a pipe fails: both are closed
    monkeypatch.setattr(processes_module.os, "fdopen", fdopen)
    with pytest.raises(SubprocessException, match="EMFILE"):
        async with python("pass", grace=GRACE):
            pass
    monkeypatch.undo()

    assert isinstance(failure.value.__cause__, OSError)
    await asyncio.sleep(0.05)  # closed transports release their descriptors on the next turn
    assert set(os.listdir("/dev/fd")) <= before


def test_descendants_never_pass_through_protected_processes() -> None:
    entries = {
        # pid: (ppid, pgid)
        100: (1, 100),  # the leader
        101: (100, 100),
        102: (101, 102),  # protected, with a child of its own
        103: (102, 103),
        200: (1, 200),  # found before, with a child started since
        201: (200, 201),
    }

    processes = table(
        {
            pid: processes_module._Entry(ppid=ppid, identity=identity(pid, pgid), zombie=False)  # noqa: SLF001
            for pid, (ppid, pgid) in entries.items()
        },
        protected=frozenset({102}),
    )
    # a process found before which is also a member is listed once
    found = processes_module._descendants(processes, 100, (identity(101, 100), identity(200)))  # noqa: SLF001
    assert sorted(item.pid for item in found) == [101, 200, 201]
    # a process found before is followed only while it is the same one
    stale = identity(200)._replace(started=2)
    assert processes_module._descendants(processes, None, (stale,)) == ()  # noqa: SLF001


@inspectable
def test_listed_twice_is_signalled_once(hits: list[tuple[int, str]]) -> None:
    other = FREE_PID
    processes_module._kill_verified([identity(other), identity(other)], [identity(other)])  # noqa: SLF001
    assert hits == [(other, "group")]


def recording(
    events: list[tuple[str, dict[str, Any]]],
    errors: list[str],
) -> Observability:
    def log_recording(
        scope: ContextIdentifier,
        /,
        level: ObservabilityLevel,
        message: str,
        *args: object,
        exception: BaseException | None,
    ) -> None:
        if level >= ObservabilityLevel.ERROR:
            errors.append(message)

    def event_recording(
        scope: ContextIdentifier,
        /,
        level: ObservabilityLevel,
        *,
        event: str,
        attributes: Mapping[str, Any],
    ) -> None:
        events.append((event, dict(attributes)))

    return Observability(
        trace_identifying=lambda *args: uuid4(),
        log_recording=log_recording,
        metric_recording=lambda *args, **kwargs: None,
        event_recording=event_recording,
        attributes_recording=lambda *args, **kwargs: None,
        scope_entering=lambda scope, /, *, links: "trace",
        scope_exiting=lambda scope, /, *, exception: None,
    )


@pytest.mark.asyncio
async def test_stop_failure_is_recorded_and_reported_once(monkeypatch: pytest.MonkeyPatch) -> None:
    unstoppable(monkeypatch)
    events: list[tuple[str, dict[str, Any]]] = []
    errors: list[str] = []
    pids: list[int] = []
    try:
        async with ctx.scope("test", observability=recording(events, errors)):
            with pytest.raises(SubprocessException, match="did not exit after SIGKILL"):
                async with python(SLEEPING, grace=0.05) as process:
                    pids.append(process.pid)

            assert errors == []  # raised, so not logged as well
            with pytest.raises(ValueError, match="body failed"):
                async with python(SLEEPING, grace=0.05) as process:
                    pids.append(process.pid)
                    raise ValueError("body failed")

            assert errors == ["Failed to stop subprocess %d"]  # not raised, so logged

        assert [
            attributes for event, attributes in events if event == "subprocess.stop_failed"
        ] == [{"process.pid": pid, "error.type": "SubprocessException"} for pid in pids]
        assert not any(event == "subprocess.stopped" for event, _ in events)

    finally:
        for pid in pids:
            kill(pid)


@inspectable
@pytest.mark.asyncio
async def test_cancelled_stop_propagates_cancellation_when_verification_fails(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    original = processes_module._ancestors  # noqa: SLF001
    loop_thread = threading.get_ident()

    def ancestors() -> object:
        # discovery runs on the inspector thread, the kill after a cancellation on the loop
        if threading.get_ident() == loop_thread:
            raise OSError(errno.EIO, "Input/output error")
        return original()

    monkeypatch.setattr(processes_module, "_ancestors", ancestors)
    stopping = stops(monkeypatch)
    code = GRANDCHILD.replace("start_new_session=True,", "").format(after=SLEEPING)
    scope = python(code, grace=30)
    process = await scope.__aenter__()
    pids: list[int] = []
    try:
        child = int(await process.stdout.readline())
        pids.append(child)
        with caplog.at_level(logging.WARNING):
            exiting = asyncio.create_task(scope.__aexit__(None, None, None))
            await stdin_closed(process)
            (stop,) = stopping
            stop.cancel()
            with pytest.raises(asyncio.CancelledError):
                await exiting

        assert await gone(process.pid)
        assert await gone(child)
        assert "descendants OSError" in caplog.text

    finally:
        kill(process.pid)
        for started in pids:
            kill(started)


@pytest.mark.asyncio
async def test_unexpected_start_failure_is_translated_and_recorded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def failing(*args: object, **kwargs: object) -> asyncio.subprocess.Process:
        raise TypeError(SECRET)

    events: list[tuple[str, dict[str, Any]]] = []
    async with ctx.scope("test", observability=recording(events, [])):
        with pytest.raises(SubprocessException) as missing:
            async with Subprocess.running(
                "/no/such/program", SECRET, environment={"KEY": SECRET}, directory="."
            ):
                pass

        with pytest.raises(SubprocessException) as invalid:
            async with Subprocess.running(
                sys.executable, f"\0{SECRET}", environment={}, directory="."
            ):
                pass

        monkeypatch.setattr(processes_module, "create_subprocess_exec", failing)
        with pytest.raises(SubprocessException) as unexpected:
            async with Subprocess.running(
                sys.executable, SECRET, environment={"KEY": SECRET}, directory="."
            ):
                pass

    assert str(missing.value).startswith("Failed to start subprocess: ENOENT")
    assert str(invalid.value).startswith("Failed to start subprocess: invalid")
    assert str(unexpected.value) == "Failed to start subprocess: TypeError"
    assert unexpected.value.__cause__ is None
    assert unexpected.value.__context__ is None
    for failure in (missing, invalid, unexpected):
        assert reaching(failure.value, SECRET) == []

    assert events == [
        ("subprocess.start_failed", {"error.type": "ENOENT"}),
        ("subprocess.start_failed", {"error.type": "ValueError"}),
        ("subprocess.start_failed", {"error.type": "TypeError"}),
    ]


@pytest.mark.asyncio
async def test_scope_keeps_no_launch_parameters() -> None:
    environment = {"KEY": SECRET}
    scope = python(ECHO, environment=environment, grace=GRACE)
    async with scope as process:
        assert reaching(scope, SECRET) == []
        process.stdin.close()
        assert await process.wait() == 0

    failing = Subprocess.running(
        "/no/such/program", environment=environment, directory=os.getcwd(), grace=GRACE
    )
    with pytest.raises(SubprocessException):
        async with failing:
            pass

    assert reaching(failing, SECRET) == []


def refusals(caplog: pytest.LogCaptureFixture, /) -> list[str]:
    return [
        record.getMessage()
        for record in caplog.records
        if record.levelno == logging.DEBUG and "refusing reads" in record.getMessage()
    ]


@inspectable
@pytest.mark.asyncio
async def test_refused_processes_are_logged_at_debug_only(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    original = processes_module._entry  # noqa: SLF001
    # one which is ours to signal, one which is gone
    child = subprocess.Popen([sys.executable, "-c", SLEEPING])
    refused = (child.pid, FREE_PID)

    def entry(pid: int) -> object:
        return "denied" if pid in refused else original(pid)

    monkeypatch.setattr(processes_module, "_pids", lambda: (os.getpid(), *refused))
    monkeypatch.setattr(processes_module, "_entry", entry)
    pid: int | None = None
    try:
        with caplog.at_level(logging.DEBUG):
            async with python(SLEEPING, grace=GRACE) as process:
                pid = process.pid

        assert not alive(pid)
        assert not [record for record in caplog.records if record.levelno >= logging.WARNING]
        assert refusals(caplog)
        assert all(" 2 " in message for message in refusals(caplog))

    finally:
        if pid is not None:
            kill(pid)

        child.kill()
        child.wait()


def needle(marker: str, /) -> bytes:
    return f"HAIWAY_SUBPROCESS={marker}".encode()


@inspectable
@pytest.mark.asyncio
async def test_one_marker_pass_answers_each_marker_and_counts_refusals(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # the environment of each process, as the platform reader would give it
    environments: dict[int, set[bytes] | OSError] = {
        10: {needle("a")},
        11: {needle("a"), needle("b")},
        12: PermissionError(errno.EACCES, "Permission denied"),
        13: ProcessLookupError(errno.ESRCH, "No such process"),
        14: OSError(errno.EIO, "Input/output error"),
        15: set(),
    }

    def reader(entries: Iterable[bytes]) -> Callable[[int], set[bytes]]:
        def carried(pid: int) -> set[bytes]:
            match environments[pid]:
                case BaseException() as error:
                    raise error

                case found:
                    return found & set(entries)

        return carried

    monkeypatch.setattr(processes_module, "_pids", lambda: tuple(environments))
    monkeypatch.setattr(
        processes_module,
        "_entry",
        lambda pid: processes_module._Entry(ppid=1, identity=identity(pid), zombie=False),  # noqa: SLF001
    )
    monkeypatch.setattr(processes_module, "_environment_reader", reader)
    read = processes_module._table(frozenset({"a", "b", "c"}))  # noqa: SLF001
    assert read.marked == {"a": [identity(10), identity(11)], "b": [identity(11)]}
    assert sorted(read.entries) == sorted(environments)
    assert (read.refused, read.unreadable) == (1, 1)
    # nothing asked, no environment read
    monkeypatch.setattr(processes_module, "_environment_reader", None)
    assert processes_module._table(frozenset()).marked == {}  # noqa: SLF001

    monkeypatch.setattr(processes_module, "_environment_reader", reader)
    issues: list[str] = []
    with caplog.at_level(logging.DEBUG):
        discovered = await processes_module._discovered("a", 1.0, issues)  # noqa: SLF001

    assert discovered is not None
    assert discovered.marked["a"] == [identity(10), identity(11)]
    assert issues == ["1 unreadable processes"]
    assert refusals(caplog)
    assert not [record for record in caplog.records if record.levelno >= logging.WARNING]


@pytest.mark.parametrize("offset", [-40, -30, -29, -1, 0, 1, 7])
def test_environment_is_scanned_for_whole_entries_in_bounded_chunks(
    tmp_path: Path,
    offset: int,
) -> None:
    chunk = processes_module._ENVIRONMENT_CHUNK  # noqa: SLF001
    wanted = needle("0123456789abcdef0123456789abcdef")
    other = needle("other")
    # the wanted entry starts around the end of the first chunk
    padding = b"P" * (chunk + offset - 1)
    path = tmp_path / "environ"
    # then one longer than a chunk, which is skipped without being kept
    path.write_bytes(b"\0".join((padding, wanted, b"A" * 3 * chunk, other, b"")))
    assert processes_module._carried(str(path), {wanted, other}) == {wanted, other}  # noqa: SLF001
    # last and not terminated
    path.write_bytes(padding + b"\0" + wanted)
    assert processes_module._carried(str(path), {wanted}) == {wanted}  # noqa: SLF001
    # only embedded in a longer entry, extended, prefixed or cut - whole entries match only
    decoys = (padding + wanted, wanted + b"X", b"X" + wanted, wanted[:-1], wanted[1:])
    path.write_bytes(b"\0".join(decoys))
    assert processes_module._carried(str(path), {wanted}) == set()  # noqa: SLF001


def test_environment_scan_memory_does_not_grow_with_the_entry(tmp_path: Path) -> None:
    path = tmp_path / "environ"
    path.write_bytes(b"A" * 16 * 1024 * 1024 + b"\0" + needle("marker"))
    tracemalloc.start()
    try:
        assert processes_module._carried(str(path), {needle("marker")}) == {needle("marker")}  # noqa: SLF001
        _, peak = tracemalloc.get_traced_memory()

    finally:
        tracemalloc.stop()

    assert peak < 1024 * 1024


@inspectable
@pytest.mark.asyncio
async def test_members_of_reaped_program_group_are_not_adopted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with python("pass", grace=GRACE) as process:
        assert await process.wait() == 0

    # a member of a group with the identifier of the reaped program, read since something
    # found before is followed
    member = identity(FREE_PID, process.pid)
    found_before = identity(FREE_PID + 2)
    entries = {
        FREE_PID: processes_module._Entry(ppid=FREE_PID + 1, identity=member, zombie=False),  # noqa: SLF001
        # found again, and kept once
        FREE_PID + 2: processes_module._Entry(ppid=1, identity=found_before, zombie=False),  # noqa: SLF001
    }

    leader = FREE_PID + 4
    recorded = processes_module._Recorded()  # noqa: SLF001
    recorded.record(
        table(
            {
                leader: processes_module._Entry(ppid=1, identity=identity(leader), zombie=False),  # noqa: SLF001
                FREE_PID + 2: processes_module._Entry(  # noqa: SLF001
                    ppid=leader, identity=found_before, zombie=False
                ),
            }
        ),
        leader,
    )
    assert recorded.identities == (found_before,)
    issues: list[str] = []
    reads: list[None] = []

    def read(markers: frozenset[str]) -> object:
        reads.append(None)
        return table(entries)

    monkeypatch.setattr(processes_module, "_table", read)
    await processes_module._rescanned(process, recorded, 1.0, issues)  # noqa: SLF001
    assert reads == [None]
    assert issues == []
    assert recorded.identities == (found_before,)


@inspectable
@pytest.mark.asyncio
async def test_defect_in_discovery_is_logged_and_cleanup_goes_on(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    def defect(*args: object) -> Never:
        raise KeyError("defect")

    monkeypatch.setattr(processes_module, "_table", defect)
    pid: int | None = None
    try:
        with caplog.at_level(logging.WARNING):
            async with python(SLEEPING, grace=GRACE) as process:
                pid = process.pid

        assert not alive(pid)
        (logged, *_) = [record for record in caplog.records if record.levelno == logging.ERROR]
        assert "Subprocess discovery failed" in logged.getMessage()
        raised: object = logged.exc_info
        assert isinstance(raised, tuple)
        assert isinstance(raised[1], KeyError)
        assert "discovery KeyError" in caplog.text

    finally:
        if pid is not None:
            kill(pid)


@inspectable
@pytest.mark.asyncio
async def test_concurrent_stops_lose_no_discovery(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # each program exits once its stdin is closed and is reaped: the member it leaves behind is
    # stopped only if the read before closing found it within the grace. A busy machine takes long
    # to stop them all, so the grace is ample, and sharing the reads is told by their number
    release = asyncio.Event()
    pids: list[int] = []
    reads: list[frozenset[str]] = []
    original = processes_module._table  # noqa: SLF001

    def read(markers: frozenset[str]) -> processes_module._Table:
        reads.append(markers)
        return original(markers)

    monkeypatch.setattr(processes_module, "_table", read)
    # four descriptors per scope: above the default limit of macOS
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    resource.setrlimit(resource.RLIMIT_NOFILE, (min(max(soft, 1024), hard), hard))

    async def stopped() -> None:
        async with Subprocess.running(
            "/bin/sh",
            "-c",
            "/bin/sleep 60 & echo $!; exec /bin/cat",
            environment={},
            directory=os.getcwd(),
            grace=10.0,
        ) as process:
            pids.append(int(await process.stdout.readline()))
            await release.wait()

    try:
        with caplog.at_level(logging.WARNING):
            tasks = [asyncio.create_task(stopped()) for _ in range(100)]
            async with asyncio.timeout(30):
                while len(pids) < len(tasks):
                    await asyncio.sleep(0.05)

                release.set()
                await asyncio.gather(*tasks)

        deadline = time.monotonic() + 1  # SIGKILL is delivered asynchronously
        while any(alive(pid) for pid in pids) and time.monotonic() < deadline:
            await asyncio.sleep(0.02)

        assert [pid for pid in pids if alive(pid)] == []
        assert "discovery" not in caplog.text
        assert len(reads) < len(tasks) / 2  # each stop reading on its own takes one at least

    finally:
        resource.setrlimit(resource.RLIMIT_NOFILE, (soft, hard))
        for pid in pids:
            kill(pid)


@pytest.mark.asyncio
async def test_request_made_while_a_read_runs_waits_for_a_read_of_its_own(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    loop = asyncio.get_running_loop()
    running = asyncio.Event()
    release = threading.Event()
    reads: list[frozenset[str]] = []

    def read(markers: frozenset[str]) -> object:
        reads.append(markers)
        if len(reads) == 1:
            loop.call_soon_threadsafe(running.set)
            release.wait(timeout=10)

        return table()

    monkeypatch.setattr(processes_module, "_table", read)
    first = asyncio.create_task(processes_module._discovered(None, 5.0, []))  # noqa: SLF001
    await running.wait()
    # requested while the first read runs: they share the next one, never the running one
    later = [
        asyncio.create_task(processes_module._discovered(marker, 5.0, []))  # noqa: SLF001
        for marker in ("a", None, "b")
    ]
    await asyncio.sleep(0)  # each request is made before the task first waits
    release.set()
    async with asyncio.timeout(5):
        results = await asyncio.gather(first, *later)

    assert reads == [frozenset(), frozenset({"a", "b"})]
    assert results[1] is results[2] is results[3]
    assert results[0] is not results[1]


@inspectable
@pytest.mark.asyncio
async def test_blocked_discovery_leaves_the_default_executor_usable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    loop = asyncio.get_running_loop()
    default = ThreadPoolExecutor(max_workers=1)
    loop.set_default_executor(default)
    blocking = asyncio.Event()
    release = threading.Event()

    def blocked(*args: object) -> Never:
        loop.call_soon_threadsafe(blocking.set)
        release.wait(timeout=10)
        raise OSError(errno.EIO, "Input/output error")

    monkeypatch.setattr(processes_module, "_table", blocked)
    scope = python(SLEEPING, grace=0.5)
    process = await scope.__aenter__()
    try:
        exiting = asyncio.create_task(scope.__aexit__(None, None, None))
        await blocking.wait()
        async with asyncio.timeout(0.5):
            assert await loop.run_in_executor(None, lambda: "usable") == "usable"

        await exiting

    finally:
        release.set()
        kill(process.pid)
        default.shutdown(wait=False)


@pytest.mark.asyncio
@pytest.mark.parametrize("reaped", [True, False])
async def test_clean_stop_reads_the_table_only_while_something_can_be_found(
    monkeypatch: pytest.MonkeyPatch,
    reaped: bool,
) -> None:
    reads: list[None] = []
    original = processes_module._table  # noqa: SLF001

    def counted(markers: frozenset[str]) -> object:
        reads.append(None)
        return original(markers)

    monkeypatch.setattr(processes_module, "_table", counted)
    async with python(ECHO, grace=1) as process:
        if reaped:
            process.stdin.close()
            assert await process.wait() == 0

    assert process.returncode == 0
    # before closing stdin only, and only while the program runs: once it is reaped with
    # nothing found before, nothing is left to start from. the marker sweep reads the table on
    # every stop
    snapshots = 0 if reaped or sys.platform not in ("darwin", "linux") else 1
    expected = snapshots + (1 if sys.platform in ("darwin", "linux") else 0)
    assert len(reads) == expected


@inspectable
@pytest.mark.asyncio
async def test_verified_kill_runs_off_the_loop(monkeypatch: pytest.MonkeyPatch) -> None:
    threads: list[str] = []
    original = processes_module._kill_verified  # noqa: SLF001

    def recorded(*args: object) -> object:
        threads.append(threading.current_thread().name)
        return original(*args)

    monkeypatch.setattr(processes_module, "_kill_verified", recorded)
    pids: list[int] = []
    try:
        async with python(GRANDCHILD.format(after=SLEEPING), grace=GRACE) as process:
            pids.append(process.pid)
            pids.append(int(await process.stdout.readline()))

        assert await gone(pids[1])
        assert threads
        assert all(name.startswith("haiway-subprocess") for name in threads)

    finally:
        for pid in pids:
            kill(pid)


@pytest.mark.skipif(sys.platform != "linux", reason="/proc is Linux only")
@pytest.mark.asyncio
@pytest.mark.parametrize("listed_parent", [False, True])
async def test_process_table_of_another_namespace_is_not_trusted(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    listed_parent: bool,
) -> None:

    original = os.readlink

    def readlink(path: str | os.PathLike[str], *, dir_fd: int | None = None) -> str:
        if str(path) == "/proc/self":
            return "1"  # as seen from a /proc mounted for another namespace
        return original(path, dir_fd=dir_fd)

    processes_module._own_namespace.cache_clear()  # noqa: SLF001
    if listed_parent:
        own = os.getpid()
        original_entry = processes_module._entry  # noqa: SLF001

        def entry(pid: int) -> object:
            found = original_entry(pid)
            if pid == own and isinstance(found, processes_module._Entry):  # noqa: SLF001
                return found._replace(ppid=FREE_PID)  # another process under our number
            return found

        monkeypatch.setattr(processes_module, "_entry", entry)

    else:
        monkeypatch.setattr(processes_module.os, "readlink", readlink)
    pid: int | None = None
    try:
        with caplog.at_level(logging.WARNING):
            async with python(SLEEPING, grace=GRACE) as process:
                pid = process.pid

        assert not alive(pid)
        assert "process table of another PID namespace" in caplog.text

    finally:
        monkeypatch.undo()
        processes_module._own_namespace.cache_clear()  # noqa: SLF001
        if pid is not None:
            kill(pid)


@inspectable
def test_every_ancestor_is_protected_whatever_leads_the_group() -> None:
    # the parent of the inspecting process leads its group: protected up to init all the same
    inspecting = (
        "import os; from haiway.helpers import processes;"
        " assert os.getpgrp() == os.getppid(); print(*processes._ancestors())"
    )
    leading = (
        f"import subprocess, sys; sys.exit(subprocess.call([sys.executable, '-c', {inspecting!r}]))"
    )
    reported = subprocess.run(
        [sys.executable, "-c", leading], capture_output=True, check=True, start_new_session=True
    )
    ancestry: list[int] = []
    pid = os.getpid()
    while pid is not None and pid > 1:
        ancestry.append(pid)
        pid = processes_module._parent(pid)  # noqa: SLF001

    assert pid is not None  # read up to init, whoever owns the ancestors
    protected = {int(pid) for pid in reported.stdout.split()}
    assert set(ancestry) <= protected
    assert len(ancestry) >= 2


@inspectable
def test_parent_of_a_process_of_another_user_is_read() -> None:
    # init belongs to root: an ancestor of another user (login on macOS) does not end the walk
    assert processes_module._parent(1) == 0  # noqa: SLF001


@pytest.mark.asyncio
async def test_process_surviving_sigterm_without_sigkill_fails_cleanup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    undiscoverable(monkeypatch)

    def killpg(pgid: int, signum: int) -> None:
        if signum == signal.SIGKILL:
            raise PermissionError(errno.EPERM, "Operation not permitted")

    # SIGTERM is swallowed, signal 0 succeeds and SIGKILL is refused
    monkeypatch.setattr(processes_module.os, "killpg", killpg)
    pids: list[int] = []
    try:
        with pytest.raises(SubprocessException, match=r"did not exit after SIGTERM$"):
            async with python(SLEEPING, grace=0.05) as process:
                pids.append(process.pid)

    finally:
        for pid in pids:
            kill(pid)


@inspectable
@pytest.mark.asyncio
async def test_failed_kill_of_descendants_fails_cleanup(monkeypatch: pytest.MonkeyPatch) -> None:
    def failing(*args: object) -> int:
        raise OSError(errno.EIO, "Input/output error")

    monkeypatch.setattr(processes_module, "_kill_verified", failing)
    pids: list[int] = []
    try:
        with pytest.raises(SubprocessException, match="Failed to stop descendants") as failure:
            async with python(GRANDCHILD.format(after=SLEEPING), grace=GRACE) as process:
                pids.append(process.pid)
                pids.append(int(await process.stdout.readline()))

        assert isinstance(failure.value.__cause__, OSError)
        assert not alive(pids[0])  # the program itself was stopped through its group

    finally:
        for pid in pids:
            kill(pid)


@pytest.mark.asyncio
async def test_stop_cancelled_before_it_ran_kills_the_group(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    scope = python(SLEEPING, grace=30)
    process = await scope.__aenter__()

    def cancelled(coroutine: Coroutine[None, None, object]) -> asyncio.Task[object]:
        task = asyncio.create_task(coroutine)
        task.cancel()  # before its first step
        return task

    sent: list[int] = []
    original = os.killpg

    def killpg(pgid: int, signum: int) -> None:
        sent.append(signum)
        original(pgid, signum)

    monkeypatch.setattr(processes_module, "create_task", cancelled)
    monkeypatch.setattr(processes_module.os, "killpg", killpg)
    try:
        with pytest.raises(asyncio.CancelledError):
            await scope.__aexit__(None, None, None)

        assert sent == [signal.SIGKILL]
        async with asyncio.timeout(5):
            assert await process.wait() == -signal.SIGKILL

    finally:
        kill(process.pid)


@pytest.mark.asyncio
async def test_kill_runs_on_the_loop_once_the_inspector_is_shut_down(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    executor = ThreadPoolExecutor(max_workers=1)
    executor.shutdown()  # as at interpreter exit
    monkeypatch.setattr(processes_module, "_inspector", lambda: executor)
    killed: list[tuple[object, object, int]] = []

    def kill_verified(known: object, marked: object) -> object:
        killed.append((known, marked, threading.get_ident()))
        return processes_module._Kills(unverified=1, refused=0)  # noqa: SLF001

    monkeypatch.setattr(processes_module, "_kill_verified", kill_verified)
    identity = processes_module._ProcessIdentity(pid=FREE_PID, pgid=FREE_PID, started=1)  # noqa: SLF001
    assert await processes_module._killed_verified((identity,), (), 1.0) == processes_module._Kills(  # noqa: SLF001
        unverified=1, refused=0
    )
    assert killed == [((identity,), (), threading.get_ident())]


def test_reads_work_in_a_child_of_fork() -> None:
    # the parent's inspector thread is started and a read is left waiting on its lock
    processes_module._reads.requested(None).result(timeout=5)  # noqa: SLF001
    with processes_module._reads._lock:  # noqa: SLF001
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", DeprecationWarning)  # forking a threaded process
            child = os.fork()

    if child == 0:
        try:
            processes_module._reads.requested(None).result(timeout=5)  # noqa: SLF001

        except BaseException:
            os._exit(1)

        os._exit(0)

    _, status = os.waitpid(child, 0)
    assert os.waitstatus_to_exitcode(status) == 0


def test_markers_work_in_a_child_of_fork() -> None:
    used = SubprocessMarker.fresh()
    python("pass", marker=used)
    # the lock of the used markers is held by another thread while this one forks: the child
    # inherits the lock held, but not the thread which would release it
    holding = threading.Event()
    forked = threading.Event()

    def hold() -> None:
        with processes_module._used_markers._lock:  # noqa: SLF001
            holding.set()
            forked.wait(timeout=5)

    holder = threading.Thread(target=hold)
    holder.start()
    assert holding.wait(timeout=5)
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", DeprecationWarning)  # forking a threaded process
        child = os.fork()

    if child == 0:
        try:
            python("pass", marker=SubprocessMarker.fresh())  # takes the lock
            try:
                python("pass", marker=used)

            except SubprocessException:
                os._exit(0)  # issued by the parent

        except BaseException:
            os._exit(1)

        os._exit(2)

    forked.set()
    holder.join()
    # bounded: a child hanging on the inherited lock is killed and fails the test
    deadline = time.monotonic() + 5
    while (status := os.waitpid(child, os.WNOHANG)) == (0, 0):
        if time.monotonic() > deadline:
            kill(child)
            os.waitpid(child, 0)
            pytest.fail("the child of fork hangs on the lock of the used markers")

        time.sleep(0.01)

    assert os.waitstatus_to_exitcode(status[1]) == 0


def exit_code_in_child_of_fork(child: Callable[[], int], /) -> int:
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", DeprecationWarning)  # forking a threaded process
        pid = os.fork()

    if pid == 0:
        code = 1
        try:
            code = child()

        finally:
            os._exit(code)

    # bounded: a hanging child is killed and fails the test
    deadline = time.monotonic() + 10
    while (status := os.waitpid(pid, os.WNOHANG)) == (0, 0):
        if time.monotonic() > deadline:
            kill(pid)
            os.waitpid(pid, 0)
            pytest.fail("the child of fork hangs")

        time.sleep(0.01)

    return os.waitstatus_to_exitcode(status[1])


def test_marker_issued_before_fork_is_refused_in_the_child() -> None:
    marker = SubprocessMarker.fresh()

    def child() -> int:
        try:
            python("pass", marker=marker)

        except SubprocessException as exc:
            if "issued by another process" not in str(exc) or marker.issuer == os.getpid():
                return 3

            python("pass", marker=SubprocessMarker.fresh())  # issued in the child
            return 0

        return 2  # accepted: both processes would launch with one marker

    assert exit_code_in_child_of_fork(child) == 0
    python("pass", marker=marker)  # still unused in the process which issued it


def test_manager_given_a_marker_is_entered_only_in_the_issuing_process() -> None:
    scope = python("pass", grace=GRACE, marker=SubprocessMarker.fresh())

    async def entered() -> int:
        async with scope as process:
            return await process.wait()

    def child() -> int:
        try:
            asyncio.run(entered())

        except SubprocessException as exc:
            return 0 if "issued by another process" in str(exc) else 3

        return 2  # started: both processes would launch with one marker

    assert exit_code_in_child_of_fork(child) == 0
    assert asyncio.run(entered()) == 0


@pytest.mark.skipif(sys.platform not in ("darwin", "linux"), reason="no marker")
def test_manager_without_marker_entered_on_both_sides_of_fork_uses_two_markers() -> None:
    scope = python("import os; print(os.environ['HAIWAY_SUBPROCESS'])", grace=GRACE)

    async def received() -> bytes:
        async with scope as process:
            return (await process.stdout.read()).strip()

    read_end, write_end = os.pipe()

    def child() -> int:
        os.write(write_end, asyncio.run(received()))
        return 0

    try:
        code = exit_code_in_child_of_fork(child)

    finally:
        os.close(write_end)

    with os.fdopen(read_end, "rb") as reading:
        theirs = reading.read()

    assert code == 0
    ours = asyncio.run(received())
    assert theirs
    assert ours
    assert theirs != ours


# an intermediate in the group of the program, which starts a grandchild in a session of its own
# without the marker: once the intermediate is gone, neither the tree nor the sweep reaches it
DETACHING = """
import subprocess, sys, time
subprocess.Popen([sys.executable, "-c", '''
import subprocess, sys, time
grandchild = subprocess.Popen(
    ["/usr/bin/env", "-u", "HAIWAY_SUBPROCESS",
     sys.executable, "-c", "import time; time.sleep(61)"],
    start_new_session=True,
)
print("grandchild", grandchild.pid, flush=True)
time.sleep(61)
'''])
time.sleep(61)
"""


async def detached(process: Subprocess, pids: list[int]) -> tuple[int, int]:
    # the intermediate and the grandchild, added to the pids to clean up as soon as known
    name, grandchild = (await process.stdout.readline()).split()
    assert name == b"grandchild"
    pids.append(int(grandchild))
    entry = processes_module._entry(int(grandchild))  # noqa: SLF001
    assert isinstance(entry, processes_module._Entry)  # noqa: SLF001
    pids.append(entry.ppid)
    return entry.ppid, int(grandchild)  # ty: ignore[unsound-return] - not typed on every system


async def orphan(intermediate: int, grandchild: int) -> None:
    kill(intermediate)
    async with asyncio.timeout(5):
        # reparented, out of the tree of the program - not at once on macOS
        while True:
            entry = processes_module._entry(grandchild)  # noqa: SLF001
            assert isinstance(entry, processes_module._Entry)  # noqa: SLF001
            if entry.ppid != intermediate:
                return

            await asyncio.sleep(0.01)


def warnings_logged(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [record.getMessage() for record in caplog.records if record.levelno >= logging.WARNING]


def recorded(process: Any) -> list[Any]:  # noqa: ANN401 - what it keeps depends on the system
    return list(process._recorded.identities)  # noqa: SLF001


def gated_reads(
    monkeypatch: pytest.MonkeyPatch,
    results: list[tuple[threading.Event, Any]],
) -> list[None]:
    # the first reads wait for their gate, bounded so a failure cannot hold the inspector, and
    # return the table given for them, or what a given function makes of the real read. Later
    # reads are real. Returns one item per read started
    original = processes_module._table  # noqa: SLF001
    started: list[None] = []

    def read(markers: frozenset[str]) -> object:
        index = len(started)
        started.append(None)
        if index < len(results):
            gate, result = results[index]
            gate.wait(timeout=5)
            return result(original(markers)) if callable(result) else result

        return original(markers)

    monkeypatch.setattr(processes_module, "_table", read)
    return started


async def reads_started(started: list[None], count: int) -> None:
    async with asyncio.timeout(5):
        while len(started) < count:
            await asyncio.sleep(0.01)


@inspectable
@pytest.mark.asyncio
async def test_snapshot_keeps_orphaned_descendants_killed_at_exit() -> None:
    pids: list[int] = []
    try:
        async with ctx.scope("test", disposables=(python(DETACHING, grace=GRACE),)):
            process = ctx.state(Subprocess)
            pids.append(process.pid)
            intermediate, grandchild = await detached(process, pids)
            await Subprocess.snapshot()
            await orphan(intermediate, grandchild)

        assert await gone(grandchild)

    finally:
        for pid in pids:
            kill(pid)


@pytest.mark.asyncio
async def test_snapshot_of_reaped_process_reads_nothing(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    started = gated_reads(monkeypatch, [])
    with caplog.at_level(logging.WARNING):
        async with python("pass", grace=GRACE) as process:
            async with asyncio.timeout(5):
                assert await process.wait() == 0

            assert await process.snapshot() is None
            assert started == []
            assert recorded(process) == []

    assert warnings_logged(caplog) == []


@pytest.mark.asyncio
async def test_snapshot_after_exit_has_no_effect(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    pid: int | None = None
    try:
        async with python(SLEEPING, grace=GRACE) as process:
            pid = process.pid

        started = gated_reads(monkeypatch, [])
        with caplog.at_level(logging.WARNING):
            assert await process.snapshot() is None

        assert started == []
        assert warnings_logged(caplog) == []

    finally:
        if pid is not None:
            kill(pid)


@inspectable
@pytest.mark.asyncio
async def test_failed_snapshot_is_logged_not_raised(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    def failing(markers: frozenset[str]) -> Never:
        raise OSError(errno.EIO, "Input/output error")

    pid: int | None = None
    try:
        async with python(SLEEPING, grace=GRACE) as process:
            pid = process.pid
            monkeypatch.setattr(processes_module, "_table", failing)
            with caplog.at_level(logging.WARNING):
                await process.snapshot()

            assert f"Subprocess {pid} snapshot was incomplete: discovery OSError" in caplog.text
            assert recorded(process) == []
            monkeypatch.undo()

    finally:
        if pid is not None:
            kill(pid)


def listing(*found: Any) -> object:  # noqa: ANN401 - identities, see above
    # a read listing the given identities as children of their group leader
    return table(
        {
            item.pid: processes_module._Entry(ppid=item.pgid, identity=item, zombie=False)  # noqa: SLF001
            for item in found
        }
    )


@inspectable
@pytest.mark.asyncio
async def test_concurrent_and_cancelled_snapshots_lose_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    gates = [threading.Event() for _ in range(3)]
    pid: int | None = None
    try:
        async with python(SLEEPING, grace=GRACE) as process:
            pid = process.pid
            first, second, dropped = (
                processes_module._ProcessIdentity(pid=FREE_PID + offset, pgid=pid, started=1)  # noqa: SLF001
                for offset in range(3)
            )
            started = gated_reads(
                monkeypatch,
                [
                    (gates[0], listing(first)),
                    (gates[1], listing(second)),
                    (gates[2], listing(first, second, dropped)),
                ],
            )
            # two reads of their own: the second is requested while the first runs
            reading = asyncio.create_task(process.snapshot())
            await reads_started(started, 1)
            following = asyncio.create_task(process.snapshot())
            await asyncio.sleep(0.05)  # requested, waiting behind the first read
            gates[1].set()
            gates[0].set()
            async with asyncio.timeout(5):
                await asyncio.gather(reading, following)

            assert len(started) == 2
            assert sorted(recorded(process)) == [first, second]

            # cancelled while its read runs: the read completes, nothing of it is recorded
            cancelled = asyncio.create_task(process.snapshot())
            await reads_started(started, 3)
            cancelled.cancel()
            with pytest.raises(asyncio.CancelledError):
                await cancelled

            assert sorted(recorded(process)) == [first, second]
            gates[2].set()
            async with asyncio.timeout(5):
                await process.snapshot()  # a real read, behind the cancelled one

            assert len(started) == 4
            assert sorted(recorded(process)) == [first, second]

    finally:
        for gate in gates:
            gate.set()

        if pid is not None:
            kill(pid)


@inspectable
@pytest.mark.asyncio
async def test_snapshot_reading_when_exit_begins_still_records(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    gate = threading.Event()
    pids: list[int] = []
    try:
        async with python(DETACHING, grace=1.0) as process:
            pids.append(process.pid)
            intermediate, grandchild = await detached(process, pids)
            await orphan(intermediate, grandchild)

            def adopted(found: Any) -> object:  # noqa: ANN401 - a table, whose type depends on the system
                # the orphan listed in the tree, as if read before it was orphaned
                entry = found.entries[grandchild]
                found.entries[grandchild] = entry._replace(ppid=process.pid)
                return found

            started = gated_reads(monkeypatch, [(gate, adopted)])
            reading = asyncio.create_task(process.snapshot())
            await reads_started(started, 1)
            # released once the exit has begun and taken the recorded set over
            asyncio.get_running_loop().call_later(0.1, gate.set)

        async with asyncio.timeout(5):
            await reading

        assert await gone(grandchild)

    finally:
        gate.set()
        for pid in pids:
            kill(pid)


@inspectable
@pytest.mark.asyncio
@pytest.mark.parametrize("since", ["exited", "reused"])
async def test_recorded_process_is_verified_before_the_kill(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    since: str,
) -> None:
    pids: list[int] = []
    try:
        with caplog.at_level(logging.WARNING):
            async with python(DETACHING, grace=GRACE) as process:
                pids.append(process.pid)
                intermediate, grandchild = await detached(process, pids)
                await process.snapshot()
                assert grandchild in [item.pid for item in recorded(process)]
                await orphan(intermediate, grandchild)
                if since == "exited":
                    kill(grandchild)
                    assert await gone(grandchild)

                else:
                    # its identifier now names a process started at another time
                    original = processes_module._entry  # noqa: SLF001

                    def entry(pid: int) -> object:
                        found = original(pid)
                        if pid == grandchild and isinstance(found, processes_module._Entry):  # noqa: SLF001
                            return found._replace(
                                identity=found.identity._replace(started=found.identity.started + 1)
                            )
                        return found

                    monkeypatch.setattr(processes_module, "_entry", entry)

        assert warnings_logged(caplog) == []
        if since == "reused":
            await asyncio.sleep(0.2)
            assert alive(grandchild)

    finally:
        monkeypatch.undo()
        for pid in pids:
            kill(pid)
