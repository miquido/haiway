from asyncio import Semaphore, Task, current_task, get_running_loop, shield
from contextvars import copy_context
from typing import Any, final
from uuid import UUID, uuid7

from haiway.attributes import State
from haiway.context.jobs.registration import JobFunction, JobsRegistry
from haiway.context.jobs.store import JobsStoreSession
from haiway.context.jobs.types import JobError, JobRequest, JobResult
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
        request: JobRequest | None = await self._store_session.claim(
            names=JobsRegistry.registerd(),  # request only registered jobs
            runner=self.identifier,
        )
        if request is None:
            return  # try again - polling

        try:
            registry_job: JobFunction[Any, Any] = JobsRegistry.job(request.name)
            # TODO: add timeout and retries - retries must reclaim before

            result: State = await registry_job(
                registry_job._argument.from_json(  # pyright: ignore[reportPrivateUsage]
                    request.content,
                    ignore_extra=True,
                )
            )

            await shield(
                self._store_session.release(
                    runner=self.identifier,
                    result=JobResult(
                        name=request.name,
                        identifier=request.identifier,
                        content=result.to_json(),
                    ),
                )
            )

        except BaseException as exc:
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

        else:
            await shield(
                # release without result
                self._store_session.release(
                    runner=self.identifier,
                )
            )
