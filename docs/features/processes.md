# Subprocesses

## Overview

`Subprocess.running(...)` starts a process when its scope is entered and stops it, together with its
descendants, when the scope exits - also on failure or cancellation. It is POSIX only.

`running()` returns a single-use async context manager, not a state. Use it with `async with`, or
pass it as a disposable to `ctx.scope(...)`. Entering the same manager twice raises
`SubprocessException`. Entering it yields the `Subprocess` state with:

- `stdin`: asyncio `StreamWriter`, closed by the scope on exit
- `stdout`, `stderr`: asyncio `StreamReader`
- `pid`: the process identifier
- `returncode`: the exit code, `None` while running and negative when a signal ended the process
- `wait()`: waits for the process to exit and returns the exit code
- `snapshot()`: records the current descendants for the scope exit to kill (see
  [Recording descendants](#recording-descendants))

## Usage

Passed to `ctx.scope(...)`, the state is available through `ctx.state(Subprocess)`. `wait()` and
`snapshot()` can also be called on the class, which resolves the state from the context.

```python
import asyncio
import os
import sys

from haiway import Subprocess, ctx


async def main() -> None:
    async with ctx.scope(
        "worker",
        disposables=(
            Subprocess.running(
                sys.executable,
                "-c",
                "import sys; sys.stdout.buffer.write(sys.stdin.buffer.read().upper())",
                environment=dict(os.environ),
                directory=".",
            ),
        ),
    ):
        process = ctx.state(Subprocess)
        process.stdin.write(b"hello\n")
        await process.stdin.drain()
        process.stdin.close()
        stdout, stderr, status = await asyncio.gather(
            process.stdout.read(),
            process.stderr.read(),
            Subprocess.wait(),
        )
        ctx.log_info("Exited with %d: %s", status, stdout.decode())
```

The manager also works on its own:

```python
async with Subprocess.running(
    "ls",
    "-l",
    environment={"PATH": os.environ["PATH"]},
    directory="/tmp",
) as process:
    listing = await process.stdout.read()
    await process.wait()
```

## Inputs

- The program is executed directly, without a shell. Arguments are passed unchanged.
- `environment` is the complete environment of the process. Nothing is inherited implicitly; pass
  `dict(os.environ)` to inherit the current one. It is copied when `running()` is called, later
  changes of the mapping have no effect.
- On Linux and macOS the variable `HAIWAY_SUBPROCESS` is added to the environment and overrides a
  value of that name given by the caller. It is used to find descendants at shutdown (see
  [Marker](#marker)).
- `marker` is the `SubprocessMarker` of this call. When it is not given, each start of the manager
  uses a fresh value of its own.
- `descriptors` lists the only file descriptors inherited by the process besides the standard
  streams.
- `directory` is the working directory.
- `grace` is the time in seconds, finite and positive, allowed for each shutdown step. The default
  is 2.

## Streams

- Consume `stdout` and `stderr` concurrently when either could fill its pipe, otherwise the process
  blocks on a full pipe.
- `wait()` only waits for the process to exit and does not read any output. A child holding an
  output pipe does not delay it.
- Use `asyncio.timeout` to limit an operation; the helper has no timeouts of its own besides `grace`
  on shutdown.
- The streams belong to the event loop of the scope that entered the process and should be used
  within that scope.
- Stream contents, arguments and environment values are never logged.

### Tasks spawned in the scope

When the process is a scope disposable, the scope waits for the tasks spawned with `ctx.spawn`
**before** it releases its disposables, so before the process is stopped. A spawned task which reads
a stream to EOF, or waits for a long-running child to exit, would never finish and the scope would
never exit. Such tasks must end on their own: let the scope body close stdin and await them, or
bound them, for example with `asyncio.timeout`. When the body raises, its spawned tasks are
cancelled instead; only when the body of an `isolated=True` scope is cancelled are they joined and
run to their end.

```python
async with ctx.scope("worker", disposables=(Subprocess.running(...),)):
    process = ctx.state(Subprocess)
    reader = ctx.spawn(process.stdout.read)
    process.stdin.close()  # the child ends on EOF, which ends the reader
    output = await reader
```

## Shutdown

On exit the scope stops the process in these steps. Every step is attempted whatever the previous
ones did, and each wait is bounded by `grace`.

1. Snapshot the descendants of the process (Linux and macOS): the members of its group and their
   descendants, each identified by its pid and start time, together with the descendants of what
   `snapshot()` recorded before.
1. Close stdin and wait up to `grace` for the process to exit.
1. Snapshot the descendants again.
1. Send SIGTERM to the process group and wait up to `grace` for the group to become empty. The wait
   ends as soon as it is empty or the process has been reaped, it is not a fixed delay.
1. If the process is still not reaped and the group survived, snapshot the descendants once more and
   send SIGKILL to the group.
1. On Linux and macOS, find the processes carrying the `HAIWAY_SUBPROCESS` marker of this scope.
1. Send SIGKILL to the discovered and recorded descendants and marked processes. Descendants still
   in the group of the program already received the group SIGTERM while the program was running;
   those outside the group, and the marked processes, receive SIGKILL alone. A discovered descendant
   leading a group of its own takes that group with it, a marked process never does. Each target is
   verified right before the signal by its start time, so one which reused the identifier is
   skipped. On Linux a single process is signalled through a pidfd opened before the check, which
   excludes reuse entirely; where there is no pidfd (macOS, Linux without kernel support) and for
   the kill of a group a short window remains between the check and the signal. The host process,
   its group and all its ancestors up to init are never signalled.
1. Wait up to `grace` for the process to exit.

Once the launched program has been reaped, its process group is never signalled again - no SIGTERM,
SIGKILL or signal 0 - because its process id may be reused by an unrelated process group. From then
on only processes proven to belong to its tree are killed: those found by a snapshot taken while it
was still running, including those recorded by `snapshot()`, and their verified descendants, and on
Linux and macOS the processes carrying the marker. While the program runs, the group is signalled as
described above. When the program is already reaped and nothing was found, the snapshots read no
process table; the marker sweep still reads it on every stop.

The consequence: a descendant still in the group of a program which already exited, or in a session
of its own, which is orphaned before the exit inspects it survives when the marker does not find it,
unless `snapshot()` recorded it. That is a descendant which removed the marker, and on macOS one
running an Apple system binary (such as `/bin/sh`, `/bin/zsh`, `/bin/sleep` or `/usr/bin/env`):
macOS does not reveal the environment of those, so the sweep never sees their marker. On macOS the
sweep also misses a descendant which rewrote its arguments in place (as the process title of Node.js
does) or was started with an empty first argument, since the environment is found after the
arguments. Call `snapshot()` before such a descendant is orphaned, or make the program run it in the
foreground. On other POSIX systems, which have no process table, any group member left after the
program exits survives.

Discovery and the verified kill normally run on one dedicated worker thread, not on the default
executor of the application, and each wait for a read is bounded by `grace`. Stops which request a
read before it starts share it, so many scopes stopping at once do not wait behind each other. A
read stuck in the kernel makes the reads of later stops time out and delays interpreter exit.

The worst case is eight `grace` periods on Linux and macOS (three snapshots, the wait for the
process, the wait for the group, the marker sweep, the verified kill and the final wait) and three
on other POSIX systems, which have no discovery. Usually the process exits in step 2 and the rest is
skipped or immediate. Finally, the stdin buffer is discarded and the pipes are closed, even if a
surviving child still holds them.

### Recording descendants

The exit finds descendants only while they are still in the tree of the process. One which leaves
its group (a new session) and is then orphaned, because the process killed its parent, is reparented
to init and no longer found. `snapshot()` reads the process table once, bounded by `grace`, and
records the process group while the process is not reaped, its descendants and the descendants of
what earlier calls recorded. The exit starts from that set and kills what was recorded with the
verified kill of step 7, so a recorded process which exited since, or whose identifier names another
process by now, is left alone.

Call it right before an action which may orphan descendants, for example before asking a long-lived
program to stop a command it runs:

```python
async with ctx.scope("agent", disposables=(Subprocess.running(...),)):
    process = ctx.state(Subprocess)
    ...
    await Subprocess.snapshot()  # the command and what it started detached
    process.stdin.write(b'{"type": "interrupt"}\n')
    await process.stdin.drain()
```

It is best effort like the discovery of the exit: a failed or timed-out read is logged as a warning
`Subprocess <pid> snapshot was incomplete: ...` with the notes listed under [Errors](#errors), and
never raised. It has no effect on systems without a process table (other POSIX systems), and none
once the scope has begun exiting or has exited. A call still reading when the exit begins records
what it finds before the exit kills: the marker sweep of the exit reads the process table after it.
Concurrent calls each add what they find, and a cancelled call records nothing. The recorded set
only grows until the scope exits. Call it on the event loop of the scope which entered the process;
it is not thread-safe.

### Marker

On Linux and macOS every process carrying the `HAIWAY_SUBPROCESS` value of the scope is killed at
exit, which finds descendants orphaned outside the tree. On macOS, Apple system binaries reveal no
environment and are never found this way (see [Shutdown](#shutdown)). Descendants inherit the
variable, but a program which starts its commands with an environment it builds itself (for example
only the variables listed in its configuration) drops it. Issue the marker before the start with
`SubprocessMarker.fresh()`, copy `marker.environment` into that configuration and pass the marker to
`running()`:

```python
marker = SubprocessMarker.fresh()
configuration = {"shell_environment": {"PATH": "/usr/bin:/bin", **marker.environment}}
async with ctx.scope(
    "agent",
    disposables=(
        Subprocess.running(
            "agent-server",
            "--config",
            json.dumps(configuration),
            environment=dict(os.environ),
            directory=".",
            marker=marker,
        ),
    ),
):
    ...
```

`marker.environment` holds the single entry `HAIWAY_SUBPROCESS` on Linux and macOS and is empty on
every other platform, where passing a marker changes nothing. haiway chooses the value; a marker is
single use: the first `running()` call it is passed to uses it, whether its manager is entered or
not, and every later call raises `SubprocessException` (`Subprocess marker was already used`) - the
sweep of one scope would otherwise kill what the other left. A call refused for another reason
(Windows, an invalid `grace`) leaves the marker unused. Copies of a marker are the marker itself,
and pickling one raises `TypeError`: an unpickled marker would be a second, unused one with the same
value.

A marker is bound to the process which issued it, whose identifier `marker.issuer` holds, on every
platform. A child of `os.fork()` inherits the markers of its parent but may not use them:
`running()` given one raises `SubprocessException`
(`Subprocess marker was issued by another process`), and so does entering, in another process, a
manager created with a marker. Otherwise the parent and the child would launch with one value, and
the scope exit of each would kill the programs of the other. Markers issued in the child after the
fork work as usual. A manager created without a marker may be entered in a child of fork: every
start uses a fresh value.

### Cancellation

Cleanup runs as a task of its own which a cancellation of the scope does not interrupt: it completes
before the cancellation propagates, and repeated cancellation does not abort it. If that task is
cancelled anyway, the group (while the process is not reaped) and the known descendants and marked
processes are sent SIGKILL before the cancellation propagates. This verified kill then runs
synchronously on the event loop, blocking it briefly with its reads of the process table, so that
the processes are killed before the cancellation goes on.

## Errors

`SubprocessException` is raised, and is marked final:

- by `running()`: on Windows, when `grace` is not finite or not positive, or when `marker` was
  passed to an earlier call or was issued by another process
- on entry: when the process fails to start, or the pipes fail to open, when the manager was already
  entered (`Subprocess can be started only once`), or when it was created with a marker issued by
  another process
- on exit: when the process does not exit after the stop, or the descendants could not be stopped
  (also when the system refuses SIGKILL, with EPERM, to a member of the tree which still runs), or
  when the manager is not running (`Subprocess is not running`)

A start failure is reported as `Failed to start subprocess: <ERRNO> (<strerror>)`, followed by "of
the executable" or "of the working directory" when that is what failed. Its cause is a fresh
`OSError` of the same subclass, without file name and traceback. A failure to open the pipes (for
example `Failed to start subprocess: EMFILE (Too many open files)`) uses this errno form as well. An
invalid value (a `ValueError`, for example a NUL byte) gives
`Failed to start subprocess: invalid executable, argument, environment, working directory or descriptor`
and has no cause. Any other error gives `Failed to start subprocess: <Type>`. Nothing raised for a
start failure keeps the arguments or the environment values, not even in the locals of a traceback
frame. A `subprocess.start_failed` error event with the attribute `error.type` - the errno name, or
the exception type name for the other errors - is recorded before raising.

The stop failure messages are:

- `Subprocess did not exit after SIGKILL`
- `Subprocess did not exit after SIGTERM`
- `Subprocess did not exit, its process group could not be signalled`
- `Failed to stop descendants of subprocess` - the verified kill raised or timed out; it does not
  mean that survivors were detected
- `Failed to stop descendants of subprocess, N refused SIGKILL` - the system refused SIGKILL (EPERM)
  to N verified members of the tree, for example setuid programs, which still run afterwards. A
  member which is gone or a zombie by then is not counted

The traceback of a stop failure reaches the `Subprocess` object, which holds the program arguments
(not the environment).

A cleanup failure is raised when the scope body succeeded. When the body raised or the scope was
cancelled, it is logged instead and does not replace the body's exception. In both cases a
`subprocess.stop_failed` error event with the process identifier and the error type - here the
exception type name - is recorded.

`subprocess.started` and `subprocess.stopped` are recorded as debug events. `subprocess.stopped` is
recorded only when the stop succeeded, not when it failed or the exit was cancelled. A start
cancelled after the process was created records started and then stopped, or
`subprocess.stop_failed` when cleanup fails. Events and logs go through the haiway context: outside
of a `ctx.scope` events are not recorded and logs go to the root logger.

An incomplete discovery or kill step logs a warning `Subprocess <pid> cleanup was incomplete: ...`
(`Subprocess <pid> snapshot was incomplete: ...` for `snapshot()`) with the process identifier and
these notes only, each at most once:

- a discovery failure or timeout, by error type (`discovery <Type>`)
- `N unreadable processes` - processes whose read failed unexpectedly
- `N unverifiable processes` - processes left alone because their identity could not be checked
- `process table of another PID namespace` - on Linux, a `/proc` of another namespace is never
  trusted
- `descendants <Type>` - the verified kill failed while the stop was being cancelled
- `N refused SIGKILL` - the system refused SIGKILL (EPERM) to N running members of the tree while
  the stop was being cancelled

Processes this user may not read are skipped and only counted in a debug log. A defect in discovery
is logged as an error with its traceback and the cleanup goes on.

## Platform Support

| Platform    | Descendants discovery | Marker sweep | Kill through pidfd  | Process group |
| ----------- | --------------------- | ------------ | ------------------- | ------------- |
| Linux       | yes                   | yes          | yes, when available | yes           |
| macOS       | yes                   | yes          | no                  | yes           |
| other POSIX | no                    | no           | no                  | yes           |
| Windows     | not supported         | -            | -                   | -             |

The helper manages cooperative programs and is not a sandbox for hostile ones. Limits:

- A descendant which drops the marker, or on macOS runs an Apple system binary, rewrites its
  arguments in place or starts with an empty first argument, can survive once orphaned unless
  `snapshot()` recorded it before.
- The marker sweep runs once, so a descendant forking between the sweep and its kill can survive.
- A launched program which itself uses `Subprocess`, or otherwise sets `HAIWAY_SUBPROCESS`, replaces
  the outer marker for its children, so the outer sweep cannot find them.
- The launched program learns the marker, and on Linux and macOS any process carrying it is killed
  at scope exit. When the host runs as root over a less privileged child, that child can get
  processes it starts with the marker killed by root.
- Hosts which reap children themselves (SIGCHLD ignored, a foreign `waitpid(-1)`) are not supported.
- The scan of process environments is memory-bounded (on macOS by the argument area limit
  `ARG_MAX`), but a process with a huge environment area slows the shared read.
- If the host process itself dies without running cleanup, children in their own session survive.
