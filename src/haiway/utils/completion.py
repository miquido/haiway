from asyncio import CancelledError, Future, wait

__all__ = (
    "completed",
    "retrieved",
)


async def completed[Result](
    work: Future[Result],
    /,
) -> CancelledError | None:
    # Waits until the work is done, however often the waiter gets cancelled meanwhile -
    # a shield alone detaches the waiter only, the work would go on unawaited. The first
    # cancellation of the waiter is handed back for the caller to raise once it handled
    # the work, and it is never uncancelled, so an enclosing timeout still converts it.
    # Waiting surfaces neither the cancellation nor the failure of the work itself - its
    # outcome is the caller's to read from it, or asyncio reports a failure unretrieved.
    # The cancellation is handed back without its traceback: its frames are those of this
    # wait, which hold the cancellation and the work, and would keep both alive in a cycle.
    cancellation: CancelledError | None = None
    while not work.done():
        try:
            await wait((work,))

        except CancelledError as exc:
            cancellation = cancellation or exc

    if cancellation is not None:
        cancellation.__traceback__ = None

    return cancellation


def retrieved[Result](
    work: Future[Result],
    /,
) -> None:
    # a done callback for work nobody may be left to wait for - reading its failure keeps
    # asyncio from reporting it as never retrieved
    if not work.cancelled():
        work.exception()
