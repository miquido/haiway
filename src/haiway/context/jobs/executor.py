from asyncio import (
    CancelledError,
    Semaphore,
    Task,
    Timeout,
    current_task,
    get_running_loop,
    shield,
    timeout_at,
)
from contextvars import copy_context
from math import isfinite
from typing import Any, final
from uuid import UUID, uuid7

from haiway.attributes import State
from haiway.context.jobs.registration import JobFunction, JobsRegistry
from haiway.context.jobs.store import JobsStoreSession
from haiway.context.jobs.types import JobError, JobRequest, JobResult, JobRetry
from haiway.context.tasks import ContextTaskGroup

__all__ = ("JobsExecutor",)


@final
class JobsExecutor:
    def __init__(
        self,
        *,
        store: JobsStoreSession,
        concurrency_limit: int,
    ) -> None:
        self.identifier: UUID = uuid7()
        self._store_session: JobsStoreSession = store
        self._concurrency_limit: int = concurrency_limit
        self._executor: Task[None] | None = None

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

            task: Task[None] | None = current_task()
            if task is None:
                raise RuntimeError("Running out of task")

            while not task.cancelled():
                worker: Task[None] = group.run(self._execute_job)
                worker.add_done_callback(complete)
                await slots.acquire()

    async def _execute_job(self) -> None:
        # the store counts the deadline from within the claim, counting the time limit from
        # before it keeps the local limit from ending past the deadline
        claimed: float = get_running_loop().time()
        request: JobRequest | None = await self._store_session.claim(
            runner=self.identifier,
            limits=JobsRegistry.limits(),  # request only registered jobs
        )
        if request is None:
            return  # try again - polling

        outcome: JobResult | JobError | JobRetry
        try:
            outcome = await self._run(
                request,
                claimed=claimed,
            )

        except Exception as exc:  # the result or a retry setting of the job failed
            outcome = JobError(
                name=request.name,
                identifier=request.identifier,
                detail=exc.__class__.__qualname__,
            )

        except BaseException as exc:  # cancelled or exiting, never retried
            await shield(
                self._store_session.release(
                    runner=self.identifier,
                    result=JobError(
                        name=request.name,
                        identifier=request.identifier,
                        detail=exc.__class__.__qualname__,
                    ),
                )
            )
            raise

        await shield(
            self._store_session.release(
                runner=self.identifier,
                result=outcome,
            )
        )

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
                result: State = await job(argument)

        except Exception as exc:
            return self._failed(
                job,
                request,
                exception=exc,
                expired=limit.expired(),
            )

        if limit.expired():  # the job ignored its cancellation, the result came too late
            return self._failed(
                job,
                request,
                exception=TimeoutError(),
                expired=True,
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
        exception: Exception,
        expired: bool,
    ) -> JobError | JobRetry:
        task: Task[Any] | None = current_task()
        assert task is not None  # nosec: B101
        if task.cancelling():
            # cancelled meanwhile, the job turned its cancellation into another exception
            raise CancelledError() from exception

        # the job may turn the cancellation of its time limit into another exception as well
        failure: Exception = TimeoutError() if expired else exception
        if (
            request.attempt <= job._retry_limit  # pyright: ignore[reportPrivateUsage]
            and job._retry_catching(failure)  # pyright: ignore[reportPrivateUsage]
        ):
            delay: float = job._retry_delay(request.attempt, failure)  # pyright: ignore[reportPrivateUsage]
            if isinstance(delay, bool) or not isfinite(delay) or delay < 0:
                raise ValueError(f"Job retry delay has to be finite and not below 0: {delay!r}")

            return JobRetry(
                identifier=request.identifier,
                delay=delay,
            )

        return JobError(
            name=request.name,
            identifier=request.identifier,
            detail=failure.__class__.__qualname__,
        )
