from asyncio import (
    CancelledError,
    Event,
    Semaphore,
    Task,
    Timeout,
    current_task,
    get_running_loop,
    shield,
    timeout,
    timeout_at,
    wait,
)
from contextvars import copy_context
from typing import Any, Final, final
from uuid import UUID, uuid7

from haiway.attributes import State
from haiway.context.access import ctx
from haiway.context.jobs.checks import check_retry_delay
from haiway.context.jobs.registration import JobFunction, JobsRegistry
from haiway.context.jobs.store import JobsStoreSession
from haiway.context.jobs.types import JobError, JobRequest, JobResult, JobRetry
from haiway.context.tasks import ContextTaskGroup
from haiway.types import Missing

__all__ = ("JobsExecutor",)

# seconds an idle worker waits before claiming again, doubled after every empty claim
_IDLE_DELAY_MIN: Final[float] = 0.05
_IDLE_DELAY_MAX: Final[float] = 2.0


@final
class JobsExecutor:
    def __init__(
        self,
        *,
        store: JobsStoreSession,
        concurrency_limit: int,
    ) -> None:
        self._store_session: JobsStoreSession = store
        self._concurrency_limit: int = concurrency_limit
        self._executor: Task[None] | None = None
        # set and replaced on every spawn of this process, waking the idle workers
        self._spawned: Event = Event()
        self._idle_delay: float = _IDLE_DELAY_MIN
        # set and replaced on every release of this runtime, waking the waiting results
        self._released: Event = Event()
        # releases in flight, awaited by the shutdown before the session closes
        self._releases: set[Task[None]] = set()

    def notify(self) -> None:
        # a job was spawned, idle workers claim at once
        self._spawned.set()
        self._spawned = Event()

    @property
    def released(self) -> Event:
        # set by the next release of this runtime
        return self._released

    async def startup(self) -> None:
        assert self._executor is None  # nosec: B101
        self._executor = get_running_loop().create_task(
            self._start_execution(),
            context=copy_context(),
        )

    async def shutdown(self) -> None:
        assert self._executor is not None  # nosec: B101
        self._executor.cancel()
        try:
            await self._executor

        except BaseException:
            pass  # ignore, just wait

        finally:
            while self._releases:  # outcomes still being stored
                await wait(tuple(self._releases))

            # the task keeps the context it ran in, which holds the runtime holding this
            # executor - dropping it lets the state of the context go without a collection
            self._executor = None

    async def _start_execution(self) -> None:
        assert self._concurrency_limit > 0  # nosec: B101
        # local task group for more granular management
        async with ContextTaskGroup() as group:
            # the slot of the task being spawned is not counted, so waiting for a free
            # one happens right after a spawn instead of ahead of it - which keeps the
            # source from being consumed any further than the running tasks allow
            slots: Semaphore = Semaphore(self._concurrency_limit - 1)

            def complete(
                task: Task[None],
                /,
            ) -> None:
                slots.release()  # free the slot for the next task

            while True:  # until cancelled by the shutdown
                # not kept in a local: the frame outlives the loop in the traceback of its
                # cancellation, which would keep the task and the context it holds
                group.run(self._execute_job).add_done_callback(complete)
                await slots.acquire()

    async def _execute_job(self) -> None:
        # the store counts the deadline from within the claim, counting the time limit from
        # before it keeps the local limit from ending past the deadline
        claimed: float = get_running_loop().time()
        # taken before the claim, so a spawn made while claiming is not missed
        spawned: Event = self._spawned
        # a runner of its own for each claim, so only this claim may release what it claimed -
        # not a late try of an earlier claim of this runtime, which expired
        runner: UUID = uuid7()
        request: JobRequest | None
        try:
            request = await self._store_session.claim(
                runner=runner,
                limits=JobsRegistry.limits(),  # request only registered jobs
            )

        except CancelledError:
            raise  # stopping

        except BaseException as exc:  # the store is unavailable, claim again after a while
            ctx.log_error(
                "Claiming jobs failed: %s",
                exc.__class__.__qualname__,
            )
            request = None

        if request is None:
            await self._idle(spawned)
            return  # try again - polling

        self._idle_delay = _IDLE_DELAY_MIN

        outcome: JobResult | JobError | JobRetry
        try:
            outcome = await self._run(
                request,
                claimed=claimed,
            )

        except CancelledError as exc:  # stopping, never retried
            await self._release(
                runner,
                JobError(
                    name=request.name,
                    identifier=request.identifier,
                    detail=exc.__class__.__qualname__,
                ),
            )
            raise

        except BaseException as exc:  # the result or a retry setting of the job failed
            ctx.log_error(
                "Settling job %s failed: %s",
                request.identifier,
                exc.__class__.__qualname__,
            )
            outcome = JobError(
                name=request.name,
                identifier=request.identifier,
                detail=exc.__class__.__qualname__,
            )

        await self._release(runner, outcome)

    async def _release(
        self,
        runner: UUID,
        result: JobResult | JobError | JobRetry,
        /,
    ) -> None:
        # a task of its own, which the cancellation of the worker does not stop and the
        # shutdown waits for, so an outcome is stored before the session closes
        release: Task[None] = get_running_loop().create_task(self._releasing(runner, result))
        self._releases.add(release)
        release.add_done_callback(self._releases.discard)
        await shield(release)

    async def _releasing(
        self,
        runner: UUID,
        result: JobResult | JobError | JobRetry,
        /,
    ) -> None:
        try:
            await self._store_session.release(
                runner=runner,
                result=result,
            )
            self._released.set()
            self._released = Event()

        except BaseException as exc:
            # the job stays claimed until its deadline passes, the claim after it counts it
            # as a try - the same as a crash of the runtime
            ctx.log_error(
                "Releasing job %s failed: %s",
                result.identifier,
                exc.__class__.__qualname__,
            )

    async def _idle(
        self,
        spawned: Event,
        /,
    ) -> None:
        delay: float = self._idle_delay
        self._idle_delay = min(delay * 2, _IDLE_DELAY_MAX)
        try:
            async with timeout(delay):
                await spawned.wait()

        except TimeoutError:
            pass  # nothing spawned here meanwhile, poll the store again

    async def _run(
        self,
        request: JobRequest,
        /,
        *,
        claimed: float,
    ) -> JobResult | JobError | JobRetry:
        try:
            job: JobFunction[Any, Any] = JobsRegistry.job(request.name)
            if request.attempt > job._retry_limit + 1:  # pyright: ignore[reportPrivateUsage]
                # the tries were used up by claims which passed their deadline without a release,
                # of a runtime which stopped or crashed - the job is not run again
                return JobError(
                    name=request.name,
                    identifier=request.identifier,
                    detail=TimeoutError.__qualname__,
                )

            argument: State = job._argument.from_json(  # pyright: ignore[reportPrivateUsage]
                request.content,
                ignore_extra=True,
            )

        except Exception as exc:  # the same argument fails the same way, never retried
            return JobError(
                name=request.name,
                identifier=request.identifier,
                detail=exc.__class__.__qualname__,
            )

        limit: Timeout = timeout_at(claimed + job._time_limit)  # pyright: ignore[reportPrivateUsage]
        try:
            async with limit:
                # a scope of its own for each try, which logs its failure and holds the tasks
                # the job spawns
                # which is linked to the scope which spawned the job, in a trace of its own
                async with ctx.scope(
                    request.name,
                    kind="consumer",
                    links=() if request.origin is Missing else (request.origin,),
                ):
                    result: State = await job(argument)

        except CancelledError as exc:
            if not _cancelling():
                # a cancellation the job raised itself, not one of this runtime
                return self._failed(
                    job,
                    request,
                    exception=exc,
                    expired=limit.expired(),
                )

            raise  # stopping

        except BaseException as exc:
            return self._failed(
                job,
                request,
                exception=exc,
                expired=limit.expired(),
            )

        return self._finished(
            job,
            request,
            result=result,
            expired=limit.expired(),
        )

    def _finished(
        self,
        job: JobFunction[Any, Any],
        request: JobRequest,
        /,
        *,
        result: State,
        expired: bool,
    ) -> JobResult | JobError | JobRetry:
        if _cancelling():
            # the job ignored the cancellation of the shutdown, its result is not taken
            raise CancelledError()

        if expired:  # the job ignored its cancellation, the result came too late
            return self._failed(
                job,
                request,
                exception=TimeoutError(),
                expired=True,
            )

        if not isinstance(result, job._result):  # pyright: ignore[reportPrivateUsage]
            ctx.log_error(
                "Job %s returned %s instead of %s",
                request.identifier,
                result.__class__.__qualname__,
                job._result.__qualname__,  # pyright: ignore[reportPrivateUsage]
            )
            return JobError(
                name=request.name,
                identifier=request.identifier,
                detail=TypeError.__qualname__,
            )

        return JobResult(
            name=request.name,
            identifier=request.identifier,
            content=result.to_json(),
        )

    def _failed(
        self,
        job: JobFunction[Any, Any],
        request: JobRequest,
        /,
        *,
        exception: BaseException,
        expired: bool,
    ) -> JobError | JobRetry:
        if _cancelling():
            # cancelled meanwhile, the job turned its cancellation into another exception
            raise CancelledError() from exception

        # the job may turn the cancellation of its time limit into another exception as well
        failure: BaseException = TimeoutError() if expired else exception
        if (
            isinstance(failure, Exception)  # anything else is never retried
            and request.attempt <= job._retry_limit  # pyright: ignore[reportPrivateUsage]
            and job._retry_catching(failure)  # pyright: ignore[reportPrivateUsage]
        ):
            delay: float = job._retry_delay(request.attempt, failure)  # pyright: ignore[reportPrivateUsage]
            check_retry_delay(delay)
            return JobRetry(
                identifier=request.identifier,
                delay=delay,
                detail=failure.__class__.__qualname__,
            )

        return JobError(
            name=request.name,
            identifier=request.identifier,
            detail=failure.__class__.__qualname__,
        )


def _cancelling() -> bool:
    task: Task[Any] | None = current_task()
    assert task is not None  # nosec: B101
    return task.cancelling() > 0
