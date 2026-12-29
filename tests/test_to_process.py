from __future__ import annotations

import os
import subprocess
import sys
import time
from functools import partial
from pathlib import Path
from unittest.mock import Mock

import pytest
from pytest import MonkeyPatch

from anyio import (
    CancelScope,
    create_task_group,
    fail_after,
    to_process,
    wait_all_tasks_blocked,
)
from anyio.abc import Process


async def test_run_sync_in_process_pool() -> None:
    """
    Test that the function runs in a different process, and the same process in both
    calls.

    """
    worker_pid = await to_process.run_sync(os.getpid)
    assert worker_pid != os.getpid()
    assert await to_process.run_sync(os.getpid) == worker_pid


async def test_identical_sys_path() -> None:
    """Test that partial() can be used to pass keyword arguments."""
    assert await to_process.run_sync(eval, "sys.path") == sys.path


async def test_partial() -> None:
    """Test that partial() can be used to pass keyword arguments."""
    assert await to_process.run_sync(partial(sorted, reverse=True), ["a", "b"]) == [
        "b",
        "a",
    ]


async def test_exception() -> None:
    """Test that exceptions are delivered properly."""
    with pytest.raises(ValueError, match="invalid literal for int"):
        assert await to_process.run_sync(int, "a")


async def test_print() -> None:
    """Test that print() won't interfere with parent-worker communication."""
    worker_pid = await to_process.run_sync(os.getpid)
    await to_process.run_sync(print, "hello")
    await to_process.run_sync(print, "world")
    assert await to_process.run_sync(os.getpid) == worker_pid


def _flood_stderr() -> str:
    """Helper that writes enough data to stderr to fill an undrained pipe buffer."""

    # A typical pipe buffer is 64 KiB; write well beyond that to ensure it would block
    # if stderr were still connected to the (undrained) parent pipe.
    payload = "x" * (1024 * 1024)
    for stream in sys.stdout, sys.stderr:
        stream.write(payload)
        stream.flush()

    return "completed"


async def test_stderr_flood() -> None:
    """
    Test that writing large amounts of data to stderr in the worker process won't
    deadlock the call. Regression test for the worker's stderr not being redirected to
    /dev/null, leaving it connected to an undrained pipe.
    """

    with fail_after(10):
        assert await to_process.run_sync(_flood_stderr) == "completed"


async def test_cancel_before() -> None:
    """
    Test that starting to_process.run_sync() in a cancelled scope does not cause a
    worker process to be reserved.

    """
    with CancelScope() as scope:
        scope.cancel()
        await to_process.run_sync(os.getpid)

    pytest.raises(LookupError, to_process._process_pool_workers.get)


@pytest.mark.usefixtures("deactivate_blockbuster")
async def test_cancel_during() -> None:
    """
    Test that cancelling an operation on the worker process causes the process to be
    killed.

    """
    worker_pid = await to_process.run_sync(os.getpid)
    with fail_after(4):
        async with create_task_group() as tg:
            tg.start_soon(partial(to_process.run_sync, cancellable=True), time.sleep, 5)
            await wait_all_tasks_blocked()
            tg.cancel_scope.cancel()

    # The previous worker was killed so we should get a new one now
    assert await to_process.run_sync(os.getpid) != worker_pid


async def test_exec_while_pruning() -> None:
    """
    Test that in the case when one or more idle workers are pruned, the originally
    selected idle worker is re-added to the queue of idle workers.
    """

    worker_pid1 = await to_process.run_sync(os.getpid)
    workers = to_process._process_pool_workers.get()
    idle_workers = to_process._process_pool_idle_workers.get()
    real_worker = next(iter(workers))

    fake_idle_process = Mock(Process)
    workers.add(fake_idle_process)
    try:
        # Add a mock worker process that's guaranteed to be eligible for pruning
        idle_workers.appendleft(
            (fake_idle_process, -to_process.WORKER_MAX_IDLE_TIME - 1)
        )

        worker_pid2 = await to_process.run_sync(os.getpid)
        assert worker_pid1 == worker_pid2
        fake_idle_process.kill.assert_called_once_with()
        assert idle_workers[0][0] is real_worker
    finally:
        workers.discard(fake_idle_process)


async def test_nonexistent_main_module(
    monkeypatch: MonkeyPatch, tmp_path: Path
) -> None:
    """
    Test that worker process creation won't fail if the detected path to the `__main__`
    module doesn't exist. Regression test for #696.
    """

    script_path = tmp_path / "badscript"
    script_path.touch()
    monkeypatch.setattr("__main__.__file__", str(script_path / "__main__.py"))
    monkeypatch.setattr("__main__.__spec__", None, raising=False)
    await to_process.run_sync(os.getpid)


def _check_main_importable() -> int:
    """Helper that runs in the worker process to check main was imported correctly"""

    # python multiprocessing does it this way and there is probably code dependent on it.
    assert sys.modules["__main__"] == sys.modules["__mp_main__"]

    return sys.modules["__main__"].foo


async def test_entrypoint_main_module(monkeypatch: MonkeyPatch, tmp_path: Path) -> None:
    """
    Test that worker process creation succeeds when __main__.__file__ points to an
    entry point script (no .py extension). Regression test for #1027.
    """

    script_path = tmp_path / "my-entrypoint"
    script_path.write_text("foo=3")
    monkeypatch.setattr("__main__.__file__", str(script_path))
    monkeypatch.setattr("__main__.__spec__", None, raising=False)
    assert await to_process.run_sync(_check_main_importable) == 3


def test_module_main_relative_import(tmp_path: Path) -> None:
    """
    Test that worker process creation succeeds when the main module is executed with
    ``python -m`` and performs a relative import. Regression test for #1530.
    """

    pkg = tmp_path / "mypkg"
    pkg.mkdir()
    (pkg / "__init__.py").write_text("")
    (pkg / "helper.py").write_text("def double(x: int) -> int:\n    return x * 2\n")
    (pkg / "main.py").write_text(
        "import anyio\n"
        "from anyio import to_process\n"
        "from .helper import double\n\n"
        "def run_double(x: int) -> int:\n"
        "    return double(x)\n\n"
        "async def main() -> None:\n"
        "    assert await to_process.run_sync(run_double, 21) == 42\n\n"
        "if __name__ == '__main__':\n"
        "    anyio.run(main)\n"
    )
    subprocess.run(
        [sys.executable, "-m", "mypkg.main"],
        cwd=tmp_path,
        check=True,
        timeout=15,
    )
