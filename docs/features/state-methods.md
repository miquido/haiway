# State Methods

Define helpers on `State` classes that always operate on an instance.

- Instance call: uses that instance directly
- Class call: resolves an instance from context via `ctx.state(T)`

This removes pitfalls of using `@classmethod`, where calls on instances still receive the class.

## Basic Usage

```python
from haiway import State, ctx, statemethod
from typing import Callable

class Example(State):
    do: Callable[[], str]

    @statemethod
    def do_stuff(self) -> str:
        return self.do()

# Instance call: uses that instance
inst = Example(do=lambda: "from-instance")
assert inst.do_stuff() == "from-instance"

# Class call: resolves from current ctx
async def run() -> None:
    async with ctx.scope("ex", Example(do=lambda: "from-ctx")):
        assert Example.do_stuff() == "from-ctx"
```

## Comparison with `@classmethod`

```python
class UsingClassmethod(State):
    do: Callable[[], str]

    @classmethod
    def do_stuff(cls) -> str:
        # cls is the class even when called via an instance
        return ctx.state(cls).do()

inst = UsingClassmethod(do=lambda: "from-instance")

# This will NOT use `inst` — it still resolves via ctx.state(UsingClassmethod)
inst.do_stuff()
```

Use `@statemethod` when you want class and instance calls to share a single, instance-based helper.

## Typing

A type checker reads the parameters and the result of the method through the decorator, for both
ways of calling it. There are two exceptions.

A method returning `Self` can't be called for ty. Name the class instead, which is as precise: a
state with attributes is never inherited from.

A method with type parameters of its own, or with overloads, loses its types: a call of a generic
one gives `Unknown`, and an overloaded one is refused where it is defined. Declare the calls of such
a method with a protocol, and give it to the decorator:

```python
from typing import Protocol

from haiway import State, statemethod

class Loading(Protocol):
    async def __call__[Loaded: State](self, state: type[Loaded], /) -> Loaded | None: ...

class Repository(State):
    loading: Loading

    @statemethod[Loading]
    async def load[Loaded: State](self, state: type[Loaded], /) -> Loaded | None:
        return await self.loading(state)

# settings is Settings | None, called on the class and on an instance alike
settings = await Repository.load(Settings)
```

- `__call__` is written as the method is called: its `self` is the protocol, not the state.
- An overloaded method takes a protocol with an `@overload` of `__call__` for each of its own.
- The method is not checked against the protocol. Keep both in step, and cover the calls with
  `assert_type`.
- The protocol is for type checkers only, the method behaves the same with and without it.

## Best Practices

- Prefer plain instance methods when you never need class-level calls
- Use for service-like `State` classes that expose helpers through both class and instance
- Keep helpers focused; inject dependencies via `State` attributes
