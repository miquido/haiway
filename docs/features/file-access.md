# File Access

Haiway provides a functional, context-aware file access interface that integrates seamlessly with
the framework's state management and structured concurrency features. The file access system
supports asynchronous operations with proper resource management and optional exclusive locking.

## Overview

The file access system in Haiway follows the framework's core principles:

- **Functional Interface**: All operations are performed through class methods on the `File` state
- **Context Integration**: File access is scoped to the context, ensuring proper resource cleanup
- **Resource Safety**: Automatic file handle cleanup even when exceptions occur
- **Cross-Platform**: Works on Unix/Linux/macOS with exclusive locking, degrades gracefully on
  Windows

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

## Error Handling

File and directory helpers raise `FileException` for operational failures (open, read, write,
traverse, close, and unlock). Original provider errors are preserved as `__cause__` for debugging.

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

Contents are always read in full and written in full, so a file has to fit in memory twice over -
this interface is meant for configuration and small payloads rather than for streaming.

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

    async def read_file(self, path: str) -> bytes:
        if path not in self.files:
            raise FileException(f"File not found: {path}")
        return self.files[path]

    async def write_file(self, path: str, content: bytes) -> None:
        self.files[path] = content

# Use in tests
async def test_file_processing():
    storage = MockFileStorage()
    storage.files["input.txt"] = b"test data"

    # Create mock file state
    file_state = File(
        path=Path("input.txt"),
        reading=lambda: storage.read_file("input.txt"),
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
`Files.access(...)` injects for real files.

## Temporary Directories

`TemporaryDirectory` is a private directory bound to a scope: created when the scope is entered and
removed, with everything inside, when it is left - on success, on error and on cancellation. It does
three things: expose its `path`, `write` a new file and `copy` a file or a directory tree into it.
Its immutable `State` exposes the directory path and operations. Optional initial content accepts a
`Mapping[str, str | bytes]`.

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
```

Or on its own with `async with`:

```python
from haiway import TemporaryDirectory

async def main() -> None:
    async with TemporaryDirectory.prepared(prefix="run-", parent=None) as tmp:
        path = await tmp.write("payload.bin", b"\x00\x01", mode=0o400)
        print(tmp.path, path)
```

- The directory is created owner-only (`0o700`) by `tempfile.mkdtemp` semantics, in the system
  temporary directory unless `parent` is given. Missing levels of `parent` are created owner-only,
  existing ones are never modified. The resulting `path` is resolved.
- `prepared` accepts an optional mapping of relative names to text or bytes. It snapshots the
  mapping when called and writes its files before entering the scope. A failed or cancelled
  preparation removes the directory and any files already written.
- Names passed to `write` and `copy` are relative to the directory. Empty names, absolute paths,
  `..` components and NUL are refused with `FileException`. Missing folders on the way are created
  owner-only, and a symbolic link met in any component is refused rather than followed.
- `write` creates the file exclusively, so an existing name fails. Text is encoded as UTF-8. The
  file receives `mode` (default `0o600`, masked to the owner bits and narrowed by the umask) and its
  absolute path is returned.
- `copy` accepts a regular file or a directory tree and refuses a source which is a symbolic link.
  Inside a tree, symbolic links, sockets, fifos and devices are refused. Copied files keep their
  permission bits limited to the owner, directories are `0o700`, and the source is never modified.
  The destination (`name`, by default the final component of the source) must not exist. A directory
  containing the destination is refused, including when copying within the temporary directory. A
  failed `write` or `copy` attempts to remove its partial output and the folders it created.
  Operations within a scope run one at a time through completion and rollback, so a failed call
  cannot remove another call's output. External changes to the directory are not coordinated.
- Removal is shielded: it runs to completion even when the exiting task is cancelled, then the
  cancellation propagates. Directories left without permissions are made owner-accessible first and
  links are never followed. A removal failure is logged and recorded as a
  `temporary_directory.removal_failed` event, and never raised, so it cannot mask the exception the
  body ended with, and a successful body is not failed by it either.
- Secure by default: the directory is checked to be a real directory owned by the current user,
  requested modes are masked to the owner bits (no group, other, setuid, setgid or sticky bit),
  nothing is overwritten, no symbolic link is followed - including a copy source and anything inside
  a copied tree - special files are refused, descriptors are not inherited by child processes, and
  errors and logs carry paths only, never contents.
- POSIX only: `TemporaryDirectory.prepared` raises `FileException` where the platform lacks
  descriptor-relative directory access (Windows).
- A `write` or `copy` which its caller stopped waiting for still runs to completion, and leaving the
  scope waits for it before removing the directory. Once the scope is being left, new operations
  fail with `FileException`. The scope is bound to the event loop which entered it.

## Best Practices

1. **Always use as disposable**: Ensures file handles are properly closed
1. **Handle exceptions**: Wrap file operations in try/except blocks
1. **Use exclusive locking**: For critical updates that must not overlap
1. **Create parent directories**: Use `create=True` when writing to new locations
1. **Avoid multiple concurrent opens**: You can open more than one file in a scope; the newest
   `File` state shadows earlier ones. Prefer one file per scope to avoid surprises.

## Platform Considerations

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

The file access system uses:

- **OS-level file operations**: Direct use of os.open, os.read, os.write for efficiency
- **Exclusive locking**: `fcntl.flock` on supported platforms, acquired by polling its non-blocking
  variant from the event loop so that waiting for it stays cancellable
- **Durable writes**: In-place writes, truncate, and fsync ensure durability
- **Async wrappers**: File I/O operations run in thread pool to avoid blocking. An operation whose
  caller stopped waiting still runs to completion, and the file is not closed underneath it

## Custom Implementations

Create custom file access implementations by implementing the protocols. `File`, `Files`,
`Directory`, `FileException`, and `Paths`.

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
