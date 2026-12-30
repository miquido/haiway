import ctypes
import errno
import math
import os
import signal
import sys
import time
from asyncio import (
    CancelledError,
    ReadTransport,
    StreamReader,
    StreamReaderProtocol,
    StreamWriter,
    Task,
    Timeout,
    create_subprocess_exec,
    create_task,
    get_running_loop,
    shield,
    sleep,
    timeout,
    wait_for,
    wrap_future,
)
from asyncio import Future as AsyncFuture
from asyncio.subprocess import PIPE, Process
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import AbstractAsyncContextManager, suppress
from functools import cache, partial
from pathlib import Path
from threading import Lock
from types import TracebackType
from typing import (
    Any,
    BinaryIO,
    Final,
    Literal,
    NamedTuple,
    NoReturn,
    SupportsIndex,
    final,
    override,
)
from uuid import uuid4
from weakref import WeakSet

from haiway.attributes import State
from haiway.context import ctx
from haiway.helpers.statemethods import statemethod
from haiway.utils.completion import completed, retrieved

__all__ = ("Subprocess", "SubprocessException", "SubprocessMarker")

_STARTED_EVENT: Final[str] = "subprocess.started"
_STOPPED_EVENT: Final[str] = "subprocess.stopped"
_START_FAILED_EVENT: Final[str] = "subprocess.start_failed"
_STOP_FAILED_EVENT: Final[str] = "subprocess.stop_failed"
_MARKER: Final[str] = "HAIWAY_SUBPROCESS"
_POLL_INTERVAL: Final[float] = 0.01
_ENVIRONMENT_CHUNK: Final[int] = 64 * 1024


@final
class SubprocessException(Exception):
    """Subprocess startup, platform or lifecycle failure."""


@final
class SubprocessMarker:
    """Single-use marker of the processes started by one `Subprocess.running` call.

    On Linux and macOS the scope exit finds orphaned descendants by the
    environment variable HAIWAY_SUBPROCESS carrying this value. Launchers
    which build the environments of descendants themselves copy
    `environment` into them, so the sweep still finds those descendants.
    On macOS the system does not reveal the environment of Apple system
    binaries (such as /bin/sh or /bin/sleep), which the sweep never finds.

    A marker is used by the first `Subprocess.running` call it is passed to,
    whether its scope is entered or not; every later call refuses it. It is
    bound to the process which issued it: a child of fork refuses an inherited
    one, and the scope of a call given one is entered only in that process.
    Copies are the marker itself, and pickling raises TypeError: an unpickled
    marker would be a second, unused one with the same value.
    """

    __slots__ = ("__weakref__", "_issuer", "_value")

    @classmethod
    def fresh(cls) -> SubprocessMarker:
        """Issue a new marker with a random value.

        Returns
        -------
        SubprocessMarker
            Marker not yet used by any `Subprocess.running` call.
        """
        return cls()

    def __init__(self) -> None:
        self._value: Final[str] = uuid4().hex
        # a child of fork holds a copy: launching with it would share the sweep with the parent
        self._issuer: Final[int] = os.getpid()

    def __copy__(self) -> SubprocessMarker:
        return self

    def __deepcopy__(
        self,
        memo: dict[int, object],
    ) -> SubprocessMarker:
        return self

    @override
    def __reduce_ex__(
        self,
        protocol: SupportsIndex,
        /,
    ) -> NoReturn:
        # single use is checked by identity: a marker rebuilt by unpickling would be a second,
        # unused one with the same value, whose sweep would kill what the first scope left
        raise TypeError("SubprocessMarker cannot be pickled")

    @property
    def issuer(self) -> int:
        """Process which issued the marker, the only one which may use it.

        Returns
        -------
        int
            Process identifier of the issuer.
        """
        return self._issuer

    @property
    def environment(self) -> Mapping[str, str]:
        """Environment entries to copy into environments of descendants.

        Returns
        -------
        Mapping[str, str]
            On Linux and macOS the single entry HAIWAY_SUBPROCESS with the
            value of the marker, empty on every other platform.
        """
        if sys.platform == "linux" or sys.platform == "darwin":
            return {_MARKER: self._value}

        return {}  # ty: ignore[unsound-return] - an empty literal, of unknown values


# POSIX only - `Subprocess.running` refuses Windows. Every platform rule is a literal
# `sys.platform` comparison the type checker narrows: the process table is read through libproc
# on macOS and /proc on Linux, other systems stop the process group alone (see `_rescanned`);
# the environment marker is Linux and macOS only.
if sys.platform != "win32":
    if sys.platform == "linux" or sys.platform == "darwin":
        type _Marker = str

    else:
        type _Marker = None  # no marker is passed

    class _ProcessIdentity(NamedTuple):
        pid: int
        pgid: int
        # distinguishes a process from a later one which reuses its identifier
        started: int

    class _Entry(NamedTuple):
        ppid: int
        identity: _ProcessIdentity
        # exited, waiting for its parent to collect it - it can no longer be stopped
        zombie: bool

    # "denied" exists but may not be read by this user; _entry raises OSError or ValueError for
    # what fails to be read otherwise
    type _Lookup = _Entry | Literal["gone", "denied"]

    class _Table(NamedTuple):
        entries: dict[int, _Entry]
        # this process, its group and its ancestors - never signalled
        protected: frozenset[int]
        # the processes carrying each marker asked for
        marked: dict[str, list[_ProcessIdentity]]
        # processes which failed to be read, and processes which refused to be read
        unreadable: int
        refused: int

    @final
    class _Recorded:
        # The descendants recorded by Subprocess.snapshot and by the stop of its scope, which
        # kills them. Used on the loop of the process only. Each record takes its roots and
        # merges what it found in one step after a read - fresher first, nothing recorded
        # before is dropped - so no concurrent snapshot or rescan loses an entry. Once the stop
        # began no snapshot starts a read; one already reading still records what it finds.
        __slots__ = ("_identities", "_stage")

        def __init__(self) -> None:
            self._identities: tuple[_ProcessIdentity, ...] = ()
            self._stage: Literal["recording", "stopping"] = "recording"

        @property
        def identities(self) -> tuple[_ProcessIdentity, ...]:
            return self._identities

        @property
        def stopping(self) -> bool:
            return self._stage == "stopping"

        def begin_stop(self) -> None:
            self._stage = "stopping"

        def record(
            self,
            table: _Table,
            group: int | None,
            /,
        ) -> None:
            # the group, given only while the process is not reaped, and what was recorded are the
            # roots: what earlier records found is followed into this read
            fresh: tuple[_ProcessIdentity, ...] = _descendants(table, group, self._identities)
            self._identities = (*fresh, *(item for item in self._identities if item not in fresh))

    class _ForeignProcessTable(Exception):
        pass

    # process-wide on purpose, accepted by the user: one reader thread serves every scope, so a
    # read stuck in the kernel blocks one thread rather than one per stop
    @cache
    def _inspector() -> ThreadPoolExecutor:
        # every read of the process table runs on this one thread, never on the default executor.
        # a read stuck in the kernel makes later stops' reads time out and delays interpreter exit
        return ThreadPoolExecutor(max_workers=1, thread_name_prefix="haiway-subprocess")

    if sys.platform == "darwin":
        _PROC_PIDTBSDINFO: Final[int] = 3  # <sys/proc_info.h>
        _PROC_PIDT_SHORTBSDINFO: Final[int] = 13  # <sys/proc_info.h>
        _SZOMB: Final[int] = 5  # <sys/proc.h>
        _CTL_KERN: Final[int] = 1  # <sys/sysctl.h>
        _KERN_PROCARGS2: Final[int] = 49  # <sys/sysctl.h>
        # how long the area of a process still completing its exec is read again
        _ARGUMENTS_SETTLING: Final[float] = 0.02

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

        class _ProcBsdShortInfo(ctypes.Structure):
            # struct proc_bsdshortinfo of <sys/proc_info.h>, PROC_PIDT_SHORTBSDINFO - unlike
            # PROC_PIDTBSDINFO readable for processes of every user, but without the start time
            pbsi_ppid: int
            _fields_ = (
                ("pbsi_pid", ctypes.c_uint32),
                ("pbsi_ppid", ctypes.c_uint32),
                ("pbsi_pgid", ctypes.c_uint32),
                ("pbsi_status", ctypes.c_uint32),
                ("pbsi_comm", ctypes.c_char * 16),
                ("pbsi_flags", ctypes.c_uint32),
                ("pbsi_uid", ctypes.c_uint32),
                ("pbsi_gid", ctypes.c_uint32),
                ("pbsi_ruid", ctypes.c_uint32),
                ("pbsi_rgid", ctypes.c_uint32),
                ("pbsi_svuid", ctypes.c_uint32),
                ("pbsi_svgid", ctypes.c_uint32),
                ("pbsi_rfu", ctypes.c_uint32),
            )

        @cache
        def _libproc() -> ctypes.CDLL:
            # by its absolute path, so the working directory is never searched (DYLD_LIBRARY_PATH,
            # set only by the environment of this process, still applies). the function pointers
            # belong to this instance only
            library = ctypes.CDLL("/usr/lib/libSystem.B.dylib", use_errno=True)
            library.proc_pidinfo.argtypes = (
                ctypes.c_int,
                ctypes.c_int,
                ctypes.c_uint64,
                ctypes.c_void_p,
                ctypes.c_int,
            )
            library.proc_pidinfo.restype = ctypes.c_int
            library.proc_listallpids.argtypes = (ctypes.c_void_p, ctypes.c_int)
            library.proc_listallpids.restype = ctypes.c_int
            library.sysctl.argtypes = (
                ctypes.POINTER(ctypes.c_int),
                ctypes.c_uint,
                ctypes.c_void_p,
                ctypes.POINTER(ctypes.c_size_t),
                ctypes.c_void_p,
                ctypes.c_size_t,
            )
            library.sysctl.restype = ctypes.c_int
            return library

        def _libproc_error() -> OSError:
            # meaningful only right after a call which reported a failure
            code: int = ctypes.get_errno()
            return OSError(code, os.strerror(code))

        def _entry(
            pid: int,
            /,
        ) -> _Lookup:
            info = _ProcBsdInfo()
            size: Any = _libproc().proc_pidinfo(
                pid, _PROC_PIDTBSDINFO, 0, ctypes.byref(info), ctypes.sizeof(info)
            )
            if size <= 0:
                match ctypes.get_errno():
                    case errno.ESRCH:
                        return "gone"

                    case errno.EPERM:
                        return "denied"

                    case _:
                        raise _libproc_error()

            # a short read would leave the start time zero
            if size != ctypes.sizeof(info):
                raise ValueError(f"Unexpected information of process {pid}")

            return _Entry(
                ppid=info.pbi_ppid,
                identity=_ProcessIdentity(
                    pid=pid,
                    pgid=info.pbi_pgid,
                    started=info.pbi_start_tvsec * 1_000_000 + info.pbi_start_tvusec,
                ),
                zombie=info.pbi_status == _SZOMB,
            )

        def _parent(
            pid: int,
            /,
        ) -> int | None:
            # None once gone, or when even this information is refused
            info = _ProcBsdShortInfo()
            size: Any = _libproc().proc_pidinfo(
                pid, _PROC_PIDT_SHORTBSDINFO, 0, ctypes.byref(info), ctypes.sizeof(info)
            )
            if size <= 0:
                match ctypes.get_errno():
                    case errno.ESRCH | errno.EPERM:
                        return None

                    case _:
                        raise _libproc_error()

            if size != ctypes.sizeof(info):
                raise ValueError(f"Unexpected information of process {pid}")

            return info.pbsi_ppid

        # `ctypes` types neither what a library returns nor the elements of an array, and an
        # ignore needed on a single platform is refused as unused on the others
        def _pids() -> Sequence[Any]:
            library: ctypes.CDLL = _libproc()
            count: Any = library.proc_listallpids(None, 0)
            if count <= 0:
                raise _libproc_error()

            capacity: Any = count + 64  # processes can appear between both calls
            while True:
                buffer = (ctypes.c_int * capacity)()
                count = library.proc_listallpids(buffer, ctypes.sizeof(buffer))
                if count <= 0:
                    raise _libproc_error()

                if count < capacity:
                    return buffer[:count]

                capacity *= 2  # a full buffer may have left some out

        def _started_environment(
            area: bytes,
            /,
        ) -> list[bytes]:
            # The environment in the area KERN_PROCARGS2 returns: argc, the executable path,
            # padding, argc arguments, the environment up to an empty string, then strings of
            # the system. Parsed strictly, so an argument is never taken for an entry. Apple
            # system binaries end the area after their arguments: none of their environment.
            count: int = ctypes.sizeof(ctypes.c_int)
            if len(area) < count:
                raise ValueError("Unexpected arguments area of a process")

            arguments: int = ctypes.c_int.from_buffer_copy(area).value
            path_end: int = area.find(b"\0", count)
            if path_end < 0:
                raise ValueError("Unexpected arguments area of a process")

            # past the executable path and its padding; the last field follows the last NUL:
            # empty unless an entry was cut off
            fields: list[bytes] = area[path_end:].lstrip(b"\0").split(b"\0")
            last: int = len(fields) - 1
            index: int = arguments
            if arguments < 0 or index > last:
                raise ValueError("Unexpected arguments area of a process")

            environment: list[bytes] = fields[index:last]
            if b"" in environment:
                return environment[: environment.index(b"")]

            if fields[last]:
                raise ValueError("Unexpected arguments area of a process")

            return environment

        def _carried_at_start(
            buffer: ctypes.Array[ctypes.c_char],
            entries: Collection[bytes],
            pid: int,
            /,
        ) -> set[bytes]:
            # The given entries found in the environment area of the process.
            name = (ctypes.c_int * 3)(_CTL_KERN, _KERN_PROCARGS2, pid)
            deadline: float = time.monotonic() + _ARGUMENTS_SETTLING
            while True:
                # the size of the buffer on every call: the kernel replaces it with the size read
                size = ctypes.c_size_t(len(buffer))
                if _libproc().sysctl(name, len(name), buffer, ctypes.byref(size), None, 0) == 0:
                    break

                match ctypes.get_errno():
                    case errno.EIO if time.monotonic() < deadline:
                        # the kernel fails to copy the area of a process which is still
                        # completing its exec for a few milliseconds - a program which exits
                        # right after starting one would otherwise leave it unread
                        time.sleep(0.001)

                    case errno.EINVAL:
                        # gone, exiting or not dumpable (setuid) - the kernel does not tell which
                        raise PermissionError(errno.EINVAL, os.strerror(errno.EINVAL))

                    case _:
                        raise _libproc_error()

            if size.value >= len(buffer):
                # an area filling the buffer may be the end of a larger one
                raise ValueError("Unexpected arguments area of a process")

            return {
                entry
                for entry in _started_environment(ctypes.string_at(buffer, size.value))
                if entry in entries
            }

        def _environment_reader(
            entries: Collection[bytes],
            /,
        ) -> Callable[[int], set[bytes]]:
            # one buffer for a pass over the process table, of exactly ARG_MAX: the kernel refuses
            # a larger one and fills a smaller one with the end of the area only
            return partial(
                _carried_at_start, ctypes.create_string_buffer(os.sysconf("SC_ARG_MAX")), entries
            )

    elif sys.platform == "linux":

        def _entry(
            pid: int,
            /,
        ) -> _Lookup:
            try:
                content: str = Path(f"/proc/{pid}/stat").read_text(
                    encoding="utf-8", errors="replace"
                )

            except FileNotFoundError, ProcessLookupError:
                return "gone"

            except PermissionError:
                return "denied"

            try:
                # the command name can contain anything, including spaces and parentheses
                fields: list[str] = content[content.rindex(")") + 2 :].split()
                return _Entry(
                    ppid=int(fields[1]),
                    identity=_ProcessIdentity(
                        pid=pid, pgid=int(fields[2]), started=int(fields[19])
                    ),
                    zombie=fields[0] == "Z",
                )

            except IndexError as exc:
                raise ValueError(f"Unexpected information of process {pid}") from exc

        @cache
        def _own_namespace() -> bool:
            # Security boundary: a /proc of another PID namespace (mounted before `unshare -p`)
            # names processes by identifiers which kill and pidfd_open resolve to other
            # processes here - such a table is never trusted. Two independent numbers must
            # agree: the identifier it names this process by, and the parent it lists for it
            if os.readlink("/proc/self") != str(os.getpid()):
                return False

            parent: int = os.getppid()
            match _entry(os.getpid()):
                case _Entry(ppid=listed):
                    # read on both sides: this process may be reparented in between
                    return listed in (parent, os.getppid())

                case "gone" | "denied":
                    return False

        def _parent(
            pid: int,
            /,
        ) -> int | None:
            # None once gone or refused
            match _entry(pid):
                case _Entry(ppid=parent):
                    return parent

                case "gone" | "denied":
                    return None

        def _pids() -> Sequence[int]:
            if not _own_namespace():
                raise _ForeignProcessTable()

            return tuple(int(name) for name in os.listdir("/proc") if name.isdigit())

        def _environment_reader(
            entries: Collection[bytes],
            /,
        ) -> Callable[[int], set[bytes]]:
            return lambda pid: _carried(f"/proc/{pid}/environ", entries)

    def _ancestors() -> set[int]:
        # everything which must never be signalled: this process, its group and its ancestors,
        # up to init whatever the group is
        visited: set[int] = set()
        pid: int | None = os.getppid()
        while pid is not None and pid > 1 and pid not in visited:
            visited.add(pid)
            pid = _parent(pid)

        return {os.getpid(), os.getpgrp(), *visited}

    def _carried(
        path: str,
        entries: Collection[bytes],
        /,
    ) -> set[bytes]:
        # The given entries found whole among the NUL-delimited ones of the file. Read in
        # chunks, keeping no more of an entry than the longest given one: a process can widen
        # its environment without bound.
        longest: int = max(map(len, entries))
        found: set[bytes] = set()
        # the start of the entry being read, None once it is too long to be one of them
        current: bytes | None = b""
        with open(path, "rb", buffering=0) as file:
            while chunk := file.read(_ENVIRONMENT_CHUNK):
                *complete, rest = chunk.split(b"\0")
                for part in complete:
                    if current is not None and current + part in entries:
                        found.add(current + part)

                    current = b""

                if current is not None and len(current) + len(rest) <= longest:
                    current += rest  # ty: ignore[unsound-assignment] - `read` is typed as possibly giving anything

                else:
                    current = None

        if current is not None and current in entries:
            found.add(current)

        return found

    def _table(
        markers: frozenset[str],
        /,
    ) -> _Table:
        # One pass over every process, and the environment of each when markers are asked for:
        # read after the process, so one which replaced a marked process in between is not taken
        # for it - its start time differs and the kill skips it.
        needles: dict[bytes, str] = {f"{_MARKER}={marker}".encode(): marker for marker in markers}
        carried: Callable[[int], set[bytes]] | None = (
            _environment_reader(needles) if needles else None
        )
        entries: dict[int, _Entry] = {}
        marked: dict[str, list[_ProcessIdentity]] = {}
        unreadable: int = 0
        refused: int = 0
        for pid in _pids():
            try:
                match _entry(pid):
                    case _Entry() as entry:
                        entries[pid] = entry
                        for needle in carried(pid) if carried is not None else ():
                            marked.setdefault(needles[needle], []).append(entry.identity)

                    case "denied":
                        refused += 1

                    case "gone":
                        pass

            # what reading an environment raises, as _entry reports it for its own reads - on
            # macOS the kernel refuses with EINVAL whatever the reason, reported as PermissionError
            except FileNotFoundError, ProcessLookupError:
                pass  # gone

            except PermissionError:
                # of another user, or not dumpable (setuid, or made so on purpose), or on macOS
                # gone or exiting as well
                refused += 1

            except OSError, ValueError:
                unreadable += 1

        return _Table(
            entries=entries,
            protected=frozenset(_ancestors()),
            marked=marked,
            unreadable=unreadable,
            refused=refused,
        )

    def _descendants(
        table: _Table,
        group: int | None,
        roots: Sequence[_ProcessIdentity],
        /,
    ) -> tuple[_ProcessIdentity, ...]:
        # the members of the group, the given processes and the descendants of both - never
        # through a protected process. the process which leads the group is not listed
        children: dict[int, list[int]] = {}
        for pid, entry in table.entries.items():
            children.setdefault(entry.ppid, []).append(pid)

        pending: list[int] = [
            root.pid
            for root in roots
            if (current := table.entries.get(root.pid)) is not None
            and current.identity.started == root.started
        ]
        if group is not None:
            pending.append(group)
            pending.extend(
                pid for pid, entry in table.entries.items() if entry.identity.pgid == group
            )

        seen: set[int] = set(table.protected)
        found: list[_ProcessIdentity] = []
        while pending:
            current_pid: int = pending.pop()
            if current_pid in seen:
                continue

            seen.add(current_pid)
            if current_pid != group and (found_entry := table.entries.get(current_pid)) is not None:
                found.append(found_entry.identity)

            pending.extend(children.get(current_pid, ()))

        return tuple(found)

    def _fresh(
        identity: _ProcessIdentity,
        /,
    ) -> _ProcessIdentity | None:
        # None once the identifier names another process than the one found before, or one
        # which may no longer be read - a signal must never reach the process which reused it
        match _entry(identity.pid):
            case _Entry(identity=current) if current.started == identity.started:
                return current

            case _:
                return None

    def _running(
        identity: _ProcessIdentity,
        /,
    ) -> bool:
        # whether the process found before still runs: neither gone, replaced nor a zombie. one
        # which may no longer be read is taken for running
        match _entry(identity.pid):
            case _Entry(identity=current, zombie=zombie):
                return current.started == identity.started and not zombie

            case "denied":
                return True

            case "gone":
                return False

    def _kill_process(
        identity: _ProcessIdentity,
        /,
    ) -> bool:
        # SIGKILL to the process alone, verified by its start time right before. On Linux a
        # descriptor of the process is opened first, so the signal sent through it cannot
        # reach a process which took over the identifier after the check. Returns whether the
        # system refused it while the process still runs
        handle: int | None = None
        if sys.platform == "linux":
            try:
                handle = os.pidfd_open(identity.pid)

            except ProcessLookupError:
                return False  # gone

            except OSError:
                pass  # ENOSYS without kernel support, or out of descriptors - the check has to do

        try:
            if _fresh(identity) is None:
                return False

            try:
                if sys.platform == "linux" and handle is not None:
                    signal.pidfd_send_signal(handle, signal.SIGKILL)

                else:
                    os.kill(identity.pid, signal.SIGKILL)

            except ProcessLookupError:
                return False  # gone

            except PermissionError:
                # setuid, or of another user by now - nothing is lost if it is gone or a zombie
                return _running(identity)

            return False

        finally:
            if handle is not None:
                os.close(handle)

    def _kill_group(
        identity: _ProcessIdentity,
        /,
    ) -> bool:
        # SIGKILL to the group the process leads, verified by its start time right before, or
        # to the process alone once it left the group. No descriptor pins a group identifier,
        # it is reserved only while the group has members. Returns whether the system refused
        # it while the leader still runs
        current: _ProcessIdentity | None = _fresh(identity)
        if current is None:
            return False

        if current.pgid != identity.pgid:
            return _kill_process(identity)

        try:
            os.killpg(identity.pgid, signal.SIGKILL)

        except ProcessLookupError:
            return False  # emptied meanwhile

        except PermissionError:
            # no member was signalled: none may be by this user, or all are zombies (macOS
            # refuses those). the leader killed alone tells which, its members found are
            # killed alone anyway
            return _kill_process(identity)

        return False

    class _Kills(NamedTuple):
        # processes left alone since their identity could not be checked
        unverified: int
        # processes still running after the system refused their SIGKILL
        refused: int

    def _kill_verified(
        known: Iterable[_ProcessIdentity],
        marked: Iterable[_ProcessIdentity],
        /,
    ) -> _Kills:
        # A known process which leads a group of its own takes the group with it, a marked one
        # never does. A process listed more than once is handled once, as first listed.
        protected: set[int] = _ancestors()
        handled: set[tuple[int, int]] = set()
        unverified: int = 0
        refused: int = 0
        for identity, kill in (
            *((item, _kill_group if item.pgid == item.pid else _kill_process) for item in known),
            *((item, _kill_process) for item in marked),
        ):
            # never signalled, whatever they carry: 0 and -1 would reach this group or every
            # process, 1 is init, and this process, its group and its ancestors are protected
            if (
                identity.pid <= 1
                or identity.pid in protected
                or (identity.pid, identity.started) in handled
            ):
                continue

            handled.add((identity.pid, identity.started))
            try:
                if kill(identity):
                    refused += 1

            except OSError, ValueError:
                unverified += 1

        return _Kills(unverified=unverified, refused=refused)

    async def _open_pipe() -> tuple[ReadTransport, StreamReader, int]:
        read_fd, write_fd = os.pipe()
        try:
            source: BinaryIO = os.fdopen(read_fd, "rb", buffering=0)

        except BaseException:
            os.close(read_fd)
            os.close(write_fd)
            raise

        try:
            reader = StreamReader()
            transport, _ = await get_running_loop().connect_read_pipe(
                lambda: StreamReaderProtocol(reader), source
            )

        except BaseException:
            source.close()
            os.close(write_fd)
            raise

        return transport, reader, write_fd

    def _group(
        subprocess: Subprocess,
        /,
    ) -> int | None:
        # The group the process leads while it is not reaped, None after. The asyncio child
        # watchers reap the process and set its returncode in one callback on the loop: read on
        # the loop, a signal sent before the next await cannot reach a process which reused the
        # identifier. Once reaped, what the group may hold is stopped only when found or marked.
        if subprocess.returncode is None:
            return subprocess.pid

        return None

    def _signal_group(
        subprocess: Subprocess,
        signum: int,
        /,
    ) -> bool:
        # Whether a member of the group of the process received the signal - none does once
        # the process is reaped, or when no member may be signalled (on macOS: only zombies).
        group: int | None = _group(subprocess)
        if group is None:
            return False

        try:
            os.killpg(group, signum)

        except ProcessLookupError, PermissionError:
            return False

        return True

    class _Pending(NamedTuple):
        # a read submitted to the inspector which has not started yet, with the markers asked
        markers: set[str]
        reading: Future[_Table]

    @final
    class _Reads:
        # Requests made before a read starts share it: the read waited for always starts after
        # the request, and with the single worker at most one read waits behind the running one,
        # so a wait bounded from the request stays meaningful however many stops run.
        __slots__ = ("_lock", "_pending")

        def __init__(self) -> None:
            # requests come from any event loop, the read starts on the inspector
            self._lock: Lock = Lock()
            self._pending: _Pending | None = None

        def forked(self) -> None:
            self._lock = Lock()
            self._pending = None

        def requested(
            self,
            marker: str | None,
            /,
        ) -> Future[_Table]:
            with self._lock:
                if self._pending is None:
                    markers: set[str] = set()
                    self._pending = _Pending(
                        markers=markers,
                        reading=_inspector().submit(self._read, markers),
                    )

                if marker is not None:
                    self._pending.markers.add(marker)

                return self._pending.reading

        def _read(
            self,
            markers: set[str],
            /,
        ) -> _Table:
            with self._lock:
                if self._pending is not None and self._pending.markers is markers:
                    self._pending = None  # started: later requests need a read of their own

                asked: frozenset[str] = frozenset(markers)

            return _table(asked)

    # process-wide on purpose, accepted by the user: stops of every scope, thread and loop share
    # the pending read instead of queueing one each behind the single reader thread
    _reads: Final[_Reads] = _Reads()

    @final
    class _UsedMarkers:
        # The markers used by a running call - checked and added under the lock, so exactly one
        # call uses a marker whatever thread or loop it runs on. Weak: a marker nobody holds is
        # never reused.
        __slots__ = ("_lock", "_used")

        def __init__(self) -> None:
            self._lock: Lock = Lock()
            self._used: WeakSet[SubprocessMarker] = WeakSet()

        def forked(self) -> None:
            # the markers of the parent are refused by their issuer, and stay used should a
            # descendant reuse its pid
            self._lock = Lock()

        def use(
            self,
            marker: SubprocessMarker,
            /,
        ) -> None:
            _issued_here(marker)
            with self._lock:
                if marker in self._used:
                    raise SubprocessException("Subprocess marker was already used")

                self._used.add(marker)

    # process-wide on purpose, accepted by the user: a marker is single use across every thread
    # and event loop, which no narrower owner could check
    _used_markers: Final[_UsedMarkers] = _UsedMarkers()

    def _issued_here(
        marker: SubprocessMarker,
        /,
    ) -> None:
        # uniqueness policy across fork: each process sweeps only the markers it issued
        if marker.issuer != os.getpid():
            raise SubprocessException("Subprocess marker was issued by another process")

    def _forked() -> None:
        # a child of fork has no inspector thread and may have its locks held by a thread it
        # did not inherit - they are recreated, nothing of the parent's reads is waited for
        _inspector.cache_clear()
        _reads.forked()
        _used_markers.forked()

    os.register_at_fork(after_in_child=_forked)

    async def _discovered(
        marker: str | None,
        grace: float,
        issues: list[str],
        /,
    ) -> _Table | None:
        # Best effort: whatever stops a read leaves nothing discovered and a note. A read blocked
        # in the kernel cannot be interrupted: it is waited for no longer than the grace from the
        # request.
        try:
            reading: Future[_Table] = _reads.requested(marker)

        except RuntimeError as exc:
            # the executor refuses work once shut down, at interpreter exit
            issues.append(f"discovery {type(exc).__name__}")
            return None

        inspecting: AsyncFuture[_Table] = wrap_future(reading)
        # shared with other requests: neither cancelled by this wait nor left unconsumed by it
        inspecting.add_done_callback(retrieved)
        try:
            # not `wait_for`, whose frame would hold the future, and so a failure it raises
            async with timeout(grace):
                table: _Table = await shield(inspecting)

        except _ForeignProcessTable:
            issues.append("process table of another PID namespace")
            return None

        except Exception as exc:
            if not isinstance(exc, OSError | ValueError | TimeoutError):
                # a defect rather than a condition of the system - the cleanup goes on without it
                ctx.log_error("Subprocess discovery failed", exception=exc)

            issues.append(f"discovery {type(exc).__name__}")
            return None

        finally:
            # both hold a failure caught here, whose traceback holds this frame - kept by a
            # local, it would keep itself
            del reading, inspecting

        if table.unreadable:
            issues.append(f"{table.unreadable} unreadable processes")

        if table.refused:
            ctx.log_debug("Subprocess discovery skipped %d processes refusing reads", table.refused)

        return table

    async def _rescanned(
        subprocess: Subprocess,
        recorded: _Recorded,
        grace: float,
        issues: list[str],
        /,
    ) -> None:
        # Records what the process left running: its group and descendants while it is not
        # reaped, and the descendants of what was recorded before.
        if sys.platform != "darwin" and sys.platform != "linux":
            return  # no process table to read - only the group is stopped

        if not recorded.identities and _group(subprocess) is None:
            return  # reaped, and nothing recorded to start from

        table: _Table | None = await _discovered(None, grace, issues)
        if table is None:
            return

        # read after the table: not reaped now, it was not reaped during the whole read, and every
        # member listed there belongs to its group
        recorded.record(table, _group(subprocess))

    async def _terminated(
        subprocess: Subprocess,
        recorded: _Recorded,
        grace: float,
        issues: list[str],
        /,
    ) -> signal.Signals | None:
        # Closes stdin, then sends SIGTERM and SIGKILL to the group while the process is not
        # reaped, each step given the grace. Returns the strongest signal the group received.
        # snapshot before closing stdin: descendants can otherwise be orphaned first
        await _rescanned(subprocess, recorded, grace, issues)
        subprocess.stdin.close()
        with suppress(TimeoutError):
            await wait_for(subprocess.wait(), grace)

        await _rescanned(subprocess, recorded, grace, issues)
        if not _signal_group(subprocess, signal.SIGTERM):
            return None

        # signal 0 succeeds for zombies too, which wait for their parent - the wait is bounded
        loop = get_running_loop()
        deadline: float = loop.time() + grace
        while _signal_group(subprocess, 0):
            if loop.time() >= deadline:
                # what a process which survived SIGTERM started on it
                await _rescanned(subprocess, recorded, grace, issues)
                return (
                    signal.SIGKILL if _signal_group(subprocess, signal.SIGKILL) else signal.SIGTERM
                )

            await sleep(_POLL_INTERVAL)

        return signal.SIGTERM

    async def _exited(
        subprocess: Subprocess,
        signalled: signal.Signals | None,
        reaping: Exception | None,
        refused: int,
        grace: float,
        /,
    ) -> None:
        with suppress(TimeoutError):
            await wait_for(subprocess.wait(), grace)

        # raised outside of the handler: an error chaining the timeout, kept by the task of the
        # stop, would keep both alive in a cycle - the frame of the timeout holds that task
        if subprocess.returncode is None:
            raise SubprocessException(
                "Subprocess did not exit, its process group could not be signalled"
                if signalled is None
                else f"Subprocess did not exit after {signalled.name}"
            ) from reaping

        if reaping is not None:
            raise SubprocessException("Failed to stop descendants of subprocess") from reaping

        if refused:
            raise SubprocessException(
                f"Failed to stop descendants of subprocess, {refused} refused SIGKILL"
            )

    class _Running(NamedTuple):
        subprocess: Subprocess
        # shared with the subprocess, whose snapshots record into it
        recorded: _Recorded
        pipes: tuple[ReadTransport, ReadTransport]
        marker: _Marker
        grace: float

    async def _killed_verified(
        known: tuple[_ProcessIdentity, ...],
        marked: tuple[_ProcessIdentity, ...],
        grace: float,
        /,
    ) -> _Kills:
        limit: Timeout = timeout(grace)
        try:
            # not `wait_for`, whose frame would hold the future, and so a failure it raises
            async with limit:
                return await get_running_loop().run_in_executor(
                    _inspector(), partial(_kill_verified, known, marked)
                )

        except RuntimeError:
            # the inspector refuses work once shut down, at interpreter exit - the kill runs
            # here instead, its reads blocking the loop briefly
            return _kill_verified(known, marked)

        except TimeoutError:
            if not limit.expired():
                raise  # raised by the kill itself

        finally:
            del limit  # holds the task of the stop

        # raised outside of the handler: the timeout of the limit holds, through the frame of its
        # exit, the task of the stop - kept as the cause of what the stop raises, it would keep
        # both alive in a cycle
        raise TimeoutError()

    def _killed_when_cancelled(
        known: Iterable[_ProcessIdentity],
        marked: Iterable[_ProcessIdentity],
        issues: list[str],
        /,
    ) -> _Kills:
        # what the kill could not do is noted, never raised instead of the cancellation - a
        # refusal included, which the stop raises otherwise
        try:
            kills: _Kills = _kill_verified(known, marked)

        except (OSError, ValueError) as exc:
            issues.append(f"descendants {type(exc).__name__}")
            return _Kills(unverified=0, refused=0)

        if kills.refused:
            issues.append(f"{kills.refused} refused SIGKILL")

        return kills

    def _incomplete(
        subprocess: Subprocess,
        step: Literal["snapshot", "cleanup"],
        issues: list[str],
        /,
    ) -> None:
        if issues:
            ctx.log_warning(
                "Subprocess %d %s was incomplete: %s",
                subprocess.pid,
                step,
                ", ".join(dict.fromkeys(issues)),  # each note once, in order
            )

    async def _stop(
        running: _Running,
        /,
    ) -> None:
        # every step is attempted whatever the previous ones did. what could not be inspected
        # is reported once, what could not be stopped is raised
        subprocess: Subprocess = running.subprocess
        # read at each use: a snapshot still reading records into it until the kill
        recorded: _Recorded = running.recorded
        grace: float = running.grace
        issues: list[str] = []
        marked: tuple[_ProcessIdentity, ...] = ()
        kills: _Kills = _Kills(unverified=0, refused=0)
        try:
            signalled: signal.Signals | None = await _terminated(
                subprocess, recorded, grace, issues
            )
            if sys.platform == "linux" or sys.platform == "darwin":
                swept: _Table | None = await _discovered(running.marker, grace, issues)
                if swept is not None:
                    marked = tuple(swept.marked.get(running.marker, ()))

            reaping: Exception | None = None
            try:
                if recorded.identities or marked:
                    try:
                        kills = await _killed_verified(recorded.identities, marked, grace)

                    except Exception as exc:
                        # raised as the cause of the failure, once the process was waited for
                        reaping = exc

                await _exited(subprocess, signalled, reaping, kills.refused, grace)

            finally:
                # caught here, its traceback holds this frame - kept by a local, it would
                # keep itself
                del reaping

        except CancelledError:
            # what can be killed is, before the cancellation goes on - so the verified kill runs
            # here, its reads of the process table blocking the loop briefly

            _signal_group(subprocess, signal.SIGKILL)
            if recorded.identities or marked:
                kills = _killed_when_cancelled(recorded.identities, marked, issues)

            raise

        finally:
            if kills.unverified:
                issues.append(f"{kills.unverified} unverifiable processes")

            _incomplete(subprocess, "cleanup", issues)

    class _Launch(NamedTuple):
        executable: str
        arguments: tuple[str, ...]
        environment: Mapping[str, str]
        directory: Path | str
        descriptors: tuple[int, ...]
        grace: float
        # None: a fresh value for each start
        marker: SubprocessMarker | None

    def _start_failed(
        error: Exception,
        launch: _Launch,
        /,
    ) -> SubprocessException:
        # Records the failure and translates it into one which carries neither the launch
        # parameters nor the frames of the start, whose locals hold them.
        kind: str = type(error).__name__
        failure: SubprocessException
        match error:
            case OSError(errno=int() as code):
                # its file name is the executable or the directory, nothing else passed
                subject: str
                match (error.filename == launch.executable, error.filename == launch.directory):
                    case (True, False):
                        subject = " of the executable"

                    case (False, True):
                        subject = " of the working directory"

                    case _:
                        subject = ""

                kind = errno.errorcode.get(code, str(code))
                failure = SubprocessException(
                    f"Failed to start subprocess: {kind} ({error.strerror}){subject}"
                )
                # a fresh one: no file name, and no traceback
                failure.__cause__ = OSError(code, error.strerror)

            case ValueError():
                # it may carry the value it refused
                failure = SubprocessException(
                    "Failed to start subprocess: invalid executable, argument, environment,"
                    " working directory or descriptor"
                )

            case _:
                failure = SubprocessException(f"Failed to start subprocess: {kind}")

        ctx.record_error(event=_START_FAILED_EVENT, attributes={"error.type": kind})
        return failure

    async def _start(
        launch: _Launch,
        /,
    ) -> _Running:
        # Run as a task of its own, whose frames alone refer to the launch parameters: every
        # exception is translated, the original - its frames hold them - is dropped.
        pipes: list[ReadTransport] = []
        write_ends: list[int] = []
        failure: SubprocessException
        marker: _Marker
        if sys.platform == "linux" or sys.platform == "darwin":
            marker = uuid4().hex if launch.marker is None else launch.marker.environment[_MARKER]

        else:
            marker = None

        try:
            try:
                stdout_transport, stdout, write_end = await _open_pipe()
                pipes.append(stdout_transport)
                write_ends.append(write_end)
                stderr_transport, stderr, write_end = await _open_pipe()
                pipes.append(stderr_transport)
                write_ends.append(write_end)
                process: Process = await create_subprocess_exec(
                    launch.executable,
                    *launch.arguments,
                    stdin=PIPE,
                    stdout=write_ends[0],
                    stderr=write_ends[1],
                    cwd=launch.directory,
                    env={**launch.environment, _MARKER: marker}
                    if sys.platform == "linux" or sys.platform == "darwin"
                    else launch.environment,
                    start_new_session=True,
                    pass_fds=launch.descriptors,
                )

            finally:
                for descriptor in write_ends:
                    os.close(descriptor)  # the child holds its own copies

        except Exception as exc:
            for pipe in pipes:
                pipe.close()

            failure = _start_failed(exc, launch)

        except BaseException:
            for pipe in pipes:
                pipe.close()

            raise

        else:
            recorded: _Recorded = _Recorded()
            return _Running(
                subprocess=Subprocess(
                    process=process,
                    stdout=stdout,
                    stderr=stderr,
                    recorded=recorded,
                    grace=launch.grace,
                ),
                recorded=recorded,
                pipes=(stdout_transport, stderr_transport),
                marker=marker,
                grace=launch.grace,
            )

        raise failure  # outside of any handler, so nothing it replaces is kept as its context

    # "used" once entered and no longer running: starting, failed to start, or stopped
    type _ScopeState = _Launch | Literal["used"] | _Running

    @final
    class _SubprocessScope:
        # Single use: the process is started on entry and its tree stopped on exit.
        __slots__ = ("_state",)

        def __init__(
            self,
            launch: _Launch,
        ) -> None:
            self._state: _ScopeState = launch

        async def __aenter__(self) -> Subprocess:
            if not isinstance(self._state, _Launch):
                raise SubprocessException("Subprocess can be started only once")

            if self._state.marker is not None:
                _issued_here(self._state.marker)

            # handed over and dropped in one step, and a task which did not start the process is
            # dropped before anything is raised through this frame: the cancellation or traceback
            # it stores holds the frames of the start, and so the launch parameters. A started
            # one holds only what it returned
            starting: Task[_Running] = create_task(_start(self._state))
            self._state = "used"
            cancellation: CancelledError | None = await completed(starting)
            failure: BaseException | None = None if starting.cancelled() else starting.exception()
            try:
                if starting.cancelled() or failure is not None:
                    del starting
                    if failure is not None:
                        failure.__traceback__ = None  # the frames of the start as well

                    # nothing was started - the cancellation of the entry, the failure of the
                    # start, or a fresh cancellation when the start was cancelled by itself
                    raise cancellation or failure or CancelledError()

                running: _Running = starting.result()
                self._state = running
                subprocess: Subprocess = running.subprocess
                ctx.record_debug(event=_STARTED_EVENT, attributes={"process.pid": subprocess.pid})
                if cancellation is not None:
                    # starting a process is not cancellable once handed to the OS - it is stopped
                    await self.__aexit__(CancelledError, cancellation, None)
                    raise cancellation

                return subprocess

            finally:
                # what is raised holds this frame through its traceback - kept by a local, it
                # would keep itself
                del cancellation, failure

        async def __aexit__(
            self,
            exc_type: type[BaseException] | None,
            exc_val: BaseException | None,
            exc_tb: TracebackType | None,
            /,
        ) -> None:
            running: _ScopeState = self._state
            if not isinstance(running, _Running):
                raise SubprocessException("Subprocess is not running")

            self._state = "used"
            subprocess: Subprocess = running.subprocess
            running.recorded.begin_stop()
            stopping: Task[None] = create_task(_stop(running))
            try:
                cancellation: CancelledError | None = await completed(stopping)
                if stopping.cancelled():
                    # possibly before it could react to it - what can be killed is
                    _signal_group(subprocess, signal.SIGKILL)
                    # cancelled itself, and so the scope exit is - never reported as stopped
                    cancellation = cancellation or CancelledError()

            finally:
                # a descendant may still hold the pipe, what was not written is dropped. only
                # before the transport scheduled its connection_lost, which asyncio would
                # otherwise report twice or fail on
                transport = subprocess.stdin.transport
                if not transport.is_closing() or transport.get_write_buffer_size():
                    transport.abort()

                for pipe in running.pipes:
                    pipe.close()

            failure: BaseException | None = None if stopping.cancelled() else stopping.exception()
            try:
                if failure is not None:
                    ctx.record_error(
                        event=_STOP_FAILED_EVENT,
                        attributes={
                            "process.pid": subprocess.pid,
                            "error.type": type(failure).__name__,
                        },
                    )
                    if cancellation is not None or exc_val is not None:
                        # not raised - it must not take the place of what the scope ended with
                        ctx.log_error(
                            "Failed to stop subprocess %d", subprocess.pid, exception=failure
                        )

                if cancellation is not None:
                    raise cancellation

                if failure is None:
                    ctx.record_debug(
                        event=_STOPPED_EVENT, attributes={"process.pid": subprocess.pid}
                    )

                elif exc_val is None:
                    raise failure

            finally:
                # what is raised holds this frame through its traceback - kept by a local, it
                # would keep itself
                del stopping, cancellation, failure

else:
    # only the type of the Subprocess field, which must resolve on every platform
    @final
    class _Recorded:
        pass


@final
class Subprocess(State):
    """A scope-owned process with raw asyncio standard streams.

    Consume stdout and stderr concurrently when either could fill its pipe.
    Stdin is owned by the process: its scope closes it on exit.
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
        marker: SubprocessMarker | None = None,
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
            Snapshotted when this method is called.
        directory : Path | str
            Working directory.
        descriptors : Sequence[int], optional
            Additional file descriptors inherited by the child.
        grace : float, optional
            Finite positive seconds allowed for each shutdown step.
        marker : SubprocessMarker | None, optional
            Marker of the processes of this call, used by it: issued by the
            launcher beforehand when it has to copy `marker.environment` into
            environments it builds for descendants. None uses a fresh one
            for each start.

        Returns
        -------
        AbstractAsyncContextManager[Subprocess]
            Single-use context manager, also usable as a scope disposable.
            Exit closes stdin and waits for the process, then, while it has
            not exited, sends SIGTERM to its process group, waits for the
            group to exit and sends SIGKILL to what remains. Descendants
            discovered while it ran are killed too. Once it has exited, its
            group is never signalled again.
            Cleanup completes before cancellation propagates. A cleanup
            failure is recorded as the subprocess.stop_failed event; it is
            raised when the scope body succeeded, and logged when the body
            raised or the scope was cancelled.

        Raises
        ------
        SubprocessException
            If POSIX is unavailable, grace is invalid, the marker was passed
            to an earlier call or issued by another process, the context
            manager is entered again or, given a marker, in another process,
            or startup/cleanup fails. A startup failure is recorded as the
            subprocess.start_failed event first.

        Notes
        -----
        Linux and macOS inspect descendants at shutdown; a process which may
        not be read by this user is skipped and only counted in a debug log,
        one which fails to be read otherwise is skipped with a logged
        warning. Both also find orphaned descendants through an inherited
        environment marker: the variable HAIWAY_SUBPROCESS is added to the
        environment on Linux and macOS only and overrides a value of the same
        name. A program which starts its descendants with an environment of
        its own passes them the marker when the launcher copies
        `marker.environment` into it. A descendant which removes the marker
        may survive once orphaned before inspection, and so may on macOS one
        running an Apple system binary (such as /bin/sh or /bin/sleep), whose
        environment the system does not reveal, or one which rewrote its
        arguments in place (as the process title of Node.js does) or was
        started with an empty first argument. On other POSIX
        systems, processes left in the group of a program which exited before
        they were inspected may survive, as may a child that escapes its
        group and is orphaned before inspection. On Linux and macOS,
        `snapshot` records descendants before an action which may orphan
        them, so the exit kills them even then. This is resource management,
        not a sandbox for hostile programs.
        """
        if sys.platform == "win32":
            # Windows ignores start_new_session - the process would start in no group of its
            # own, and nothing could stop its tree
            raise SubprocessException("Subprocess requires POSIX")

        # nothing downstream refuses these: inf, or nan whose deadline is never reached, make
        # the cleanup wait without bound, zero or less skip the graceful steps and fail every
        # stop at once with a spurious SIGKILL timeout
        if not math.isfinite(grace) or grace <= 0:
            raise SubprocessException("Subprocess grace must be finite and positive")

        if marker is not None:
            # uniqueness policy: the sweep of one scope would otherwise kill what another left
            _used_markers.use(marker)

        return _SubprocessScope(
            _Launch(
                executable=executable,
                arguments=arguments,
                environment=dict(environment),
                directory=directory,
                descriptors=tuple(descriptors),
                grace=grace,
                marker=marker,
            )
        )

    @property
    def stdin(self) -> StreamWriter:
        """Standard input writer, closed by the scope on exit."""
        # always started with stdin=PIPE
        return self._process.stdin  # ty: ignore[invalid-explicit-return]

    @property
    def pid(self) -> int:
        """Process identifier."""
        return self._process.pid

    @property
    def returncode(self) -> int | None:
        """Exit code, or None while running; negative for a terminating signal."""
        return self._process.returncode

    @statemethod
    async def wait(self) -> int:
        """Wait for the process to exit.

        The output streams are not read: a process blocked on a full pipe
        exits only once its output is consumed.

        Returns
        -------
        int
            Exit code, negative for a terminating signal. A child holding an
            output pipe does not delay this wait.
        """
        return await self._process.wait()

    @statemethod
    async def snapshot(self) -> None:
        """Record the current descendants for the scope exit to kill.

        Reads the process table once, bounded by the grace of the scope,
        and records the process group while the process is not reaped, the
        descendants of the process and the descendants of what earlier
        snapshots recorded. The scope exit kills what was recorded, with
        each process verified by its start time right before the signal,
        even when it was orphaned and left the tree since. Call it right
        before an action which may orphan descendants, such as asking the
        program to stop a command it runs.

        Call it on the event loop of the scope which entered the process; it
        is not thread-safe.

        Best effort: an incomplete read is logged as a warning
        ``Subprocess <pid> snapshot was incomplete: ...`` and never raised.
        Has no effect on systems without an inspectable process table
        (other than Linux and macOS), and once the scope has begun exiting
        or has exited. A snapshot still reading when the exit begins records
        what it finds before the exit kills: the exit reads the process table
        after it.

        Raises
        ------
        CancelledError
            When the call is cancelled; it records nothing then.
        """
        if sys.platform == "win32":
            return  # a Subprocess is never running there

        if self._recorded.stopping:
            return  # the exit rescans on its own

        issues: list[str] = []
        await _rescanned(self, self._recorded, self._grace, issues)
        _incomplete(self, "snapshot", issues)

    stdout: StreamReader
    stderr: StreamReader
    _process: Process
    _recorded: _Recorded
    _grace: float

    def __init__(
        self,
        *,
        process: Process,
        stdout: StreamReader,
        stderr: StreamReader,
        recorded: _Recorded,
        grace: float,
    ) -> None:
        super().__init__(
            _process=process,
            stdout=stdout,
            stderr=stderr,
            _recorded=recorded,
            _grace=grace,
        )
