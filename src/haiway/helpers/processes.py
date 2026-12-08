import ctypes
import math
import os
import signal
import sys
from asyncio import (
    CancelledError,
    ReadTransport,
    StreamReader,
    StreamReaderProtocol,
    StreamWriter,
    Task,
    create_subprocess_exec,
    create_task,
    get_running_loop,
    shield,
    sleep,
    wait_for,
)
from asyncio.subprocess import PIPE, Process
from collections.abc import AsyncGenerator, Callable, Iterable, Mapping, Sequence
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from functools import cache
from pathlib import Path
from typing import BinaryIO, Final, NamedTuple, NoReturn, final, overload
from uuid import uuid4

from haiway.attributes import State
from haiway.context import ctx
from haiway.helpers.asynchrony import asynchronous
from haiway.helpers.statemethods import statemethod

__all__ = ("Subprocess", "SubprocessException")

_INSPECTABLE: Final[bool] = sys.platform == "darwin" or sys.platform.startswith("linux")
_MARKER: Final[str] = "HAIWAY_SUBPROCESS"


class SubprocessException(Exception):
    """Subprocess startup, platform or lifecycle failure."""


def _unsupported_platform() -> NoReturn:
    raise SubprocessException("Subprocess requires POSIX")


class _ProcessIdentity(NamedTuple):
    pid: int
    pgid: int
    # distinguishes a process from a later one which reuses its identifier
    started: int


class _Entry(NamedTuple):
    ppid: int
    identity: _ProcessIdentity


class _ProcBsdInfo(ctypes.Structure):
    # struct proc_bsdinfo of <sys/proc_info.h>, PROC_PIDTBSDINFO
    _fields_ = (
        ("pbi_flags", ctypes.c_uint32),
        ("pbi_status", ctypes.c_uint32),
        ("pbi_xstatus", ctypes.c_uint32),
        ("pbi_pid", ctypes.c_uint32),
        ("pbi_ppid", ctypes.c_uint32),
        ("pbi_uid", ctypes.c_uint32),
        ("pbi_gid", ctypes.c_uint32),
        ("pbi_ruid", ctypes.c_uint32),
        ("pbi_rgid", ctypes.c_uint32),
        ("pbi_svuid", ctypes.c_uint32),
        ("pbi_svgid", ctypes.c_uint32),
        ("rfu_1", ctypes.c_uint32),
        ("pbi_comm", ctypes.c_char * 16),
        ("pbi_name", ctypes.c_char * 32),
        ("pbi_nfiles", ctypes.c_uint32),
        ("pbi_pgid", ctypes.c_uint32),
        ("pbi_pjobc", ctypes.c_uint32),
        ("e_tdev", ctypes.c_uint32),
        ("e_tpgid", ctypes.c_uint32),
        ("pbi_nice", ctypes.c_int32),
        ("pbi_start_tvsec", ctypes.c_uint64),
        ("pbi_start_tvusec", ctypes.c_uint64),
    )


@cache
def _libproc() -> ctypes.CDLL:
    return ctypes.CDLL("libSystem.dylib", use_errno=True)


def _entry(
    pid: int,
    /,
) -> _Entry | None:
    # None when gone, not inspectable, or the platform offers no table
    if sys.platform == "darwin":
        info = _ProcBsdInfo()
        size: int = _libproc().proc_pidinfo(pid, 3, 0, ctypes.byref(info), ctypes.sizeof(info))
        if size != ctypes.sizeof(info) or info.pbi_pid != pid:
            return None

        return _Entry(
            ppid=info.pbi_ppid,
            identity=_ProcessIdentity(
                pid=pid,
                pgid=info.pbi_pgid,
                started=info.pbi_start_tvsec * 1_000_000 + info.pbi_start_tvusec,
            ),
        )

    elif _INSPECTABLE:
        try:
            content: str = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="replace")
            # the command name can contain anything, including spaces and parentheses
            fields: list[str] = content[content.rindex(")") + 2 :].split()
            return _Entry(
                ppid=int(fields[1]),
                identity=_ProcessIdentity(pid=pid, pgid=int(fields[2]), started=int(fields[19])),
            )

        except OSError, ValueError, IndexError:
            return None

    else:
        return None


def _descendants(
    group: int,
    /,
) -> Sequence[_ProcessIdentity]:
    # the process which leads the group, the members of the group and their descendants
    pids: Iterable[int]
    if sys.platform == "darwin":
        library: ctypes.CDLL = _libproc()
        count: int = library.proc_listallpids(None, 0)
        capacity: int = max(count, 0) + 64  # processes can appear between both calls
        buffer = (ctypes.c_int * capacity)()
        count = library.proc_listallpids(buffer, ctypes.sizeof(buffer))
        pids = tuple(buffer[index] for index in range(max(0, min(count, capacity))))

    else:
        try:
            pids = tuple(int(name) for name in os.listdir("/proc") if name.isdigit())

        except OSError:
            return ()

    entries: dict[int, _Entry] = {}
    children: dict[int, list[int]] = {}
    for pid in pids:
        if pid and (entry := _entry(pid)) is not None:
            entries[pid] = entry
            children.setdefault(entry.ppid, []).append(pid)

    members: Iterable[int] = (pid for pid, item in entries.items() if item.identity.pgid == group)
    pending: list[int] = [group, *members]
    seen: set[int] = {group}
    found: list[_ProcessIdentity] = []
    while pending:
        current: int = pending.pop()
        if current != group and current in entries and current not in seen:
            found.append(entries[current].identity)

        seen.add(current)
        pending.extend(child for child in children.get(current, ()) if child not in seen)

    return found


def _marked(
    marker: str,
    /,
) -> Sequence[_ProcessIdentity]:
    # the environment of a process is exact in /proc only - platform binaries on macOS hide
    # theirs, so a result there would be silently incomplete and nothing is reported
    if not sys.platform.startswith("linux") or not Path("/proc/self/environ").exists():
        return ()

    needle: bytes = f"{_MARKER}={marker}".encode()
    found: list[_ProcessIdentity] = []
    for item in Path("/proc").iterdir():
        if not item.name.isdigit() or int(item.name) == os.getpid():
            continue

        try:
            if (inspected := _entry(int(item.name))) is not None and needle in (
                item / "environ"
            ).read_bytes().split(b"\0"):
                found.append(inspected.identity)

        except OSError:
            continue  # gone or not ours

    return found


def _fresh(
    identity: _ProcessIdentity,
    /,
) -> _ProcessIdentity | None:
    # the identifier could have been reused since the snapshot
    current: _Entry | None = _entry(identity.pid)
    if current is None or current.identity.started != identity.started:
        return None

    return current.identity


def _ancestors() -> set[int]:
    if sys.platform == "win32":
        _unsupported_platform()

    # everything which must never be signalled: this process, its group and its ancestors
    found: set[int] = {os.getpid(), os.getpgrp()}
    pid: int = os.getppid()
    while pid > 1 and pid not in found:
        found.add(pid)
        entry: _Entry | None = _entry(pid)
        pid = entry.ppid if entry is not None else 0

    return found


# Linux only - a descriptor of the process, which cannot be replaced by another one
_PIDFD_OPEN: Final[Callable[[int], int] | None] = getattr(os, "pidfd_open", None)
_PIDFD_SEND_SIGNAL: Final[Callable[[int, int], None] | None] = getattr(
    signal, "pidfd_send_signal", None
)


def _hit(
    identity: _ProcessIdentity,
    group: bool,
    /,
) -> bool:
    if sys.platform == "win32":
        _unsupported_platform()

    # verified by its start time right before the signal. where a process descriptor is
    # available it is opened first, so the process cannot be replaced after the check
    handle: int = -1
    try:
        if _PIDFD_OPEN is not None and _PIDFD_SEND_SIGNAL is not None:
            try:
                handle = _PIDFD_OPEN(identity.pid)

            except ProcessLookupError, PermissionError:
                raise

            except OSError:
                pass  # not supported by the kernel, the check alone has to do

        if (current := _fresh(identity)) is None:
            return False

        if group and current.pgid == identity.pgid:
            os.killpg(identity.pgid, signal.SIGKILL)

        elif handle >= 0 and _PIDFD_SEND_SIGNAL is not None:
            _PIDFD_SEND_SIGNAL(handle, signal.SIGKILL)

        else:
            os.kill(identity.pid, signal.SIGKILL)

        return True

    except ProcessLookupError, PermissionError:
        return False

    finally:
        if handle >= 0:
            os.close(handle)


def _kill_verified(
    known: Iterable[_ProcessIdentity],
    marked: Iterable[_ProcessIdentity],
    /,
) -> int:
    # the init process, this one, its group and its ancestors are never signalled, whatever
    # they carry. what was marked gets the process alone, never its group
    protected: set[int] = _ancestors()
    killed: set[int] = set()
    for identity, owned in (*((item, True) for item in known), *((item, False) for item in marked)):
        if identity.pid <= 1 or identity.pid in protected:
            continue

        # a leader of a group of its own takes the group with it
        group: bool = (
            owned
            and identity.pgid == identity.pid
            and identity.pgid > 1
            and identity.pgid not in protected
        )
        if _hit(identity, group):
            killed.add(identity.pid)

    return len(killed)


@asynchronous
def _scan(
    pid: int,
    reaped: bool,
    /,
) -> Sequence[_ProcessIdentity]:
    # What the process left running: its group and descendants - the group of a process which
    # is gone too. Its identifier is not reused while the group has members, and nobody but the
    # leader can start a group with it, so a holder of the identifier of a reaped process means
    # the group is empty, and a group found without a holder is the one of the process.
    leader: _Entry | None = _entry(pid)
    if leader is not None and (reaped or leader.ppid != os.getpid()):
        return ()

    return _descendants(pid)


@asynchronous
def _reap(
    known: Sequence[_ProcessIdentity],
    marker: str,
    /,
) -> int:
    return _kill_verified(known, _marked(marker))


async def _completed[Result](task: Task[Result], /) -> Result:
    cancelled = False
    while not task.done():
        try:
            await shield(task)
        except CancelledError:
            if task.cancelled():
                raise
            cancelled = True
        except Exception:
            break

    if cancelled:
        # Retrieve failures even if cancellation takes precedence.
        if not task.cancelled():
            task.exception()
        raise CancelledError

    return task.result()


async def _open_pipe() -> tuple[ReadTransport, StreamReader, int]:
    read_fd, write_fd = os.pipe()
    source: BinaryIO = os.fdopen(read_fd, "rb", buffering=0)
    try:
        reader = StreamReader()
        transport, _ = await get_running_loop().connect_read_pipe(
            lambda: StreamReaderProtocol(reader), source
        )
        return transport, reader, write_fd
    except BaseException:
        source.close()
        os.close(write_fd)
        raise


@asynchronous
def _signal_group(pid: int, reaped: bool, signum: int) -> bool:
    if sys.platform == "win32":
        _unsupported_platform()

    if reaped:
        try:
            os.getpgid(pid)
        except ProcessLookupError:
            pass  # a surviving group reserves its leader's identifier
        except PermissionError:
            return False
        else:
            return False  # the leader's identifier has been reused

    try:
        os.killpg(pid, signum)
        return True
    except ProcessLookupError:
        return False


async def _stop(process: Process, marker: str, grace: float) -> None:
    if sys.platform == "win32":
        _unsupported_platform()

    # Snapshot before closing stdin: descendants can otherwise be orphaned first.
    known = await _scan(process.pid, process.returncode is not None) if _INSPECTABLE else ()
    if process.stdin is not None:
        process.stdin.close()

    try:
        await wait_for(process.wait(), grace)
    except TimeoutError:
        pass

    for signum in (signal.SIGTERM, signal.SIGKILL):
        # A surviving group cannot coexist with a reused leader PID.
        if not await _signal_group(process.pid, process.returncode is not None, signum):
            break

        if signum == signal.SIGTERM:
            await sleep(grace)

    if _INSPECTABLE:
        await _reap(known, marker)

    try:
        await wait_for(process.wait(), grace)
    except TimeoutError:
        raise SubprocessException("Subprocess did not exit after SIGKILL") from None


def _abort_stdin(process: Process | None) -> None:
    if process is not None and process.stdin is not None:
        transport = process.stdin.transport
        if not transport.is_closing() or transport.get_write_buffer_size():
            transport.abort()


@asynccontextmanager
async def _running(
    executable: str,
    arguments: Sequence[str],
    environment: Mapping[str, str],
    directory: Path | str,
    descriptors: Sequence[int],
    grace: float,
) -> AsyncGenerator[Subprocess]:
    pipes: list[ReadTransport] = []
    write_ends: list[int] = []
    process: Process | None = None
    marker = uuid4().hex
    try:
        stdout_transport, stdout, stdout_fd = await _open_pipe()
        pipes.append(stdout_transport)
        write_ends.append(stdout_fd)
        stderr_transport, stderr, stderr_fd = await _open_pipe()
        pipes.append(stderr_transport)
        write_ends.append(stderr_fd)
        starting = create_task(
            create_subprocess_exec(
                executable,
                *arguments,
                stdin=PIPE,
                stdout=stdout_fd,
                stderr=stderr_fd,
                cwd=directory,
                env={**environment, _MARKER: marker},
                start_new_session=True,
                pass_fds=tuple(descriptors),
            )
        )
        try:
            process = await _completed(starting)
        except CancelledError:
            # Starting a process is not cancellable once handed to the OS.
            if starting.done() and not starting.cancelled() and starting.exception() is None:
                process = starting.result()
            raise
        except OSError, ValueError:
            raise SubprocessException("Failed to start subprocess") from None
        finally:
            for descriptor in write_ends:
                os.close(descriptor)
            write_ends.clear()

        ctx.record_debug(event="subprocess.started", attributes={"process.pid": process.pid})
        yield Subprocess(process=process, stdout=stdout, stderr=stderr)
    finally:
        failure = sys.exception()
        try:
            if process is not None:
                await _completed(create_task(_stop(process, marker, grace)))
                ctx.record_debug(
                    event="subprocess.stopped", attributes={"process.pid": process.pid}
                )
        except Exception as exc:
            ctx.log_error("Failed to stop subprocess", exception=exc)
            if failure is None:
                raise
        finally:
            _abort_stdin(process)
            for descriptor in write_ends:
                os.close(descriptor)
            for pipe in pipes:
                pipe.close()


@final
class Subprocess(State):
    """A scope-owned process with raw asyncio standard streams.

    Consume stdout and stderr concurrently when both may fill their pipes.
    Stream contents, arguments and environment values are never logged.
    """

    @classmethod
    def running(
        cls,
        executable: str,
        /,
        *arguments: str,
        environment: Mapping[str, str],
        directory: Path | str,
        descriptors: Sequence[int] = (),
        grace: float = 2.0,
    ) -> AbstractAsyncContextManager[Subprocess]:
        """Start a process on scope entry and stop its tree on exit.

        Parameters
        ----------
        executable : str
            Program to execute directly, without a shell.
        *arguments : str
            Arguments passed unchanged to the program.
        environment : Mapping[str, str]
            Complete child environment; copy os.environ explicitly to inherit it.
        directory : Path | str
            Working directory.
        descriptors : Sequence[int], optional
            Additional file descriptors inherited by the child.
        grace : float, optional
            Finite positive seconds allowed for each shutdown step.

        Returns
        -------
        AbstractAsyncContextManager[Subprocess]
            Single-use context manager, also usable as a scope disposable.
            Exit closes stdin, then sends SIGTERM and SIGKILL to the process
            group. Discovered descendants are killed too. Cleanup completes
            before cancellation propagates.

        Raises
        ------
        SubprocessException
            If POSIX is unavailable, grace is invalid, or startup/cleanup fails.

        Notes
        -----
        Linux and macOS inspect descendants at shutdown. Linux also finds
        orphaned descendants through an inherited environment marker. A child
        that escapes its group and is orphaned before inspection on macOS, or
        removes the marker on Linux, may survive. This is resource management,
        not a sandbox for hostile programs.
        """
        if os.name != "posix":
            _unsupported_platform()
        if not math.isfinite(grace) or grace <= 0:
            raise SubprocessException("Subprocess grace must be finite and positive")

        return _running(
            executable, arguments, dict(environment), directory, tuple(descriptors), grace
        )

    @property
    def stdin(self) -> StreamWriter:
        """Standard input writer, owned by the process."""
        stdin = self._process.stdin
        assert stdin is not None  # nosec: B101
        return stdin

    @property
    def pid(self) -> int:
        """Process identifier."""
        return self._process.pid

    @property
    def returncode(self) -> int | None:
        """Exit code, or None while running; negative for a terminating signal."""
        return self._process.returncode

    @overload
    @classmethod
    async def wait(cls) -> int: ...
    @overload
    async def wait(self) -> int: ...
    @statemethod
    async def wait(self) -> int:
        """Wait for the process to exit while consuming both streams separately.

        Returns
        -------
        int
            Exit code, negative for a terminating signal. A child holding an
            output pipe does not delay this wait.
        """
        return await self._process.wait()

    stdout: StreamReader
    stderr: StreamReader
    _process: Process

    def __init__(
        self,
        *,
        process: Process,
        stdout: StreamReader,
        stderr: StreamReader,
    ) -> None:
        super().__init__(_process=process, stdout=stdout, stderr=stderr)
