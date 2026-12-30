from uuid import uuid4

from haiway import State
from haiway.context.jobs import Job, JobFunction, Jobs, JobSchedule
from haiway.types import Missing
from haiway.utils.pagination import Paginated, Pagination


class Argument(State):
    n: int


class Result(State):
    x: int


@Jobs.register
async def returning(argument: Argument) -> Result:
    return Result(x=argument.n)


@Jobs.register(name="typing_configured", retry_limit=2)
async def configured(argument: Argument) -> Result:
    return Result(x=argument.n)


def accept_job(
    job: JobFunction[Argument, Result],
) -> JobFunction[Argument, Result]:
    return job


def narrow_job(
    job: JobFunction[Argument, State],
) -> JobFunction[Argument, Result]:
    # negative control: a job of any result is not a job of this result
    return job  # ty: ignore[invalid-explicit-return]


def test_registered_jobs_keep_their_argument_and_result() -> None:
    assert accept_job(returning).name == "returning"
    assert accept_job(configured).name == "typing_configured"


def accept_handle(handle: Job[State]) -> Job[State]:
    return handle


def narrow_handle(handle: Job[State]) -> Job[Result]:
    # negative control: a handle of any result is not a handle of this result
    return handle  # ty: ignore[invalid-explicit-return]


async def spawn_gives_the_result_of_the_job() -> Job[Result]:
    return await Jobs.spawn(returning, Argument(n=1))


async def spawned_handles_widen() -> Job[State]:
    return accept_handle(await Jobs.spawn(returning, Argument(n=1)))


async def typed_handle_gives_the_result_of_the_job() -> Job[Result]:
    handle: Job[State] | Missing = await Jobs.handle(uuid4())
    assert isinstance(handle, Job)
    return handle.typed(returning)


async def schedule_gives_the_schedule() -> JobSchedule:
    return await Jobs.schedule(returning, Argument(n=1), key="typing", period=1.0, delay=0.5)


async def schedule_takes_the_argument_of_the_job() -> JobSchedule:
    # negative control: an argument of another type is not the argument of the job
    return await Jobs.schedule(returning, Result(x=1), key="typing", period=1.0)  # ty: ignore[invalid-argument-type]


async def unschedule_gives_the_schedule_or_missing() -> JobSchedule | Missing:
    return await Jobs.unschedule("typing")


async def schedules_give_a_page_of_schedules() -> Paginated[JobSchedule]:
    return await Jobs.schedules(keys={"typing"}, pagination=Pagination.of(limit=10))
