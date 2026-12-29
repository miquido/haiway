import asyncio
import errno
import gc
import logging
import os
import shutil
import stat
import sys
import tempfile
import threading
import time
import warnings
import weakref
from collections.abc import Callable, Generator, Iterator, Mapping, Sequence
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Literal, NamedTuple, override
from uuid import UUID, uuid4

import pytest

from haiway import TemporaryDirectory, ctx
from haiway.context import (
    ContextIdentifier,
    Observability,
    ObservabilityAttribute,
    ObservabilityLevel,
    ObservabilityLink,
    ObservabilityMetricKind,
)
from haiway.helpers import FileException
from haiway.helpers import files as files_module
from haiway.helpers import temporary as temporary_module

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="requires POSIX directory handles")


def permissions(path: Path) -> int:
    return stat.S_IMODE(os.lstat(path).st_mode)


class Record(NamedTuple):
    name: str
    level: ObservabilityLevel
    value: float | int | None
    unit: str | None
    kind: ObservabilityMetricKind | None
    attributes: Mapping[str, ObservabilityAttribute]


class Recorder:
    def __init__(self) -> None:
        self.records: list[Record] = []

    @property
    def events(self) -> list[Record]:
        return [record for record in self.records if record.kind is None]

    def metrics(self, name: str) -> list[Record]:
        return [record for record in self.records if record.name == name and record.kind]

    def observability(self) -> Observability:
        def trace_identifying(scope: ContextIdentifier, /) -> UUID:
            return uuid4()

        def log_recording(
            scope: ContextIdentifier,
            /,
            level: ObservabilityLevel,
            message: str,
            *args: object,
            exception: BaseException | None,
        ) -> None:
            return None

        def metric_recording(
            scope: ContextIdentifier,
            /,
            level: ObservabilityLevel,
            *,
            metric: str,
            value: float | int,
            unit: str | None,
            kind: ObservabilityMetricKind,
            attributes: Mapping[str, ObservabilityAttribute],
        ) -> None:
            self.records.append(Record(metric, level, value, unit, kind, attributes))

        def event_recording(
            scope: ContextIdentifier,
            /,
            level: ObservabilityLevel,
            *,
            event: str,
            attributes: Mapping[str, ObservabilityAttribute],
        ) -> None:
            self.records.append(Record(event, level, None, None, None, attributes))

        def attributes_recording(
            scope: ContextIdentifier,
            /,
            level: ObservabilityLevel,
            attributes: Mapping[str, ObservabilityAttribute],
        ) -> None:
            return None

        def scope_entering(
            scope: ContextIdentifier,
            /,
            *,
            links: Sequence[ObservabilityLink],
        ) -> str:
            return ""

        def scope_exiting(
            scope: ContextIdentifier,
            /,
            *,
            exception: BaseException | None,
        ) -> None:
            return None

        return Observability(
            trace_identifying=trace_identifying,
            log_recording=log_recording,
            metric_recording=metric_recording,
            event_recording=event_recording,
            attributes_recording=attributes_recording,
            scope_entering=scope_entering,
            scope_exiting=scope_exiting,
        )


@pytest.fixture
def pinned_umask() -> Generator[None]:
    previous: int = os.umask(0o022)
    try:
        yield

    finally:
        os.umask(previous)


@pytest.mark.asyncio
async def test_prepared_content_is_snapshotted_and_written(tmp_path: Path) -> None:
    content: dict[str, str | bytes] = {"nested/text.txt": "hello", "data.bin": b"\x00\xff"}
    scope = TemporaryDirectory.prepared(content, parent=tmp_path)
    content["nested/text.txt"] = "changed"
    content["extra.txt"] = "extra"

    async with scope as tmp:
        assert (tmp.path / "nested/text.txt").read_text() == "hello"
        assert (tmp.path / "data.bin").read_bytes() == b"\x00\xff"
        assert not (tmp.path / "extra.txt").exists()

    assert list(tmp_path.iterdir()) == []


@pytest.mark.asyncio
async def test_failed_preparation_removes_previous_files(tmp_path: Path) -> None:
    scope = TemporaryDirectory.prepared({"first.txt": "ok", "../invalid": "bad"}, parent=tmp_path)
    with pytest.raises(FileException):
        await scope.__aenter__()

    assert list(tmp_path.iterdir()) == []


@pytest.mark.asyncio
async def test_cancelled_preparation_waits_for_write_and_removes_directory(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    started = threading.Event()
    release = threading.Event()
    original = temporary_module._write_all  # noqa: SLF001

    def blocked(handle: int, content: bytes | memoryview, /) -> None:
        started.set()
        release.wait(2)
        original(handle, content)

    monkeypatch.setattr(temporary_module, "_write_all", blocked)
    scope = TemporaryDirectory.prepared({"file.txt": "content"}, parent=tmp_path)
    entering = asyncio.create_task(scope.__aenter__())
    try:
        assert await asyncio.to_thread(started.wait, 1)
        entering.cancel()
        await asyncio.sleep(0.05)
        assert not entering.done()
    finally:
        release.set()

    with pytest.raises(asyncio.CancelledError):
        await entering

    assert list(tmp_path.iterdir()) == []


@pytest.mark.asyncio
async def test_created_private_under_parent_and_removed(tmp_path: Path) -> None:
    parent = tmp_path / "missing" / "parent"
    async with TemporaryDirectory.prepared(prefix="run-", parent=parent) as tmp:
        assert tmp.path.is_dir()
        assert tmp.path.parent == parent.resolve()
        assert tmp.path.name.startswith("run-")
        assert permissions(tmp.path) == 0o700
        assert permissions(parent) == 0o700
        assert permissions(parent.parent) == 0o700
        (tmp.path / "leftover.txt").write_text("x")

    assert not tmp.path.exists()
    assert parent.is_dir()


@pytest.mark.asyncio
@pytest.mark.parametrize("missing", [(), ("below",)])
async def test_parent_through_a_file_is_refused(tmp_path: Path, missing: tuple[str, ...]) -> None:
    blocking = tmp_path / "file"
    blocking.write_text("x")
    with pytest.raises(FileException, match="Failed to create temporary directory"):
        async with TemporaryDirectory.prepared(parent=blocking.joinpath(*missing)):
            pass

    assert blocking.read_text() == "x"
    assert sorted(tmp_path.iterdir()) == [blocking]


@pytest.mark.asyncio
async def test_created_in_working_directory_by_default(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.chdir(tmp_path)
    async with TemporaryDirectory.prepared() as tmp:
        assert tmp.path.is_dir()
        assert tmp.path.parent == tmp_path.resolve()

    assert not tmp.path.exists()


@pytest.mark.asyncio
async def test_existing_parent_is_not_modified(tmp_path: Path) -> None:
    tmp_path.chmod(0o755)
    async with TemporaryDirectory.prepared(parent=tmp_path):
        pass

    assert permissions(tmp_path) == 0o755


def test_prefix_with_separator_refused_when_prepared(tmp_path: Path) -> None:
    with pytest.raises(FileException, match="prefix"):
        TemporaryDirectory.prepared(prefix="a/b", parent=tmp_path)

    assert list(tmp_path.iterdir()) == []


@pytest.mark.asyncio
async def test_prefix_refused_by_the_platform_fails_on_enter(tmp_path: Path) -> None:
    with pytest.raises(FileException, match="prefix"):
        async with TemporaryDirectory.prepared(prefix="x\0y", parent=tmp_path):
            pass

    assert list(tmp_path.iterdir()) == []


@pytest.mark.asyncio
async def test_removed_when_body_raises_original_exception(tmp_path: Path) -> None:
    class Failure(Exception):
        pass

    failure = Failure("boom")
    with pytest.raises(Failure) as raised:
        async with TemporaryDirectory.prepared(parent=tmp_path) as tmp:
            await tmp.write("a.txt", "x")
            raise failure

    assert raised.value is failure
    assert list(tmp_path.iterdir()) == []


@pytest.mark.asyncio
async def test_removed_when_body_is_cancelled(tmp_path: Path) -> None:
    entered = asyncio.Event()
    paths: list[Path] = []

    async def body() -> None:
        async with TemporaryDirectory.prepared(parent=tmp_path) as tmp:
            paths.append(tmp.path)
            entered.set()
            await asyncio.sleep(10)

    task = asyncio.create_task(body())
    await entered.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert not paths[0].exists()


@pytest.mark.asyncio
async def test_cancellation_during_creation_leaves_nothing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    creating = threading.Event()

    def slow_mkdtemp(*, prefix: str, **options: Path | None) -> str:
        result: str = tempfile.mkdtemp(prefix=prefix, dir=options["dir"])
        creating.set()
        time.sleep(0.2)  # hold the thread past the cancellation
        return result

    monkeypatch.setattr(temporary_module, "mkdtemp", slow_mkdtemp)

    async def abandoned() -> None:
        async with TemporaryDirectory.prepared(parent=tmp_path):
            pass

    task = asyncio.create_task(abandoned())
    async with asyncio.timeout(2):
        while not creating.is_set():
            await asyncio.sleep(0.01)

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    # undone before the cancellation is delivered, not after it
    assert list(tmp_path.iterdir()) == []


@pytest.mark.asyncio
async def test_removal_survives_repeated_cancellation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    removing = threading.Event()
    original = temporary_module._remove_contents  # noqa: SLF001

    def slow_remove(handle: int, /) -> None:
        removing.set()
        time.sleep(0.2)
        original(handle)

    monkeypatch.setattr(temporary_module, "_remove_contents", slow_remove)
    paths: list[Path] = []
    entered = asyncio.Event()

    async def body() -> None:
        async with TemporaryDirectory.prepared(parent=tmp_path) as tmp:
            paths.append(tmp.path)
            entered.set()
            await asyncio.sleep(10)

    task = asyncio.create_task(body())
    await entered.wait()
    task.cancel()
    async with asyncio.timeout(2):
        while not removing.is_set():
            await asyncio.sleep(0.01)

    task.cancel()
    await asyncio.sleep(0.02)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert not paths[0].exists()


@pytest.mark.asyncio
async def test_removes_tree_with_read_only_directories(tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep.txt").write_text("keep")
    outside.chmod(0o555)
    try:
        async with TemporaryDirectory.prepared(parent=tmp_path / "work") as tmp:
            readonly = tmp.path / "ro" / "nested"
            readonly.mkdir(parents=True)
            (readonly / "file.txt").write_text("x")
            (tmp.path / "ro" / "link").symlink_to(outside)
            readonly.chmod(0o500)
            (tmp.path / "ro").chmod(0o500)
            unreadable = tmp.path / "none"
            unreadable.mkdir()
            (unreadable / "file.txt").write_text("x")
            unreadable.chmod(0o000)

        assert not tmp.path.exists()
        # the permissions of what a link points to are not touched
        assert permissions(outside) == 0o555
        assert (outside / "keep.txt").read_text() == "keep"

    finally:
        outside.chmod(0o755)


@pytest.mark.asyncio
async def test_removal_failure_is_logged_and_does_not_mask(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def failing_remove(handle: int, /) -> None:
        raise PermissionError(errno.EACCES, "denied", "secret.txt")  # naming an entry

    monkeypatch.setattr(temporary_module, "_remove_contents", failing_remove)
    paths: list[Path] = []
    recorder = Recorder()
    async with ctx.scope("removal", observability=recorder.observability()):
        with pytest.raises(ValueError, match="body"):
            async with TemporaryDirectory.prepared(parent=tmp_path) as tmp:
                paths.append(tmp.path)
                await tmp.write("secret.txt", "secret-content")
                raise ValueError("body")

        # a successful body is not failed by it either
        async with TemporaryDirectory.prepared(parent=tmp_path) as other:
            paths.append(other.path)

    failures = [
        event for event in recorder.events if event.name == "temporary_directory.removal_failed"
    ]
    assert all(path.exists() for path in paths)
    assert [event.attributes["path"] for event in failures] == [str(path) for path in paths]
    assert all(event.attributes["error.type"] == "PermissionError" for event in failures)
    # the events carry the path and the error type only - not the exception, which
    # names the entry here
    assert "secret" not in repr(recorder.events)


@pytest.mark.asyncio
async def test_scope_disposable_with_statemethod_access(tmp_path: Path) -> None:
    async with ctx.scope(
        "run",
        disposables=(TemporaryDirectory.prepared(prefix="run-", parent=tmp_path),),
    ):
        written = await TemporaryDirectory.write("a.txt", b"x")
        copied = await TemporaryDirectory.copy(written, name="b.txt")
        root = ctx.state(TemporaryDirectory).path
        assert written == root / "a.txt"
        assert copied.read_bytes() == b"x"

    assert not root.exists()


@pytest.mark.asyncio
async def test_scope_cannot_be_entered_twice(tmp_path: Path) -> None:
    scope = TemporaryDirectory.prepared(parent=tmp_path)
    async with scope:
        with pytest.raises(FileException):
            await scope.__aenter__()

    with pytest.raises(FileException):
        await scope.__aexit__(None, None, None)


@pytest.mark.parametrize(
    ("content", "expected"),
    [("zażółć", "zażółć".encode()), (b"\x00\x01", b"\x00\x01"), ("", b"")],
)
@pytest.mark.asyncio
async def test_write_encodes_and_returns_absolute_path(
    content: str | bytes,
    expected: bytes,
    tmp_path: Path,
) -> None:
    async with TemporaryDirectory.prepared(parent=tmp_path) as tmp:
        written = await tmp.write("file.bin", content)
        assert written == tmp.path / "file.bin"
        assert written.is_absolute()
        assert written.read_bytes() == expected


@pytest.mark.asyncio
async def test_write_nested_creates_private_folders_and_applies_mode(
    pinned_umask: None,
    tmp_path: Path,
) -> None:
    async with TemporaryDirectory.prepared(parent=tmp_path) as tmp:
        written = await tmp.write("a/b/c.txt", "x", mode=0o400)
        assert permissions(tmp.path / "a") == 0o700
        assert permissions(tmp.path / "a" / "b") == 0o700
        assert permissions(written) == 0o400
        default = await tmp.write("d.txt", "x")
        assert permissions(default) == 0o600


@pytest.mark.parametrize(("mode", "expected"), [(0o777, 0o700), (0o4755, 0o700), (0o1666, 0o600)])
@pytest.mark.asyncio
async def test_write_masks_mode_to_owner_bits(
    mode: int,
    expected: int,
    pinned_umask: None,
    tmp_path: Path,
) -> None:
    async with TemporaryDirectory.prepared(parent=tmp_path) as tmp:
        assert permissions(await tmp.write("f", "x", mode=mode)) == expected


@pytest.mark.asyncio
async def test_write_existing_name_refused(tmp_path: Path) -> None:
    async with TemporaryDirectory.prepared(parent=tmp_path) as tmp:
        await tmp.write("a.txt", "first")
        with pytest.raises(FileException, match="already exists"):
            await tmp.write("a.txt", "second")

        assert (tmp.path / "a.txt").read_text() == "first"


@pytest.mark.parametrize(
    "name",
    ["", ".", "/etc/passwd", "../x", "a/../b", "a/..", "a\0b"],
)
@pytest.mark.asyncio
async def test_invalid_names_refused(name: str, tmp_path: Path) -> None:
    source = tmp_path / "source.txt"
    source.write_text("x")
    async with TemporaryDirectory.prepared(parent=tmp_path / "work") as tmp:
        with pytest.raises(FileException):
            await tmp.write(name, "x")

        with pytest.raises(FileException):
            await tmp.copy(source, name=name)

        assert list(tmp.path.iterdir()) == []

    assert not (tmp_path / "x").exists()


@pytest.mark.asyncio
async def test_write_refuses_symlinks(tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    async with TemporaryDirectory.prepared(parent=tmp_path / "work") as tmp:
        (tmp.path / "dir").symlink_to(outside)
        (tmp.path / "target").symlink_to(outside / "planted.txt")
        with pytest.raises(FileException):
            await tmp.write("dir/file.txt", "x")

        with pytest.raises(FileException):
            await tmp.write("target", "x")

    assert list(outside.iterdir()) == []


@pytest.mark.asyncio
async def test_copy_single_file(tmp_path: Path) -> None:
    source = tmp_path / "source.txt"
    source.write_bytes(b"payload")
    async with TemporaryDirectory.prepared(parent=tmp_path / "work") as tmp:
        copied = await tmp.copy(source)
        nested = await tmp.copy(source, name="x/y/renamed.txt")
        assert copied == tmp.path / "source.txt"
        assert nested == tmp.path / "x" / "y" / "renamed.txt"
        assert copied.read_bytes() == nested.read_bytes() == b"payload"

    assert source.read_bytes() == b"payload"


@pytest.mark.asyncio
async def test_copy_tree_clamps_modes_and_leaves_source_untouched(
    pinned_umask: None,
    tmp_path: Path,
) -> None:
    source = tmp_path / "tree"
    (source / "sub" / "deep").mkdir(parents=True)
    (source / "empty").mkdir()
    files = {
        source / "open.txt": (b"open", 0o666),
        source / "sub" / "script.sh": (b"#!/bin/sh", 0o755),
        source / "sub" / "deep" / "ro.txt": (b"ro", 0o444),
    }
    for path, (content, mode) in files.items():
        path.write_bytes(content)
        path.chmod(mode)

    before = {p: permissions(p) for p in (source, source / "sub", *files)}
    async with TemporaryDirectory.prepared(parent=tmp_path / "work") as tmp:
        copied = await tmp.copy(source, name="copy")
        assert permissions(copied) == 0o700
        assert permissions(copied / "sub") == 0o700
        assert permissions(copied / "empty") == 0o700
        assert (copied / "open.txt").read_bytes() == b"open"
        assert permissions(copied / "open.txt") == 0o600
        assert permissions(copied / "sub" / "script.sh") == 0o700
        assert permissions(copied / "sub" / "deep" / "ro.txt") == 0o400
        assert (copied / "sub" / "deep" / "ro.txt").read_bytes() == b"ro"

    assert before == {p: permissions(p) for p in before}
    assert (source / "open.txt").read_bytes() == b"open"


@pytest.mark.asyncio
async def test_copy_refuses_source_symlink(tmp_path: Path) -> None:
    target = tmp_path / "target.txt"
    target.write_text("x")
    link = tmp_path / "link.txt"
    link.symlink_to(target)
    directory_link = tmp_path / "dirlink"
    directory_link.symlink_to(tmp_path)
    async with TemporaryDirectory.prepared(parent=tmp_path / "work") as tmp:
        with pytest.raises(FileException, match="Symbolic link"):
            await tmp.copy(link)

        with pytest.raises(FileException, match="Symbolic link"):
            await tmp.copy(directory_link)

        assert list(tmp.path.iterdir()) == []


@pytest.mark.parametrize("kind", ["symlink", "fifo"])
@pytest.mark.asyncio
async def test_copy_refuses_unsupported_entries_and_removes_partial_copy(
    kind: str,
    tmp_path: Path,
) -> None:
    source = tmp_path / "tree"
    (source / "a").mkdir(parents=True)
    (source / "a" / "first.txt").write_text("x")
    (source / "z").mkdir()
    if kind == "symlink":
        (source / "z" / "entry").symlink_to(tmp_path)

    else:
        assert sys.platform != "win32"
        os.mkfifo(source / "z" / "entry")

    async with TemporaryDirectory.prepared(parent=tmp_path / "work") as tmp:
        with pytest.raises(FileException, match="refused"):
            await tmp.copy(source, name="nested/copy")

        assert not (tmp.path / "nested").exists()  # the folders made for it went too


@pytest.mark.asyncio
async def test_copy_existing_destination_refused_and_kept(tmp_path: Path) -> None:
    source = tmp_path / "tree"
    source.mkdir()
    (source / "a.txt").write_text("new")
    async with TemporaryDirectory.prepared(parent=tmp_path / "work") as tmp:
        await tmp.write("tree/old.txt", "old")
        with pytest.raises(FileException, match="already exists"):
            await tmp.copy(source)

        await tmp.write("file.txt", "old")
        with pytest.raises(FileException, match="already exists"):
            await tmp.copy(source / "a.txt", name="file.txt")

        assert (tmp.path / "tree" / "old.txt").read_text() == "old"
        assert (tmp.path / "file.txt").read_text() == "old"


@pytest.mark.asyncio
async def test_copy_missing_source_refused(tmp_path: Path) -> None:
    async with TemporaryDirectory.prepared(parent=tmp_path) as tmp:
        with pytest.raises(FileException, match="Failed to copy"):
            await tmp.copy(tmp_path / "missing.txt")


@pytest.mark.asyncio
async def test_abandoned_copy_is_awaited_before_removal(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = tmp_path / "source.txt"
    source.write_text("x")
    started = threading.Event()
    release = threading.Event()
    original = temporary_module._copy_file  # noqa: SLF001

    def blocked_copy(
        *arguments: Any,  # noqa: ANN401 - handed over as received
        **options: Any,  # noqa: ANN401 - handed over as received
    ) -> None:
        started.set()
        release.wait(2)
        original(*arguments, **options)

    monkeypatch.setattr(temporary_module, "_copy_file", blocked_copy)
    parent = tmp_path / "work"
    scope = TemporaryDirectory.prepared(parent=parent)
    tmp = await scope.__aenter__()
    copying = asyncio.create_task(tmp.copy(source))
    await asyncio.to_thread(started.wait, 1)
    copying.cancel()
    with pytest.raises(asyncio.CancelledError):
        await copying

    exiting = asyncio.create_task(scope.__aexit__(None, None, None))
    await asyncio.sleep(0.05)
    assert not exiting.done()  # waits for the abandoned operation
    release.set()
    await exiting
    assert list(parent.iterdir()) == []


@pytest.mark.asyncio
async def test_operations_after_exit_are_refused(tmp_path: Path) -> None:
    async with TemporaryDirectory.prepared(parent=tmp_path) as tmp:
        pass

    with pytest.raises(FileException, match="closed"):
        await tmp.write("a.txt", "x")

    with pytest.raises(FileException, match="closed"):
        await tmp.copy(tmp_path)

    assert list(tmp_path.iterdir()) == []


@pytest.mark.asyncio
async def test_abandoned_write_completes_whole_or_not_at_all(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    started = threading.Event()
    original = temporary_module._write_all  # noqa: SLF001

    def slow_write(handle: int, content: bytes | memoryview, /) -> None:
        started.set()
        time.sleep(0.1)
        original(handle, content)

    monkeypatch.setattr(temporary_module, "_write_all", slow_write)
    scope = TemporaryDirectory.prepared(parent=tmp_path)
    tmp = await scope.__aenter__()
    writing = asyncio.create_task(tmp.write("a.txt", "payload"))
    await asyncio.to_thread(started.wait, 1)
    writing.cancel()
    with pytest.raises(asyncio.CancelledError):
        await writing

    await scope.__aexit__(None, None, None)
    assert list(tmp_path.iterdir()) == []


@pytest.mark.asyncio
async def test_exit_cancellation_reraised_after_removal(tmp_path: Path) -> None:
    scope = TemporaryDirectory.prepared(parent=tmp_path)
    await scope.__aenter__()
    exiting = asyncio.create_task(scope.__aexit__(None, None, None))
    await asyncio.sleep(0)
    exiting.cancel()
    with pytest.raises(asyncio.CancelledError):
        await exiting

    assert list(tmp_path.iterdir()) == []  # removed before the cancellation is delivered


def test_used_from_different_event_loop_refused(tmp_path: Path) -> None:
    scope = TemporaryDirectory.prepared(parent=tmp_path)
    tmp = asyncio.run(scope.__aenter__())

    async def use() -> None:
        with pytest.raises(FileException, match="different event loop"):
            await tmp.write("a.txt", "x")

        with pytest.raises(FileException, match="different event loop"):
            await scope.__aexit__(None, None, None)

    asyncio.run(use())


@pytest.mark.asyncio
async def test_copy_large_file_in_chunks(tmp_path: Path) -> None:
    source = tmp_path / "big.bin"
    content = os.urandom(3 * 1024 * 1024 + 17)
    source.write_bytes(content)
    async with TemporaryDirectory.prepared(parent=tmp_path / "work") as tmp:
        assert (await tmp.copy(source)).read_bytes() == content


@pytest.mark.asyncio
async def test_telemetry_records_counts_and_leaks_no_names_or_contents(tmp_path: Path) -> None:
    source = tmp_path / "source-tree"
    (source / "sub").mkdir(parents=True)
    (source / "one-file.txt").write_bytes(b"copied-secret")  # 13 bytes
    (source / "sub" / "two-file.txt").write_bytes(b"12345")
    recorder = Recorder()
    async with ctx.scope("telemetry", observability=recorder.observability()):
        async with TemporaryDirectory.prepared(parent=tmp_path / "work") as tmp:
            await tmp.write("written-name.txt", "written-secret")  # 14 bytes
            await tmp.copy(source, name="copied-name")
            with pytest.raises(FileException):
                await tmp.copy(tmp_path / "missing")

        root = str(tmp.path)

    events = {record.name: record for record in recorder.events}
    assert events["temporary_directory.created"].attributes == {"path": root}
    assert events["temporary_directory.removed"].attributes == {"path": root}
    assert events["temporary_directory.created"].level is ObservabilityLevel.DEBUG
    assert len(recorder.metrics("temporary_directory.write.duration")) == 1
    (entries,) = recorder.metrics("temporary_directory.copied_entries")
    assert (entries.value, entries.unit) == (4, "{entry}")  # two directories, two files
    ok, failed = recorder.metrics("temporary_directory.copy.duration")
    assert (ok.unit, ok.kind, dict(ok.attributes)) == ("s", "histogram", {})
    # the underlying error, as the events report it
    assert failed.attributes == {"error.type": "FileNotFoundError"}
    dump = repr(recorder.records)
    for leaked in ("secret", "written-name", "copied-name", "one-file", "two-file"):
        assert leaked not in dump


def build_deep_tree(root: Path, depth: int) -> None:
    handle = os.open(root, os.O_RDONLY)
    try:
        for _ in range(depth):
            os.mkdir("d", dir_fd=handle)
            deeper = os.open("d", os.O_RDONLY, dir_fd=handle)
            os.close(handle)
            handle = deeper

        os.close(os.open("leaf.txt", os.O_CREAT | os.O_WRONLY, 0o600, dir_fd=handle))

    finally:
        os.close(handle)


@pytest.fixture
def raised_descriptor_limit() -> Generator[None]:
    resource = pytest.importorskip("resource")
    assert sys.platform != "win32"
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    wanted = 8192 if hard == resource.RLIM_INFINITY else min(hard, 8192)
    if wanted < 4096:
        pytest.skip("descriptor limit too low for deep trees")

    resource.setrlimit(resource.RLIMIT_NOFILE, (max(soft, wanted), hard))
    try:
        yield

    finally:
        resource.setrlimit(resource.RLIMIT_NOFILE, (soft, hard))


@pytest.mark.asyncio
async def test_removing_deep_tree_does_not_mask_the_body_exception(
    raised_descriptor_limit: None,
    tmp_path: Path,
) -> None:
    with pytest.raises(ValueError, match="body"):
        async with TemporaryDirectory.prepared(parent=tmp_path) as tmp:
            build_deep_tree(tmp.path, 1010)
            raise ValueError("body")

    assert list(tmp_path.iterdir()) == []


@pytest.mark.asyncio
async def test_copying_deep_tree(raised_descriptor_limit: None, tmp_path: Path) -> None:
    source = tmp_path / "deep"
    source.mkdir()
    build_deep_tree(source, 1010)
    try:
        async with TemporaryDirectory.prepared(parent=tmp_path / "work") as tmp:
            copied = await tmp.copy(source)
            assert copied.is_dir()

    finally:
        handle = os.open(tmp_path, os.O_RDONLY)
        try:
            temporary_module._remove_entry("deep", handle)  # noqa: SLF001

        finally:
            os.close(handle)


DESCRIPTOR_HEADROOM = 150


@contextmanager
def tight_descriptor_limit() -> Generator[None]:
    # a fixed number of descriptors above those already open - a tree as deep as
    # two thirds of it fits only while each level holds at most one descriptor for
    # a removal and two for a copy
    resource = pytest.importorskip("resource")
    assert sys.platform != "win32"
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    wanted = len(os.listdir("/dev/fd")) + DESCRIPTOR_HEADROOM
    if soft != resource.RLIM_INFINITY and wanted > soft:
        pytest.skip("descriptor limit already too low")

    resource.setrlimit(resource.RLIMIT_NOFILE, (wanted, hard))
    try:
        yield

    finally:
        resource.setrlimit(resource.RLIMIT_NOFILE, (soft, hard))


@pytest.mark.asyncio
async def test_removal_holds_a_bounded_number_of_descriptors(tmp_path: Path) -> None:
    with tight_descriptor_limit():
        async with TemporaryDirectory.prepared(parent=tmp_path) as tmp:
            build_deep_tree(tmp.path, DESCRIPTOR_HEADROOM * 3)

    assert list(tmp_path.iterdir()) == []


@pytest.mark.asyncio
async def test_copy_holds_two_descriptors_per_level(tmp_path: Path) -> None:
    source = tmp_path / "deep"
    source.mkdir()
    build_deep_tree(source, DESCRIPTOR_HEADROOM // 3)
    with tight_descriptor_limit():
        async with TemporaryDirectory.prepared(parent=tmp_path / "work") as tmp:
            copied = await tmp.copy(source)
            assert copied.is_dir()

    assert list((tmp_path / "work").iterdir()) == []


@pytest.mark.asyncio
async def test_failed_listing_closes_the_descriptors_it_was_given(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = tmp_path / "source"
    (source / "inner").mkdir(parents=True)
    original = os.scandir
    calls = 0

    def failing_scandir(path: int) -> Iterator[os.DirEntry[str]]:
        nonlocal calls
        calls += 1
        if calls == 2:  # the nested folder, after both of its handles are open
            raise OSError(24, "Too many open files")

        return original(path)

    async with TemporaryDirectory.prepared(parent=tmp_path / "work") as tmp:
        opened = len(os.listdir("/dev/fd"))
        monkeypatch.setattr(temporary_module.os, "scandir", failing_scandir)
        with pytest.raises(FileException):
            await tmp.copy(source)

        monkeypatch.undo()
        assert len(os.listdir("/dev/fd")) == opened


@pytest.mark.asyncio
async def test_removes_directory_left_without_any_permission(tmp_path: Path) -> None:
    async with TemporaryDirectory.prepared(parent=tmp_path) as tmp:
        locked = tmp.path / "locked"
        locked.mkdir()
        (locked / "f.txt").write_text("x")
        locked.chmod(0o000)

    assert list(tmp_path.iterdir()) == []


def refused_nofollow_chmod(monkeypatch: pytest.MonkeyPatch) -> None:
    # what a sandbox unaware of fchmodat2 answers - the O_PATH fallback has to cope
    original = os.chmod

    def chmod(
        path: str,
        mode: int,
        **options: Any,  # noqa: ANN401 - handed over as received
    ) -> None:
        if options.get("follow_symlinks") is False:
            raise PermissionError(1, "Operation not permitted")

        original(path, mode, **options)

    monkeypatch.setattr(temporary_module.os, "chmod", chmod)


requires_path_handles = pytest.mark.skipif(
    not hasattr(os, "O_PATH") or not os.path.isdir("/proc/self/fd"),
    reason="requires O_PATH handles and /proc/self/fd",
)


@requires_path_handles
@pytest.mark.asyncio
async def test_removes_locked_directory_when_nofollow_chmod_is_refused(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with TemporaryDirectory.prepared(parent=tmp_path) as tmp:
        locked = tmp.path / "locked"
        (locked / "inner").mkdir(parents=True)
        (locked / "inner" / "f.txt").write_text("x")
        (locked / "inner").chmod(0o000)
        locked.chmod(0o000)
        refused_nofollow_chmod(monkeypatch)

    assert list(tmp_path.iterdir()) == []


@requires_path_handles
def test_accessibility_fallback_never_follows_a_link(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    target = tmp_path / "target"
    target.mkdir(mode=0o000)
    (tmp_path / "link").symlink_to(target)
    refused_nofollow_chmod(monkeypatch)
    handle = os.open(tmp_path, os.O_RDONLY)
    try:
        assert not temporary_module._made_accessible("link", handle)  # noqa: SLF001

    finally:
        os.close(handle)
        mode = stat.S_IMODE(target.stat().st_mode)
        target.chmod(0o700)

    assert mode == 0o000


def test_rollback_removes_any_entry_without_following_links(tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    (outside / "inner").mkdir(parents=True)
    (outside / "inner" / "kept.txt").write_text("kept")
    holder = tmp_path / "holder"
    (holder / "empty").mkdir(parents=True)
    (holder / "tree" / "locked").mkdir(parents=True)
    (holder / "tree" / "locked" / "f.txt").write_text("x")
    (holder / "tree" / "locked").chmod(0o000)
    (holder / "file.txt").write_text("x")
    (holder / "file-link").symlink_to(outside / "inner" / "kept.txt")
    (holder / "folder-link").symlink_to(outside / "inner")
    names = ("empty", "tree", "file.txt", "file-link", "folder-link", "missing")
    handle = os.open(holder, os.O_RDONLY)
    try:
        for name in names:
            temporary_module._remove_entry(name, handle)  # noqa: SLF001

    finally:
        os.close(handle)

    assert list(holder.iterdir()) == []
    assert (outside / "inner" / "kept.txt").read_text() == "kept"


@pytest.mark.asyncio
async def test_removal_tolerates_entries_vanishing_meanwhile(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    real_unlink = os.unlink
    raced: list[str] = []

    def racing_unlink(path: str, *, dir_fd: int | None = None) -> None:
        real_unlink(path, dir_fd=dir_fd)
        if not raced:
            raced.append(path)
            raise FileNotFoundError(path)

    async with TemporaryDirectory.prepared(parent=tmp_path) as tmp:
        (tmp.path / "a").mkdir()
        (tmp.path / "a" / "one.txt").write_text("1")
        (tmp.path / "a" / "two.txt").write_text("2")
        monkeypatch.setattr(os, "unlink", racing_unlink)

    monkeypatch.undo()
    assert raced
    assert list(tmp_path.iterdir()) == []


@pytest.mark.asyncio
async def test_removal_failure_outside_a_scope_is_logged(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    def failing_remove(handle: int, /) -> None:
        raise PermissionError(errno.EACCES, "denied", "entry.txt")

    monkeypatch.setattr(temporary_module, "_remove_contents", failing_remove)
    with caplog.at_level(logging.ERROR):
        async with TemporaryDirectory.prepared(parent=tmp_path) as tmp:
            await tmp.write("entry.txt", "content")

    assert str(tmp.path) in caplog.text
    assert "PermissionError" in caplog.text
    # the log includes the exception, together with the entry it names
    assert "entry.txt" in caplog.text


@pytest.mark.asyncio
async def test_removal_failure_log_quotes_the_directory_path(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    def failing_remove(handle: int, /) -> None:
        raise PermissionError(errno.EACCES, "denied")

    monkeypatch.setattr(temporary_module, "_remove_contents", failing_remove)
    with caplog.at_level(logging.ERROR):
        # a prefix with a line break must not forge a log line
        async with TemporaryDirectory.prepared(prefix="forged\nline-", parent=tmp_path) as tmp:
            pass

    (record,) = [record for record in caplog.records if record.levelno == logging.ERROR]
    assert "\n" not in record.getMessage()
    assert record.getMessage().startswith(f"Failed to remove temporary directory {str(tmp.path)!r}")
    assert record.exc_info is not None
    assert "\n" not in str(record.exc_info[1])  # ty: ignore[not-subscriptable] - never `False` in a record
    assert "\\n" in str(record.exc_info[1])  # ty: ignore[not-subscriptable] - never `False` in a record
    shutil.rmtree(tmp.path)


@pytest.mark.parametrize("kind", ["file", "directory"])
@pytest.mark.asyncio
async def test_racing_copy_never_removes_the_winners_entry(
    kind: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = tmp_path / "source"
    if kind == "file":
        source.write_text("winner")

    else:
        source.mkdir()
        (source / "inner.txt").write_text("winner")

    other = tmp_path / "other.txt"
    other.write_text("loser")
    started = threading.Event()
    release = threading.Event()
    original = temporary_module._copy_contents  # noqa: SLF001

    def blocked(
        *arguments: Any,  # noqa: ANN401 - handed over as received
    ) -> None:
        started.set()
        release.wait(2)
        original(*arguments)

    monkeypatch.setattr(temporary_module, "_copy_contents", blocked)
    async with TemporaryDirectory.prepared(parent=tmp_path / "work") as tmp:
        winning = asyncio.create_task(tmp.copy(source, name="entry"))
        await asyncio.to_thread(started.wait, 1)
        copying = asyncio.create_task(tmp.copy(other, name="entry"))
        writing = asyncio.create_task(tmp.write("entry", "loser"))
        release.set()
        await winning
        with pytest.raises(FileException, match="already exists"):
            await copying

        with pytest.raises(FileException, match="already exists"):
            await writing

        entry = tmp.path / "entry"
        assert (entry if kind == "file" else entry / "inner.txt").read_text() == "winner"


@pytest.mark.asyncio
async def test_concurrent_enter_creates_a_single_directory(tmp_path: Path) -> None:
    scope = TemporaryDirectory.prepared(parent=tmp_path)
    results = await asyncio.gather(scope.__aenter__(), scope.__aenter__(), return_exceptions=True)
    assert sum(isinstance(result, FileException) for result in results) == 1
    await scope.__aexit__(None, None, None)
    assert list(tmp_path.iterdir()) == []

    with pytest.raises(FileException):
        await scope.__aenter__()  # single use


@pytest.mark.asyncio
async def test_failed_write_leaves_no_folders_behind(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def failing(handle: int, content: bytes | memoryview, /) -> None:
        raise OSError(28, "no space")

    async with TemporaryDirectory.prepared(parent=tmp_path) as tmp:
        await tmp.write("existing/keep.txt", "x")
        monkeypatch.setattr(temporary_module, "_write_all", failing)
        with pytest.raises(FileException):
            await tmp.write("nested/deep/f.txt", "x")

        with pytest.raises(FileException):
            await tmp.write("existing/f.txt", "x")

        assert not (tmp.path / "nested").exists()
        assert not (tmp.path / "existing" / "f.txt").exists()
        assert (tmp.path / "existing" / "keep.txt").exists()


@pytest.mark.parametrize("kind", ["write", "file-copy", "directory-copy"])
@pytest.mark.asyncio
async def test_failed_operation_preserves_concurrent_write_in_shared_folder(
    kind: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    started = threading.Event()
    release = threading.Event()
    original = temporary_module._write_all  # noqa: SLF001

    def failing(handle: int, content: bytes | memoryview, /) -> None:
        if bytes(content) == b"fail":
            started.set()
            if not release.wait(5):
                raise TimeoutError("concurrent write did not finish")
            raise OSError(28, "no space")

        original(handle, content)

    def failing_copy(source: int, target: int, buffer: bytearray, stop: threading.Event, /) -> None:
        failing(target, b"fail")

    monkeypatch.setattr(temporary_module, "_write_all", failing)
    monkeypatch.setattr(temporary_module, "_copy_contents", failing_copy)
    source = tmp_path / "source"
    if kind == "directory-copy":
        source.mkdir()
        (source / "fail.txt").write_text("fail")

    else:
        source.write_text("fail")
    async with TemporaryDirectory.prepared(parent=tmp_path / "work") as tmp:
        operation = asyncio.create_task(
            tmp.write("shared/deep/fail.txt", "fail")
            if kind == "write"
            else tmp.copy(source, name="shared/deep/fail.txt")
        )
        try:
            assert await asyncio.to_thread(started.wait, 2)
            writing = asyncio.create_task(
                tmp.write(
                    (
                        "shared/deep/fail.txt/keep.txt"
                        if kind == "directory-copy"
                        else "shared/keep.txt"
                    ),
                    "keep",
                )
            )
            await asyncio.sleep(0)
        finally:
            release.set()
            with pytest.raises(FileException):
                await operation

        written = await writing
        assert written.read_text() == "keep"
        if kind != "directory-copy":
            assert not (tmp.path / "shared" / "deep").exists()


@pytest.mark.parametrize("name", ["input/copy", "input/nested/copy"])
@pytest.mark.asyncio
async def test_copy_into_source_is_refused_before_traversing(
    name: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def unexpected_copy(*arguments: object, **options: object) -> int:
        pytest.fail("copy traversed a source containing its destination")

    monkeypatch.setattr(temporary_module, "_copy_tree", unexpected_copy)
    async with TemporaryDirectory.prepared(parent=tmp_path) as tmp:
        original = await tmp.write("input/keep.txt", "keep")
        with pytest.raises(FileException, match="contains"):
            await tmp.copy(tmp.path / "input", name=name)

        assert original.read_text() == "keep"
        assert list(original.parent.iterdir()) == [original]


@pytest.mark.asyncio
async def test_copy_directory_to_long_relative_destination(tmp_path: Path) -> None:
    source = tmp_path / "source"
    source.mkdir()
    (source / "keep.txt").write_text("keep")
    name = "/".join(["d" * 220] * 20 + ["copied"])
    async with TemporaryDirectory.prepared(parent=tmp_path / "work") as tmp:
        copied = await tmp.copy(source, name=name)
        assert sys.platform != "win32"
        handle = os.open(tmp.path, os.O_RDONLY | os.O_DIRECTORY)
        try:
            for part in copied.relative_to(tmp.path).parts:
                child = os.open(part, os.O_RDONLY | os.O_DIRECTORY, dir_fd=handle)
                os.close(handle)
                handle = child

            content = os.open("keep.txt", os.O_RDONLY, dir_fd=handle)
            try:
                assert os.read(content, 4) == b"keep"

            finally:
                os.close(content)

        finally:
            os.close(handle)


@pytest.mark.asyncio
async def test_copy_checks_the_opened_source_after_a_rename(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    original_lstat = os.lstat
    original_copy = temporary_module._copy_tree  # noqa: SLF001
    async with TemporaryDirectory.prepared(parent=tmp_path) as tmp:
        await tmp.write("input/original.txt", "original")
        await tmp.write("dest/replacement.txt", "replacement")

        def swapping_lstat(
            path: Path,
            **options: Any,  # noqa: ANN401 - handed over as received
        ) -> os.stat_result:
            described = original_lstat(path, **options)
            if path == tmp.path / "input":  # between describing the source and opening it
                path.rename(tmp.path / "original")
                (tmp.path / "dest").rename(path)

            return described

        def checked_copy(
            source: int, target: int, buffer: bytearray, stop: threading.Event, /, *, shown: str
        ) -> int:
            try:
                child = os.stat("out", dir_fd=source)

            except FileNotFoundError:
                pass

            else:
                target_info = os.fstat(target)
                assert (child.st_dev, child.st_ino) != (target_info.st_dev, target_info.st_ino)

            return original_copy(source, target, buffer, stop, shown=shown)

        monkeypatch.setattr(temporary_module.os, "lstat", swapping_lstat)
        monkeypatch.setattr(temporary_module, "_copy_tree", checked_copy)
        copied = await tmp.copy(tmp.path / "input", name="dest/out")
        monkeypatch.undo()
        assert (copied / "replacement.txt").read_text() == "replacement"
        assert (tmp.path / "original" / "original.txt").read_text() == "original"


@pytest.mark.asyncio
async def test_copy_into_the_source_swapped_in_after_describing_it_is_refused(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    original_lstat = os.lstat
    async with TemporaryDirectory.prepared(parent=tmp_path) as tmp:
        await tmp.write("input/original.txt", "original")
        await tmp.write("dest/replacement.txt", "replacement")

        def swapping_lstat(
            path: Path,
            **options: Any,  # noqa: ANN401 - handed over as received
        ) -> os.stat_result:
            described = original_lstat(path, **options)
            if path == tmp.path / "input":  # between describing the source and opening it
                path.rename(tmp.path / "original")
                (tmp.path / "dest").rename(path)

            return described

        def endless_copy(
            source: int, target: int, buffer: bytearray, stop: threading.Event, /, *, shown: str
        ) -> int:
            pytest.fail("the copy into its own source started, it would never end")

        monkeypatch.setattr(temporary_module.os, "lstat", swapping_lstat)
        monkeypatch.setattr(temporary_module, "_copy_tree", endless_copy)
        # the destination is inside the source actually opened, found only by its identity
        with pytest.raises(FileException, match="contains the copy destination"):
            await tmp.copy(tmp.path / "input", name="input/out")

        monkeypatch.undo()
        assert sorted(entry.name for entry in (tmp.path / "input").iterdir()) == ["replacement.txt"]


@pytest.mark.asyncio
async def test_cancelled_queued_write_never_starts(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    started = threading.Event()
    release = threading.Event()
    original = temporary_module._write_all  # noqa: SLF001
    written: list[bytes] = []

    def blocked(handle: int, content: bytes | memoryview, /) -> None:
        if bytes(content) == b"first":
            started.set()
            if not release.wait(5):
                raise TimeoutError("write was not released")

        original(handle, content)
        written.append(bytes(content))

    monkeypatch.setattr(temporary_module, "_write_all", blocked)
    recorder = Recorder()
    async with ctx.scope("queued", observability=recorder.observability()):
        scope = TemporaryDirectory.prepared(parent=tmp_path)
        tmp = await scope.__aenter__()
        first = asyncio.create_task(tmp.write("first.txt", "first"))
        try:
            assert await asyncio.to_thread(started.wait, 2)
            queued = asyncio.create_task(tmp.write("second.txt", "second"))
            await asyncio.sleep(0)
            queued.cancel()
            with pytest.raises(asyncio.CancelledError):
                await queued

        finally:
            release.set()
            await first

        # serialized after the queued one, which had its turn by then
        await tmp.write("third.txt", "third")
        assert not (tmp.path / "second.txt").exists()
        await scope.__aexit__(None, None, None)

    assert written == [b"first", b"third"]
    assert len(recorder.metrics("temporary_directory.write.duration")) == 2  # never started
    assert all(
        record.name != "temporary_directory.abandoned_operation_failed"
        for record in recorder.events
    )
    assert list(tmp_path.iterdir()) == []


class SlowCopy(NamedTuple):
    source: Path
    steps: int  # of a whole copy
    taken: list[int]  # steps actually taken, appended from the copying thread
    started: threading.Event


def slowed_copy(
    kind: Literal["read", "kernel", "tree", "empty-tree"],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    steps: int = 40,
    delay: float = 0.05,
) -> SlowCopy:
    # a copy of the given number of chunks (a file read and written, or copied by the
    # kernel) or files (a tree, or one of empty files, which no chunk stops), each
    # step slowed down
    taken: list[int] = []
    started = threading.Event()

    def step() -> None:
        taken.append(len(taken))
        started.set()
        time.sleep(delay)

    source = tmp_path / "source"
    chunk = temporary_module._COPY_CHUNK  # noqa: SLF001
    match kind:
        case "read":
            source.write_bytes(b"x" * chunk * steps)
            original_write = temporary_module._write_all  # noqa: SLF001

            def slow_write(handle: int, content: bytes | memoryview, /) -> None:
                step()
                original_write(handle, content)

            monkeypatch.setattr(temporary_module, "_COPY_FILE_RANGE", None)
            monkeypatch.setattr(temporary_module, "_write_all", slow_write)

        case "kernel":
            source.write_bytes(b"x" * chunk * steps)

            def slow_range(source_handle: int, target: int, count: int, /) -> int:
                content = os.read(source_handle, count)
                if content:
                    step()

                return os.write(target, content) if content else 0

            monkeypatch.setattr(temporary_module, "_COPY_FILE_RANGE", slow_range)

        case "tree" | "empty-tree":
            (source / "nested").mkdir(parents=True)
            for index in range(steps):
                (source / ("nested" if index % 2 else "") / f"{index}.txt").write_text(
                    "x" if kind == "tree" else ""
                )

            original_file = temporary_module._copy_file  # noqa: SLF001

            def slow_file(
                *arguments: Any,  # noqa: ANN401 - handed over as received
                **options: Any,  # noqa: ANN401 - handed over as received
            ) -> None:
                step()
                original_file(*arguments, **options)

            monkeypatch.setattr(temporary_module, "_copy_file", slow_file)

    return SlowCopy(source, steps, taken, started)


@pytest.mark.parametrize("kind", ["read", "kernel", "tree", "empty-tree"])
@pytest.mark.asyncio
async def test_running_copy_abandoned_by_its_caller_stops_and_rolls_back(
    kind: Literal["read", "kernel", "tree", "empty-tree"],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    copy = slowed_copy(kind, tmp_path, monkeypatch)
    recorder = Recorder()
    async with ctx.scope("abandoning", observability=recorder.observability()):
        async with TemporaryDirectory.prepared(parent=tmp_path / "work") as tmp:
            copying = asyncio.create_task(tmp.copy(copy.source, name="a/b/copy"))
            assert await asyncio.to_thread(copy.started.wait, 2)
            assert (tmp.path / "a" / "b" / "copy").exists()
            copying.cancel()
            with pytest.raises(asyncio.CancelledError):
                await copying

            started = time.monotonic()
            # serialized after the stopped copy, which is done by then
            await tmp.write("after.txt", "x")
            assert time.monotonic() - started < 1  # the whole copy takes 2 seconds
            assert len(copy.taken) < copy.steps
            # the copy and the folders made for it are rolled back
            assert [entry.name for entry in tmp.path.iterdir()] == ["after.txt"]

    assert all(
        record.name != "temporary_directory.abandoned_operation_failed"
        for record in recorder.events
    )
    # a stop is no failure - no duration recorded, as for a stop while queued
    assert recorder.metrics("temporary_directory.copy.duration") == []
    assert recorder.metrics("temporary_directory.copied_entries") == []
    assert list((tmp_path / "work").iterdir()) == []


@pytest.mark.parametrize("kind", ["read", "tree", "empty-tree"])
@pytest.mark.asyncio
async def test_exit_is_not_held_by_an_abandoned_copy(
    kind: Literal["read", "tree", "empty-tree"],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    copy = slowed_copy(kind, tmp_path, monkeypatch)
    scope = TemporaryDirectory.prepared(parent=tmp_path / "work")
    tmp = await scope.__aenter__()
    copying = asyncio.create_task(tmp.copy(copy.source))
    assert await asyncio.to_thread(copy.started.wait, 2)
    copying.cancel()
    with pytest.raises(asyncio.CancelledError):
        await copying

    started = time.monotonic()
    await scope.__aexit__(None, None, None)
    assert time.monotonic() - started < 1  # the whole copy takes 2 seconds
    assert len(copy.taken) < copy.steps
    assert list((tmp_path / "work").iterdir()) == []


@pytest.mark.asyncio
async def test_exit_stops_work_still_running_and_queued(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    copy = slowed_copy("read", tmp_path, monkeypatch)
    recorder = Recorder()
    async with ctx.scope("exiting", observability=recorder.observability()):
        scope = TemporaryDirectory.prepared(parent=tmp_path / "work")
        tmp = await scope.__aenter__()
        # not awaited by the body, which ends with an exception
        copying = asyncio.create_task(tmp.copy(copy.source))
        assert await asyncio.to_thread(copy.started.wait, 2)
        queued = asyncio.create_task(tmp.write("queued.txt", "x"))
        await asyncio.sleep(0)
        started = time.monotonic()
        await scope.__aexit__(RuntimeError, RuntimeError(), None)
        assert time.monotonic() - started < 1  # the whole copy takes 2 seconds

        for operation in (copying, queued):
            with pytest.raises(FileException, match="closed before the operation finished"):
                await operation

    assert len(copy.taken) < copy.steps
    assert all(
        record.name != "temporary_directory.abandoned_operation_failed"
        for record in recorder.events
    )
    assert list((tmp_path / "work").iterdir()) == []


@pytest.mark.asyncio
async def test_retried_timed_out_writes_do_not_pile_up(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    release = threading.Event()
    original = temporary_module._write_all  # noqa: SLF001
    written: list[bytes] = []

    def blocked(handle: int, content: bytes | memoryview, /) -> None:
        if not release.wait(5):
            raise TimeoutError("write was not released")

        original(handle, content)
        written.append(bytes(content))

    monkeypatch.setattr(temporary_module, "_write_all", blocked)
    async with TemporaryDirectory.prepared(parent=tmp_path / "work") as tmp:
        for attempt in range(4):
            with pytest.raises(TimeoutError):
                async with asyncio.timeout(0.02):
                    await tmp.write(f"attempt-{attempt}.txt", f"attempt-{attempt}")

        release.set()
        await tmp.write("drain.txt", "drain")  # serialized after every attempt
        assert sorted(entry.name for entry in tmp.path.iterdir()) == [
            "attempt-0.txt",
            "drain.txt",
        ]

    # only the attempt running when it timed out completed, none queued started
    assert written == [b"attempt-0", b"drain"]


@pytest.mark.asyncio
async def test_operation_finished_as_its_caller_is_cancelled_keeps_its_output(
    tmp_path: Path,
) -> None:
    source = tmp_path / "source"
    (source / "nested").mkdir(parents=True)
    (source / "nested" / "file.txt").write_text("x")
    recorder = Recorder()
    async with ctx.scope("finished", observability=recorder.observability()):
        async with TemporaryDirectory.prepared(parent=tmp_path / "work") as tmp:
            known = asyncio.all_tasks()
            copying = asyncio.create_task(tmp.copy(source))
            await asyncio.sleep(0)
            (operation,) = asyncio.all_tasks() - known - {copying}
            # runs right after the caller was woken with the result, before it resumes
            operation.add_done_callback(lambda _: copying.cancel())
            with pytest.raises(asyncio.CancelledError):
                await copying

            assert (tmp.path / "source" / "nested" / "file.txt").read_text() == "x"

    (finished,) = recorder.metrics("temporary_directory.copy.duration")
    assert finished.attributes == {}


@pytest.mark.parametrize("levels_up", [2, 1, 0])
@pytest.mark.asyncio
async def test_copying_a_directory_containing_the_temporary_one_is_refused(
    levels_up: int,
    tmp_path: Path,
) -> None:
    async with TemporaryDirectory.prepared(parent=tmp_path / "work") as tmp:
        source = tmp.path.parents[levels_up - 1] if levels_up else tmp.path
        with pytest.raises(FileException, match="contains the temporary directory"):
            await tmp.copy(source, name="self")

        assert list(tmp.path.iterdir()) == []


@pytest.mark.asyncio
async def test_unencodable_text_does_not_leak_into_the_error(tmp_path: Path) -> None:
    async with TemporaryDirectory.prepared(parent=tmp_path) as tmp:
        with pytest.raises(FileException) as raised:
            await tmp.write("a.txt", "secret\udc80")

        assert "secret" not in str(raised.value)
        assert raised.value.__cause__ is None
        assert raised.value.__context__ is None


@pytest.mark.asyncio
async def test_path_cannot_be_replaced_through_updating(tmp_path: Path) -> None:
    async with TemporaryDirectory.prepared(parent=tmp_path / "work") as tmp:
        with pytest.raises(TypeError, match="Unexpected attribute 'path'"):
            tmp.updating(path=tmp_path)

        assert (await tmp.write("a.txt", "x")).parent == tmp.path


@pytest.mark.parametrize("source", ["/", "."])
@pytest.mark.asyncio
async def test_copy_source_without_a_name_needs_an_explicit_one(
    source: str,
    tmp_path: Path,
) -> None:
    # the empty name derived from it is refused before the source is looked at
    async with TemporaryDirectory.prepared(parent=tmp_path / "work") as tmp:
        with pytest.raises(FileException, match="no empty or dot-only component"):
            await tmp.copy(source)

        assert list(tmp.path.iterdir()) == []


@pytest.mark.asyncio
async def test_copy_of_the_file_system_root_is_refused_as_containing_it(tmp_path: Path) -> None:
    async with TemporaryDirectory.prepared(parent=tmp_path / "work") as tmp:
        with pytest.raises(FileException, match="contains the temporary directory"):
            await tmp.copy("/", name="copy")

        assert list(tmp.path.iterdir()) == []


@pytest.mark.asyncio
async def test_copy_of_the_working_directory_under_an_explicit_name(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = tmp_path / "source"
    source.mkdir()
    (source / "a.txt").write_text("a")
    monkeypatch.chdir(source)
    async with TemporaryDirectory.prepared(parent=tmp_path / "work") as tmp:
        copied = await tmp.copy(".", name="copy")
        assert copied == tmp.path / "copy"
        assert (copied / "a.txt").read_text() == "a"

    monkeypatch.chdir(tmp_path)
    async with TemporaryDirectory.prepared() as tmp:
        with pytest.raises(FileException, match="contains the temporary directory"):
            await tmp.copy(".", name="copy")


def test_state_requires_its_operations(tmp_path: Path) -> None:
    with pytest.raises(TypeError):
        TemporaryDirectory(tmp_path)  # ty: ignore[missing-argument]


@pytest.mark.asyncio
async def test_link_error_names_the_whole_folder_path(tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    async with TemporaryDirectory.prepared(parent=tmp_path / "work") as tmp:
        (tmp.path / "a").mkdir()
        (tmp.path / "a" / "b").symlink_to(outside)
        with pytest.raises(FileException, match="a/b"):
            await tmp.write("a/b/c.txt", "x")


@pytest.mark.asyncio
async def test_abandoned_operation_finishing_after_its_scope_ended_is_harmless(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = tmp_path / "source.txt"
    source.write_text("x")
    started = threading.Event()
    release = threading.Event()
    original = temporary_module._copy_contents  # noqa: SLF001

    def blocked(
        *arguments: Any,  # noqa: ANN401 - handed over as received
    ) -> None:
        started.set()
        release.wait(2)
        original(*arguments)

    monkeypatch.setattr(temporary_module, "_copy_contents", blocked)
    recorder = Recorder()
    scope = TemporaryDirectory.prepared(parent=tmp_path / "work")
    tmp = await scope.__aenter__()
    async with ctx.scope("inner", observability=recorder.observability()):
        copying = asyncio.create_task(tmp.copy(source))
        await asyncio.to_thread(started.wait, 1)
        copying.cancel()
        with pytest.raises(asyncio.CancelledError):
            await copying

    exiting = asyncio.create_task(scope.__aexit__(None, None, None))
    await asyncio.sleep(0.05)
    release.set()
    await exiting
    assert list((tmp_path / "work").iterdir()) == []


def blocked_failing_copy(
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[threading.Event, threading.Event]:
    started = threading.Event()
    release = threading.Event()

    def failing(*arguments: object) -> None:
        started.set()
        release.wait(2)
        raise OSError(5, "Input/output error")

    monkeypatch.setattr(temporary_module, "_copy_contents", failing)
    return started, release


@pytest.mark.asyncio
async def test_abandoned_operation_failure_is_recorded(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = tmp_path / "secret-source.txt"
    source.write_text("x")
    started, release = blocked_failing_copy(monkeypatch)
    recorder = Recorder()
    async with ctx.scope("abandoning", observability=recorder.observability()):
        async with TemporaryDirectory.prepared(parent=tmp_path / "work") as tmp:
            copying = asyncio.create_task(tmp.copy(source))
            assert await asyncio.to_thread(started.wait, 1)
            copying.cancel()
            with pytest.raises(asyncio.CancelledError):
                await copying

            release.set()

    (failed,) = [
        record
        for record in recorder.events
        if record.name == "temporary_directory.abandoned_operation_failed"
    ]
    assert failed.level is ObservabilityLevel.WARNING
    assert failed.attributes == {"error.type": "OSError"}
    assert "secret" not in repr(recorder.records)
    assert list((tmp_path / "work").iterdir()) == []


@pytest.mark.asyncio
async def test_awaited_operation_failure_is_not_recorded_as_abandoned(tmp_path: Path) -> None:
    recorder = Recorder()
    async with ctx.scope("awaiting", observability=recorder.observability()):
        async with TemporaryDirectory.prepared(parent=tmp_path / "work") as tmp:
            with pytest.raises(FileException):
                await tmp.copy(tmp_path / "missing")

    assert all(
        record.name != "temporary_directory.abandoned_operation_failed"
        for record in recorder.events
    )


@pytest.mark.asyncio
async def test_abandoned_operation_failing_after_its_scope_ended_is_reported(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    source = tmp_path / "source.txt"
    source.write_text("x")
    started, release = blocked_failing_copy(monkeypatch)
    loop_errors: list[dict[str, Any]] = []
    asyncio.get_running_loop().set_exception_handler(lambda _, context: loop_errors.append(context))
    scope = TemporaryDirectory.prepared(parent=tmp_path / "work")
    tmp = await scope.__aenter__()
    async with ctx.scope("inner", observability=Recorder().observability()):
        copying = asyncio.create_task(tmp.copy(source))
        assert await asyncio.to_thread(started.wait, 1)
        copying.cancel()
        with pytest.raises(asyncio.CancelledError):
            await copying

    exiting = asyncio.create_task(scope.__aexit__(None, None, None))
    await asyncio.sleep(0.05)
    with caplog.at_level(logging.WARNING):
        release.set()
        await exiting

    assert loop_errors == []
    # entered outside of any scope - logged, the scope of its caller is gone
    assert "Abandoned temporary directory operation failed (OSError)" in caplog.text
    assert list((tmp_path / "work").iterdir()) == []


@pytest.mark.asyncio
async def test_write_duration_is_recorded(tmp_path: Path) -> None:
    recorder = Recorder()
    async with ctx.scope("writing", observability=recorder.observability()):
        async with TemporaryDirectory.prepared(parent=tmp_path / "work") as tmp:
            await tmp.write("a.txt", "x")
            with pytest.raises(FileException):
                await tmp.write("a.txt", "x")

    ok, failed = recorder.metrics("temporary_directory.write.duration")
    assert (ok.unit, ok.kind, dict(ok.attributes)) == ("s", "histogram", {})
    assert failed.attributes == {"error.type": "FileExistsError"}


def removal_failures(recorder: Recorder) -> list[Record]:
    return [
        record for record in recorder.events if record.name == "temporary_directory.removal_failed"
    ]


@pytest.mark.parametrize("replacement", ["directory", "link"])
@pytest.mark.asyncio
async def test_directory_replaced_under_its_name_is_left_alone(
    replacement: str,
    tmp_path: Path,
) -> None:
    source = tmp_path / "source.txt"
    source.write_text("copied")
    victim = tmp_path / "victim"
    victim.mkdir()
    (victim / "keep.txt").write_text("victim")
    moved = tmp_path / "moved"
    recorder = Recorder()
    async with ctx.scope("replaced", observability=recorder.observability()):
        async with TemporaryDirectory.prepared(parent=tmp_path / "work") as tmp:
            tmp.path.rename(moved)
            if replacement == "directory":
                victim.rename(tmp.path)

            else:
                tmp.path.symlink_to(victim)

            await tmp.write("written.txt", "ours")
            await tmp.copy(source)
            # both landed in the directory itself, wherever it is now
            assert sorted(entry.name for entry in moved.iterdir()) == ["source.txt", "written.txt"]

    kept = tmp.path if replacement == "directory" else victim
    assert [entry.name for entry in kept.iterdir()] == ["keep.txt"]
    assert (kept / "keep.txt").read_text() == "victim"
    assert list(moved.iterdir()) == []  # its own contents are removed all the same
    (failed,) = removal_failures(recorder)
    assert failed.attributes == {"path": str(tmp.path), "error.type": "FileException"}


@pytest.mark.asyncio
async def test_directory_removed_by_the_body_is_not_a_failure(tmp_path: Path) -> None:
    recorder = Recorder()
    async with ctx.scope("removed", observability=recorder.observability()):
        async with TemporaryDirectory.prepared(parent=tmp_path) as tmp:
            await tmp.write("a/b.txt", "x")
            shutil.rmtree(tmp.path)

    assert removal_failures(recorder) == []
    assert [record.name for record in recorder.events].count("temporary_directory.removed") == 1


@pytest.mark.asyncio
async def test_removed_from_a_parent_which_cannot_be_listed(tmp_path: Path) -> None:
    parent = tmp_path / "parent"
    parent.mkdir()
    parent.chmod(0o300)  # writable and searchable only - all that removal needs
    try:
        async with TemporaryDirectory.prepared(parent=parent) as tmp:
            await tmp.write("nested/a.txt", "x")

        left = tmp.path.exists()

    finally:
        parent.chmod(0o700)

    assert not left
    assert list(parent.iterdir()) == []


@pytest.mark.asyncio
async def test_removed_after_the_body_dropped_its_own_permissions(tmp_path: Path) -> None:
    async with TemporaryDirectory.prepared(parent=tmp_path) as tmp:
        await tmp.write("nested/a.txt", "x")
        tmp.path.chmod(0o000)

    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("mode", [0o100, 0o711])
@pytest.mark.asyncio
async def test_copy_needs_only_search_permission_on_the_source_parent(
    mode: int,
    tmp_path: Path,
) -> None:
    parent = tmp_path / "sources"
    (parent / "tree").mkdir(parents=True)
    (parent / "tree" / "inner.txt").write_text("inner")
    (parent / "file.txt").write_text("file")
    (parent / "link.txt").symlink_to(parent / "file.txt")
    parent.chmod(mode)
    try:
        async with TemporaryDirectory.prepared(parent=tmp_path / "work") as tmp:
            assert (await tmp.copy(parent / "file.txt")).read_text() == "file"
            assert ((await tmp.copy(parent / "tree")) / "inner.txt").read_text() == "inner"
            with pytest.raises(FileException, match="Symbolic link"):
                await tmp.copy(parent / "link.txt")

    finally:
        parent.chmod(0o700)


def test_loop_teardown_waits_for_running_work_before_removal(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = tmp_path / "source.txt"
    source.write_text("x")
    started = threading.Event()
    steps: list[str] = []
    original_copy = temporary_module._copy_contents  # noqa: SLF001
    original_remove = temporary_module._remove_contents  # noqa: SLF001

    def slow_copy(
        *arguments: Any,  # noqa: ANN401 - handed over as received
    ) -> None:
        started.set()
        time.sleep(0.3)
        try:
            original_copy(*arguments)  # stopped after its first chunk

        finally:
            steps.append("copy ended")

    def recorded_remove(handle: int, /) -> None:
        steps.append("removing")
        original_remove(handle)

    monkeypatch.setattr(temporary_module, "_copy_contents", slow_copy)
    monkeypatch.setattr(temporary_module, "_remove_contents", recorded_remove)
    parent = tmp_path / "work"
    left: list[asyncio.Task[Any]] = []

    async def main() -> None:
        scope = TemporaryDirectory.prepared(parent=parent)
        tmp = await scope.__aenter__()
        left.append(asyncio.create_task(tmp.copy(source)))
        assert await asyncio.to_thread(started.wait, 2)
        left.append(asyncio.create_task(scope.__aexit__(None, None, None)))
        await asyncio.sleep(0.01)
        # returns, so that the loop teardown cancels every task still running

    asyncio.run(main())
    assert steps == ["copy ended", "removing"]
    assert list(parent.iterdir()) == []


def test_loop_teardown_during_creation_leaves_nothing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    creating = threading.Event()

    def slow_mkdtemp(*, prefix: str, **options: Path) -> str:
        creating.set()
        time.sleep(0.2)  # creates only after the teardown cancelled the waiter
        return tempfile.mkdtemp(prefix=prefix, dir=options["dir"])

    monkeypatch.setattr(temporary_module, "mkdtemp", slow_mkdtemp)
    entering: list[asyncio.Task[TemporaryDirectory]] = []

    async def main() -> None:
        scope = TemporaryDirectory.prepared(parent=tmp_path)
        entering.append(asyncio.create_task(scope.__aenter__()))
        assert await asyncio.to_thread(creating.wait, 2)

    asyncio.run(main())
    assert entering[0].cancelled()
    assert list(tmp_path.iterdir()) == []


@pytest.mark.asyncio
async def test_operation_cancelled_before_it_starts_leaves_nothing_unawaited(
    tmp_path: Path,
) -> None:
    gc.collect()  # what earlier tests left behind warns outside of the recording
    async with TemporaryDirectory.prepared(parent=tmp_path) as tmp:
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            known = asyncio.all_tasks()
            writing = asyncio.create_task(tmp.write("a.txt", "x"))
            await asyncio.sleep(0)  # the operation is scheduled, not started yet
            (operation,) = asyncio.all_tasks() - known - {writing}
            operation.cancel()
            with pytest.raises(asyncio.CancelledError):
                await writing

            del writing, operation
            await asyncio.sleep(0.01)
            gc.collect()

        assert [str(warning.message) for warning in caught] == []
        assert not (tmp.path / "a.txt").exists()


@pytest.mark.asyncio
async def test_removal_that_cannot_start_is_recorded_and_releases_the_directory(
    tmp_path: Path,
) -> None:
    executor = ThreadPoolExecutor(max_workers=1)
    asyncio.get_running_loop().set_default_executor(executor)
    recorder = Recorder()
    async with ctx.scope("shutdown", observability=recorder.observability()):
        scope = TemporaryDirectory.prepared(parent=tmp_path)
        tmp = await scope.__aenter__()
        opened = len(os.listdir("/dev/fd"))
        executor.shutdown()
        await scope.__aexit__(None, None, None)  # never raised
        assert len(os.listdir("/dev/fd")) == opened - 1

    (failed,) = removal_failures(recorder)
    assert failed.attributes == {"path": str(tmp.path), "error.type": "RuntimeError"}
    assert tmp.path.exists()


@pytest.mark.asyncio
async def test_scope_releases_its_directory_handle(tmp_path: Path) -> None:
    opened = len(os.listdir("/dev/fd"))
    async with TemporaryDirectory.prepared(parent=tmp_path) as tmp:
        assert len(os.listdir("/dev/fd")) == opened + 1  # the directory itself
        await tmp.write("a.txt", "x")

    assert len(os.listdir("/dev/fd")) == opened
    with pytest.raises(FileException):
        await TemporaryDirectory.prepared({"../bad": "x"}, parent=tmp_path).__aenter__()

    assert len(os.listdir("/dev/fd")) == opened
    assert list(tmp_path.iterdir()) == []


def kernel_copy(
    behavior: Literal["nothing", "refused", "broken"],
) -> Callable[[int, int, int], int]:
    def copy_file_range(source: int, target: int, count: int, /) -> int:
        match behavior:
            case "nothing":  # a file reporting no size, as in procfs
                return 0

            case "refused":  # a sandbox refusing the call
                raise PermissionError(errno.EPERM, "Operation not permitted")

            case "broken":  # breaks off after the first bytes
                if os.lseek(target, 0, os.SEEK_CUR):
                    raise OSError(errno.EIO, "Input/output error")

                return os.write(target, os.read(source, 3))

    return copy_file_range


@pytest.mark.parametrize("behavior", ["nothing", "refused"])
@pytest.mark.asyncio
async def test_copy_reads_the_file_when_the_kernel_copy_does_not_start(
    behavior: Literal["nothing", "refused"],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(temporary_module, "_COPY_FILE_RANGE", kernel_copy(behavior))
    source = tmp_path / "source.bin"
    source.write_bytes(b"payload")
    async with TemporaryDirectory.prepared(parent=tmp_path / "work") as tmp:
        assert (await tmp.copy(source)).read_bytes() == b"payload"


@pytest.mark.asyncio
async def test_copy_fails_when_the_kernel_copy_breaks_off(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(temporary_module, "_COPY_FILE_RANGE", kernel_copy("broken"))
    source = tmp_path / "source.bin"
    source.write_bytes(b"payload")
    async with TemporaryDirectory.prepared(parent=tmp_path / "work") as tmp:
        with pytest.raises(FileException, match="Failed to copy") as raised:
            await tmp.copy(source)

        assert isinstance(raised.value.__cause__, OSError)
        assert raised.value.__cause__.errno == errno.EIO
        assert list(tmp.path.iterdir()) == []


@pytest.mark.asyncio
async def test_unencodable_name_is_reported_as_an_invalid_name(tmp_path: Path) -> None:
    async with TemporaryDirectory.prepared(parent=tmp_path) as tmp:
        with pytest.raises(FileException, match="Invalid temporary directory entry name"):
            await tmp.write("\ud800.txt", "ok")


@pytest.mark.parametrize("operation", ["write", "copy-existing", "copy-missing", "copy-link"])
@pytest.mark.asyncio
async def test_error_messages_quote_names_and_sources(
    operation: Literal["write", "copy-existing", "copy-missing", "copy-link"],
    tmp_path: Path,
) -> None:
    tree = tmp_path / "tree"
    tree.mkdir()
    (tree / "forged\nlink").symlink_to(tmp_path)
    async with TemporaryDirectory.prepared(parent=tmp_path / "work") as tmp:
        written = await tmp.write("forged\nname.txt", "x")
        with pytest.raises(FileException) as raised:
            match operation:
                case "write":
                    await tmp.write("forged\nname.txt", "x")

                case "copy-existing":  # its own name exists already
                    await tmp.copy(written)

                case "copy-missing":
                    await tmp.copy(tmp_path / "missing\nsource")

                case "copy-link":
                    await tmp.copy(tree)

    assert "\n" not in str(raised.value)
    assert "\\n" in str(raised.value)


@pytest.mark.asyncio
async def test_folder_created_before_descriptors_run_out_is_rolled_back(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    real_mkdir = os.mkdir
    created = threading.Event()

    def in_worker() -> bool:
        return threading.current_thread() is not threading.main_thread()

    def mkdir(path: str, mode: int = 0o777, *, dir_fd: int | None = None) -> None:
        real_mkdir(path, mode, dir_fd=dir_fd)
        if in_worker():
            created.set()

    def exhausted[**Args](real: Callable[Args, int]) -> Callable[Args, int]:
        def call(*arguments: Args.args, **options: Args.kwargs) -> int:
            if created.is_set() and in_worker():
                raise OSError(errno.EMFILE, "Too many open files")

            return real(*arguments, **options)

        return call

    async with TemporaryDirectory.prepared(parent=tmp_path) as tmp:
        monkeypatch.setattr(os, "mkdir", mkdir)
        monkeypatch.setattr(os, "open", exhausted(os.open))
        monkeypatch.setattr(os, "dup", exhausted(os.dup))
        with pytest.raises(FileException):
            await tmp.write("nested/deep/f.txt", "x")

        monkeypatch.undo()
        assert list(tmp.path.iterdir()) == []


@pytest.mark.asyncio
async def test_initial_content_is_released_once_entered(tmp_path: Path) -> None:
    class Payload(str):
        pass

    payload = Payload("content")
    released = weakref.ref(payload)
    scope = TemporaryDirectory.prepared({"a.txt": payload}, parent=tmp_path)
    del payload
    async with scope as tmp:
        gc.collect()
        assert released() is None
        assert (tmp.path / "a.txt").read_text() == "content"


@pytest.mark.parametrize("kind", ["write", "file-copy", "directory-copy"])
@pytest.mark.asyncio
async def test_rollback_keeps_a_folder_something_else_wrote_into(
    kind: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    folder: list[Path] = []

    def failing(handle: int, content: bytes | memoryview, /) -> None:
        # another tool writes through the path while the call is failing
        (folder[0] / "shared" / "foreign.txt").write_text("foreign")
        raise OSError(errno.ENOSPC, "No space left on device")

    def failing_copy(source: int, target: int, buffer: bytearray, stop: threading.Event, /) -> None:
        failing(target, b"")

    monkeypatch.setattr(temporary_module, "_write_all", failing)
    monkeypatch.setattr(temporary_module, "_copy_contents", failing_copy)
    source = tmp_path / "source"
    if kind == "directory-copy":
        (source / "inner").mkdir(parents=True)
        (source / "inner" / "file.txt").write_text("x")

    else:
        source.write_text("x")

    async with TemporaryDirectory.prepared(parent=tmp_path / "work") as tmp:
        folder.append(tmp.path)
        with pytest.raises(FileException):
            if kind == "write":
                await tmp.write("shared/deep/file.txt", "x")

            else:
                await tmp.copy(source, name="shared/deep/copy")

        assert (tmp.path / "shared" / "foreign.txt").read_text() == "foreign"
        assert [entry.name for entry in (tmp.path / "shared").iterdir()] == ["foreign.txt"]


@pytest.mark.asyncio
async def test_removal_of_a_name_deeper_than_the_descriptor_limit(tmp_path: Path) -> None:
    name = "/".join(["d"] * (DESCRIPTOR_HEADROOM * 3)) + "/leaf.txt"
    with tight_descriptor_limit():
        recorder = Recorder()
        async with ctx.scope("deep", observability=recorder.observability()):
            async with TemporaryDirectory.prepared(parent=tmp_path) as tmp:
                await tmp.write(name, "x")

    assert removal_failures(recorder) == []
    assert list(tmp_path.iterdir()) == []


@pytest.mark.asyncio
async def test_removal_never_returns_into_a_folder_moved_away(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep.txt").write_text("outside")
    original = temporary_module._listed  # noqa: SLF001
    recorder = Recorder()
    async with ctx.scope("moved", observability=recorder.observability()):
        async with TemporaryDirectory.prepared(parent=tmp_path / "work") as tmp:
            (tmp.path / "a" / "b" / "c").mkdir(parents=True)
            (tmp.path / "a" / "keep.txt").write_text("inside")
            deepest = os.stat(tmp.path / "a" / "b" / "c")

            def moving(handle: int, /, *owned: int) -> Iterator[os.DirEntry[str]]:
                if os.path.samestat(os.fstat(handle), deepest):
                    (tmp.path / "a" / "b").rename(outside / "b")

                return original(handle, *owned)

            monkeypatch.setattr(temporary_module, "_listed", moving)

    (failed,) = removal_failures(recorder)
    assert failed.attributes["error.type"] == "FileException"
    assert (outside / "keep.txt").read_text() == "outside"
    assert (outside / "b").is_dir()


@pytest.mark.parametrize(
    "name",
    ["a/", "a/.", "a//b", "a/./b", "./a", ".", "...", ".. ", "a/... /b"],
)
@pytest.mark.asyncio
async def test_names_with_empty_or_dot_only_components_are_refused(
    name: str,
    tmp_path: Path,
) -> None:
    source = tmp_path / "source.txt"
    source.write_text("x")
    async with TemporaryDirectory.prepared(parent=tmp_path / "work") as tmp:
        with pytest.raises(FileException, match="no empty or dot-only component"):
            await tmp.write(name, "x")

        with pytest.raises(FileException, match="no empty or dot-only component"):
            await tmp.copy(source, name=name)

        with pytest.raises(FileException, match="no empty or dot-only component"):
            tmp.access(name, create=True)

        assert list(tmp.path.iterdir()) == []


@pytest.mark.asyncio
async def test_abandoned_failure_is_reported_in_the_scope_which_entered_the_directory(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = tmp_path / "source.txt"
    source.write_text("x")
    started, release = blocked_failing_copy(monkeypatch)
    outer = Recorder()
    inner = Recorder()
    async with ctx.scope("outer", observability=outer.observability()):
        async with TemporaryDirectory.prepared(parent=tmp_path / "work") as tmp:
            async with ctx.scope("inner", observability=inner.observability()):
                copying = asyncio.create_task(tmp.copy(source))
                assert await asyncio.to_thread(started.wait, 1)
                copying.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await copying

            release.set()

    abandoned = "temporary_directory.abandoned_operation_failed"
    assert [record.name for record in outer.events].count(abandoned) == 1
    assert all(record.name != abandoned for record in inner.events)


@pytest.mark.asyncio
async def test_failure_in_the_iteration_its_caller_is_cancelled_is_reported(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = tmp_path / "source.txt"
    source.write_text("x")
    started, release = blocked_failing_copy(monkeypatch)
    recorder = Recorder()
    async with ctx.scope("same", observability=recorder.observability()):
        async with TemporaryDirectory.prepared(parent=tmp_path / "work") as tmp:
            known = asyncio.all_tasks()
            copying = asyncio.create_task(tmp.copy(source))
            assert await asyncio.to_thread(started.wait, 1)
            (operation,) = asyncio.all_tasks() - known - {copying}
            # runs right after the caller was woken with the failure, before it resumes
            operation.add_done_callback(lambda _: copying.cancel())
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await copying

    abandoned = "temporary_directory.abandoned_operation_failed"
    assert [record.name for record in recorder.events].count(abandoned) == 1


@pytest.mark.asyncio
async def test_failure_of_work_outlasting_its_cancelled_operation_is_retrieved(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = tmp_path / "source.txt"
    source.write_text("x")
    started, release = blocked_failing_copy(monkeypatch)
    loop = asyncio.get_running_loop()
    reported: list[dict[str, Any]] = []
    loop.set_exception_handler(lambda _, context: reported.append(context))
    try:
        async with TemporaryDirectory.prepared(parent=tmp_path / "work") as tmp:
            known = asyncio.all_tasks()
            copying = asyncio.create_task(tmp.copy(source))
            assert await asyncio.to_thread(started.wait, 1)
            (operation,) = asyncio.all_tasks() - known - {copying}
            # the operation itself, as a loop shutting down does - its thread is waited for
            operation.cancel()
            await asyncio.sleep(0.01)
            assert not operation.done()
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await copying

            assert operation.cancelled()

        del copying, operation
        gc.collect()
        # the failure of the thread, dropped with the cancellation, was retrieved
        assert reported == []

    finally:
        loop.set_exception_handler(None)


@pytest.mark.asyncio
async def test_cancellation_pending_before_entering_is_delivered(tmp_path: Path) -> None:
    async def entering() -> None:
        task = asyncio.current_task()
        assert task is not None
        task.cancel()
        async with TemporaryDirectory.prepared(parent=tmp_path):
            pytest.fail("entered despite a pending cancellation")

    with pytest.raises(asyncio.CancelledError):
        await asyncio.create_task(entering())

    assert list(tmp_path.iterdir()) == []


@pytest.mark.asyncio
async def test_cancellation_pending_before_exiting_is_delivered(tmp_path: Path) -> None:
    scope = TemporaryDirectory.prepared(parent=tmp_path)
    await scope.__aenter__()

    async def exiting() -> None:
        task = asyncio.current_task()
        assert task is not None
        task.cancel()
        await scope.__aexit__(None, None, None)

    with pytest.raises(asyncio.CancelledError):
        await asyncio.create_task(exiting())

    assert list(tmp_path.iterdir()) == []


@pytest.mark.asyncio
async def test_timeout_during_creation_is_a_timeout(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def slow_mkdtemp(*, prefix: str, **options: Path) -> str:
        time.sleep(0.2)
        return tempfile.mkdtemp(prefix=prefix, dir=options["dir"])

    monkeypatch.setattr(temporary_module, "mkdtemp", slow_mkdtemp)
    with pytest.raises(TimeoutError):
        async with asyncio.timeout(0.05):
            async with TemporaryDirectory.prepared(parent=tmp_path):
                pytest.fail("entered despite the timeout")

    assert list(tmp_path.iterdir()) == []


@pytest.mark.asyncio
async def test_timeout_during_removal_is_a_timeout_after_it(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    original = temporary_module._remove_contents  # noqa: SLF001

    def slow_remove(handle: int, /) -> None:
        time.sleep(0.2)
        original(handle)

    monkeypatch.setattr(temporary_module, "_remove_contents", slow_remove)
    with pytest.raises(TimeoutError):
        async with asyncio.timeout(0.1):
            async with TemporaryDirectory.prepared(parent=tmp_path) as tmp:
                await tmp.write("a.txt", "x")

    assert list(tmp_path.iterdir()) == []


@pytest.mark.asyncio
async def test_operation_after_the_executor_shut_down_fails_as_a_file_exception(
    tmp_path: Path,
) -> None:
    executor = ThreadPoolExecutor(max_workers=1)
    asyncio.get_running_loop().set_default_executor(executor)
    scope = TemporaryDirectory.prepared(parent=tmp_path)
    tmp = await scope.__aenter__()
    executor.shutdown()
    with pytest.raises(FileException) as raised:
        await tmp.write("a.txt", "x")

    assert isinstance(raised.value.__cause__, RuntimeError)
    await scope.__aexit__(None, None, None)  # its removal cannot start either, never raised
    shutil.rmtree(tmp.path)


@pytest.mark.asyncio
async def test_entering_after_the_executor_shut_down_fails_once(tmp_path: Path) -> None:
    executor = ThreadPoolExecutor(max_workers=1)
    asyncio.get_running_loop().set_default_executor(executor)
    executor.shutdown()
    scope = TemporaryDirectory.prepared(parent=tmp_path)
    with pytest.raises(FileException, match="executor is unavailable") as raised:
        await scope.__aenter__()

    assert isinstance(raised.value.__cause__, RuntimeError)
    with pytest.raises(FileException, match="only once"):
        await scope.__aenter__()

    assert list(tmp_path.iterdir()) == []


@pytest.mark.asyncio
async def test_creation_dropped_by_the_executor_is_a_file_exception(tmp_path: Path) -> None:
    executor = ThreadPoolExecutor(max_workers=1)
    loop = asyncio.get_running_loop()
    loop.set_default_executor(executor)
    release = threading.Event()
    busy = loop.run_in_executor(None, release.wait, 5)
    entering = asyncio.create_task(TemporaryDirectory.prepared(parent=tmp_path).__aenter__())
    await asyncio.sleep(0.01)  # the creation is queued behind the busy worker
    executor.shutdown(wait=False, cancel_futures=True)
    release.set()
    await busy
    with pytest.raises(FileException, match="executor is unavailable") as raised:
        await entering

    assert raised.value.__cause__ is None
    assert list(tmp_path.iterdir()) == []


@pytest.mark.asyncio
async def test_operation_dropped_by_the_executor_is_a_file_exception(tmp_path: Path) -> None:
    executor = ThreadPoolExecutor(max_workers=1)
    loop = asyncio.get_running_loop()
    loop.set_default_executor(executor)
    scope = TemporaryDirectory.prepared(parent=tmp_path)
    tmp = await scope.__aenter__()
    opened = len(os.listdir("/dev/fd"))
    release = threading.Event()
    busy = loop.run_in_executor(None, release.wait, 5)
    writing = asyncio.create_task(tmp.write("a.txt", "x"))
    await asyncio.sleep(0.01)  # the write is queued behind the busy worker
    executor.shutdown(wait=False, cancel_futures=True)
    release.set()
    await busy
    with pytest.raises(FileException, match="executor is unavailable") as raised:
        await writing

    assert raised.value.__cause__ is None
    assert len(os.listdir("/dev/fd")) == opened  # its duplicate handle is released
    assert not (tmp.path / "a.txt").exists()
    await scope.__aexit__(None, None, None)  # its removal cannot start either, never raised
    shutil.rmtree(tmp.path)


class CountingExecutor(ThreadPoolExecutor):
    # a single worker, counting what was handed to it
    def __init__(self) -> None:
        super().__init__(max_workers=1)
        self.submitted: int = 0

    @override
    def submit[**Args, Result](
        self,
        fn: Callable[Args, Result],
        /,
        *args: Args.args,
        **kwargs: Args.kwargs,
    ) -> Future[Result]:
        queued = super().submit(fn, *args, **kwargs)
        self.submitted += 1
        return queued


def holding(started: threading.Event, release: threading.Event) -> bool:
    # occupies the single worker until released, telling once it took the worker
    started.set()
    return release.wait(5)


@pytest.mark.asyncio
async def test_creation_dropped_by_the_executor_while_cancelled_is_a_cancellation(
    tmp_path: Path,
) -> None:
    executor = CountingExecutor()
    loop = asyncio.get_running_loop()
    loop.set_default_executor(executor)
    started = threading.Event()
    release = threading.Event()
    busy = loop.run_in_executor(None, holding, started, release)
    async with asyncio.timeout(5):  # not through a thread - the only worker is the one taken
        while not started.is_set():
            await asyncio.sleep(0)

    entering = asyncio.create_task(TemporaryDirectory.prepared(parent=tmp_path).__aenter__())
    async with asyncio.timeout(5):
        while executor.submitted < 2:  # the creation is queued behind the busy worker
            await asyncio.sleep(0)

    entering.cancel()
    executor.shutdown(wait=False, cancel_futures=True)
    release.set()
    assert await busy
    with pytest.raises(asyncio.CancelledError):
        await entering

    assert list(tmp_path.iterdir()) == []


@pytest.mark.asyncio
async def test_operation_dropped_by_the_executor_while_cancelled_is_a_cancellation(
    tmp_path: Path,
) -> None:
    executor = CountingExecutor()
    loop = asyncio.get_running_loop()
    loop.set_default_executor(executor)
    scope = TemporaryDirectory.prepared(parent=tmp_path)
    tmp = await scope.__aenter__()
    opened = len(os.listdir("/dev/fd"))
    started = threading.Event()
    release = threading.Event()
    busy = loop.run_in_executor(None, holding, started, release)
    async with asyncio.timeout(5):  # not through a thread - the only worker is the one taken
        while not started.is_set():
            await asyncio.sleep(0)

    known = asyncio.all_tasks()
    writing = asyncio.create_task(tmp.write("a.txt", "x"))
    async with asyncio.timeout(5):
        while executor.submitted < 3:  # the write is queued behind the busy worker
            await asyncio.sleep(0)

    (operation,) = asyncio.all_tasks() - known - {writing}
    # the operation itself, as a loop shutting down does - not its caller
    operation.cancel()
    executor.shutdown(wait=False, cancel_futures=True)
    release.set()
    assert await busy
    with pytest.raises(asyncio.CancelledError):
        await writing

    assert operation.cancelled()
    assert len(os.listdir("/dev/fd")) == opened  # its duplicate handle is released
    assert not (tmp.path / "a.txt").exists()
    await scope.__aexit__(None, None, None)  # its removal cannot start either, never raised
    shutil.rmtree(tmp.path)


@pytest.mark.asyncio
async def test_removal_dropped_by_the_executor_is_recorded_and_releases_the_directory(
    tmp_path: Path,
) -> None:
    executor = ThreadPoolExecutor(max_workers=1)
    loop = asyncio.get_running_loop()
    loop.set_default_executor(executor)
    recorder = Recorder()
    async with ctx.scope("dropped", observability=recorder.observability()):
        scope = TemporaryDirectory.prepared(parent=tmp_path)
        tmp = await scope.__aenter__()
        opened = len(os.listdir("/dev/fd"))
        release = threading.Event()
        busy = loop.run_in_executor(None, release.wait, 5)
        exiting = asyncio.create_task(scope.__aexit__(None, None, None))
        await asyncio.sleep(0.01)  # the removal is queued behind the busy worker
        executor.shutdown(wait=False, cancel_futures=True)
        release.set()
        await busy
        await exiting  # never raised
        assert len(os.listdir("/dev/fd")) == opened - 1

    (failed,) = removal_failures(recorder)
    assert failed.attributes == {"path": str(tmp.path), "error.type": "FileException"}
    assert tmp.path.exists()  # left where it is, content included
    shutil.rmtree(tmp.path)


class QueuingFailingExecutor(ThreadPoolExecutor):
    # queues the work, then fails to start a thread for it - as submit does when no
    # thread can be created - leaving the work for a later thread to run
    def __init__(self) -> None:
        super().__init__(max_workers=1)
        self.queued: list[Callable[[], object]] = []

    @override
    def submit[**Args, Result](
        self,
        fn: Callable[Args, Result],
        /,
        *args: Args.args,
        **kwargs: Args.kwargs,
    ) -> Future[Result]:
        self.queued.append(lambda: fn(*args, **kwargs))
        raise RuntimeError("can't start new thread")


def reusing(path: Path) -> int:
    # the lowest free number - the one closed last when nothing opened meanwhile
    return os.open(path, os.O_RDWR | os.O_CREAT, 0o600)


@pytest.mark.asyncio
async def test_operation_reported_never_started_but_run_later_leaves_the_handle_alone(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = tmp_path / "source.txt"
    source.write_text("source")
    duplicated: list[int] = []
    original_dup = os.dup

    def recording_dup(handle: int, /) -> int:
        duplicated.append(original_dup(handle))
        return duplicated[-1]

    scope = TemporaryDirectory.prepared(parent=tmp_path / "parent")
    tmp = await scope.__aenter__()
    executor = QueuingFailingExecutor()
    asyncio.get_running_loop().set_default_executor(executor)
    monkeypatch.setattr(os, "dup", recording_dup)
    with pytest.raises(FileException, match="executor is unavailable"):
        await tmp.copy(source)

    monkeypatch.undo()
    reused = reusing(tmp_path / "reused.txt")
    try:
        assert [reused] == duplicated  # the number the operation was given, closed since
        (late,) = executor.queued
        with pytest.raises(FileException, match="given up"):
            late()

        os.write(reused, b"intact")  # still open, never closed by the late work
        assert (tmp_path / "reused.txt").read_bytes() == b"intact"
        assert list(tmp.path.iterdir()) == []

    finally:
        os.close(reused)

    await scope.__aexit__(None, None, None)  # its removal cannot start either, never raised
    shutil.rmtree(tmp.path)


@pytest.mark.asyncio
async def test_removal_reported_never_started_but_run_later_leaves_the_handle_alone(
    tmp_path: Path,
) -> None:
    loop = asyncio.get_running_loop()
    working = ThreadPoolExecutor(max_workers=1)
    loop.set_default_executor(working)
    scope = TemporaryDirectory.prepared(parent=tmp_path / "parent")
    tmp = await scope.__aenter__()
    await tmp.write("a.txt", "x")
    working.shutdown()
    directory = os.stat(tmp.path)
    held: list[int] = []
    for entry in os.listdir("/dev/fd"):
        try:
            if os.path.samestat(os.fstat(int(entry)), directory):
                held.append(int(entry))

        except OSError:
            pass  # the descriptor of the listing itself, closed already

    executor = QueuingFailingExecutor()
    loop.set_default_executor(executor)
    await scope.__aexit__(None, None, None)  # never raised
    reused = reusing(tmp_path / "reused.txt")
    try:
        assert [reused] == held  # the number the removal was given, closed since
        (late,) = executor.queued
        with pytest.raises(FileException, match="given up"):
            late()

        os.write(reused, b"intact")  # still open, never closed by the late work
        assert (tmp_path / "reused.txt").read_bytes() == b"intact"
        assert permissions(tmp_path / "reused.txt") == 0o600
        assert (tmp.path / "a.txt").read_text() == "x"  # nothing removed by the late work

    finally:
        os.close(reused)

    shutil.rmtree(tmp.path)


@pytest.mark.asyncio
async def test_operation_fails_when_the_directory_handle_cannot_be_duplicated(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def exhausted(handle: int, /) -> int:
        raise OSError(errno.EMFILE, "Too many open files")

    async with TemporaryDirectory.prepared(parent=tmp_path) as tmp:
        monkeypatch.setattr(os, "dup", exhausted)
        with pytest.raises(FileException, match="Failed to start") as raised:
            await tmp.write("a.txt", "x")

        monkeypatch.undo()
        assert isinstance(raised.value.__cause__, OSError)
        assert raised.value.__cause__.errno == errno.EMFILE
        assert list(tmp.path.iterdir()) == []


@pytest.mark.parametrize("operation", ["write", "copy"])
@pytest.mark.asyncio
async def test_file_whose_closing_fails_is_removed(
    operation: Literal["write", "copy"],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # a network file system or a full disk may report a failed write only on close
    source = tmp_path / "source.txt"
    source.write_text("x")
    real_open = os.open
    real_close = os.close
    created: set[int] = set()

    def opening(path: str, flags: int, mode: int = 0o777, *, dir_fd: int | None = None) -> int:
        handle = real_open(path, flags, mode, dir_fd=dir_fd)
        if flags & os.O_CREAT:
            created.add(handle)

        return handle

    def closing(handle: int, /) -> None:
        real_close(handle)
        if handle in created:
            created.discard(handle)
            raise OSError(errno.EIO, "Input/output error")

    async with TemporaryDirectory.prepared(parent=tmp_path / "work") as tmp:
        monkeypatch.setattr(os, "open", opening)
        monkeypatch.setattr(os, "close", closing)
        with pytest.raises(FileException) as raised:
            match operation:
                case "write":
                    await tmp.write("a/f.txt", "x")

                case "copy":
                    await tmp.copy(source, name="a/f.txt")

        monkeypatch.undo()
        assert isinstance(raised.value.__cause__, OSError)
        assert raised.value.__cause__.errno == errno.EIO
        assert list(tmp.path.iterdir()) == []


@pytest.mark.parametrize("code", [errno.ENOSPC, errno.EDQUOT])
@pytest.mark.asyncio
async def test_copy_out_of_space_in_the_kernel_copy_is_not_retried(
    code: int,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def copy_file_range(source: int, target: int, count: int, /) -> int:
        raise OSError(code, os.strerror(code))

    monkeypatch.setattr(temporary_module, "_COPY_FILE_RANGE", copy_file_range)
    source = tmp_path / "source.bin"
    source.write_bytes(b"payload")
    async with TemporaryDirectory.prepared(parent=tmp_path / "work") as tmp:
        # read and written instead, the copy would succeed
        with pytest.raises(FileException, match="Failed to copy") as raised:
            await tmp.copy(source)

        assert isinstance(raised.value.__cause__, OSError)
        assert raised.value.__cause__.errno == code
        assert list(tmp.path.iterdir()) == []


class NameOnly(NamedTuple):
    name: str


@pytest.mark.asyncio
async def test_removal_classifies_entries_through_the_folder_it_holds(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A listing on a file system reporting no entry types looks the type up through
    # the descriptor it was read from, which the walk closes as it descends - the
    # removal uses the names alone.
    real_scandir = os.scandir

    @contextmanager
    def names_only(handle: int) -> Generator[Iterator[NameOnly]]:
        with real_scandir(handle) as entries:
            yield iter([NameOnly(entry.name) for entry in entries])

    recorder = Recorder()
    async with ctx.scope("classifying", observability=recorder.observability()):
        async with TemporaryDirectory.prepared(parent=tmp_path) as tmp:
            for name in ("a/b/c.txt", "a/d.txt", "a/e/f/g.txt", "h.txt"):
                await tmp.write(name, "x")

            monkeypatch.setattr(os, "scandir", names_only)

    monkeypatch.undo()
    assert removal_failures(recorder) == []
    assert list(tmp_path.iterdir()) == []


@pytest.mark.asyncio
async def test_parent_refused_by_the_platform_is_named(tmp_path: Path) -> None:
    with pytest.raises(FileException, match="parent"):
        async with TemporaryDirectory.prepared(parent=tmp_path / "x\0y"):
            pass

    assert list(tmp_path.iterdir()) == []


def open_descriptors() -> int:
    return len(os.listdir("/dev/fd"))


def descriptor_is_open(file_handle: int) -> bool:
    try:
        os.fstat(file_handle)

    except OSError:
        return False

    return True


def entered_state(scope: object) -> temporary_module._Entered:
    state = scope._state  # ty: ignore[missing-attribute]  # noqa: SLF001
    assert isinstance(state, temporary_module._Entered)  # noqa: SLF001
    return state


class BlockedOpen(NamedTuple):
    opened: threading.Event
    release: threading.Event
    handles: list[int]


def blocked_open(monkeypatch: pytest.MonkeyPatch) -> BlockedOpen:
    # holds the thread of the opening once the file is open, past any cancellation
    blocked = BlockedOpen(threading.Event(), threading.Event(), [])
    original = temporary_module.open_file

    def opening(
        directory_handle: int,
        parts: tuple[str, ...],
        /,
        **keywords: Any,  # noqa: ANN401 - handed over as received
    ) -> int:
        file_handle: int = original(directory_handle, parts, **keywords)
        blocked.handles.append(file_handle)
        blocked.opened.set()
        if not blocked.release.wait(5):
            raise TimeoutError("opening was not released")

        return file_handle

    monkeypatch.setattr(temporary_module, "open_file", opening)
    return blocked


async def settled_descriptors(expected: int) -> None:
    async with asyncio.timeout(2):
        while open_descriptors() != expected:
            await asyncio.sleep(0.01)


@pytest.mark.asyncio
async def test_access_creates_reads_and_writes_a_file_by_name(tmp_path: Path) -> None:
    async with TemporaryDirectory.prepared(parent=tmp_path) as tmp:
        access = tmp.access("data.bin", create=True)
        assert access.path == tmp.path / "data.bin"
        async with access as file:
            assert file.path == tmp.path / "data.bin"
            assert await file.read() == b""
            await file.write(b"0123456789")
            assert await file.read() == b"0123456789"
            assert await file.read(start=3) == b"3456789"
            assert await file.read(length=4) == b"0123"
            assert await file.read(start=2, length=5) == b"23456"
            assert await file.read(start=20, length=5) == b""

        assert (tmp.path / "data.bin").read_bytes() == b"0123456789"
        # an existing file, opened again by the same access
        async with access as file:
            assert await file.read() == b"0123456789"

        async with tmp.access("data.bin") as file:
            await file.write(b"new")

        assert (tmp.path / "data.bin").read_bytes() == b"new"


@pytest.mark.asyncio
async def test_access_through_the_context(tmp_path: Path) -> None:
    async with ctx.scope(
        "access",
        disposables=(TemporaryDirectory.prepared(parent=tmp_path),),
    ):
        root = ctx.state(TemporaryDirectory).path
        async with TemporaryDirectory.access("a/b.txt", create=True) as file:
            await file.write(b"through the context")

        await TemporaryDirectory.write("c.txt", "written")
        async with TemporaryDirectory.access("c.txt") as file:
            assert await file.read() == b"written"

        assert (root / "a" / "b.txt").read_bytes() == b"through the context"

    assert not root.exists()


@pytest.mark.parametrize(
    ("mode", "expected"),
    [(0o600, 0o600), (0o400, 0o400), (0o777, 0o700), (0o4755, 0o700), (0o1666, 0o600)],
)
@pytest.mark.asyncio
async def test_access_creates_owner_only_folders_and_masks_the_file_mode(
    mode: int,
    expected: int,
    pinned_umask: None,
    tmp_path: Path,
) -> None:
    async with TemporaryDirectory.prepared(parent=tmp_path) as tmp:
        async with tmp.access("a/b/c.bin", create=True, mode=mode):
            pass

        assert permissions(tmp.path / "a") == 0o700
        assert permissions(tmp.path / "a" / "b") == 0o700
        assert permissions(tmp.path / "a" / "b" / "c.bin") == expected


@pytest.mark.asyncio
async def test_access_keeps_the_mode_of_an_existing_file(
    pinned_umask: None,
    tmp_path: Path,
) -> None:
    async with TemporaryDirectory.prepared(parent=tmp_path) as tmp:
        written = await tmp.write("kept.txt", "x", mode=0o400)
        if os.access(written, os.W_OK):
            # root opens it for writing whatever its mode - the mode is kept all the same
            async with tmp.access("kept.txt", create=True, mode=0o600) as file:
                assert await file.read() == b"x"

        else:
            with pytest.raises(FileException, match="Failed to open file"):
                async with tmp.access("kept.txt", create=True, mode=0o600):
                    pass  # read only for its owner, opened for writing as well

        assert permissions(written) == 0o400
        os.chmod(written, 0o640)
        async with tmp.access("kept.txt", create=True, mode=0o600) as file:
            assert await file.read() == b"x"

        assert permissions(written) == 0o640


@pytest.mark.parametrize("name", ["missing.bin", "missing/file.bin", "a/missing.bin"])
@pytest.mark.asyncio
async def test_access_without_create_creates_nothing(name: str, tmp_path: Path) -> None:
    async with TemporaryDirectory.prepared(parent=tmp_path) as tmp:
        (tmp.path / "a").mkdir()
        with pytest.raises(FileException, match="File does not exist"):
            async with tmp.access(name):
                pass

        assert [entry.name for entry in tmp.path.iterdir()] == ["a"]
        assert list((tmp.path / "a").iterdir()) == []


@pytest.mark.parametrize("create", [False, True])
@pytest.mark.asyncio
async def test_access_refuses_symbolic_links(create: bool, tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    planted = outside / "planted.txt"
    planted.write_text("outside")
    async with TemporaryDirectory.prepared(parent=tmp_path / "work") as tmp:
        (tmp.path / "dir").symlink_to(outside)
        (tmp.path / "file").symlink_to(planted)
        (tmp.path / "dangling").symlink_to(outside / "absent.txt")
        (tmp.path / "a").mkdir()
        (tmp.path / "a" / "dir").symlink_to(outside)
        for name, refused in (
            ("dir/planted.txt", "Directory is a symbolic link"),
            ("dir/new.txt", "Directory is a symbolic link"),
            ("a/dir/planted.txt", "Directory is a symbolic link"),
            ("file", "File is a symbolic link"),
            ("dangling", "File is a symbolic link"),
        ):
            with pytest.raises(FileException, match=refused):
                async with tmp.access(name, create=create) as file:
                    await file.write(b"redirected")

    assert sorted(entry.name for entry in outside.iterdir()) == ["planted.txt"]
    assert planted.read_text() == "outside"


@pytest.mark.parametrize(
    "name",
    [
        "/etc/passwd",
        "//etc/passwd",
        "../x",
        "a/../b",
        "a/..",
        "..",
        "",
        "a/",
        "a//b",
        ".",
        "./x",
        "a/./b",
        "...",
        ".. ",
    ],
)
@pytest.mark.asyncio
async def test_access_refuses_names_leaving_the_directory_when_called(
    name: str,
    tmp_path: Path,
) -> None:
    async with TemporaryDirectory.prepared(parent=tmp_path / "work") as tmp:
        with pytest.raises(FileException, match="expected a relative path"):
            tmp.access(name, create=True)

        assert list(tmp.path.iterdir()) == []

    assert sorted(entry.name for entry in tmp_path.iterdir()) == ["work"]


@pytest.mark.parametrize("name", ["a\0b", "a\0b/c", "\ud800"])
@pytest.mark.asyncio
async def test_access_names_refused_by_the_platform_fail_on_entering(
    name: str,
    tmp_path: Path,
) -> None:
    async with TemporaryDirectory.prepared(parent=tmp_path) as tmp:
        access = tmp.access(name, create=True)
        with pytest.raises(FileException, match="Invalid file path") as raised:
            async with access:
                pass

        assert isinstance(raised.value.__cause__, ValueError)
        assert list(tmp.path.iterdir()) == []


@pytest.mark.asyncio
async def test_access_opens_inside_the_directory_after_it_was_moved(tmp_path: Path) -> None:
    moved = tmp_path / "moved"
    recorder = Recorder()
    async with ctx.scope("moved", observability=recorder.observability()):
        async with TemporaryDirectory.prepared(parent=tmp_path / "work") as tmp:
            tmp.path.rename(moved)
            tmp.path.mkdir()  # an impostor under its old path
            async with tmp.access("nested/file.bin", create=True) as file:
                await file.write(b"ours")

            assert (moved / "nested" / "file.bin").read_bytes() == b"ours"
            assert list(tmp.path.iterdir()) == []
            (tmp.path / "planted.bin").write_bytes(b"impostor")
            with pytest.raises(FileException, match="File does not exist"):
                async with tmp.access("planted.bin"):
                    pass

    assert (tmp.path / "planted.bin").read_bytes() == b"impostor"
    assert list(moved.iterdir()) == []
    (failed,) = removal_failures(recorder)
    assert failed.attributes == {"path": str(tmp.path), "error.type": "FileException"}


@pytest.mark.asyncio
async def test_access_explains_a_refused_link_through_the_directory_held(
    tmp_path: Path,
) -> None:
    outside = tmp_path / "outside.txt"
    outside.write_text("outside")
    moved = tmp_path / "moved"
    async with ctx.scope("explained", observability=Recorder().observability()):
        async with TemporaryDirectory.prepared(parent=tmp_path / "work") as tmp:
            tmp.path.rename(moved)
            tmp.path.mkdir()
            (tmp.path / "link").write_text("impostor")  # no link under the old path
            (moved / "link").symlink_to(outside)
            with pytest.raises(FileException, match="File is a symbolic link"):
                async with tmp.access("link"):
                    pass

    assert outside.read_text() == "outside"


@pytest.mark.asyncio
async def test_access_opens_through_a_duplicate_of_the_directory_handle(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    received: list[tuple[int, os.stat_result]] = []
    original = temporary_module.open_file

    def recording(
        directory_handle: int,
        parts: tuple[str, ...],
        /,
        **keywords: Any,  # noqa: ANN401 - handed over as received
    ) -> int:
        received.append((directory_handle, os.fstat(directory_handle)))
        return original(directory_handle, parts, **keywords)

    monkeypatch.setattr(temporary_module, "open_file", recording)
    scope = TemporaryDirectory.prepared(parent=tmp_path)
    async with scope as tmp:
        root: int = entered_state(scope).handle
        for name in ("single.bin", "nested/file.bin"):
            async with tmp.access(name, create=True) as file:
                await file.write(b"x")
                handle, identity = received[-1]
                # its own duplicate of the directory, owned and closed by the opening
                assert handle != root
                assert os.path.samestat(identity, os.fstat(root))
                assert not descriptor_is_open(handle)

        assert descriptor_is_open(root)

    assert len(received) == 2


@pytest.mark.asyncio
async def test_access_left_open_past_the_exit_keeps_working_on_its_file(
    tmp_path: Path,
) -> None:
    opened = open_descriptors()
    scope = TemporaryDirectory.prepared(parent=tmp_path)
    tmp = await scope.__aenter__()
    root: int = entered_state(scope).handle
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        async with tmp.access("open.bin", create=True) as file:
            await file.write(b"before")
            # opened while the directory handle is, so that its number differs
            other: int = os.open(tmp_path, os.O_RDONLY)
            # not waited for - the directory goes, the open file stays usable
            await asyncio.wait_for(scope.__aexit__(None, None, None), 2)
            assert not tmp.path.exists()
            assert not descriptor_is_open(root)
            # whatever takes the number of the directory handle now is not reached
            reused: int = os.dup2(other, root)
            os.close(other)
            try:
                assert reused == root
                await file.write(b"after the exit")
                assert await file.read() == b"after the exit"
                assert await file.read(start=6, length=3) == b"the"
                assert os.listdir(reused) == []

            finally:
                os.close(reused)

        gc.collect()

    assert [warning for warning in caught if issubclass(warning.category, ResourceWarning)] == []
    assert open_descriptors() == opened
    assert list(tmp_path.iterdir()) == []


@pytest.mark.asyncio
async def test_access_after_the_exit_is_refused(tmp_path: Path) -> None:
    async with TemporaryDirectory.prepared(parent=tmp_path) as tmp:
        prepared = tmp.access("late.bin", create=True)

    with pytest.raises(FileException, match="closed"):
        tmp.access("late.bin", create=True)

    with pytest.raises(FileException, match="closed"):
        async with prepared:
            pass

    assert list(tmp_path.iterdir()) == []


def test_access_entered_from_a_different_event_loop_is_refused(tmp_path: Path) -> None:
    scope = TemporaryDirectory.prepared(parent=tmp_path)
    tmp = asyncio.run(scope.__aenter__())
    access = tmp.access("foreign.bin", create=True)

    async def use() -> None:
        with pytest.raises(FileException, match="different event loop"):
            async with access:
                pass

    asyncio.run(use())
    assert list(tmp.path.iterdir()) == []
    # exited only from its own loop, which is closed - released by hand
    os.close(entered_state(scope).handle)


@pytest.mark.asyncio
async def test_access_queued_behind_a_write_is_stopped_by_the_exit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    started = threading.Event()
    release = threading.Event()
    original = temporary_module._write_all  # noqa: SLF001

    def blocked(handle: int, content: bytes | memoryview, /) -> None:
        started.set()
        if not release.wait(5):
            raise TimeoutError("write was not released")

        original(handle, content)

    monkeypatch.setattr(temporary_module, "_write_all", blocked)
    scope = TemporaryDirectory.prepared(parent=tmp_path)
    tmp = await scope.__aenter__()
    writing = asyncio.create_task(tmp.write("first.txt", "first"))
    assert await asyncio.to_thread(started.wait, 2)
    entering = asyncio.create_task(tmp.access("queued.bin", create=True).__aenter__())
    await asyncio.sleep(0.01)
    assert not entering.done()  # serialized behind the write
    exiting = asyncio.create_task(scope.__aexit__(None, None, None))
    await asyncio.sleep(0.01)
    release.set()
    await exiting
    assert await writing == tmp.path / "first.txt"
    with pytest.raises(FileException, match="closed before the operation finished"):
        await entering

    assert list(tmp_path.iterdir()) == []


@pytest.mark.asyncio
async def test_access_opening_when_the_scope_exits_completes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    blocked = blocked_open(monkeypatch)
    opened = open_descriptors()
    scope = TemporaryDirectory.prepared(parent=tmp_path)
    tmp = await scope.__aenter__()
    access = tmp.access("running.bin", create=True)
    entering = asyncio.create_task(access.__aenter__())
    assert await asyncio.to_thread(blocked.opened.wait, 2)
    exiting = asyncio.create_task(scope.__aexit__(None, None, None))
    await asyncio.sleep(0.01)
    assert not exiting.done()  # waits for the opening running in its thread
    blocked.release.set()
    file = await asyncio.wait_for(entering, 2)
    await asyncio.wait_for(exiting, 2)
    assert not tmp.path.exists()  # the file removed with the directory
    await file.write(b"kept open")
    assert await file.read() == b"kept open"
    await access.__aexit__(None, None, None)
    (file_handle,) = blocked.handles
    assert not descriptor_is_open(file_handle)
    assert open_descriptors() == opened


@pytest.mark.asyncio
async def test_access_finished_as_its_caller_is_cancelled_closes_the_file(
    tmp_path: Path,
) -> None:
    async with TemporaryDirectory.prepared(parent=tmp_path) as tmp:
        opened = open_descriptors()
        known = asyncio.all_tasks()
        entering = asyncio.create_task(tmp.access("raced.bin", create=True).__aenter__())
        await asyncio.sleep(0)
        (operation,) = asyncio.all_tasks() - known - {entering}
        # runs right after the caller was woken with the result, before it resumes
        operation.add_done_callback(lambda _: entering.cancel())
        with pytest.raises(asyncio.CancelledError):
            await entering

        assert not descriptor_is_open(operation.result())
        assert open_descriptors() == opened


@pytest.mark.asyncio
async def test_access_abandoned_while_opening_closes_the_file(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    blocked = blocked_open(monkeypatch)
    async with TemporaryDirectory.prepared(parent=tmp_path) as tmp:
        opened = open_descriptors()
        entering = asyncio.create_task(tmp.access("abandoned.bin", create=True).__aenter__())
        assert await asyncio.to_thread(blocked.opened.wait, 2)
        entering.cancel()
        with pytest.raises(asyncio.CancelledError):
            await entering

        blocked.release.set()
        await settled_descriptors(opened)
        (file_handle,) = blocked.handles
        assert not descriptor_is_open(file_handle)
        # a following operation is not held up by it
        await asyncio.wait_for(tmp.write("next.txt", "x"), 2)


@pytest.mark.asyncio
async def test_access_whose_operation_is_cancelled_while_opening_closes_the_file(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    blocked = blocked_open(monkeypatch)
    async with TemporaryDirectory.prepared(parent=tmp_path) as tmp:
        opened = open_descriptors()
        known = asyncio.all_tasks()
        entering = asyncio.create_task(tmp.access("shutdown.bin", create=True).__aenter__())
        assert await asyncio.to_thread(blocked.opened.wait, 2)
        (operation,) = asyncio.all_tasks() - known - {entering}
        # the operation itself, as a loop shutting down does - its thread is waited for
        operation.cancel()
        await asyncio.sleep(0.01)
        assert not operation.done()
        blocked.release.set()
        with pytest.raises(asyncio.CancelledError):
            await entering

        assert operation.cancelled()
        (file_handle,) = blocked.handles
        assert not descriptor_is_open(file_handle)
        assert open_descriptors() == opened


@pytest.mark.asyncio
async def test_access_exclusive_waits_outside_of_the_serialization(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    acquired: list[str] = []
    blocked = asyncio.Event()
    flock = files_module.flock

    def observed_flock(file_handle: int, operation: int, /) -> None:
        try:
            flock(file_handle, operation)

        except BlockingIOError:
            blocked.set()  # held by the other access - waited for from here on
            raise

    monkeypatch.setattr(files_module, "flock", observed_flock)
    async with TemporaryDirectory.prepared(parent=tmp_path) as tmp:

        async def second() -> None:
            async with tmp.access("locked.bin", create=True, exclusive=True) as file:
                acquired.append("second")
                assert await file.read() == b"first"

        async with tmp.access("locked.bin", create=True, exclusive=True) as file:
            waiting = asyncio.create_task(second())
            # opened, and waiting for the lock
            await asyncio.wait_for(blocked.wait(), 2)
            assert acquired == []
            # the waiter holds no lock of the directory - other operations go on
            await asyncio.wait_for(tmp.write("other.txt", "x"), 1)
            async with asyncio.timeout(1):
                async with tmp.access("other.txt") as other:
                    assert await other.read() == b"x"

            await file.write(b"first")
            acquired.append("first")

        await asyncio.wait_for(waiting, 1)

    assert acquired == ["first", "second"]


@pytest.mark.asyncio
async def test_access_cancelled_while_waiting_for_the_lock_closes_the_file(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    blocked = asyncio.Event()
    flock = files_module.flock

    def observed_flock(file_handle: int, operation: int, /) -> None:
        try:
            flock(file_handle, operation)

        except BlockingIOError:
            blocked.set()  # held by the other access - waited for from here on
            raise

    monkeypatch.setattr(files_module, "flock", observed_flock)
    async with TemporaryDirectory.prepared(parent=tmp_path) as tmp:
        async with tmp.access("locked.bin", create=True, exclusive=True):
            opened = open_descriptors()
            waiting = asyncio.create_task(tmp.access("locked.bin", exclusive=True).__aenter__())
            # opened, and waiting for the lock - the cancellation lands in that wait
            await asyncio.wait_for(blocked.wait(), 2)
            assert not waiting.done()
            assert open_descriptors() == opened + 1
            waiting.cancel()
            with pytest.raises(asyncio.CancelledError):
                await waiting

            assert open_descriptors() == opened

        async with asyncio.timeout(1):
            async with tmp.access("locked.bin", exclusive=True):
                pass
