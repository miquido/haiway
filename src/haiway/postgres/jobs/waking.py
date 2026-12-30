from asyncio import (
    FIRST_COMPLETED,
    CancelledError,
    Future,
    Task,
    get_running_loop,
    sleep,
    timeout,
    wait,
)
from collections.abc import Callable, Collection, Coroutine, Generator
from contextlib import contextmanager
from contextvars import Context
from functools import partial
from math import inf
from typing import Final, Literal, Protocol, final
from uuid import UUID

from haiway.context import ctx
from haiway.postgres.client import PostgresConnectionPool
from haiway.postgres.jobs.statements import (
    JOBS_CLAIMABLE_CHANNEL,
    JOBS_NOTIFIED_NAME_LENGTH,
    JOBS_SETTLED_CHANNEL,
    Channel,
)
from haiway.postgres.types import PostgresException

__all__ = (
    "POLL_DELAY_MAX",
    "POLL_DELAY_MIN",
    "Pacing",
    "Wakes",
    "Waking",
    "claimable_woken",
    "paused",
)

# seconds before a wait reads the store again while it has nothing to return and is not woken by
# notifications, doubled after every read
POLL_DELAY_MIN: Final[float] = 0.05
POLL_DELAY_MAX: Final[float] = 2.0
# seconds between the probes of a listening connection, and seconds a probe may take: the driver
# never notices a connection dropped silently, so a probe which does not answer replaces it - the
# notifications it would miss are missed for both at most, a third of the bound of every wait
_PROBE_INTERVAL: Final[float] = 15.0
_PROBE_TIMEOUT: Final[float] = 5.0
_PROBE_STATEMENT: Final[str] = "SELECT 1"
# seconds before a listening connection is made again once it was lost or could not be made,
# doubled after every failure and back to the least once a probe answered
_RECONNECT_DELAY_MIN: Final[float] = 0.1
_RECONNECT_DELAY_MAX: Final[float] = 5.0
# seconds over which a wait spreads the read of a job due now once claims of its session lost a
# job to other sessions: none while its claims win, at least the least once one lost, doubled
# after each one lost up to the most - every session woken for one job reads at once otherwise,
# and all but one lose it
_SPREAD_MIN: Final[float] = 0.01
_SPREAD_MAX: Final[float] = 0.25


# what woke a wait since it last looked: the store has to be read again at once - the listening
# changed, nothing is replayed - a job of its names is claimable now, a notification asks for a
# read - the settling of its job, or one which does not parse, which anyone can send, so it is
# read by the pacing - or a job of its names is claimable sooner, from the loop time given
type _Woken = Literal["read", "due", "notified"] | float
# what a waiter holds: what woke it, or the closing of its session, which it keeps from then on
type _Wake = _Woken | Literal["closed"]


def _merged(
    earlier: _Wake,
    later: _Wake,
) -> _Wake:
    # the closing covers every other cause, a read any but it, a job due now a read by the pacing
    # - the claim made then reads the store - and a read by the pacing any job due later
    if "closed" in (earlier, later):
        return "closed"

    if "read" in (earlier, later):
        return "read"

    if "due" in (earlier, later):
        return "due"

    if "notified" in (earlier, later):
        return "notified"

    return min(earlier, later)


def _resolve(future: Future[None]) -> None:
    if not future.done():  # resolved already, or cancelled
        future.set_result(None)


def _closed() -> PostgresException:
    return PostgresException("Job store session is closed")


@final
class _Waiter:
    # a wait in progress, registered for as long as it lasts, which looks at what woke it between
    # its reads of the store
    __slots__ = ("_waiting", "_woken")

    def __init__(self) -> None:
        self._woken: _Wake | None = None  # None when nothing woke it since it last looked
        self._waiting: Future[None] | None = None  # set while it waits

    def wake(
        self,
        woken: _Wake,
        /,
    ) -> None:
        self._woken = woken if self._woken is None else _merged(self._woken, woken)
        if self._waiting is not None:
            _resolve(self._waiting)

    async def woken(
        self,
        after: float | None,
        /,
    ) -> _Woken | None:
        # what woke it since it last looked, waited for when nothing did yet - None once `after`
        # seconds passed first, when given - raising once its session closed
        if self._woken is None:
            loop = get_running_loop()
            waiting: Future[None] = loop.create_future()  # ty: ignore[unsound-assignment] - create_future is typed Any
            timer = None if after is None else loop.call_later(after, _resolve, waiting)
            self._waiting = waiting
            try:
                await waiting

            finally:
                self._waiting = None
                if timer is not None:
                    timer.cancel()

        match self._woken:
            case "closed":
                raise _closed()

            case woken:
                self._woken = None
                return woken


@final
class Pacing:
    # the reads of the store by waits which found nothing they wait for: the next one no sooner
    # than the delay after the last, doubled after every one, back to the least once it is found
    # - however often notifications, forged ones included, wake the waits
    __slots__ = ("_delay", "_ready")

    def __init__(self) -> None:
        self._delay: float = POLL_DELAY_MIN
        self._ready: float = -inf  # the loop time from which the next read is made

    @property
    def ready(self) -> float:
        return self._ready

    def missed(self) -> None:
        self._ready = get_running_loop().time() + self._delay
        self._delay = min(self._delay * 2, POLL_DELAY_MAX)

    def found(self) -> None:
        self._delay = POLL_DELAY_MIN
        self._ready = -inf


async def paused(
    waiter: _Waiter,
    until: float,
    /,
) -> None:
    # until the loop time, raising once the session closes - what wakes the wait meanwhile is
    # covered by the read which follows
    loop = get_running_loop()
    while (left := until - loop.time()) > 0:
        await waiter.woken(left)


async def claimable_woken(
    wakes: Wakes,
    waiter: _Waiter,
    /,
    *,
    deadline: float | None,
    reading: float | None,
) -> Literal["due", "read"]:
    # how a wait for claimable jobs ends: a job of its names is due - by a notification, or by
    # the loop time of the deadline - or the store is to be read again: at once once the
    # listening changed, otherwise from the loop time of reading, None for not until a
    # notification asks for it
    loop = get_running_loop()
    while True:
        ending: float | None = deadline
        ended: Literal["due", "read"] = "due"
        if reading is not None and (deadline is None or reading < deadline):
            ending = reading
            ended = "read"

        woken: _Woken | None = await waiter.woken(None if ending is None else ending - loop.time())
        match woken:
            case None:
                return ended

            case "due" | "read":
                return woken  # ty: ignore[invalid-explicit-return] - ty keeps float here

            case "notified":
                reading = wakes.claim_pacing.ready if reading is None else reading

            case sooner:
                deadline = sooner if deadline is None else min(deadline, sooner)


class _ListeningConnection(Protocol):
    # what the supervisor uses of the connection asyncpg makes, which it does not annotate

    def add_termination_listener(
        self,
        callback: Callable[[object], None],
        /,
    ) -> None: ...

    def remove_termination_listener(
        self,
        callback: Callable[[object], None],
        /,
    ) -> None: ...

    async def add_listener(
        self,
        channel: str,
        callback: Callable[[object, int, str, str], None],
        /,
    ) -> None: ...

    async def remove_listener(
        self,
        channel: str,
        callback: Callable[[object, int, str, str], None],
        /,
    ) -> None: ...

    async def execute(
        self,
        query: str,
        /,
    ) -> str: ...


@final
class _Reconnection:
    # the failures of the listening connection of a session since it last listened - only the
    # first of a run is an error, never with its message - and the delay before it is made again
    __slots__ = ("_delay", "_failures")

    def __init__(self) -> None:
        self._delay: float = _RECONNECT_DELAY_MIN
        self._failures: int = 0

    def failed(
        self,
        cause: str,
        /,
    ) -> None:
        self._failures += 1
        if self._failures == 1:
            ctx.log_error(
                "Job store stopped listening: %s, waits read the store periodically until it"
                " listens again",
                cause,
            )

        else:
            ctx.log_debug("Job store listening failed again: %s", cause)

    def listening(self) -> None:
        if self._failures:
            ctx.log_info("Job store listening again after %d failures", self._failures)
            self._failures = 0

    def answered(self) -> None:
        self._delay = _RECONNECT_DELAY_MIN  # the connection answered for a whole interval

    async def paused(self) -> None:
        await sleep(self._delay)
        self._delay = min(self._delay * 2, _RECONNECT_DELAY_MAX)


@final
class _Supervised:
    # the task keeping the listening connection of a session, the channels its waits need and the
    # channels the connection listens to now - none while it is not connected
    __slots__ = ("closing", "listening", "needed", "needing", "supervisor")

    def __init__(
        self,
        needed: Channel,
        supervising: Callable[[_Supervised], Coroutine[None, None, None]],
        context: Context,
    ) -> None:
        self.needed: set[Channel] = {needed}
        self.listening: frozenset[Channel] = frozenset()
        # set while the supervisor waits, resolved once a channel is needed which it does not
        # listen to
        self.needing: Future[None] | None = None
        # set while the supervisor holds a connection, resolved by the closing of the session to
        # have it return the connection to the pool - with none held, the closing cancels it
        self.closing: Future[None] | None = None
        self.supervisor: Task[None] = get_running_loop().create_task(
            supervising(self),
            context=context,
        )


def _claimable_notified(notified: str, /) -> tuple[str, _Woken] | None:
    # the name and the wake of a notification of a job claimable, None when the delay or the
    # name does not parse
    milliseconds, separator, name = notified.partition(" ")
    try:
        delay: int = int(milliseconds)
        woken: _Woken = "due" if delay <= 0 else get_running_loop().time() + delay / 1000

    except ValueError, OverflowError:  # not a number, or none a float holds
        return None

    if not separator:
        return None

    return name, woken


def _settled_notified(notified: str, /) -> tuple[UUID, _Woken] | None:
    # the job of a notification of a settling, None when the identifier does not parse
    try:
        return UUID(notified), "notified"

    except ValueError:
        return None


@final
class _Channeled[Key]:
    # the waits of a session woken by the notifications of one channel, under the key its
    # payloads name, and how a payload names it
    __slots__ = ("_parsed", "_unparsed", "channel", "waiters")

    def __init__(
        self,
        channel: Channel,
        parsed: Callable[[str], tuple[Key, _Woken] | None],
    ) -> None:
        self.channel: Channel = channel
        self._parsed: Callable[[str], tuple[Key, _Woken] | None] = parsed
        # kept in step by the registration of a wait
        self.waiters: dict[Key, set[_Waiter]] = {}
        # whether its waits are to be woken by a notification which did not parse, once for
        # every one received until they are
        self._unparsed: bool = False

    def add(
        self,
        waiter: _Waiter,
        keys: Collection[Key],
    ) -> None:
        for key in keys:
            self.waiters.setdefault(key, set()).add(waiter)

    def discard(
        self,
        waiter: _Waiter,
        keys: Collection[Key],
    ) -> None:
        for key in keys:
            registered: set[_Waiter] = self.waiters[key]
            registered.discard(waiter)
            if not registered:
                del self.waiters[key]

    def notified(
        self,
        notified: str,
        /,
    ) -> None:
        match self._parsed(notified):
            case None:
                self.wake_unparsed()

            case (key, woken):
                for waiter in self.waiters.get(key, ()):
                    waiter.wake(woken)

    def wake_unparsed(self) -> None:
        # once for all of the notifications which do not parse received until the waits are
        # woken: each one costs no more than a lookup
        if self._unparsed:
            return

        self._unparsed = True
        get_running_loop().call_soon(self._wake_all)

    def _wake_all(self) -> None:
        self._unparsed = False
        for registered in self.waiters.values():
            for waiter in registered:
                waiter.wake("notified")


# how the waits of the store learn about changes: notifications on a connection listening to the
# channels of the schema, or reading the store again after a backoff alone
type Waking = Literal["notifications", "polling"]

# how the waits of a session are woken: by reading the store periodically alone, by notifications
# of a listening connection made by the first wait, then supervised, until the session closes
type _WakingState = Literal["polling", "unstarted", "closed"] | _Supervised


@final
class Wakes:
    # the waits of a session in progress and what wakes them, used on the loop of the session only
    __slots__ = (
        "_claimable",
        "_context",
        "_pool",
        "_relation",
        "_settled",
        "_spread",
        "_state",
        "_waiters",
        "claim_pacing",
    )

    def __init__(
        self,
        pool: PostgresConnectionPool,
        waking: Waking,
        relation: int,
        context: Context,
    ) -> None:
        self._pool: PostgresConnectionPool = pool
        # the oid of the jobs table of the session, which the notifications of its changes
        # carry: the channels are shared by every table of the store in the database
        self._relation: int = relation
        # the context of the opening of the session, where the supervisor runs and logs
        self._context: Context = context
        self._state: _WakingState
        match waking:
            case "polling":
                self._state = "polling"

            case "notifications":
                self._state = "unstarted"

        # every wait in progress, and the waits for claimable jobs under each name, cut as the
        # notifications cut it, and the waits for an outcome under its job - kept in step by
        # the registration of a wait
        self._waiters: set[_Waiter] = set()
        self._claimable: _Channeled[str] = _Channeled(JOBS_CLAIMABLE_CHANNEL, _claimable_notified)
        self._settled: _Channeled[UUID] = _Channeled(JOBS_SETTLED_CHANNEL, _settled_notified)
        self._spread: float = 0.0
        # the reads of the waits for claimable jobs, kept from one wait to the next: the runtime
        # waits again after a bound of its own
        self.claim_pacing: Pacing = Pacing()

    @property
    def spread(self) -> float:
        return self._spread

    def claimed(self) -> None:
        self._spread = 0.0
        if not self.listening(JOBS_CLAIMABLE_CHANNEL):
            # while polling, the reads are back to the least once a claim gets a job, not once a
            # read finds one due: every session polling reads the same job, all but one lose it
            self.claim_pacing.found()

    def contended(self) -> None:
        self._spread = min(max(self._spread * 2, _SPREAD_MIN), _SPREAD_MAX)

    def unclaimed(self) -> None:
        # a claim which got no job
        if not self.listening(JOBS_CLAIMABLE_CHANNEL):
            # while polling, counted as a read of the waits finding nothing: the read after it by
            # the pacing, not at once
            self.claim_pacing.missed()

    def due(self) -> None:
        # a read of a wait found a job due: while listening, the read was asked for by a
        # notification and the reads are back to the least - while polling, a claim getting a
        # job resets them
        if self.listening(JOBS_CLAIMABLE_CHANNEL):
            self.claim_pacing.found()

    def listening(
        self,
        channel: Channel,
        /,
    ) -> bool:
        return isinstance(self._state, _Supervised) and channel in self._state.listening

    @contextmanager
    def claim_waiting(
        self,
        names: Collection[str],
        /,
    ) -> Generator[_Waiter]:
        with self._waiting(
            self._claimable,
            {name[:JOBS_NOTIFIED_NAME_LENGTH] for name in names},
        ) as waiter:
            yield waiter

    @contextmanager
    def outcome_waiting(
        self,
        identifier: UUID,
        /,
    ) -> Generator[_Waiter]:
        with self._waiting(self._settled, (identifier,)) as waiter:
            yield waiter

    @contextmanager
    def _waiting[Key](
        self,
        channeled: _Channeled[Key],
        keys: Collection[Key],
    ) -> Generator[_Waiter]:
        if self._state == "closed":
            raise _closed()

        waiter: _Waiter = _Waiter()
        self._waiters.add(waiter)
        channeled.add(waiter, keys)
        if keys:
            self._need(channeled.channel)

        try:
            yield waiter

        finally:
            self._waiters.discard(waiter)
            channeled.discard(waiter, keys)

    def _need(
        self,
        channel: Channel,
    ) -> None:
        match self._state:
            case "unstarted":
                self._state = _Supervised(channel, self._supervise, self._context)
                self._state.supervisor.add_done_callback(
                    partial(self._stopped, self._state),
                    context=self._context,
                )

            case _Supervised(needed=needed, needing=needing) if channel not in needed:
                needed.add(channel)
                if needing is not None:
                    _resolve(needing)

            case _Supervised() | "polling" | "closed":
                pass

    def _wake_every(self) -> None:
        # every wait reads the store again: nothing is replayed after a change of the listening
        for waiter in self._waiters:
            waiter.wake("read")

    async def close(self) -> None:
        state: _WakingState = self._state
        self._state = "closed"
        for waiter in self._waiters:  # each one raises from now on
            waiter.wake("closed")

        if not isinstance(state, _Supervised):
            return

        match state.closing:
            case None:  # acquiring a connection or pausing before it: none to return
                state.supervisor.cancel()

            case closing:  # it stops listening and returns its connection to the pool
                _resolve(closing)

        try:
            await wait((state.supervisor,))

        except CancelledError:
            # the cancellation terminates the connection instead, the pool replaces it
            state.supervisor.cancel()
            await wait((state.supervisor,))
            raise

    def _stopped(
        self,
        supervised: _Supervised,
        supervisor: Task[None],
    ) -> None:
        # it ends only by the closing, returning or cancelled - anything else leaves the waits
        # reading the store periodically
        if supervisor.cancelled() or supervisor.exception() is None:
            return

        ctx.log_error(
            "Job store listening stopped unexpectedly, waits read the store periodically",
            exception=supervisor.exception(),
        )
        supervised.listening = frozenset()
        self._wake_every()

    async def _supervise(
        self,
        supervised: _Supervised,
    ) -> None:
        loop = get_running_loop()
        reconnection: _Reconnection = _Reconnection()
        while True:  # until the closing
            closing: Future[None] = loop.create_future()  # ty: ignore[unsound-assignment] - create_future is typed Any
            try:
                # a connection of the pool, kept while it listens: returned to it listening to
                # nothing once the closing asks for it, terminated when it is left by a failure
                # or a cancellation, so the pool replaces it
                async with self._pool.acquire_listening_connection() as connection:
                    supervised.closing = closing
                    await self._listen(supervised, connection, reconnection, closing)

                if closing.done():
                    return

                reconnection.failed("connection closed")

            except Exception as exc:
                if closing.done():
                    ctx.log_warning(
                        "Job store failed to stop listening on closing: %s, terminated the"
                        " connection instead",
                        exc.__class__.__qualname__,
                    )
                    return

                reconnection.failed(exc.__class__.__qualname__)

            finally:
                supervised.closing = None
                if supervised.listening:
                    # the waits read the store periodically until it listens again
                    supervised.listening = frozenset()
                    self._wake_every()

            await reconnection.paused()

    async def _listen(
        self,
        supervised: _Supervised,
        connection: _ListeningConnection,
        reconnection: _Reconnection,
        closing: Future[None],
    ) -> None:
        # listens to the channels needed and probes the connection until it closes or the
        # closing, which leaves it listening to nothing, raises when a statement fails or a probe
        # is not answered in time
        loop = get_running_loop()
        lost: Future[None] = loop.create_future()  # ty: ignore[unsound-assignment] - create_future is typed Any

        def terminated(_connection: object) -> None:
            _resolve(lost)

        connection.add_termination_listener(terminated)
        probing: float = loop.time() + _PROBE_INTERVAL
        while not lost.done():
            if closing.done():
                # asyncpg keeps the callbacks of a connection returned to the pool, for its next
                # holder - bounded as a probe, as the listening is
                async with timeout(_PROBE_TIMEOUT):
                    for channel in sorted(supervised.listening):
                        await connection.remove_listener(channel, self._notified)

                connection.remove_termination_listener(terminated)
                return

            if supervised.needed - supervised.listening:
                for channel in sorted(supervised.needed - supervised.listening):
                    # bounded as a probe: a connection dropped silently does not answer it either
                    async with timeout(_PROBE_TIMEOUT):
                        await connection.add_listener(channel, self._notified)

                    listened: frozenset[Channel] = frozenset((channel,))
                    supervised.listening = supervised.listening | listened

                reconnection.listening()
                # the waits read the store again: what changed before is not replayed
                self._wake_every()
                continue  # a channel needed meanwhile is listened to before the wait

            needing: Future[None] = loop.create_future()  # ty: ignore[unsound-assignment] - create_future is typed Any
            supervised.needing = needing
            try:
                await wait(
                    (lost, needing, closing),
                    timeout=probing - loop.time(),
                    return_when=FIRST_COMPLETED,
                )

            finally:
                supervised.needing = None

            if lost.done() or needing.done() or closing.done():
                continue

            async with timeout(_PROBE_TIMEOUT):
                await connection.execute(_PROBE_STATEMENT)

            reconnection.answered()
            probing = loop.time() + _PROBE_INTERVAL

    def _notified(
        self,
        connection: object,
        pid: int,
        channel: str,
        payload: str,
        /,
    ) -> None:
        # anyone may notify on the channels, and the stores of every table in the database do: a
        # payload of another table is dropped, and one which does not parse wakes every wait of
        # the channel to read the store - which costs a read, paced as every read a wake makes,
        # and never misses a change
        head, _, notified = payload.partition(" ")
        relation: int | None = None
        try:
            relation = int(head)

        except ValueError:
            pass

        if relation is not None and relation != self._relation:
            return  # of another table

        for channeled in (self._claimable, self._settled):
            if channeled.channel == channel:
                match relation:
                    case None:
                        channeled.wake_unparsed()

                    case int():
                        channeled.notified(notified)
