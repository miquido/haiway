import asyncio
from collections.abc import Generator, Mapping, Sequence
from logging import DEBUG, INFO, Handler, Logger, LogRecord, getLogger
from typing import override
from uuid import UUID, uuid4

from pytest import LogCaptureFixture, fixture, mark, raises

from haiway import (
    LoggerObservability,
    Observability,
    ObservabilityLevel,
    ObservabilityLink,
    ScopeKind,
    ctx,
)
from haiway.context import (
    ObservabilityAttribute,
    ObservabilityLevelChecking,
    ObservabilityMetricKind,
)
from haiway.context.identifier import ContextIdentifier


class _CollectingHandler(Handler):
    def __init__(self) -> None:
        super().__init__()
        self.records: list[LogRecord] = []

    @override
    def emit(
        self,
        record: LogRecord,
    ) -> None:
        self.records.append(record)


@fixture
def logger() -> Generator[tuple[Logger, list[LogRecord]]]:
    handler = _CollectingHandler()
    instance: Logger = getLogger(f"observability-{uuid4().hex}")
    instance.addHandler(handler)
    instance.setLevel(DEBUG)
    yield instance, handler.records
    instance.removeHandler(handler)


def _messages(records: list[LogRecord]) -> list[str]:
    return [record.getMessage() for record in records]


@mark.asyncio
async def test_concurrent_root_scopes_are_summarized_separately(
    logger: tuple[Logger, list[LogRecord]],
) -> None:
    # one instance backing two independent trees at once - neither may be
    # mistaken for a scope nested within the other
    instance, records = logger
    observability = LoggerObservability(instance)

    async def worker(index: int) -> None:
        async with ctx.scope(f"root-{index}", observability=observability):
            await asyncio.sleep(0.01)

    await asyncio.gather(worker(1), worker(2))

    messages = _messages(records)
    for index in (1, 2):
        assert any(f"Exiting scope: root-{index}" in message for message in messages)

    assert sum("Observability summary" in message for message in messages) == 2
    # a tree mistaken for a nested one would never complete, leaving the failure
    # to surface only as the framework reporting a broken scope exit
    assert not any("Failed to properly exit observability scope" in m for m in messages)


@mark.asyncio
async def test_deferred_completion_logs_every_outliving_scope(
    logger: tuple[Logger, list[LogRecord]],
) -> None:
    # the scope owning the spawned one joins it before leaving, so it completes
    # after that one did - and it still has to report its own exit and duration
    instance, records = logger
    observability = LoggerObservability(instance)

    async def leaf() -> None:
        async with ctx.scope("leaf"):
            await asyncio.sleep(0.01)

    async with ctx.scope("root", observability=observability):
        async with ctx.scope("mid"):
            ctx.spawn(leaf)
            await asyncio.sleep(0)

    messages = _messages(records)
    assert any("Exiting scope: leaf" in message for message in messages)
    assert any("Exiting scope: mid" in message for message in messages)
    # the parent completes only after the scope spawned within it
    leaf_exit = next(i for i, m in enumerate(messages) if "Exiting scope: leaf" in m)
    mid_exit = next(i for i, m in enumerate(messages) if "Exiting scope: mid" in m)
    assert leaf_exit < mid_exit
    assert (
        sum(
            "scope_time" in message and "Observability summary" not in message
            for message in messages
        )
        == 3
    )


@mark.asyncio
async def test_trace_identifier_matches_the_one_resolved_within_the_scope(
    logger: tuple[Logger, list[LogRecord]],
) -> None:
    instance, _ = logger

    async with ctx.scope("root", observability=LoggerObservability(instance)) as trace_id:
        # entering a scope and resolving the identity within it must agree
        assert trace_id == ctx.trace_id()


@mark.asyncio
async def test_trace_identifier_is_rendered_as_hex(
    logger: tuple[Logger, list[LogRecord]],
) -> None:
    instance, _ = logger

    async with ctx.scope("root", observability=LoggerObservability(instance)) as trace_id:
        # unpadded lowercase hex, so the value pastes straight into a trace backend
        assert len(trace_id) == 32
        assert trace_id == trace_id.lower()
        int(trace_id, 16)


@mark.asyncio
async def test_nested_scopes_inherit_the_trace_identifier_of_their_root(
    logger: tuple[Logger, list[LogRecord]],
) -> None:
    instance, _ = logger

    async with ctx.scope("root", observability=LoggerObservability(instance)) as root_trace:
        async with ctx.scope("nested") as nested_trace:
            # one trace per tree - everything below the root correlates with it
            assert nested_trace == root_trace
            assert ctx.trace_id() == root_trace


@mark.asyncio
async def test_concurrent_root_scopes_get_separate_trace_identifiers(
    logger: tuple[Logger, list[LogRecord]],
) -> None:
    instance, _ = logger
    observability = LoggerObservability(instance)
    traces: list[str] = []

    async def tree(name: str) -> None:
        async with ctx.scope(name, observability=observability) as trace_id:
            await asyncio.sleep(0)  # interleave the trees
            traces.append(trace_id)

    await asyncio.gather(tree("first"), tree("second"))

    # a single instance backing several trees has to tell them apart, the same
    # way a tracing backend does - the identifier belongs to the tree, not to it
    assert len(set(traces)) == 2


def test_trace_identifier_of_an_untracked_scope_is_zero() -> None:
    # resolving one has no tree to answer for - it reports "no trace" rather
    # than failing, matching how recording within such a scope is skipped
    observability = LoggerObservability(getLogger("untracked"))
    scope_id = uuid4()
    untracked = ContextIdentifier(
        parent_id=scope_id,
        scope_id=scope_id,
        name="untracked",
        path=(scope_id,),
    )

    assert observability.trace_identifying(untracked) == UUID(int=0)


def test_recording_within_an_untracked_scope_is_skipped() -> None:
    # a scope this instance never saw has no store - recording for it must be
    # skipped rather than failing, the same way the OpenTelemetry adapter does
    observability = LoggerObservability(getLogger("untracked"))
    scope_id = uuid4()
    untracked = ContextIdentifier(
        parent_id=scope_id,
        scope_id=scope_id,
        name="untracked",
        path=(scope_id,),
    )

    observability.log_recording(untracked, DEBUG, "message", exception=None)  # ty: ignore[invalid-argument-type]
    observability.event_recording(untracked, DEBUG, event="event", attributes={})  # ty: ignore[invalid-argument-type]
    observability.metric_recording(
        untracked,
        DEBUG,  # ty: ignore[invalid-argument-type]
        metric="metric",
        value=1,
        unit=None,
        kind="counter",
        attributes={},
    )
    observability.attributes_recording(untracked, DEBUG, {"key": "value"})  # ty: ignore[invalid-argument-type]
    observability.scope_exiting(untracked, exception=None)


@mark.asyncio
async def test_summary_is_skipped_without_debug_context(
    logger: tuple[Logger, list[LogRecord]],
) -> None:
    instance, records = logger

    async with ctx.scope(
        "root",
        observability=LoggerObservability(instance, debug_context=False),
    ):
        ctx.record_info(attributes={"key": "value"})

    messages = _messages(records)
    assert any("Exiting scope: root" in message for message in messages)
    assert not any("Observability summary" in message for message in messages)


@mark.asyncio
async def test_default_observability_reports_a_failing_scope() -> None:
    # a scope without observability falls back to this implementation, which has
    # to keep reporting failures the way the previous default did
    handler = _CollectingHandler()
    instance: Logger = getLogger("default-failing")
    instance.addHandler(handler)
    instance.setLevel(DEBUG)
    try:
        with raises(ValueError):
            async with ctx.scope("default-failing"):
                raise ValueError("boom")

    finally:
        instance.removeHandler(handler)

    messages = _messages(handler.records)
    assert any("Scope error: boom" in message for message in messages)
    # scope lifecycle describes execution shape, not what the application did
    lifecycle = [
        record
        for record in handler.records
        if "Entering scope" in record.getMessage() or "Exiting scope" in record.getMessage()
    ]
    assert lifecycle
    assert all(record.levelno == DEBUG for record in lifecycle)
    # the default stays lean - no tree retained and nothing summarized
    assert not any("Observability summary" in message for message in messages)


@mark.asyncio
async def test_summary_is_rendered_with_debug_context(
    logger: tuple[Logger, list[LogRecord]],
) -> None:
    instance, records = logger

    async with ctx.scope(
        "root",
        observability=LoggerObservability(instance, debug_context=True),
    ):
        async with ctx.scope("nested"):
            ctx.record_info(attributes={"key": "value"})

    summaries = [m for m in _messages(records) if "Observability summary" in m]
    assert len(summaries) == 1
    # the nested scope and what it recorded both belong to the tree
    assert "nested" in summaries[0]
    assert "key" in summaries[0]


@mark.asyncio
async def test_trace_context_is_empty_without_a_backend_encoder(
    logger: tuple[Logger, list[LogRecord]],
) -> None:
    instance, _ = logger
    async with ctx.scope("root", observability=LoggerObservability(instance)):
        # a logger has no distributed trace position to hand out, so there is
        # nothing to propagate - callers of it have to keep working regardless
        assert ctx.trace_context() == {}


@mark.asyncio
@mark.parametrize("kind", ("internal", "server", "client", "producer", "consumer"))
async def test_scope_kind_is_accepted_by_the_logger_backend(
    logger: tuple[Logger, list[LogRecord]],
    kind: ScopeKind,
) -> None:
    instance, records = logger

    async with ctx.scope("kinded", observability=instance, kind=kind):
        ctx.log_info("inside")
        async with ctx.scope("nested"):
            # nothing to propagate - there is no trace behind a logger
            assert ctx.trace_context() == {}

    messages: list[str] = _messages(records)
    assert any("Entering scope: kinded" in message for message in messages)
    assert any("inside" in message for message in messages)


class _Unformattable:
    # formatting it fails the test - a discarded log must never be formatted
    @override
    def __str__(self) -> str:
        raise AssertionError("formatted a discarded record")

    __repr__ = __str__


def _recording_observability(
    calls: list[str],
    /,
    *,
    kept: bool | None,
    checking: ObservabilityLevelChecking | None = None,
) -> Observability:
    def trace_identifying(scope: ContextIdentifier, /) -> UUID:
        return UUID(int=0)

    def log_recording(
        scope: ContextIdentifier,
        /,
        level: ObservabilityLevel,
        message: str,
        *args: object,
        exception: BaseException | None,
    ) -> None:
        calls.append("log")

    def event_recording(
        scope: ContextIdentifier,
        /,
        level: ObservabilityLevel,
        *,
        event: str,
        attributes: Mapping[str, ObservabilityAttribute],
    ) -> None:
        calls.append("event")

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
        calls.append("metric")

    def attributes_recording(
        scope: ContextIdentifier,
        /,
        level: ObservabilityLevel,
        attributes: Mapping[str, ObservabilityAttribute],
    ) -> None:
        calls.append("attributes")

    def scope_entering(scope: ContextIdentifier, /, *, links: Sequence[ObservabilityLink]) -> str:
        return UUID(int=0).hex

    def scope_exiting(scope: ContextIdentifier, /, *, exception: BaseException | None) -> None:
        pass

    def level_checking(scope: ContextIdentifier, /, level: ObservabilityLevel) -> bool:
        calls.append(f"check {level.name}")
        return bool(kept)

    return Observability(
        trace_identifying=trace_identifying,
        log_recording=log_recording,
        event_recording=event_recording,
        metric_recording=metric_recording,
        attributes_recording=attributes_recording,
        scope_entering=scope_entering,
        scope_exiting=scope_exiting,
        level_checking=checking or (None if kept is None else level_checking),
    )


def _record_everything() -> None:
    ctx.log_debug("message %s", 1)
    ctx.record_debug(event="event")
    ctx.record_debug(metric="metric", value=1, kind="counter")
    ctx.record_debug(attributes={"key": "value"})


@mark.asyncio
async def test_recordings_of_a_discarded_level_are_skipped() -> None:
    calls: list[str] = []
    async with ctx.scope("root", observability=_recording_observability(calls, kept=False)):
        _record_everything()

    assert calls == ["check DEBUG"] * 4


@mark.asyncio
async def test_recordings_of_a_kept_level_are_passed_on() -> None:
    calls: list[str] = []
    async with ctx.scope("root", observability=_recording_observability(calls, kept=True)):
        _record_everything()

    assert calls == [
        "check DEBUG",
        "log",
        "check DEBUG",
        "event",
        "check DEBUG",
        "metric",
        "check DEBUG",
        "attributes",
    ]


@mark.asyncio
async def test_recordings_are_passed_on_without_a_level_check() -> None:
    calls: list[str] = []
    async with ctx.scope("root", observability=_recording_observability(calls, kept=None)):
        _record_everything()

    assert calls == ["log", "event", "metric", "attributes"]


@mark.asyncio
async def test_failing_level_check_falls_back_to_the_root_logger(
    caplog: LogCaptureFixture,
) -> None:
    def failing(scope: ContextIdentifier, /, level: ObservabilityLevel) -> bool:
        raise RuntimeError("check failed")

    broken: Observability = _recording_observability([], kept=True, checking=failing)
    with caplog.at_level(DEBUG):
        async with ctx.scope("root", observability=broken):
            ctx.log_warning("still reported")

    messages: list[str] = [record.getMessage() for record in caplog.records]
    assert "Failed to log a message within observability system" in messages
    assert "still reported" in messages


@mark.asyncio
async def test_discarded_logs_are_not_formatted(
    logger: tuple[Logger, list[LogRecord]],
) -> None:
    instance, records = logger
    instance.setLevel(INFO)
    observability = LoggerObservability(instance, debug_context=False)
    async with ctx.scope("root", observability=observability):
        ctx.log_debug("skipped %s", _Unformattable())
        ctx.log_info("kept %s", 1)

    assert any("kept 1" in message for message in _messages(records))
    assert not any("skipped" in message for message in _messages(records))


def test_retained_context_is_not_checked_by_level(
    logger: tuple[Logger, list[LogRecord]],
) -> None:
    # a debug context summarizes recordings of every level, so none may be skipped
    instance, _ = logger
    assert LoggerObservability(instance, debug_context=True).level_checking is None
    assert LoggerObservability(instance, debug_context=False).level_checking is not None


def test_discarded_logs_out_of_context_are_not_formatted(caplog: LogCaptureFixture) -> None:
    with caplog.at_level(INFO):
        ctx.log_debug("skipped %s", _Unformattable())
        ctx.log_info("kept %s", 1)

    messages: list[str] = [record.getMessage() for record in caplog.records]
    assert "kept 1" in messages
    assert not any("skipped" in message for message in messages)


@mark.asyncio
async def test_link_is_logged_once_with_a_new_trace(
    logger: tuple[Logger, list[LogRecord]],
) -> None:
    instance, records = logger
    instance.setLevel(INFO)
    base = LoggerObservability(instance)
    async with ctx.scope("origin", observability=base):
        origin_trace = ctx.trace_id()
        link = ObservabilityLink.current()

    async with ctx.scope("task", observability=base, links=(link,)):
        task_trace = ctx.trace_id()
        ctx.log_info("first")
        ctx.log_info("second")

    assert task_trace != origin_trace
    task_records = [m for m in _messages(records) if m.startswith(f"[{task_trace}]")]
    assert len(task_records) == 3
    linked = [m for m in _messages(records) if origin_trace in m and link.scope_id.hex in m]
    assert len(linked) == 1
    assert linked[0].startswith(f"[{task_trace}]")


@mark.asyncio
async def test_no_link_is_logged_without_links(
    logger: tuple[Logger, list[LogRecord]],
) -> None:
    instance, records = logger
    instance.setLevel(INFO)
    async with ctx.scope("plain", observability=LoggerObservability(instance)):
        pass

    assert not any("Linked" in m for m in _messages(records))


@mark.asyncio
async def test_linked_nested_scope_starts_a_trace_and_keeps_the_logger(
    logger: tuple[Logger, list[LogRecord]],
) -> None:
    instance, records = logger
    instance.setLevel(INFO)
    base = LoggerObservability(instance)
    async with ctx.scope("origin", observability=base):
        link = ObservabilityLink.current()

    async with ctx.scope("parent", observability=base):
        parent_trace = ctx.trace_id()
        async with ctx.scope("linked", links=(link,)):
            assert ctx.trace_id() != parent_trace
            ctx.log_info("inside")

    messages = _messages(records)
    assert len([m for m in messages if "Linked to" in m]) == 1
    assert any(m.endswith("inside") and not m.startswith(f"[{parent_trace}]") for m in messages)


def test_observability_refuses_assignment_and_deletion() -> None:
    observability = LoggerObservability(getLogger("immutability"))

    with raises(AttributeError):
        observability.level_checking = None  # ty: ignore[invalid-assignment]

    with raises(AttributeError):
        del observability.level_checking  # ty: ignore[invalid-assignment]
