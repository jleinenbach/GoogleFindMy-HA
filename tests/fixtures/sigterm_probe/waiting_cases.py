# tests/fixtures/sigterm_probe/waiting_cases.py
"""Inner cases for ``tests/test_conftest_sigterm.py``, run in this order.

Not collected by the suite (the file name does not match ``test_*.py``); the
outer test names this file on the command line and stops the run with SIGTERM.
"""

from __future__ import annotations

import asyncio
import os
import signal
import sys
import time
from pathlib import Path

import psutil
import pytest

pytestmark = pytest.mark.asyncio

#: Environment variable with the file that receives the child's process id.
PID_FILE_VARIABLE = "GFMY_SIGTERM_PROBE_PID_FILE"
#: Set for the case in which the children cannot be listed.
NO_LISTING_VARIABLE = "GFMY_SIGTERM_PROBE_NO_LISTING"

_reset_by: list[str] = []


async def test_a_loop_borrows_sigterm() -> None:
    """Leave SIGTERM at its default, as asyncio does after ``add_signal_handler``."""

    loop = asyncio.get_running_loop()
    loop.add_signal_handler(signal.SIGTERM, lambda: None)
    loop.remove_signal_handler(signal.SIGTERM)
    assert signal.getsignal(signal.SIGTERM) is signal.SIG_DFL
    _reset_by.append("asyncio")


async def test_blocks_the_loop_with_a_child_in_its_own_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Hold a child the way the sign-in app holds Chromium, and hang."""

    assert _reset_by == ["asyncio"]
    child = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        "import time; time.sleep(600)",
        start_new_session=True,
    )
    if NO_LISTING_VARIABLE in os.environ:

        def refuse(*_args: object, **_kwargs: object) -> None:
            raise OSError("no file descriptor left")

        monkeypatch.setattr(psutil.Process, "children", refuse)
    # Written elsewhere first: the outer test must never read half a number.
    pid_file = Path(os.environ[PID_FILE_VARIABLE])
    unfinished = pid_file.with_suffix(".part")
    unfinished.write_text(str(child.pid), encoding="ascii")
    unfinished.replace(pid_file)
    # The hanging test that ``timeout`` is for: no cancellation arrives here.
    time.sleep(600)
