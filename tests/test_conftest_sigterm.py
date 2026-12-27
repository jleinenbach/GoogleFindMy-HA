# tests/test_conftest_sigterm.py
"""A run that is stopped with SIGTERM takes its child processes along.

``timeout 60 pytest ...`` sends SIGTERM, whose default ends Python on the spot,
and a child with a session of its own (the Chromium of the sign-in app) lives on
without a parent.  The handler in ``tests/conftest.py`` kills the children first.
The inner pytest session of this test loads the real ``tests/conftest.py``.
"""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Generator
from pathlib import Path

import psutil
import pytest

from tests.conftest import _take_children_along_on_sigterm
from tests.fixtures.sigterm_probe.waiting_cases import (
    NO_LISTING_VARIABLE,
    PID_FILE_VARIABLE,
)

_REPO = Path(__file__).resolve().parents[1]
_INNER_CASES = "tests/fixtures/sigterm_probe/waiting_cases.py"
#: Generous, because a loaded machine takes its time to import Home Assistant.
_PATIENCE_S = 240

pytestmark = pytest.mark.skipif(
    sys.platform == "win32", reason="Windows ends a process without a signal"
)


def _is_running(pid: int) -> bool:
    """Tell whether the process exists and is more than an unreaped entry."""

    try:
        return bool(psutil.Process(pid).status() != psutil.STATUS_ZOMBIE)
    except psutil.NoSuchProcess:
        return False


def _wait_until_gone(pid: int) -> bool:
    """Give a killed process a moment to end."""

    deadline = time.monotonic() + 10
    while _is_running(pid) and time.monotonic() < deadline:
        time.sleep(0.05)
    return not _is_running(pid)


@pytest.mark.parametrize(
    ("workers", "extra_env", "child_survives"),
    [
        pytest.param([], {}, False, id="one-process"),
        # Only the controller gets the signal; the child belongs to its worker.
        pytest.param(["-n", "1"], {}, False, id="xdist"),
        # The signal must end the run even where the children cannot be listed.
        pytest.param([], {NO_LISTING_VARIABLE: "1"}, True, id="no-listing"),
    ],
)
def test_sigterm_ends_the_run_and_its_child(
    workers: list[str],
    extra_env: dict[str, str],
    child_survives: bool,
    tmp_path: Path,
) -> None:
    """The inner run dies of SIGTERM although its test hangs, and so does its child."""

    pid_file = tmp_path / "child.pid"
    log_file = tmp_path / "inner.log"
    with log_file.open("w", encoding="utf-8") as log:
        inner = subprocess.Popen(  # noqa: S603 - fixed argv, no user input
            [
                sys.executable,
                "-m",
                "pytest",
                "-p",
                "no:cacheprovider",
                "-q",
                # Home Assistant 2026.12 swaps httpx for httpx2 on import and
                # refuses once httpx is loaded, which the respx plugin does first.
                "-p",
                "no:respx",
                "-o",
                "addopts=",
                *workers,
                _INNER_CASES,
            ],
            cwd=_REPO,
            stdout=log,
            stderr=subprocess.STDOUT,
            env={
                **os.environ,
                "PYTHONDONTWRITEBYTECODE": "1",
                PID_FILE_VARIABLE: str(pid_file),
                **extra_env,
            },
        )
        try:
            deadline = time.monotonic() + _PATIENCE_S
            while not pid_file.exists():
                assert inner.poll() is None, log_file.read_text(encoding="utf-8")
                assert time.monotonic() < deadline, "the inner test never started"
                time.sleep(0.05)
            child = int(pid_file.read_text(encoding="ascii"))
            assert _is_running(child)

            inner.send_signal(signal.SIGTERM)

            assert inner.wait(timeout=60) == -signal.SIGTERM
            if not child_survives:
                assert _wait_until_gone(child), "the child outlived the run"
        finally:
            inner.kill()
            inner.wait()
            if pid_file.exists():
                child = int(pid_file.read_text(encoding="ascii"))
                if _is_running(child):
                    os.kill(child, signal.SIGKILL)


@pytest.fixture
def default_sigterm() -> Generator[None]:
    """Set SIGTERM to its default for the test and put the handler back."""

    before = signal.signal(signal.SIGTERM, signal.SIG_DFL)
    yield
    signal.signal(signal.SIGTERM, before)


@pytest.mark.usefixtures("default_sigterm")
def test_a_handler_of_somebody_else_stays() -> None:
    """Only the default is replaced."""

    def other(_number: int, _frame: object) -> None:
        """Stand for a handler that the code under test has set."""

    signal.signal(signal.SIGTERM, other)
    _take_children_along_on_sigterm()
    assert signal.getsignal(signal.SIGTERM) is other


@pytest.mark.usefixtures("default_sigterm")
def test_another_thread_leaves_the_handler_alone() -> None:
    """Python only lets the main thread set a handler and raises elsewhere."""

    errors: list[ValueError] = []

    def call() -> None:
        try:
            _take_children_along_on_sigterm()
        except ValueError as err:
            errors.append(err)

    thread = threading.Thread(target=call)
    thread.start()
    thread.join()
    assert errors == []
    assert signal.getsignal(signal.SIGTERM) is signal.SIG_DFL
