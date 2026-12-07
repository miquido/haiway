import copy
import json
from collections.abc import Mapping, Sequence
from logging import DEBUG, Logger, LogRecord, getLogger
from typing import Annotated, Any, NotRequired, TypedDict

import pytest

from haiway import (
    LoggerObservability,
    Map,
    Sensitive,
    State,
    ctx,
)
from haiway.attributes.annotations import KeysRedaction, TextRedaction, TypedDictAttribute
from haiway.types.sensitive import Redacted
from haiway.utils.formatting import format_str


class Credentials(State):
    user: str
    api_key: Annotated[str, Sensitive()]
    refresh_token: Annotated[str | None, Sensitive(redaction="<token>")] = None


class Service(State):
    name: str
    credentials: Credentials


type RecursiveSecrets = str | Sequence[RecursiveSecrets]


def test_sensitive_attributes_are_not_rendered_in_str() -> None:
    rendered = str(Credentials(user="alice", api_key="sk-live-SECRET", refresh_token="rt-SECRET"))

    assert "sk-live-SECRET" not in rendered
    assert "rt-SECRET" not in rendered
    assert rendered == "Credentials(user: alice, api_key: <redacted>, refresh_token: <token>)"


def test_sensitive_attributes_are_not_rendered_in_repr() -> None:
    rendered = repr(Credentials(user="alice", api_key="sk-live-SECRET"))

    assert "sk-live-SECRET" not in rendered
    assert "api_key: <redacted>" in rendered


def test_sensitive_attributes_are_not_rendered_within_nested_state() -> None:
    rendered = str(
        Service(
            name="billing",
            credentials=Credentials(user="alice", api_key="sk-live-SECRET"),
        )
    )

    assert "sk-live-SECRET" not in rendered


def test_sensitive_attributes_are_not_rendered_by_format_str() -> None:
    rendered = format_str({"service": Credentials(user="alice", api_key="sk-live-SECRET")})

    assert "sk-live-SECRET" not in rendered
    assert "<redacted>" in rendered


def test_sensitive_attributes_keep_their_value() -> None:
    credentials = Credentials(user="alice", api_key="sk-live-SECRET")

    assert credentials.api_key == "sk-live-SECRET"
    assert credentials.to_mapping()["api_key"] == "sk-live-SECRET"
    assert json.loads(credentials.to_json())["api_key"] == "sk-live-SECRET"
    assert Credentials.from_json(credentials.to_json()) == credentials


def test_sensitive_attributes_keep_validation_and_schema() -> None:
    with pytest.raises(Exception):  # noqa: B017 - any validation failure is fine
        Credentials(user="alice", api_key=42)  # pyright: ignore[reportArgumentType]

    schema: Any = json.loads(Credentials.json_schema())

    assert schema["properties"]["api_key"] == {"type": "string"}
    assert schema["required"] == ["user", "api_key"]


def _redactions(
    state: type[State],
    /,
) -> Mapping[str, str]:
    return {
        field.name: field.redaction.text
        for field in state.__FIELDS__
        if isinstance(field.redaction, TextRedaction)
    }


def test_sensitivity_survives_optional_attributes() -> None:
    class Optionals(State):
        secret: Annotated[str, Sensitive()] = "default-SECRET"

    assert "default-SECRET" not in str(Optionals())


def test_sensitivity_survives_union_annotations() -> None:
    class Unions(State):
        secret: Annotated[str | None, Sensitive()] = None

    assert _redactions(Unions) == {"secret": "<redacted>"}
    assert "union-SECRET" not in str(Unions(secret="union-SECRET"))


def test_sensitivity_survives_container_annotations() -> None:
    class Containers(State):
        secrets: Annotated[Sequence[str], Sensitive()] = ()
        mapped: Annotated[Mapping[str, str], Sensitive(redaction="<token>")] = Map()

    containers = Containers(secrets=("seq-SECRET",), mapped={"key": "map-SECRET"})

    assert _redactions(Containers) == {"secrets": "<redacted>", "mapped": "<token>"}
    assert "seq-SECRET" not in str(containers)
    assert "map-SECRET" not in str(containers)
    # the whole container is replaced - the sensitive part of it is not known here
    assert "secrets: <redacted>" in str(containers)


def test_sensitivity_survives_recursive_aliases() -> None:
    class Recursive(State):
        payload: Annotated[RecursiveSecrets, Sensitive()] = ""

    assert _redactions(Recursive) == {"payload": "<redacted>"}
    assert "alias-SECRET" not in str(Recursive(payload=("alias-SECRET",)))


def test_sensitive_marker_class_redacts_like_an_instance() -> None:
    # `Sensitive` needs no argument, so writing the class is as reasonable as
    # writing an instance of it - and leaving it unmarked would render in full
    # the very attribute the marker was put there to withhold
    class Marked(State):
        user: str
        api_key: Annotated[str, Sensitive]

    assert _redactions(Marked) == {"api_key": "<redacted>"}

    rendered = str(Marked(user="alice", api_key="sk-live-SECRET"))
    assert "sk-live-SECRET" not in rendered
    assert rendered == "Marked(user: alice, api_key: <redacted>)"

    # the value itself is kept, the same way an instance marker keeps it
    assert Marked(user="alice", api_key="sk-live-SECRET").api_key == "sk-live-SECRET"


def test_sensitive_marker_class_survives_nested_annotations() -> None:
    class Nested(State):
        optional: Annotated[str | None, Sensitive] = None
        listed: Annotated[Sequence[str], Sensitive] = ()
        mapped: Annotated[Mapping[str, str], Sensitive] = Map()

    assert _redactions(Nested) == {
        "optional": "<redacted>",
        "listed": "<redacted>",
        "mapped": "<redacted>",
    }

    rendered = str(Nested(optional="a-SECRET", listed=("b-SECRET",), mapped={"k": "c-SECRET"}))
    assert "SECRET" not in rendered


def test_sensitive_marker_instance_keeps_its_own_redaction() -> None:
    # an instance is not replaced by one carrying the default redaction
    class Marked(State):
        api_key: Annotated[str, Sensitive(redaction="<api-key>")]

    assert _redactions(Marked) == {"api_key": "<api-key>"}


def test_sensitive_rejects_empty_redaction() -> None:
    # validated with a raise instead of an assertion - an optimized build would
    # strip the check and render nothing in place of the empty redaction
    with pytest.raises(ValueError):
        Sensitive(redaction="")


@pytest.mark.asyncio
async def test_recorded_attributes_of_sensitive_state_are_not_logged() -> None:
    logger: Logger = getLogger("sensitive-observability")
    records: list[LogRecord] = []

    class Collecting:
        def handle(self, record: LogRecord) -> None:
            records.append(record)

        level = DEBUG

        def acquire(self) -> None: ...
        def release(self) -> None: ...

    handler = Collecting()
    previous_level: int = logger.level
    logger.addHandler(handler)  # pyright: ignore[reportArgumentType]
    logger.setLevel(DEBUG)
    try:
        async with ctx.scope(
            "sensitive",
            observability=LoggerObservability(logger),
        ):
            ctx.log_info(f"using {Credentials(user='alice', api_key='sk-live-SECRET')}")

    finally:
        # remove only what this test added and put the level back - loggers are
        # process wide, and clearing handlers would drop anyone else's
        logger.removeHandler(handler)  # pyright: ignore[reportArgumentType]
        logger.setLevel(previous_level)

    assert records
    assert all("sk-live-SECRET" not in record.getMessage() for record in records)


class SensitiveKeys(TypedDict):
    name: str
    token: Annotated[str, Sensitive()]
    pin: NotRequired[Annotated[str, Sensitive(redaction="<pin>")]]


class SensitiveWrapper(TypedDict):
    inner: SensitiveKeys
    label: str


class PlainKeys(TypedDict):
    name: str
    token: str


type RecursiveKeys = SensitiveKeys | Sequence[RecursiveKeys]


class RecursiveNode(TypedDict):
    secret: Annotated[str, Sensitive()]
    children: Sequence[RecursiveNode]


def _keys(name: str = "n") -> SensitiveKeys:
    return {"name": name, "token": "SECRET"}


_SECRET_KEYS_REDACTED = "{'name': 'n', 'token': <redacted>}"


class DirectKeys(State):
    value: SensitiveKeys


class OptionalKeys(State):
    value: SensitiveKeys | None


class SequenceKeys(State):
    value: Sequence[SensitiveKeys]


class TupleKeys(State):
    value: tuple[SensitiveKeys, int]


class OpenTupleKeys(State):
    value: tuple[int, *tuple[SensitiveKeys, ...], int]


class MappingKeys(State):
    value: Mapping[str, SensitiveKeys]


class NestedKeys(State):
    value: SensitiveWrapper


class AliasedKeys(State):
    value: RecursiveKeys


class RecursiveKeysState(State):
    value: RecursiveNode


class PlainKeysState(State):
    value: PlainKeys


class WholeFieldWins(State):
    value: Annotated[SensitiveKeys, Sensitive(redaction="<all>")]


@pytest.mark.parametrize(
    ("state", "expected"),
    [
        pytest.param(
            DirectKeys(value=_keys()),
            f"DirectKeys(value: {_SECRET_KEYS_REDACTED})",
            id="direct",
        ),
        pytest.param(
            OptionalKeys(value=_keys()),
            f"OptionalKeys(value: {_SECRET_KEYS_REDACTED})",
            id="optional",
        ),
        pytest.param(
            OptionalKeys(value=None),
            "OptionalKeys(value: None)",
            id="optional-none",
        ),
        pytest.param(
            SequenceKeys(value=[_keys()]),
            f"SequenceKeys(value: ({_SECRET_KEYS_REDACTED},))",
            id="sequence",
        ),
        pytest.param(
            TupleKeys(value=(_keys(), 1)),
            f"TupleKeys(value: ({_SECRET_KEYS_REDACTED}, 1))",
            id="tuple",
        ),
        pytest.param(
            OpenTupleKeys(value=(1, _keys(), _keys(), 2)),
            f"OpenTupleKeys(value: (1, {_SECRET_KEYS_REDACTED}, {_SECRET_KEYS_REDACTED}, 2))",
            id="open-tuple",
        ),
        pytest.param(
            MappingKeys(value={"a": _keys()}),
            f"MappingKeys(value: {{'a': {_SECRET_KEYS_REDACTED}}})",
            id="mapping-values",
        ),
        pytest.param(
            NestedKeys(value={"inner": _keys(), "label": "l"}),
            f"NestedKeys(value: {{'inner': {_SECRET_KEYS_REDACTED}, 'label': 'l'}})",
            id="nested",
        ),
        pytest.param(
            AliasedKeys(value=[[_keys()], _keys()]),
            f"AliasedKeys(value: (({_SECRET_KEYS_REDACTED},), {_SECRET_KEYS_REDACTED}))",
            id="recursive-alias",
        ),
        pytest.param(
            RecursiveKeysState(
                value={"secret": "SECRET", "children": [{"secret": "SECRET", "children": []}]}
            ),
            "RecursiveKeysState(value: {'secret': <redacted>, 'children':"
            " ({'secret': <redacted>, 'children': ()},)})",
            id="recursive-typeddict",
        ),
        pytest.param(
            DirectKeys(value={"name": "n", "token": "SECRET", "pin": "1234"}),
            "DirectKeys(value: {'name': 'n', 'token': <redacted>, 'pin': <pin>})",
            id="custom-redaction",
        ),
        pytest.param(
            PlainKeysState(value={"name": "n", "token": "visible"}),
            "PlainKeysState(value: {'name': 'n', 'token': 'visible'})",
            id="no-sensitive-keys",
        ),
        pytest.param(
            WholeFieldWins(value=_keys()),
            "WholeFieldWins(value: <all>)",
            id="whole-field-wins",
        ),
    ],
)
def test_sensitive_typeddict_keys_are_not_rendered_in_str_and_repr(
    state: State,
    expected: str,
) -> None:
    assert str(state) == expected
    assert state.to_str() == expected
    assert "SECRET" not in repr(state)
    assert "1234" not in repr(state)


@pytest.mark.parametrize(
    "state",
    [
        pytest.param(DirectKeys(value=_keys()), id="direct"),
        pytest.param(OptionalKeys(value=_keys()), id="optional"),
        pytest.param(SequenceKeys(value=[_keys()]), id="sequence"),
        pytest.param(MappingKeys(value={"a": _keys()}), id="mapping"),
        pytest.param(NestedKeys(value={"inner": _keys(), "label": "l"}), id="nested"),
        pytest.param(AliasedKeys(value=[_keys()]), id="alias"),
        pytest.param(WholeFieldWins(value=_keys()), id="whole-field"),
    ],
)
def test_sensitive_typeddict_keys_are_not_rendered_by_format_str(state: State) -> None:
    rendered = format_str(state)

    assert "SECRET" not in rendered
    assert "<redacted>" in rendered or "<all>" in rendered


def test_format_str_renders_a_redacted_key_unquoted() -> None:
    rendered = format_str(DirectKeys(value=_keys()))

    assert '["token"]: <redacted>' in rendered
    assert '["name"]: "n"' in rendered


def test_sensitive_typeddict_keys_keep_their_values_for_the_user() -> None:
    state = DirectKeys(value={"name": "n", "token": "SECRET", "pin": "1234"})
    str(state)
    repr(state)
    format_str(state)

    assert state.value["token"] == "SECRET"
    assert state.to_mapping() == {"value": {"name": "n", "token": "SECRET", "pin": "1234"}}
    assert json.loads(state.to_json()) == {"value": {"name": "n", "token": "SECRET", "pin": "1234"}}


def test_nested_state_redacts_itself_within_a_typeddict_state() -> None:
    class Holder(State):
        service: Service
        keys: SensitiveKeys

    rendered = str(
        Holder(
            service=Service(name="s", credentials=Credentials(user="u", api_key="API-SECRET")),
            keys=_keys(),
        )
    )

    assert "API-SECRET" not in rendered
    assert "SECRET" not in rendered


def test_redactions_are_immutable() -> None:
    redaction = TextRedaction("<pw>")
    redacted = redaction.render("SECRET")

    with pytest.raises(AttributeError):
        redaction.text = "other"  # pyright: ignore[reportAttributeAccessIssue]

    with pytest.raises(AttributeError):
        redacted.text = "SECRET"  # pyright: ignore[reportAttributeAccessIssue]

    assert redacted.text == "<pw>"
    assert hash(redaction) == hash(TextRedaction("<pw>"))
    assert redaction != TextRedaction("<other>")


def test_keys_redaction_renders_a_copy_of_the_value() -> None:
    class Holder(State):
        keys: SensitiveKeys

    redaction = _field(Holder, "keys").redaction
    value = _keys()

    assert isinstance(redaction, KeysRedaction)
    rendered = redaction.render(value)
    assert rendered is not value
    assert "SECRET" not in str(rendered)
    assert value["token"] != rendered["token"]


class MutualB(TypedDict):
    name: str
    a: MutualA | None


class MutualA(TypedDict):
    b: MutualB | None
    secret: Annotated[str, Sensitive()]


class CycleB(TypedDict):
    name: str
    a: CycleA | None


class CycleA(TypedDict):
    b: CycleB | None
    label: str


def _field(state: type[State], name: str, /) -> Any:
    return next(field for field in state.__FIELDS__ if field.name == name)


def _typeddict_of(state: type[State], key: str, /) -> TypedDictAttribute:
    attribute = state.__SELF_ATTRIBUTE__.attributes[key]  # pyright: ignore[reportAttributeAccessIssue]
    while not isinstance(attribute, TypedDictAttribute):
        attribute = attribute.attribute  # pyright: ignore[reportAttributeAccessIssue]

    return attribute


def test_sensitive_keys_are_kept_once_found_for_a_typeddict() -> None:
    class Holder(State):
        keys: SensitiveKeys
        plain: PlainKeys

    assert isinstance(_field(Holder, "keys").redaction, KeysRedaction)
    assert _field(Holder, "plain").redaction is None
    assert _typeddict_of(Holder, "keys").sensitive_keys is True
    assert _typeddict_of(Holder, "plain").sensitive_keys is False


def test_sensitive_keys_are_found_through_mutually_recursive_typeddicts() -> None:
    class Holder(State):
        second: MutualA
        first: MutualB

    # walking one reaches the other, which refers back before the key is found
    assert isinstance(_field(Holder, "second").redaction, KeysRedaction)
    assert isinstance(_field(Holder, "first").redaction, KeysRedaction)
    assert _typeddict_of(Holder, "first").sensitive_keys is True

    rendered = str(
        Holder(
            second={"secret": "SECRET", "b": None},
            first={"name": "n", "a": {"secret": "SECRET", "b": None}},
        )
    )
    assert "SECRET" not in rendered


def test_recursive_typeddicts_without_sensitive_keys_are_not_redacted() -> None:
    class Holder(State):
        second: CycleA
        first: CycleB

    assert _field(Holder, "second").redaction is None
    assert _field(Holder, "first").redaction is None


# --- Redacted -----------------------------------------------------------------------


def test_redacted_renders_its_text() -> None:
    redacted = Redacted("<hidden>")

    assert str(redacted) == "<hidden>"
    assert repr(redacted) == "<hidden>"
    assert f"{redacted}" == "<hidden>"
    assert redacted.text == "<hidden>"


def test_redacted_is_immutable() -> None:
    redacted = Redacted("<hidden>")

    with pytest.raises(AttributeError):
        redacted.text = "other"  # pyright: ignore[reportAttributeAccessIssue]

    with pytest.raises(AttributeError):
        del redacted.text

    assert redacted.text == "<hidden>"
    assert copy.copy(redacted) is redacted
    assert copy.deepcopy(redacted) is redacted


def test_format_str_renders_redacted_raw() -> None:
    assert format_str(Redacted("<hidden>")) == "<hidden>"
    assert format_str({"token": Redacted("<hidden>")}) == '{\n  ["token"]: <hidden>\n}'
    assert format_str(["a", Redacted("<hidden>")]) == '[\n  [0]: "a"\n  [1]: <hidden>\n]'


class CyclicNode(TypedDict):
    token: Annotated[str, Sensitive()]
    next: Any | CyclicNode


def test_a_value_which_contains_itself_is_cut_where_it_comes_back_never_leaked() -> None:
    class Holder(State):
        value: Any | CyclicNode

    cyclic: dict[str, Any] = {"token": "sk-live-SECRET"}
    cyclic["next"] = cyclic

    holder = Holder(value=cyclic)

    for rendered in (str(holder), repr(holder), format_str(holder)):
        assert "sk-live-SECRET" not in rendered
        assert "<redacted>" in rendered
