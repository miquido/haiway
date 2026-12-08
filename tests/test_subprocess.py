import asyncio
import ctypes
import os
import signal
import subprocess
import sys
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest

from haiway import Subprocess, ctx
from haiway.helpers import SubprocessException
from haiway.helpers import processes as processes_module

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="requires POSIX")

inspectable = pytest.mark.skipif(
    not processes_module._INSPECTABLE,
    reason="requires an inspectable process table",
)

ENVIRONMENT: Mapping[str, str] = {"PASSED": "value"}


def python(
    code: str,
    /,
    *,
    environment: Mapping[str, str] = ENVIRONMENT,
    **parameters: Any,
) -> Any:
    return Subprocess.running(
        sys.executable,
        "-c",
        code,
        environment=environment,
        directory=os.getcwd(),
        **parameters,
    )


def alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)

    except ProcessLookupError:
        return False

    # Zombies are already stopped; an orphan may await collection by init.
    if sys.platform == "darwin":
        info = processes_module._ProcBsdInfo()
        size = processes_module._libproc().proc_pidinfo(
            pid, 3, 0, ctypes.byref(info), ctypes.sizeof(info)
        )
        return size == ctypes.sizeof(info) and info.pbi_status != 5

    try:
        content = Path(f"/proc/{pid}/stat").read_text()
        return content[content.rindex(")") + 2 :].split()[0] != "Z"
    except FileNotFoundError:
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
# a descendant in its own session holding the output, the process stays alive
GRANDCHILD = """
import subprocess, sys, time
child = subprocess.Popen(
    [sys.executable, "-c", "import time; time.sleep(60)"],
    start_new_session=True,
)
print(child.pid, flush=True)
{after}
"""


@pytest.mark.asyncio
async def test_standard_streams_and_exit_code() -> None:
    async with python(ECHO, grace=0.05) as process:
        process.stdin.write(b"hello\nworld\n")
        await process.stdin.drain()
        process.stdin.close()
        assert await process.stdout.read() == b"HELLO\nWORLD\n"
        assert await process.stderr.read() == b""
        assert await process.wait() == 0
        assert process.returncode == 0

    async with python(
        "import sys; sys.stderr.write('problem'); sys.exit(3)", grace=0.05
    ) as process:
        assert await process.stderr.read() == b"problem"
        assert await process.wait() == 3


@pytest.mark.asyncio
async def test_available_from_context() -> None:
    async with ctx.scope("test", disposables=(python(ECHO, grace=0.05),)):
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
    async with python(code, grace=0.05) as process:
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
        async with python("import os; os.write(1, b'x' * 10000000)", grace=0.05) as process:
            await asyncio.sleep(0.1)
    assert process.returncode is not None


@pytest.mark.asyncio
@pytest.mark.parametrize("after", ["import time; time.sleep(60)", "pass"])
async def test_process_group_children_are_stopped(after: str) -> None:
    code = GRANDCHILD.replace("start_new_session=True,", "").format(after=after)
    async with python(code, grace=0.05) as process:
        child = int(await process.stdout.readline())
    assert await gone(process.pid)
    assert await gone(child)


@inspectable
@pytest.mark.asyncio
async def test_child_in_own_session_is_stopped() -> None:
    async with python(
        GRANDCHILD.format(after="import time; time.sleep(60)"), grace=0.05
    ) as process:
        child = int(await process.stdout.readline())
    assert await gone(child)


@pytest.mark.asyncio
async def test_cancellation_and_body_failure_stop_process() -> None:
    ready = asyncio.Event()
    pids: list[int] = []

    async def run() -> None:
        async with python("import time; time.sleep(60)", grace=0.1) as process:
            pids.append(process.pid)
            ready.set()
            await asyncio.sleep(60)

    task = asyncio.create_task(run())
    await ready.wait()
    task.cancel()
    await asyncio.sleep(0.02)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert await gone(pids[0])

    with pytest.raises(ValueError, match="body failed"):
        async with python("import time; time.sleep(60)", grace=0.05) as process:
            raise ValueError("body failed")
    assert await gone(process.pid)


@pytest.mark.asyncio
async def test_cancelled_startup_cleans_up(monkeypatch: pytest.MonkeyPatch) -> None:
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
    scope = python("import time; time.sleep(60)", grace=0.05)
    task = asyncio.create_task(scope.__aenter__())
    await started.wait()
    task.cancel()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert await gone(pids[0])


@pytest.mark.asyncio
async def test_wait_does_not_wait_for_inherited_output_pipe() -> None:
    code = GRANDCHILD.replace("start_new_session=True,", "").format(after="pass")
    async with python(code, grace=0.05) as process:
        child = int(await process.stdout.readline())
        async with asyncio.timeout(5):
            assert await process.wait() == 0
    assert await gone(child)


@pytest.mark.asyncio
async def test_environment_snapshot_and_no_implicit_inheritance(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SHOULD_NOT_PASS", "SECRET")
    environment = {"PASSED": "before"}
    scope = python(
        "import os; print(os.getenv('PASSED'), os.getenv('SHOULD_NOT_PASS'))",
        environment=environment,
        grace=0.05,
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
        async with python(code, descriptors=(writer,), grace=0.05) as process:
            assert await process.wait() == 0
        assert os.read(reader, 6) == b"passed"
        async with python(code, grace=0.05) as process:
            assert await process.wait() != 0
    finally:
        os.close(reader)
        os.close(writer)


@pytest.mark.asyncio
async def test_start_failure_hides_parameters() -> None:
    with pytest.raises(SubprocessException) as failure:
        async with Subprocess.running("/no/such/program", "SECRET", environment={}, directory="."):
            pass
    assert "SECRET" not in str(failure.value)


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
        entry = processes_module._entry(victim.pid)
        assert entry is not None
        stale = entry.identity._replace(started=entry.identity.started + 1)
        kill = processes_module._kill_verified
        assert kill([stale], [stale]) == 0
        assert victim.poll() is None
        assert kill([entry.identity], []) == 1
        assert victim.wait(timeout=5) == -signal.SIGKILL

    finally:
        if victim.poll() is None:
            victim.kill()

        victim.wait()


def identity(pid: int, pgid: int | None = None) -> Any:
    return processes_module._ProcessIdentity(pid=pid, pgid=pid if pgid is None else pgid, started=1)


@pytest.fixture
def hits(monkeypatch: pytest.MonkeyPatch) -> list[tuple[int, bool]]:
    # nothing is signalled - the identities pass the freshness check, so the guards decide
    recorded: list[tuple[int, bool]] = []
    monkeypatch.setattr(
        processes_module,
        "_hit",
        lambda target, group: recorded.append((target.pid, group)) or True,
    )
    return recorded


@inspectable
def test_init_and_own_process_tree_are_never_signalled(hits: list[tuple[int, bool]]) -> None:
    protected = [identity(1), identity(0), identity(os.getpid()), identity(os.getpgrp())]
    parent = processes_module._entry(os.getppid())
    if parent is not None:
        protected.append(parent.identity)

    # known ones may take their group, marked ones never do - neither reaches these
    assert processes_module._kill_verified(protected, protected) == 0
    assert hits == []
    # a group which is the one of init or our own is not signalled for a member either
    member = identity(os.getpid() + 100_000, os.getpgrp())
    assert processes_module._kill_verified([member], []) == 1
    assert hits == [(member.pid, False)]


@inspectable
def test_marked_processes_get_no_group_and_known_leaders_do(hits: list[tuple[int, bool]]) -> None:
    other = os.getpid() + 100_000
    processes_module._kill_verified([identity(other)], [identity(other + 1)])
    assert hits == [(other, True), (other + 1, False)]


@inspectable
@pytest.mark.asyncio
@pytest.mark.parametrize("leader_exits", [True, False])
async def test_uninspectable_group_is_stopped_after_leader_exit(
    monkeypatch: pytest.MonkeyPatch, leader_exits: bool
) -> None:
    monkeypatch.setattr(processes_module, "_INSPECTABLE", False)
    code = """
import subprocess, sys, time
child = subprocess.Popen([sys.executable, '-c',
    'import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); '
    'print("ready", flush=True); time.sleep(60)'])
print(child.pid, flush=True)
""" + ("" if leader_exits else "time.sleep(60)\n")
    child: int | None = None
    try:
        async with python(code, grace=0.1) as process:
            ready = False
            for _ in range(2):
                record = await process.stdout.readline()
                if record == b"ready\n":
                    ready = True
                else:
                    child = int(record)
            assert ready and child is not None
            if leader_exits:
                async with asyncio.timeout(5):
                    assert await process.wait() == 0
        assert await gone(child, timeout=1)
    finally:
        if child is not None and alive(child):
            os.kill(child, signal.SIGKILL)


@pytest.mark.asyncio
@pytest.mark.parametrize("permission", [False, True])
async def test_uninspectable_reaped_reused_pid_is_not_signalled(
    monkeypatch: pytest.MonkeyPatch, permission: bool
) -> None:
    monkeypatch.setattr(processes_module, "_INSPECTABLE", False)

    def getpgid(pid: int) -> int:
        if permission:
            raise PermissionError
        return pid

    monkeypatch.setattr(processes_module.os, "getpgid", getpgid)
    signals: list[int] = []
    monkeypatch.setattr(processes_module.os, "killpg", lambda pid, sig: signals.append(pid))
    assert not await processes_module._signal_group(12345, True, signal.SIGKILL)
    assert not signals


@inspectable
@pytest.mark.asyncio
async def test_stdin_buffer_is_discarded_when_escaped_child_holds_pipe(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(processes_module, "_INSPECTABLE", False)
    code = GRANDCHILD.format(after="pass")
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
        if child is not None and alive(child):
            os.kill(child, signal.SIGKILL)
