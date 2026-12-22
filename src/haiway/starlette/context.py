from collections.abc import AsyncGenerator, Collection, Iterable, Mapping, Sequence
from contextlib import (
    AbstractAsyncContextManager,
    AbstractContextManager,
    asynccontextmanager,
    nullcontext,
)
from logging import Logger, getLogger
from typing import Final, NamedTuple, final

from starlette.applications import Starlette
from starlette.types import Scope

from haiway.attributes import State
from haiway.context import (
    ContextMissing,
    ContextPresets,
    Disposable,
    Disposables,
    Observability,
)
from haiway.context.access import ctx
from haiway.context.jobs.access import Jobs
from haiway.context.jobs.memory import InMemoryJobsStore
from haiway.context.jobs.runtime import JobsBinding
from haiway.context.jobs.store import JobsStore
from haiway.context.observability import LoggerObservability
from haiway.starlette.trace import request_trace_context
from haiway.starlette.types import ObservabilityPreparing

__all__ = ("ServerContext",)


# the root logger rather than the scope name based default of `ctx.scope` - scope
# names carry the request path, and requesting a logger per distinct path leaks one
# into the logging registry for each of them. Named rather than root it would be a
# logger created on import, which `setup_logging` disables along with every other
# logger predating it - silently dropping everything recorded through it
DEFAULT_LOGGER: Final[Logger] = getLogger()


@final
class _Declared(NamedTuple):
    pass


@final
class _Preparing(NamedTuple):
    # claimed by a lifespan, its disposables are being prepared
    pass


@final
class _Prepared(NamedTuple):
    # the state is ready, the jobs runtime is being started
    state: Sequence[State]


@final
class _Serving(NamedTuple):
    state: Sequence[State]
    binding: JobsBinding


@final
class _Closed(NamedTuple):
    state: Sequence[State]


@final
class ServerContext:
    """Application wide context of a Starlette application.

    Declares what the context of a request looks like - which state it carries
    and how it is observed - and owns the resources that state is built from.
    Two parts of an application use it:

    - ``lifespan`` prepares the application disposables on startup and releases
      them on shutdown, so it has to be installed as the application lifespan.
    - ``ContextMiddleware`` enters a context scope for each request, using the
      state prepared by that lifespan.

    Both are wired automatically by ``application()``; installing them by hand
    is what allows an existing application - a FastAPI one, for instance - to be
    plugged into Haiway.

    Parameters
    ----------
    *state : State | None
        State propagated into every request scope. Suitable for state which is
        immutable and needs no cleanup - a client bound to a resource belongs in
        ``disposables`` instead. ``None`` values are ignored, which keeps a
        conditionally provided element from requiring a branch. Takes precedence
        over the state prepared by ``disposables`` on conflict.
    disposables : Iterable[Disposable | None]
        Disposables owned by the application, prepared on startup. State they
        produce is propagated into every request scope and the resources behind
        it are released on shutdown. ``None`` values are ignored the same way
        the declared state is. Requires ``lifespan`` to be installed as the
        application lifespan.
    presets : Iterable[ContextPresets]
        Context presets made available within request scopes, allowing a request
        handler to enter a nested scope by preset name, and to the jobs: a preset named
        after a job prepares the scope of each of its tries.
    observability : Observability | Logger | ObservabilityPreparing
        Observability backend recording request scopes and the tries of the jobs
        the runtime of the lifespan runs. A callable is invoked per request with
        the W3C trace context the request carries, which is what continues the
        trace of the caller instead of starting a new one -
        ``OpenTelemetry.observability`` implements it as it is. It is invoked per
        try as well, with no trace context, so each try starts a trace of its own
        linked to the scope which spawned the job. A single backend
        instance is used as provided, which records requests as their own traces.
        A ``Logger`` is turned into a logging backend of its own for each
        request and each try, so what one recorded is released along with it - a backend
        shared by every request retains the scopes of those which never
        completed, an abandoned generator among them, for as long as the
        application runs.
        Defaults to logging through the root logger - for the tries as well,
        which without it log through a logger named after the job - which is where a logging
        setup always applies - a named one of ours would be silenced by a
        ``setup_logging`` call made after this module was imported.
    jobs_store : JobsStore | None
        Store of the jobs runtime, an ``InMemoryJobsStore`` of the context when ``None`` -
        jobs spawned then live only as long as the process. The lifespan opens it with
        ``Jobs.scope`` after the disposables are prepared and closes it before they are
        released. The runtime is bound
        around every request scope, so ``Jobs.spawn`` is available to the handler and to what
        it spawns, without being part of the state. Jobs run in a context built from the
        state of the disposables and the declared state. Entering the lifespan starts
        claiming the pending jobs of the store, so a job can start before the first request
        is served. Requires ``lifespan`` to be installed as the application lifespan. Without
        it, no jobs are available in requests. Pass a persistent store, such as
        ``PostgresJobStore``, for jobs which have to survive a restart or run in other
        processes.
    jobs_concurrency_limit : int
        Maximum number of jobs the runtime of the lifespan runs at once, 2 by default.
        ``0`` makes it spawn only, leaving the jobs to worker processes sharing a persistent
        store. It has to be at least 0.

    Examples
    --------
    >>> context = ServerContext(
    ...     ExampleConfig(),
    ...     disposables=(HTTPXClient(),),
    ...     observability=getLogger("api"),
    ... )
    >>> app = application(context, routes=[...])

    Notes
    -----
    A single instance backs a single run of a single application. The declared
    disposables are the instances prepared on startup, not a factory producing
    fresh ones, so a lifespan which already ended can not be entered again - a
    test exercising more than one run declares a context per run.
    """

    __slots__ = (
        "_disposables",
        "_jobs_concurrency_limit",
        "_jobs_store",
        "_observability",
        "_phase",
        "_state",
        "presets",
    )

    def __init__(
        self,
        *state: State | None,
        disposables: Iterable[Disposable | None] = (),
        presets: Iterable[ContextPresets] = (),
        observability: Observability | Logger | ObservabilityPreparing = DEFAULT_LOGGER,
        jobs_store: JobsStore | None = None,
        jobs_concurrency_limit: int = 2,
    ) -> None:
        self._state: Sequence[State] = tuple(element for element in state if element is not None)
        self._disposables: Disposables = Disposables.of(*disposables)
        self.presets: Collection[ContextPresets] = tuple(presets)
        self._observability: Observability | Logger | ObservabilityPreparing = observability
        self._jobs_store: JobsStore = jobs_store if jobs_store is not None else InMemoryJobsStore()
        self._jobs_concurrency_limit: int = jobs_concurrency_limit
        self._phase: _Declared | _Preparing | _Prepared | _Serving | _Closed = _Declared()

    @property
    def state(self) -> Sequence[State]:
        """State of the running application, kept after it shut down.

        Raises
        ------
        AttributeError
            While the lifespan did not prepare it yet.
        """
        match self._phase:
            case _Declared() | _Preparing():
                raise AttributeError("Server context state is not prepared")

            case _Prepared(state=state) | _Serving(state=state) | _Closed(state=state):
                return state

    def lifespan(
        self,
        application: Starlette | None = None,
        /,
    ) -> AbstractAsyncContextManager[None]:
        """Prepare the application resources for as long as it runs.

        Intended to be installed as the application lifespan, which is what
        makes the state of the prepared disposables available to requests::

            app = Starlette(lifespan=context.lifespan, middleware=[...])

        Parameters
        ----------
        application : Starlette | None
            The application being started, as passed by Starlette. Unused - the
            context is not bound to a single application - and optional, so the
            lifespan can also be entered directly, like in a test.

        Returns
        -------
        AbstractAsyncContextManager[None]
            Context manager preparing the application disposables when entered
            and releasing them on exit.

        Raises
        ------
        AssertionError
            When entered a second time, or while another lifespan of it runs - the
            disposables of the context are the instances it was declared with, so a
            lifespan which already ended has nothing left to prepare. Checked in debug
            builds only, where a wiring mistake is worth reporting rather than paying
            for at runtime.
        """
        return self._lifespan()

    @asynccontextmanager
    async def _lifespan(self) -> AsyncGenerator[None]:
        assert isinstance(self._phase, _Declared), "Server context reentrance is not allowed"  # nosec: B101

        if __debug__:
            DEFAULT_LOGGER.warning("Starting DEBUG server...")

        else:
            DEFAULT_LOGGER.info("Starting server...")

        # claimed before the first await - a lifespan started meanwhile is refused as well
        self._phase = _Preparing()
        try:
            DEFAULT_LOGGER.info("...initializing server state...")
            async with self._disposables as disposable_state:
                # explicitly declared state goes last to take precedence
                # over the state prepared by the disposables
                state: Sequence[State] = (*disposable_state, *self._state)
                self._phase = _Prepared(state)
                try:
                    # the presets reach the jobs as they reach the requests - a preset named
                    # after a job prepares the scope of each of its tries
                    with ctx.updating(*state), ctx.presets(*self.presets):
                        async with Jobs.scope(
                            store=self._jobs_store,
                            concurrency_limit=self._jobs_concurrency_limit,
                            observability=self._job_observability,
                        ):
                            self._phase = _Serving(state, Jobs.binding())
                            try:
                                DEFAULT_LOGGER.info("...server state initialized...")
                                yield  # suspend until shutdown

                            finally:
                                # requests stop binding the runtime before it shuts down
                                self._phase = _Closed(state)

                finally:
                    # reached by a failed start of the jobs runtime as well - the
                    # disposables are released right after, so it can't be entered again
                    self._phase = _Closed(state)
                    DEFAULT_LOGGER.info("...closing server...")

        finally:
            if isinstance(self._phase, _Preparing):
                # the disposables were not prepared, a next lifespan may try again
                self._phase = _Declared()

            DEFAULT_LOGGER.info("...server closed!")

    @property
    def request_state(self) -> Sequence[State]:
        """Resolve the state propagated into a request scope.

        Returns
        -------
        Sequence[State]
            The state prepared by the disposables of the context, followed by
            the state it was declared with, which takes precedence over it.

        Raises
        ------
        ContextMissing
            When the lifespan of the context did not prepare the state - either
            it was not installed as the application lifespan, or its startup has
            not prepared the disposables yet.

        Notes
        -----
        Only meaningful for as long as the application runs. The state prepared
        on startup is reported as it is once shutdown released the resources
        behind it, which is not a usage a server produces - it stops serving
        before it shuts the application down - and is not guarded against.
        """
        try:
            return self.state

        except AttributeError:
            raise ContextMissing(
                "Server context state requested but not prepared -"
                " `ServerContext.lifespan` has to be installed as the application"
                " lifespan and its startup has to complete before requests"
                " are served"
            ) from None

    @property
    def request_jobs_runtime(self) -> AbstractContextManager[None]:
        """Bind the jobs runtime of the lifespan around a request scope.

        Returns
        -------
        AbstractContextManager[None]
            Context manager binding the runtime for as long as it is entered, or doing
            nothing while the lifespan is not running.
        """
        match self._phase:
            case _Serving(binding=binding):
                return binding

            case _Declared() | _Preparing() | _Prepared() | _Closed():
                return nullcontext()

    def request_observability(
        self,
        request_scope: Scope,
        /,
    ) -> Observability:
        """Resolve the observability backend recording a request scope.

        Parameters
        ----------
        request_scope : Scope
            ASGI scope of the incoming request, which is where the trace context
            handed to a backend factory is read from.

        Returns
        -------
        Observability
            The backend recording the request. A backend declared by the context
            is used as it is, while a ``Logger`` becomes a logging backend built
            here for each request. A callable is invoked per request with the
            W3C trace context the request carries, which is what continues the
            trace of its caller.
        """
        # the trace context of every request is resolved here, so a backend which
        # continues the trace of its caller needs no wiring of its own
        trace_context: Mapping[str, str] = request_trace_context(request_scope)
        return self._prepared_observability(
            traceparent=trace_context.get("traceparent"),
            tracestate=trace_context.get("tracestate"),
        )

    def _job_observability(self) -> Observability:
        # a try is linked to the scope which spawned its job, it has no trace to continue
        return self._prepared_observability(
            traceparent=None,
            tracestate=None,
        )

    def _prepared_observability(
        self,
        *,
        traceparent: str | None,
        tracestate: str | None,
    ) -> Observability:
        if isinstance(self._observability, Observability):
            return self._observability

        elif isinstance(self._observability, Logger):
            return LoggerObservability(self._observability)

        else:
            assert callable(self._observability)  # nosec: B101
            return self._observability(
                traceparent=traceparent,
                tracestate=tracestate,
            )
