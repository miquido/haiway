import builtins
from collections.abc import Callable
from copy import copy, deepcopy
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest
from pytest import raises

from haiway.types import Map, Meta


def test_meta_empty_is_singleton() -> None:
    # Meta.empty is only returned for None, not empty dict
    assert Meta.of(None) is Meta.empty
    assert not Meta.empty
    assert len(Meta.empty) == 0

    # Empty dict creates a new instance (but still empty)
    empty_from_dict = Meta.of({})
    assert not empty_from_dict
    assert len(empty_from_dict) == 0


def test_meta_basic_construction() -> None:
    meta = Meta({"kind": "test", "name": "example"})
    assert meta["kind"] == "test"
    assert meta["name"] == "example"
    assert len(meta) == 2
    assert bool(meta) is True


def test_meta_construction_validates_values() -> None:
    # Direct constructor doesn't validate - use of() or from_mapping()
    meta = Meta.from_mapping({"tags": ["a", "b"], "nested": {"key": "value"}})
    assert meta["tags"] == ("a", "b")  # converted to tuple
    assert meta["nested"] == {"key": "value"}


def test_meta_of_with_none_returns_empty() -> None:
    result = Meta.of(None)
    assert result is Meta.empty


def test_meta_of_with_existing_meta_returns_same() -> None:
    original = Meta({"kind": "test"})
    result = Meta.of(original)
    assert result is original


def test_meta_of_with_mapping_validates() -> None:
    result = Meta.of({"tags": ["a", "b"], "active": True})
    assert result["tags"] == ("a", "b")
    assert result["active"] is True


def test_meta_from_mapping() -> None:
    result = Meta.from_mapping({"kind": "user", "count": 42})
    assert result.kind == "user"
    assert result["count"] == 42


def test_meta_from_json_valid() -> None:
    json_data = '{"kind": "test", "tags": ["a", "b"], "active": true}'
    result = Meta.from_json(json_data)
    assert result.kind == "test"
    assert result["tags"] == ("a", "b")
    assert result["active"] is True


def test_meta_from_json_invalid() -> None:
    with raises(ValueError, match="Invalid Meta json - decoded 'str', expected object"):
        Meta.from_json('"not an object"')


def test_meta_from_json_invalid_does_not_leak_payload() -> None:
    with raises(ValueError) as exception_info:
        Meta.from_json('"sk-live-SECRET"')

    assert "sk-live-SECRET" not in str(exception_info.value)


def test_meta_to_json() -> None:
    meta = Meta({"kind": "test", "active": True})
    json_str = meta.to_json()
    assert "kind" in json_str
    assert "test" in json_str


def test_meta_to_json_is_compact() -> None:
    meta = Meta({"kind": "test", "tags": ("a", "b"), "nested": Map({"x": 1})})

    assert meta.to_json() == '{"kind":"test","tags":["a","b"],"nested":{"x":1}}'


@pytest.mark.parametrize("value", [float("inf"), float("-inf"), float("nan")])
def test_meta_to_json_refuses_non_finite_floats(value: float) -> None:
    with raises(ValueError):
        Meta({"value": value}).to_json()


@pytest.mark.parametrize(
    "payload",
    ['{"a": NaN}', '{"a": Infinity}', '{"a": -Infinity}'],
)
def test_meta_from_json_refuses_non_finite_tokens(payload: str) -> None:
    with raises(ValueError):
        Meta.from_json(payload)


@pytest.mark.parametrize(
    ("payload", "expected"),
    [('{"a": 1e400}', float("inf")), ('{"a": -1e400}', float("-inf"))],
)
def test_meta_from_json_reads_overflowing_numbers_as_infinity(
    payload: str,
    expected: float,
) -> None:
    assert Meta.from_json(payload)["a"] == expected


def test_meta_kind_property() -> None:
    meta = Meta({"kind": "user"})
    assert meta.kind == "user"

    empty_meta = Meta({})
    assert empty_meta.kind is None

    with raises(TypeError, match="Unexpected value 'int' for kind, expected 'str'"):
        invalid_meta = Meta({"kind": 123})
        _ = invalid_meta.kind


def test_meta_with_kind() -> None:
    meta = Meta({"name": "test"})
    updated = meta.with_kind("user")
    assert updated.kind == "user"
    assert updated["name"] == "test"
    assert meta.kind is None  # original unchanged


def test_meta_name_property() -> None:
    meta = Meta({"name": "John"})
    assert meta.name == "John"

    empty_meta = Meta({})
    assert empty_meta.name is None


def test_meta_with_name() -> None:
    meta = Meta({"kind": "user"})
    updated = meta.with_name("Jane")
    assert updated.name == "Jane"
    assert updated.kind == "user"


def test_meta_description_property() -> None:
    meta = Meta({"description": "A test object"})
    assert meta.description == "A test object"

    empty_meta = Meta({})
    assert empty_meta.description is None


def test_meta_with_description() -> None:
    meta = Meta({"name": "test"})
    updated = meta.with_description("Test description")
    assert updated.description == "Test description"
    assert updated.name == "test"


def test_meta_identifier_property() -> None:
    test_uuid = uuid4()
    meta = Meta({"identifier": str(test_uuid)})
    assert meta.identifier == test_uuid

    empty_meta = Meta({})
    assert empty_meta.identifier is None

    with raises(ValueError, match="badly formed hexadecimal UUID string"):
        invalid_meta = Meta({"identifier": "not-a-uuid"})
        _ = invalid_meta.identifier


def test_meta_with_identifier() -> None:
    test_uuid = uuid4()
    meta = Meta({"name": "test"})
    updated = meta.with_identifier(test_uuid)
    assert updated.identifier == test_uuid
    assert updated["identifier"] == str(test_uuid)


def test_meta_tags_property() -> None:
    meta = Meta({"tags": ["active", "verified"]})
    assert meta.tags == ("active", "verified")

    empty_meta = Meta({})
    assert empty_meta.tags == ()

    with raises(TypeError, match="Unexpected value 'int' for tag, expected 'str'"):
        mixed_meta = Meta({"tags": ["valid", 123, "also_valid"]})
        _ = mixed_meta.tags


def test_meta_with_tags_new() -> None:
    meta = Meta({})
    updated = meta.with_tags(["new", "tags"])
    assert updated.tags == ("new", "tags")


def test_meta_with_tags_isolated_from_source_mutation() -> None:
    tags = ["ui"]
    meta = Meta.of()

    updated = meta.with_tags(tags)
    tags.append("mutated")

    assert updated.tags == ("ui",)


def test_meta_with_mapping_isolated_from_source_mutation() -> None:
    payload = {"a": "value", "nested": {"items": ["one"]}}
    meta = Meta.of({"payload": payload})

    payload["a"] = "mutated"
    payload["nested"]["items"].append("two")

    stored_payload = meta["payload"]
    assert isinstance(stored_payload, Map)
    assert stored_payload["a"] == "value"
    assert stored_payload["nested"]["items"] == ("one",)  # ty: ignore[invalid-argument-type, not-subscriptable]

    with raises(AttributeError, match="Can't modify immutable"):
        stored_payload["a"] = "other"


def test_meta_with_tags_append() -> None:
    meta = Meta({"tags": ["existing"]})
    updated = meta.with_tags(["new", "existing"])  # existing should be deduplicated
    assert "existing" in updated.tags
    assert "new" in updated.tags


def test_meta_with_tags_accepts_any_collection() -> None:
    meta = Meta({})
    updated = meta.with_tags({"single"})
    assert updated.tags == ("single",)

    assert sorted(Meta({}).with_tags(frozenset({"a", "b"})).tags) == ["a", "b"]


def test_meta_with_tags_deduplicates_within_argument() -> None:
    assert Meta({}).with_tags(["dup", "dup", "other"]).tags == ("dup", "other")
    assert Meta({"tags": ["existing"]}).with_tags(["new", "new"]).tags == ("existing", "new")


def test_meta_with_tags_validates_elements() -> None:
    with raises(TypeError, match="Unexpected value 'int' for tag, expected 'str'"):
        _ = Meta({}).with_tags(["valid", 123])  # ty: ignore[invalid-argument-type]


def test_meta_has_tags() -> None:
    meta = Meta({"tags": ["active", "verified", "premium"]})
    assert meta.has_tags(["active"]) is True
    assert meta.has_tags(["active", "verified"]) is True
    assert meta.has_tags(["nonexistent"]) is False
    assert meta.has_tags(["active", "nonexistent"]) is False
    assert meta.has_tags([]) is True
    assert Meta({}).has_tags([]) is True
    assert Meta({}).has_tags(["any"]) is False


def test_meta_created_property() -> None:
    now = datetime.now()
    meta = Meta({"created": now.isoformat()})
    # Compare by converting both back to isoformat to handle precision
    assert meta.created is not None
    assert meta.created.isoformat() == now.isoformat()

    empty_meta = Meta({})
    assert empty_meta.created is None

    with raises(ValueError, match="Invalid isoformat string: 'not-a-date'"):
        invalid_meta = Meta({"created": "not-a-date"})
        _ = invalid_meta.created


def test_meta_with_created() -> None:
    now = datetime.now()
    meta = Meta({})
    updated = meta.with_created(now)
    assert updated.created is not None
    assert updated["created"] == now.isoformat()


def test_meta_merged_with() -> None:
    original = Meta({"name": "original", "kind": "test"})
    updates = {"name": "updated", "description": "merged"}

    merged = original.merged_with(updates)
    assert merged["name"] == "updated"
    assert merged["kind"] == "test"  # preserved
    assert merged["description"] == "merged"  # added


def test_meta_merged_with_none() -> None:
    original = Meta({"name": "test"})
    result = original.merged_with(None)
    assert result is original  # same instance returned


def test_meta_merged_with_meta_instance() -> None:
    original = Meta({"name": "original"})
    other = Meta({"name": "updated", "kind": "test"})

    merged = original.merged_with(other)
    assert merged["name"] == "updated"
    assert merged["kind"] == "test"


def test_meta_excluding() -> None:
    original = Meta({"name": "test", "kind": "user", "description": "desc"})

    result = original.excluding("kind", "description")
    assert "name" in result
    assert "kind" not in result
    assert "description" not in result


def test_meta_excluding_none() -> None:
    original = Meta({"name": "test"})
    result = original.excluding()
    assert result is original  # same instance


def test_meta_updating() -> None:
    original = Meta({"name": "original"})
    updated = original.updating(name="updated", kind="test")
    assert updated["name"] == "updated"
    assert updated["kind"] == "test"


def test_meta_immutability() -> None:
    meta = Meta({"name": "test"})

    with raises(AttributeError, match="Can't modify immutable"):
        meta.name = "changed"  # ty: ignore[invalid-assignment]

    with raises(AttributeError, match="Can't modify immutable"):
        del meta.name  # ty: ignore[invalid-assignment]

    with raises(AttributeError, match="Can't modify immutable"):
        meta["name"] = "changed"

    with raises(AttributeError, match="Can't modify immutable"):
        del meta["name"]


def test_meta_mapping_interface() -> None:
    meta = Meta({"a": 1, "b": 2, "c": 3})

    # Test iteration
    keys = list(meta)
    assert set(keys) == {"a", "b", "c"}

    # Test containment
    assert "a" in meta
    assert "d" not in meta

    # Test get method (inherited from Mapping)
    assert meta.get("a") == 1
    assert meta.get("d") is None
    assert meta.get("d", "default") == "default"


def test_meta_copy_returns_same_instance() -> None:
    meta = Meta({"name": "test"})
    assert copy(meta) is meta
    assert deepcopy(meta) is meta


def test_meta_get_str_without_default() -> None:
    meta = Meta({"name": "test", "description": "example"})
    assert meta.get_str("name") == "test"
    assert meta.get_str("description") == "example"
    assert meta.get_str("missing") is None


def test_meta_get_str_with_default() -> None:
    meta = Meta({"name": "test"})
    assert meta.get_str("name", default="fallback") == "test"
    assert meta.get_str("missing", default="fallback") == "fallback"


def test_meta_get_str_with_wrong_type() -> None:
    meta = Meta({"count": 42, "active": True})
    with raises(TypeError, match="Unexpected value 'int' for count, expected 'str'"):
        meta.get_str("count")
    with raises(TypeError, match="Unexpected value 'bool' for active, expected 'str'"):
        meta.get_str("active")


def test_meta_get_int_without_default() -> None:
    meta = Meta({"count": 42, "index": 0})
    assert meta.get_int("count") == 42
    assert meta.get_int("index") == 0
    assert meta.get_int("missing") is None


def test_meta_get_int_with_default() -> None:
    meta = Meta({"count": 42})
    assert meta.get_int("count", default=100) == 42
    assert meta.get_int("missing", default=100) == 100


def test_meta_get_int_with_wrong_type() -> None:
    meta = Meta({"name": "test", "ratio": 3.14})
    with raises(TypeError, match="Unexpected value 'str' for name, expected 'int'"):
        meta.get_int("name")
    with raises(TypeError, match="Unexpected value 'float' for ratio, expected 'int'"):
        meta.get_int("ratio")
    # Note: bool is a subclass of int in Python, so True/False are valid int values


def test_meta_get_int_with_bool_values() -> None:
    # Test that boolean values work with get_int since bool is a subclass of int
    meta = Meta({"active": True, "disabled": False})
    assert meta.get_int("active") == 1  # True converts to 1
    assert meta.get_int("disabled") == 0  # False converts to 0


def test_meta_get_float_without_default() -> None:
    meta = Meta({"ratio": 3.14, "percentage": 0.5})
    assert meta.get_float("ratio") == 3.14
    assert meta.get_float("percentage") == 0.5
    assert meta.get_float("missing") is None


def test_meta_get_float_with_default() -> None:
    meta = Meta({"ratio": 3.14})
    assert meta.get_float("ratio", default=2.0) == 3.14
    assert meta.get_float("missing", default=2.0) == 2.0


def test_meta_get_float_with_wrong_type() -> None:
    meta = Meta({"name": "test", "count": 42, "active": True})
    with raises(TypeError, match="Unexpected value 'str' for name, expected 'float'"):
        meta.get_float("name")
    with raises(TypeError, match="Unexpected value 'int' for count, expected 'float'"):
        meta.get_float("count")
    with raises(TypeError, match="Unexpected value 'bool' for active, expected 'float'"):
        meta.get_float("active")


def test_meta_get_bool_without_default() -> None:
    meta = Meta({"active": True, "enabled": False})
    assert meta.get_bool("active") is True
    assert meta.get_bool("enabled") is False
    assert meta.get_bool("missing") is None


def test_meta_get_bool_with_default() -> None:
    meta = Meta({"active": True})
    assert meta.get_bool("active", default=False) is True
    assert meta.get_bool("missing", default=False) is False


def test_meta_get_bool_with_wrong_type() -> None:
    meta = Meta({"name": "test", "count": 42, "ratio": 3.14})
    with raises(TypeError, match="Unexpected value 'str' for name, expected 'bool'"):
        meta.get_bool("name")
    with raises(TypeError, match="Unexpected value 'int' for count, expected 'bool'"):
        meta.get_bool("count")
    with raises(TypeError, match="Unexpected value 'float' for ratio, expected 'bool'"):
        meta.get_bool("ratio")


def test_meta_or_preserves_type_and_validates() -> None:
    base = Meta({"name": "base"})

    merged = base | {"description": "desc"}

    assert isinstance(merged, Meta)
    assert merged["name"] == "base"
    assert merged["description"] == "desc"
    assert base is not merged

    with raises(TypeError, match="Can't convert"):
        _ = base | {"invalid": object()}


def test_meta_coerces_values_with_a_basic_spelling() -> None:
    created = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)

    meta = Meta.of(
        {
            "created": created,
            "identifier": UUID(int=1),
            "location": Path("/tmp/example"),
            "payload": b"blob",
        }
    )

    assert meta["created"] == "2026-01-02T03:04:05+00:00"
    assert meta["identifier"] == "00000000-0000-0000-0000-000000000001"
    assert meta["location"] == "/tmp/example"
    assert meta["payload"] == "YmxvYg=="
    # the accessors read the coerced spelling back
    assert meta.created == created


def test_meta_coerces_nested_values_and_keys() -> None:
    meta = Meta.of({"nested": {UUID(int=2): [datetime(2026, 1, 2, tzinfo=UTC)]}})

    assert meta["nested"] == {
        "00000000-0000-0000-0000-000000000002": ("2026-01-02T00:00:00+00:00",)
    }


def test_meta_still_rejects_values_without_a_basic_spelling() -> None:
    with raises(TypeError, match="Can't convert 'Decimal'"):
        Meta.of({"amount": Decimal("1.5")})  # ty: ignore[invalid-argument-type]


def test_meta_keys_stay_strictly_str() -> None:
    # only the values are coerced - a key has no spelling to fall back on
    with raises(TypeError, match="Invalid Meta key"):
        _ = Meta({"name": "base"}) | {UUID(int=1): "value"}


def test_meta_validate_accepts_mappings_and_rejects_others() -> None:
    validated = Meta.validate({"a": (1, 2), "b": {"c": UUID(int=1)}})

    assert isinstance(validated, Meta)
    assert validated == {"a": (1, 2), "b": {"c": str(UUID(int=1))}}

    with raises(TypeError, match="'list' is not matching expected type of 'Meta'"):
        Meta.validate([("a", 1)])

    with raises(TypeError, match="'NoneType'"):
        Meta.validate(None)


def test_meta_of_accepts_keyword_values() -> None:
    meta = Meta.of(a=1, b=[1, 2])

    assert meta == {"a": 1, "b": (1, 2)}
    assert Meta.of() is Meta.empty


def test_meta_to_str_matches_str() -> None:
    meta = Meta({"a": 1})

    assert meta.to_str() == str(meta) == "{'a': 1}"


def test_meta_uuid_round_trip_and_defaults() -> None:
    identifier = UUID(int=7)
    meta = Meta.empty.with_uuid("ref", value=identifier)

    assert meta["ref"] == str(identifier)
    assert meta.get_uuid("ref") == identifier
    assert meta.get_uuid("absent") is None
    assert meta.get_uuid("absent", default=identifier) == identifier


def test_meta_datetime_round_trip_and_defaults() -> None:
    moment = datetime(2024, 1, 2, 3, 4, 5, tzinfo=UTC)
    meta = Meta.empty.with_datetime("at", value=moment)

    assert meta["at"] == moment.isoformat()
    assert meta.get_datetime("at") == moment
    assert meta.get_datetime("absent") is None
    assert meta.get_datetime("absent", default=moment) == moment


def test_meta_invalid_uuid_and_datetime_strings_fail() -> None:
    meta = Meta({"ref": "not-a-uuid", "at": "not-a-date"})

    with raises(ValueError):
        meta.get_uuid("ref")

    with raises(ValueError):
        meta.get_datetime("at")


def test_meta_typed_accessors_reject_wrong_value_types() -> None:
    meta = Meta({"ref": 1, "at": 1, "kind": 1, "name": 1, "description": 1, "error": 1})
    meta = meta.updating(created=1, last_updated=1, identifier=1)

    with raises(TypeError, match="expected 'str'"):
        meta.get_uuid("ref")

    with raises(TypeError, match="expected 'str'"):
        meta.get_datetime("at")

    for attribute in ("kind", "name", "description", "error", "created", "last_updated"):
        with raises(TypeError, match=f"for {attribute}, expected 'str'"):
            getattr(meta, attribute)

    with raises(TypeError):
        _ = meta.identifier


def test_meta_error_round_trip() -> None:
    meta = Meta.empty

    assert meta.error is None

    from_exception = meta.with_error(ValueError("boom"))
    from_text = meta.with_error("boom")

    assert from_exception["error"] == "boom"
    assert from_text.error is not None
    assert str(from_text.error) == "boom"
    assert type(from_text.error) is Exception


def test_meta_last_updated_round_trip() -> None:
    moment = datetime(2024, 5, 6, tzinfo=UTC)
    meta = Meta.empty

    assert meta.last_updated is None
    assert meta.with_last_updated(moment).last_updated == moment
    assert meta.with_last_updated(moment)["last_updated"] == moment.isoformat()


def test_meta_with_methods_return_new_instances() -> None:
    original = Meta({"a": 1})

    updated = original.with_name("n").with_description("d").with_kind("k")

    assert original == {"a": 1}
    assert updated == {"a": 1, "name": "n", "description": "d", "kind": "k"}


def test_meta_tags_ignore_non_sequence_values() -> None:
    assert Meta({"tags": "abc"}).tags == ()
    assert Meta({"tags": 1}).tags == ()


def test_meta_remaining_mutations_are_rejected() -> None:
    meta = Meta({"a": 1})

    with raises(AttributeError):
        meta.clear()

    with raises(AttributeError):
        meta.pop("a")

    with raises(AttributeError):
        meta.popitem()

    with raises(AttributeError):
        meta.setdefault("b", 1)

    with raises(AttributeError):
        meta.update({"b": 1})

    with raises(AttributeError):
        meta.__ior__({"b": 1})

    with raises(AttributeError):
        del meta["a"]

    assert meta == {"a": 1}


def test_meta_or_with_non_mapping_is_unsupported() -> None:
    meta = Meta({"a": 1})

    with raises(TypeError):
        meta | 1

    with raises(TypeError):
        1 | meta


@pytest.mark.skipif(
    hasattr(builtins, "frozendict"),
    reason="dict.__or__ handles a frozendict operand and returns a dict",
)
def test_meta_ror_validates_and_prefers_meta_values() -> None:
    merged = {"a": 1, "b": (1, 2)} | Meta({"a": 2})

    assert isinstance(merged, Meta)
    assert merged == {"a": 2, "b": (1, 2)}


def test_meta_or_and_ror_reject_non_str_keys() -> None:
    meta = Meta({"a": 1})

    with raises(TypeError, match="Invalid Meta key"):
        meta | {1: "x"}

    if not hasattr(builtins, "frozendict"):  # otherwise dict.__or__ answers it
        with raises(TypeError, match="Invalid Meta key"):
            {1: "x"} | meta


def test_meta_hash_follows_contents() -> None:
    assert hash(Meta({"a": 1, "b": 2})) == hash(Meta({"b": 2, "a": 1}))

    with raises(TypeError):
        hash(Meta({"a": [1]}))


def test_repr_of_a_meta_which_holds_itself_does_not_recurse() -> None:
    items: list[Any] = []
    meta = Meta({"items": items})
    items.append(meta)

    assert "..." in repr(meta)


@pytest.mark.skipif(
    not hasattr(builtins, "frozendict"),
    reason="a dict is the only mapping which has no frozendict to be left of",
)
def test_dict_or_meta_is_a_plain_dict_where_meta_is_a_frozendict() -> None:
    merged = {"a": 1} | Meta({"b": 2})

    assert type(merged) is dict
    assert merged == {"a": 1, "b": 2}


@pytest.mark.parametrize(
    "making",
    [
        lambda: Meta.of({1: "value"}),  # ty: ignore[invalid-argument-type]
        lambda: Meta.validate({1: "value"}),
        lambda: Meta.from_mapping({1: "value"}),  # ty: ignore[invalid-argument-type]
        lambda: Meta.empty.merged_with({1: "value"}),  # ty: ignore[invalid-argument-type]
    ],
    ids=["of", "validate", "from_mapping", "merged_with"],
)
def test_meta_rejects_keys_which_are_not_strings(making: Callable[[], Meta]) -> None:
    with pytest.raises(TypeError):
        making()


def test_meta_of_rejects_values_given_together_with_metadata() -> None:
    # raised rather than asserted - an optimized build would drop the values silently
    with pytest.raises(ValueError):
        Meta.of({"name": "value"}, other="value")  # ty: ignore[no-matching-overload]

    with pytest.raises(ValueError):
        Meta.of(Meta.of({"name": "value"}), other="value")  # ty: ignore[no-matching-overload]

    with pytest.raises(TypeError):
        Meta.of(["not", "a", "mapping"])  # ty: ignore[invalid-argument-type]
