import pytest

from haiway import TemporaryDirectory
from haiway.helpers import FileException
from haiway.helpers import temporary as temporary_module


def test_prepared_refuses_where_directory_handles_are_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(temporary_module, "DIRECTORY_HANDLES", False)
    with pytest.raises(FileException, match="not supported"):
        TemporaryDirectory.prepared()
