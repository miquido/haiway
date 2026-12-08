import asyncio
import logging
import os
import stat
import sys
import tempfile
import threading
import time
from collections.abc import Generator, Mapping, Sequence
from pathlib import Path
from typing import Any, NamedTuple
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
            *args: Any,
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
    original = temporary_module._write_all  # pyright: ignore[reportPrivateUsage]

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
async def test_created_in_system_temp_by_default() -> None:
    async with TemporaryDirectory.prepared() as tmp:
        assert tmp.path.is_dir()
        assert tmp.path.parent == Path(tempfile.gettempdir()).resolve()

    assert not tmp.path.exists()


@pytest.mark.asyncio
async def test_existing_parent_is_not_modified(tmp_path: Path) -> None:
    tmp_path.chmod(0o755)
    async with TemporaryDirectory.prepared(parent=tmp_path):
        pass

    assert permissions(tmp_path) == 0o755


@pytest.mark.parametrize("prefix", ["a/b", "x\0y"])
@pytest.mark.asyncio
async def test_invalid_prefix_refused(prefix: str, tmp_path: Path) -> None:
    with pytest.raises(FileException):
        async with TemporaryDirectory.prepared(prefix=prefix, parent=tmp_path):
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
    while not creating.is_set():
        await asyncio.sleep(0.01)

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    async with asyncio.timeout(2):
        while list(tmp_path.iterdir()):
            await asyncio.sleep(0.02)


@pytest.mark.asyncio
async def test_removal_survives_repeated_cancellation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    removing = threading.Event()
    original = temporary_module._remove_entry  # pyright: ignore[reportPrivateUsage]

    def slow_remove(name: str, handle: int, /) -> None:
        removing.set()
        time.sleep(0.2)
        original(name, handle)

    monkeypatch.setattr(temporary_module, "_remove_entry", slow_remove)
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
    def failing_remove(name: str, handle: int, /) -> None:
        raise PermissionError("denied")

    monkeypatch.setattr(temporary_module, "_remove_entry", failing_remove)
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
async def test_created_directory_must_not_be_a_link(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    real = tmp_path / "real"
    real.mkdir()
    link = tmp_path / "link"
    link.symlink_to(real)

    def planted(*, prefix: str, **options: Path | None) -> str:
        return str(link)

    monkeypatch.setattr(temporary_module, "mkdtemp", planted)
    with pytest.raises(FileException, match="not a private directory"):
        async with TemporaryDirectory.prepared(parent=tmp_path):
            pass


@pytest.mark.skipif(
    getattr(os, "geteuid", lambda: 1)() == 0, reason="root owns what it creates anywhere"
)
@pytest.mark.asyncio
async def test_created_directory_must_be_owned_by_current_user(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def foreign(*, prefix: str, **options: Path | None) -> str:
        return "/"

    monkeypatch.setattr(temporary_module, "mkdtemp", foreign)
    with pytest.raises(FileException, match="not a private directory"):
        async with TemporaryDirectory.prepared():
            pass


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
    original = temporary_module._copy_file  # pyright: ignore[reportPrivateUsage]

    def blocked_copy(*arguments: Any, **options: Any) -> None:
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
    original = temporary_module._write_all  # pyright: ignore[reportPrivateUsage]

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

    async with asyncio.timeout(2):
        while list(tmp_path.iterdir()):
            await asyncio.sleep(0.02)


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
    assert not recorder.metrics("temporary_directory.written")
    assert not recorder.metrics("temporary_directory.copied")
    (entries,) = recorder.metrics("temporary_directory.copied_entries")
    assert (entries.value, entries.unit) == (4, "{entry}")  # two directories, two files
    ok, failed = recorder.metrics("temporary_directory.copy.duration")
    assert (ok.unit, ok.kind, dict(ok.attributes)) == ("s", "histogram", {})
    assert failed.attributes == {"error.type": "FileException"}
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
        temporary_module._remove_entry("deep", os.open(tmp_path, os.O_RDONLY))  # pyright: ignore[reportPrivateUsage]


@pytest.mark.asyncio
async def test_removes_directory_left_without_any_permission(tmp_path: Path) -> None:
    async with TemporaryDirectory.prepared(parent=tmp_path) as tmp:
        locked = tmp.path / "locked"
        locked.mkdir()
        (locked / "f.txt").write_text("x")
        locked.chmod(0o000)

    assert list(tmp_path.iterdir()) == []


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
    def failing_remove(name: str, handle: int, /) -> None:
        raise PermissionError(13, "denied")

    monkeypatch.setattr(temporary_module, "_remove_entry", failing_remove)
    with caplog.at_level(logging.ERROR):
        async with TemporaryDirectory.prepared(parent=tmp_path) as tmp:
            await tmp.write("secret.txt", "secret-content")

    assert str(tmp.path) in caplog.text
    assert "PermissionError" in caplog.text
    assert "secret" not in caplog.text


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
    original = temporary_module._copy_contents  # pyright: ignore[reportPrivateUsage]

    def blocked(*arguments: Any) -> None:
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
    original = temporary_module._write_all  # pyright: ignore[reportPrivateUsage]

    def failing(handle: int, content: bytes | memoryview, /) -> None:
        if bytes(content) == b"fail":
            started.set()
            if not release.wait(5):
                raise TimeoutError("concurrent write did not finish")
            raise OSError(28, "no space")

        original(handle, content)

    def failing_copy(source: int, target: int, buffer: bytearray, /) -> None:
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
    def unexpected_copy(*arguments: Any, **options: Any) -> int:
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
    original_open = temporary_module.open_directory
    original_copy = temporary_module._copy_tree  # pyright: ignore[reportPrivateUsage]
    async with TemporaryDirectory.prepared(parent=tmp_path) as tmp:
        await tmp.write("input/original.txt", "original")
        await tmp.write("dest/replacement.txt", "replacement")

        def swapping_open(name: str, *, path: Path, directory_handle: int) -> int:
            if path == tmp.path / "input":
                path.rename(tmp.path / "original")
                (tmp.path / "dest").rename(path)

            return original_open(name, path=path, directory_handle=directory_handle)

        def checked_copy(source: int, target: int, buffer: bytearray, *, shown: str) -> int:
            try:
                child = os.stat("out", dir_fd=source)

            except FileNotFoundError:
                pass

            else:
                target_info = os.fstat(target)
                assert (child.st_dev, child.st_ino) != (target_info.st_dev, target_info.st_ino)

            return original_copy(source, target, buffer, shown=shown)

        monkeypatch.setattr(temporary_module, "open_directory", swapping_open)
        monkeypatch.setattr(temporary_module, "_copy_tree", checked_copy)
        copied = await tmp.copy(tmp.path / "input", name="dest/out")
        assert (copied / "replacement.txt").read_text() == "replacement"
        assert (tmp.path / "original" / "original.txt").read_text() == "original"


@pytest.mark.asyncio
async def test_cancelled_queued_write_finishes_before_removal(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    started = threading.Event()
    release = threading.Event()
    original = temporary_module._write_all  # pyright: ignore[reportPrivateUsage]
    written: list[bytes] = []

    def blocked(handle: int, content: bytes | memoryview, /) -> None:
        if bytes(content) == b"first":
            started.set()
            if not release.wait(5):
                raise TimeoutError("write was not released")

        original(handle, content)
        written.append(bytes(content))

    monkeypatch.setattr(temporary_module, "_write_all", blocked)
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
        await scope.__aexit__(None, None, None)

    assert written == [b"first", b"second"]
    assert list(tmp_path.iterdir()) == []


@pytest.mark.asyncio
async def test_copying_a_directory_containing_the_temporary_one_is_refused(
    tmp_path: Path,
) -> None:
    async with TemporaryDirectory.prepared(parent=tmp_path / "work") as tmp:
        for source in (tmp_path, tmp_path / "work", tmp.path):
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
        assert raised.value.__suppress_context__


@pytest.mark.asyncio
async def test_updating_the_path_does_not_move_the_operations(tmp_path: Path) -> None:
    async with TemporaryDirectory.prepared(parent=tmp_path / "work") as tmp:
        elsewhere = tmp_path / "elsewhere"
        elsewhere.mkdir()
        written = await tmp.updating(path=elsewhere).write("a.txt", "x")
        assert written == tmp.path / "a.txt"
        assert list(elsewhere.iterdir()) == []


def test_state_requires_its_operations(tmp_path: Path) -> None:
    with pytest.raises(TypeError):
        TemporaryDirectory(tmp_path)  # pyright: ignore[reportCallIssue]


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
    original = temporary_module._copy_contents  # pyright: ignore[reportPrivateUsage]

    def blocked(*arguments: Any) -> None:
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
    assert not (tmp_path / "work").exists() or list((tmp_path / "work").iterdir()) == []
