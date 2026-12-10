from typing import NoReturn

__all__ = ("refused_constant",)


def refused_constant(name: str) -> NoReturn:
    raise ValueError(f"'{name}' is not a json value")
