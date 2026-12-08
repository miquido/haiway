# Annotations and Attribute Introspection

`typing.Annotated` is how Haiway learns more about an attribute than its type: an alias, a
description, validators, a mark for secrets. This page is the reference for the rules of
`Annotated`, for the markers Haiway reads, and for the API which hands the extras of an attribute
back to code that builds on Haiway - `State.attribute_annotations` and
`Function.attribute_annotations` - and describes how secrets are kept out of rendered output. It is
written for library authors; for using the markers on a State see
[State Management](state.md#attribute-metadata-with-typingannotated).

## The `Annotated` Rule

`Annotated` must be the outermost annotation of:

- a `State` attribute,
- a `TypedDict` key,
- a `Function` parameter,
- a `Function` return.

The qualifiers `Required`, `NotRequired`, `ReadOnly` and `Final` may wrap it or sit directly inside
it: `Final[Annotated[int, X()]]` and `ReadOnly[Annotated[int, X()]]` on a `State` attribute,
`Annotated[Final[int], X()]` and `Annotated[NotRequired[int], "d"]` as a `TypedDict` key.

Nested anywhere else it raises `TypeError`. Before this release a nested `Validator`, `Verifier`,
`Sensitive` or `Specification` took effect, while a nested `Description` was missing from the schema
and a nested `Alias` could not be used; the rule makes every marker work the same way. The places it
may not be written:

- an alternative of a union - `Annotated[int, Validator(a)] | None`, `Optional[Annotated[...]]`,
- an element of a container - `list[Annotated[int, ...]]`,
- a type argument of a generic - `Box[Annotated[int, ...]]`,
- a parameter or the result of a `Callable`,
- a `type` alias of an `Annotated` used in any of those places - `list[Checked]` given
  `type Checked = Annotated[int, Validator(a)]`.

Put the markers on the whole attribute instead: `Annotated[int | None, Validator(a)]` and
`Annotated[str | None, Sensitive]`. A validator which was meant for the elements of a container
belongs to a validator of the whole value, or to a `State` element.

```python
from typing import Annotated
from haiway import State, Validator

def positive(value: int) -> int:
    if value <= 0:
        raise ValueError("value must be positive")
    return value

try:
    class Counter(State):
        value: Annotated[int, Validator(positive)] | None = None

except TypeError as exc:
    print(exc)
    print(exc.__notes__)  # ["in field 'value' of Counter"]
```

An attribute with validators or verifiers accepts `Missing` as "not provided" when its union under
`Annotated` has an explicit `Missing` alternative:
`Annotated[int | Missing, Verifier(positive)] = Missing`. The alternative may be reached through a
type alias. `Any`, a custom class, a protocol or a `Literal` containing `Missing` do not count. With
that alternative, `Missing` reaches neither the validators nor the verifiers. Other inputs go
through the validators, base validation and verifiers in order. If the last validator returns
`Missing`, the verifiers are skipped. Any failure stops validation.

Without an explicit `Missing` alternative, an omitted `State` attribute with no default supplies
`Missing` to ordinary validation and verification, just like an explicit `Missing` input. Its
validators and verifiers may accept, replace or reject that value.

A `State` attribute with that alternative may be omitted even without a default. A `TypedDict` key
must still be declared non-required, using `NotRequired` or `total=False`, to be omitted. A
non-variadic `Function` parameter still needs a default. The checks skip `Missing` on these values
alike when it reaches the annotation; for a `Function` parameter, passing `Missing` first selects
its declared default, if present, before validation.

A `TypeError` raised while the annotation of a `State` field, a `TypedDict` key, a generic type
argument or a `Function` parameter or return is resolved carries notes (`__notes__`), innermost
first, naming where it was found. The error itself is a plain `TypeError`. A few errors of a
`Function` are raised before an annotation is resolved and carry no notes: an untyped argument, an
`Alias` on a positional-only or variadic parameter, and an `Annotated` return of a generator.

### What Is Allowed

- **A `type` alias of an `Annotated` as the whole annotation**, and an `Annotated` written over such
  an alias. The alias is read first: given `type Checked = Annotated[int, Validator(a)]`,
  `Annotated[Checked, Validator(b)]` runs `a` and then `b`. Extras follow the same order, see
  [Extras](#extras).
- **A generic `type` alias**, used as `x: P[int]` for `type P[T] = Annotated[T, X]`. The arguments
  bind by the parameter order of the alias; defaults, unused parameters and `*Ts` work, and a wrong
  number of arguments raises `TypeError` (`takes N type arguments`). A bare `x: P` stands for the
  parameter defaults (PEP 696), then the bound or constraints, then `Any`: with
  `type PD[T = int] = Annotated[T, X]`, `x: PD` means `int`.
- **Qualifiers around an `Annotated`, or directly inside it** - `Required`, `NotRequired`,
  `ReadOnly` and `Final`, where the position allows them. A qualifier (directly or through an alias)
  is valid only as the whole annotation or as the wrapper of an `Annotated`; nested, as in
  `list[Final[int]]`, it is an unsupported annotation and raises `TypeError`.
- **The declaration of a type parameter** - the bound, the constraints and the default of a
  `TypeVar`, also through a `type` alias of an `Annotated`. It is the one place where an `Annotated`
  is accepted and ignored: its markers are dropped, with no error, and the bound is checked as the
  bare type. Put the markers on the attribute which holds the parameter. An `Annotated` nested
  inside a bound (`T: list[Annotated[int, ...]]`) raises.

### What Is Refused

A recursive `type` alias can't be an `Annotated`, as its reference to itself is nested:
`type Tree = Annotated[list[Tree] | int, ...]` raises `TypeError`. Write
`type Tree = list[Tree] | int` and put the `Annotated` on the attribute.

## Markers Haiway Consumes

Haiway reads these items of an `Annotated`; each is described where it belongs.

| Item                   | Effect                                                                                                                                                         |
| ---------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| a bare `str`           | read as a `Description`                                                                                                                                        |
| `Description("text")`  | description in generated JSON schemas; [State](state.md#attribute-metadata-with-typingannotated)                                                               |
| `Alias("name")`        | the key the attribute is serialized and provided under; [State](state.md#attribute-metadata-with-typingannotated)                                              |
| `Specification({...})` | replaces the generated JSON schema fragment, used as written; [State](state.md#attribute-metadata-with-typingannotated), [Types](types.md#type-specifications) |
| `Validator(callable)`  | runs before the base validation and may coerce the raw input; [State](state.md#attribute-metadata-with-typingannotated)                                        |
| `Verifier(callable)`   | runs after the base validation and returns the value to keep; [State](state.md#attribute-metadata-with-typingannotated)                                        |
| `Meta.of({...})`       | structured metadata kept on the attribute, never in the schema; [State](state.md#structured-metadata-with-meta)                                                |
| `Sensitive`            | hides the value in `str`, `repr` and `format_str`; see [Sensitive Values](#sensitive-values)                                                                   |

Two rules about the schema hold for the markers:

- `Meta` never reaches the generated JSON schema.
- A `Specification` is used as written. A `Description` is added to it unless it has a
  `"description"` of its own.

Every other item is an **extra**.

## Extras

An `Annotated` item which Haiway does not consume is kept as an extra, in the order it was declared:
the items of a `type` alias first, the outer ones after. Extras have no effect on validation,
serialization, JSON schemas or the equality of `State` instances. A class is kept as the class and
is not instantiated; the exception is `Sensitive`, which as a bare class is consumed as the marker.
A library defines its own markers as ordinary classes and reads them back with
`attribute_annotations`.

## Reading Extras

### `State.attribute_annotations`

```text
State.attribute_annotations(name, /) -> tuple[Any, ...]
State.attribute_annotations(name, kind, /) -> tuple[Kind, ...]
```

A classmethod, called on the class: `User.attribute_annotations("email", Column)`.

- `name` is the declared name of a field of the class. The alias is not a name: an alias, like any
  unknown name, raises `KeyError`.
- The result is the extras of the field in declaration order, with the items of an aliased
  `Annotated` first. It is empty when the field has none.
- With `kind` it holds only the extras which are instances of `kind`. A class used as a marker, as
  in `Annotated[bool, Flag]`, is kept as the class, which is not an instance of itself, so `kind`
  does not match it. Read it without `kind`.
- A specialized generic reads the same way: `Box[int].attribute_annotations("value")`.
- A field of a nested `State` is read on its own class: given `customer: Customer` in `Order`, use
  `Customer.attribute_annotations("email")`; `Order` has no field `email`.
- A field can't be named `attribute_annotations`: `State` refuses it with `TypeError`, as it does
  for `json_schema` or `from_mapping`.

### `Function.attribute_annotations`

```text
Function(callable).attribute_annotations(name, /) -> tuple[Any, ...]
Function(callable).attribute_annotations(name, kind, /) -> tuple[Kind, ...]
```

`Function(callable)` wraps a callable and validates its arguments against their annotations with the
same markers as the attributes of a State. The method reads extras the same way as the one of a
`State`:

- `name` is the declared name of a parameter, variadic ones included, or `"return"` for the return
  annotation. An unknown name raises `KeyError`.
- For a `*args` or `**kwargs` parameter the extras are those of its elements: for
  `*values: Annotated[str, X]` it is `X`.
- A return annotation which is not `Annotated` gives `()`.
- A parameter is read by its declared name, not by its `Alias`.

The return value is validated - with its type and its `Validator`s and `Verifier`s - only when the
return annotation is `Annotated`, or a `type` alias of one; a plain return annotation is not
checked. For an `async def`, and for a `functools.wraps` wrapper of one, the awaited result is
validated. An `Annotated` return of a generator or async generator function raises `TypeError` when
the `Function` is created, and so does an `Alias` on a positional-only, `*args` or `**kwargs`
parameter, as no keyword could reach it. The name of a positional-only parameter is free for
`**kwargs` to take, as in Python.

## Sensitive Values

`Sensitive` hides a value from rendering:

- On a `State` attribute it replaces the value in `str()`, `repr()` and `format_str` with its text,
  `<redacted>` or the one given to `Sensitive(redaction=...)`. The text prints as it is, without
  quotes.
- On a key of a `TypedDict` it redacts the whole containing attribute wherever the `TypedDict` sits:
  directly, in a union, a tuple, a sequence, a set, a mapping key or value, or another `TypedDict`.
  It uses `<redacted>` unless the attribute has its own `Sensitive` marker. The entire attribute is
  withheld even when its current value takes a union alternative without sensitive keys.
- A nested `State` is not looked into by the attribute holding it: it hides its own sensitive
  attributes when rendered.

Marking an attribute covers rendering only. Attribute access, `to_mapping`, `to_json` and the JSON
schema keep the real value, so persistence and outgoing requests are unaffected.

## Example: A Column Library

A library which maps states to table rows defines a marker and reads it with `attribute_annotations`
from a `State` and from a `Function`. Rendering goes through the `State`, so the sensitive email
stays hidden when the `Account` is printed. The `row` built from its values holds the real email, so
it must not be logged:

```python
import asyncio
import inspect
from dataclasses import dataclass
from typing import Annotated

from haiway import Function, Sensitive, State, ctx


@dataclass(frozen=True)
class Column:
    name: str


class Account(State):
    id: Annotated[int, Column("account_id")]
    email: Annotated[str, Column("email_address"), Sensitive(redaction="<email>")]
    plan: str = "free"


def change_plan(
    account_id: Annotated[int, Column("account_id")],
    token: Annotated[str, Sensitive],
) -> Annotated[str, Column("plan_name")]:
    return "pro"


def state_columns(state: type[State]) -> dict[str, str]:
    # `__match_args__` lists the declared names of the fields, in order
    return {
        name: columns[0].name
        for name in state.__match_args__
        if (columns := state.attribute_annotations(name, Column))
    }


def function_columns(function: Function) -> dict[str, str]:
    names = (*inspect.signature(function).parameters, "return")
    return {
        name: columns[0].name
        for name in names
        if (columns := function.attribute_annotations(name, Column))
    }


async def main() -> None:
    async with ctx.scope("accounts"):
        account = Account(id=1, email="a@example.com")
        columns = state_columns(Account)
        assert columns == {"id": "account_id", "email": "email_address"}

        # the row is read from the values; the log line goes through the State, which hides the email
        row = {column: getattr(account, name) for name, column in columns.items()}
        assert row["email_address"] == "a@example.com"
        ctx.log_info("account: %s", account)
        assert "a@example.com" not in str(account)

        assert function_columns(Function(change_plan)) == {
            "account_id": "account_id",
            "return": "plan_name",
        }


asyncio.run(main())
```

`Column` is an ordinary class: Haiway keeps it as an extra, and nothing about validation, schemas or
equality of `Account` changes. The `token` parameter has no `Column`, so `attribute_annotations`
gives it `()`.
