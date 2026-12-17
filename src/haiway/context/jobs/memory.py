from asyncio import Future, TimerHandle, get_running_loop
from collections.abc import AsyncGenerator, Collection, Sequence
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from functools import partial
from heapq import heappop, heappush
from typing import Final, Literal, final
from uuid import UUID, uuid7

from haiway.context.jobs.checks import (
    check_page_limit,
    check_retry_delay,
    check_schedule_delay,
    check_schedule_key,
    check_schedule_period,
    check_time_limit,
)
from haiway.context.jobs.store import JobsStore, JobsStoreSession
from haiway.context.jobs.types import (
    JobAttempt,
    JobAttemptEnd,
    JobAttemptFailed,
    JobAttemptFinished,
    JobAttemptRetried,
    JobAttemptReturned,
    JobCancel,
    JobCancelled,
    JobClaim,
    JobClaimWait,
    JobError,
    JobFail,
    JobFetch,
    JobFetchOutcome,
    JobFinish,
    JobOutcomeWait,
    JobPending,
    JobQuery,
    JobRelease,
    JobReleaseOutcome,
    JobRequest,
    JobResult,
    JobRetry,
    JobReturn,
    JobSchedule,
    JobScheduleDrop,
    JobSchedulePut,
    JobSchedulesQuery,
    JobSettledOutcome,
    JobSpawn,
    JobSummary,
)
from haiway.context.observability import ObservabilityLink
from haiway.types import Missing
from haiway.utils.pagination import Paginated, Pagination, PaginationToken

__all__ = ("InMemoryJobsStore",)

# settled jobs kept by the store, the oldest settled is removed once a newer one exceeds it
_SETTLED_LIMIT: Final[int] = 256


@final
class _Finished:
    __slots__ = ("content",)

    def __init__(
        self,
        content: str,
    ) -> None:
        self.content: str = content


@final
class _Cancelled:
    __slots__ = ("at",)

    def __init__(
        self,
        at: datetime,
    ) -> None:
        self.at: datetime = at


# from when a pending job is claimable, or how it settled: a failed job carries nothing, the
# detail of its failure is on its last attempt
type _State = datetime | _Finished | Literal["failed"] | _Cancelled


@final
class _Job:
    __slots__ = (
        "argument",
        "attempts",
        "created",
        "name",
        "origin",
        "schedule",
        "state",
    )

    def __init__(
        self,
        name: str,
        argument: str,
        origin: ObservabilityLink | Missing,
        schedule: str | Missing,
        now: datetime,
    ) -> None:
        self.name: str = name
        self.argument: str = argument
        self.origin: ObservabilityLink | Missing = origin
        # the key of the schedule which recorded the job, kept when the schedule is gone
        self.schedule: str | Missing = schedule
        self.attempts: list[JobAttempt] = []
        self.created: datetime = now
        self.state: _State = now

    def unreleased(
        self,
        runner: UUID,
    ) -> int | None:
        # the index of the last claim of the runner while it has no end, as a runtime uses a new
        # runner for every claim
        for index in reversed(range(len(self.attempts))):
            if self.attempts[index].runner == runner:
                return index if self.attempts[index].end is Missing else None

        return None

    def tries(self) -> int:
        # the attempts given back without a failure are not counted
        return sum(
            1 for attempt in self.attempts if not isinstance(attempt.end, JobAttemptReturned)
        )

    def summary(
        self,
        identifier: UUID,
    ) -> JobSummary:
        return JobSummary(
            name=self.name,
            identifier=identifier,
            attempts=tuple(self.attempts),
            created=self.created,
            claimable=self.state if isinstance(self.state, datetime) else Missing,
            cancelled=self.state.at if isinstance(self.state, _Cancelled) else Missing,
            schedule=self.schedule,
        )


@final
class _Schedule:
    # a definition with its timing, never changed once made: every change of a schedule stores
    # a new one under its key
    __slots__ = ("argument", "delay", "following", "name", "occurrence", "period")

    def __init__(
        self,
        name: str,
        argument: str,
        period: float,
        delay: float,
        following: datetime,
        occurrence: UUID,
    ) -> None:
        self.name: str = name
        self.argument: str = argument
        self.period: float = period
        self.delay: float = delay
        # the grid point right after the one of the occurrence, or the first of a new grid
        self.following: datetime = following
        # the job which is the next or running run, never settled
        self.occurrence: UUID = occurrence

    def described(
        self,
        key: str,
    ) -> JobSchedule:
        return JobSchedule(
            key=key,
            name=self.name,
            period=self.period,
            delay=self.delay,
            occurrence=self.occurrence,
        )


@final
class _InMemoryJobs:
    __slots__ = (
        "_claim_waiters",
        "_claimable",
        "_jobs",
        "_outcome_waiters",
        "_schedules",
        "_settled",
    )

    def __init__(self) -> None:
        # insertion order is the order of creation, oldest first, which is the order of the
        # identifiers: pagination resumes after an identifier by comparing them
        self._jobs: dict[UUID, _Job] = {}
        # the settled jobs in the order they settled, oldest first
        self._settled: dict[UUID, None] = {}
        # the index of the claims, derived from the state of the jobs: a heap of each name by
        # the time a job is claimable from and its identifier. An entry is pushed with every
        # claimable time a job gets, and is current while the job holds that time - the others,
        # of jobs settled, removed or claimable from another time now, are dropped once first
        self._claimable: dict[str, list[tuple[datetime, UUID]]] = {}
        self._schedules: dict[str, _Schedule] = {}
        # the waits in progress, woken by the changes of the jobs: a wait for claimable jobs under
        # each name it waits for, a wait for an outcome under its job. Each wait adds a future of
        # its own and removes it once it ends
        self._claim_waiters: dict[str, set[Future[None]]] = {}
        self._outcome_waiters: dict[UUID, set[Future[None]]] = {}

    @asynccontextmanager
    async def open(self) -> AsyncGenerator[JobsStoreSession]:
        waits: _SessionWaits = _SessionWaits()
        try:
            yield JobsStoreSession(
                recording=self._record,
                claiming=self._claim,
                claim_awaiting=partial(self._await_claimable, waits),
                releasing=self._release,
                fetching=self._fetch,
                outcome_awaiting=partial(self._await_outcome, waits),
                cancelling=self._cancel,
                querying=self._query,
                scheduling=self._schedule,
                unscheduling=self._unschedule,
                schedules_querying=self._schedules_query,
            )

        finally:
            waits.close()

    async def _record(
        self,
        spawn: JobSpawn,
    ) -> UUID:
        now: datetime = datetime.now(UTC)
        return self._insert(spawn.name, spawn.argument, spawn.origin, Missing, now, now)

    def _insert(
        self,
        name: str,
        argument: str,
        origin: ObservabilityLink | Missing,
        schedule: str | Missing,
        now: datetime,
        claimable: datetime,
    ) -> UUID:
        identifier: UUID = uuid7()
        assert next(reversed(self._jobs), identifier) <= identifier  # nosec: B101
        job: _Job = _Job(name, argument, origin, schedule, now)
        self._jobs[identifier] = job
        self._change(identifier, job, claimable, now)
        return identifier

    def _occur(
        self,
        *,
        key: str,
        name: str,
        argument: str,
        period: float,
        delay: float,
        due: datetime,
        now: datetime,
    ) -> _Schedule:
        # a new occurrence of the schedule claimable from a point of its grid
        schedule: _Schedule = _Schedule(
            name,
            argument,
            period,
            delay,
            due + timedelta(seconds=period),
            self._insert(name, argument, Missing, key, now, due),
        )
        self._schedules[key] = schedule
        return schedule

    def _change(
        self,
        identifier: UUID,
        job: _Job,
        state: _State,
        now: datetime,
    ) -> None:
        # every change of the state of a job, which the claim index, the order of the settled
        # jobs and the schedules follow in the same step - a job settles only while pending
        job.state = state
        match state:
            case datetime():
                heappush(self._claimable.setdefault(job.name, []), (state, identifier))
                # the waits of its name read the index again: it may be claimable sooner now - a
                # claim makes it claimable later, and they wait again
                for waiter in self._claim_waiters.get(job.name, ()):
                    _wake(waiter)

            case _Finished() | "failed" | _Cancelled():
                # the waits read the job once the change completes, the end of its attempt too
                for waiter in self._outcome_waiters.get(identifier, ()):
                    _wake(waiter)

                # the current occurrence of a schedule settled: its successor is the next one
                if isinstance(job.schedule, str):
                    schedule: _Schedule | None = self._schedules.get(job.schedule)
                    if schedule is not None and schedule.occurrence == identifier:
                        self._occur(
                            key=job.schedule,
                            name=schedule.name,
                            argument=schedule.argument,
                            period=schedule.period,
                            delay=schedule.delay,
                            due=_due(schedule.following, timedelta(seconds=schedule.period), now),
                            now=now,
                        )

                # no longer an occurrence, if it was one: occurrences are never removed
                self._settled[identifier] = None
                while len(self._settled) > _SETTLED_LIMIT:
                    oldest: UUID = next(iter(self._settled))
                    del self._settled[oldest]
                    del self._jobs[oldest]

    async def _claim(
        self,
        claim: JobClaim,
    ) -> JobRequest | None:
        limits = claim.limits
        for name, time_limit in limits.items():
            check_time_limit(name, time_limit)

        now: datetime = datetime.now(UTC)
        head: tuple[datetime, UUID] | None = self._head(limits)
        if head is None or head[0] > now:
            return None

        identifier: UUID = head[1]
        job: _Job = self._jobs[identifier]
        job.attempts.append(JobAttempt(runner=claim.runner, started=now))
        # the deadline of the claim, the entry of the candidate is no longer current
        self._change(identifier, job, now + timedelta(seconds=limits[job.name]), now)
        return JobRequest(
            name=job.name,
            identifier=identifier,
            content=job.argument,
            attempt=job.tries(),
            origin=job.origin,
        )

    def _head(
        self,
        names: Collection[str],
    ) -> tuple[datetime, UUID] | None:
        # the job of the names claimable the longest, the older identifier first among equal
        # times: the first current entry of each name, the earliest of them
        head: tuple[datetime, UUID] | None = None
        for name in names:
            queue: list[tuple[datetime, UUID]] = self._claimable.get(name, [])
            while queue:
                claimable, identifier = queue[0]
                indexed: _Job | None = self._jobs.get(identifier)
                if indexed is not None and indexed.state == claimable:
                    break

                heappop(queue)  # the job moved on from the time of the entry

            if queue and (head is None or queue[0] < head):
                head = queue[0]

        return head

    async def _await_claimable(
        self,
        waits: _SessionWaits,
        wait: JobClaimWait,
    ) -> None:
        names: Collection[str] = wait.names
        while True:  # each change of a job of the names, and the timer, read the index again
            waits.check_open()
            head: tuple[datetime, UUID] | None = self._head(names)
            now: datetime = datetime.now(UTC)
            if head is not None and head[0] <= now:
                return

            await _woken(
                self._claim_waiters,
                names,
                waits,
                after=None if head is None else (head[0] - now).total_seconds(),
            )

    async def _release(
        self,
        release: JobRelease,
    ) -> None:
        outcome: JobReleaseOutcome = release.outcome
        if isinstance(outcome, JobRetry):
            check_retry_delay(outcome.delay)

        job: _Job | None = self._jobs.get(release.identifier)
        index: int | None = None if job is None else job.unreleased(release.runner)
        if job is None or index is None:
            return  # unknown, never claimed by the runner, or released already

        now: datetime = datetime.now(UTC)
        end: JobAttemptEnd
        state: _State
        # any release but the last claim of a pending job before its deadline is late: recorded
        # on its attempt, only a result changes the job - finishing it while pending - and a
        # failed job has no finished attempt
        match job.state, outcome:
            case datetime() as deadline, _ if index == len(job.attempts) - 1 and deadline > now:
                end, state = _on_time(outcome, now)
                self._change(release.identifier, job, state, now)

            case datetime(), JobFinish(content=content):
                end = JobAttemptFinished(ended=now)
                self._change(release.identifier, job, _Finished(content), now)

            case _Finished() | _Cancelled(), JobFinish():
                end = JobAttemptFinished(ended=now)

            case _, JobFail(detail=detail) | JobRetry(detail=detail):
                end = JobAttemptFailed(ended=now, detail=detail)  # a late retry schedules none

            case "failed", JobFinish():
                return

            case _, JobReturn():
                return  # a late return leaves the claim counted as a try which timed out

        job.attempts[index] = job.attempts[index].updating(end=end)

    async def _cancel(
        self,
        cancel: JobCancel,
    ) -> JobSummary | Missing:
        identifier: UUID = cancel.identifier
        job: _Job | None = self._jobs.get(identifier)
        if job is None:
            return Missing

        if isinstance(job.state, datetime):  # a settled job, cancelled included, is left as it is
            now: datetime = datetime.now(UTC)
            self._change(identifier, job, _Cancelled(now), now)

        return job.summary(identifier)

    async def _fetch(
        self,
        fetch: JobFetch,
    ) -> JobFetchOutcome:
        return self._outcome(fetch.identifier)

    async def _await_outcome(
        self,
        waits: _SessionWaits,
        wait: JobOutcomeWait,
    ) -> JobSettledOutcome:
        identifier: UUID = wait.identifier
        while True:  # woken once the job settles, or the session closes
            waits.check_open()
            outcome: JobFetchOutcome = self._outcome(identifier)
            if not isinstance(outcome, JobPending):
                return outcome

            await _woken(self._outcome_waiters, (identifier,), waits)

    def _outcome(
        self,
        identifier: UUID,
    ) -> JobFetchOutcome:
        job: _Job | None = self._jobs.get(identifier)
        if job is None:
            return Missing

        match job.state:
            case datetime():
                return JobPending(name=job.name, identifier=identifier)

            case _Finished(content=content):
                return JobResult(name=job.name, identifier=identifier, content=content)

            case "failed":
                # failed by its last attempt, the only one which fails a job
                end: JobAttemptEnd | Missing = job.attempts[-1].end
                return JobError(
                    name=job.name,
                    identifier=identifier,
                    detail=end.detail if isinstance(end, JobAttemptFailed) else Missing,
                )

            case _Cancelled():
                return JobCancelled(name=job.name, identifier=identifier)

    async def _query(
        self,
        query: JobQuery,
    ) -> Paginated[JobSummary]:
        identifiers = query.identifiers
        names = query.names
        statuses = query.statuses
        pagination: Pagination = query.pagination
        limit: int = pagination.limit
        check_page_limit(limit)
        after: UUID | None = _decode_token(pagination.token)
        summaries: list[JobSummary] = []
        for identifier, job in self._jobs.items():
            if after is not None and identifier <= after:
                continue  # listed already, the job of the token may be gone

            if identifiers is not None and identifier not in identifiers:
                continue

            if names is not None and job.name not in names:
                continue

            summary: JobSummary = job.summary(identifier)
            if statuses is not None and summary.status not in statuses:
                continue

            summaries.append(summary)
            if len(summaries) == limit:
                break

        listed: Sequence[JobSummary] = tuple(summaries)
        return Paginated(
            listed,
            pagination=pagination.with_token(
                str(listed[-1].identifier) if len(listed) == limit else None
            ),
        )

    async def _schedule(
        self,
        put: JobSchedulePut,
    ) -> JobSchedule:
        key: str = put.key
        period: float = put.period
        delay: float = put.delay
        check_schedule_key(key)
        check_schedule_period(period)
        check_schedule_delay(delay)
        now: datetime = datetime.now(UTC)
        held: _Schedule | None = self._schedules.get(key)
        if held is None:
            return self._occur(
                key=key,
                name=put.name,
                argument=put.argument,
                period=period,
                delay=delay,
                due=now + timedelta(seconds=delay),
                now=now,
            ).described(key)

        retimed: bool = held.period != period or held.delay != delay
        occurrence: _Job = self._jobs[held.occurrence]
        pending: bool = isinstance(occurrence.state, datetime)
        if pending and not retimed and held.name == put.name and held.argument == put.argument:
            return held.described(key)

        if pending and occurrence.attempts:  # started: it ends with what it was started with
            redefined: _Schedule = _Schedule(
                put.name,
                put.argument,
                period,
                delay,
                now + timedelta(seconds=delay) if retimed else held.following,
                held.occurrence,
            )
            self._schedules[key] = redefined
            return redefined.described(key)

        due: datetime
        if retimed:
            due = now + timedelta(seconds=delay)

        elif pending:  # replaced from its own time
            due = held.following - timedelta(seconds=held.period)

        else:  # settled by a store which records no successor: followed as the chain does
            due = _due(held.following, timedelta(seconds=held.period), now)

        # replaced before an old one pending is cancelled, which then is no occurrence to chain,
        # and a settled one is left as it is
        replaced: _Schedule = self._occur(
            key=key,
            name=put.name,
            argument=put.argument,
            period=period,
            delay=delay,
            due=due,
            now=now,
        )
        if pending:
            self._change(held.occurrence, occurrence, _Cancelled(now), now)

        return replaced.described(key)

    async def _unschedule(
        self,
        drop: JobScheduleDrop,
    ) -> JobSchedule | Missing:
        key: str = drop.key
        held: _Schedule | None = self._schedules.pop(key, None)
        if held is None:
            return Missing

        # removed before the cancellation, which then is no occurrence to chain
        occurrence: _Job = self._jobs[held.occurrence]
        if not occurrence.attempts:
            now: datetime = datetime.now(UTC)
            self._change(held.occurrence, occurrence, _Cancelled(now), now)

        return held.described(key)

    async def _schedules_query(
        self,
        query: JobSchedulesQuery,
    ) -> Paginated[JobSchedule]:
        keys = query.keys
        pagination: Pagination = query.pagination
        limit: int = pagination.limit
        check_page_limit(limit)
        after: str | None = _decode_key_token(pagination.token)
        schedules: list[JobSchedule] = []
        for key in sorted(self._schedules):
            if after is not None and key <= after:
                continue  # listed already, the schedule of the token may be gone

            if keys is not None and key not in keys:
                continue

            schedules.append(self._schedules[key].described(key))
            if len(schedules) == limit:
                break

        listed: Sequence[JobSchedule] = tuple(schedules)
        return Paginated(
            listed,
            pagination=pagination.with_token(listed[-1].key if len(listed) == limit else None),
        )


def _wake(
    waiter: Future[None],
    /,
) -> None:
    if not waiter.done():  # woken already, or cancelled
        waiter.set_result(None)


@final
class _SessionWaits:
    # the waits of a session in progress, woken when it closes - a wait raises once it closed
    __slots__ = ("_state",)

    def __init__(self) -> None:
        self._state: set[Future[None]] | Literal["closed"] = set()

    def check_open(self) -> None:
        self._open()

    def add(
        self,
        waiter: Future[None],
        /,
    ) -> None:
        self._open().add(waiter)

    def _open(self) -> set[Future[None]]:
        match self._state:
            case "closed":
                raise RuntimeError("Job store session is closed")

            case waiters:
                return waiters

    def discard(
        self,
        waiter: Future[None],
        /,
    ) -> None:
        match self._state:
            case "closed":
                pass

            case waiters:
                waiters.discard(waiter)

    def close(self) -> None:
        state: set[Future[None]] | Literal["closed"] = self._state
        self._state = "closed"
        match state:
            case "closed":
                pass

            case waiters:
                for waiter in waiters:
                    _wake(waiter)


async def _woken[Key](
    waiters: dict[Key, set[Future[None]]],
    keys: Collection[Key],
    waits: _SessionWaits,
    /,
    *,
    after: float | None = None,
) -> None:
    # until a change wakes the wait under any of the keys, the session closes, or `after` seconds
    # pass when given - a future made for this wait on the running loop, registered only while
    # it waits
    loop = get_running_loop()
    waiter: Future[None] = loop.create_future()
    waits.add(waiter)
    timer: TimerHandle | None = None if after is None else loop.call_later(after, _wake, waiter)
    for key in keys:
        waiters.setdefault(key, set()).add(waiter)

    try:
        await waiter

    finally:
        if timer is not None:
            timer.cancel()

        waits.discard(waiter)
        for key in keys:
            registered: set[Future[None]] = waiters[key]
            registered.discard(waiter)
            if not registered:
                del waiters[key]


def _due(
    following: datetime,
    period: timedelta,
    now: datetime,
) -> datetime:
    # the first point of the grid of following and period strictly after now, the only timing
    # rule of the schedules: integer microseconds, exact
    if now < following:
        return following

    return following + period * ((now - following) // period + 1)


def _on_time(
    outcome: JobReleaseOutcome,
    now: datetime,
) -> tuple[JobAttemptEnd, _State]:
    # the end of the attempt and the state of the job a release before the deadline makes
    match outcome:
        case JobFinish(content=content):
            return JobAttemptFinished(ended=now), _Finished(content)

        case JobFail(detail=detail):
            return JobAttemptFailed(ended=now, detail=detail), "failed"

        case JobRetry(delay=delay, detail=detail):
            return JobAttemptRetried(ended=now, detail=detail), now + timedelta(seconds=delay)

        case JobReturn():
            return JobAttemptReturned(ended=now), now


def _decode_token(
    token: PaginationToken | None,
    /,
) -> UUID | None:
    if token is None:
        return None

    # never echoes the token: it is caller input, made by the store as the text of the
    # identifier of the last job listed
    identifier: UUID | None = None
    if isinstance(token, str):
        try:
            identifier = UUID(token)

        except ValueError:
            pass

    if identifier is None:
        raise ValueError("Invalid job pagination token")

    return identifier


def _decode_key_token(
    token: PaginationToken | None,
    /,
) -> str | None:
    if token is None:
        return None

    # never echoes the token: it is caller input, made by the store as the key of the last
    # schedule listed, which is never empty
    if not isinstance(token, str) or not token:
        raise ValueError("Invalid job schedule pagination token")

    return token


def InMemoryJobsStore() -> JobsStore:
    """
    Create a job store keeping jobs in the memory of the process.

    Jobs live as long as the returned store: every session opened from it shares them, and
    they are lost with the process. Only runtimes of this process can run them. Every time is
    read from the clock of the process. Schedules and pending jobs are all kept, settled jobs
    - finished, failed or cancelled - only the 256 which settled last: once one more settles,
    the one which settled first is removed and the store does not hold it any more. It holds any
    content and never raises ``JobContentRejected``. Its waits are woken by the changes of
    its jobs and by timers to the time a job is claimable from, never by reading it
    periodically. Use it for development, tests and applications whose jobs may be lost on
    restart, and a persistent store, such as ``PostgresJobStore``, otherwise.

    Returns
    -------
    JobsStore
        The store, opened by ``Jobs.scope``.

    Raises
    ------
    ValueError
        From the operations of its session: for a time limit which is not finite, above 0 and
        at most ``MAXIMUM_TIME_LIMIT`` (365 days) in ``claim``, for a retry delay which is not
        finite, at least 0 and at most ``MAXIMUM_TIME_LIMIT`` in ``release``, for a limit
        outside 1 to 1000 or a malformed pagination token in ``query`` and ``schedules`` - one
        which is not the text of an identifier in ``query``, and one which is not a string or is
        empty in ``schedules``, where any other is taken as the key to list after - and for an
        empty key, a period or a delay out of its range in ``schedule``.

    Examples
    --------
    >>> async with ctx.scope("app"), Jobs.scope(store=InMemoryJobsStore()):
    ...     job = await Jobs.spawn(build_report, ReportRequest(month="2026-11"))
    """
    return JobsStore(opening=_InMemoryJobs().open)
