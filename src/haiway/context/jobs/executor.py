from asyncio import (
    CancelledError,
    Semaphore,
    Task,
    Timeout,
    current_task,
    get_running_loop,
    shield,
    sleep,
    timeout_at,
    wait,
)
from contextvars import ContextVar, Token, copy_context
from typing import TYPE_CHECKING, Any, ClassVar, Final, final
from uuid import UUID, uuid7

from haiway.attributes import State
from haiway.context.access import ctx
from haiway.context.jobs.checks import check_retry_delay
from haiway.context.jobs.registration import JobFunction, JobsRegistry
from haiway.context.jobs.store import JobsStoreSession
from haiway.context.jobs.types import (
    JobClaim,
    JobContentRejected,
    JobFail,
    JobFinish,
    JobRelease,
    JobReleaseOutcome,
    JobRequest,
    JobRetry,
    JobReturn,
)
from haiway.context.tasks import ContextTaskGroup
from haiway.types import Missing

if TYPE_CHECKING:
    from haiway.context.jobs.runtime import JobsRuntime

__all__ = ("JobsExecutor",)

# seconds an idle worker waits before claiming again, doubled after every empty claim
_IDLE_DELAY_MIN: Final[float] = 0.05
_IDLE_DELAY_MAX: Final[float] = 2.0


@final
class JobsExecutor:
    # the identifier of the job the current try runs and the runtime which runs it, set for the
    # scope of the try
    _current: ClassVar[ContextVar[tuple[UUID, JobsRuntime]]] = ContextVar("JobsExecutor.current")

    def __init__(
        self,
        *,
        store: JobsStoreSession,
        concurrency_limit: int,
    ) -> None:
        self._store_session: JobsStoreSession = store
        self._concurrency_limit: int = concurrency_limit
        self._executor: Task[None] | None = None
        # the runtime this executor belongs to, attached by it right after its construction
        self._runtime: JobsRuntime | None = None
        self._idle_delay: float = _IDLE_DELAY_MIN
        # releases and claims in flight, awaited by the shutdown before the session closes
        self._releases: set[Task[None]] = set()
        self._claims: set[Task[JobRequest | None]] = set()

    async def startup(self) -> None:
        assert self._executor is None  # nosec: B101
        if self._concurrency_limit == 0:
            return  # spawning only, nothing is claimed

        self._executor = get_running_loop().create_task(
            self._start_execution(),
            context=copy_context(),
        )

    async def shutdown(self) -> None:
        if self._executor is None:
            return  # spawning only, nothing was claimed

        self._executor.cancel()
        try:
            await self._executor

        except BaseException:
            pass  # ignore, just wait

        finally:
            while self._releases or self._claims:  # outcomes still being stored, claims made
                await wait((*self._releases, *self._claims))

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
        # a runner of its own for each claim, so only this claim may release what it claimed -
        # not a late try of an earlier claim of this runtime, which expired
        runner: UUID = uuid7()
        request: JobRequest | None = await self._claim(runner)
        if request is None:
            await self._idle()
            return  # try again - polling

        self._idle_delay = _IDLE_DELAY_MIN

        outcome: JobReleaseOutcome
        try:
            outcome = await self._run(
                request,
                claimed=claimed,
            )

        except BaseException as exc:
            if isinstance(exc, CancelledError) and _cancelling():
                # stopping, the try is given back and not counted
                await self._release(runner, request.identifier, JobReturn())
                raise

            # the result or a retry setting of the job failed - a cancellation it raised
            # itself as well, which does not stop the worker
            ctx.log_error(
                "Settling job %s failed: %s",
                request.identifier,
                exc.__class__.__qualname__,
            )
            outcome = JobFail(detail=exc.__class__.__qualname__)

        await self._release(
            runner,
            request.identifier,
            outcome,
        )

    async def _claim(
        self,
        runner: UUID,
        /,
    ) -> JobRequest | None:
        # a task of its own, which the cancellation of the worker does not stop and the
        # shutdown waits for, so a claim is never left orphaned
        claim: Task[JobRequest | None] = get_running_loop().create_task(self._claiming(runner))
        self._claims.add(claim)
        claim.add_done_callback(self._claims.discard)
        try:
            return await shield(claim)

        except CancelledError:  # stopping, a request handed out meanwhile is given back
            while not claim.done():
                try:
                    await wait((claim,))

                except CancelledError:
                    pass  # cancelled again, the claim is still waited for

            request: JobRequest | None = claim.result()
            if request is not None:
                await self._release(runner, request.identifier, JobReturn())

            raise

    async def _claiming(
        self,
        runner: UUID,
        /,
    ) -> JobRequest | None:
        try:
            return await self._store_session.claim(
                JobClaim(
                    runner=runner,
                    limits=JobsRegistry.limits(),  # request only registered jobs
                )
            )

        except BaseException as exc:  # the store is unavailable, claim again after a while
            ctx.log_error(
                "Claiming jobs failed: %s",
                exc.__class__.__qualname__,
            )
            return None

    async def _release(
        self,
        runner: UUID,
        identifier: UUID,
        outcome: JobReleaseOutcome,
        /,
    ) -> None:
        # a task of its own, which the cancellation of the worker does not stop and the
        # shutdown waits for, so an outcome is stored before the session closes
        release: Task[None] = get_running_loop().create_task(
            self._releasing(runner, identifier, outcome)
        )
        self._releases.add(release)
        release.add_done_callback(self._releases.discard)
        await shield(release)

    async def _releasing(
        self,
        runner: UUID,
        identifier: UUID,
        outcome: JobReleaseOutcome,
        /,
    ) -> None:
        try:
            try:
                await self._store_session.release(
                    JobRelease(
                        runner=runner,
                        identifier=identifier,
                        outcome=outcome,
                    )
                )

            except JobContentRejected:
                if not isinstance(outcome, JobFinish):
                    raise

                # the result cannot be held, the job fails instead of running again
                ctx.log_error(
                    "Store rejected the result of job %s",
                    identifier,
                )
                await self._store_session.release(
                    JobRelease(
                        runner=runner,
                        identifier=identifier,
                        outcome=JobFail(detail=JobContentRejected.__qualname__),
                    )
                )

        except BaseException as exc:
            # the job stays claimed until its deadline passes, the claim after it counts it
            # as a try - the same as a crash of the runtime
            ctx.log_error(
                "Releasing job %s failed: %s",
                identifier,
                exc.__class__.__qualname__,
            )

    async def _idle(self) -> None:
        delay: float = self._idle_delay
        self._idle_delay = min(delay * 2, _IDLE_DELAY_MAX)
        await sleep(delay)

    async def _run(
        self,
        request: JobRequest,
        /,
        *,
        claimed: float,
    ) -> JobReleaseOutcome:
        try:
            job: JobFunction[Any, Any] = JobsRegistry.job(request.name)
            if request.attempt > job._retry_limit + 1:  # pyright: ignore[reportPrivateUsage]
                # the tries were used up by claims which passed their deadline without a release,
                # of a runtime which stopped or crashed - the job is not run again
                return JobFail(detail=TimeoutError.__qualname__)

            # refused by a validator or a verifier of its annotation is the same as not
            # decoded - once and not retried, unlike a result refused by one
            argument: State = job._validated_argument(  # pyright: ignore[reportPrivateUsage]
                job._argument.from_json(  # pyright: ignore[reportPrivateUsage]
                    request.content,
                    ignore_extra=True,
                )
            )

        except Exception as exc:  # the same argument fails the same way, never retried
            ctx.log_error(
                "Preparing job %s failed: %s",
                request.identifier,
                exc.__class__.__qualname__,
            )
            return JobFail(detail=exc.__class__.__qualname__)

        limit: Timeout = timeout_at(claimed + job._time_limit)  # pyright: ignore[reportPrivateUsage]
        assert self._runtime is not None  # nosec: B101
        current: Token[tuple[UUID, JobsRuntime]] = JobsExecutor._current.set(
            (request.identifier, self._runtime)
        )
        try:
            async with limit:
                # a scope of its own for each try, which logs its failure and holds the
                # tasks the job spawns
                # which is linked to the scope which spawned the job, in a trace of its own
                async with ctx.scope(
                    request.name,
                    kind="consumer",
                    links=() if request.origin is Missing else (request.origin,),
                ):
                    result: State = await job._run_validated(argument)  # pyright: ignore[reportPrivateUsage]

        except BaseException as exc:
            if isinstance(exc, CancelledError) and _cancelling():
                raise  # stopping

            # a cancellation the job raised itself is a failure like any other
            return self._failed(
                job,
                request,
                exception=exc,
                expired=limit.expired(),
            )

        finally:
            JobsExecutor._current.reset(current)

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
    ) -> JobReleaseOutcome:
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
            return JobFail(detail=TypeError.__qualname__)

        return JobFinish(content=result.to_json())

    def _failed(
        self,
        job: JobFunction[Any, Any],
        request: JobRequest,
        /,
        *,
        exception: BaseException,
        expired: bool,
    ) -> JobFail | JobRetry:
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
                delay=delay,
                detail=failure.__class__.__qualname__,
            )

        return JobFail(detail=failure.__class__.__qualname__)


def _cancelling() -> bool:
    task: Task[Any] | None = current_task()
    assert task is not None  # nosec: B101
    return task.cancelling() > 0
