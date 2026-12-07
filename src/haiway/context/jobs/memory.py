from collections.abc import AsyncGenerator, Sequence
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Final, final
from uuid import UUID, uuid4

from haiway.context.jobs.checks import check_page_limit, check_retry_delay, check_time_limit
from haiway.context.jobs.store import JobsStore, JobsStoreSession
from haiway.context.jobs.types import (
    JobAttempt,
    JobAttemptFailed,
    JobAttemptFinished,
    JobAttemptRetried,
    JobAttemptReturned,
    JobCancel,
    JobCancelled,
    JobClaim,
    JobError,
    JobFail,
    JobFetch,
    JobFetchOutcome,
    JobFinish,
    JobPending,
    JobQuery,
    JobRelease,
    JobReleaseOutcome,
    JobRequest,
    JobResult,
    JobRetry,
    JobReturn,
    JobSpawn,
    JobSummary,
)
from haiway.context.observability import ObservabilityLink
from haiway.types import Missing, missing
from haiway.utils.pagination import Paginated, Pagination, PaginationToken

__all__ = ("InMemoryJobsStore",)

# settled jobs kept by the store, the oldest settled is removed once a newer one exceeds it
_SETTLED_LIMIT: Final[int] = 256


@final
class _Job:
    __slots__ = (
        "argument",
        "attempts",
        "cancelled",
        "content",
        "created",
        "name",
        "origin",
        "sequence",
    )

    def __init__(
        self,
        sequence: int,
        name: str,
        argument: str,
        origin: ObservabilityLink | Missing,
        now: datetime,
    ) -> None:
        self.sequence: int = sequence
        self.name: str = name
        self.argument: str = argument
        self.origin: ObservabilityLink | Missing = origin
        self.attempts: list[JobAttempt] = []
        self.created: datetime = now
        self.cancelled: datetime | None = None
        # the result of a finished job
        self.content: str | None = None

    def settled(self) -> bool:
        # its outcome is fixed: cancelled, finished or failed
        return self.cancelled is not None or (
            bool(self.attempts)
            and isinstance(
                self.attempts[-1].end,
                JobAttemptFinished | JobAttemptFailed,
            )
        )

    def claimable(
        self,
        now: datetime,
    ) -> bool:
        if self.cancelled is not None:
            return False

        if not self.attempts:
            return True

        attempt: JobAttempt = self.attempts[-1]
        match attempt.end:
            case JobAttemptRetried(retry=retry):
                return retry <= now

            case JobAttemptReturned():
                return True

            case JobAttemptFinished() | JobAttemptFailed():
                return False

            case missing.Missing:  # not ended
                return attempt.deadline <= now

    def tries(self) -> int:
        # the attempts given back without a failure are not counted
        return sum(
            1 for attempt in self.attempts if not isinstance(attempt.end, JobAttemptReturned)
        )

    def held_by(
        self,
        runner: UUID,
    ) -> bool:
        # claimed last by the runner, not ended by that claim
        return (
            self.cancelled is None
            and bool(self.attempts)
            and self.attempts[-1].runner == runner
            and self.attempts[-1].end is Missing
            and self.content is None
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
            cancelled=Missing if self.cancelled is None else self.cancelled,
        )


@final
class _InMemoryJobs:
    __slots__ = ("_jobs", "_sequence", "_settled")

    def __init__(self) -> None:
        # insertion order is the order of creation, oldest first, which is the order of the
        # sequence numbers: pagination resumes after a sequence number by comparing them,
        # the identifiers are random and carry no order
        self._jobs: dict[UUID, _Job] = {}
        # the sequence number of the last job recorded
        self._sequence: int = 0
        # the settled jobs in the order they settled, oldest first
        self._settled: dict[UUID, None] = {}

    @asynccontextmanager
    async def open(self) -> AsyncGenerator[JobsStoreSession]:
        yield JobsStoreSession(
            recording=self._record,
            claiming=self._claim,
            releasing=self._release,
            fetching=self._fetch,
            cancelling=self._cancel,
            querying=self._query,
        )

    async def _record(
        self,
        spawn: JobSpawn,
    ) -> UUID:
        identifier: UUID = uuid4()
        self._sequence += 1
        self._jobs[identifier] = _Job(
            self._sequence,
            spawn.name,
            spawn.argument,
            spawn.origin,
            datetime.now(UTC),
        )
        return identifier

    def _keep_settled(
        self,
        identifier: UUID,
    ) -> None:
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
        for identifier, job in self._jobs.items():
            if job.name not in limits or not job.claimable(now):
                continue

            job.attempts.append(
                JobAttempt(
                    runner=claim.runner,
                    started=now,
                    deadline=now + timedelta(seconds=limits[job.name]),
                )
            )
            return JobRequest(
                name=job.name,
                identifier=identifier,
                content=job.argument,
                attempt=job.tries(),
                origin=job.origin,
            )

        return None

    async def _release(
        self,
        release: JobRelease,
    ) -> None:
        outcome: JobReleaseOutcome = release.outcome
        if isinstance(outcome, JobRetry):
            check_retry_delay(outcome.delay)

        job: _Job | None = self._jobs.get(release.identifier)
        if job is None or not job.held_by(release.runner):
            return  # settled, reclaimed, given back or unknown

        now: datetime = datetime.now(UTC)
        attempt: JobAttempt = job.attempts[-1]
        match outcome:
            case JobFinish(content=content):
                job.content = content
                job.attempts[-1] = attempt.updating(end=JobAttemptFinished(ended=now))

            case JobFail(detail=detail):
                job.attempts[-1] = attempt.updating(end=JobAttemptFailed(ended=now, detail=detail))

            case JobRetry(delay=delay, detail=detail):
                job.attempts[-1] = attempt.updating(
                    end=JobAttemptRetried(
                        ended=now,
                        detail=detail,
                        retry=now + timedelta(seconds=delay),
                    )
                )

            case JobReturn():
                job.attempts[-1] = attempt.updating(end=JobAttemptReturned(ended=now))

        if job.settled():
            self._keep_settled(release.identifier)

    async def _cancel(
        self,
        cancel: JobCancel,
    ) -> JobSummary | Missing:
        identifier: UUID = cancel.identifier
        job: _Job | None = self._jobs.get(identifier)
        if job is None:
            return Missing

        if not job.settled():  # a settled job, cancelled included, is left as it is
            job.cancelled = datetime.now(UTC)
            self._keep_settled(identifier)

        return job.summary(identifier)

    async def _fetch(
        self,
        fetch: JobFetch,
    ) -> JobFetchOutcome:
        identifier: UUID = fetch.identifier
        job: _Job | None = self._jobs.get(identifier)
        if job is None:
            return Missing

        if job.cancelled is not None:
            return JobCancelled(name=job.name, identifier=identifier)

        if not job.attempts:
            return JobPending(name=job.name, identifier=identifier)

        match job.attempts[-1].end:
            case JobAttemptFinished():
                assert job.content is not None  # nosec: B101
                return JobResult(name=job.name, identifier=identifier, content=job.content)

            case JobAttemptFailed(detail=detail):
                return JobError(name=job.name, identifier=identifier, detail=detail)

            case JobAttemptRetried() | JobAttemptReturned() | missing.Missing:
                return JobPending(name=job.name, identifier=identifier)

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
        after: int | None = _decode_token(pagination.token)
        summaries: list[JobSummary] = []
        last: int = 0
        for identifier, job in self._jobs.items():
            if after is not None and job.sequence <= after:
                continue  # listed already, the job of the token may be gone

            if identifiers is not None and identifier not in identifiers:
                continue

            if names is not None and job.name not in names:
                continue

            summary: JobSummary = job.summary(identifier)
            if statuses is not None and summary.status not in statuses:
                continue

            summaries.append(summary)
            last = job.sequence
            if len(summaries) == limit:
                break

        listed: Sequence[JobSummary] = tuple(summaries)
        return Paginated(
            listed,
            pagination=pagination.with_token(str(last) if len(listed) == limit else None),
        )


def _decode_token(
    token: PaginationToken | None,
    /,
) -> int | None:
    if token is None:
        return None

    # never echoes the token: it is caller input, made by the store as the text of the
    # sequence number of the last job listed
    if isinstance(token, str) and token.isascii() and token.isdecimal():
        try:
            return int(token)

        except ValueError:  # beyond the limit of digits of an integer
            pass

    raise ValueError("Invalid job pagination token")


def InMemoryJobsStore() -> JobsStore:
    """
    Create a job store keeping jobs in the memory of the process.

    Jobs live as long as the returned store: every session opened from it shares them, and
    they are lost with the process. Only runtimes of this process can run them. Every time is
    read from the clock of the process. Pending jobs are all kept, settled jobs - finished,
    failed or cancelled - only the 256 which settled last: once one more settles, the one
    which settled first is removed and the store does not hold it any more. It holds any
    content and never raises ``JobContentRejected``. Identifiers are random ``uuid4`` values.
    Use it for development, tests and applications whose jobs may be lost on restart, and a
    persistent store, such as
    ``PostgresJobStore``, otherwise.

    Returns
    -------
    JobsStore
        The store, opened by ``Jobs.scope``.

    Raises
    ------
    ValueError
        From the operations of its session: for a time limit which is not finite, above 0 and
        at most ``MAXIMUM_TIME_LIMIT`` (365 days) in ``claim``, for a retry delay which is not
        finite, at least 0 and at most ``MAXIMUM_TIME_LIMIT`` in ``release``, and for a limit
        outside 1 to 1000 or a pagination token the store did not make in ``query``.

    Examples
    --------
    >>> async with ctx.scope("app"), Jobs.scope(store=InMemoryJobsStore()):
    ...     job = await Jobs.spawn(build_report, ReportRequest(month="2026-11"))
    """
    return JobsStore(opening=_InMemoryJobs().open)
