import json
from typing import Any, NoReturn


# what the standard library reads with non-finite numbers refused - the oracle of the
# strict JSON a State reads, kept apart from the hooks of the State it checks
def _refused_constant(name: str) -> NoReturn:
    raise ValueError(name)


def strict_loads(document: str | bytes) -> Any:  # noqa: ANN401 - whatever the document holds
    return json.loads(document, parse_constant=_refused_constant)
