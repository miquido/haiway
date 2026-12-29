import asyncio
from contextvars import Context, copy_context
from uuid import uuid4

from pytest import mark, raises

from haiway import JobsBinding
from haiway.context.jobs import Job, Jobs
from haiway.context.jobs.memory import InMemoryJobsStore
from haiway.context.types import JobsMissing
from haiway.types import Missing
from haiway.utils.pagination import Pagination
from tests.job_helpers import Output, Request


@Jobs.register(name="binding_double")
async def double(request: Request) -> Output:
    return Output(n=request.n * 2)


@mark.asyncio
async def test_binding_makes_jobs_available_in_a_context_of_its_own() -> None:
    async with Jobs.scope(store=InMemoryJobsStore(), concurrency_limit=0):
        binding: JobsBinding = Jobs.binding()

        async def requesting() -> Job[Output]:
            with raises(JobsMissing):
                await Jobs.handle(uuid4())

            with binding:
                return await Jobs.spawn(double, Request(n=1))

        spawned: Job[Output] = await asyncio.create_task(requesting(), context=Context())

        assert isinstance(await Jobs.handle(spawned.identifier), Job)


@mark.asyncio
async def test_binding_is_nestable_and_restores_the_previous_state() -> None:
    async with Jobs.scope(store=InMemoryJobsStore(), concurrency_limit=0):
        binding: JobsBinding = Jobs.binding()

        async def requesting() -> None:
            with binding:
                with binding:
                    assert await Jobs.cancel(uuid4()) is Missing

                assert await Jobs.cancel(uuid4()) is Missing

            with raises(JobsMissing):
                await Jobs.cancel(uuid4())

        await asyncio.create_task(requesting(), context=Context())


@mark.asyncio
async def test_binding_is_safe_for_concurrent_use() -> None:
    async with Jobs.scope(store=InMemoryJobsStore(), concurrency_limit=0):
        binding: JobsBinding = Jobs.binding()

        async def requesting(n: int) -> Job[Output]:
            with binding:
                await asyncio.sleep(0.001 * (n % 3))
                job: Job[Output] = await Jobs.spawn(double, Request(n=n))
                with binding:
                    await asyncio.sleep(0.001)

                await Jobs.handle(job.identifier)
                return job

            raise AssertionError("unreachable")

        async def outside(n: int) -> Job[Output]:
            job: Job[Output] = await requesting(n)
            with raises(JobsMissing):
                await Jobs.handle(job.identifier)

            return job

        jobs: list[Job[Output]] = await asyncio.gather(
            *(asyncio.create_task(outside(n), context=Context()) for n in range(20))
        )

        assert len({job.identifier for job in jobs}) == 20


@mark.asyncio
async def test_binding_entered_after_its_scope_exited_raises() -> None:
    async with Jobs.scope(store=InMemoryJobsStore(), concurrency_limit=0):
        binding: JobsBinding = Jobs.binding()

    with raises(JobsMissing):
        with binding:
            pass


@mark.asyncio
async def test_exception_inside_the_binding_restores_the_previous_binding() -> None:
    async with Jobs.scope(store=InMemoryJobsStore(), concurrency_limit=0):
        binding: JobsBinding = Jobs.binding()

        async def requesting() -> None:
            with raises(ZeroDivisionError):
                with binding:
                    await Jobs.cancel(uuid4())
                    1 / 0  # ty: ignore[division-by-zero]  # noqa: B018

            with raises(JobsMissing):
                await Jobs.cancel(uuid4())

            with binding:  # still usable
                assert await Jobs.cancel(uuid4()) is Missing

        await asyncio.create_task(requesting(), context=Context())


@mark.asyncio
async def test_nested_bindings_of_two_runtimes_restore_each_other() -> None:
    async with Jobs.scope(store=InMemoryJobsStore(), concurrency_limit=0):
        first_binding: JobsBinding = Jobs.binding()
        first_job: Job[Output] = await Jobs.spawn(double, Request())
        async with Jobs.scope(store=InMemoryJobsStore(), concurrency_limit=0):
            second_binding: JobsBinding = Jobs.binding()
            second_job: Job[Output] = await Jobs.spawn(double, Request())

        async def requesting() -> None:
            with first_binding:
                assert isinstance(await Jobs.handle(first_job.identifier), Job)
                assert await Jobs.handle(second_job.identifier) is Missing
                with raises(JobsMissing):
                    with second_binding:  # its scope exited
                        pass

                assert isinstance(await Jobs.handle(first_job.identifier), Job)

            with raises(JobsMissing):
                await Jobs.handle(first_job.identifier)

        await asyncio.create_task(requesting(), context=Context())


@mark.asyncio
async def test_two_open_runtimes_bind_and_restore_in_order() -> None:
    first_store = InMemoryJobsStore()
    second_store = InMemoryJobsStore()
    async with Jobs.scope(store=first_store, concurrency_limit=0):
        first_binding: JobsBinding = Jobs.binding()
        first_job: Job[Output] = await Jobs.spawn(double, Request())
        async with Jobs.scope(store=second_store, concurrency_limit=0):
            second_binding: JobsBinding = Jobs.binding()
            second_job: Job[Output] = await Jobs.spawn(double, Request())

            async def requesting() -> None:
                with first_binding:
                    with second_binding:
                        assert isinstance(await Jobs.handle(second_job.identifier), Job)
                        assert await Jobs.handle(first_job.identifier) is Missing

                    assert isinstance(await Jobs.handle(first_job.identifier), Job)
                    assert await Jobs.handle(second_job.identifier) is Missing

                with raises(JobsMissing):
                    await Jobs.handle(first_job.identifier)

            await asyncio.create_task(requesting(), context=Context())


@mark.asyncio
async def test_operations_inside_an_entered_binding_raise_after_the_scope_exited() -> None:
    entered: asyncio.Event = asyncio.Event()
    exited: asyncio.Event = asyncio.Event()

    async def requesting(binding: JobsBinding, job: Job[Output]) -> None:
        with binding:
            entered.set()
            await asyncio.wait_for(exited.wait(), timeout=5)
            with raises(JobsMissing):
                await Jobs.spawn(double, Request())

            with raises(JobsMissing):
                await Jobs.handle(job.identifier)

            with raises(JobsMissing):
                await Jobs.cancel(job.identifier)

            with raises(JobsMissing):
                await Jobs.query(pagination=Pagination.of(limit=1))

            with raises(JobsMissing):
                await job.result()

            with raises(JobsMissing):
                await Jobs.schedule(double, Request(), key="key", period=1.0)

            with raises(JobsMissing):
                await Jobs.unschedule("key")

            with raises(JobsMissing):
                await Jobs.schedules(pagination=Pagination.of(limit=1))

    async with Jobs.scope(store=InMemoryJobsStore(), concurrency_limit=0):
        job: Job[Output] = await Jobs.spawn(double, Request())
        task = asyncio.create_task(requesting(Jobs.binding(), job), context=Context())
        await asyncio.wait_for(entered.wait(), timeout=5)

    exited.set()
    await task


@mark.asyncio
async def test_binding_exited_in_a_foreign_context_raises_a_runtime_error() -> None:
    async with Jobs.scope(store=InMemoryJobsStore(), concurrency_limit=0):
        binding: JobsBinding = Jobs.binding()

        # an empty stack of tokens
        with raises(RuntimeError):
            binding.__exit__(None, None, None)

        # a stack holding a token of another context
        binding.__enter__()
        try:
            exited: list[BaseException] = []

            def leaving() -> None:
                try:
                    binding.__exit__(None, None, None)

                except RuntimeError as exc:
                    exited.append(exc)

            copy_context().run(leaving)

            assert len(exited) == 1
        finally:
            binding.__exit__(None, None, None)


@mark.asyncio
async def test_binding_entered_before_the_shutdown_works_until_it_completes() -> None:
    started: asyncio.Event = asyncio.Event()
    stopping: asyncio.Event = asyncio.Event()
    entered: asyncio.Event = asyncio.Event()
    finishing: asyncio.Event = asyncio.Event()

    @Jobs.register(name="binding_lingering")
    async def lingering(request: Request) -> Output:
        started.set()
        try:
            await asyncio.sleep(10)

        except asyncio.CancelledError:
            stopping.set()
            await finishing.wait()  # keeps the shutdown going
            raise

        return Output()

    spawned: list[Job[Output]] = []
    async with Jobs.scope(store=InMemoryJobsStore(), concurrency_limit=1):
        binding: JobsBinding = Jobs.binding()
        await Jobs.spawn(lingering, Request())
        await asyncio.wait_for(started.wait(), 5)

        async def requesting() -> None:
            with binding:
                entered.set()
                await stopping.wait()  # the scope exits meanwhile
                spawned.append(await Jobs.spawn(double, Request(n=1)))

            with raises(JobsMissing):
                with binding:
                    pass

            finishing.set()

        request: asyncio.Task[None] = asyncio.create_task(requesting(), context=Context())
        await asyncio.wait_for(entered.wait(), 5)

    await request
    assert len(spawned) == 1
