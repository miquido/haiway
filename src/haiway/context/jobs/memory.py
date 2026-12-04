from collections.abc import AsyncGenerator, Collection, Mapping, MutableMapping, Sequence, Set
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import final
from uuid import UUID, uuid7

from haiway.context.jobs.checks import check_page_limit, check_retry_delay, check_time_limit
from haiway.context.jobs.store import JobsStore, JobsStoreSession
from haiway.context.jobs.types import (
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
        "content",
        "created",
        "name",
        "origin",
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

    def claimable(
        self,
        now: datetime,
    ) -> bool:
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
        # claimed last by the runner, not ended by that claim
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
        )


@final
class _InMemoryJobs:
    __slots__ = ("_jobs",)

    def __init__(self) -> None:
        # insertion order is the order of creation, oldest first
        self._jobs: MutableMapping[UUID, _Job] = {}

    @asynccontextmanager
    async def open(self) -> AsyncGenerator[JobsStoreSession]:
        yield JobsStoreSession(
            recording=self._record,
            claiming=self._claim,
            releasing=self._release,
            fetching=self._fetch,
            querying=self._query,
        )

    async def _record(
        self,
        name: str,
        argument: str,
        origin: ObservabilityLink | Missing,
    ) -> UUID:
        identifier: UUID = uuid7()
        self._jobs[identifier] = _Job(name, argument, origin, datetime.now(UTC))
        return identifier

    async def _claim(
        self,
        runner: UUID,
        limits: Mapping[str, float],
    ) -> JobRequest | None:
        for name, time_limit in limits.items():
            check_time_limit(name, time_limit)

        now: datetime = datetime.now(UTC)
        for identifier, job in self._jobs.items():
            if job.name not in limits or not job.claimable(now):
                continue

            job.attempts.append(
                JobAttempt(
                    runner=runner,
                    started=now,
                    deadline=now + timedelta(seconds=limits[job.name]),
                )
            )
            return JobRequest(
                name=job.name,
                identifier=identifier,
                content=job.argument,
                attempt=len(job.attempts),
                origin=job.origin,
            )

        return None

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

    async def _fetch(
        self,
        identifier: UUID,
    ) -> JobResult | JobError | Missing:
        job: _Job | None = self._jobs.get(identifier)
        if job is None or not job.attempts:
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
        after: UUID | None = _decode_token(pagination.token, self._jobs)
        summaries: list[JobSummary] = []
        passed: bool = after is None
        for identifier, job in self._jobs.items():
            if not passed:
                passed = identifier == after
                continue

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
    jobs: Mapping[UUID, _Job],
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

    if identifier is None or identifier not in jobs:
        raise ValueError("Invalid job pagination token")

    return identifier


def InMemoryJobsStore() -> JobsStore:
    """
    Create a job store keeping jobs in the memory of the process.

    Jobs live as long as the returned store: every session opened from it shares them, and
    they are lost with the process. Only runtimes of this process can run them. Every time is
    read from the clock of the process. Jobs are never removed, so the store grows with every
    spawn for as long as it lives - use it for development, tests and applications whose jobs
    may be lost on restart, and a persistent store, such as ``PostgresJobStore``, otherwise.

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
