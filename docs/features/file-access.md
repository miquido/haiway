# File Access

Haiway provides a functional, context-aware file access interface that integrates seamlessly with
the framework's state management and structured concurrency features. The file access system
supports asynchronous operations with proper resource management and optional exclusive locking.

## Overview

The file access system in Haiway follows the framework's core principles:

- **Functional Interface**: File operations are performed through class methods on the `File` state
- **Context Integration**: File access is scoped to the context, ensuring proper resource cleanup
- **Resource Safety**: Automatic file handle cleanup even when exceptions occur
- **Cross-Platform**: `File` works on Unix/Linux/macOS with exclusive locking and degrades
  gracefully on Windows; `TemporaryDirectory` (see [Temporary Directories](#temporary-directories))
  is POSIX only

## Quick Start

### 1. Basic File Operations

Open and work with files using the context system:

```python
from haiway import ctx
from haiway.helpers import Files, File

async def read_config():
    # Open file for reading and writing
    async with ctx.scope(
        "read_config",
        disposables=(Files.access("config.json"),)
    ):
        # Read file contents
        content = await File.read()
        # Process the data
        print(f"Config data: {content.decode()}")

        # Write updated content
        new_config = b'{"setting": "updated"}'
        await File.write(new_config)
```

### 2. Creating New Files

Create files and their parent directories automatically:

```python
async def create_data_file():
    async with ctx.scope(
        "create_file",
        disposables=(Files.access("data/output.txt", create=True),)
    ):
        # Write initial content
        await File.write(b"Initial data\n")

        # Read it back
        content = await File.read()
        print(f"Written: {content.decode()}")
```

### 3. Exclusive File Access

Use exclusive locking for critical operations:

```python
async def update_shared_resource():
    # Exclusive lock prevents concurrent access
    async with ctx.scope(
        "exclusive_update",
        disposables=(Files.access("shared.json", exclusive=True),)
    ):
        # Read current state
        data = await File.read()
        parsed = json.loads(data)

        # Update state
        parsed["counter"] += 1
        parsed["last_update"] = datetime.now().isoformat()

        # Replace the file contents in-place
        await File.write(json.dumps(parsed).encode())
```

## File Access Options

### Files.access() Parameters

Configure file access behavior:

```python
Files.access(
    path="data/file.txt",      # Path as string or Path object
    create=False,              # Create file if it doesn't exist
    exclusive=False,           # Use exclusive locking (Unix/Linux/macOS)
    mode=0o600,                # Permissions of a created file - owner only by default
)
```

- **path**: File path to open (absolute or relative)
- **create**: If True, creates the file and parent directories if needed
- **exclusive**: If True, acquires an exclusive `flock` for the duration of the context, waiting for
  a conflicting holder to release it. The lock is advisory - it excludes other holders of the same
  lock, not every access to the file - and it is unavailable on Windows
- **mode**: Permission bits applied to a file created by this call. Defaults to `0o600` - readable
  and writable by the current user only. Parent directories created along the way receive the same
  permissions extended with search access wherever read or write is granted, so `mode=0o640` creates
  `0o750` directories. Permissions of an existing file are never modified.

Symbolic links are refused rather than followed: opening a path which is a link raises
`FileException`, so a link planted at the target cannot redirect reads or writes to another file.
Only regular files are accepted, so a fifo or a device planted at the target is refused as well.
Path components are not normalized - a `..` in the path still leads out of the directory preceding
it.

### Directory.access()

`Directory.access(name, *, create=False, exclusive=False, mode=0o600)` opens a file by its name
within the directory, with the same options and the same behavior as `Files.access`:

```python
from haiway import Directory, ctx

async def main() -> None:
    async with ctx.scope("data", Directory("data")):
        async with Directory.access("reports/today.txt", create=True) as file:
            await file.write(b"report")
```

The name must stay within the directory: an absolute name, a drive or a root in any component (on
Windows `C:x`, `x/C:y`, a rooted `\x`, and UNC paths such as `\\server\share\x`) and a `..`
component are refused with `FileException` when `access` is called. The name is split on the path
separators of the platform and joined with the path of the directory as given, never normalized: an
empty component (`a/`, `a//b`) or one made of dots and spaces alone (`.`, `./x`, `...`, `.. `, which
Windows trims to `..`) is refused at call time as well, instead of being dropped. A name the
platform refuses, such as one with NUL, fails with `FileException` when the access is entered. The
directory holds no descriptor - its path is walked component by component when the access is
entered, refusing a symbolic link at any of them on POSIX, as `Files.access` does. On Windows only
the final component is checked for a link, as `Files.access` checks it. The name check does not
cover Windows reserved device names (`CON`, `NUL`, `COM1` and the like) or alternate data streams
(`name:stream`) either - such a name passes it and reaches the platform as given.

## Error Handling

File and directory helpers raise `FileException` for operational failures (open, read, write,
traverse, close, and unlock). Original provider errors are preserved as `__cause__` for debugging;
the one deliberate exception is described under [Temporary Directories](#errors).

```python
from haiway.helpers import FileException

async def safe_file_read():
    try:
        async with ctx.scope(
            "read_file",
            disposables=(Files.access("data.txt"),)
        ):
            content = await File.read()
            return content.decode()
    except FileException as e:
        print(f"File operation failed: {e}")
        return None
```

## Advanced Usage

### Working with Binary Data

```python
async def process_binary_file():
    async with ctx.scope(
        "binary_ops",
        disposables=(Files.access("image.png"),)
    ):
        # Read binary data
        image_data = await File.read()

        # Process the data
        processed = transform_image(image_data)

        # Write back as binary
        await File.write(processed)
```

### Reading a Byte Range

`File.read` takes an optional range: `start` is the offset of the first byte (0 by default) and
`length` the number of bytes to read (`None` by default, reading up to the end of the file). A range
reaching past the end of the file returns only the bytes the file has - fewer than `length`, or none
when `start` is at or past the end. A range the platform rejects, such as a negative `start` or
`length`, raises `FileException`.

```python
from haiway import ctx
from haiway.helpers import File, Files

async def read_header_and_tail():
    async with ctx.scope(
        "byte_range",
        disposables=(Files.access("archive.bin"),)
    ):
        # The first 16 bytes
        header = await File.read(length=16)

        # Everything from offset 1024 to the end of the file
        tail = await File.read(start=1024)

        # 512 bytes from offset 4096, fewer if the file ends before
        block = await File.read(start=4096, length=512)
```

Every read depends only on its own range - it does not move a position which the next read would
continue from.

### Text File Handling

```python
async def update_text_file():
    async with ctx.scope(
        "text_file",
        disposables=(Files.access("document.txt"),)
    ):
        # Read as text
        content = await File.read()
        text = content.decode("utf-8")

        # Modify text
        updated_text = text.replace("old", "new")

        # Write back as UTF-8
        await File.write(updated_text.encode("utf-8"))
```

### Configuration File Management

```python
import json
import yaml
from datetime import datetime

async def manage_config():
    # JSON configuration
    async with ctx.scope(
        "json_config",
        disposables=(Files.access("config.json", create=True),)
    ):
        try:
            data = json.loads(await File.read())
        except (json.JSONDecodeError, FileException):
            data = {"version": "1.0", "settings": {}}

        data["settings"]["updated"] = True
        await File.write(json.dumps(data, indent=2).encode())

    # YAML configuration
    async with ctx.scope(
        "yaml_config",
        disposables=(Files.access("config.yaml", create=True),)
    ):
        try:
            content = await File.read()
            data = yaml.safe_load(content) or {}
        except FileException:
            data = {}

        data["last_run"] = datetime.now().isoformat()
        await File.write(yaml.dump(data).encode())
```

### Event Loop and Concurrency

An opened file belongs to the event loop which entered its context. Using the `File` or exiting the
context from another loop raises `FileException`; after the context exits it can be entered again,
on any loop. Reading and writing run in executor threads, one operation of an open file at a time,
in the order they were started - ordered on the event loop, without locks. An operation abandoned by
cancellation keeps running until it is done: an operation started after it waits for it, and closing
the context waits for it too.

### Durable In-Place Updates

Writes are in-place with `os.write` followed by `fsync`; they are **not** copy-on-write or rename
atomic. Use exclusive locks plus your own temp-file strategy if you need atomic replacement.

Contents are always written in full, and read in full unless a byte range is requested, so a file
has to fit in memory twice over - this interface is meant for configuration and small payloads
rather than for streaming.

```python
async def atomic_update():
    async with ctx.scope(
        "atomic",
        disposables=(Files.access("critical.dat", exclusive=True),)
    ):
        # Read current state
        current = await File.read()

        # Process data (may take time)
        processed = expensive_computation(current)

        # Replace file contents and fsync the result
        await File.write(processed)
        # File is automatically fsync'd to ensure durability
```

## Testing

Mock file operations for testing:

```python
from pathlib import Path

from haiway import ctx
from haiway.helpers import File, FileException

# Create mock implementations
class MockFileStorage:
    def __init__(self) -> None:
        self.files: dict[str, bytes] = {}

    async def read_file(
        self,
        path: str,
        *,
        start: int,
        length: int | None,
    ) -> bytes:
        if path not in self.files:
            raise FileException(f"File not found: {path}")
        content = self.files[path]
        return content[start:] if length is None else content[start : start + length]

    async def write_file(self, path: str, content: bytes) -> None:
        self.files[path] = content

# Use in tests
async def test_file_processing():
    storage = MockFileStorage()
    storage.files["input.txt"] = b"test data"

    # Create mock file state
    file_state = File(
        path=Path("input.txt"),
        reading=lambda *, start, length: storage.read_file(
            "input.txt",
            start=start,
            length=length,
        ),
        writing=lambda content: storage.write_file("output.txt", content),
    )

    async with ctx.scope("test", file_state):
        # Test file operations
        data = await File.read()
        assert data == b"test data"

        await File.write(b"processed data")
        assert storage.files["output.txt"] == b"processed data"
```

`File` is constructed with the `reading` and `writing` protocol implementations - `FileReading` and
`FileWriting` from `haiway.helpers.files` when you need to type them explicitly - which is what
`Files.access(...)` injects for real files. `File.read` passes its range to `reading` as the
keyword-only `start` and `length` arguments, with `length=None` meaning up to the end of the file.

## Temporary Directories

`TemporaryDirectory.prepared(...)` creates a private directory when its scope is entered and removes
it, with everything inside, when the scope exits - on success, on error and on cancellation. It
requires POSIX: `prepared` raises `FileException` on platforms without descriptor-relative,
no-follow opening (Windows). Its immutable `State` exposes the directory `path` and three
operations, `write` for a new file, `copy` for a file or a directory tree, and `access` opening a
file in it for reading and writing. Optional initial content is a `Mapping[str, str | bytes]`.

### Usage

As a scope disposable, with the state available through the class:

```python
from pathlib import Path

from haiway import TemporaryDirectory, ctx

async def main() -> None:
    async with ctx.scope(
        "run",
        disposables=(TemporaryDirectory.prepared({"conf/app.json": '{"debug": true}'}, prefix="run-"),),
    ):
        data = await TemporaryDirectory.copy(Path("fixtures/data"), name="input")
        print(data)
        async with TemporaryDirectory.access("out/result.bin", create=True) as file:
            await file.write(b"result")
            header = await file.read(start=0, length=4)
            print(header)
```

Or on its own with `async with`:

```python
from haiway import TemporaryDirectory

async def main() -> None:
    async with TemporaryDirectory.prepared(prefix="run-", parent=None) as tmp:
        path = await tmp.write("payload.bin", b"\x00\x01", mode=0o400)
        print(tmp.path, path)
```

- **Location**: the directory is created in the current working directory, read when the scope is
  entered rather than when `prepared` is called, unless `parent` is given. The location must be
  writable. The system temporary directory is not used. Missing levels of `parent` are created
  owner-only, existing ones are never modified. The resulting `path` is absolute, resolved and
  read-only - it cannot be replaced through `updating(path=...)`.
- **Initial content**: `prepared` snapshots the mapping when called and writes its files before
  entering the scope. A failed or cancelled preparation removes the directory and any files already
  written.
- **Names**: names passed to `write`, `copy` and `access` are relative to the directory and are
  split on `/` as given, never normalized. Absolute names and a component which is empty (`""`,
  `a/`, `a//b`) or made of dots and spaces alone (`.`, `..`, `a/./b`, `...`) are refused with
  `FileException`, by `access` when it is called. A name the platform refuses, such as one with NUL,
  fails with `FileException` when `write` or `copy` runs and when the context of `access` is
  entered. Missing folders on the way are created owner-only.
- **`write`**: creates the file exclusively, so an existing name fails. Text is encoded as UTF-8.
  The file receives `mode` (default `0o600`, masked to the owner bits) and its absolute path is
  returned.
- **`copy`**: accepts a regular file or a directory tree. The destination (`name`, by default the
  final component of the source) must not exist. A source without a final component (`"/"`, `"."`)
  needs a `name`. A source containing the temporary directory or the copy destination is refused.
  With the default `parent` the working directory always contains the temporary directory, so
  `copy(".", name="x")` is refused; it works only when `parent` lies outside the working directory.
  Links, fifos, sockets and devices are refused, as the source or inside a tree. Files keep their
  permission bits masked to the owner, directories are `0o700`, and the source is never modified.
- **`access`**: returns a `FileAccess` context like `Files.access`, with the same `create`,
  `exclusive` and `mode` options, opening the file when it is entered. The file is reached from the
  directory held open, so it is opened inside the directory even after the directory was moved and
  something else was put under its path. A file created this way receives `mode` masked to the owner
  bits, and the folders created on the way are owner-only; they are not rolled back when opening
  fails and go with the directory. Without `create` nothing is created. An existing file is opened
  as it is, and `File.write` replaces its content. The opening runs one at a time with the other
  operations; waiting for an exclusive lock follows it and holds up nothing else. An access still
  open when the scope exits keeps working on its open file - the scope does not wait for it, and the
  file is removed with the directory.
- **Rollback**: a failed `write` or `copy` rolls back, on a best-effort basis, only what that call
  created - its file, the copy's own tree (removed whole, anything put into it meanwhile included)
  and the folders it created, which are removed only while empty. A file another tool wrote into
  such a folder meanwhile is kept, together with the folders on the way to it.
- **Plain copies**: files hard-linked to each other become independent copies, and ownership,
  timestamps and extended attributes are not preserved.
- **Serialization**: operations within a scope run one at a time through completion and rollback, so
  a failed call cannot remove another call's output. External changes to the directory are not
  coordinated.

### Guarantees

- The directory is created by `mkdtemp`, private to the current user, and held open by descriptor
  until it is removed.
- Requested modes are masked to the owner bits (no group, other, setuid, setgid or sticky bit), and
  the process umask narrows the mode of everything created, folders included. `write` and `copy`
  never overwrite an existing entry; `access` opens an existing file, and `File.write` replaces its
  content. Descriptors are not inherited by child processes.
- A symbolic link is never followed to reach the copy source itself, an entry of a copied tree,
  anything created in the directory or a file opened with `access` - they are refused. Symbolic
  links among the ancestors of a copy source, in `parent` and in the working directory are followed,
  and the directory's own path is resolved.
- Removal refuses a directory substituted under its name and links are never followed during it.
  Directories left without permissions are made owner-accessible first.
- `parent` and the working directory should not be writable by other users. Creation inside such a
  location is a window for them, which the descriptor and the check at removal cannot close.
- A directory left by a hard exit (SIGKILL, `os._exit`, power loss) stays where it was created, and
  no operating system cleaner removes it. The same holds, content included, when its removal cannot
  run because the default executor is unavailable (shut down) by the time the scope exits.
- Copies have no size or depth limit. Copy only trusted sources or bound them yourself: a huge or
  deep tree can exhaust disk space or descriptors. A copy holds two descriptors per level, so the
  depth it can copy is bounded by the process descriptor limit. Removal holds a bounded number of
  descriptors, whatever the depth.

### Platform support

`TemporaryDirectory` is POSIX only, unlike the `File` state above. `prepared` raises `FileException`
at call time where `O_NOFOLLOW` or descriptor-relative `open` and `mkdir` are unavailable (Windows),
before anything is created.

### Errors

Every failure of `prepared`, entering the scope, `write`, `copy` and `access` is a `FileException`:

- `prepared` raises at call time for a prefix with a path separator and on unsupported platforms.
- Entering the scope raises for a creation failure, including a prefix or a parent the platform
  refuses, such as one with NUL (the messages name which), a failure writing the initial content,
  the default executor being unavailable (shut down), and when the same prepared scope is entered a
  second time - a scope is single use.
- `write` and `copy` raise when the name or source is refused, the entry exists, a copy fails, the
  scope is closed, the call comes from another event loop than the one that entered the scope, or
  the default executor is unavailable (shut down).
- `access` raises when called with a name breaking the rule of relative names (see Names) or after
  the scope exited. Entering its context raises when the context is open already, the scope is
  closed, it is entered from another event loop than the one that entered the scope, the default
  executor is unavailable (shut down), the platform refuses the name (NUL), the file does not exist
  without `create`, a symbolic link is met, the file is not a regular one, opening fails, or
  acquiring the exclusive lock fails.
- Outside any `ctx.scope`, calling `write`, `copy` or `access` through the class raises
  `ContextMissing`; inside a scope with no temporary directory it raises `ContextStateMissing`.

Where a `FileException` wraps an underlying error it is the `__cause__`. Text content that cannot be
encoded as UTF-8 deliberately carries none, so the content is not reachable from the error. Errors
the library raises on its own, with nothing underneath, have no cause either.

Error messages quote the entry names and source paths they refuse (as `repr`), so treat them as
sensitive wherever those are.

### Lifecycle and cancellation

- When the caller of `write` or `copy` is cancelled or times out, its operation is stopped: one
  still queued never starts, a running copy stops before its next file or chunk and is rolled back
  (the copy removed, and the folders created for it removed while empty), and a running write
  completes. Retrying a timed-out write therefore does not pile up writes.
- Leaving the scope stops every operation still queued or running, including ones other tasks are
  still awaiting - their callers get `FileException` ("Temporary directory closed before the
  operation finished"). A write or an `access` opening already running is the exception: it
  completes, and a caller still waiting for it receives its path, or its `File`, and the file is
  then removed with the directory. Once the scope is being left, new operations fail with
  `FileException`.
- When the caller entering an `access` is cancelled, an opening still queued never starts, and a
  descriptor opened for it anyway is closed.
- Exit waits only for the call currently running in a thread before removing the directory. A copy
  ends at its next file or chunk boundary, but a call blocked in the kernel (for example on a
  stalled network file system) holds the exit for as long as it stays blocked.
- A stopped operation is not reported as a failure and records no duration. A real failure of an
  operation whose caller stopped waiting is logged and recorded as a
  `temporary_directory.abandoned_operation_failed` warning event carrying only the error type.
- Removal waits through cancellation and runs to completion, then the cancellation propagates. A
  removal failure is logged and recorded as a `temporary_directory.removal_failed` event, and never
  raised, so it cannot mask the exception the body ended with, and a successful body is not failed
  by it either.
- The scope is bound to the event loop that entered it.

### Replacing the opener

`TemporaryDirectory.access` does not open files itself. It calls the `TemporaryAccessing` protocol
implementation the state was constructed with, the way `File` calls `FileReading` and `FileWriting`
and `Files` calls `FileAccessing`. `prepared(...)` injects the implementation which opens files
relative to the descriptor of the directory. `TemporaryAccessing` is exported from `haiway.helpers`,
next to `TemporaryWriting` and `TemporaryCopying`, which stand the same way behind `write` and
`copy`.

```python
class TemporaryAccessing(Protocol):
    def __call__(
        self,
        *,
        name: str,
        create: bool,
        exclusive: bool,
        mode: int,
    ) -> FileAccess: ...
```

All four arguments are keyword-only, so that an implementation of `FileAccessing` - whose path is
positional - is not mistaken for one. The returned `FileAccess` opens the file when it is entered.
An implementation has to keep the guarantees of `access`: the name is relative to the directory and
never leads out of it, no symbolic link is followed, and anything it creates is limited to the owner
bits. It raises `FileException` for an invalid name or a closed directory when called, and for the
failures of opening when the context is entered.

Implement it to test code which uses `TemporaryDirectory.access` without a disk, or to back the
directory with something other than the local file system. Construct the state with
`TemporaryDirectory(path, writing=..., copying=..., accessing=...)` and install it in the scope.
Without such a need, use `TemporaryDirectory.prepared(...)`.

### Telemetry

- Debug events `temporary_directory.created` and `temporary_directory.removed` with the directory
  path, `temporary_directory.write.duration` and `temporary_directory.copy.duration` histograms, and
  a `temporary_directory.copied_entries` counter.
- Error-level event `temporary_directory.removal_failed` with the directory path and the error type,
  and warning event `temporary_directory.abandoned_operation_failed` with the error type; both are
  logged as well.
- Events and metrics carry only the directory path, error types, durations and counts. The
  `error.type` attribute is the type of the underlying cause (`__cause__`) when the `FileException`
  wraps one, otherwise the exception's own type. Entry names and contents are not recorded; the
  removal-failure log includes the exception, which can name entries.

## Best Practices

These apply to `File`; see [Guarantees](#guarantees) for temporary directories, notably that
`parent` and the working directory should not be writable by other users.

1. **Always use as disposable**: Ensures file handles are properly closed
1. **Handle exceptions**: Wrap file operations in try/except blocks
1. **Use exclusive locking**: For critical updates that must not overlap
1. **Create parent directories**: Use `create=True` when writing to new locations
1. **Avoid multiple concurrent opens**: You can open more than one file in a scope; the newest
   `File` state shadows earlier ones. Prefer one file per scope to avoid surprises.

## Platform Considerations

This section covers `File`. `TemporaryDirectory` is POSIX only and unsupported on Windows - see
[Temporary Directories](#platform-support).

### Unix/Linux/macOS

- Full support for exclusive file locking via fcntl
- In-place writes with proper fsync, and a directory fsync when a file is created, so a new entry
  survives a crash along with its contents
- Created files and directories receive the requested `mode` (narrowed by the process umask),
  restricted to the owner by default
- Symbolic links are refused through `O_NOFOLLOW`, irregular files through a `S_ISREG` check

### Windows

- No exclusive locking (fcntl not available) - `exclusive=True` raises `FileException`
- Still provides in-place writes with fsync, but a newly created directory entry is only as durable
  as the platform makes it
- Parent directories are not verified component by component, so only the file itself is checked for
  being a link
- File handles properly managed

## Implementation Details

The file access system (`File`) uses:

- **OS-level file operations**: Direct use of os.open, os.read, os.write for efficiency
- **Exclusive locking**: `fcntl.flock` on supported platforms, acquired by polling its non-blocking
  variant from the event loop so that waiting for it stays cancellable
- **Durable writes**: In-place writes, truncate, and fsync ensure durability
- **Async wrappers**: File I/O operations run in thread pool to avoid blocking. An operation whose
  caller stopped waiting still runs to completion, and the file is not closed underneath it

## Custom Implementations

Create custom file access implementations by implementing the protocols. `File`, `Files`,
`Directory`, `FileException`, and `Paths`.

A custom `PathTraversing` returns `Paths`, an immutable `State` built with keyword arguments:
`Paths(files=..., directories=...)`. Both sequences of `Path` are stored as tuples, and the result
is read through its attributes - `paths.files` and `paths.directories` - rather than unpacked like a
tuple.

```python
from pathlib import Path
from types import TracebackType

from haiway import ctx
from haiway.helpers import File, FileAccess, Files

class RemoteFileContext:
    def __init__(
        self,
        server_url: str,
        path: Path | str,
        create: bool,
        exclusive: bool,
        mode: int,
    ) -> None:
        self.server_url = server_url
        self._path = Path(path)

    @property
    def path(self) -> Path:
        return self._path

    async def __aenter__(self) -> File:
        # Open the remote resource and expose it through File reading/writing
        ...

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        # Flush pending changes and release the remote resource
        ...

class RemoteFileAccess:
    def __init__(self, server_url: str):
        self.server_url = server_url

    def __call__(
        self,
        path: Path | str,
        create: bool,
        exclusive: bool,
        mode: int,
    ) -> FileAccess:
        # Return a context manager that provides File operations
        return RemoteFileContext(self.server_url, path, create, exclusive, mode)

# Use custom implementation
async with ctx.scope(
    "remote_files",
    Files(accessing=RemoteFileAccess("https://files.example.com"))
):
    async with ctx.scope(
        "read_remote",
        disposables=(Files.access("remote/data.txt"),)
    ):
        content = await File.read()
```

This allows integration with cloud storage, databases, or any custom file storage backend while
maintaining the same interface.
