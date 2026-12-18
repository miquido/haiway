from asyncio import (
    CancelledError,
    Semaphore,
    Task,
    TaskGroup,
    Timeout,
    current_task,
    get_running_loop,
    shield,
    sleep,
    timeout,
    timeout_at,
    wait,
)
from collections.abc import Mapping
from contextvars import Context, ContextVar, copy_context
from functools import partial
from typing import TYPE_CHECKING, Any, ClassVar, Final, Literal, final
from uuid import UUID, uuid7

from haiway.attributes import State
from haiway.context.access import ctx
from haiway.context.jobs.checks import check_retry_delay
from haiway.context.jobs.registration import JobFunction, JobsRegistry
from haiway.context.jobs.store import JobsStoreSession
from haiway.context.jobs.types import (
    JobClaim,
    JobClaimWait,
    JobContentRejected,
    JobFail,
    JobFinish,
    JobObservabilityPreparing,
    JobRelease,
    JobReleaseOutcome,
    JobRequest,
    JobRetry,
    JobReturn,
)
from haiway.context.observability import Observability
from haiway.types import Missing

if TYPE_CHECKING:
    from haiway.context.jobs.runtime import JobsRuntime

__all__ = (
    "STORE_WAIT_MAX",
    "JobsExecutor",
)

# seconds a wait of the store lasts at most before the runtime reads the store again, so a change
# the store did not notice - a missed wake, a job removed while pending - delays it no longer
STORE_WAIT_MAX: Final[float] = 60.0
# seconds before the store is asked again after an empty or a failed claim, a failed wait, or a
# failed release, doubled after every one
_RETRY_DELAY_MIN: Final[float] = 0.05
_RETRY_DELAY_MAX: Final[float] = 2.0
# seconds a release is retried for at least, also past the deadline of its claim - the store
# records a late release as well, a result past the time limit still finishes a pending job
_RELEASE_TIME_MIN: Final[float] = 5.0
# seconds a claim may take at most, also below the shortest time limit - the only claimer holds
# back every claim while it waits
_CLAIM_TIME_MAX: Final[float] = 30.0
# seconds the shutdown waits for the claims and releases still in flight once no try runs,
# before abandoning them
_SHUTDOWN_GRACE: Final[float] = 5.0
# seconds the shutdown waits for the claims and releases it abandoned to end their cancellation,
# before leaving them running
_ABANDON_GRACE: Final[float] = 1.0


@final
class _Claimed:
    __slots__ = ("deadline", "request")

    def __init__(
        self,
        request: JobRequest,
        deadline: float,
    ) -> None:
        self.request: JobRequest = request
        # the deadline of the claim by the local clock
        self.deadline: float = deadline


# a claim the store answered with a request or with none, or which failed
type _ClaimOutcome = _Claimed | Literal["empty", "failed"]


@final
class _Failures:
    # a run of failures of one operation of the store - only the first of a run is an error,
    # never with its message
    __slots__ = ("_count", "_operation")

    def __init__(
        self,
        operation: str,
    ) -> None:
        self._operation: str = operation
        self._count: int = 0

    def failed(
        self,
        exception: BaseException,
        /,
    ) -> None:
        self._count += 1
        if self._count == 1:
            ctx.log_error(
                "%s failed: %s",
                self._operation,
                exception.__class__.__qualname__,
            )

        else:
            ctx.log_debug(
                "%s failed again: %s",
                self._operation,
                exception.__class__.__qualname__,
            )

    def answered(self) -> None:
        if self._count:
            ctx.log_info(
                "%s succeeded again after %d failures",
                self._operation,
                self._count,
            )
            self._count = 0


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
        observability: JobObservabilityPreparing | None,
    ) -> None:
        # the runtime is given to the run rather than kept - it holds this executor, and a
        # reference back would keep both alive in a cycle, with the task which entered the scope
        self._store_session: JobsStoreSession = store
        self._concurrency_limit: int = concurrency_limit
        self._observability: JobObservabilityPreparing | None = observability
        self._executor: Task[None] | None = None
        # releases and claims in flight, awaited by the shutdown before the session closes
        self._releases: set[Task[None]] = set()
        self._claims: set[Task[_ClaimOutcome]] = set()
        # the claims and the waits failed since the last one the store answered, each made
        # one at a time by the only claimer
        self._claim_failures: _Failures = _Failures("Claiming jobs")
        self._wait_failures: _Failures = _Failures("Waiting for claimable jobs")
        # set by the shutdown once it abandons what is in flight: nothing is given back from
        # then on, the store may be closed by the time a claim completes
        self._abandoning: bool = False

    async def startup(
        self,
        runtime: JobsRuntime,
        /,
    ) -> None:
        assert self._executor is None  # nosec: B101
        if self._concurrency_limit == 0:
            return  # spawning only, nothing is claimed

        self._executor = get_running_loop().create_task(
            self._start_execution(runtime),
            context=copy_context(),
        )
        self._executor.add_done_callback(partial(_stopped, runtime))

    def stop(self) -> None:
        # stops claiming and cancels the running tries, which give their jobs back - the
        # shutdown waits for what is still in flight
        if self._executor is not None:
            self._executor.cancel()

    async def shutdown(self) -> None:
        executor: Task[None] | None = self._executor
        if executor is None:
            return  # spawning only, nothing was claimed

        self.stop()
        try:
            # it ends cancelled, any other end was logged when it happened
            await wait((executor,))

        finally:
            loop = get_running_loop()
            ending: float = loop.time() + _SHUTDOWN_GRACE
            # outcomes still being stored, claims made - a claim completing meanwhile adds the
            # release giving its request back before the wait returns
            pending: tuple[Task[Any], ...] = (*self._releases, *self._claims)
            while pending and loop.time() < ending:
                await wait(pending, timeout=ending - loop.time())
                pending = (*self._releases, *self._claims)

            # a claim completed meanwhile gives nothing back any more
            self._abandoning = True
            pending = tuple(task for task in pending if not task.done())
            if pending:
                # their jobs stay claimed until their deadlines pass, the claims after them
                # count them as tries - the same as a crash of the runtime
                ctx.log_error(
                    "Jobs shutdown abandoned %d claims and releases in flight",
                    len(pending),
                )
                for task in pending:
                    task.cancel()

                # a store which does not end a cancelled call holds up the shutdown no further:
                # the store closes with them running, and once their calls end they neither
                # retry nor give a request back
                _, left = await wait(pending, timeout=_ABANDON_GRACE)
                if left:
                    ctx.log_error(
                        "Jobs shutdown left %d cancelled claims and releases running",
                        len(left),
                    )

            # the task keeps the context it ran in, which holds the runtime holding this
            # executor - dropping it lets the state of the context go without a collection
            self._executor = None

    async def _start_execution(
        self,
        runtime: JobsRuntime,
        /,
    ) -> None:
        assert self._concurrency_limit > 0  # nosec: B101
        loop = get_running_loop()
        slots: Semaphore = Semaphore(self._concurrency_limit)
        # after an empty or a failed claim, and a failed wait, the next claim is made no sooner
        # than the delay after it, doubled after each and back to the least once a claim hands
        # out a job: however often the store wakes the claimer - for a job another claim holds,
        # or one taken by another runtime meanwhile - it never asks more often than by this
        # backoff, while a claim long after the last one is made at once
        delay: float = _RETRY_DELAY_MIN
        resuming: float = loop.time()  # the loop time from which the next claim is made

        def complete(
            task: Task[None],
            /,
        ) -> None:
            slots.release()  # free the slot for the next claim

        async with TaskGroup() as group:
            while True:  # until cancelled by the shutdown
                # a single claimer, claiming once whenever a slot is free
                await slots.acquire()
                pause: float = resuming - loop.time()
                if pause > 0:
                    await sleep(pause)

                # a runner of its own for each claim, so only this claim may release what it
                # claimed - not a late try of an earlier claim of this runtime
                runner: UUID = uuid7()
                match await self._claim(runner):
                    case _Claimed() as claimed:
                        delay = _RETRY_DELAY_MIN
                        resuming = loop.time()  # the next one at once
                        # started at once, so a cancellation of the group cannot drop the request
                        # before the try takes it - not kept in a local: the frame outlives the
                        # loop in the traceback of its cancellation, which would keep the task and
                        # its context
                        group.create_task(
                            self._execute_job(
                                runtime,
                                runner,
                                claimed.request,
                                deadline=claimed.deadline,
                            ),
                            context=copy_context(),
                            eager_start=True,
                        ).add_done_callback(complete)
                        continue

                    case "empty":
                        slots.release()
                        resuming = loop.time() + delay
                        # waiting for a job to claim - the store tells when one may be claimable
                        if await self._await_claimable():
                            delay = min(delay * 2, _RETRY_DELAY_MAX)
                            continue

                    case "failed" | "unregistered":
                        slots.release()

                # the store failed, or nothing is registered to wait for: asked again after a while,
                # counted from the failed wait when it follows an empty claim
                resuming = loop.time() + delay
                delay = min(delay * 2, _RETRY_DELAY_MAX)

    async def _execute_job(
        self,
        runtime: JobsRuntime,
        runner: UUID,
        request: JobRequest,
        /,
        *,
        deadline: float,
    ) -> None:
        outcome: JobReleaseOutcome
        try:
            outcome = await self._run(
                runtime,
                request,
                deadline=deadline,
            )

        except (KeyboardInterrupt, SystemExit) as signal:
            # raised by the job or by a retry setting: the try counts as failed, retried at
            # once while tries are left, and the signal starts the shutdown at once - the scope
            # raises it once the shutdown completes. Nothing is awaited until the release is
            # made, as stopping cancels this task
            ctx.log_error(
                "Job %s raised %s, stopping the jobs runtime",
                request.identifier,
                signal.__class__.__qualname__,
            )
            runtime.interrupt(signal)
            detail: str = signal.__class__.__qualname__
            outcome = (
                JobRetry(delay=0.0, detail=detail)
                if request.attempt <= JobsRegistry.job(request.name)._retry_limit  # pyright: ignore[reportPrivateUsage]
                else JobFail(detail=detail)
            )

        except BaseException as exc:
            # the result or a retry setting of the job failed
            ctx.log_error(
                "Settling job %s failed: %s",
                request.identifier,
                exc.__class__.__qualname__,
            )
            outcome = JobFail(detail=exc.__class__.__qualname__)

        release: Task[None] = self._release(
            runner,
            request.identifier,
            outcome,
            deadline=deadline,
        )
        if runtime.open:
            # the slot is held until the outcome is stored, claiming no more meanwhile - while
            # stopping, the shutdown waits for it instead
            await shield(release)

    async def _await_claimable(self) -> bool:
        # False when the wait failed - awaited directly, the shutdown cancels it with the claimer
        limit: Timeout = timeout(STORE_WAIT_MAX)
        try:
            async with limit:
                await self._store_session.await_claimable(
                    JobClaimWait(names=frozenset(JobsRegistry.limits())),
                )

        except (CancelledError, Exception) as exc:
            if isinstance(exc, TimeoutError) and limit.expired():
                return True  # claimed after a while in any case

            if isinstance(exc, CancelledError):
                if _requested("waiting for claimable jobs"):
                    raise  # stopped by the shutdown

            elif (waiting := current_task()) is not None and waiting.cancelling():
                # stopped by the shutdown, and the store ended the cancelled wait with another
                # failure: the cancellation was taken by the wait, and the claimer would never
                # stop otherwise
                raise CancelledError() from exc

            self._wait_failures.failed(exc)
            return False

        finally:
            # the limit holds the task of the claimer, and what it raised holds this frame
            del limit

        self._wait_failures.answered()
        return True

    async def _claim(
        self,
        runner: UUID,
        /,
    ) -> _ClaimOutcome | Literal["unregistered"]:
        # the store counts the deadline from within the claim, counting the time limit from
        # before it keeps the local limit from ending past the deadline
        claimed: float = get_running_loop().time()
        limits: Mapping[str, float] = JobsRegistry.limits()  # request only registered jobs
        if not limits:
            return "unregistered"  # nothing to claim

        # a task of its own, which the cancellation of the claimer does not stop and the
        # shutdown waits for, so a claim is never left orphaned
        claim: Task[_ClaimOutcome] = get_running_loop().create_task(
            self._claiming(
                runner,
                limits,
                claimed=claimed,
            )
        )
        self._claims.add(claim)
        claim.add_done_callback(self._claims.discard)
        try:
            return await shield(claim)

        except CancelledError:  # stopping, a request handed out meanwhile is given back

            def give_back(
                claim: Task[_ClaimOutcome],
                /,
            ) -> None:
                if self._abandoning:
                    # abandoned by the shutdown, also when the store handed out a request
                    # nonetheless: the store may be closed by now, the request stays claimed
                    # until its deadline - the same as a crash of the runtime
                    return

                if claim.exception() is not None:
                    return  # a request of a name not requested, logged by the claim

                claimed: _ClaimOutcome = claim.result()
                if isinstance(claimed, _Claimed):
                    self._release(
                        runner,
                        claimed.request.identifier,
                        JobReturn(),
                        deadline=claimed.deadline,
                    )

            # called once the claim completes, or soon when it did already - before the
            # shutdown, waiting for the claim, looks at the releases again
            claim.add_done_callback(give_back)
            raise

        finally:
            # holds what it raised through this frame - kept by a local, it would keep itself
            del claim

    async def _claiming(
        self,
        runner: UUID,
        limits: Mapping[str, float],
        /,
        *,
        claimed: float,
    ) -> _ClaimOutcome:
        request: JobRequest | None
        try:
            # the only claimer waits for no longer than the shortest time limit requested and
            # _CLAIM_TIME_MAX, so a store which stalls holds back the claims for no longer than
            # any try may take - a claim the store made meanwhile costs a try once its deadline
            # passes, the same as a crash of the runtime
            async with timeout_at(claimed + min(*limits.values(), _CLAIM_TIME_MAX)):
                request = await self._store_session.claim(
                    JobClaim(
                        runner=runner,
                        limits=limits,
                    )
                )

        except (CancelledError, Exception) as exc:
            if isinstance(exc, CancelledError) and _requested("claiming jobs"):
                raise  # abandoned by the shutdown

            # the store is unavailable, claimed again after a while
            self._claim_failures.failed(exc)
            return "failed"

        self._claim_failures.answered()
        if request is None:
            return "empty"  # nothing to run

        limit: float | None = limits.get(request.name)
        if limit is None:
            # a breach of the contract of the store, which stops the executor - logged here, also
            # when nothing awaits the claim any more
            message: str = (
                f"Store handed out job {request.identifier} of the name {request.name!r},"
                " which was not requested - no more jobs are claimed"
            )
            ctx.log_error("%s", message)
            raise RuntimeError(message)

        return _Claimed(request, claimed + limit)

    def _release(
        self,
        runner: UUID,
        identifier: UUID,
        outcome: JobReleaseOutcome,
        /,
        *,
        deadline: float,
    ) -> Task[None]:
        # a task of its own, which the cancellation of the worker does not stop and the
        # shutdown waits for, so an outcome is stored before the session closes
        release: Task[None] = get_running_loop().create_task(
            self._releasing(
                JobRelease(
                    runner=runner,
                    identifier=identifier,
                    outcome=outcome,
                ),
                deadline=deadline,
            )
        )
        self._releases.add(release)
        release.add_done_callback(self._releases.discard)
        return release

    async def _releasing(
        self,
        release: JobRelease,
        /,
        *,
        deadline: float,
    ) -> None:
        loop = get_running_loop()
        # retried until the deadline of the claim, and for _RELEASE_TIME_MIN at least
        ending: float = max(deadline, loop.time() + _RELEASE_TIME_MIN)
        delay: float = _RETRY_DELAY_MIN
        failures: int = 0
        while True:
            try:
                async with timeout_at(ending):
                    await self._store_session.release(release)

                return

            except (CancelledError, Exception) as exc:
                releasing: Task[Any] | None = current_task()
                assert releasing is not None  # nosec: B101
                if releasing.cancelling():
                    if isinstance(exc, CancelledError):
                        raise  # abandoned by the shutdown

                    # abandoned by the shutdown, and the store ended the cancelled call with
                    # another failure: it may be closed by now, never retried
                    return

                if isinstance(exc, CancelledError):
                    # the store raised a cancellation nobody requested, which its contract rules
                    # out - retried like any other failure of the store
                    ctx.log_error(
                        "Store raised a cancellation releasing job %s, which it must never do",
                        release.identifier,
                    )

                elif isinstance(exc, JobContentRejected) and isinstance(release.outcome, JobFinish):
                    # the result cannot be held, the job fails instead of running again
                    ctx.log_error(
                        "Store rejected the result of job %s",
                        release.identifier,
                    )
                    release = release.updating(
                        outcome=JobFail(detail=JobContentRejected.__qualname__),
                    )
                    continue

                failures += 1
                if loop.time() + delay >= ending:
                    # the job stays claimed until its deadline passes, the claim after it counts
                    # it as a try - the same as a crash of the runtime
                    ctx.log_error(
                        "Releasing job %s gave up after %d failures: %s",
                        release.identifier,
                        failures,
                        exc.__class__.__qualname__,
                    )
                    return

                if failures == 1:  # the ones after it until the end are only debugged
                    ctx.log_error(
                        "Releasing job %s failed: %s, retrying until the deadline of its claim",
                        release.identifier,
                        exc.__class__.__qualname__,
                    )

                else:
                    ctx.log_debug(
                        "Releasing job %s failed again: %s",
                        release.identifier,
                        exc.__class__.__qualname__,
                    )

            await sleep(delay)
            delay = min(delay * 2, _RETRY_DELAY_MAX)

    async def _run(
        self,
        runtime: JobsRuntime,
        request: JobRequest,
        /,
        *,
        deadline: float,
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

        limit: Timeout = timeout_at(deadline)
        context: Context = copy_context()
        context.run(JobsExecutor._current.set, (request.identifier, runtime))
        # a task of its own for each try, so a cancellation the job requests of its own task
        # ends the try and never reaches the worker
        attempt: Task[State | KeyboardInterrupt | SystemExit] = get_running_loop().create_task(
            _attempt(
                job,
                request,
                argument,
                limit=limit,
                observability=self._observability,
            ),
            context=context,
        )
        # stopped by the shutdown, or with the executor when it stops unexpectedly
        stopped: bool = False
        while not attempt.done():
            try:
                await wait((attempt,))

            except CancelledError:  # the try is cancelled and still waited for
                stopped = True
                attempt.cancel()

        result: State | KeyboardInterrupt | SystemExit
        try:
            result = attempt.result()

        except BaseException as exc:
            if stopped or not runtime.open:
                if get_running_loop().time() < deadline:
                    return JobReturn()  # stopped by the runtime in time, not counted

                # past its deadline the try timed out: a return would be late and record nothing,
                # leaving the claim open without an outcome
                return self._failed(
                    job,
                    request,
                    exception=exc,
                    expired=True,
                )

            # a cancellation the job requested itself is a failure like any other
            return self._failed(
                job,
                request,
                exception=exc,
                expired=limit.expired(),
            )

        finally:
            # the try, and the limit holding it, hold what it raised or returned - its traceback
            # holds this frame, kept by a local it would keep itself
            del attempt, limit

        if isinstance(result, KeyboardInterrupt | SystemExit):
            try:
                raise result  # ends the runtime, the try counts as failed

            finally:
                del result  # its traceback holds this frame - kept by a local, it would keep itself

        # also when the runtime stopped the try, or past the time limit, when the job ignored its
        # cancellation - the store takes a late result while the job is pending, and a result
        # given back would run the job and its side effects again
        return self._finished(
            job,
            request,
            result=result,
        )

    def _finished(
        self,
        job: JobFunction[Any, Any],
        request: JobRequest,
        /,
        *,
        result: State,
    ) -> JobReleaseOutcome:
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


def _requested(
    operation: str,
    /,
) -> bool:
    # whether the cancellation the store raised was requested of the current task - by the
    # shutdown - otherwise the store raised one nobody requested, which its contract rules out:
    # logged, and backed off like any other failure of the store
    task: Task[Any] | None = current_task()
    assert task is not None  # nosec: B101
    if task.cancelling():
        return True

    ctx.log_error("Store raised a cancellation %s, which it must never do", operation)
    return False


def _stopped(
    runtime: JobsRuntime,
    executor: Task[None],
    /,
) -> None:
    # it ends only by the cancellation of the shutdown
    if not executor.cancelled():
        ctx.log_error(
            "Jobs executor stopped unexpectedly, no more jobs are claimed",
            exception=executor.exception(),
        )

    elif runtime.open:
        ctx.log_error("Jobs executor was cancelled unexpectedly, no more jobs are claimed")


async def _attempt(
    job: JobFunction[Any, Any],
    request: JobRequest,
    argument: State,
    /,
    *,
    limit: Timeout,
    observability: JobObservabilityPreparing | None,
) -> State | KeyboardInterrupt | SystemExit:
    try:
        async with limit:
            prepared: Observability | None
            try:
                prepared = None if observability is None else observability()

            except Exception as exc:  # fails the try, with no scope of its own to log it
                ctx.log_error(
                    "Preparing observability of job %s failed: %s",
                    request.identifier,
                    exc.__class__.__qualname__,
                )
                raise

            # a scope of its own for each try, which logs its failure and holds the tasks the
            # job spawns, linked to the scope which spawned the job, in a trace of its own
            async with ctx.scope(
                request.name,
                observability=prepared,
                kind="consumer",
                links=() if request.origin is Missing else (request.origin,),
            ):
                ctx.record_info(attributes={"job.id": str(request.identifier)})
                return await job._run_validated(argument)  # pyright: ignore[reportPrivateUsage]

    except (KeyboardInterrupt, SystemExit) as signal:
        # returned rather than raised, which asyncio would raise out of the event loop at once,
        # before the try is given back and the runtime shut down
        return signal

    except TimeoutError:
        if not limit.expired():
            raise  # raised by the job itself

    finally:
        # the limit holds the task of this try, which holds what it raised or returned - its
        # traceback holds this frame, kept by a parameter it would keep itself
        del limit

    # a fresh one, raised outside of the handler - the one of the limit holds the limit through
    # the traceback of its exit, and the limit holds the task of this try, which would hold it
    raise TimeoutError()
