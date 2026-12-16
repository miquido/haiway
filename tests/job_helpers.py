import asyncio
from collections.abc import AsyncGenerator, Awaitable
from contextlib import asynccontextmanager
from typing import Any, final
from uuid import UUID, uuid4

from haiway import ObservabilityLink, State
from haiway.context.jobs import (
    Job,
    JobCancel,
    JobClaim,
    JobClaimWait,
    JobError,
    JobFail,
    JobFetch,
    JobFinish,
    JobOutcomeWait,
    JobPending,
    JobQuery,
    JobRelease,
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
    JobsStoreSession,
    JobSummary,
)
from haiway.types import Missing
from haiway.utils.pagination import Paginated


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
        self.returned: bool = False  # given back without a failure, not counted as a try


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

    @property
    def returns(self) -> int:
        return sum(1 for claim in self.claims if claim.returned)


@final
class MemoryStore:
    """A store of the test, claimable after a give back once its delay passed."""

    def __init__(self) -> None:
        self.jobs: dict[UUID, Stored] = {}

    async def record(
        self,
        spawn: JobSpawn,
    ) -> UUID:
        identifier: UUID = uuid4()
        self.jobs[identifier] = Stored(spawn.name, spawn.argument, spawn.origin)
        return identifier

    async def claim(
        self,
        claim: JobClaim,
    ) -> JobRequest | None:
        now: float = asyncio.get_running_loop().time()
        for identifier, job in self.jobs.items():
            if job.outcome is not None or job.name not in claim.limits:
                continue

            if job.claims and (job.claims[-1].retry is None or job.claims[-1].retry > now):
                continue  # running, the tests never let a deadline pass

            job.claims.append(Claim(claim.runner, claim.limits[job.name]))
            return JobRequest(
                name=job.name,
                identifier=identifier,
                content=job.argument,
                # the claims given back without a failure are not counted
                attempt=sum(1 for claimed in job.claims if not claimed.returned),
                origin=job.origin,
            )

        return None

    async def release(
        self,
        release: JobRelease,
    ) -> None:
        job: Stored = self.jobs[release.identifier]
        assert job.outcome is None
        assert job.claims[-1].runner == release.runner
        assert job.claims[-1].retry is None
        match release.outcome:
            case JobRetry() as retry:
                job.retries.append(retry)
                job.claims[-1].retry = asyncio.get_running_loop().time() + retry.delay

            case JobReturn():
                job.claims[-1].returned = True
                job.claims[-1].retry = asyncio.get_running_loop().time()

            case JobFinish(content=content):
                job.outcome = JobResult(
                    name=job.name,
                    identifier=release.identifier,
                    content=content,
                )

            case JobFail(detail=detail):
                job.outcome = JobError(
                    name=job.name,
                    identifier=release.identifier,
                    detail=detail,
                )

    async def fetch(
        self,
        fetch: JobFetch,
    ) -> JobResult | JobError | JobPending | Missing:
        job: Stored | None = self.jobs.get(fetch.identifier)
        if job is None:
            return Missing

        if job.outcome is None:
            return JobPending(name=job.name, identifier=fetch.identifier)

        return job.outcome

    async def await_claimable(
        self,
        wait: JobClaimWait,
    ) -> None:
        await asyncio.sleep(0.01)  # a store which polls: claimed after every read

    async def await_outcome(
        self,
        wait: JobOutcomeWait,
    ) -> JobSettledOutcome:
        while True:
            outcome: JobResult | JobError | JobPending | Missing = await self.fetch(
                JobFetch(identifier=wait.identifier)
            )
            if not isinstance(outcome, JobPending):
                return outcome

            await asyncio.sleep(0.01)

    async def query(
        self,
        query: JobQuery,
    ) -> Paginated[JobSummary]:
        raise NotImplementedError("the tests do not list the jobs of this store")

    async def cancel(
        self,
        cancel: JobCancel,
    ) -> JobSummary | Missing:
        raise NotImplementedError("the tests do not cancel the jobs of this store")

    async def schedule(
        self,
        put: JobSchedulePut,
    ) -> JobSchedule:
        raise NotImplementedError("the tests do not schedule the jobs of this store")

    async def unschedule(
        self,
        drop: JobScheduleDrop,
    ) -> JobSchedule | Missing:
        raise NotImplementedError("the tests do not schedule the jobs of this store")

    async def schedules(
        self,
        query: JobSchedulesQuery,
    ) -> Paginated[JobSchedule]:
        raise NotImplementedError("the tests do not schedule the jobs of this store")

    @asynccontextmanager
    async def open(self) -> AsyncGenerator[JobsStoreSession]:
        yield JobsStoreSession(
            recording=self.record,
            claiming=self.claim,
            claim_awaiting=self.await_claimable,
            releasing=self.release,
            fetching=self.fetch,
            outcome_awaiting=self.await_outcome,
            cancelling=self.cancel,
            querying=self.query,
            scheduling=self.schedule,
            unscheduling=self.unschedule,
            schedules_querying=self.schedules,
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
