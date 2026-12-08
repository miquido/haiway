# Subprocesses

`Subprocess.running(...)` starts a process when its scope is entered and stops it and its children
when the scope exits, including on failure or cancellation. It requires POSIX. Its immutable `State`
exposes the process's asyncio streams and derives its PID and exit code from the underlying process.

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
            process.stdout.read(), process.stderr.read(), process.wait()
        )
```

The returned state also works directly with `async with Subprocess.running(...) as process`.
`stdin`, `stdout`, and `stderr` are ordinary asyncio streams; use their streaming operations for
large output. Consume both output streams concurrently when either could fill a pipe. `wait()`
returns the exit code independently of output consumption. Use `asyncio.timeout` for operation
timeouts. Streams belong to the event loop entering the scope and should be used within that scope.

The program executes without a shell. The required `environment` is copied when preparing the scope,
with no implicit inheritance. Only the standard streams and explicit `descriptors` are inherited.
Stream contents, arguments and environment values are never logged. Raw stderr is available to the
caller without buffering a separate tail or redacting its contents.

On exit, cleanup closes stdin, allows `grace` seconds (default 2) for exit, sends SIGTERM to the
process group, then SIGKILL after another grace period. Linux and macOS also inspect descendants at
shutdown; Linux finds orphaned descendants through an inherited `HAIWAY_SUBPROCESS` marker. Process
identities are checked before killing discovered descendants to avoid reused PIDs. At the end of
cleanup, any remaining buffered stdin is discarded and the pipes close even if inherited by a
surviving child. Cleanup finishes before cancellation propagates; a process that fails to exit after
SIGKILL raises `SubprocessException`. Cleanup failures are logged and preserve any exception already
leaving the body.

A child that escapes its process group and becomes orphaned before inspection on macOS, or removes
the marker on Linux, can survive. This helper manages cooperative programs; it does not sandbox
hostile programs. Other POSIX platforms clean up the process group only.
