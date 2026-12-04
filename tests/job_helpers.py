import asyncio
from collections.abc import AsyncGenerator, Awaitable, Collection, Mapping, Set
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any, final
from uuid import UUID, uuid4

from haiway import ObservabilityLink, State
from haiway.context.jobs import (
    Job,
    JobError,
    JobRequest,
    JobResult,
    JobRetry,
    JobsStoreSession,
    JobStatus,
    JobSummary,
)
from haiway.types import Missing
from haiway.utils.pagination import Paginated, Pagination


class Request(State):
    n: int = 0


class Output(State):
    n: int = 0


@final
class Claim:
    def __init__(
        self,
        runner: UUID,
        limit: float,
    ) -> None:
        self.runner: UUID = runner
        self.limit: float = limit
        self.retry: float | None = None  # loop time of the retry once given back


@final
class Stored:
    def __init__(
        self,
        name: str,
        argument: str,
        origin: ObservabilityLink | Missing = Missing,
    ) -> None:
        self.name: str = name
        self.argument: str = argument
        self.origin: ObservabilityLink | Missing = origin
        self.claims: list[Claim] = []
        self.retries: list[JobRetry] = []
        self.outcome: JobResult | JobError | None = None


@final
class MemoryStore:
    """A store of the test, claimable after a give back once its delay passed."""

    def __init__(self) -> None:
        self.jobs: dict[UUID, Stored] = {}

    async def record(
        self,
        name: str,
        argument: str,
        origin: ObservabilityLink | Missing = Missing,
    ) -> UUID:
        identifier: UUID = uuid4()
        self.jobs[identifier] = Stored(name, argument, origin)
        return identifier

    async def claim(
        self,
        runner: UUID,
        limits: Mapping[str, float],
    ) -> JobRequest | None:
        now: float = asyncio.get_running_loop().time()
        for identifier, job in self.jobs.items():
            if job.outcome is not None or job.name not in limits:
                continue

            if job.claims and (job.claims[-1].retry is None or job.claims[-1].retry > now):
                continue  # running, the tests never let a deadline pass

            job.claims.append(Claim(runner, limits[job.name]))
            return JobRequest(
                name=job.name,
                identifier=identifier,
                content=job.argument,
                attempt=len(job.claims),
                origin=job.origin,
            )

        return None

    async def release(
        self,
        runner: UUID,
        result: JobResult | JobError | JobRetry,
    ) -> None:
        job: Stored = self.jobs[result.identifier]
        assert job.outcome is None
        assert job.claims[-1].runner == runner
        assert job.claims[-1].retry is None
        match result:
            case JobRetry():
                job.retries.append(result)
                job.claims[-1].retry = asyncio.get_running_loop().time() + result.delay

            case outcome:
                job.outcome = outcome

    async def fetch(
        self,
        identifier: UUID,
    ) -> JobResult | JobError | Missing:
        job: Stored | None = self.jobs.get(identifier)
        if job is None or job.outcome is None:
            return Missing

        return job.outcome

    async def query(
        self,
        identifiers: Set[UUID] | None,
        names: Collection[str] | None,
        statuses: Collection[JobStatus] | None,
        pagination: Pagination,
    ) -> Paginated[JobSummary]:
        # only what the runtime asks for: a job listed by its identifier
        assert identifiers is not None and names is None and statuses is None
        now: datetime = datetime.now(UTC)
        return Paginated(
            tuple(
                JobSummary(
                    name=self.jobs[identifier].name,
                    identifier=identifier,
                    attempts=(),
                    created=now,
                )
                for identifier in identifiers
                if identifier in self.jobs
            ),
            pagination=pagination.with_token(None),
        )

    async def cancel(
        self,
        identifier: UUID,
    ) -> bool:
        return identifier in self.jobs

    @asynccontextmanager
    async def open(self) -> AsyncGenerator[JobsStoreSession]:
        yield JobsStoreSession(
            recording=self.record,
            claiming=self.claim,
            releasing=self.release,
            fetching=self.fetch,
            querying=self.query,
            cancelling=self.cancel,
        )


async def settled(
    store: MemoryStore,
    identifier: UUID,
) -> JobResult | JobError:
    async with asyncio.timeout(5):
        while True:
            outcome: Any = store.jobs[identifier].outcome
            if outcome is not None:
                return outcome

            await asyncio.sleep(0.001)


async def settled_result[Result: State](
    job: Job[Result],
    *,
    timeout: float = 5.0,
) -> Result:
    # result() does not wait: poll it until the job has an outcome
    async with asyncio.timeout(timeout):
        while True:
            result: Result | Missing = await job.result()
            if result is not Missing:
                return result

            await asyncio.sleep(0.005)


async def wait_for(
    awaitable: Awaitable[Any],
    timeout: float = 2.0,
) -> Any:
    async with asyncio.timeout(timeout):
        return await awaitable
