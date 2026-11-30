import asyncio

from pytest import MonkeyPatch, mark

from haiway import ctx
from haiway.context.managed import (
    LeaseTimings,
    ManagedTasks,
    TaskCompleted,
    TaskRetryPolicy,
    TaskRuntime,
    managed_task,
)
from haiway.context.managed.coordinator import Event, RenewReplied, StoreFailure
from haiway.context.managed.session import RuntimeSession
from haiway.utils.pagination import Pagination
from tests.managed_helpers import CountingStore, Gate, LeasedStore, Output, Request, eventually

TIMINGS = LeaseTimings(lease=0.6, renewal=0.2, polling=0.05)


@managed_task(name="work")
async def work(request: Request) -> Output:
    return Output(n=1)


@managed_task(name="long", retry=TaskRetryPolicy(delays=(0.0,)))
async def long(request: Request) -> Output:
    await asyncio.sleep(10)
    return Output(n=1)


def posted_events(monkeypatch: MonkeyPatch) -> list[Event]:
    posted: list[Event] = []
    post = RuntimeSession._post

    def recording(self: RuntimeSession, event: Event, /) -> None:
        posted.append(event)
        post(self, event)

    monkeypatch.setattr(RuntimeSession, "_post", recording)
    return posted


@mark.asyncio
async def test_a_call_of_a_lease_which_does_not_return_is_answered_as_failed_once(
    monkeypatch: MonkeyPatch,
) -> None:
    posted = posted_events(monkeypatch)
    store = LeasedStore(timings=TIMINGS)
    async with ctx.managed_tasks(TaskRuntime(store=store, tasks=(long,), grace_period=0)):
        await ManagedTasks.spawn(long(Request()))
        await eventually(lambda: store.calls["renew"] >= 1)
        store.renew_hanging = True
        await eventually(
            lambda: any(
                isinstance(event, RenewReplied) and isinstance(event.result, StoreFailure)
                for event in posted
            ),
            timeout=TIMINGS.call_timeout + 1.0,
        )
        store.renew_hanging = False

    replies = [event for event in posted if isinstance(event, RenewReplied)]
    failures = [event for event in replies if isinstance(event.result, StoreFailure)]
    assert failures
    for event in failures:
        assert isinstance(event.result, StoreFailure)
        assert isinstance(event.result.exception, TimeoutError)
        assert "renew did not return in time" in str(event.result.exception)

    # each call is answered once
    assert len(replies) == store.calls["renew"]


@mark.asyncio
async def test_a_close_completes_with_a_call_of_a_lease_which_does_not_return() -> None:
    store = LeasedStore(timings=TIMINGS)
    loop = asyncio.get_running_loop()
    started: float
    async with ctx.managed_tasks(TaskRuntime(store=store, tasks=(long,), grace_period=0)):
        await ManagedTasks.spawn(long(Request()))
        await eventually(lambda: store.calls["renew"] >= 1)
        store.renew_hanging = True
        await eventually(lambda: store.calls["renew"] >= 2)
        started = loop.time()

    store.renew_hanging = False
    assert loop.time() - started < TIMINGS.call_timeout + 0.5
    assert store.closed


@mark.asyncio
async def test_a_close_completes_with_a_call_which_holds_on_to_its_first_cancellation() -> None:
    store = LeasedStore(timings=TIMINGS)
    gate = Gate(after=False, stubborn=True)
    loop = asyncio.get_running_loop()
    started: float
    async with ctx.managed_tasks(TaskRuntime(store=store, tasks=(long,), grace_period=0)):
        await ManagedTasks.spawn(long(Request()))
        await eventually(lambda: store.calls["renew"] >= 1)
        store.renew_gate = gate
        await gate.arrived.wait()
        started = loop.time()

    # answered at the call timeout, cancelled again when the session ended
    assert loop.time() - started < TIMINGS.call_timeout + 0.5
    assert gate.cancellations == 2
    assert store.closed


@mark.asyncio
async def test_a_call_of_a_caller_is_not_timed_out_by_the_driver() -> None:
    store = LeasedStore(timings=TIMINGS)
    gate = Gate(after=False)
    store.query_gate = gate
    loop = asyncio.get_running_loop()
    async with ctx.managed_tasks(TaskRuntime(store=store, tasks=(work,))):
        started: float = loop.time()
        loop.call_later(TIMINGS.call_timeout * 2, gate.release)
        listing = await ManagedTasks.tasks(Pagination.of(limit=10))

        assert loop.time() - started >= TIMINGS.call_timeout * 2
        assert len(listing) == 0


@mark.asyncio
async def test_a_call_of_a_local_store_is_not_timed_out() -> None:
    store = CountingStore()
    store.claim_delay = 1.0
    async with ctx.managed_tasks(TaskRuntime(store=store, tasks=(work,))):
        task = await ManagedTasks.spawn(work(Request()))
        assert await asyncio.wait_for(task.outcome(), 5.0) == TaskCompleted(Output(n=1))
