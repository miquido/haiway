# Concurrent Processing

Haiway builds concurrency around `asyncio`, `ctx.spawn(...)`, and scope-bound task groups. The
helpers in `haiway.helpers.concurrent` add bounded fan-out and stream-merging patterns on top of
that model without leaving the framework's context and observability rules.

## Structured Concurrency Basics

Within Haiway, every scope owns a task group, so spawned tasks belong to the scope they were spawned
in.

- `ctx.spawn(...)` keeps work tied to the current scope. A task is awaited by the scope it was
  spawned in - never by an enclosing one.
- Scope exit waits for in-scope tasks to settle.
- A failed task does not cancel the scope body, its siblings, or the code awaiting it. The body runs
  to its end and the failures are raised when the scope exits: a single failed task raises its error
  as is, while multiple failed tasks raise an `ExceptionGroup` of their errors (at most 32 - the
  rest are counted in its message, every failure is logged as it happens) - never the
  `unhandled errors in a TaskGroup` wrapper of `asyncio.TaskGroup`. An error the body already
  handled by awaiting the task is still raised on exit, so no failure is silently lost.
- When the body itself fails, its tasks are cancelled and its error takes precedence - the errors of
  tasks which failed alongside it are chained as its `__cause__`.
- Cancelling the scope cancels its tasks, and the cancellation is delivered once they have finished.
- State, logging, and observability remain available inside spawned tasks, and stay valid for as
  long as the task runs.

Because scope exit joins the tasks spawned within it, such a task must be able to finish on its own.
Two shapes cannot:

- Waiting for something signalled only after the scope exits - the scope waits for the task while
  the task waits for the scope. That includes the `ContextClosing` future of an enclosing scope.
- Iterating a `ctx.subscribe(...)` subscription to exhaustion in a task spawned in a scope nested
  below the one which created the subscription. The subscription ends when its creating scope exits,
  which happens only after the nested scope has joined the task. Spawn the consumer in the scope
  which created the subscription (or an enclosing one), create the subscription within the task
  itself, or consume it with a bound.

Tasks spawned within `ctx.disposables(...)` follow the same rule: they are joined when its body
exits, before the disposables are released and before the enclosing scope begins closing. It enters
no scope of its own, so a subscription created within such a task still belongs to the enclosing
scope - consume it with a bound.

### Isolated scopes

`isolated=True` gives a scope its own event bus and shields its tasks from cancellation. When the
body of an isolated scope is cancelled - or the cancellation arrives while the scope is joining its
tasks - the tasks are not cancelled but run to completion, and the scope exit still waits for them
before delivering the cancellation. Failures of the tasks stay within the isolated scope: they are
raised from its exit, like in any other scope, and do not cancel the enclosing one. A body failing
with any other error still cancels its tasks.

Because the shield waits for the tasks, an isolated scope needs tasks which finish on their own.

### Spawning outside of the task group

A task spawned with `ctx.spawn(...)` while the disposables of a scope are being prepared or disposed
belongs to the enclosing scope (`ContextMissing` when there is none) - the task group of the scope
itself does not exist yet, respectively is already joined - and is joined with that scope. A helper
loop of a disposable is an `asyncio` task the disposable owns: create it on enter, cancel and await
it on exit. Work which has to outlive the scope or the process is a [job](jobs.md) instead.

Calling `ctx.spawn(...)` outside of any scope raises `ContextMissing` - there is no task group to
own the task. A coroutine given to the call is closed, so it is never reported as not awaited.

### Disposal

Disposables of a scope are prepared and disposed concurrently - none of them may depend on another
being available. Disposal is never abandoned: a cancellation delivered while the disposables are
exiting - even repeatedly - lets every one of them finish first, and is raised afterwards (their
failures are then logged instead of raised). A scope and `ctx.disposables(...)` exit alike: when
joining their tasks raises an error and the disposal fails too, both are raised together as an
`ExceptionGroup` (`Scope exit errors`, respectively `Disposables exit errors`), while a single
failure is raised as it is. A cancellation delivered while they exit - while joining the tasks or
releasing the disposables - is raised as it is and wins over those failures, which are logged
instead, so a cancelled task still ends as cancelled and `asyncio.timeout` still raises
`TimeoutError`. The exit is finalized rather than cut short: whether the cancellation arrives while
exiting or the body itself was cancelled, every step of the exit - joining the tasks, releasing the
disposables, restoring the state - still runs to completion, and only then is the cancellation
raised. A body that was cancelled keeps its cancellation when the exit fails afterwards; the
failures are logged. A failure while entering either of them releases the disposables already
prepared before it is raised. The closing future of a scope, `ContextClosing`, always completes with
the scope identifier - the error of the scope body is not a result of waiting for it.

## Jobs

Work which has to outlive the current scope is not started with `ctx.spawn(...)`: use jobs (`Jobs`),
which keep their own lifetime, status and outcome, can be retried and time-limited, and with a
database store survive a restart. See [Jobs](jobs.md).

## `process_concurrently`

Use `process_concurrently(...)` when you need bounded concurrent side effects and do not need
results back.

```python
from haiway import ctx, process_concurrently

async def send_notification(user_id: str) -> None:
    client = ctx.state(NotificationClient)
    await client.send(user_id, "ready")

async with ctx.scope("notifications", NotificationClient()):
    await process_concurrently(
        ["u1", "u2", "u3", "u4"],
        send_notification,
        concurrent_tasks=3,
    )
```

Behavior:

- Accepts `Iterable` and `AsyncGenerator` - not any async iterable: an async generator source is
  closed when consumption ends, which needs `aclose`. An `Iterable` is not closed.
- Runs at most `concurrent_tasks` handlers at once; a `concurrent_tasks` below 1 raises `ValueError`
  before anything starts.
- Raises the handler exception by default - several handlers failing together raise their errors as
  an `ExceptionGroup`.
- With `ignore_exceptions=True`, logs handler failures (the type in the message, the exception
  attached) and keeps going.

## `execute_concurrently`

Use `execute_concurrently(...)` when you have one async handler and want ordered results.

```python
from haiway import execute_concurrently

async def fetch_user(user_id: str) -> dict[str, object]:
    return await api.fetch_user(user_id)

results = await execute_concurrently(
    fetch_user,
    ["u1", "u2", "u3"],
    concurrent_tasks=2,
)
```

Key details:

- Result order matches input order, not completion order.
- Supports both `Iterable` and `AsyncGenerator`, on the same terms as `process_concurrently` - only
  an async generator source is closed.
- `return_exceptions=True` returns exception objects in-place instead of raising.

## `concurrently`

Use `concurrently(...)` when the work is already represented as coroutine objects and each coroutine
may have different parameters.

```python
from haiway import concurrently

coroutines = [
    fetch_user("u1"),
    fetch_account("u1"),
    fetch_permissions("u1"),
]

results = await concurrently(
    coroutines,
    concurrent_tasks=2,
)
```

This is similar to `execute_concurrently(...)`, but it consumes ready-made coroutines instead of
applying a single handler over elements.

## `gather`

Use `gather(...)` when a few coroutines should all run at once and the first failure should end the
rest. It takes the coroutines as arguments, runs every one of them without a limit and returns their
results in the order of the arguments.

```python
from haiway import gather

user, account = await gather(
    fetch_user("u1"),
    fetch_account("u1"),
)
```

- The remaining coroutines are cancelled and awaited when one fails, none is left running in the
  background, unlike with `asyncio.gather(...)`.
- A single failure is raised as it is, with its cause intact. Several failures raised together
  become an `ExceptionGroup`.
- All coroutines share one result type. Use `concurrently(...)` to limit the number of running tasks
  or to collect failures instead of raising them.

## `stream_concurrently`

`stream_concurrently(...)` merges any number of async generators and yields items as soon as any
source produces them.

```python
import asyncio
from collections.abc import AsyncGenerator

from haiway import ctx, stream_concurrently

async def numbers() -> AsyncGenerator[int]:
    for i in range(3):
        await asyncio.sleep(0.1)
        yield i

async def letters() -> AsyncGenerator[str]:
    for letter in "ab":
        await asyncio.sleep(0.15)
        yield letter

async with ctx.closing(stream_concurrently(numbers(), letters(), exhaustive=True)) as merged:
    async for item in merged:
        print(item)
```

Important semantics:

- Default `exhaustive=False` stops the merged stream when any source finishes.
- `exhaustive=True` keeps yielding until all sources finish.
- Yielded order depends on arrival timing.
- The first error of a source, raised while reading it or while releasing it, ends the merged stream
  regardless of `exhaustive`: the remaining producers are cancelled once, every source is released,
  and the error is raised on its own when the merged stream is next asked for an element. Errors of
  other sources failing alongside it or while being released are logged with their type, never
  dropped silently. A failing source never cancels the task consuming the merged stream.
- The merged stream raises or returns only once every source is released, however long their release
  takes - a slow release delays the error or the end. A cleanup a source runs on its own while it is
  being read - after running out or failing, before the merge took its end - is an ordinary await of
  that read, which the one cancellation stopping the merge ends like any other; an error it was
  cleaning up after is logged.
- Cancelling the consumer cancels the producer tasks created for all sources, once. A cancellation
  arriving while the sources are being released does not cut their release short - it is raised once
  they all are. Closing or throwing into the merged stream raises that instead of the errors of the
  sources, which are logged, the first one chained as its cause unless that exception has a cause of
  its own.
- Delivery is flow-controlled - a source producing faster than the merged stream is consumed is
  suspended instead of buffering.
- All sources are closed when the merged stream ends, however it ends - exhausted, failed, or
  closed. A merged stream which was never started is the exception: closing it does not run its
  frame, so it never reaches its sources - start it, or close the sources directly. Close the merged
  stream itself with `ctx.closing` when leaving early, so that happens at the break rather than
  whenever the garbage collector gets to it.
- Merging no sources produces an empty stream, and a single source is returned as is - there is
  nothing to merge it with.

### Typed Variants

`stream_concurrently(...)` is variadic, so it unifies all of its sources under one element type.
When merging a fixed number of differently typed sources, use `stream2_concurrently(...)`,
`stream3_concurrently(...)` or `stream4_concurrently(...)` to keep each source's type within the
element union:

```python
from haiway import ctx, stream2_concurrently

async with ctx.closing(
    stream2_concurrently(numbers(), letters(), exhaustive=True)  # AsyncGenerator[int | str]
) as merged:
    async for item in merged:
        print(item)
```

### Merging a Source Which Never Ends

Both modes end on the sources themselves ending, so merging a finite source with an endless one - an
event subscription being the usual case - needs the endless side given an end of its own. Without
it, `exhaustive=False` stops the moment the finite source is done and drops whatever the other one
still had queued, while `exhaustive=True` waits for an end which never comes.

A subscription has no end of its own before the scope which created it begins closing, and that
scope begins closing only once its body returns - so consuming the merge there would wait forever.
Give the endless side an end by closing it as the finite source completes. Closing drops whatever
was not taken yet, so what is still queued behind the last read is lost:

```python
async def work_then_close(progress: AsyncGenerator[Progress]) -> AsyncGenerator[Progress]:
    try:
        async for result in process():
            yield result
    finally:
        await progress.aclose()

async with ctx.scope("work"):
    progress = ctx.subscribe(Progress)
    merged = stream_concurrently(progress, work_then_close(progress), exhaustive=True)
    async with ctx.closing(merged) as stream:
        async for element in stream:
            handle(element)
```

## Scopes Inside Generators

A generator needing a scope of its own has to keep it inside itself - calling a generator function
runs none of its body, so a scope entered around *building* one is already released by the time the
first element is asked for:

```python
async with ctx.scope("updates", disposables=(Subscription(),)):
    stream = produce()  # nothing was produced yet

async for element in stream:  # the subscription is already disposed
    handle(element)
```

Kept inside the body, it spans the whole iteration:

```python
async def produce() -> AsyncGenerator[bytes]:
    async with ctx.scope("updates", disposables=(Subscription(),)):
        async for update in Updates.subscribe():
            yield update.payload.encode()


async with ctx.closing(produce()) as stream:
    async for element in stream:
        handle(element)
```

That scope is entered in the *consumer's* context, not in one the generator keeps to itself - an
async generator body runs in whatever context resumed it. Between yields the consumer therefore sees
the generator's scope as the current one, and resolves state against it:

```python
async with ctx.scope("outer", ExampleState(value="outer")):
    async with ctx.closing(produce()) as stream:
        async for element in stream:
            ctx.state(ExampleState).value  # the state of `produce`, not "outer"
```

The consuming scope is restored once the generator ends, whether it was exhausted or closed. Where
the difference matters, resolve the state before entering the iteration rather than inside it, or
have the generator yield what the consumer needs along with each element.

## Closing Generator Sources

Every helper here closes an async generator source it consumed, however the consumption ended -
exhausted, failed, or cancelled. That is why they take an `AsyncGenerator` rather than any async
iterable: without `aclose` there is no way to release the source. The generators these helpers
*return* are the caller's to close, and `ctx.closing(...)` does it where the iteration ends:

```python
from haiway import ctx

async with ctx.closing(stream_concurrently(numbers(), letters())) as merged:
    async for item in merged:
        if not await handle(item):
            break  # both sources are closed right here
```

An abandoned merged stream releases its sources only when the garbage collector finalizes it, at no
predictable point, and a failure of that release is only logged. A generator entering a context
scope of its own fares worse: the collector finalizes it in a *fresh* context - one where the scope
it opened can no longer be released, so its teardown fails and the error is only logged. Either way
an unclosed generator degrades quietly rather than raising where the mistake was made:

```python
stream = stream_concurrently(numbers(), letters())
async for element in stream:
    break  # walking away here leaves releasing both sources to the collector
```

Closing is also what ends a pushed source: `ctx.closing(queue)` and `ctx.closing(stream)` end an
`AsyncQueue` or an `AsyncStream` for good, dropping whatever they still hold. When the *producer* is
done but the consumer should still drain what was accepted, call `queue.finish()` instead - that is
the one path which keeps the buffer.

`ctx.closing` is `contextlib.aclosing` typed for async generators; either works.

## Cancellation and Failure Semantics

The helpers run their work in local tasks joined before they return - a local `ContextTaskGroup`,
spawning with its `run(...)` method instead of `ctx.spawn(...)`, except `stream_concurrently`, which
joins its producers itself so it can release every source before raising.

That gives them predictable behavior:

- Cancellation propagates into spawned work.
- Uncaught task failures stop the operation unless you explicitly request exception-tolerant mode.
- Result-collecting helpers preserve order even when task completion order differs.

## Choosing the Right Helper

- `process_concurrently(...)`: side effects only
- `execute_concurrently(...)`: apply one handler and collect ordered results
- `concurrently(...)`: run pre-created coroutines and collect ordered results
- `gather(...)`: run a few coroutines at once, cancelling the rest on the first failure
- `stream_concurrently(...)`: merge any number of async generators into one stream
- `stream2_concurrently(...)` / `stream3_concurrently(...)` / `stream4_concurrently(...)`: the same
  merge keeping each source's type in the element union
