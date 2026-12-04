from collections.abc import AsyncGenerator, Collection, Mapping, Sequence, Set
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import final
from uuid import UUID, uuid7

from haiway.context.jobs.checks import check_page_limit, check_retry_delay, check_time_limit
from haiway.context.jobs.store import JobsStore, JobsStoreSession
from haiway.context.jobs.types import (
    JOB_CANCELLED_DETAIL,
    JobAttempt,
    JobAttemptFailed,
    JobAttemptFinished,
    JobAttemptRetried,
    JobError,
    JobRequest,
    JobResult,
    JobRetry,
    JobStatus,
    JobSummary,
)
from haiway.context.observability import ObservabilityLink
from haiway.types import Missing
from haiway.utils.pagination import Paginated, Pagination, PaginationToken

__all__ = ("InMemoryJobsStore",)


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
        "retained",
    )

    def __init__(
        self,
        name: str,
        argument: str,
        origin: ObservabilityLink | Missing,
        now: datetime,
    ) -> None:
        self.name: str = name
        self.argument: str = argument
        self.origin: ObservabilityLink | Missing = origin
        self.attempts: list[JobAttempt] = []
        self.created: datetime = now
        # the result of a finished job
        self.content: str | None = None
        self.cancelled: datetime | Missing = Missing
        # handles kept to the job, the one of its recording included
        self.retained: int = 1

    def settled(
        self,
        now: datetime,
    ) -> bool:
        if self.cancelled is Missing:
            return bool(self.attempts) and isinstance(
                self.attempts[-1].end,
                JobAttemptFinished | JobAttemptFailed,
            )

        # cancelled: settled once the runner of its last attempt can no longer release it,
        # it released or its deadline passed
        if not self.attempts:
            return True

        attempt: JobAttempt = self.attempts[-1]
        return attempt.end is not Missing or attempt.deadline <= now

    def claimable(
        self,
        now: datetime,
    ) -> bool:
        if self.cancelled is not Missing:
            return False

        if not self.attempts:
            return True

        attempt: JobAttempt = self.attempts[-1]
        match attempt.end:
            case JobAttemptRetried(retry=retry):
                return retry <= now

            case JobAttemptFinished() | JobAttemptFailed():
                return False

            case _:  # not ended
                return attempt.deadline <= now

    def held_by(
        self,
        runner: UUID,
    ) -> bool:
        # claimed last by the runner, not ended by that claim - also when cancelled meanwhile
        return (
            bool(self.attempts)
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
            cancelled=self.cancelled,
        )


@final
class _InMemoryJobs:
    __slots__ = ("_jobs",)

    def __init__(self) -> None:
        # insertion order is the order of creation, oldest first, which is the order of the
        # identifiers: pagination resumes after an identifier by comparing them
        self._jobs: dict[UUID, _Job] = {}

    @asynccontextmanager
    async def open(self) -> AsyncGenerator[JobsStoreSession]:
        yield JobsStoreSession(
            recording=self._record,
            claiming=self._claim,
            releasing=self._release,
            fetching=self._fetch,
            querying=self._query,
            cancelling=self._cancel,
            retaining=self._retain,
            forgetting=self._forget,
        )

    async def _record(
        self,
        name: str,
        argument: str,
        origin: ObservabilityLink | Missing,
    ) -> UUID:
        identifier: UUID = uuid7()
        assert next(reversed(self._jobs), identifier) <= identifier  # nosec: B101
        self._jobs[identifier] = _Job(name, argument, origin, datetime.now(UTC))
        return identifier

    async def _cancel(
        self,
        identifier: UUID,
    ) -> bool:
        job: _Job | None = self._jobs.get(identifier)
        if job is None:
            return False

        now: datetime = datetime.now(UTC)
        if not job.settled(now):
            job.cancelled = now
            self._prune(identifier, job, now)

        return True

    def _retain(
        self,
        identifier: UUID,
    ) -> None:
        job: _Job | None = self._jobs.get(identifier)
        if job is not None:
            job.retained += 1

    def _forget(
        self,
        identifier: UUID,
    ) -> None:
        job: _Job | None = self._jobs.get(identifier)
        if job is not None:
            job.retained -= 1
            self._prune(identifier, job, datetime.now(UTC))

    def _prune(
        self,
        identifier: UUID,
        job: _Job,
        now: datetime,
    ) -> None:
        # a settled job nobody keeps a handle to cannot be asked for any more
        if job.retained <= 0 and job.settled(now):
            del self._jobs[identifier]

    async def _claim(
        self,
        runner: UUID,
        limits: Mapping[str, float],
    ) -> JobRequest | None:
        for name, time_limit in limits.items():
            check_time_limit(name, time_limit)

        now: datetime = datetime.now(UTC)
        request: JobRequest | None = None
        # cancelled jobs nobody keeps a handle to, whose runtime stopped before it released
        abandoned: list[UUID] = []
        for identifier, job in self._jobs.items():
            if job.cancelled is not Missing and job.retained <= 0 and job.settled(now):
                abandoned.append(identifier)
                continue

            if job.name not in limits or not job.claimable(now):
                continue

            job.attempts.append(
                JobAttempt(
                    runner=runner,
                    started=now,
                    deadline=now + timedelta(seconds=limits[job.name]),
                )
            )
            request = JobRequest(
                name=job.name,
                identifier=identifier,
                content=job.argument,
                attempt=len(job.attempts),
                origin=job.origin,
            )
            break

        for identifier in abandoned:
            del self._jobs[identifier]

        return request

    async def _release(
        self,
        runner: UUID,
        result: JobResult | JobError | JobRetry,
    ) -> None:
        if isinstance(result, JobRetry):
            check_retry_delay(result.delay)

        job: _Job | None = self._jobs.get(result.identifier)
        if job is None or not job.held_by(runner):
            return  # settled, reclaimed, given back or unknown

        now: datetime = datetime.now(UTC)
        attempt: JobAttempt = job.attempts[-1]
        if job.cancelled is not Missing:
            # only ends the open attempt, nothing else of a cancelled job changes
            if isinstance(result, JobError):
                job.attempts[-1] = attempt.updating(
                    end=JobAttemptFailed(ended=now, detail=JOB_CANCELLED_DETAIL)
                )
                self._prune(result.identifier, job, now)

            return

        match result:
            case JobResult(content=content):
                job.content = content
                job.attempts[-1] = attempt.updating(end=JobAttemptFinished(ended=now))

            case JobError(detail=detail):
                job.attempts[-1] = attempt.updating(end=JobAttemptFailed(ended=now, detail=detail))

            case JobRetry(delay=delay, detail=detail):
                job.attempts[-1] = attempt.updating(
                    end=JobAttemptRetried(
                        ended=now,
                        detail=detail,
                        retry=now + timedelta(seconds=delay),
                    )
                )

        self._prune(result.identifier, job, now)

    async def _fetch(
        self,
        identifier: UUID,
    ) -> JobResult | JobError | Missing:
        job: _Job | None = self._jobs.get(identifier)
        if job is None:
            return Missing

        if job.cancelled is not Missing:
            return JobError(name=job.name, identifier=identifier, detail=JOB_CANCELLED_DETAIL)

        if not job.attempts:
            return Missing

        match job.attempts[-1].end:
            case JobAttemptFinished():
                assert job.content is not None  # nosec: B101
                return JobResult(name=job.name, identifier=identifier, content=job.content)

            case JobAttemptFailed(detail=detail):
                return JobError(name=job.name, identifier=identifier, detail=detail)

            case _:
                return Missing

    async def _query(
        self,
        identifiers: Set[UUID] | None,
        names: Collection[str] | None,
        statuses: Collection[JobStatus] | None,
        pagination: Pagination,
    ) -> Paginated[JobSummary]:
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


def InMemoryJobsStore() -> JobsStore:
    """
    Create a job store keeping jobs in the memory of the process.

    Jobs live as long as the returned store: every session opened from it shares them, and
    they are lost with the process. Only runtimes of this process can run them. Every time is
    read from the clock of the process. A settled job - finished, failed or cancelled - is
    removed once no handle to it is kept (a cancelled one once its running attempt released or
    passed its deadline): the handle ``Jobs.spawn`` returned and every one
    ``Jobs.handle`` returned count until they are garbage collected, and the job is removed
    as soon as it is settled and the last of them is gone. Until then it can be listed,
    fetched and waited for, afterwards the store does not hold it. A job recorded through the
    session directly is kept by the recording until it is forgotten. Use it for development,
    tests and applications whose jobs may be lost on restart, and a persistent store, such as
    ``PostgresJobStore``, otherwise.

    Returns
    -------
    JobsStore
        The store, opened by ``Jobs.scope``.

    Raises
    ------
    ValueError
        From the operations of its session: for a time limit which is not finite and above 0
        in ``claim``, for a retry delay which is not finite and at least 0 in ``release``, and
        for a limit outside 1 to 1000 or a pagination token the store did not make in
        ``query``.

    Examples
    --------
    >>> async with ctx.scope("app"), Jobs.scope(store=InMemoryJobsStore()):
    ...     job = await Jobs.spawn(build_report, ReportRequest(month="2026-11"))
    """
    return JobsStore(opening=_InMemoryJobs().open)
