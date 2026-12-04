from uuid import uuid4

from haiway import State
from haiway.context.jobs import Job, JobFunction, Jobs
from haiway.types import Missing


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
    return job  # pyright: ignore[reportReturnType]


def test_registered_jobs_keep_their_argument_and_result() -> None:
    assert accept_job(returning).name == "returning"
    assert accept_job(configured).name == "typing_configured"


def accept_handle(handle: Job[State]) -> Job[State]:
    return handle


def narrow_handle(handle: Job[State]) -> Job[Result]:
    # negative control: a handle of any result is not a handle of this result
    return handle  # pyright: ignore[reportReturnType]


async def spawn_gives_the_result_of_the_job() -> Job[Result]:
    return await Jobs.spawn(returning, Argument(n=1))


async def spawned_handles_widen() -> Job[State]:
    return accept_handle(await Jobs.spawn(returning, Argument(n=1)))


async def typed_handle_gives_the_result_of_the_job() -> Job[Result]:
    handle: Job[State] | Missing = await Jobs.handle(uuid4())
    assert isinstance(handle, Job)
    return handle.typed(returning)
