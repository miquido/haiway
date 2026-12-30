import logging
from collections.abc import Callable, Generator, Mapping, Sequence
from logging import DEBUG, ERROR, INFO, WARNING, Handler, Logger, LogRecord, getLogger
from typing import Any, Never, override
from uuid import UUID, uuid4

from pytest import LogCaptureFixture, fixture, mark, raises

from haiway import LoggerObservability, Observability, ObservabilityLevel, ObservabilityLink, ctx
from haiway.context import (
    ContextObservability,
    ObservabilityAttribute,
    ObservabilityMetricKind,
)
from haiway.context.identifier import ContextIdentifier

# How a level reaches the backend - asked of its level checking before anything is
# formatted or passed on, so what the backend discards costs nothing, and what the
# standard library logger decides (`setLevel`, `logging.disable`) applies at once, to
# scopes which were entered before the change as well.

_LEVELS: Sequence[ObservabilityLevel] = (
    ObservabilityLevel.DEBUG,
    ObservabilityLevel.INFO,
    ObservabilityLevel.WARNING,
    ObservabilityLevel.ERROR,
)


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
    instance: Logger = getLogger(f"level-gate-{uuid4().hex}")
    instance.addHandler(handler)
    instance.propagate = False
    instance.setLevel(INFO)
    yield instance, handler.records
    instance.removeHandler(handler)
    instance.setLevel(logging.NOTSET)


@fixture
def restored_disable() -> Generator[None]:
    previous: int = logging.root.manager.disable
    yield
    logging.disable(previous)


def _messages(records: list[LogRecord]) -> list[str]:
    # scope lifecycle is recorded as well, keep what the tests logged without its prefix
    return [
        message.rsplit("] ", 1)[-1]
        for record in records
        if "gated" in (message := record.getMessage())
    ]


def _log(level: ObservabilityLevel, message: str) -> None:
    match level:
        case ObservabilityLevel.DEBUG:
            ctx.log_debug(message)

        case ObservabilityLevel.INFO:
            ctx.log_info(message)

        case ObservabilityLevel.WARNING:
            ctx.log_warning(message)

        case ObservabilityLevel.ERROR:
            ctx.log_error(message)


def _record_event(level: ObservabilityLevel, event: str, attributes: Mapping[str, Any]) -> None:
    match level:
        case ObservabilityLevel.DEBUG:
            ctx.record_debug(event=event, attributes=attributes)

        case ObservabilityLevel.INFO:
            ctx.record_info(event=event, attributes=attributes)

        case ObservabilityLevel.WARNING:
            ctx.record_warning(event=event, attributes=attributes)

        case ObservabilityLevel.ERROR:
            ctx.record_error(event=event, attributes=attributes)


def _record_metric(
    level: ObservabilityLevel,
    metric: str,
    value: float,
    unit: str | None,
    attributes: Mapping[str, Any],
) -> None:
    match level:
        case ObservabilityLevel.DEBUG:
            ctx.record_debug(
                metric=metric, value=value, unit=unit, kind="counter", attributes=attributes
            )

        case ObservabilityLevel.INFO:
            ctx.record_info(
                metric=metric, value=value, unit=unit, kind="counter", attributes=attributes
            )

        case ObservabilityLevel.WARNING:
            ctx.record_warning(
                metric=metric, value=value, unit=unit, kind="counter", attributes=attributes
            )

        case ObservabilityLevel.ERROR:
            ctx.record_error(
                metric=metric, value=value, unit=unit, kind="counter", attributes=attributes
            )


def _record_attributes(level: ObservabilityLevel, attributes: Mapping[str, Any]) -> None:
    match level:
        case ObservabilityLevel.DEBUG:
            ctx.record_debug(attributes=attributes)

        case ObservabilityLevel.INFO:
            ctx.record_info(attributes=attributes)

        case ObservabilityLevel.WARNING:
            ctx.record_warning(attributes=attributes)

        case ObservabilityLevel.ERROR:
            ctx.record_error(attributes=attributes)


class _Backend:
    # records what reaches the backend, with the arguments as received
    def __init__(
        self,
        *,
        kept: bool | None,
        failing: Sequence[str] = (),
    ) -> None:
        self.calls: list[tuple[Any, ...]] = []
        self.checks: list[ObservabilityLevel] = []
        self.failing: Sequence[str] = failing
        self.kept: bool | None = kept

    def trace_identifying(self, scope: ContextIdentifier, /) -> UUID:
        return UUID(int=0)

    def log_recording(
        self,
        scope: ContextIdentifier,
        /,
        level: ObservabilityLevel,
        message: str,
        *args: object,
        exception: BaseException | None,
    ) -> None:
        if "log" in self.failing:
            raise RuntimeError("log failed")

        self.calls.append(("log", level, message, args, exception))

    def event_recording(
        self,
        scope: ContextIdentifier,
        /,
        level: ObservabilityLevel,
        *,
        event: str,
        attributes: Mapping[str, ObservabilityAttribute],
    ) -> None:
        if "event" in self.failing:
            raise RuntimeError("event failed")

        self.calls.append(("event", level, event, dict(attributes)))

    def metric_recording(
        self,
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
        if "metric" in self.failing:
            raise RuntimeError("metric failed")

        self.calls.append(("metric", level, metric, value, unit, kind, dict(attributes)))

    def attributes_recording(
        self,
        scope: ContextIdentifier,
        /,
        level: ObservabilityLevel,
        attributes: Mapping[str, ObservabilityAttribute],
    ) -> None:
        if "attributes" in self.failing:
            raise RuntimeError("attributes failed")

        self.calls.append(("attributes", level, dict(attributes)))

    def scope_entering(
        self,
        scope: ContextIdentifier,
        /,
        *,
        links: Sequence[ObservabilityLink],
    ) -> str:
        return UUID(int=0).hex

    def scope_exiting(
        self,
        scope: ContextIdentifier,
        /,
        *,
        exception: BaseException | None,
    ) -> None:
        pass

    def level_checking(self, scope: ContextIdentifier, /, level: ObservabilityLevel) -> bool:
        self.checks.append(level)
        return bool(self.kept)

    def observability(self) -> Observability:
        return Observability(
            trace_identifying=self.trace_identifying,
            log_recording=self.log_recording,
            event_recording=self.event_recording,
            metric_recording=self.metric_recording,
            attributes_recording=self.attributes_recording,
            scope_entering=self.scope_entering,
            scope_exiting=self.scope_exiting,
            level_checking=None if self.kept is None else self.level_checking,
        )


@mark.asyncio
@mark.parametrize("level", _LEVELS)
@mark.parametrize("threshold", (DEBUG, INFO, WARNING, ERROR))
async def test_logs_below_the_level_of_the_logger_are_discarded(
    logger: tuple[Logger, list[LogRecord]],
    level: ObservabilityLevel,
    threshold: int,
) -> None:
    instance, records = logger
    instance.setLevel(threshold)
    async with ctx.scope("root", observability=LoggerObservability(instance, debug_context=False)):
        _log(level, "gated message")

    assert ("gated message" in _messages(records)) == (level >= threshold)


@mark.asyncio
async def test_default_backend_follows_the_level_of_the_logger_of_the_scope(
    caplog: LogCaptureFixture,
) -> None:
    name: str = f"level-gate-default-{uuid4().hex}"
    instance: Logger = getLogger(name)
    instance.setLevel(WARNING)
    try:
        with caplog.at_level(DEBUG):
            async with ctx.scope(name):
                ctx.log_info("gated info")
                ctx.log_warning("gated warning")

        messages: str = "\n".join(record.getMessage() for record in caplog.records)
        assert "gated warning" in messages
        assert "gated info" not in messages

    finally:
        instance.setLevel(logging.NOTSET)


@mark.asyncio
async def test_level_set_after_entering_a_scope_applies_to_the_next_log(
    logger: tuple[Logger, list[LogRecord]],
) -> None:
    instance, records = logger
    instance.setLevel(WARNING)
    async with ctx.scope("root", observability=LoggerObservability(instance, debug_context=False)):
        ctx.log_info("gated one")
        instance.setLevel(DEBUG)  # lowered
        ctx.log_info("gated two")
        instance.setLevel(ERROR)  # raised
        ctx.log_info("gated three")
        ctx.log_warning("gated four")
        ctx.log_error("gated five")

    assert _messages(records) == ["gated two", "gated five"]


@mark.asyncio
async def test_level_set_after_entering_scopes_applies_to_nested_scopes(
    logger: tuple[Logger, list[LogRecord]],
) -> None:
    instance, records = logger
    instance.setLevel(WARNING)
    async with ctx.scope("root", observability=LoggerObservability(instance, debug_context=False)):
        async with ctx.scope("nested"):
            ctx.log_info("gated one")
            instance.setLevel(DEBUG)
            ctx.log_info("gated two")
            async with ctx.scope("deeper"):
                ctx.log_info("gated three")
                instance.setLevel(ERROR)
                ctx.log_info("gated four")

            ctx.log_info("gated five")
            instance.setLevel(INFO)

        ctx.log_info("gated six")  # back in the scope entered before the changes

    assert _messages(records) == ["gated two", "gated three", "gated six"]


@mark.asyncio
async def test_disabling_logging_discards_logs_and_is_undone_by_enabling(
    logger: tuple[Logger, list[LogRecord]],
    restored_disable: None,
) -> None:
    instance, records = logger
    async with ctx.scope("root", observability=LoggerObservability(instance, debug_context=False)):
        ctx.log_error("gated one")
        logging.disable(logging.CRITICAL)
        ctx.log_error("gated two")
        logging.disable(logging.NOTSET)
        ctx.log_error("gated three")
        logging.disable(logging.WARNING)  # up to the level inclusive
        ctx.log_warning("gated four")
        ctx.log_error("gated five")

    assert _messages(records) == ["gated one", "gated three", "gated five"]


@mark.asyncio
@mark.parametrize("kept", (True, False))
async def test_custom_function_level_checking_gates_logs_and_records(kept: bool) -> None:
    backend = _Backend(kept=kept)
    async with ctx.scope("root", observability=backend.observability()):
        ctx.log_info("message")
        ctx.record_info(event="event")
        ctx.record_info(metric="metric", value=1, kind="counter")
        ctx.record_info(attributes={"key": "value"})

    assert backend.checks == [ObservabilityLevel.INFO] * 4
    assert [call[0] for call in backend.calls] == (
        ["log", "event", "metric", "attributes"] if kept else []
    )


@mark.asyncio
async def test_custom_level_checking_is_asked_again_within_nested_scopes() -> None:
    backend = _Backend(kept=True)
    async with ctx.scope("root", observability=backend.observability()):
        ctx.log_warning("one")
        async with ctx.scope("nested"):
            ctx.log_error("two")
            backend.kept = False
            ctx.log_error("three")

        backend.kept = True
        ctx.log_debug("four")

    assert backend.checks == [
        ObservabilityLevel.WARNING,
        ObservabilityLevel.ERROR,
        ObservabilityLevel.ERROR,
        ObservabilityLevel.DEBUG,
    ]
    assert [call[2] for call in backend.calls] == ["one", "two", "four"]


@mark.asyncio
async def test_missing_level_checking_passes_everything_to_the_backend() -> None:
    backend = _Backend(kept=None)
    async with ctx.scope("root", observability=backend.observability()):
        for level in _LEVELS:
            _log(level, "message")
            _record_event(level, "event", {})

    assert backend.checks == []
    assert len(backend.calls) == 2 * len(_LEVELS)


@mark.asyncio
async def test_a_kept_record_performs_exactly_one_level_check() -> None:
    backend = _Backend(kept=True)
    async with ctx.scope("root", observability=backend.observability()):
        ctx.log_error("message")
        assert backend.checks == [ObservabilityLevel.ERROR]
        ctx.record_error(event="event")
        assert backend.checks == [ObservabilityLevel.ERROR] * 2
        ctx.record_error(metric="metric", value=1, kind="counter")
        assert backend.checks == [ObservabilityLevel.ERROR] * 3
        ctx.record_error(attributes={})
        assert backend.checks == [ObservabilityLevel.ERROR] * 4


@mark.asyncio
@mark.parametrize("level", _LEVELS)
async def test_logs_are_passed_on_as_received(level: ObservabilityLevel) -> None:
    backend = _Backend(kept=True)
    exception: RuntimeError | None = None if level == ObservabilityLevel.INFO else RuntimeError("x")
    async with ctx.scope("root", observability=backend.observability()):
        match level:
            case ObservabilityLevel.DEBUG:
                ctx.log_debug("message %s %s", 1, "two", exception=exception)

            case ObservabilityLevel.INFO:
                ctx.log_info("message %s %s", 1, "two")  # takes no exception

            case ObservabilityLevel.WARNING:
                ctx.log_warning("message %s %s", 1, "two", exception=exception)

            case ObservabilityLevel.ERROR:
                ctx.log_error("message %s %s", 1, "two", exception=exception)

    assert backend.calls == [("log", level, "message %s %s", (1, "two"), exception)]


@mark.asyncio
@mark.parametrize("level", _LEVELS)
@mark.parametrize("kept", (True, False))
async def test_events_are_passed_on_when_kept(level: ObservabilityLevel, kept: bool) -> None:
    backend = _Backend(kept=kept)
    async with ctx.scope("root", observability=backend.observability()):
        _record_event(level, "event", {"key": "value"})
        _record_event(level, "bare", {})

    assert backend.checks == [level] * 2
    assert backend.calls == (
        [("event", level, "event", {"key": "value"}), ("event", level, "bare", {})] if kept else []
    )


@mark.asyncio
@mark.parametrize("level", _LEVELS)
@mark.parametrize("kept", (True, False))
async def test_metrics_are_passed_on_when_kept(level: ObservabilityLevel, kept: bool) -> None:
    backend = _Backend(kept=kept)
    async with ctx.scope("root", observability=backend.observability()):
        _record_metric(level, "metric", 2.5, "ms", {"key": 1})
        _record_metric(level, "bare", 3, None, {})

    assert backend.checks == [level] * 2
    assert backend.calls == (
        [
            ("metric", level, "metric", 2.5, "ms", "counter", {"key": 1}),
            ("metric", level, "bare", 3, None, "counter", {}),
        ]
        if kept
        else []
    )


@mark.asyncio
@mark.parametrize("level", _LEVELS)
@mark.parametrize("kept", (True, False))
async def test_attributes_are_passed_on_when_kept(level: ObservabilityLevel, kept: bool) -> None:
    backend = _Backend(kept=kept)
    async with ctx.scope("root", observability=backend.observability()):
        _record_attributes(level, {"key": "value", "other": 1})

    assert backend.checks == [level]
    assert backend.calls == ([("attributes", level, {"key": "value", "other": 1})] if kept else [])


@mark.asyncio
async def test_recordings_without_attributes_pass_an_empty_mapping() -> None:
    backend = _Backend(kept=True)
    async with ctx.scope("root", observability=backend.observability()):
        ctx.record_info(event="event")
        ctx.record_info(metric="metric", value=1, kind="gauge")
        ctx.record_info(attributes={})

    assert backend.calls == [
        ("event", ObservabilityLevel.INFO, "event", {}),
        ("metric", ObservabilityLevel.INFO, "metric", 1, None, "gauge", {}),
        ("attributes", ObservabilityLevel.INFO, {}),
    ]


@mark.asyncio
async def test_recordings_with_the_default_backend_follow_the_level_of_the_logger(
    logger: tuple[Logger, list[LogRecord]],
) -> None:
    # events, metrics and attributes of the logger backend are logged at their level
    instance, records = logger
    instance.setLevel(WARNING)
    async with ctx.scope("root", observability=LoggerObservability(instance, debug_context=False)):
        ctx.record_info(event="gated info event")
        ctx.record_warning(event="gated warning event")
        instance.setLevel(DEBUG)
        ctx.record_debug(event="gated debug event")

    messages: str = "\n".join(_messages(records))
    assert "gated info event" not in messages
    assert "gated warning event" in messages
    assert "gated debug event" in messages


@mark.asyncio
@mark.parametrize(
    ("failing", "recorded", "message"),
    (
        ("event", lambda: ctx.record_info(event="event"), "Failed to record event: event"),
        (
            "metric",
            lambda: ctx.record_info(metric="metric", value=1, kind="counter"),
            "Failed to record metric: metric",
        ),
        (
            "attributes",
            lambda: ctx.record_info(attributes={"key": "value"}),
            "Failed to record attributes",
        ),
    ),
)
@mark.parametrize("kept", (True, None))
async def test_a_backend_failing_to_record_is_reported_as_an_error_log(
    failing: str,
    recorded: Callable[[], None],
    message: str,
    kept: bool | None,
) -> None:
    backend = _Backend(kept=kept, failing=(failing,))
    async with ctx.scope("root", observability=backend.observability()):
        recorded()  # does not propagate

    assert len(backend.calls) == 1
    kind, level, logged, args, exception = backend.calls[0]
    assert (kind, level, logged, args) == ("log", ObservabilityLevel.ERROR, message, ())
    assert isinstance(exception, RuntimeError)
    assert str(exception) == f"{failing} failed"
    # the report is checked as any other log
    assert backend.checks == ([ObservabilityLevel.INFO, ObservabilityLevel.ERROR] if kept else [])  # ty: ignore[truthiness-test-of-none-union]


@mark.asyncio
async def test_a_backend_failing_to_log_is_reported_to_the_root_logger(
    caplog: LogCaptureFixture,
) -> None:
    backend = _Backend(kept=None, failing=("log",))
    with caplog.at_level(DEBUG):
        async with ctx.scope("root", observability=backend.observability()):
            ctx.log_warning("not lost %s", 1)

    messages: list[str] = [
        record.getMessage() for record in caplog.records if record.name == "root"
    ]
    assert messages == [
        "Failed to log a message within observability system",
        "not lost 1",
    ]
    assert [record.levelno for record in caplog.records if record.name == "root"] == [
        ERROR,
        WARNING,
    ]


@mark.asyncio
async def test_a_backend_failing_to_record_and_to_log_does_not_propagate(
    caplog: LogCaptureFixture,
) -> None:
    backend = _Backend(kept=None, failing=("event", "log"))
    with caplog.at_level(DEBUG):
        async with ctx.scope("root", observability=backend.observability()):
            ctx.record_info(event="event")

    messages: list[str] = [record.getMessage() for record in caplog.records]
    assert "Failed to log a message within observability system" in messages
    assert "Failed to record event: event" in messages


@mark.asyncio
async def test_a_failing_level_binding_still_ends_the_scope_the_backend_saw_entered() -> None:
    entered: list[ContextIdentifier] = []
    exited: list[tuple[ContextIdentifier, BaseException | None]] = []

    class Failing:
        def __call__(self, scope: ContextIdentifier, /, level: ObservabilityLevel) -> bool:
            return True

        def binding(self, scope: ContextIdentifier, /) -> Never:
            raise RuntimeError("binding failed")

    def scope_entering(
        scope: ContextIdentifier,
        /,
        *,
        links: Sequence[ObservabilityLink],
    ) -> str:
        entered.append(scope)
        return UUID(int=0).hex

    def scope_exiting(
        scope: ContextIdentifier,
        /,
        *,
        exception: BaseException | None,
    ) -> None:
        exited.append((scope, exception))

    backend = _Backend(kept=True)
    observability = backend.observability()
    observability = Observability(
        trace_identifying=observability.trace_identifying,
        log_recording=observability.log_recording,
        event_recording=observability.event_recording,
        metric_recording=observability.metric_recording,
        attributes_recording=observability.attributes_recording,
        scope_entering=scope_entering,
        scope_exiting=scope_exiting,
        level_checking=Failing(),
    )
    with raises(RuntimeError, match="binding failed"):
        async with ctx.scope("root", observability=observability):
            pass  # not reached

    assert len(entered) == 1
    assert len(exited) == 1
    assert exited[0][0] == entered[0]
    assert isinstance(exited[0][1], RuntimeError)
    assert ContextObservability._context.get(None) is None  # noqa: SLF001


@mark.asyncio
async def test_the_public_record_takes_only_valid_combinations() -> None:
    backend = _Backend(kept=True)
    async with ctx.scope("root", observability=backend.observability()):
        ContextObservability.record(ObservabilityLevel.INFO, event="event")
        ContextObservability.record(
            ObservabilityLevel.INFO, metric="metric", value=1, kind="counter"
        )
        ContextObservability.record(ObservabilityLevel.INFO, attributes={"key": "value"})
        # an event with a metric, a metric without its value and nothing at all do not type check
        ContextObservability.record(ObservabilityLevel.INFO, event="event", metric="metric")  # ty: ignore[no-matching-overload]
        ContextObservability.record(ObservabilityLevel.INFO, metric="metric", kind="counter")  # ty: ignore[no-matching-overload]
        ContextObservability.record(ObservabilityLevel.INFO)  # ty: ignore[no-matching-overload]

    assert [call[0] for call in backend.calls][:3] == ["event", "metric", "attributes"]
