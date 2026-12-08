import asyncio
import sys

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


@pytest.mark.asyncio
async def test_package_import_without_posix_nonblocking_flag() -> None:
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        "import os; "
        "os.__dict__.pop('O_NONBLOCK', None); "
        "from haiway import TemporaryDirectory; "
        "assert TemporaryDirectory.prepared",
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    async with asyncio.timeout(10):
        _, error = await process.communicate()

    assert process.returncode == 0, error.decode()
