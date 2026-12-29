import asyncio
import contextlib
import os
import signal
import sys
from collections.abc import Mapping
from contextlib import AbstractAsyncContextManager
from typing import Any

import pytest

from haiway import Subprocess
from haiway.helpers import processes as processes_module

# shared with the tests which run on Windows too, where tests/test_subprocess.py is skipped
# as a whole: importing anything from it would skip them with it

inspectable = pytest.mark.skipif(
    sys.platform not in ("darwin", "linux"),
    reason="requires an inspectable process table",
)

ENVIRONMENT: Mapping[str, str] = {"PASSED": "value"}
# a descendant in its own session holding the output, the process stays alive
GRANDCHILD = """
import subprocess, sys, time
child = subprocess.Popen(
    [sys.executable, "-c", "import time; time.sleep(60)"],
    start_new_session=True,
)
print(child.pid, flush=True)
{after}
"""
SLEEPING = "import time; time.sleep(60)"


def python(
    code: str,
    /,
    *,
    environment: Mapping[str, str] = ENVIRONMENT,
    **parameters: Any,  # noqa: ANN401 - the remaining parameters of Subprocess.running
) -> AbstractAsyncContextManager[Subprocess]:
    return Subprocess.running(
        sys.executable,
        "-c",
        code,
        environment=environment,
        directory=os.getcwd(),
        **parameters,
    )


def kill(pid: int, /) -> None:
    assert sys.platform != "win32"  # nothing calls it there
    with contextlib.suppress(ProcessLookupError):
        os.kill(pid, signal.SIGKILL)


def table(
    entries: Mapping[int, Any] = {},  # what Windows has no type of
    *,
    protected: frozenset[int] = frozenset(),
) -> object:
    assert sys.platform != "win32"  # nothing calls it there
    return processes_module._Table(  # noqa: SLF001
        entries=dict(entries), protected=protected, marked={}, unreadable=0, refused=0
    )


def undiscoverable(monkeypatch: pytest.MonkeyPatch) -> None:
    # as on a system without a process table: nothing is discovered, the group alone is stopped
    monkeypatch.setattr(processes_module, "_table", lambda markers: table())


def signalled(monkeypatch: pytest.MonkeyPatch, *, deliver: bool = True) -> asyncio.Event:
    assert sys.platform != "win32"  # nothing calls it there
    # set once SIGTERM is sent to a group - delivered, or swallowed when deliver is false
    loop = asyncio.get_running_loop()
    terminating = asyncio.Event()
    original = os.killpg

    def killpg(pgid: int, signum: int) -> None:
        if signum == signal.SIGTERM:
            loop.call_soon_threadsafe(terminating.set)

        if deliver:
            original(pgid, signum)

    monkeypatch.setattr(processes_module.os, "killpg", killpg)
    return terminating


def unstoppable(monkeypatch: pytest.MonkeyPatch) -> asyncio.Event:
    # no group signal arrives and nothing else is signalled - the process outlives SIGKILL
    undiscoverable(monkeypatch)
    return signalled(monkeypatch, deliver=False)
