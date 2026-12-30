from collections.abc import Awaitable, Callable, Mapping, MutableSet, Sequence
from functools import update_wrapper
from inspect import Parameter as InspectParameter
from inspect import (
    Signature,
    isasyncgenfunction,
    isawaitable,
    iscoroutinefunction,
    isfunction,
    isgeneratorfunction,
    ismethod,
    markcoroutinefunction,
    signature,
    unwrap,
)
from types import FunctionType, MethodType
from typing import Any, get_type_hints, overload

from haiway.attributes import native
from haiway.attributes.annotations import (
    AttributeAnnotation,
    is_annotated,
    refuse_nested_annotated,
    resolve_annotation_attribute,
    selected_extras,
)
from haiway.attributes.attribute import Attribute, declared_default
from haiway.attributes.validation import ValidationError
from haiway.types import ComputedDefault, ConstantDefault, Missing

__all__ = ("Function",)


class Function[**Args, Result]:
    """
    Wrap a callable with runtime argument validation.

    Parameters
    ----------
    function : Callable[Args, Result]
        Callable to wrap. Its signature and resolved type hints define the
        accepted positional, keyword, variadic, and aliased arguments.

    Returns
    -------
    Result
        Result returned by the wrapped callable after validated arguments are
        passed through.

    Raises
    ------
    TypeError
        Raised when the wrapped callable has untyped parameters, when
        unexpected or duplicate arguments are provided, or when invocation
        cannot be matched to the inspected signature.
    Exception
        Propagates validation errors raised while resolving attribute
        definitions or validating argument values before invocation.

    Notes
    -----
    ``Function`` inspects the wrapped callable's signature, resolves type hints
    through Haiway's attribute system, and validates every argument before
    calling the underlying callable. Keyword aliases declared through
    ``typing.Annotated[..., Alias(...)]`` are supported in the same way as for
    ``State`` fields. An alias can only take effect on a parameter accepting
    keywords, so one declared on a positional-only or variadic parameter raises
    ``TypeError`` at construction. The name of a positional-only parameter is
    free for a variadic keyword parameter to take, as in Python.

    The return value is validated only when the return annotation is
    ``typing.Annotated``: it is resolved like a parameter, so its validators and
    verifiers apply to the result. For a coroutine function the awaited result
    is validated. A plain return annotation is not checked. The wrapper of a
    coroutine function is recognized as one by ``inspect.iscoroutinefunction``,
    its arguments are validated when it is called. Generator and async
    generator functions with an ``Annotated`` return are not supported and
    raise ``TypeError`` at construction.
    """

    def __init__(
        self,
        function: Callable[Args, Result],
        /,
    ) -> None:
        assert not isinstance(function, Function)  # nosec: B101
        assert isfunction(function) or ismethod(function)  # nosec: B101

        self._call: Callable[Args, Result] = function
        self._positional_arguments: Sequence[Attribute] = []
        self._variadic_positional_arguments: Attribute | None = None
        self._keyword_arguments: Mapping[str, Attribute] = {}
        self._aliased_keyword_arguments: Mapping[str, Attribute] = {}
        self._variadic_keyword_arguments: Attribute | None = None
        # names of the parameters declaring `Default(...)` instead of a plain
        # default - python binds the marker itself for an omitted one, so their
        # value has to be resolved here before the call. a plain default is left
        # to python, which already binds the intended value and never validates
        # it, so resolving one here would coerce a value the caller never passed
        self._deferred_defaults: MutableSet[str] = set()
        shape: Signature = signature(function)
        self._result_attribute: Attribute | None = None
        self._asynchronous: bool = iscoroutinefunction(function)
        # a wrapper of a coroutine function, as `functools.wraps` makes, may return the
        # coroutine its target does, or run it to the end and return the result - only
        # the call tells which
        self._wrapping_coroutine: bool = not self._asynchronous and iscoroutinefunction(
            unwrap(function)
        )

        type_hints: Mapping[str, Any] = get_type_hints(
            function,
            include_extras=True,
        )
        for parameter in shape.parameters.values():
            if isinstance(parameter.default, ConstantDefault | ComputedDefault):
                self._deferred_defaults.add(parameter.name)

            match parameter.kind:
                case InspectParameter.POSITIONAL_ONLY:
                    self._positional_arguments.append(
                        _resolve_parameter(
                            parameter,
                            module=function.__module__,
                            owner=function.__qualname__,
                            type_hint=type_hints.get(parameter.name),
                        )
                    )

                case InspectParameter.POSITIONAL_OR_KEYWORD:
                    resolved: Attribute = _resolve_parameter(
                        parameter,
                        module=function.__module__,
                        owner=function.__qualname__,
                        type_hint=type_hints.get(parameter.name),
                    )
                    self._positional_arguments.append(resolved)
                    self._keyword_arguments[parameter.name] = resolved
                    if resolved.alias is not None:
                        self._aliased_keyword_arguments[resolved.alias] = resolved

                case InspectParameter.KEYWORD_ONLY:
                    resolved: Attribute = _resolve_parameter(
                        parameter,
                        module=function.__module__,
                        owner=function.__qualname__,
                        type_hint=type_hints.get(parameter.name),
                    )
                    self._keyword_arguments[parameter.name] = resolved
                    if resolved.alias is not None:
                        self._aliased_keyword_arguments[resolved.alias] = resolved

                case InspectParameter.VAR_POSITIONAL:
                    assert self._variadic_positional_arguments is None  # nosec: B101
                    self._variadic_positional_arguments = _resolve_parameter(
                        parameter,
                        module=function.__module__,
                        owner=function.__qualname__,
                        type_hint=type_hints.get(parameter.name),
                    )

                case InspectParameter.VAR_KEYWORD:
                    assert self._variadic_keyword_arguments is None  # nosec: B101
                    self._variadic_keyword_arguments = _resolve_parameter(
                        parameter,
                        module=function.__module__,
                        owner=function.__qualname__,
                        type_hint=type_hints.get(parameter.name),
                    )

        _refuse_unreachable_aliases(
            self._positional_arguments,
            self._keyword_arguments,
            self._variadic_positional_arguments,
            self._variadic_keyword_arguments,
        )

        self._result_attribute = _resolve_result(function, type_hints.get("return"))

        _present_as(self, function)

    @overload
    def attribute_annotations(
        self,
        name: str,
        /,
    ) -> tuple[Any, ...]: ...

    @overload
    def attribute_annotations[Kind](
        self,
        name: str,
        kind: type[Kind],
        /,
    ) -> tuple[Kind, ...]: ...

    def attribute_annotations(
        self,
        name: str,
        kind: type[Any] | None = None,
        /,
    ) -> tuple[Any, ...]:
        """
        Extra ``Annotated`` metadata of a parameter or of the result.

        Extras are the items of ``typing.Annotated`` which haiway does not consume itself,
        such as markers read by a library built on top of it.

        Parameters
        ----------
        name : str
            Name of a parameter, variadic ones included, or ``"return"`` for the return
            annotation.
        kind : type[Kind] | None, default=None
            When given, only the extras which are instances of it are returned.

        Returns
        -------
        tuple[Any, ...]
            The extras in the order they were declared - the ones of a type alias first,
            the outer ones after. Empty when there are none, as it is for a return annotation
            which is not ``Annotated``. A class used as an extra is kept as the class, it is
            not instantiated.

        Raises
        ------
        KeyError
            If the function has no parameter of the given name.
        """
        attribute: Attribute | None = self._attribute(name)
        return selected_extras(() if attribute is None else attribute.annotation.extras, kind)

    def _attribute(
        self,
        name: str,
        /,
    ) -> Attribute | None:
        if name == "return":
            return self._result_attribute

        for attribute in (
            *self._positional_arguments,
            self._variadic_positional_arguments,
            *self._keyword_arguments.values(),
            self._variadic_keyword_arguments,
        ):
            if attribute is not None and attribute.name == name:
                return attribute

        raise KeyError(
            f"Function {self._call.__qualname__}"  # ty: ignore[missing-attribute] - a function or a method, as asserted
            f" has no parameter named '{name}'"
        )

    def validate_arguments(
        self,
        *args: Args.args,
        **kwargs: Args.kwargs,
    ) -> tuple[Sequence[Any], Mapping[str, Any]]:
        validated_args: list[Any] = []
        validated_kwargs: dict[str, Any] = {}
        consumed_args: set[str] = set()

        for idx, value in enumerate(args):
            attribute: Attribute
            if idx < len(self._positional_arguments):
                attribute = self._positional_arguments[idx]
                validated_args.append(_validated(attribute, attribute.name, value))
                # a positional-only parameter is not reachable by keyword, its name
                # and alias stay free for the variadic keyword parameter
                if attribute.name in self._keyword_arguments:
                    _consume(attribute, consumed_args, self._keyword_arguments)

            elif self._variadic_positional_arguments is not None:
                attribute = self._variadic_positional_arguments
                validated_args.append(_validated(attribute, attribute.name, value))

            else:
                raise TypeError(f"Unexpected positional argument at index {idx}") from None

        for key, value in kwargs.items():
            if key in consumed_args:
                raise TypeError(f"Duplicate argument '{key}' for {self.__class__.__name__}")

            if key in self._keyword_arguments:
                attribute: Attribute = self._keyword_arguments[key]
                validated_kwargs[attribute.name] = _validated(attribute, key, value)
                _consume(attribute, consumed_args, self._keyword_arguments)

            elif key in self._aliased_keyword_arguments:
                attribute: Attribute = self._aliased_keyword_arguments[key]
                assert attribute.alias is not None  # nosec: B101
                validated_kwargs[attribute.name] = _validated(
                    attribute,
                    attribute.name,
                    value,
                )

                _consume(attribute, consumed_args, self._keyword_arguments)

            elif self._variadic_keyword_arguments is not None:
                attribute = self._variadic_keyword_arguments
                validated_kwargs[key] = _validated(attribute, key, value)

            else:
                raise TypeError(f"Unexpected keyword argument '{key}'") from None

        self._fill_deferred_defaults(
            validated_args,
            validated_kwargs,
            provided_positional=len(args),
            consumed_args=consumed_args,
        )

        return validated_args, validated_kwargs

    def _fill_deferred_defaults(
        self,
        validated_args: list[Any],
        validated_kwargs: dict[str, Any],
        /,
        *,
        provided_positional: int,
        consumed_args: set[str],
    ) -> None:
        if not self._deferred_defaults:
            return  # nothing declares a marker, python resolves every default

        # a positional only parameter can be filled by position alone, so the
        # fill stops at the first slot with nothing to provide - appending past
        # it would bind the value to the wrong parameter. the slots left behind
        # are the ones python resolves itself, by its default or by raising
        for index in range(provided_positional, len(self._positional_arguments)):
            attribute: Attribute = self._positional_arguments[index]
            if attribute.name in self._keyword_arguments:
                break  # reached the keyword fillable ones, filled below

            if attribute.name not in self._deferred_defaults:
                break  # nothing to resolve here, later slots would shift

            validated_args.append(_validated(attribute, attribute.name, Missing))
            consumed_args.add(attribute.name)

        for name, attribute in self._keyword_arguments.items():
            if name in consumed_args or name not in self._deferred_defaults:
                continue  # already provided, or resolved by python itself

            validated_kwargs[name] = _validated(attribute, name, Missing)

    def __call__(
        self,
        *args: Args.args,
        **kwargs: Args.kwargs,
    ) -> Result:
        validated_args, validated_kwargs = self.validate_arguments(*args, **kwargs)
        return self._invoke(*validated_args, **validated_kwargs)

    def _invoke(
        self,
        *args: Args.args,
        **kwargs: Args.kwargs,
    ) -> Result:
        # calls with arguments already validated and validates the result
        result: Result = self._call(*args, **kwargs)
        if self._result_attribute is None:
            return result

        if self._asynchronous or (self._wrapping_coroutine and isawaitable(result)):
            awaitable: Any = result
            return self._validated_awaiting(self._result_attribute, awaitable)  # ty: ignore[invalid-explicit-return] - awaited to the result

        return _validated(self._result_attribute, "return", result)  # ty: ignore[invalid-explicit-return] - validated to be what is returned

    async def _validated_awaiting(
        self,
        attribute: Attribute,
        awaitable: Awaitable[Any],
        /,
    ) -> object:
        return _validated(attribute, "return", await awaitable)


def _resolve_result(
    function: FunctionType | MethodType,
    type_hint: object,
    /,
) -> Attribute | None:
    if not is_annotated(type_hint):
        # a plain return annotation is not checked, but it has no markers to ignore either
        try:
            refuse_nested_annotated(type_hint)

        except TypeError as exc:
            exc.add_note(f"in 'return' of function {function.__qualname__}")
            raise

        return None

    target: Callable[..., Any] = unwrap(function)
    if (
        isgeneratorfunction(function)
        or isasyncgenfunction(function)
        or isgeneratorfunction(target)
        or isasyncgenfunction(target)
    ):
        raise TypeError("Annotated return of a generator function is not supported")

    return _resolve_attribute(
        "return",
        module=function.__module__,
        owner=function.__qualname__,
        type_hint=type_hint,
    )


def _consume(
    attribute: Attribute,
    consumed_args: set[str],
    keyword_arguments: Mapping[str, Attribute],
    /,
) -> None:
    consumed_args.add(attribute.name)
    # an alias which is the name of another parameter is not reachable, the name wins
    if (
        attribute.alias is not None
        and keyword_arguments.get(attribute.alias, attribute) is attribute
    ):
        consumed_args.add(attribute.alias)


def _present_as(
    wrapper: Callable[..., object],
    function: Callable[..., object],
    /,
) -> None:
    update_wrapper(wrapper, function)
    if iscoroutinefunction(function):
        # calling the wrapper returns the coroutine, keep it recognizable as one
        markcoroutinefunction(wrapper)


def _refuse_unreachable_aliases(
    positional: Sequence[Attribute],
    keyword: Mapping[str, Attribute],
    *variadic: Attribute | None,
) -> None:
    for attribute in (
        *(argument for argument in positional if argument.name not in keyword),
        *variadic,
    ):
        if attribute is not None and attribute.alias is not None:
            raise TypeError(
                f"Alias of argument {attribute.name} has no effect, it is not accepted by keyword"
            )


def _validated(
    attribute: Attribute,
    name: str,
    value: object,
    /,
) -> object:
    try:
        return attribute.validate(value)

    # the position of the failure is spelled out here rather than established
    # before validating - an argument which validates pays nothing for it
    except Exception as exc:
        ValidationError.report(f".{name}", exc)


def _resolve_parameter(
    parameter: InspectParameter,
    /,
    *,
    module: str,
    owner: str,
    type_hint: object,
) -> Attribute:
    if parameter.annotation is InspectParameter.empty or type_hint is None:
        raise TypeError(f"Untyped argument {parameter.name}")

    return _resolve_attribute(
        parameter.name,
        module=module,
        owner=owner,
        type_hint=type_hint,
        default=parameter.default,
    )


def _resolve_attribute(
    name: str,
    /,
    *,
    module: str,
    owner: str,
    type_hint: object,
    default: object = InspectParameter.empty,
) -> Attribute:
    try:
        attribute: AttributeAnnotation = resolve_annotation_attribute(
            type_hint,
            module=module,
            resolved_parameters={},
        )

    except TypeError as exc:
        exc.add_note(f"in '{name}' of function {owner}")
        raise

    return Attribute(
        name=name,
        annotation=attribute,
        default=declared_default(Missing if default is InspectParameter.empty else default),
        spec=native.compile(attribute),
    )
