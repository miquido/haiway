from collections.abc import Callable, Mapping, Sequence
from contextvars import ContextVar, Token
from enum import IntEnum
from functools import partial
from logging import DEBUG as DEBUG_LOGGING
from logging import ERROR as ERROR_LOGGING
from logging import INFO as INFO_LOGGING
from logging import WARNING as WARNING_LOGGING
from logging import Logger, getLogger
from re import compile as compile_pattern
from time import monotonic
from types import TracebackType
from typing import (
    Annotated,
    Any,
    ClassVar,
    Final,
    Literal,
    NoReturn,
    Protocol,
    Self,
    final,
    overload,
    runtime_checkable,
)
from uuid import UUID

from haiway.attributes import State, Verifier
from haiway.context.identifier import ContextIdentifier, random_identifier
from haiway.context.types import ContextMissing
from haiway.types import Missing
from haiway.utils.formatting import escape_controls, format_log_message, format_str

__all__ = (
    "ContextObservability",
    "LoggerObservability",
    "Observability",
    "ObservabilityAttribute",
    "ObservabilityAttributesRecording",
    "ObservabilityEventRecording",
    "ObservabilityLevel",
    "ObservabilityLevelBinding",
    "ObservabilityLevelChecking",
    "ObservabilityLink",
    "ObservabilityLogRecording",
    "ObservabilityMetricKind",
    "ObservabilityMetricRecording",
    "ObservabilityScopeEntering",
    "ObservabilityScopeExiting",
    "ObservabilityTraceContextEncoding",
    "ObservabilityTraceIdentifying",
)


class ObservabilityLevel(IntEnum):
    # values from logging package
    ERROR = ERROR_LOGGING
    WARNING = WARNING_LOGGING
    INFO = INFO_LOGGING
    DEBUG = DEBUG_LOGGING


type ObservabilityAttribute = (
    Sequence[str]
    | Sequence[float]
    | Sequence[int]
    | Sequence[bool]
    | str
    | float
    | int
    | bool
    | Missing
    | None
)


@runtime_checkable
class ObservabilityTraceIdentifying(Protocol):
    """Resolve the trace the given scope belongs to.

    Implementations return one identifier per scope tree - the value a root
    creates and every scope nested below it inherits - so records made anywhere
    within a tree correlate, and concurrent trees stay apart. A scope the backend
    does not track has no trace to report and yields the all zero identifier.
    """

    def __call__(
        self,
        scope: ContextIdentifier,
        /,
    ) -> UUID: ...


@runtime_checkable
class ObservabilityTraceContextEncoding(Protocol):
    """Encode the current trace position for propagation to another service.

    Implementations return the carrier entries identifying the given scope
    within its trace - W3C ``traceparent`` and ``tracestate`` for an
    OpenTelemetry backend - to be attached to an outgoing request. A backend
    which has no trace position to hand out returns an empty mapping.
    """

    def __call__(
        self,
        scope: ContextIdentifier,
        /,
    ) -> Mapping[str, str]: ...


# a backend with no trace to report yields this instead of failing to resolve
# one - it renders as the all zero identifier tracing backends use for "none"
_NO_TRACE_ID: Final[UUID] = UUID(int=0)


def _no_trace_context(
    scope: ContextIdentifier,
    /,
) -> Mapping[str, str]:
    """Trace context of a backend which can not propagate one - always empty."""
    return {}


@runtime_checkable
class ObservabilityLevelChecking(Protocol):
    """
    Check whether recordings of a level within a scope would be kept.

    Asked before a log, event, metric or attributes are passed to the recording
    functions, so a discarded recording costs no formatting or argument passing.

    Parameters
    ----------
    scope : ContextIdentifier
        The scope of the recording.
    level : ObservabilityLevel
        The level of the recording.

    Returns
    -------
    bool
        ``False`` to skip the recording. ``True`` passes it on - the recording
        functions may still discard it.
    """

    def __call__(
        self,
        scope: ContextIdentifier,
        /,
        level: ObservabilityLevel,
    ) -> bool: ...


@runtime_checkable
class ObservabilityLevelBinding(Protocol):
    """
    Level checking which can be asked once for the check of a single scope.

    Implemented by an ``ObservabilityLevelChecking`` which resolves the scope to something
    it then asks for the level - binding does that part once, when the scope is entered,
    instead of with every recording. What it returns has to stay live: it is asked with
    every recording, so a level changed later is the one it answers with.
    """

    def binding(
        self,
        scope: ContextIdentifier,
        /,
    ) -> Callable[[ObservabilityLevel], bool]: ...


@runtime_checkable
class ObservabilityLogRecording(Protocol):
    def __call__(
        self,
        scope: ContextIdentifier,
        /,
        level: ObservabilityLevel,
        message: str,
        *args: Any,
        exception: BaseException | None,
    ) -> None: ...


@runtime_checkable
class ObservabilityEventRecording(Protocol):
    def __call__(
        self,
        scope: ContextIdentifier,
        /,
        level: ObservabilityLevel,
        *,
        event: str,
        attributes: Mapping[str, ObservabilityAttribute],
    ) -> None: ...


type ObservabilityMetricKind = Literal["counter", "histogram", "gauge"]


@runtime_checkable
class ObservabilityMetricRecording(Protocol):
    def __call__(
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
    ) -> None: ...


@runtime_checkable
class ObservabilityAttributesRecording(Protocol):
    def __call__(
        self,
        scope: ContextIdentifier,
        /,
        level: ObservabilityLevel,
        attributes: Mapping[str, ObservabilityAttribute],
    ) -> None: ...


# W3C Trace Context Level 1, section 3.2.2 - traceparent of version 00 only, with
# non-zero trace and parent identifiers
_TRACEPARENT_PATTERN: Final = compile_pattern(
    r"00-(?!0{32}-)[0-9a-f]{32}-(?!0{16}-)[0-9a-f]{16}-[0-9a-f]{2}"
)
# W3C Trace Context Level 1, section 3.3.1 - limits of tracestate, empty list-members
# included in the count, and the whole length bounded by the largest list the
# grammar allows: 32 members of a key, "=" and a value, 31 separators of a comma and
# at most one space or tab on each side
_TRACESTATE_MEMBERS_LIMIT: Final[int] = 32
_TRACESTATE_ITEM_LIMIT: Final[int] = 256
_TRACESTATE_LENGTH_LIMIT: Final[int] = (
    _TRACESTATE_MEMBERS_LIMIT * (2 * _TRACESTATE_ITEM_LIMIT + 1)
    + (_TRACESTATE_MEMBERS_LIMIT - 1) * 3
)
_TRACE_CONTEXT_KEYS: Final[frozenset[str]] = frozenset(("traceparent", "tracestate"))


def _is_tracestate_bounded(
    tracestate: str,
    /,
) -> bool:
    if len(tracestate) > _TRACESTATE_LENGTH_LIMIT:
        return False

    members: list[str] = tracestate.split(",")
    if len(members) > _TRACESTATE_MEMBERS_LIMIT:
        return False

    for raw_member in members:
        member: str = raw_member.strip(" \t")
        if not member:
            continue  # an empty list-member is allowed, though it counts

        key, separator, value = member.partition("=")
        if (
            not separator
            or not key
            or len(key) > _TRACESTATE_ITEM_LIMIT
            or len(value) > _TRACESTATE_ITEM_LIMIT
        ):
            return False

    return True


def _is_trace_context_bounded(
    trace_context: Mapping[str, str],
    /,
) -> bool:
    if not trace_context.keys() <= _TRACE_CONTEXT_KEYS:
        return False

    for key, value in trace_context.items():
        if key == "traceparent":
            if _TRACEPARENT_PATTERN.fullmatch(value) is None:
                return False

        elif not _is_tracestate_bounded(value):
            return False

    return True


def _verify_trace_context(
    value: Mapping[str, str],
) -> Mapping[str, str]:
    if not _is_trace_context_bounded(value):
        raise ValueError(
            "Trace context has to hold only traceparent of version 00 and tracestate "
            "within W3C Trace Context Level 1 limits"
        )

    return value


@final
class ObservabilityLink(State):
    """
    Position of a scope within its trace, to be linked from a scope of another trace.

    Parameters
    ----------
    trace_id : UUID
        Identifier of the trace of the linked scope.
    scope_id : UUID
        Identifier of the linked scope.
    trace_context : Mapping[str, str]
        Trace position encoded by the observability backend of the linked scope. Holds
        only W3C ``traceparent`` of version 00 and ``tracestate`` within the limits of
        W3C Trace Context Level 1, can be empty. A value outside of them is rejected
        with ``ValueError`` on construction and decoding.
    """

    trace_id: UUID
    scope_id: UUID
    trace_context: Annotated[Mapping[str, str], Verifier(_verify_trace_context)]

    @classmethod
    def current(cls) -> Self:
        """
        Capture the link to the current scope.

        Returns
        -------
        ObservabilityLink
            Link to the current scope. Its ``trace_context`` is the one of the
            observability backend when it holds only ``traceparent`` and ``tracestate``
            within W3C limits, otherwise it is empty and a warning is logged without
            the values.

        Raises
        ------
        ContextMissing
            When called outside of any scope.
        """
        scope: ContextIdentifier = ContextIdentifier.current()
        trace_id: UUID = UUID(hex=ContextObservability.trace_id())
        trace_context: Mapping[str, str] = ContextObservability.trace_context()
        if not _is_trace_context_bounded(trace_context):
            ContextObservability.record_log(
                ObservabilityLevel.WARNING,
                "Trace context is outside the stored origin limits, linking with ids alone",
                exception=None,
            )
            trace_context = {}

        return cls(
            trace_id=trace_id,
            scope_id=scope.scope_id,
            trace_context=trace_context,
        )


@runtime_checkable
class ObservabilityScopeEntering(Protocol):
    """Begin recording the given scope and report the trace it belongs to.

    The returned value is what ``ctx.scope(...)`` yields when entered, and has to
    match what ``ObservabilityTraceIdentifying`` resolves within the same scope -
    unpadded lowercase hex of that identifier.

    A scope entered with links starts a new trace and refers to the linked scopes of
    other traces, such as the try of a job linked to the scope which spawned it.
    A scope entered without links is entered with an empty sequence.
    """

    def __call__(
        self,
        scope: ContextIdentifier,
        /,
        *,
        links: Sequence[ObservabilityLink],
    ) -> str: ...


@runtime_checkable
class ObservabilityScopeExiting(Protocol):
    def __call__(
        self,
        scope: ContextIdentifier,
        /,
        *,
        exception: BaseException | None,
    ) -> None: ...


@final
class Observability:  # avoiding State inheritance to prevent propagation as scope state
    __slots__ = (
        "attributes_recording",
        "event_recording",
        "level_checking",
        "log_recording",
        "metric_recording",
        "scope_entering",
        "scope_exiting",
        "trace_context_encoding",
        "trace_identifying",
    )

    def __init__(
        self,
        trace_identifying: ObservabilityTraceIdentifying,
        log_recording: ObservabilityLogRecording,
        metric_recording: ObservabilityMetricRecording,
        event_recording: ObservabilityEventRecording,
        attributes_recording: ObservabilityAttributesRecording,
        scope_entering: ObservabilityScopeEntering,
        scope_exiting: ObservabilityScopeExiting,
        # optional - a backend with no trace position to hand out propagates nothing
        trace_context_encoding: ObservabilityTraceContextEncoding | None = None,
        # optional - without it every recording is passed on
        level_checking: ObservabilityLevelChecking | None = None,
    ) -> None:
        self.trace_identifying: ObservabilityTraceIdentifying
        assert isinstance(trace_identifying, ObservabilityTraceIdentifying)  # nosec: B101
        object.__setattr__(
            self,
            "trace_identifying",
            trace_identifying,
        )
        self.log_recording: ObservabilityLogRecording
        assert isinstance(log_recording, ObservabilityLogRecording)  # nosec: B101
        object.__setattr__(
            self,
            "log_recording",
            log_recording,
        )
        self.metric_recording: ObservabilityMetricRecording
        assert isinstance(metric_recording, ObservabilityMetricRecording)  # nosec: B101
        object.__setattr__(
            self,
            "metric_recording",
            metric_recording,
        )
        self.event_recording: ObservabilityEventRecording
        assert isinstance(event_recording, ObservabilityEventRecording)  # nosec: B101
        object.__setattr__(
            self,
            "event_recording",
            event_recording,
        )
        self.attributes_recording: ObservabilityAttributesRecording
        assert isinstance(attributes_recording, ObservabilityAttributesRecording)  # nosec: B101
        object.__setattr__(
            self,
            "attributes_recording",
            attributes_recording,
        )
        self.scope_entering: ObservabilityScopeEntering
        assert isinstance(scope_entering, ObservabilityScopeEntering)  # nosec: B101
        object.__setattr__(
            self,
            "scope_entering",
            scope_entering,
        )
        self.scope_exiting: ObservabilityScopeExiting
        assert isinstance(scope_exiting, ObservabilityScopeExiting)  # nosec: B101
        object.__setattr__(
            self,
            "scope_exiting",
            scope_exiting,
        )
        self.trace_context_encoding: ObservabilityTraceContextEncoding
        assert trace_context_encoding is None or isinstance(  # nosec: B101
            trace_context_encoding, ObservabilityTraceContextEncoding
        )
        object.__setattr__(
            self,
            "trace_context_encoding",
            trace_context_encoding if trace_context_encoding is not None else _no_trace_context,
        )
        self.level_checking: ObservabilityLevelChecking | None
        assert level_checking is None or isinstance(  # nosec: B101
            level_checking, ObservabilityLevelChecking
        )
        object.__setattr__(
            self,
            "level_checking",
            level_checking,
        )

    def __setattr__(
        self,
        name: str,
        value: Any,
    ) -> NoReturn:
        raise AttributeError(
            f"Can't modify immutable {self.__class__.__qualname__}"
            f" attribute - '{name}' cannot be modified"
        )

    def __delattr__(
        self,
        name: str,
    ) -> NoReturn:
        raise AttributeError(
            f"Can't modify immutable {self.__class__.__qualname__}"
            f" attribute - '{name}' cannot be deleted"
        )


class ScopeStore:
    __slots__ = (
        "_completed",
        "_exited",
        "_prefix",
        "entered",
        "identifier",
        "logger",
        "nested",
        "pending",
        "store",
        "trace_hex",
        "trace_id",
    )

    def __init__(
        self,
        identifier: ContextIdentifier,
        /,
        trace_id: UUID,
        trace_hex: str,
        logger: Logger,
    ) -> None:
        self.identifier: ContextIdentifier = identifier
        # identifies the whole scope tree - nested scopes inherit the one created
        # by their root, so concurrent trees are told apart the same way they are
        # under a tracing backend
        self.trace_id: UUID = trace_id
        # unpadded hex is the form trace backends expect, and it is what every
        # record within the scope is prefixed with - rendered once for the tree,
        # by its root, and inherited with the trace
        self.trace_hex: str = trace_hex
        self._prefix: str | None = None
        # resolved per tree, so concurrent roots keep their own logger
        self.logger: Logger = logger
        # only populated when a summary is going to be rendered - the tree is
        # what keeps completed scopes alive until their root reports it
        self.nested: list[ScopeStore] = []
        self.entered: float = monotonic()
        self._exited: float | None = None
        self._completed: float | None = None
        # nested scopes entered but not completed yet - the scope may only
        # complete once all of them did, which can happen much later when a
        # nested scope outlives this one. counting them keeps the completion
        # check constant time instead of walking the whole subtree
        self.pending: int = 0
        self.store: list[str] = []

    @property
    def prefix(self) -> str:
        # every record produced within the scope carries the same prefix, so it is
        # rendered once, and only when something is actually recorded
        prefix: str | None = self._prefix
        if prefix is None:
            prefix = f"[{self.trace_hex}] {self.identifier.unique_name}"
            self._prefix = prefix

        return prefix

    @property
    def time(self) -> float:
        return (self._completed or monotonic()) - self.entered

    def exit(self) -> None:
        assert self._exited is None  # nosec: B101
        self._exited = monotonic()

    def try_complete(self) -> bool:
        if self._exited is None:
            return False  # not exited, not elegible for completion yet

        if self._completed is not None:
            return False  # already completed

        if self.pending:
            return False  # nested not completed

        self._completed = monotonic()

        return True  # successfully completed


@final
class _LoggerLevelChecking:
    __slots__ = ("_scopes",)

    def __init__(
        self,
        scopes: Mapping[int, ScopeStore],
    ) -> None:
        self._scopes: Mapping[int, ScopeStore] = scopes

    def __call__(
        self,
        scope: ContextIdentifier,
        /,
        level: ObservabilityLevel,
    ) -> bool:
        store: ScopeStore | None = self._scopes.get(scope.scope_id.int)
        return store is not None and store.logger.isEnabledFor(level)

    def binding(
        self,
        scope: ContextIdentifier,
        /,
    ) -> Callable[[ObservabilityLevel], bool]:
        store: ScopeStore | None = self._scopes.get(scope.scope_id.int)
        if store is None:
            return _nothing_kept

        # the logger answers with its level of the moment, so one changed later applies
        return store.logger.isEnabledFor


def _nothing_kept(
    level: ObservabilityLevel,
    /,
) -> bool:
    return False


def LoggerObservability(  # noqa: C901, PLR0915
    logger: Logger | None = None,
    /,
    *,
    debug_context: bool = __debug__,
) -> Observability:
    """
    Create an Observability implementation backed by a standard Python logger.

    This is the implementation Haiway falls back to when no observability was
    provided for a scope, and the one used when a ``Logger`` is provided instead
    of an ``Observability``.

    Parameters
    ----------
    logger: Logger | None
        The logger to use for recording observability data. If None, a logger is
        created based on the name of each root scope entered.
    debug_context: bool
        Whether to retain each scope tree and render a hierarchical summary of it
        when its root completes. Defaults to True in debug mode (__debug__) and
        False otherwise. Turning it off also stops the tree from being retained,
        leaving only the scopes which are still live tracked.

    Returns
    -------
    Observability
        An Observability implementation writing through the given logger.

    Notes
    -----
    Scope lifecycle - entering, exiting and the resulting duration - is recorded
    at DEBUG, since it describes the shape of the execution rather than what the
    application did. Logs, events, metrics and attributes are recorded at the
    level their call site asked for. A scope exiting with a regular exception is
    reported at ERROR; cancellation is not, being routine control flow under
    structured concurrency.

    A single instance may back several independent scope trees, including
    concurrent ones, as long as they run on one event loop. Each tree gets its
    own trace identifier, and is summarized and released on its own. Sharing one
    instance across threads is not supported - create one per loop instead.

    A scope completes only once every scope nested below it completed, which
    keeps parent-child lifetimes intact regardless of the order they finish in.
    The duration reported is the one of the scope itself, not of its longest
    descendant.
    """
    # keyed by the raw integer of the scope UUID - hashing an int is done in C,
    # while hashing a UUID goes through a Python level `__hash__` on every lookup
    scopes: dict[int, ScopeStore] = {}

    def trace_identifying(
        scope: ContextIdentifier,
        /,
    ) -> UUID:
        store: ScopeStore | None = scopes.get(scope.scope_id.int)
        if store is None:
            # an untracked scope belongs to no tree known here - reporting the
            # zero identifier keeps resolving one from failing, the same way
            # recording within such a scope is skipped instead of raising
            return _NO_TRACE_ID

        return store.trace_id

    level_checking: _LoggerLevelChecking = _LoggerLevelChecking(scopes)

    def log_recording(
        scope: ContextIdentifier,
        /,
        level: ObservabilityLevel,
        message: str,
        *args: Any,
        exception: BaseException | None,
    ) -> None:
        store: ScopeStore | None = scopes.get(scope.scope_id.int)
        if store is None:
            return  # skip without store

        if not store.logger.isEnabledFor(level):
            return  # skip formatting when the record would be discarded

        # the message is interpolated and escaped before the prefix is added, so
        # neither its arguments nor its content can alter the resulting record
        store.logger.log(
            level,
            f"{store.prefix} {format_log_message(message, args)}",
            exc_info=exception,
        )

    def event_recording(
        scope: ContextIdentifier,
        /,
        level: ObservabilityLevel,
        *,
        event: str,
        attributes: Mapping[str, ObservabilityAttribute],
    ) -> None:
        store: ScopeStore | None = scopes.get(scope.scope_id.int)
        if store is None:
            return  # skip without store

        if not debug_context and not store.logger.isEnabledFor(level):
            return  # nothing to summarize and nothing to write - skip formatting

        event_str: str = f"Event: {escape_controls(event)} {format_str(attributes)}"
        if debug_context:  # store only for summary
            store.store.append(event_str)

        store.logger.log(
            level,
            f"{store.prefix} {event_str}",
        )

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
        store: ScopeStore | None = scopes.get(scope.scope_id.int)
        if store is None:
            return  # skip without store

        if not debug_context and not store.logger.isEnabledFor(level):
            return  # nothing to summarize and nothing to write - skip formatting

        metric_name: str = escape_controls(metric)
        metric_unit: str = escape_controls(unit) if unit else ""
        metric_str: str
        if attributes:
            metric_str = f"Metric: {metric_name} = {value} {metric_unit}\n{format_str(attributes)}"

        else:
            metric_str = f"Metric: {metric_name} = {value} {metric_unit}"

        if debug_context:  # store only for summary
            store.store.append(metric_str)

        store.logger.log(
            level,
            f"{store.prefix} {metric_str}",
        )

    def attributes_recording(
        scope: ContextIdentifier,
        /,
        level: ObservabilityLevel,
        attributes: Mapping[str, ObservabilityAttribute],
    ) -> None:
        if not attributes:
            return  # skip empty

        store: ScopeStore | None = scopes.get(scope.scope_id.int)
        if store is None:
            return  # skip without store

        if not debug_context and not store.logger.isEnabledFor(level):
            return  # nothing to summarize and nothing to write - skip formatting

        attributes_str: str = f"Attributes: {format_str(attributes)}"
        if debug_context:  # store only for summary
            store.store.append(attributes_str)

        store.logger.log(
            level,
            f"{store.prefix} {attributes_str}",
        )

    def scope_entering(
        scope: ContextIdentifier,
        /,
        *,
        links: Sequence[ObservabilityLink],
    ) -> str:
        assert scope.scope_id.int not in scopes  # nosec: B101
        # a root scope is its own parent, so the lookup misses and it starts a
        # tree of its own. it also misses for a nested scope entered after the
        # scope it belongs to already completed
        parent: ScopeStore | None = scopes.get(scope.parent_id.int)
        store: ScopeStore
        if parent is not None and not links:  # one trace per tree - everything below a root
            # inherits it, unless the scope is linked to another trace
            store = ScopeStore(
                scope,
                trace_id=parent.trace_id,
                trace_hex=parent.trace_hex,
                logger=parent.logger,
            )

        else:  # a root starts it
            trace_id: UUID = random_identifier()
            store = ScopeStore(
                scope,
                trace_id=trace_id,
                trace_hex=trace_id.hex,
                logger=(parent.logger if parent is not None else None)
                or logger
                or getLogger(scope.name),
            )

        if parent is not None:
            if debug_context:  # retain the tree only to summarize it
                parent.nested.append(store)

            parent.pending += 1

        scopes[scope.scope_id.int] = store
        if store.logger.isEnabledFor(ObservabilityLevel.DEBUG):
            store.logger.log(
                ObservabilityLevel.DEBUG,
                f"{store.prefix} Entering scope: {scope.name}",
            )

        if links and store.logger.isEnabledFor(ObservabilityLevel.INFO):
            store.logger.log(
                ObservabilityLevel.INFO,
                f"{store.prefix} Linked to: "
                + ", ".join(
                    f"trace {link.trace_id.hex} scope {link.scope_id.hex}" for link in links
                ),
            )

        return store.trace_hex

    def record_completion(
        store: ScopeStore,
        /,
    ) -> None:
        debug_enabled: bool = store.logger.isEnabledFor(ObservabilityLevel.DEBUG)
        if not debug_context and not debug_enabled:
            return  # nothing to summarize and nothing to write - skip formatting

        if debug_enabled:
            store.logger.log(
                ObservabilityLevel.DEBUG,
                f"{store.prefix} Exiting scope: {store.identifier.name}",
            )

        metric_str: str = f"Metric - scope_time:{store.time:.3f}s"
        if debug_context:  # store only for summary
            store.store.append(metric_str)

        if debug_enabled:
            store.logger.log(
                ObservabilityLevel.DEBUG,
                f"{store.prefix} {metric_str}",
            )

    def scope_exiting(
        scope: ContextIdentifier,
        /,
        *,
        exception: BaseException | None,
    ) -> None:
        store: ScopeStore | None = scopes.get(scope.scope_id.int)
        if store is None:
            return  # skip without store

        store.exit()
        # only regular exceptions are failures - cancellation is routine control
        # flow under structured concurrency and reporting it would bury the rest
        if isinstance(exception, Exception):
            error_str: str = f"Scope error: {escape_controls(str(exception))}"
            if debug_context:  # store only for summary
                store.store.append(error_str)

            store.logger.log(
                ObservabilityLevel.ERROR,
                f"{store.prefix} {error_str}",
                exc_info=exception,
            )

        # complete the scope and every ancestor which was waiting for it
        while store.try_complete():
            identifier: ContextIdentifier = store.identifier
            record_completion(store)

            # a root scope is its own parent, so the lookup finds itself
            parent: ScopeStore | None = scopes.get(identifier.parent_id.int)
            # a completed scope is never recorded into again - unlink it here,
            # the summary reaches it through the tree its root retained
            del scopes[identifier.scope_id.int]
            if parent is None or parent is store:
                if debug_context:
                    store.logger.log(
                        ObservabilityLevel.DEBUG,
                        f"Observability summary:\n{_tree_summary(store)}",
                    )

                break

            parent.pending -= 1
            store = parent

    return Observability(
        trace_identifying=trace_identifying,
        log_recording=log_recording,
        event_recording=event_recording,
        metric_recording=metric_recording,
        attributes_recording=attributes_recording,
        scope_entering=scope_entering,
        scope_exiting=scope_exiting,
        # a debug context summarizes every recording, whatever its level
        level_checking=None if debug_context else level_checking,
    )


def _tree_summary(scope_store: ScopeStore) -> str:
    """Render a scope and everything nested below it as an indented tree."""
    elements: list[str] = [f"┍━ {scope_store.identifier.name} [{scope_store.identifier.scope_id}]:"]
    for element in scope_store.store:
        if not element:
            continue  # skip empty

        elements.append(f"┝ {element.replace('\n', '\n|  ')}")

    for nested in scope_store.nested:
        nested_summary: str = _tree_summary(nested)

        elements.append(f"|  {nested_summary.replace('\n', '\n|  ')}")

    return "\n".join(elements) + "\n┕━"


@final
class ContextObservability:
    @classmethod
    def scope(
        cls,
        scope: ContextIdentifier,
        /,
        *,
        observability: Observability | Logger | None,
        links: Sequence[ObservabilityLink] = (),
    ) -> Self:
        if observability is None:
            # read without raising - a root scope has no observability around it
            current: Self | None = cls._context.get(None)
            if current is not None:  # inherit the one of the current scope
                return cls(
                    scope=scope,
                    observability=current.observability,
                    links=links,
                )

            else:  # create default logger observability on missing
                return cls(
                    scope=scope,
                    observability=LoggerObservability(
                        getLogger(scope.name),
                        debug_context=False,
                    ),
                    links=links,
                )

        elif isinstance(observability, Logger):
            return cls(
                scope=scope,
                observability=LoggerObservability(
                    observability,
                    debug_context=False,
                ),
                links=links,
            )

        else:
            return cls(
                scope=scope,
                observability=observability,
                links=links,
            )

    @classmethod
    def trace_id(cls) -> str:
        context: Self | None = cls._context.get(None)
        if context is None:
            raise ContextMissing("Context observability requested but not defined!") from None

        try:  # catch exceptions - we don't want to blow up on observability
            # unpadded hex rather than the dashed UUID form - it is what a trace
            # backend displays and queries by, so the value pastes straight into
            # one
            return context.observability.trace_identifying(ContextIdentifier.current()).hex

        except Exception as exc:
            cls.record_log(
                ObservabilityLevel.ERROR,
                "Failed to resolve trace identifier",
                exception=exc,
            )
            # the zero identifier is the contracted value for a trace which can
            # not be reported - resolving one never fails a caller
            return _NO_TRACE_ID.hex

    @classmethod
    def trace_context(cls) -> Mapping[str, str]:
        """Encode the current trace position for propagation to another service.

        Returns
        -------
        Mapping[str, str]
            Carrier entries identifying the current scope within its trace, to
            be attached to an outgoing request. Empty when there is no context,
            when the observability backend can not encode one, or when encoding
            failed - propagation is best effort and never fails a request.
        """
        current: Self | None = cls._context.get(None)
        if current is None:
            return {}  # no observability out of context - nothing to propagate

        try:  # catch exceptions - we don't want to blow up on observability
            return current.observability.trace_context_encoding(current._scope)

        except Exception as exc:
            cls.record_log(
                ObservabilityLevel.ERROR,
                "Failed to encode trace context",
                exception=exc,
            )
            return {}

    @classmethod
    def record_log(
        cls,
        level: ObservabilityLevel,
        message: str,
        # a tuple rather than *args - passed on as received, without repacking
        args: tuple[Any, ...] = (),
        /,
        *,
        exception: BaseException | None,
    ) -> None:
        current: Self | None = cls._context.get(None)
        if current is None:  # fallback for access out of context
            root: Logger = getLogger()
            if root.isEnabledFor(level):  # don't format what is discarded
                root.log(
                    level,
                    format_log_message(message, args),
                    exc_info=exception,
                )

            return

        try:
            keeping: Callable[[ObservabilityLevel], bool] | None = current._keeping
            if keeping is not None and not keeping(level):
                return  # discarded by the backend

            current.observability.log_recording(
                current._scope,
                level,
                message,
                *args,
                exception=exception,
            )

        # catch exceptions - we don't want to blow up on observability
        except Exception as exc:
            logger: Logger = getLogger()
            logger.log(
                ObservabilityLevel.ERROR,
                "Failed to log a message within observability system",
                exc_info=exc,
            )
            logger.log(
                level,
                format_log_message(message, args),
                exc_info=exception,
            )

    @overload
    @classmethod
    def record(
        cls,
        level: ObservabilityLevel,
        /,
        *,
        attributes: Mapping[str, ObservabilityAttribute],
    ) -> None: ...

    @overload
    @classmethod
    def record(
        cls,
        level: ObservabilityLevel,
        /,
        *,
        event: str,
        attributes: Mapping[str, ObservabilityAttribute] | None = None,
    ) -> None: ...

    @overload
    @classmethod
    def record(
        cls,
        level: ObservabilityLevel,
        /,
        *,
        metric: str,
        value: float | int,
        unit: str | None = None,
        kind: ObservabilityMetricKind,
        attributes: Mapping[str, ObservabilityAttribute] | None = None,
    ) -> None: ...

    @classmethod
    def record(
        cls,
        level: ObservabilityLevel,
        /,
        *,
        event: str | None = None,
        metric: str | None = None,
        value: float | int | None = None,
        unit: str | None = None,
        kind: ObservabilityMetricKind | None = None,
        attributes: Mapping[str, ObservabilityAttribute] | None = None,
    ) -> None:
        # one record path for events, metrics and attributes - the overloads keep the
        # public combinations valid, the implementation only dispatches
        current: Self | None = cls._context.get(None)
        if current is None:
            return  # no observability out of context - nothing to record within

        try:  # catch exceptions - we don't want to blow up on observability
            keeping: Callable[[ObservabilityLevel], bool] | None = current._keeping
            if keeping is not None and not keeping(level):
                return  # discarded by the backend - before anything is passed on

            if event is not None:
                assert metric is None  # nosec: B101
                current.observability.event_recording(
                    current._scope,
                    level=level,
                    event=event,
                    attributes=attributes or {},
                )

            elif metric is not None:
                assert value is not None  # nosec: B101
                assert kind is not None  # nosec: B101
                current.observability.metric_recording(
                    current._scope,
                    level=level,
                    metric=metric,
                    value=value,
                    unit=unit,
                    kind=kind,
                    attributes=attributes or {},
                )

            else:
                current.observability.attributes_recording(
                    current._scope,
                    level=level,
                    attributes=attributes or {},
                )

        except Exception as exc:
            failure: str
            if event is not None:
                failure = f"Failed to record event: {event}"

            elif metric is not None:
                failure = f"Failed to record metric: {metric}"

            else:
                failure = "Failed to record attributes"

            cls.record_log(
                ObservabilityLevel.ERROR,
                failure,
                exception=exc,
            )

    _context: ClassVar[ContextVar[Self]] = ContextVar("ContextObservability")
    __slots__ = (
        "_keeping",
        "_links",
        "_scope",
        "_token",
        "observability",
    )

    def __init__(
        self,
        scope: ContextIdentifier,
        observability: Observability,
        links: Sequence[ObservabilityLink] = (),
    ) -> None:
        self.observability: Observability = observability
        self._scope: ContextIdentifier = scope
        self._links: Sequence[ObservabilityLink] = links
        self._token: Token[ContextObservability] | None = None
        # the level check of the backend resolved for this scope when it is entered - until
        # then, and without one, every recording is passed on to the backend
        self._keeping: Callable[[ObservabilityLevel], bool] | None = None

    def __enter__(self) -> str:
        assert self._token is None, "Context reentrance is not allowed"  # nosec: B101
        self._token = ContextObservability._context.set(self)
        entered: str
        try:
            entered = self.observability.scope_entering(self._scope, links=self._links)

        except BaseException:
            # __exit__ is never called when __enter__ raises, so the context
            # variable has to be restored here to avoid leaking this scope
            ContextObservability._context.reset(self._token)
            self._token = None
            raise

        try:
            checking: ObservabilityLevelChecking | None = self.observability.level_checking
            if checking is None:
                self._keeping = None

            elif isinstance(checking, ObservabilityLevelBinding):
                self._keeping = checking.binding(self._scope)

            else:
                self._keeping = partial(checking, self._scope)

            return entered

        except BaseException as exc:
            # the backend was told the scope started, so it has to learn it ended
            try:
                ContextObservability._context.reset(self._token)

            finally:
                self._token = None
                try:
                    self.observability.scope_exiting(self._scope, exception=exc)

                except Exception as failure:
                    ContextObservability.record_log(
                        ObservabilityLevel.ERROR,
                        "Failed to properly exit observability scope",
                        exception=failure,
                    )

            raise

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        assert self._token is not None, "Unbalanced context enter/exit"  # nosec: B101
        try:
            ContextObservability._context.reset(self._token)

        finally:  # the backend has to learn the scope ended even when the reset fails
            self._token = None
            try:
                self.observability.scope_exiting(
                    self._scope,
                    exception=exc_val,
                )

            except Exception as exc:
                ContextObservability.record_log(
                    ObservabilityLevel.ERROR,
                    "Failed to properly exit observability scope",
                    exception=exc,
                )
